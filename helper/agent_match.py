"""Agent part: matching a fax to Kroll.

  Patient matching   fax patient -> ACTIVE Kroll patient: DOB first (+name, address tie-break), else name + address
  Fax enrichment     enrich_fax: doctor by licence/name/clinic contact; drug picks (_enrich_drug): the patient's own
                     product (also through Health Canada's generic), else the pharmacy's usual product; split doses
"""
from __future__ import annotations
import datetime as dt
import logging
import logging.handlers
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from agent_base import jsonable
from agent_kroll import KrollDB


# ---------------------------------------------------------------------------
# Patient matching: fax patient -> active Kroll patient (DOB first, else name + address)
# ---------------------------------------------------------------------------


def split_patient_name(full: str) -> Tuple[str, str]:
    """'Last, First' or 'First Middle Last' -> (first, last). Empty strings when it cannot be split."""
    text = " ".join(str(full or "").replace(".", " ").split())
    if not text:
        return "", ""
    if "," in text:
        last, _, first = text.partition(",")
        return first.strip().split(" ")[0] if first.strip() else "", last.strip()
    parts = text.split(" ")
    return (parts[0], parts[-1]) if len(parts) > 1 else ("", parts[0])


def find_finished_rx(conn, rx: Dict[str, str], pushed: Dict[str, Any], since: dt.datetime,
                     schema: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """Find the Rx staff finished in Kroll for a fax that was pushed (read-only SELECTs).
    Patient = name + date of birth in dbo.Pat; Rx = that patient + the pushed DIN, filled on/after `since`.
    Returns None when nothing matches yet, else {rx_sig, rx_qty, rx_refills}."""
    first, last = split_patient_name(pushed.get("patient"))
    dob = str(pushed.get("dob") or "")[:10]
    din = "".join(ch for ch in str(pushed.get("din") or "") if ch.isdigit())
    if not (last and dob and din and rx.get("rx_table") and rx.get("rx_pat_id") and rx.get("rx_sig") and rx.get("rx_created")):
        return None
    cur = conn.cursor()
    try:
        sc = schema or {}
        cur.execute(f"SELECT TOP 5 {sc.get('pat_id', 'ID')} FROM {sc.get('pat_table', 'dbo.Pat')} WITH (NOLOCK) "
                    f"WHERE {sc.get('pat_last', 'LastName')} = ? AND {sc.get('pat_first', 'FirstName')} LIKE ? "
                    f"AND CAST({sc.get('pat_dob', 'Birthday')} AS date) = ?", (last, (first or "") + "%", dob))
        pat_ids = [r[0] for r in cur.fetchall()]
        if not pat_ids:
            return None
        cols = [f"{rx[k]} AS {k}" for k in ("rx_sig", "rx_qty", "rx_refills") if rx.get(k)]
        marks = ",".join("?" for _ in pat_ids)
        cur.execute(f"SELECT TOP 1 {', '.join(cols)} FROM {rx['rx_table']} WITH (NOLOCK) "
                    f"WHERE {rx['rx_pat_id']} IN ({marks}) AND LTRIM(RTRIM(DIN)) = ? AND {rx['rx_created']} >= ? "
                    f"ORDER BY {rx['rx_created']} DESC", (*pat_ids, din.zfill(8), since))
        row = cur.fetchone()
        if row is None:
            return None
        return {c[0]: jsonable(v) for c, v in zip(cur.description, row)}
    finally:
        cur.close()


def _iso_date(text: Any) -> str:
    """'1943-01-14', '14/01/1943', 'Jan 14, 1943' ... -> '1943-01-14' ('' if unreadable)."""
    raw = str(text or "").strip()[:20]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y"):
        try:
            return dt.datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _name_key(text: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]+", " ", t)).strip()


def name_score(fax_name: str, first: str, last: str) -> float:
    """0..1 how well the name read from the fax fits a Kroll patient (handles typos, swapped order, nicknames in brackets)."""
    import difflib
    a = _name_key(fax_name)
    f, l = _name_key(first), _name_key(last)
    if not a or not (f or l):
        return 0.0
    seq = max(difflib.SequenceMatcher(None, a, f"{f} {l}").ratio(), difflib.SequenceMatcher(None, a, f"{l} {f}").ratio())
    toks = a.split()
    parts = [x for x in (f, l) if x]
    cover = sum(max(difflib.SequenceMatcher(None, p, t).ratio() for t in toks) for p in parts) / len(parts)
    return round(max(seq, cover), 3)


def _name_parts_score(fax_name: str, first: str, last: str) -> float:
    """Tie-breaker: how exactly the whole Kroll name appears in the fax name (extra middle names on the fax are fine)."""
    import difflib
    toks = _name_key(fax_name).split()
    f, l = _name_key(first), _name_key(last)
    if not toks or not l:
        return 0.0
    lb = max(difflib.SequenceMatcher(None, l, t).ratio() for t in toks)
    fb = max((difflib.SequenceMatcher(None, f, t).ratio() for t in toks), default=0.0) if f else 0.5
    return round(0.6 * lb + 0.4 * fb, 3)


def _postal(text: Any) -> str:
    m = re.search(r"[A-Za-z]\d[A-Za-z]\s*-?\s*\d[A-Za-z]\d", str(text or ""))
    return re.sub(r"[^A-Z0-9]", "", m.group(0).upper()) if m else ""


def _phone10(text: Any) -> str:
    d = re.sub(r"\D", "", str(text or ""))
    return d[-10:] if len(d) >= 10 else ""


def addr_score(fax_addr: Any, street: Any, city: Any = "", postal: Any = "") -> float:
    """0..1 how well an address read from the fax fits a Kroll address: postal code, street number, street name."""
    import difflib
    fa = str(fax_addr or "")
    if not fa.strip():
        return 0.0
    score = 0.0
    fp, kp_ = _postal(fa), _postal(postal) or _postal(street)
    if fp and kp_:
        score += 0.5 if fp == kp_ else (0.15 if fp[:3] == kp_[:3] else 0.0)
    fnum = re.search(r"\b(\d+[A-Za-z]?)\b", re.sub(_POSTAL_RE, " ", fa))
    knum = re.search(r"\b(\d+[A-Za-z]?)\b", str(street or ""))
    fwords = [w for w in _name_key(re.sub(_POSTAL_RE, " ", fa)).split() if len(w) > 2 and w not in ("street", "avenue", "road", "drive", "unit", "apt", "suite", "ontario", "canada")]
    kwords = [w for w in _name_key(street).split() if len(w) > 2 and w not in ("street", "avenue", "road", "drive", "unit", "apt", "suite")]
    if fnum and knum and fnum.group(1).lower() == knum.group(1).lower():
        score += 0.25
    if fwords and kwords:
        score += 0.25 * max(difflib.SequenceMatcher(None, a, b).ratio() for a in fwords for b in kwords)
    return round(min(score, 1.0), 3)


_POSTAL_RE = r"[A-Za-z]\d[A-Za-z]\s*-?\s*\d[A-Za-z]\d"


def _pat_extra(db: "KrollDB", cur, ids: List[Any]) -> Dict[Any, Tuple[str, str, str, str]]:
    """{pat_id: (address1, city, postal, birthday ISO)} for a few patients (read-only)."""
    s = db.cfg.schema
    cols = db.columns(s["pat_table"]) if hasattr(db, "columns") else {}
    sel = [f"[{cols[c]}]" if c in cols else "NULL" for c in ("ADDRESS1", "CITY", "POSTAL")]
    out: Dict[Any, Tuple[str, str, str, str]] = {}
    if not ids:
        return out
    marks = ",".join("?" for _ in ids)
    cur.execute(f"SELECT {s['pat_id']}, {', '.join(sel)}, {s['pat_dob']} FROM {s['pat_table']} WITH (NOLOCK) WHERE {s['pat_id']} IN ({marks})", tuple(ids))
    for r in cur.fetchall():
        b = r[4]
        out[r[0]] = (str(r[1] or ""), str(r[2] or ""), str(r[3] or ""), b.date().isoformat() if hasattr(b, "date") else str(b or "")[:10])
    return out


def _resolve_without_dob(db: "KrollDB", script: Dict[str, Any], out: Dict[str, Any]) -> Dict[str, Any]:
    """No (usable) date of birth on the fax: find the patient from the NAME and the ADDRESS together, active profiles only.
    Family members share an address, so an address alone is never enough: the name has to fit too."""
    s = db.cfg.schema
    patient = script.get("patient") or {}
    fax_name = str(patient.get("full_name") or "")
    fax_addr = str(patient.get("address") or "")
    if not (fax_name.strip() or fax_addr.strip()) or not s.get("pat_table"):
        return out
    act = db.active_clause(s["pat_table"]) if hasattr(db, "active_clause") else ""
    cols = db.columns(s["pat_table"]) if hasattr(db, "columns") else {}
    ids: List[Any] = []
    cur = db.ensure().cursor()
    try:
        first, last = split_patient_name(fax_name)
        if last:
            cur.execute(f"SELECT TOP 60 {s['pat_id']} FROM {s['pat_table']} WITH (NOLOCK) WHERE {s['pat_last']} LIKE ?{act}", (last[:3] + "%",))
            ids += [r[0] for r in cur.fetchall()]
        fp = _postal(fax_addr)
        if fp and "POSTAL" in cols:
            cur.execute(f"SELECT TOP 60 {s['pat_id']} FROM {s['pat_table']} WITH (NOLOCK) WHERE REPLACE([{cols['POSTAL']}], ' ', '') = ?{act}", (fp,))
            ids += [r[0] for r in cur.fetchall()]
        ids = list(dict.fromkeys(ids))[:100]
        if not ids:
            return out
        marks = ",".join("?" for _ in ids)
        cur.execute(f"SELECT {s['pat_id']}, {s['pat_first']}, {s['pat_last']} FROM {s['pat_table']} WITH (NOLOCK) WHERE {s['pat_id']} IN ({marks})", tuple(ids))
        people = cur.fetchall()
        extra = _pat_extra(db, cur, [r[0] for r in people])
    finally:
        cur.close()
    scored = []
    for r in people:
        a1, city, postal, bday = extra.get(r[0], ("", "", "", ""))
        ns = name_score(fax_name, str(r[1] or ""), str(r[2] or "")) if fax_name.strip() else 0.0
        ad = addr_score(fax_addr, a1, city, postal) if fax_addr.strip() else 0.0
        scored.append((ns, ad, r, bday))
    # accepted only when the name fits AND (the address fits, or there is no address on the fax and the name is near exact)
    def ok(x):
        ns, ad, _, _ = x
        if ad >= 0.7 and ns >= 0.5:
            return True
        if ns >= 0.9 and (ad >= 0.4 or not fax_addr.strip()):
            return True
        return False
    good = sorted([x for x in scored if ok(x)], key=lambda x: -(x[0] + x[1]))
    if not good:
        best = sorted(scored, key=lambda x: -(x[0] + x[1]))[:3]
        if best and best[0][0] >= 0.4 and best[0][0] + best[0][1] >= 0.9:
            ns, ad, r, bday = best[0]
            out.update({"status": "ambiguous", "pat_id": r[0], "first": str(r[1] or "").strip().title(), "last": str(r[2] or "").strip().title(),
                        "score": round(max(ns, ad), 3), "n_dob": 0, "dob": bday, "matched_by": "name+address",
                        "candidates": [{"first": str(x[2][1] or "").strip().title(), "last": str(x[2][2] or "").strip().title(), "score": round(x[0], 3)} for x in best]})
        return out
    ns, ad, r, bday = good[0]
    gap = ns - good[1][0] if len(good) > 1 else 1.0       # does the NAME tell the candidates apart (family at one address)?
    status = "exact" if (ns >= 0.95 and gap >= 0.1) else ("corrected" if gap >= 0.1 else "ambiguous")
    by = "address" if (ns < 0.9 and ad >= 0.7) else ("name+address" if ad >= 0.4 else "name")
    out.update({"status": status, "pat_id": r[0], "first": str(r[1] or "").strip().title(), "last": str(r[2] or "").strip().title(),
                "score": round(max(ns, ad), 3), "n_dob": 0, "dob": bday, "matched_by": by,
                "candidates": [{"first": str(x[2][1] or "").strip().title(), "last": str(x[2][2] or "").strip().title(), "score": round(x[0], 3)} for x in good[:3]]})
    return out


def resolve_patient(db: "KrollDB", script: Dict[str, Any]) -> Dict[str, Any]:
    """Find the REAL Kroll patient for a fax when the name on it may be misspelt: everyone with that date of birth,
    best name fit wins. status: exact | corrected | ambiguous | none. Read-only. Never raises."""
    out: Dict[str, Any] = {"status": "none", "pat_id": None, "first": "", "last": "", "score": 0.0, "n_dob": 0, "dob_swapped": False}
    try:
        s = db.cfg.schema
        patient = script.get("patient") or {}
        fax_name = str(patient.get("full_name") or "")
        dob = _iso_date(patient.get("dob"))
        if not (s.get("pat_table") and s.get("pat_dob")):
            return out
        if not dob:
            return _resolve_without_dob(db, script, out)
        dates = [(dob, False)]
        y, m, d = dob.split("-")
        if int(d) <= 12 and m != d:                       # day and month may be read the wrong way round
            dates.append((f"{y}-{d}-{m}", True))
        cur = db.ensure().cursor()
        try:
            for iso, swapped in dates:
                act = db.active_clause(s["pat_table"]) if hasattr(db, "active_clause") else ""   # active profiles only
                cur.execute(f"SELECT TOP 50 {s['pat_id']}, {s['pat_first']}, {s['pat_last']} FROM {s['pat_table']} WITH (NOLOCK) "
                            f"WHERE CAST({s['pat_dob']} AS date) = ?{act}", (iso,))
                rows = cur.fetchall()
                if not rows:
                    continue
                scored = sorted(((name_score(fax_name, str(r[1] or ""), str(r[2] or "")), r) for r in rows), key=lambda x: -x[0])
                best, row = scored[0]
                second = scored[1][0] if len(scored) > 1 else 0.0
                tie_broken = False
                if len(scored) > 1 and best - second < 0.05 and best >= 0.85:
                    # Several patients fit equally: prefer the one whose WHOLE name is on the fax, then the one the
                    # pharmacy has actually been dispensing for (duplicate / old records have no recent Rx).
                    tied = [x for x in scored if best - x[0] < 0.05]
                    tied.sort(key=lambda x: -_name_parts_score(fax_name, str(x[1][1] or ""), str(x[1][2] or "")))
                    top, nxt = tied[0], tied[1]
                    if _name_parts_score(fax_name, str(top[1][1] or ""), str(top[1][2] or "")) - \
                            _name_parts_score(fax_name, str(nxt[1][1] or ""), str(nxt[1][2] or "")) >= 0.1:
                        row, best, second, tie_broken = top[1], top[0], 0.0, True
                    elif str(patient.get("address") or "").strip() and hasattr(db, "columns"):
                        # same DOB, near-identical names: the address on the fax decides
                        ex = _pat_extra(db, cur, [x[1][0] for x in tied[:4]])
                        ads = sorted(((addr_score(patient.get("address"), *ex.get(x[1][0], ("", "", ""))[:3]), x) for x in tied[:4]), key=lambda a: -a[0])
                        if ads[0][0] >= 0.6 and ads[0][0] - (ads[1][0] if len(ads) > 1 else 0) >= 0.3:
                            row, best, second, tie_broken = ads[0][1][1], ads[0][1][0], 0.0, True
                    if not tie_broken:
                        r = db.cfg.rx_schema
                        if r.get("rx_table") and r.get("rx_pat_id"):
                            counts = []
                            for sc, cand in tied[:4]:
                                cur.execute(f"SELECT COUNT(*) FROM {r['rx_table']} WITH (NOLOCK) WHERE [{r['rx_pat_id']}] = ?"
                                            + (f" AND [{r['rx_created']}] >= DATEADD(month, -18, GETDATE())" if r.get("rx_created") else ""),
                                            (cand[0],))
                                counts.append((int(cur.fetchone()[0]), sc, cand))
                            counts.sort(key=lambda x: -x[0])
                            if counts[0][0] > 0 and counts[0][0] >= 2 * max(counts[1][0], 1) - 1 and counts[0][0] > counts[1][0]:
                                row, best, second, tie_broken = counts[0][2], counts[0][1], 0.0, True
                out.update({"n_dob": len(rows), "dob_swapped": swapped, "score": best, "tie_broken": tie_broken, "dob": iso, "matched_by": "dob",
                            "pat_id": row[0], "first": str(row[1] or "").strip().title(), "last": str(row[2] or "").strip().title(),
                            "candidates": [{"first": str(x[1][1] or "").strip().title(), "last": str(x[1][2] or "").strip().title(),
                                            "score": x[0]} for x in scored[:3]]})
                if swapped and best < 0.6:                # a swapped date needs a clearly matching name
                    out.update({"status": "none", "pat_id": None, "first": "", "last": ""})
                    continue
                if best >= 0.85 and best - second >= 0.05:
                    out["status"] = "exact"
                elif (len(rows) == 1 and best >= 0.4) or (best >= 0.6 and best - second >= 0.15):
                    out["status"] = "corrected"
                else:
                    out["status"] = "ambiguous"
                break
            if out["status"] == "none":              # nobody with that date of birth fits: try the name + address
                return _resolve_without_dob(db, script, out)
            return out
        finally:
            cur.close()
    except Exception:  # noqa: BLE001
        pass
    return out


# How the pharmacy writes sigs, learned from the prescriptions it already finished in Kroll. Every code below can be
# written several ways ("OD", "DAILY", "ONCE DAILY"...); the way this pharmacy uses most is what Intake types.
# ---------------------------------------------------------------------------
# Fax enrichment: doctor and drug picks for one fax (kroll_enrich)
# Drug order: the fax DIN if it is a Kroll product, else the patient's own product (by name or by Health Canada's
# generic), else the product this pharmacy dispenses most. Doses with no single product are split (dose_splits).
# ---------------------------------------------------------------------------


def enrich_fax(db: "KrollDB", script: Dict[str, Any], kp: Dict[str, Any]) -> Dict[str, Any]:
    """Check one OCR'd prescription against Kroll and say what Kroll knows: the doctor (by licence, else by name), the
    drug products (DIN candidates, which one this patient had before), and the patient's last Rx of it. Read-only.
    `fills` holds only the SAFE gap-fills (a missing licence found by name, a missing DIN with one clear product).
    Dose / quantity / refills are never changed: the last Rx is only shown as a suggestion. Never raises."""
    out: Dict[str, Any] = {"doctor": {"status": "none"}, "drug": {"candidates": [], "pick": None, "reason": ""},
                           "last_rx": None, "fills": {}}
    try:
        s = db.cfg.schema
        doc = script.get("prescriber") or {}
        cur = db.ensure().cursor()
        try:
            # ---- doctor
            lic = "".join(ch for ch in str(doc.get("license_number") or "") if ch.isalnum())
            fax_first, fax_last = split_patient_name(re.sub(r"\b(dr|md|doctor|m\.d)\b\.?", " ", str(doc.get("name") or ""), flags=re.I))
            ids: List[Any] = []
            how = ""
            dact = db.active_clause(s["doc_table"]) if (hasattr(db, "active_clause") and s.get("doc_table")) else ""
            dcols = db.columns(s["doc_table"]) if (hasattr(db, "columns") and s.get("doc_table")) else {}
            lic_cols = [dcols[c] for c in ("LICENCE1", "LICENCE2", "LICENSE1", "LICENSE2") if c in dcols]
            if lic and s.get("doc_table"):
                conds, params = [], []
                if s.get("lic_table") and s.get("lic_num"):
                    conds.append(f"{s['doc_id']} IN (SELECT {s['lic_doc_id']} FROM {s['lic_table']} WITH (NOLOCK) WHERE {s['lic_num']} = ?)")
                    params.append(lic)
                for c in lic_cols:
                    conds.append(f"[{c}] = ?")
                    params.append(lic)
                if conds:
                    cur.execute(f"SELECT TOP 3 {s['doc_id']} FROM {s['doc_table']} WITH (NOLOCK) WHERE ({' OR '.join(conds)}){dact}", tuple(params))
                    ids = [r[0] for r in cur.fetchall()]
                    how = "licence"
            if not ids and fax_last and s.get("doc_table") and s.get("doc_last"):
                order = f" ORDER BY [{dcols['LASTUSED']}] DESC" if "LASTUSED" in dcols else ""
                for exact in (True, False):          # exact last name first, then "starts with" (spelling slips)
                    op, val = ("= ?", fax_last) if exact else ("LIKE ?", fax_last[:5] + "%")
                    if not exact and len(fax_last) < 5:
                        break
                    q = f"SELECT TOP 6 {s['doc_id']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_last']} {op}"
                    prm: Tuple[Any, ...] = (val,)
                    if fax_first and s.get("doc_first"):
                        q += f" AND LEFT({s['doc_first']}, 1) = ?"
                        prm = (val, fax_first[:1])
                    cur.execute(q + dact + order, prm)
                    ids = [r[0] for r in cur.fetchall()]
                    how = "name"
                    if ids:
                        break
            # Name wrong / not found, or several doctors share it: the clinic's phone, fax and address on the fax decide.
            dc = db.doc_contact_table() if (hasattr(db, "doc_contact_table") and s.get("doc_table")) else None
            fax_phones = [x for x in (_phone10(doc.get("phone")), _phone10(doc.get("fax"))) if x]
            fax_addr = str(doc.get("address") or "")
            by_addr = False
            if dc and (fax_phones or _postal(fax_addr)) and not (how == "licence" and ids) and (not ids or len(ids) > 1):
                conds, prm2 = [], []
                for ph in fax_phones:
                    for col in (dc["phone"], dc["fax"]):
                        if col:
                            conds.append("REPLACE(REPLACE(REPLACE(REPLACE(REPLACE([%s], '-', ''), ' ', ''), '(', ''), ')', ''), '.', '') LIKE ?" % col)
                            prm2.append("%" + ph)
                if _postal(fax_addr) and dc["postal"]:
                    conds.append("REPLACE([%s], ' ', '') = ?" % dc["postal"])
                    prm2.append(_postal(fax_addr))
                if conds:
                    q = (f"SELECT TOP 8 {s['doc_id']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} IN "
                         f"(SELECT [{dc['doc_id']}] FROM {dc['table']} WITH (NOLOCK) WHERE {' OR '.join(conds)}){dact}")
                    if ids:                                   # narrow the name matches
                        q += f" AND {s['doc_id']} IN ({','.join('?' for _ in ids)})"
                        prm2 += list(ids)
                    cur.execute(q, tuple(prm2))
                    cand = [r[0] for r in cur.fetchall()]
                    if cand and ids and len(cand) < len(ids):
                        ids, how, by_addr = cand, "name", True
                    elif cand and not ids:
                        # nothing matched by name: take the clinic's doctors, best name fit first (a wrong name still resembles)
                        scored_d = []
                        for did in cand:
                            cur.execute(f"SELECT TOP 1 {s['doc_first']}, {s['doc_last']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?", (did,))
                            rr = cur.fetchone()
                            scored_d.append((name_score(fax_last or str(doc.get("name") or ""), "", str(rr[1] or "")) if rr else 0.0, did))
                        scored_d.sort(reverse=True)
                        if len(cand) == 1 and (scored_d[0][0] >= 0.4 or not fax_last):
                            ids, how, by_addr = [scored_d[0][1]], "address", True
                        elif scored_d[0][0] >= 0.5 and (len(scored_d) == 1 or scored_d[0][0] - scored_d[1][0] >= 0.15):
                            ids, how, by_addr = [scored_d[0][1]], "address", True
            # Still several doctors: score each one by how well Kroll's phone / fax / postal code / street fits the fax,
            # take a clear winner, accept doctors that are the same person entered twice (same licence), else list them.
            doc_choices: List[Dict[str, Any]] = []
            if len(ids) > 1 and s.get("doc_table"):
                try:
                    def _lic_of(did: Any) -> str:
                        if s.get("lic_table") and s.get("lic_num"):
                            cur.execute(f"SELECT TOP 1 {s['lic_num']} FROM {s['lic_table']} WITH (NOLOCK) WHERE {s['lic_doc_id']} = ?", (did,))
                            r_ = cur.fetchone()
                            if r_ and str(r_[0] or "").strip():
                                return str(r_[0]).strip()
                        if lic_cols:
                            cur.execute(f"SELECT TOP 1 {', '.join('[' + c + ']' for c in lic_cols)} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?", (did,))
                            r_ = cur.fetchone()
                            return next((str(v).strip() for v in (r_ or ()) if v and str(v).strip()), "")
                        return ""
                    fax_street = re.sub(r"[^a-z0-9 ]", "", fax_addr.split(",")[0].lower()).split()
                    scored: List[Tuple[int, Any, str, str, str]] = []
                    for did in ids[:8]:
                        cur.execute(f"SELECT TOP 1 {s['doc_first']}, {s['doc_last']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?", (did,))
                        rn = cur.fetchone()
                        score = 0
                        if dc:
                            cols = [c_ for c_ in (dc["phone"], dc["fax"], dc["postal"], dc["address"]) if c_]
                            if cols:
                                cur.execute(f"SELECT TOP 5 {', '.join('[' + c_ + ']' for c_ in cols)} FROM {dc['table']} WITH (NOLOCK) WHERE [{dc['doc_id']}] = ?", (did,))
                                for row_ in cur.fetchall():
                                    vals = dict(zip(cols, row_))
                                    kp_ = {_phone10(vals.get(dc["phone"])), _phone10(vals.get(dc["fax"]))} - {""}
                                    score += 3 * len(kp_ & set(fax_phones))
                                    if _postal(fax_addr) and _postal(vals.get(dc["postal"])) == _postal(fax_addr):
                                        score += 2
                                    k_addr = re.sub(r"[^a-z0-9 ]", "", str(vals.get(dc["address"]) or "").lower())
                                    if fax_street and k_addr and all(t_ in k_addr.split() for t_ in fax_street[:2]):
                                        score += 2
                        scored.append((score, did, str(rn[0] or "").strip().title() if rn else "", str(rn[1] or "").strip().title() if rn else "", _lic_of(did)))
                    scored.sort(key=lambda x_: -x_[0])
                    doc_choices = [{"first": x_[2], "last": x_[3], "licence": x_[4], "score": x_[0]} for x_ in scored[:5]]
                    lics = {x_[4] for x_ in scored if x_[4]}
                    if scored[0][0] >= 2 and scored[0][0] > scored[1][0]:
                        ids, how, by_addr = [scored[0][1]], "name", True          # one doctor clearly fits the clinic's contact details
                    elif len(lics) == 1 and all(x_[4] for x_ in scored):
                        ids, how, by_addr = [scored[0][1]], "name", True          # the same doctor entered twice: one licence
                except Exception as exc_:  # noqa: BLE001
                    logging.getLogger("pharmflow").debug("doctor scoring skipped: %s", exc_)
            if len(ids) >= 1 and s.get("doc_table"):
                cur.execute(f"SELECT TOP 1 {s['doc_first']}, {s['doc_last']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?", (ids[0],))
                r = cur.fetchone()
                dfirst, dlast = (str(r[0] or "").strip().title(), str(r[1] or "").strip().title()) if r else ("", "")
                kroll_lic = lic if how == "licence" else ""
                if how in ("name", "address") and len(ids) == 1:
                    if s.get("lic_table") and s.get("lic_num"):
                        cur.execute(f"SELECT TOP 1 {s['lic_num']} FROM {s['lic_table']} WITH (NOLOCK) WHERE {s['lic_doc_id']} = ?", (ids[0],))
                        r2 = cur.fetchone()
                        kroll_lic = str(r2[0] or "").strip() if r2 else ""
                    if not kroll_lic and lic_cols:
                        cur.execute(f"SELECT TOP 1 {', '.join('[' + c + ']' for c in lic_cols)} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?", (ids[0],))
                        r3 = cur.fetchone()
                        kroll_lic = next((str(v).strip() for v in (r3 or ()) if v and str(v).strip()), "")
                name_ok = None
                if fax_last and dlast:
                    name_ok = name_score(fax_last, "", dlast) >= 0.8
                status = "found" if how == "licence" else ("by_address" if (how == "address" or by_addr) and len(ids) == 1 else ("by_name" if len(ids) == 1 else "several"))
                out["doctor"] = {"status": status, "doc_id": ids[0] if len(ids) == 1 or how == "licence" else None,
                                 "first": dfirst, "last": dlast, "licence": kroll_lic, "name_ok": name_ok}
                if status == "several" and doc_choices:
                    out["doctor"]["choices"] = doc_choices
                if how in ("name", "address") and len(ids) == 1 and kroll_lic and not lic:
                    out["fills"]["licence"] = kroll_lic
                if status == "by_address" and dlast and _name_key(fax_last) != _name_key(dlast):     # the name on the fax is wrong: Kroll's is right
                    out["fills"]["doctor_name"] = f"{dfirst} {dlast}".strip()
            # ---- drugs: every medication on the fax, not just the first
            meds_out = []
            for m_ in (script.get("medications") or []):
                try:
                    d_, lr_, fd_ = _enrich_drug(db, cur, m_, kp)
                except Exception as exc:  # noqa: BLE001 - one drug failing must not stop the others
                    db.log.debug("drug lookup failed for %s: %s", m_.get("drug_name"), exc)
                    d_, lr_, fd_ = {"candidates": [], "pick": None, "reason": ""}, None, ""
                meds_out.append({"drug": d_, "last_rx": lr_, "din_fill": fd_})
            out["meds"] = meds_out
            if meds_out:
                out["drug"], out["last_rx"] = meds_out[0]["drug"], meds_out[0]["last_rx"]
                if meds_out[0]["din_fill"]:
                    out["fills"]["din"] = meds_out[0]["din_fill"]
        finally:
            cur.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:80]
    return out


