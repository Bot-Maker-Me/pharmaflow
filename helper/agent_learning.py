"""Agent part: learning.

  Learner            staff corrections, kept for good in learning.db; only safe wording fixes auto-apply (sig_fix_is_safe)
  Shadow report      what PharmFlow planned vs what staff entered (the go-live check, python flow.py --shadow-report)
  Sig style          how this pharmacy writes sigs, counted in SQL (read_sig_history) and sent to the cloud (learn_sig_style)
"""
from __future__ import annotations
import datetime as dt
import json
import logging
import logging.handlers
import re
import socket
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent_cloud import CloudClient
from agent_base import AgentConfig, CLOUD_TIMEOUT_SEC, setup_logging, SQLITE_PATH
from agent_store import LocalStore
from agent_kroll import KrollDB


# ---------------------------------------------------------------------------
# Learning: permanent memory (learning.db). Nothing here is ever deleted automatically.
# ---------------------------------------------------------------------------

def norm_sig(value: Any) -> str:
    return " ".join(str(value or "").upper().replace(";", " ").split()).rstrip(".")


_SIG_NOTE_RE = re.compile(
    r"[\(\[]\s*LU[^\)\]]*[\)\]]"        # (LU CODE: 293)  [LU 383]
    r"|\bLU\s*[:=]?\s*(?:CODE\s*[:=]?\s*)?\d+"  # LU=385
    r"|\*\s*NOT COVERED[^*]*\*?"          # *NOT COVERED BY ODB*
    r"|\bUNWRAP\s*&"
)
_SIG_FREQ = {"PRN", "QD", "BID", "TID", "QID", "HS", "QHS", "AM", "PM", "OD", "STAT"}


def _sig_risk_tokens(sig: Any) -> List[str]:
    """Tokens that carry dose / quantity / frequency meaning (anything with a digit, plus frequency words)."""
    text = _SIG_NOTE_RE.sub(" ", norm_sig(sig))
    toks = re.findall(r"[A-Z0-9]+", text)
    return sorted(t for t in toks if any(ch.isdigit() for ch in t) or t in _SIG_FREQ)


def sig_fix_is_safe(old: Any, new: Any) -> bool:
    """True when a sig fix only changes wording / adds a note (LU code, NOT COVERED, UNWRAP...). Any change to a
    dose, number, duration or frequency is NOT safe to auto-apply: it depends on the prescriber and patient."""
    return _sig_risk_tokens(old) == _sig_risk_tokens(new)


class Learner:
    """Two learning modes sharing one permanent store.

    Mode 1  learn_from_sql   background: reads finished Rx rows from Kroll and counts which sig each drug
                              (and each prescriber + drug) is normally given. Used only to SUGGEST a sig when a
                              pending Rx has none - never to overwrite one.
    Mode 2  learn_from_staff when staff change what PharmFlow planned, the fix is stored as a rule
                              (drug + wrong sig -> right sig). After SIG_APPLY_MIN_HITS identical fixes for the same
                              drug the rule is applied automatically next time. If staff then undo it, the rule is
                              dropped / replaced, so a wrong lesson corrects itself.
    Only wording / note fixes are auto-applied (SIG_APPLY_SAFE_ONLY=true): a fix that changes a dose, number or
    frequency stays a hint for staff. Quantity / refill / drug changes are recorded and never auto-applied.
    """

    def __init__(self, cfg: AgentConfig, path: Path, logger: logging.Logger):
        self.cfg = cfg
        self.path = path
        self.log = logger
        self._warned = False
        self._backlog = False
        self._init()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.path), timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _init(self) -> None:
        c = self._conn()
        try:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS corrections (      -- full history, one row per field staff changed
                    pending_rx_id INTEGER NOT NULL,
                    field         TEXT NOT NULL,
                    drug_id       TEXT,
                    doc_id        TEXT,
                    original      TEXT,
                    corrected     TEXT,
                    created_at    TEXT NOT NULL,
                    PRIMARY KEY (pending_rx_id, field)
                );
                CREATE TABLE IF NOT EXISTS rules (            -- sig_fix (drug-specific) | sig_fix_any (hint only)
                    kind       TEXT NOT NULL,
                    key        TEXT NOT NULL,
                    target     TEXT NOT NULL,
                    hits       INTEGER NOT NULL DEFAULT 1,
                    last_seen  TEXT NOT NULL,
                    PRIMARY KEY (kind, key)
                );
                CREATE TABLE IF NOT EXISTS usage (            -- mode 1: what the pharmacy normally writes
                    drug_id  TEXT NOT NULL,
                    doc_id   TEXT NOT NULL,
                    sig_norm TEXT NOT NULL,
                    sig_raw  TEXT NOT NULL,
                    n        INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (drug_id, doc_id, sig_norm)
                );
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            c.commit()
        finally:
            c.close()

    def _meta(self, key: str, default: str = "") -> str:
        c = self._conn()
        try:
            r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return r["value"] if r else default
        finally:
            c.close()

    def _set_meta(self, key: str, value: str) -> None:
        c = self._conn()
        try:
            c.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            c.commit()
        finally:
            c.close()

    # ---- rules -------------------------------------------------------------------------------
    def _get_rule(self, kind: str, key: str) -> Optional[sqlite3.Row]:
        c = self._conn()
        try:
            return c.execute("SELECT target, hits FROM rules WHERE kind=? AND key=?", (kind, key)).fetchone()
        finally:
            c.close()

    def _bump_rule(self, kind: str, key: str, target: str, hits: Optional[int] = None) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        c = self._conn()
        try:
            row = c.execute("SELECT target, hits FROM rules WHERE kind=? AND key=?", (kind, key)).fetchone()
            if row is None:
                c.execute("INSERT INTO rules(kind,key,target,hits,last_seen) VALUES(?,?,?,?,?)",
                          (kind, key, target, hits or 1, now))
            else:
                same = norm_sig(row["target"]) == norm_sig(target)
                new_hits = (hits if hits is not None else row["hits"] + 1) if same else (hits or 1)  # different fix: latest wins
                c.execute("UPDATE rules SET target=?, hits=?, last_seen=? WHERE kind=? AND key=?",
                          (target, new_hits, now, kind, key))
            c.commit()
        finally:
            c.close()

    def _drop_rule(self, kind: str, key: str) -> None:
        c = self._conn()
        try:
            c.execute("DELETE FROM rules WHERE kind=? AND key=?", (kind, key))
            c.commit()
        finally:
            c.close()

    @staticmethod
    def _keys(drug_id: Any, raw_sig: Any) -> List[Tuple[str, str]]:
        nr = norm_sig(raw_sig)
        keys = [("sig_fix_any", nr)]
        if drug_id not in (None, ""):
            keys.insert(0, ("sig_fix", f"{drug_id}|{nr}"))
        return keys

    def _record(self, pending_id: int, field: str, drug_id: Any, doc_id: Any, original: Any, corrected: Any) -> None:
        c = self._conn()
        try:
            c.execute("INSERT OR REPLACE INTO corrections VALUES (?,?,?,?,?,?,?)",
                      (pending_id, field, None if drug_id is None else str(drug_id), None if doc_id is None else str(doc_id),
                       "" if original is None else str(original), "" if corrected is None else str(corrected),
                       dt.datetime.now(dt.timezone.utc).isoformat()))
            c.commit()
        finally:
            c.close()

    # ---- mode 2: learn from what staff changed after PharmFlow's entry ------------------------
    def learn_from_staff(self, planned: Dict[str, Any], actual: Dict[str, Any]) -> int:
        pid = int(planned.get("pending_rx_id") or 0)
        drug, doc = planned.get("drug_id"), planned.get("doc_id")
        learned = 0

        raw = planned.get("sig_raw", planned.get("sig"))
        planned_sig = planned.get("sig")
        applied = bool(planned.get("learned_applied"))
        final = actual.get("rx_sig")
        if final not in (None, "") and norm_sig(raw):
            a, nraw = norm_sig(final), norm_sig(raw)
            keys = self._keys(drug, raw)
            if a == nraw:
                if applied:                      # we rewrote it, staff put the original back: the lesson was wrong
                    for kind, key in keys:
                        self._drop_rule(kind, key)
                    self._record(pid, "sig", drug, doc, planned_sig, final)
                    self.log.info("Learning: staff reverted an applied sig rule for PendingRxId=%s - rule removed", pid)
                    learned += 1
            elif applied and a == norm_sig(planned_sig):
                for kind, key in keys:           # staff accepted what we applied: confirm it
                    self._bump_rule(kind, key, str(final))
            else:
                self._record(pid, "sig", drug, doc, raw, final)
                for kind, key in keys:
                    self._bump_rule(kind, key, str(final))
                learned += 1

        for field, pcol, acol in (("qty", "qty", "rx_qty"), ("refills", "refills", "rx_refills"), ("drug_id", "drug_id", "rx_drug_id")):
            if actual.get(acol) in (None, ""):
                continue
            if _norm(field, planned.get(pcol)) != _norm(field, actual.get(acol)):
                self._record(pid, field, drug, doc, planned.get(pcol), actual.get(acol))
                learned += 1
        return learned

    # ---- applying what was learned to a new pending row -----------------------------------------
    def apply(self, row: Dict[str, Any]) -> None:
        sig = row.get("SigText")
        row["_sig_raw"] = sig
        learned: Dict[str, Any] = {}
        drug = row.get("DrugId")
        if str(sig or "").strip():
            for kind, key in self._keys(drug, sig):
                rule = self._get_rule(kind, key)
                if not rule or norm_sig(rule["target"]) == norm_sig(sig):
                    continue
                info = {"from": str(sig), "to": rule["target"], "hits": rule["hits"]}
                ready = kind == "sig_fix" and self.cfg.sig_apply_min_hits > 0 and rule["hits"] >= self.cfg.sig_apply_min_hits
                if ready and self.cfg.sig_apply_safe_only and not sig_fix_is_safe(sig, rule["target"]):
                    info["note"] = "changes dose/number/frequency - shown to staff, not applied"
                    ready = False
                if ready:
                    row["SigText"] = rule["target"]
                    row["_learned_applied"] = True
                    learned["sig_applied"] = info
                else:
                    learned["sig_hint"] = info
                break
        else:
            sug = self.suggest_sig(drug, row.get("DocId"))
            if sug:
                learned["suggested_sig"] = sug
        if learned:
            row["_learned"] = learned

    # ---- mode 1: learn from finished prescriptions in Kroll SQL ------------------------------------
    def learn_from_sql(self, db: "KrollDB") -> None:
        r = self.cfg.rx_schema
        by_id = bool(r["rx_id"])
        if not (r["rx_table"] and r["rx_drug_id"] and r["rx_sig"] and (by_id or r["rx_created"])):
            if not self._warned:
                self._warned = True
                self.log.info("SQL learning off: set rx_table, rx_drug_id, rx_sig and rx_id (or rx_created) in [RxSchema]")
            return
        if by_id:
            text = self._meta("sql_id_wm")
            wm: Any = int(text) if text else max(0, db.max_rx_id() - self.cfg.learn_backfill_rows)
            fetch = lambda w: db.fetch_rx_by_id(w, 500)
        else:
            text = self._meta("sql_wm")
            wm = dt.datetime.fromisoformat(text) if text else dt.datetime.now() - dt.timedelta(days=self.cfg.learn_backfill_days)
            fetch = lambda w: db.fetch_rx_history(w, 500)
        seen = 0
        for _ in range(20):                       # up to 10k rows per cycle, then continue next cycle
            rows = fetch(wm)
            if not rows:
                self._backlog = False
                break
            c = self._conn()
            try:
                for x in rows:
                    marker = x.get("id") if by_id else x.get("created")
                    if marker is not None and marker > wm:
                        wm = marker
                    ns = norm_sig(x.get("sig"))
                    if not ns or x.get("drug") in (None, ""):
                        continue
                    c.execute("""INSERT INTO usage(drug_id,doc_id,sig_norm,sig_raw,n) VALUES(?,?,?,?,1)
                                 ON CONFLICT(drug_id,doc_id,sig_norm) DO UPDATE SET n=n+1, sig_raw=excluded.sig_raw""",
                              (str(x["drug"]), str(x.get("doc") or ""), ns, str(x["sig"]).strip()))
                    seen += 1
                c.commit()
            finally:
                c.close()
            self._set_meta("sql_id_wm" if by_id else "sql_wm", str(wm) if by_id else wm.isoformat())
            self._backlog = len(rows) >= 500
            if len(rows) < 500:
                break
        if seen:
            self.log.info("SQL learning: absorbed %d finished prescription(s)", seen)

    def suggest_sig(self, drug_id: Any, doc_id: Any) -> Optional[Dict[str, Any]]:
        if drug_id in (None, ""):
            return None
        c = self._conn()
        try:
            scopes = ([("prescriber", "AND doc_id=?", (str(drug_id), str(doc_id)))] if doc_id not in (None, "") else []) + \
                     [("drug", "", (str(drug_id),))]
            for scope, extra, params in scopes:
                rows = c.execute(f"SELECT sig_raw, SUM(n) AS n FROM usage WHERE drug_id=? {extra} "
                                 "GROUP BY sig_norm ORDER BY n DESC LIMIT 2", params).fetchall()
                total = sum(int(x["n"]) for x in c.execute(f"SELECT n FROM usage WHERE drug_id=? {extra}", params).fetchall())
                if rows and total >= self.cfg.suggest_min_samples and rows[0]["n"] / total >= self.cfg.suggest_min_share:
                    return {"sig": rows[0]["sig_raw"], "scope": scope, "samples": total, "share": round(rows[0]["n"] / total, 2)}
        finally:
            c.close()
        return None

    # ---- restore from the cloud copy (e.g. after reinstalling this PC) ------------------------------
    def restore_from_cloud(self, cloud: "CloudClient") -> None:
        if self._meta("cloud_restored"):
            return
        c = self._conn()
        try:
            has_rules = c.execute("SELECT 1 FROM rules LIMIT 1").fetchone() is not None
        finally:
            c.close()
        if has_rules:
            self._set_meta("cloud_restored", "1")
            return
        try:
            resp = cloud.session.get(cloud._sibling("learn"), params={"store_id": self.cfg.store_id, "limit": 200},
                                     timeout=CLOUD_TIMEOUT_SEC)
            if resp.status_code != 200:
                return
            n = 0
            for m in resp.json().get("mappings", []):
                if m.get("kind") == "text_replace" and str(m.get("source_key", "")).startswith("medications[0].sig::"):
                    self._bump_rule("sig_fix_any", norm_sig(m["source_key"].split("::", 1)[1]), m["target_value"],
                                    hits=int(m.get("hit_count") or 1))
                    n += 1
            self._set_meta("cloud_restored", "1")
            if n:
                self.log.info("Learning restored from the cloud copy: %d sig rule(s)", n)
        except Exception as exc:
            self.log.debug("Cloud learning restore skipped: %s", exc)

    def report(self) -> str:
        c = self._conn()
        try:
            one = lambda q: c.execute(q).fetchone()[0]
            n_corr = one("SELECT COUNT(*) FROM corrections")
            n_fix = one("SELECT COUNT(*) FROM rules WHERE kind='sig_fix'")
            n_any = one("SELECT COUNT(*) FROM rules WHERE kind='sig_fix_any'")
            n_rx = one("SELECT COALESCE(SUM(n),0) FROM usage")
            n_drugs = one("SELECT COUNT(DISTINCT drug_id) FROM usage")
            lines = [
                f"PharmFlow learning report | {self.path.name}",
                f"  corrections remembered   : {n_corr}",
                f"  sig rules (drug-specific): {n_fix}",
                f"  sig rules (hint only)    : {n_any}",
                f"  finished Rx absorbed     : {n_rx} ({n_drugs} drugs)",
                f"  auto-apply after {self.cfg.sig_apply_min_hits} identical fixes "
                f"({'OFF - hints only' if self.cfg.sig_apply_min_hits <= 0 else 'on'})",
                "", "Strongest sig rules (drug id | wrong sig -> right sig):",
            ]
            for r in c.execute("SELECT key, target, hits FROM rules WHERE kind='sig_fix' ORDER BY hits DESC LIMIT 15"):
                lines.append(f"  x{r['hits']}  {r['key']}  ->  {r['target']}")
            return "\n".join(lines) + "\n"
        finally:
            c.close()