def _drug_sigs(db: "KrollDB", cur, drug_ids: List[Any]) -> List[Dict[str, Any]]:
    """The sigs this pharmacy has actually typed for these Kroll products (last 24 months), most used first."""
    r = db.cfg.rx_schema
    if not drug_ids or not (r.get("rx_table") and r.get("rx_drug_id") and r.get("rx_sig")):
        return []
    try:
        marks = ",".join("?" for _ in drug_ids)
        sg = f"CAST([{r['rx_sig']}] AS varchar(300))"          # the column may be TEXT, which SQL Server cannot GROUP BY
        windows = [f" AND [{r['rx_created']}] >= DATEADD(month, -24, GETDATE())", ""] if r.get("rx_created") else [""]
        for when in windows:                                   # the last 24 months first, then the pharmacy's whole history
            cur.execute(f"SELECT TOP 4 {sg}, COUNT(*) AS n FROM {r['rx_table']} WITH (NOLOCK) "
                        f"WHERE [{r['rx_drug_id']}] IN ({marks}) AND [{r['rx_sig']}] IS NOT NULL AND LEN(CAST([{r['rx_sig']}] AS varchar(300))) > 2{when} "
                        f"GROUP BY {sg} ORDER BY COUNT(*) DESC", tuple(drug_ids))
            got = [{"sig": str(x[0]).strip()[:300], "n": int(x[1])} for x in cur.fetchall()]
            if got:
                return got
        return []
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("pharmflow").debug("drug sigs skipped: %s", exc)
        return []