FIELD_COLUMNS = [("pat_id", "rx_pat_id"), ("doc_id", "rx_doc_id"), ("drug_id", "rx_drug_id"),
                 ("qty", "rx_qty"), ("refills", "rx_refills"), ("sig", "rx_sig")]


# ---------------------------------------------------------------------------
# Shadow report: what PharmFlow planned vs what staff entered (the go-live check)
# ---------------------------------------------------------------------------


def field_matches(planned: Dict[str, Any], actual: Dict[str, Any], rx_schema: Dict[str, str]) -> Dict[str, bool]:
    return {p: _norm(p, planned.get(p)) == _norm(p, actual.get(a))
            for p, a in FIELD_COLUMNS if rx_schema.get(a)}


def _norm(field: str, value: Any) -> str:
    text = "" if value is None else str(value).strip()
    if field in ("qty", "refills"):
        try:
            return f"{float(text):g}"
        except ValueError:
            return text
    return " ".join(text.upper().split())


def shadow_report(cfg: AgentConfig, out_path: Path) -> int:
    log = setup_logging(cfg.agent_version)
    store = LocalStore(SQLITE_PATH, log)
    decisions = store.load_decisions()
    if not decisions:
        print("No shadow decisions recorded yet. Run `python flow.py` in SHADOW mode first.")
        return 1

    auto = [d for d in decisions if d["action"] == "AUTO"]
    reasons: Dict[str, int] = {}
    for d in decisions:
        for issue in json.loads(d["issues"]):
            reasons[issue] = reasons.get(issue, 0) + 1

    lines = [
        f"PharmFlow shadow report | {dt.datetime.now():%Y-%m-%d %H:%M} | host={socket.gethostname()}",
        "",
        f"Pending prescriptions seen : {len(decisions)}",
        f"  would be AUTOMATIC       : {len(auto)}  ({len(auto) / len(decisions):.1%})",
        f"  would go to a human      : {len(decisions) - len(auto)}",
    ]
    for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"      - {reason}: {n}")

    fields = [("pat_id", "rx_pat_id"), ("doc_id", "rx_doc_id"), ("drug_id", "rx_drug_id"),
              ("qty", "rx_qty"), ("refills", "rx_refills"), ("sig", "rx_sig")]
    usable = [(p, a) for p, a in fields if cfg.rx_schema.get(a)]
    verdict_ok = False

    if not cfg.rx_schema["rx_table"] or not usable:
        lines += ["", "No [RxSchema] configured: cannot compare with what staff entered.",
                  "Add rx_table and the rx_* columns (see config.ini.example), then re-run."]
    else:
        db = KrollDB(cfg, log)
        compared = missing = 0
        stats = {p: [0, 0] for p, _ in usable}   # field -> [matches, total]
        examples: List[str] = []
        for d in auto:
            planned = json.loads(d["planned"])
            planned["pending_rx_id"] = d["pending_rx_id"]
            actual = db.fetch_actual_rx(planned)
            if actual is None:
                break
            if not actual:
                missing += 1
                continue
            compared += 1
            for p, a in usable:
                stats[p][1] += 1
                if _norm(p, planned.get(p)) == _norm(p, actual.get(a)):
                    stats[p][0] += 1
                elif len(examples) < 25:
                    examples.append(f"PendingRxId={d['pending_rx_id']} field={p} planned={planned.get(p)!r} actual={actual.get(a)!r}")
        db.close()

        lines += ["", f"Compared against staff entries : {compared} (not yet entered in Kroll: {missing})", "",
                  "Field match rate (automatic decisions only):"]
        worst = 1.0
        for p, _ in usable:
            m, t = stats[p]
            rate = m / t if t else 0.0
            worst = min(worst, rate) if t else worst
            lines.append(f"  {p:<9} {rate:>7.2%}   ({m}/{t})")
        if examples:
            lines += ["", "Mismatch examples (IDs/values only, no names):"] + [f"  {e}" for e in examples]

        auto_rate = len(auto) / len(decisions)
        checks = [
            (compared >= cfg.go_live_min_samples, f"at least {cfg.go_live_min_samples} compared (have {compared})"),
            (worst >= cfg.go_live_min_match, f"every field >= {cfg.go_live_min_match:.1%} (worst {worst:.2%})"),
            (auto_rate >= cfg.go_live_min_auto, f"automatic rate >= {cfg.go_live_min_auto:.0%} (have {auto_rate:.1%})"),
        ]
        verdict_ok = all(ok for ok, _ in checks)
        lines += ["", "GO-LIVE CHECKS"] + [f"  [{'PASS' if ok else 'FAIL'}] {text}" for ok, text in checks]
        lines += ["", "VERDICT: " + ("READY for a supervised pilot" if verdict_ok else "NOT READY - keep shadowing / tweak rules")]
        lines += ["Note: 'sig' differences are often legitimate staff edits - review the examples before tuning."]

    text = "\n".join(lines) + "\n"
    out_path.write_text(text, encoding="utf-8")
    print(text)
    print(f"Saved to {out_path} (no patient names)")
    return 0 if verdict_ok else 3


SIG_STYLE_VARIANTS: Dict[str, List[str]] = {
    "OD": ["OD", "QD", "DY", "ONCE DY", "DAILY", "ONCE DAILY", "ONCE A DAY", "ONCE PER DAY", "EVERY DAY", "1 TIME DAILY"],
    "BID": ["BID", "TWICE DAILY", "TWICE A DAY", "TWICE PER DAY", "2 TIMES DAILY", "2 TIMES A DAY"],
    "TID": ["TID", "THREE TIMES DAILY", "THREE TIMES A DAY", "3 TIMES DAILY", "3 TIMES A DAY"],
    "QID": ["QID", "FOUR TIMES DAILY", "FOUR TIMES A DAY", "4 TIMES DAILY", "4 TIMES A DAY"],
    "QHS": ["QHS", "HS", "AT BEDTIME", "AT NIGHT", "NIGHTLY", "EVERY NIGHT"],
    "QAM": ["QAM", "EVERY MORNING", "IN THE MORNING", "EACH MORNING"],
    "QPM": ["QPM", "EVERY EVENING", "IN THE EVENING", "EACH EVENING"],
    "PRN": ["PRN", "AS NEEDED", "WHEN NEEDED", "IF NEEDED"],
    "PO": ["PO", "BY MOUTH", "ORALLY"],
    "TAB": ["TABLETS", "TABLET", "TABS", "TAB"],
    "CAP": ["CAPSULES", "CAPSULE", "CAPS", "CAP"],
    "WITH FOOD": ["WITH FOOD", "WITH MEALS", "C MEALS"],
    "APPLY": ["APPLY", "APP"],
    "INHALE": ["INHALE", "INH"],
    "INSTILL": ["INSTILL", "INS"],
    "TO AFFECTED AREA": ["TO AFFECTED AREA", "AFFECTED AREA", "AA"],
    "BOTH EYES": ["BOTH EYES", "EACH EYE", "OU"],
    "PUFF": ["PUFFS", "PUFF", "PFS"],
}