def split_regimen_report(db: "KrollDB", drug: str, out=print) -> None:
    """Read-only. Shows how staff fill doses that Kroll has no single product for. Prints counts and sig patterns (digits as #) only."""
    ds = db._resolve_drug_schema() or {}
    r = db.cfg.rx_schema
    need = ("drug_table", "drug_id", "drug_name", "drug_strength")
    if not all(ds.get(k) for k in need) or not all(r.get(k) for k in ("rx_table", "rx_pat_id", "rx_drug_id", "rx_created", "rx_sig")):
        out("Drug / Rx table columns are not all known (check [RxSchema] / --discover); cannot run.")
        return
    word = re.sub(r"[^a-z]", "", str(drug).lower())
    if len(word) < 4:
        out("Give the drug name, e.g. --split-test pregabalin")
        return
    gen = f"[{ds['drug_name2']}]" if ds.get("drug_name2") else f"[{ds['drug_name']}]"
    like = f"(d.[{ds['drug_name']}] LIKE ? OR d.{gen} LIKE ?)" if gen != f"[{ds['drug_name']}]" else f"d.[{ds['drug_name']}] LIKE ?"
    lp = (f"%{word}%",) * (2 if gen != f"[{ds['drug_name']}]" else 1)
    rt, dt = r["rx_table"], ds["drug_table"]
    pat, drg, created, sig = (f"[{r[k]}]" for k in ("rx_pat_id", "rx_drug_id", "rx_created", "rx_sig"))
    sid, sstr = f"[{ds['drug_id']}]", f"[{ds['drug_strength']}]"
    cur = db.ensure().cursor()
    try:
        def pat_sig(v: Any) -> str:
            return re.sub(r"\d+(?:\.\d+)?", "#", " ".join(str(v or "").upper().split()))[:70]

        cur.execute(f"SELECT d.{sstr}, COUNT(*) FROM {rt} x WITH (NOLOCK) JOIN {dt} d WITH (NOLOCK) ON d.{sid} = x.{drg} "
                    f"WHERE {like} AND x.{created} >= DATEADD(month, -24, GETDATE()) GROUP BY d.{sstr} ORDER BY COUNT(*) DESC", lp)
        out(f"Strengths of '{word}' filled in the last 24 months (Rx count):")
        for strg, n in cur.fetchall():
            out(f"  {str(strg).strip():>14}  {n}")

        cur.execute(f"SELECT TOP 15 d1.{sstr}, d2.{sstr}, COUNT(*) FROM {rt} a WITH (NOLOCK) "
                    f"JOIN {rt} b WITH (NOLOCK) ON a.{pat} = b.{pat} AND CAST(a.{created} AS date) = CAST(b.{created} AS date) AND a.{drg} < b.{drg} "
                    f"JOIN {dt} d1 WITH (NOLOCK) ON d1.{sid} = a.{drg} JOIN {dt} d2 WITH (NOLOCK) ON d2.{sid} = b.{drg} "
                    f"WHERE {like.replace('d.', 'd1.')} AND {like.replace('d.', 'd2.')} AND a.{created} >= DATEADD(month, -24, GETDATE()) "
                    f"GROUP BY d1.{sstr}, d2.{sstr} ORDER BY COUNT(*) DESC", lp * 2)
        pairs = cur.fetchall()
        out("\nSame patient, same day, two strengths of this drug (a split dose filled as two Rx):")
        for a, b, n in pairs or []:
            out(f"  {str(a).strip():>10} + {str(b).strip():<10}  {n} time(s)")
        if not pairs:
            out("  none found: this pharmacy does not split a dose across two Rx lines")

        cur.execute(f"SELECT TOP 4000 x.{sig} FROM {rt} x WITH (NOLOCK) JOIN {dt} d WITH (NOLOCK) ON d.{sid} = x.{drg} "
                    f"WHERE {like} AND x.{created} >= DATEADD(month, -24, GETDATE()) AND (x.{sig} LIKE '%+%' OR x.{sig} LIKE '% AND %' OR x.{sig} LIKE '%&%') "
                    f"ORDER BY x.{created} DESC", lp)
        counts: Dict[str, int] = {}
        for (sg,) in cur.fetchall():
            k = pat_sig(sg)
            counts[k] = counts.get(k, 0) + 1
        out("\nSigs written for this drug that combine two strengths in ONE Rx ('+' / 'AND'), digits shown as #:")
        for k, n in sorted(counts.items(), key=lambda kv: -kv[1])[:12]:
            out(f"  {n:>5}  {k}")
        if not counts:
            out("  none found")
    finally:
        cur.close()