_SIG_VARIANTS_LONGEST_FIRST = sorted(((v, c) for c, vs in SIG_STYLE_VARIANTS.items() for v in vs), key=lambda x: -len(x[0]))


RECENT_MONTHS = 12        # sigs typed in the last year count extra ...
RECENT_DAYS = 60          # ... and what was typed in the last 60 days counts the most, so the style follows how the pharmacy writes TODAY
W_YEAR, W_NOW = 4, 15     # weight = all-time count + 4 x (last 12 months) + 15 x (last 60 days)


# ---------------------------------------------------------------------------
# Sig style learning: how this pharmacy writes sigs (counted in SQL, sent to table sig_style)
# ---------------------------------------------------------------------------


def read_sig_history(cur, rx: Dict[str, str]) -> List[Any]:
    """Every sig the pharmacy ever finished (used at least 5 times), counted inside SQL Server: the whole history, but the last year
    counts more and the last 60 days counts most. Returns (sig, weight, uses_in_last_60_days) triples."""
    sg = f"CAST([{rx['rx_sig']}] AS varchar(300))"
    try:
        if rx.get("rx_created"):
            c = f"[{rx['rx_created']}]"
            yr = f"SUM(CASE WHEN {c} >= DATEADD(month, -{RECENT_MONTHS}, GETDATE()) THEN 1 ELSE 0 END)"
            now = f"SUM(CASE WHEN {c} >= DATEADD(day, -{RECENT_DAYS}, GETDATE()) THEN 1 ELSE 0 END)"
        else:
            yr = now = "CAST(0 AS int)"
        cur.execute(f"SELECT TOP 8000 {sg}, COUNT(*), {yr}, {now} FROM {rx['rx_table']} WITH (NOLOCK) WHERE [{rx['rx_sig']}] IS NOT NULL "
                    f"AND LEN({sg}) > 2 GROUP BY {sg} HAVING COUNT(*) >= 5 ORDER BY COUNT(*) + {W_YEAR} * {yr} + {W_NOW} * {now} DESC")
        rows = [(str(a), int(n), int(y or 0), int(w or 0)) for a, n, y, w in cur.fetchall()]
        if rows:
            return [(text, n + W_YEAR * y + W_NOW * w, w) for text, n, y, w in rows]
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("pharmflow").warning("Whole-history sig count failed (%s); reading the newest 30000 instead", exc)
    order = rx.get("rx_id") or rx["rx_created"]
    cur.execute(f"SELECT TOP 30000 [{rx['rx_sig']}] FROM {rx['rx_table']} WITH (NOLOCK) WHERE [{rx['rx_sig']}] IS NOT NULL ORDER BY [{order}] DESC")
    return [(x[0], 1, 0) for x in cur.fetchall()]


def learn_sig_style(sigs: List[Any]) -> Dict[str, Any]:
    """Count, per concept, which spelling the pharmacy's finished sigs use. Items are sig strings or (sig, weight) pairs.
    Pure function (no database)."""
    items = [(str(x[0] or "").strip(), int(x[1]), int(x[2]) if len(x) > 2 else 0) if isinstance(x, tuple) else (str(x or "").strip(), 1, 0) for x in sigs]
    items = [(t, w, r) for t, w, r in items if len(t) >= 3 and w > 0]
    recent_pat: Dict[str, int] = {}
    counts: Dict[str, Dict[str, int]] = {k: {v: 0 for v in vs} for k, vs in SIG_STYLE_VARIANTS.items()}
    take = upper = total = code_n = 0
    code_rows = code_po_n = 0
    tf = {"dot_sp": r"(?i)\bAT \d{1,2}(?::\d\d)? ?[AP]\.M\.", "plain": r"(?i)\bAT \d{1,2}(?::\d\d)?[AP]M\b", "sp": r"(?i)\bAT \d{1,2}(?::\d\d)? [AP]M\b"}
    tcount = {k: 0 for k in tf}
    df = {"fd": r"\bF ?\d+[DW]\b", "f_days": r"\bF \d+ (?:DAYS?|WEEKS?)\b", "x": r"\bX ?\d+ ?[DW]\b"}   # F7D / F 7 DAYS / X 7D
    dcount = {k: 0 for k in df}
    pat_counts: Dict[str, int] = {}
    wc: Dict[str, int] = {}
    for text, w, recent_n in items:
        total += w
        take += w if re.match(r"(?i)take\b", text) else 0
        upper += w if text == text.upper() else 0
        t = " " + re.sub(r"[^A-Z0-9/ ]+", " ", text.upper()) + " "
        for v, code in _SIG_VARIANTS_LONGEST_FIRST:                 # longest first across all codes: "TWICE DAILY" before "DAILY"
            pat = " " + v + " "
            n = t.count(pat)
            if n:
                counts[code][v] += n * w
                t = t.replace(pat, "  ")
        if re.search(r"(?i)\bT\s?\d+(?:\.\d+)?\s?[TC]\b", text):
            code_n += w
        if re.search(r"(?i)^\s*T\s?\d+(?:\.\d+)?\s?[TC]\b", text):
            code_rows += w
            code_po_n += w if re.search(r"(?i)\bPO\b", text) else 0
        for k, rx_ in tf.items():
            if re.search(rx_, text):
                tcount[k] += w
        up = text.upper()
        for k, rx_ in df.items():
            if re.search(rx_, up):
                dcount[k] += w
        norm = re.sub(r"\s+", " ", text.upper())
        pk = re.sub(r"\d+(?:\.\d+)?", "#", norm)[:80]
        pat_counts[pk] = pat_counts.get(pk, 0) + w
        if recent_n:
            recent_pat[pk] = recent_pat.get(pk, 0) + recent_n
        if len(norm) <= 120:
            wc[norm] = wc.get(norm, 0) + w
    forms = {}
    for code, c in counts.items():
        best = max(c.items(), key=lambda kv: kv[1])
        if best[1] >= 15:                                             # enough evidence to trust the pharmacy's habit
            forms[code] = best[0]
    # the exact sigs used most (weighted towards the last year). Rare sigs never get here: the SQL keeps only sigs used >= 5 times.
    common = [{"s": k, "n": n} for k, n in sorted(wc.items(), key=lambda kv: -kv[1])[:600] if n >= 5]
    best_time = max(tcount.items(), key=lambda kv: kv[1]) if any(tcount.values()) else ("plain", 0)
    return {"forms": forms, "take": (take / total) > 0.5 if total else False, "upper": (upper / total) > 0.5 if total else True, "samples": total,
            "code": (code_n / total) > 0.3 if total else False,           # Kroll shorthand: T3T = take 3 tablets
            "code_po": (code_po_n / code_rows) > 0.5 if code_rows else False,   # "T3T PO QD" rather than "T3T QD"
            "time": best_time[0],
            "dur": max(dcount.items(), key=lambda kv: kv[1])[0] if any(dcount.values()) else "x",   # how "for 7 days" is written
            "common": common,
            "recent": [{"p": k, "n": n} for k, n in sorted(recent_pat.items(), key=lambda kv: -kv[1])[:40]],   # what staff typed in the last 60 days
            "top": [{"p": k, "n": n} for k, n in sorted(pat_counts.items(), key=lambda kv: -kv[1])[:60]]}