_PAIR_TTL_SEC = 6 * 3600


def _mg(text: Any) -> Optional[float]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(mcg|mg)\b", str(text or "").lower())
    if not m:
        return None
    return float(m.group(1)) / (1000.0 if m.group(2) == "mcg" else 1.0)


def split_pair_table(db: "KrollDB", word: str) -> Dict[Tuple[float, float], int]:
    """How often (last 24 months) this pharmacy filled two strengths of a drug for the same patient on the same day:
    {(smaller mg, larger mg): count}. This is how staff fill a dose that has no single product. Read-only, cached 6 h."""
    cache = db.__dict__.setdefault("_pair_cache", {})
    hit = cache.get(word)
    if hit and time.time() - hit[0] < _PAIR_TTL_SEC:
        return hit[1]
    table: Dict[Tuple[float, float], int] = {}
    ds = db._resolve_drug_schema() or {}
    r = db.cfg.rx_schema
    if all(ds.get(k) for k in ("drug_table", "drug_id", "drug_name", "drug_strength")) and all(
            r.get(k) for k in ("rx_table", "rx_pat_id", "rx_drug_id", "rx_created")):
        gen = f"[{ds['drug_name2']}]" if ds.get("drug_name2") else f"[{ds['drug_name']}]"
        two = gen != f"[{ds['drug_name']}]"
        like = f"(d.[{ds['drug_name']}] LIKE ? OR d.{gen} LIKE ?)" if two else f"d.[{ds['drug_name']}] LIKE ?"
        lp = (f"%{word}%",) * (2 if two else 1)
        rt, dt = r["rx_table"], ds["drug_table"]
        pat, drg, created = (f"[{r[k]}]" for k in ("rx_pat_id", "rx_drug_id", "rx_created"))
        sid, sstr = f"[{ds['drug_id']}]", f"[{ds['drug_strength']}]"
        cur = db.ensure().cursor()
        try:
            cur.execute(f"SELECT d1.{sstr}, d2.{sstr}, COUNT(*) FROM {rt} a WITH (NOLOCK) "
                        f"JOIN {rt} b WITH (NOLOCK) ON a.{pat} = b.{pat} AND CAST(a.{created} AS date) = CAST(b.{created} AS date) AND a.{drg} < b.{drg} "
                        f"JOIN {dt} d1 WITH (NOLOCK) ON d1.{sid} = a.{drg} JOIN {dt} d2 WITH (NOLOCK) ON d2.{sid} = b.{drg} "
                        f"WHERE {like.replace('d.', 'd1.')} AND {like.replace('d.', 'd2.')} AND a.{created} >= DATEADD(month, -24, GETDATE()) "
                        f"GROUP BY d1.{sstr}, d2.{sstr}", lp * 2)
            for a, b, n in cur.fetchall():
                x, y = _mg(a), _mg(b)
                if x and y:
                    k = (min(x, y), max(x, y))
                    table[k] = table.get(k, 0) + int(n)
        except Exception as exc:  # noqa: BLE001
            db.log.debug("split pair table failed: %s", exc)
        finally:
            cur.close()
    cache[word] = (time.time(), table)
    return table


def dose_splits(db: "KrollDB", med: Dict[str, Any], min_count: int = 3) -> List[Dict[str, Any]]:
    """For each mg dose written in the sig that no single Kroll product has, the two-strength combinations this pharmacy has
    actually filled (375 mg = 300 + 75), with the DIN the pharmacy dispenses most at each strength. Suggestions only."""
    name = str(med.get("drug_name") or "")
    word = max((w for w in re.split(r"[^a-z]+", name.lower()) if w not in KrollDB._NOISE and len(w) > 4), key=len, default="")
    if not word:
        return []
    doses: List[float] = []
    for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(mcg|mg)\b", f"{med.get('sig') or ''} {med.get('strength') or ''}".lower()):
        v = float(n) / (1000.0 if u == "mcg" else 1.0)
        if v > 0 and v not in doses:
            doses.append(v)
    out: List[Dict[str, Any]] = []
    for dose in doses[:3]:
        if any(x.get("level", 1) == 1 for x in db.search_drugs(name, f"{dose:g} mg")):
            continue                                        # a single product has this dose
        table = split_pair_table(db, word)
        pairs = sorted(((k, n) for k, n in table.items() if abs(k[0] + k[1] - dose) < 0.001 and n >= min_count), key=lambda kv: -kv[1])
        found = []
        for (a, b), n in pairs[:2]:
            parts = []
            for st in (a, b):
                prod = next((x for x in db.search_drugs(name, f"{st:g} mg") if x.get("level", 1) == 1), None)
                if prod:
                    parts.append({"strength": f"{st:g} mg", "din": prod["din"], "name": prod["name"]})
            if len(parts) == 2:
                found.append({"n": n, "parts": parts})
        if found:
            out.append({"dose": f"{dose:g} mg", "pairs": found})
    return out


def clean_strength(text: Any) -> str:
    """The strength field must be the strength of ONE tablet / capsule ("60 mg", "125 mcg", "5/325 mg"). OCR sometimes puts the dosing
    in it ("375 mg at bedtime plus 100 mg in the afternoon"): that is a sig, not a strength, so it is ignored for the product search."""
    t = str(text or "").strip()
    if re.search(r"\b(at|plus|every|daily|bedtime|morning|afternoon|evening|night|twice|once|per|day|days|add)\b", t, re.I) or len(t) > 30:
        return ""
    return t


def _enrich_drug(db: "KrollDB", cur, med: Dict[str, Any], kp: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], str]:
    """DIN candidates for one medication on the fax, the pick (if clear), the patient's last Rx of it, and the DIN to auto-fill."""
    rx = db.cfg.rx_schema
    empty = {"candidates": [], "pick": None, "reason": ""}
    if not med.get("drug_name") or med.get("is_compound"):
        return empty, None, ""
    last_rx = None
    fill_din = ""
    cands = db.search_drugs(med.get("drug_name", ""), clean_strength(med.get("strength", "")))
    # Health Canada's generic (the cloud stores it: Crestor -> rosuvastatin): the same drug under EVERY brand, so the patient's
    # own product is found even when the fax names a brand the patient never got (Crestor on the fax, Apo-Rosuvastatin in Kroll).
    gen = str(med.get("generic_name") or "").strip().lower()
    gen_cands: List[Dict[str, Any]] = []
    name_l = str(med.get("drug_name") or "").lower()
    if gen and len(gen) > 3 and gen not in name_l and not med.get("is_compound"):
        rest = re.sub(r"^\s*[A-Za-z][A-Za-z\-]*", "", str(med.get("drug_name") or ""))       # keep form words: "Crestor (Tablet)" -> "(Tablet)"
        try:
            seen = {c.get("drug_id") for c in cands}
            gen_cands = [dict(c, via_generic=gen) for c in db.search_drugs(f"{gen} {rest}".strip(), clean_strength(med.get("strength", "")))
                         if c.get("drug_id") is not None and c.get("level", 1) == 1 and not c.get("via_dpd") and c.get("drug_id") not in seen][:12]
        except Exception as exc:  # noqa: BLE001
            db.log.debug("generic search failed: %s", exc)
    pat_id = kp.get("pat_id") if kp and kp.get("status") in ("exact", "corrected", "ambiguous") else None
    hist: Dict[Any, Dict[str, Any]] = {}
    every = cands + gen_cands
    if every and pat_id is not None and rx.get("rx_table") and rx.get("rx_pat_id") and rx.get("rx_drug_id"):
        marks = ",".join("?" for _ in every)
        cols = ", ".join(f"{rx[k]} AS {k}" for k in ("rx_drug_id", "rx_sig", "rx_qty", "rx_refills", "rx_created") if rx.get(k))
        cur.execute(f"SELECT TOP 5 {cols} FROM {rx['rx_table']} WITH (NOLOCK) "
                    f"WHERE {rx['rx_pat_id']} = ? AND {rx['rx_drug_id']} IN ({marks}) "
                    f"ORDER BY {rx.get('rx_created') or rx['rx_id']} DESC", (pat_id, *[c["drug_id"] for c in every]))
        for row in cur.fetchall():
            got = {c[0]: jsonable(v) for c, v in zip(cur.description, row)}
            hist.setdefault(got.get("rx_drug_id"), got)
    # The patient's own product under another brand (same drug, strength and form) goes to the front of the choices.
    gen_hist = [c for c in gen_cands if c["drug_id"] in hist]
    if gen_hist:
        cands = gen_hist + cands
    out_c = []
    for c in cands[:5]:
        h = hist.get(c["drug_id"])
        out_c.append({"din": c["din"], "name": c["name"], "uses": c.get("uses", 0), "in_history": bool(h), "exact": c.get("level", 1) == 1,
                      "other_strength": bool(c.get("other_strength"))})
    fax_din = re.sub(r"\D", "", str(med.get("din") or ""))
    in_kroll = any(c["din"].lstrip("0") == fax_din.lstrip("0") for c in out_c) if fax_din else False
    pick, reason = None, ""
    exact = [c for c, raw in zip(out_c, cands[:8]) if raw.get("level", 1) == 1]
    in_hist = [c for c in exact if c["in_history"]]
    strength_known = bool(re.search(r"\d", f"{med.get('strength') or ''} {med.get('drug_name') or ''}"))
    gen_pick = [c for c, raw in zip(out_c, cands[:8]) if raw.get("via_generic") and c["in_history"]]
    name_hist = [c for c, raw in zip(out_c, cands[:8]) if not raw.get("via_generic") and c["in_history"]]
    if in_kroll:
        pick, reason = next(c["din"] for c in out_c if c["din"].lstrip("0") == fax_din.lstrip("0")), "DIN on the fax is a Kroll product"
    elif gen_pick and not name_hist:
        # Patient history first (by Health Canada's generic): the fax names a brand, the patient gets the same drug under another.
        recent = next((rid for rid in hist if any(c["drug_id"] == rid for c in gen_cands)), None)
        pick = next((c["din"] for c in cands if c["drug_id"] == recent), gen_pick[0]["din"])
        reason = (f"this patient got this product before (same drug as {med.get('drug_name')} on the fax: "
                  f"{gen} {clean_strength(med.get('strength', ''))}, found through Health Canada)")
    elif len(exact) == 1:
        pick, reason = exact[0]["din"], "the only Kroll product with this name, strength and form"
    elif len(in_hist) == 1:
        pick, reason = in_hist[0]["din"], "this patient got this product before"
    elif len(in_hist) > 1:
        recent = next(iter(hist))
        pick, reason = next(c["din"] for c in cands if c["drug_id"] == recent), "the product this patient got most recently"
    elif len(exact) > 1 and strength_known and exact[0]["uses"] >= 1 and exact[0]["uses"] > exact[1]["uses"]:
        pick, reason = exact[0]["din"], f"same name, strength and form; the one this pharmacy dispenses most ({exact[0]['uses']} in 12 months)"
    elif not exact and any(raw.get("via_generic") for raw in cands[:8]):
        # The brand on the fax has no product at this strength (Eltroxin 125 mcg): same drug and strength under another name.
        # This patient's own product first, else the one this pharmacy dispenses far more than the rest. Staff can change it.
        via = [c for c, raw in zip(out_c, cands[:8]) if raw.get("via_generic")]
        via_hist = [c for c in via if c["in_history"]]
        if via_hist:
            recent = next((rid for rid in hist if any(raw["drug_id"] == rid and raw.get("via_generic") for raw in cands[:8])), None)
            pick = next((c["din"] for c in cands if c["drug_id"] == recent), via_hist[0]["din"])
            reason = f"{med.get('drug_name')} {clean_strength(med.get('strength', ''))} is not in Kroll; the same drug and strength this patient got before"
        elif via and via[0]["uses"] >= 5 and (len(via) == 1 or via[0]["uses"] >= 3 * max(via[1]["uses"], 1)):
            pick = via[0]["din"]
            reason = f"{med.get('drug_name')} {clean_strength(med.get('strength', ''))} is not in Kroll; the same drug and strength this pharmacy dispenses most ({via[0]['uses']} in 12 months)"
    elif len(out_c) == 1 and cands[0].get("level", 3) <= 2:
        pick, reason = out_c[0]["din"], "only matching product in Kroll (form not confirmed)"
    splits: List[Dict[str, Any]] = []
    try:
        splits = dose_splits(db, med)
    except Exception as exc:  # noqa: BLE001
        db.log.debug("dose split failed: %s", exc)
    if splits:                                           # the dose has no single product: a history pick of one strength would be wrong
        pick, reason = None, ""
    for sp in splits:                                    # the part products first, so staff can click them
        for pr in sp["pairs"]:
            for part in pr["parts"]:
                if not any(c["din"] == part["din"] for c in out_c):
                    out_c.insert(0, {"din": part["din"], "name": part["name"], "uses": 0, "in_history": False, "exact": False, "other_strength": True})
    drug = {"candidates": out_c, "splits": splits, "pick": pick, "reason": reason, "replaces": fax_din if (pick and fax_din and not in_kroll) else "",
            "sigs": _drug_sigs(db, cur, [c["drug_id"] for c in (cands[:8] if not exact else [c for c in cands[:8] if c.get("level", 1) == 1])])}
    # The DIN on a fax is often misread or invented: Kroll's exact product wins unless the fax DIN IS a Kroll product.
    fill_din = pick if (pick and not in_kroll) else ""
    if hist:
        best = next(iter(hist.values()))
        last_rx = {"din": next((c["din"] for c in cands if c["drug_id"] == best.get("rx_drug_id")), ""),
                          "sig": best.get("rx_sig"), "qty": best.get("rx_qty"), "refills": best.get("rx_refills"),
                          "filled": str(best.get("rx_created") or "")[:10]}
    return drug, last_rx, fill_din


def kroll_match(db: "KrollDB", script: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only check of one OCR'd prescription against Kroll. Never writes.
    patient: none | one | several (name + date of birth). drug_in_history: did that patient get this drug before.
    doctor: found | none (licence number). Returns plain facts, the cloud/app decides what is 'ready'."""
    cfg = db.cfg
    s, rx = cfg.schema, cfg.rx_schema
    out: Dict[str, Any] = {"patient": "none", "patient_id": None, "dob_ok": False, "drug_candidates": 0,
                           "drug_in_history": False, "last": None, "doctor": "none", "doctor_name_ok": None}
    patient = script.get("patient") or {}
    med = (script.get("medications") or [{}])[0]
    doc = script.get("prescriber") or {}
    first, last = split_patient_name(patient.get("full_name"))
    dob = _iso_date(patient.get("dob"))
    cur = db.ensure().cursor()
    try:
        if last and dob:
            cur.execute(f"SELECT TOP 10 {s['pat_id']}, {s['pat_first']} FROM {s['pat_table']} WITH (NOLOCK) "
                        f"WHERE {s['pat_last']} = ? AND CAST({s['pat_dob']} AS date) = ?", (last, dob))
            rows = [(r[0], str(r[1] or "").strip().lower()) for r in cur.fetchall()]
            want = (first or "").strip().lower()
            # same last name + same birth date; narrow by first name: exact, then starts-with, then same initial
            pick = [r for r in rows if want and r[1] == want]
            fuzzy = False
            if not pick and want:
                pick = [r for r in rows if r[1].startswith(want) or want.startswith(r[1]) and r[1]]
            if not pick and want:
                pick = [r for r in rows if r[1][:1] == want[:1]]
                fuzzy = bool(pick)
            if not pick and not want:
                pick = rows
            ids = [r[0] for r in pick]
            out["patient"] = "none" if not ids else "one" if len(ids) == 1 else "several"
            out["dob_ok"] = bool(ids)
            out["patient_fuzzy"] = fuzzy
            if len(ids) == 1:
                out["patient_id"] = ids[0]
        cands = db.search_drugs(med.get("drug_name", ""), med.get("strength", "")) if med.get("drug_name") else []
        out["drug_candidates"] = len(cands)
        if out["patient_id"] is not None and cands and rx.get("rx_table") and rx.get("rx_pat_id") and rx.get("rx_drug_id"):
            marks = ",".join("?" for _ in cands)
            cols = ", ".join(f"{rx[k]} AS {k}" for k in ("rx_drug_id", "rx_sig", "rx_qty", "rx_doc_id", "rx_created") if rx.get(k))
            cur.execute(f"SELECT TOP 1 {cols} FROM {rx['rx_table']} WITH (NOLOCK) "
                        f"WHERE {rx['rx_pat_id']} = ? AND {rx['rx_drug_id']} IN ({marks}) "
                        f"ORDER BY {rx.get('rx_created') or rx['rx_id']} DESC",
                        (out["patient_id"], *[c["drug_id"] for c in cands]))
            row = cur.fetchone()
            if row is not None:
                got = {c[0]: jsonable(v) for c, v in zip(cur.description, row)}
                out["drug_in_history"] = True
                din = next((c["din"] for c in cands if c["drug_id"] == got.get("rx_drug_id")), "")
                out["last"] = {"din": din, "sig": got.get("rx_sig"), "qty": got.get("rx_qty"),
                               "filled": got.get("rx_created")}
        lic = "".join(ch for ch in str(doc.get("license_number") or "") if ch.isalnum())
        if lic and s.get("lic_table") and s.get("lic_num"):
            cur.execute(f"SELECT TOP 3 {s['lic_doc_id']} FROM {s['lic_table']} WITH (NOLOCK) WHERE {s['lic_num']} = ?", (lic,))
            doc_ids = [r[0] for r in cur.fetchall()]
            if doc_ids:
                out["doctor"] = "found"
                dlast = split_patient_name(doc.get("name"))[1].lower()
                if dlast and s.get("doc_table") and s.get("doc_last"):
                    cur.execute(f"SELECT TOP 1 {s['doc_last']} FROM {s['doc_table']} WITH (NOLOCK) WHERE {s['doc_id']} = ?",
                                (doc_ids[0],))
                    r = cur.fetchone()
                    out["doctor_name_ok"] = bool(r and str(r[0] or "").strip().lower() == dlast)
    finally:
        cur.close()
    return out
