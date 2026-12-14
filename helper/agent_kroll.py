"""Agent part: ALL Kroll SQL, read-only (SELECT ... WITH (NOLOCK), never a write).

  KrollDB              connection, pending Rx rows, patients/doctors (active only), drugs (search_drugs: same ingredient,
                       strength and form; patient history first), Rx history, schema discovery
  Inbound faxes        fetch_inbound_faxes, fetch_kroll_pending_ids, load_mail_attachment_bytes (dbo.Mail + attachments)
"""
from __future__ import annotations
import datetime as dt
import logging
import logging.handlers
import re
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import pyodbc

from agent_base import AgentConfig, BATCH_SIZE, DB_CONNECT_TIMEOUT_SEC, IDENT_RE, jsonable, KNOWN_TABLES, MAX_BACKOFF_SEC
from agent_images import _decode_content, attach_page_image


# ---------------------------------------------------------------------------
# Kroll SQL connection (read-only)
# ---------------------------------------------------------------------------

class KrollDB:
    def __init__(self, cfg: AgentConfig, logger: logging.Logger):
        self.cfg = cfg
        self.log = logger
        self._conn: Optional[pyodbc.Connection] = None
        self._backoff = 1.0
        self._sql = self._build_query()

    # PWD is wrapped in {} so ';' or '=' in the password cannot break the string.
    def _connection_string(self) -> str:
        pwd = self.cfg.db_pwd.replace("}", "}}")
        return (
            f"DRIVER={{{self.cfg.db_driver}}};"
            f"SERVER={self.cfg.db_server};"
            f"DATABASE={self.cfg.db_name};"
            f"UID={self.cfg.db_uid};"
            f"PWD={{{pwd}}};"
            f"TrustServerCertificate={'yes' if self.cfg.db_trust_cert else 'no'};"
            f"Connection Timeout={DB_CONNECT_TIMEOUT_SEC};"
            "ApplicationIntent=ReadOnly;"
        )

    def _build_query(self, where: Optional[str] = None, top: int = BATCH_SIZE, with_status: bool = True) -> str:
        s = self.cfg.schema

        primary = f"AND a.{s['addr_primary_col']} = 1" if s["addr_primary_col"] else ""
        plan_order = f"ORDER BY pp.{s['plan_seq_col']} ASC" if s["plan_seq_col"] else ""
        plan_live = f"AND (pp.{s['plan_deleted_col']} = 0 OR pp.{s['plan_deleted_col']} IS NULL)" if s["plan_deleted_col"] else ""
        status = (
            f"AND p.{s['pending_status']} = ?"
            if with_status and s["pending_status"] and s["pending_status_value"]
            else ""
        )
        where = where or f"p.{s['pending_id']} > ?"
        image_col = (f",\n            p.{s['pending_script_image_id']} AS ScriptImageId"
                     if s.get('pending_script_image_id') else "")

        # OUTER APPLY TOP 1: exactly one row per pending Rx even if a patient has
        # several addresses / plans or a doctor several licences (a plain LEFT JOIN
        # would duplicate rows and break de-duplication).
        return f"""
        SELECT TOP {top}
            p.{s['pending_id']}      AS PendingRxId,
            p.{s['pending_pat_id']}  AS PatId,
            pt.{s['pat_first']}      AS PatientFirstName,
            pt.{s['pat_last']}       AS PatientLastName,
            pt.{s['pat_dob']}        AS PatientDOB,
            pa.{s['addr_line']}      AS PatientAddress,
            pp.{s['plan_id']}        AS PrimaryInsurancePlan,
            p.{s['pending_doc_id']}  AS DocId,
            d.{s['doc_first']}       AS DocFirstName,
            d.{s['doc_last']}        AS DocLastName,
            dl.{s['lic_num']}        AS DoctorLicence,
            p.{s['pending_drug_id']} AS DrugId,
            p.{s['pending_qty']}     AS Qty,
            p.{s['pending_refills']} AS Refills,
            p.{s['pending_sig']}     AS SigText,
            p.{s['pending_created']} AS DateCreated{image_col}
        FROM {s['pending_table']} p
        LEFT JOIN {s['pat_table']} pt
            ON p.{s['pending_pat_id']} = pt.{s['pat_id']}
        OUTER APPLY (
            SELECT TOP 1 a.{s['addr_line']}
            FROM {s['addr_table']} a
            WHERE a.{s['addr_pat_id']} = pt.{s['pat_id']}
            {primary}
        ) pa
        OUTER APPLY (
            SELECT TOP 1 pp.{s['plan_id']}
            FROM {s['plan_table']} pp
            WHERE pp.{s['plan_pat_id']} = pt.{s['pat_id']}
            {plan_live}
            {plan_order}
        ) pp
        LEFT JOIN {s['doc_table']} d
            ON p.{s['pending_doc_id']} = d.{s['doc_id']}
        OUTER APPLY (
            SELECT TOP 1 l.{s['lic_num']}
            FROM {s['lic_table']} l
            WHERE l.{s['lic_doc_id']} = d.{s['doc_id']}
        ) dl
        WHERE {where}
        {status}
        ORDER BY p.{s['pending_id']} ASC
        """

    def connect(self) -> None:
        self.close()
        try:
            self._conn = pyodbc.connect(self._connection_string(), autocommit=True)
            self._conn.timeout = 30
            self._backoff = 1.0
            self.log.info(
                "Connected to Kroll SQL | server=%s | db=%s | user=%s",
                self.cfg.db_server, self.cfg.db_name, self.cfg.db_uid,
            )
        except pyodbc.Error as exc:
            self.log.error("SQL connect failed: %s", exc)
            raise

    def ensure(self) -> pyodbc.Connection:
        if self._conn is None:
            self.connect()
            return self._conn  # type: ignore[return-value]
        try:
            cur = self._conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            return self._conn
        except pyodbc.Error:
            self.log.warning("SQL connection lost — reconnecting in %.0fs", self._backoff)
            time.sleep(min(self._backoff, MAX_BACKOFF_SEC))
            self._backoff = min(self._backoff * 2, MAX_BACKOFF_SEC)
            self.connect()
            return self._conn  # type: ignore[return-value]

    def fetch_pending(self, after_id: int) -> List[Dict[str, Any]]:
        conn = self.ensure()
        cur = conn.cursor()
        try:
            params: List[Any] = [after_id]
            s = self.cfg.schema
            if s["pending_status"] and s["pending_status_value"]:
                params.append(s["pending_status_value"])
            try:
                cur.execute(self._sql, params)
            except pyodbc.Error as exc:
                if s.get("pending_script_image_id") and "invalid column name" in str(exc).lower():
                    self.log.warning("Column %s not found in %s - fax OCR disabled (SQL data still syncs)",
                                     s["pending_script_image_id"], s["pending_table"])
                    s["pending_script_image_id"] = ""
                    self._sql = self._build_query()
                    cur.execute(self._sql, params)
                else:
                    raise
            columns = [col[0] for col in cur.description]
            return [
                {col: jsonable(val) for col, val in zip(columns, row)}
                for row in cur.fetchall()
            ]
        finally:
            cur.close()

    # ---- DIN lookup in Kroll's own drug table (read-only SELECTs, parameterised) ----------------------

    _DRUG_TABLES = ("Drg", "Drug", "DrugMaster", "Drugs")
    _MAKERS = {"jamp", "apo", "teva", "sandoz", "mylan", "auro", "pms", "ratio", "riva", "sivem", "taro", "act", "mint",
               "sanis", "pro", "dom", "novo", "gen", "van", "zym", "bio", "mar", "nat", "pharma", "ran", "med"}
    _NOISE = {"mg", "mcg", "ml", "oral", "capsule", "capsules", "cap", "caps", "tablet", "tablets", "tab", "tabs",
              "hcl", "hydrochloride", "sodium", "potassium", "calcium", "sulfate", "sulphate", "maleate",
              "tartrate", "besylate", "succinate", "and", "the", "of", "actuation", "inhalation", "inhaler",
              "puff", "dose", "extended", "release", "delayed", "film", "coated", "solution", "suspension", "cream",
              "ointment", "drops", "injection", "powder", "disintegrating", "chewable"}

    @staticmethod
    def _din8(value: Any) -> str:
        digits = re.sub(r"\D", "", str(value or ""))
        if len(digits) == 7:
            digits = digits.zfill(8)
        return digits if len(digits) == 8 and digits != "00000000" else ""

    def _resolve_drug_schema(self) -> Optional[Dict[str, str]]:
        cached = getattr(self, "_drug", None)
        if cached is not None:
            return cached or None
        self._drug = False
        ds = dict(self.cfg.drug_schema)
        try:
            cur = self.ensure().cursor()
            try:
                if not (ds["drug_table"] and ds["drug_id"] and ds["drug_din"]):
                    for cand in self._DRUG_TABLES:
                        cur.execute("SELECT TABLE_SCHEMA, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = ?", (cand,))
                        found = cur.fetchall()
                        if not found:
                            continue
                        cols = {r[1].upper(): r[1] for r in found}
                        idc = next((cols[c] for c in ("ID", "DRGID", "DRUGID") if c in cols), None)
                        dinc = next((cols[c] for c in ("DIN", "DINNUM", "DINNUMBER", "DRUGDIN") if c in cols), None) \
                            or next((v for k, v in cols.items() if k.startswith("DIN")), None)
                        namec = next((cols[c] for c in ("NAME", "DRUGNAME", "DRGNAME", "DESCRIPTION", "DESCR", "BRANDNAME", "LABELNAME") if c in cols), None)
                        if "BRANDNAME" in cols and "GENERICNAME" in cols:   # Description there = how the pill looks, not its name
                            namec = cols["BRANDNAME"]
                        name2 = cols.get("GENERICNAME", "") if (namec or "").upper() == "BRANDNAME" else ""
                        if idc and dinc:
                            ds = {"drug_table": f"{found[0][0]}.{cand}", "drug_id": idc, "drug_din": dinc,
                                  "drug_name": ds["drug_name"] or namec or "",
                                  "drug_name2": ds.get("drug_name2") or name2,
                                  "drug_strength": ds.get("drug_strength") or cols.get("STRENGTH", "")}
                            self.log.info("Kroll drug table detected: %s (id=%s, din=%s, name=%s)",
                                          ds["drug_table"], idc, dinc, ds["drug_name"] or "-")
                            break
            finally:
                cur.close()
        except Exception as exc:
            self.log.warning("Drug table detection failed: %s", exc)
        if ds["drug_table"] and ds["drug_id"] and ds["drug_din"] and all(
            IDENT_RE.match(v) or not v for v in ds.values()
        ):
            self._drug = ds
            return ds
        self.log.info("No Kroll drug table with a DIN column found - set drug_table/drug_id/drug_din in [Schema] "
                      "(python flow.py --discover). Health Canada lookup still runs in the cloud.")
        return None

    def drug_by_id(self, drug_id: Any) -> Optional[Dict[str, str]]:
        """DIN + name of the drug Kroll has on this pending Rx (DrugId), or None."""
        ds = self._resolve_drug_schema()
        if not ds or drug_id in (None, "", 0):
            return None
        if ds["drug_name"] and ds.get("drug_name2"):
            name_sel = f", COALESCE(NULLIF([{ds['drug_name2']}], ''), [{ds['drug_name']}])"
        else:
            name_sel = f", [{ds['drug_name']}]" if ds["drug_name"] else ", NULL"
        try:
            cur = self.ensure().cursor()
            try:
                cur.execute(f"SELECT TOP 1 [{ds['drug_din']}]{name_sel} FROM {ds['drug_table']} WITH (NOLOCK) "
                            f"WHERE [{ds['drug_id']}] = ?", (drug_id,))
                row = cur.fetchone()
            finally:
                cur.close()
        except Exception as exc:
            self.log.debug("drug_by_id failed: %s", exc)
            return None
        if not row:
            return None
        din = self._din8(row[0])
        return {"din": din, "name": str(row[1] or "").strip()} if (din or row[1]) else None

    def rx_filled_since(self, pat_id: Any, dins: List[str], since: Any) -> bool:
        """Has this patient got a prescription for one of these DINs entered in Kroll on/after `since`? (read-only)"""
        r, ds = self.cfg.rx_schema, self._resolve_drug_schema()
        wanted = [d for d in (self._din8(x) for x in dins) if d]
        if not (ds and wanted and r.get("rx_table") and r.get("rx_pat_id") and r.get("rx_drug_id") and r.get("rx_created")):
            return False
        marks = ",".join("?" for _ in wanted)
        cur = self.ensure().cursor()
        try:
            cur.execute(f"SELECT TOP 1 1 FROM {r['rx_table']} x WITH (NOLOCK) JOIN {ds['drug_table']} d WITH (NOLOCK) ON d.[{ds['drug_id']}] = x.[{r['rx_drug_id']}] "
                        f"WHERE x.[{r['rx_pat_id']}] = ? AND x.[{r['rx_created']}] >= ? AND RIGHT('00000000' + LTRIM(RTRIM(CAST(d.[{ds['drug_din']}] AS varchar(20)))), 8) IN ({marks})",
                        (pat_id, since, *wanted))
            return cur.fetchone() is not None
        finally:
            cur.close()

    def columns(self, table: str) -> Dict[str, str]:
        """{UPPER: real name} of a table's columns (cached). Empty dict if it can't be read."""
        cache = self.__dict__.setdefault("_cols", {})
        tn = str(table or "").split(".")[-1]
        if tn in cache:
            return cache[tn]
        cols: Dict[str, str] = {}
        try:
            cur = self.ensure().cursor()
            try:
                cur.execute("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = ?", (tn,))
                cols = {str(r[0]).upper(): str(r[0]) for r in cur.fetchall()}
            finally:
                cur.close()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("columns(%s) failed: %s", tn, exc)
        cache[tn] = cols
        return cols

    def active_clause(self, table: str, alias: str = "") -> str:
        """' AND (...)' that keeps only ACTIVE, un-merged rows of a Kroll table (patients, doctors, drugs); '' if the
        table has no such columns. Inactive / merged-away profiles must never be matched."""
        cols = self.columns(table)
        pre = f"{alias}." if alias else ""
        parts = []
        if "ACTIVE" in cols:
            parts.append(f"({pre}[{cols['ACTIVE']}] = 1 OR {pre}[{cols['ACTIVE']}] IS NULL)")
        if "INACTIVE" in cols:
            parts.append(f"({pre}[{cols['INACTIVE']}] = 0 OR {pre}[{cols['INACTIVE']}] IS NULL)")
        if "DISCONTINUED" in cols:
            parts.append(f"({pre}[{cols['DISCONTINUED']}] = 0 OR {pre}[{cols['DISCONTINUED']}] IS NULL)")
        if "MERGEDTOID" in cols:
            parts.append(f"({pre}[{cols['MERGEDTOID']}] IS NULL OR {pre}[{cols['MERGEDTOID']}] = 0)")
        return (" AND " + " AND ".join(parts)) if parts else ""

    def doc_contact_table(self) -> Optional[Dict[str, str]]:
        """Kroll's doctor address / phone table: a table with a doctor-id column plus address, postal, phone or fax columns.
        Found once from INFORMATION_SCHEMA and cached. None if there isn't one."""
        if "_doc_contact" in self.__dict__:
            return self.__dict__["_doc_contact"]
        found: Optional[Dict[str, str]] = None
        try:
            cur = self.ensure().cursor()
            try:
                cur.execute("SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME LIKE 'Doc%'")
                tabs: Dict[str, Dict[str, str]] = {}
                for sch, tn, cn in cur.fetchall():
                    tabs.setdefault(f"{sch}.{tn}", {})[str(cn).upper()] = str(cn)
                best = -1
                for tn, c in tabs.items():
                    if "HID" in c:                                    # history copies
                        continue
                    idc = c.get("DOCID")
                    if not idc:
                        continue
                    n = sum(1 for k in ("ADDRESS1", "POSTAL", "PHONE", "FAX") if k in c)
                    if n > best and n >= 2:
                        best = n
                        found = {"table": tn, "doc_id": idc, "address": c.get("ADDRESS1", ""), "postal": c.get("POSTAL", ""),
                                 "phone": c.get("PHONE", ""), "fax": c.get("FAX", "")}
            finally:
                cur.close()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("doc_contact_table failed: %s", exc)
        self.__dict__["_doc_contact"] = found
        return found

    _CATS = [("tab", r"\btab(let)?s?\b|\bcaplets?\b"), ("cap", r"\bcap(sule)?s?\b"),
             ("liq", r"solution|suspension|syrup|elixir|liquid|\bsol(n)?\b|\bsusp\b|\bliq\b"),
             ("top", r"cream|ointment|\bgel\b|lotion|\bpatch\b|\bcrm\b|\boint\b|\bpch\b"),
             ("spray", r"spray"), ("inh", r"inhal|puff|diskus|turbuhaler|actuation|\bmdi\b"),
             ("inj", r"inject|syringe|\bpen\b|vial|cartridge|\binj\b"), ("drops", r"\bdrops?\b|ophth|\botic\b"),
             ("supp", r"supp")]

    @classmethod
    def _traits(cls, text: str) -> Dict[str, Any]:
        t = str(text or "").lower()
        cat = next((c for c, rx_ in cls._CATS if re.search(rx_, t)), None)
        return {"er": bool(re.search(r"extended|prolonged|long[- ]acting|\b(er|xr|sr|cr|la|xl|mr|cd)\b|24[- ]?h(ou)?rs?", t)),
                "dr": bool(re.search(r"delayed|enteric|\b(dr|ec)\b", t)), "cat": cat}

    @staticmethod
    def _nums(text: str) -> set:
        t = str(text or "")
        out = set(re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d])", t))
        for n, u in re.findall(r"(\d+(?:\.\d+)?)\s*(mcg|\u00b5g|ug|mg)\b", t.lower()):   # 125 mcg = 0.125 mg
            v = float(n)
            if u == "mg" and v < 1:
                out.add(f"{v * 1000:g}")
            elif u != "mg" and v >= 1:
                out.add(f"{v / 1000:g}")
        return out

    def search_drugs(self, drug_name: str, strength: str = "", _via_generic: bool = False) -> List[Dict[str, Any]]:
        """The Kroll products that ARE the drug on the fax: same ingredient(s), same strength, same form (tablet / capsule /
        extended release ...), no combination products when the fax names one drug. Active products only. Each result has
        `level` 1 (everything fits), 2 (form not checked) or 3 (loose); the best non-empty level is returned, most-dispensed first."""
        ds = self._resolve_drug_schema()
        if not ds or not ds["drug_name"]:
            return []
        words = [w for w in re.split(r"[^a-z]+", (drug_name or "").lower()) if len(w) > 3 and w not in self._NOISE]
        words = [w for w in words if w not in self._MAKERS] or words
        words = [w for w in words if not self._traits(w)["cat"] and w not in ("hours", "hour", "tablet", "capsule")] or words
        if not words:
            return []
        words.sort(key=len, reverse=True)     # the longest word is nearly always the drug itself
        fax_text = f"{drug_name} {strength}".lower()
        fax_nums = self._nums(re.sub(r"\b\d+\s*(?:hours?|hrs?|h)\b", " ", fax_text))
        fax_traits = self._traits(fax_text)
        fax_parts = [x for x in re.split(r"/|\+|\band\b|\bwith\b", (drug_name or "").lower()) if re.search(r"[a-z]{4}", x)] or [""]
        cols = self.columns(ds["drug_table"])
        sel = [f"[{ds['drug_id']}]", f"[{ds['drug_din']}]", f"[{ds['drug_name']}]",
               f"[{ds['drug_name2']}]" if ds.get("drug_name2") else "NULL",
               f"[{ds['drug_strength']}]" if ds.get("drug_strength") else "NULL",
               f"[{cols['FORM']}]" if "FORM" in cols else "NULL", f"[{cols['MANUFACTURER']}]" if "MANUFACTURER" in cols else "NULL"]
        nc = [ds["drug_name"]] + ([ds["drug_name2"]] if ds.get("drug_name2") else [])
        name_cond = "(" + " OR ".join(f"[{c}] LIKE ?" for c in nc) + ")"
        rows: List[Tuple[Any, ...]] = []
        try:
            cur = self.ensure().cursor()
            try:
                act = self.active_clause(ds["drug_table"])
                for use_active in ((True, False) if act else (False,)):   # active products first; all only if none
                    for word in words[:2]:
                        cur.execute(f"SELECT TOP 500 {', '.join(sel)} FROM {ds['drug_table']} WITH (NOLOCK) "
                                    f"WHERE {name_cond} AND [{ds['drug_din']}] IS NOT NULL" + (act if use_active else ""),
                                    [f"%{word}%"] * len(nc))
                        rows = list(cur.fetchall())
                        if rows:
                            break
                    if rows:
                        break
            finally:
                cur.close()
        except Exception as exc:
            self.log.debug("search_drugs failed: %s", exc)
            return []
        levels: Dict[int, List[Dict[str, Any]]] = {1: [], 2: [], 3: []}
        generics: Dict[str, int] = {}
        wrong_strength: List[Dict[str, Any]] = []
        for drg_id, din, brand, gen, strg, form, mfr in rows:
            d = self._din8(din)
            if not d:
                continue
            brand_s, gen_s = str(brand or "").lower(), str(gen or "").lower()
            both = f"{brand_s} {gen_s}"
            if not words[0] in both:
                continue
            gw = next((w for w in re.split(r"[^a-z]+", gen_s) if len(w) > 4), "")
            if gw:
                generics[gw] = generics.get(gw, 0) + 1
            all_words = all(w in both for w in words)
            cand_nums = self._nums(strg) or self._nums(both)
            strength_ok = not (fax_nums and not (fax_nums <= cand_nums and len(cand_nums) <= len(fax_nums) + 1))   # same number (4 is not 40, 5/325 is not 325)
            cparts = [x for x in re.split(r"/|\+|\band\b", gen_s) if re.search(r"[a-z]{4}", x)] or [""]
            generic_named = all(w in gen_s for w in words)
            combo = generic_named and len(cparts) > max(1, len(fax_parts))
            ct = self._traits(f"{form or ''} {both}")
            form_ok = not ((fax_traits["er"] != ct["er"]) or (fax_traits["dr"] != ct["dr"])
                           or (fax_traits["cat"] and ct["cat"] and fax_traits["cat"] != ct["cat"]))
            label = " ".join(x for x in (str(brand or gen or "").strip(), str(strg or "").strip(), str(form or "").strip()) if x)
            item = {"drug_id": drg_id, "din": d, "name": label, "uses": 0, "manufacturer": str(mfr or "").strip()}
            if not strength_ok:
                if not combo and form_ok and (all_words or words[0] in gen_s or words[0] in brand_s):
                    wrong_strength.append(item)
                continue
            if all_words and not combo and form_ok:
                levels[1].append(item)
            elif not combo and (all_words or words[0] in gen_s or words[0] in brand_s):
                levels[2].append(item)
            else:
                levels[3].append(item)
        for lv in (1, 2, 3):
            if levels[lv]:
                found = [dict(x, level=lv) for x in levels[lv]]
                break
        else:
            # Nothing with this brand at this strength (e.g. "Eltroxin 125 mcg": Kroll only has 50/100/150/200). Offer the
            # same drug under any brand at the strength on the fax, as choices only (level 3: never auto-picked).
            if _via_generic:
                return []
            res = self._search_via_generic_or_dpd(drug_name, strength, generics)
            if res:
                return res
            # Kroll has the drug, just not at this strength (e.g. pregabalin 375 mg = 300 + 75): list what it does have, choices only.
            if wrong_strength:
                return [dict(x, level=3, other_strength=True) for x in self._rank_by_use(wrong_strength)]
            return []
        return self._rank_by_use(found)

    def _search_via_generic_or_dpd(self, drug_name: str, strength: str, generics: Dict[str, int]) -> List[Dict[str, Any]]:
        if generics:
            gword = max(generics, key=lambda g: generics[g])
            alt = self.search_drugs(gword, f"{strength} {drug_name}", _via_generic=True)
            if alt:
                return [dict(x, level=3, via_generic=gword) for x in alt]
        return self._search_via_dpd(drug_name, strength)

    def _search_via_dpd(self, drug_name: str, strength: str) -> List[Dict[str, Any]]:
        """Kroll has nothing under this name. Ask Health Canada's drug database (through the cloud) which products this name and
        strength are; keep those whose DIN Kroll has (exact, level 1), else the same ingredient at that strength under any
        brand in Kroll (choices only, level 3). Never raises."""
        lookup = getattr(self, "dpd_lookup", None)
        if not lookup:
            return []
        cache = self.__dict__.setdefault("_dpd_cache", {})
        key = (str(drug_name).lower().strip(), str(strength).lower().strip())
        if key not in cache:
            try:
                cache[key] = list(lookup(drug_name, strength) or [])
            except Exception as exc:  # noqa: BLE001
                self.log.debug("DPD lookup failed: %s", exc)
                cache[key] = []
            if len(cache) > 500:
                cache.clear()
        dpd = cache[key]
        if not dpd:
            return []
        ds = self._resolve_drug_schema()
        if not ds:
            return []
        dins = sorted({self._din8(c.get("din")) for c in dpd if self._din8(c.get("din"))})
        found: List[Dict[str, Any]] = []
        try:
            cur = self.ensure().cursor()
            try:
                if dins:
                    variants = list(dict.fromkeys([d for x in dins for d in (x, x.lstrip("0"))]))
                    act = self.active_clause(ds["drug_table"])
                    cols = self.columns(ds["drug_table"])
                    name2 = f"[{ds['drug_name2']}]" if ds.get("drug_name2") else "NULL"
                    strg = f"[{ds['drug_strength']}]" if ds.get("drug_strength") else "NULL"
                    form = f"[{cols['FORM']}]" if "FORM" in cols else "NULL"
                    cur.execute(f"SELECT TOP 20 [{ds['drug_id']}], [{ds['drug_din']}], [{ds['drug_name']}], {name2}, {strg}, {form} "
                                f"FROM {ds['drug_table']} WITH (NOLOCK) WHERE [{ds['drug_din']}] IN ({','.join('?' for _ in variants)})" + act,
                                variants)
                    for drg_id, din, brand, gen, strg_v, form_v in cur.fetchall():
                        d = self._din8(din)
                        if d:
                            label = " ".join(x for x in (str(brand or gen or "").strip(), str(strg_v or "").strip(), str(form_v or "").strip()) if x)
                            found.append({"drug_id": drg_id, "din": d, "name": label, "uses": 0, "manufacturer": "", "level": 1, "via_dpd": True})
            finally:
                cur.close()
        except Exception as exc:  # noqa: BLE001
            self.log.debug("Kroll lookup of DPD DINs failed: %s", exc)
        if found:
            return self._rank_by_use(found)
        ingredients = []
        for c in dpd:
            w = next((x for x in re.split(r"[^a-z]+", str(c.get("ingredient") or "").lower()) if len(x) > 4), "")
            if w and w not in ingredients:
                ingredients.append(w)
        for w in ingredients[:2]:
            alt = self.search_drugs(w, f"{strength} {drug_name}", _via_generic=True)
            if alt:
                return [dict(x, level=3, via_generic=w) for x in alt]
        return []

    def _rank_by_use(self, found: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Rank by how often this pharmacy dispenses each product (last 12 months when a date column is known).
        r = self.cfg.rx_schema
        if r.get("rx_table") and r.get("rx_drug_id"):
            when = f" AND [{r['rx_created']}] >= DATEADD(month, -12, GETDATE())" if r.get("rx_created") else ""
            try:
                cur = self.ensure().cursor()
                try:
                    for item in found[:40]:
                        cur.execute(f"SELECT COUNT(*) FROM {r['rx_table']} WITH (NOLOCK) WHERE [{r['rx_drug_id']}] = ?{when}",
                                    (item["drug_id"],))
                        item["uses"] = int(cur.fetchone()[0])
                finally:
                    cur.close()
            except Exception as exc:
                self.log.debug("dispense ranking skipped: %s", exc)
        found.sort(key=lambda x: (-x["uses"], x["name"]))
        return found[:8]

    def attach_image(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Load the fax image for this pending row (ScriptImageId) as a JPEG data URL. Never raises."""
        if not row.get("ScriptImageId"):
            return row
        try:
            return attach_page_image(row, self.ensure(), self.cfg.image_schema)
        except Exception as exc:  # image problems must never block the SQL sync
            self.log.warning("Fax image unavailable for PendingRxId=%s: %s", row.get("PendingRxId"), exc)
            return row

    def fetch_rx_history(self, since: dt.datetime, top: int = 500) -> List[Dict[str, Any]]:
        """Finished Rx rows newer than `since` (read-only) for background learning."""
        r = self.cfg.rx_schema
        if not (r["rx_table"] and r["rx_drug_id"] and r["rx_sig"] and r["rx_created"]):
            return []
        cols = [("drug", r["rx_drug_id"]), ("sig", r["rx_sig"]), ("created", r["rx_created"]),
                ("doc", r["rx_doc_id"]), ("qty", r["rx_qty"]), ("refills", r["rx_refills"])]
        select = ", ".join(f"{c} AS {a}" for a, c in cols if c)
        cur = self.ensure().cursor()
        try:
            cur.execute(f"SELECT TOP {int(top)} {select} FROM {r['rx_table']} WITH (NOLOCK) "
                        f"WHERE {r['rx_created']} > ? AND {r['rx_sig']} IS NOT NULL ORDER BY {r['rx_created']} ASC",
                        [since])
            names = [c[0] for c in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]
        finally:
            cur.close()

    def max_rx_id(self) -> int:
        r = self.cfg.rx_schema
        cur = self.ensure().cursor()
        try:
            cur.execute(f"SELECT MAX({r['rx_id']}) FROM {r['rx_table']} WITH (NOLOCK)")
            v = cur.fetchone()[0]
            return int(v) if v is not None else 0
        finally:
            cur.close()

    def fetch_rx_by_id(self, after_id: int, top: int = 500) -> List[Dict[str, Any]]:
        """Finished Rx rows with id > after_id, oldest first (primary-key seek: cheap even on millions of rows)."""
        r = self.cfg.rx_schema
        cols = [("id", r["rx_id"]), ("drug", r["rx_drug_id"]), ("sig", r["rx_sig"]),
                ("doc", r["rx_doc_id"]), ("qty", r["rx_qty"]), ("refills", r["rx_refills"])]
        select = ", ".join(f"{c} AS {a}" for a, c in cols if c)
        cur = self.ensure().cursor()
        try:
            cur.execute(f"SELECT TOP {int(top)} {select} FROM {r['rx_table']} WITH (NOLOCK) "
                        f"WHERE {r['rx_id']} > ? AND {r['rx_sig']} IS NOT NULL ORDER BY {r['rx_id']} ASC", [after_id])
            names = [c[0] for c in cur.description]
            return [dict(zip(names, row)) for row in cur.fetchall()]
        finally:
            cur.close()

    def fetch_by_ids(self, ids: List[int]) -> List[Dict[str, Any]]:
        """Re-read specific pending rows (no status filter: a row may have changed status)."""
        if not ids:
            return []
        s = self.cfg.schema
        sql = self._build_query(where=f"p.{s['pending_id']} IN ({','.join('?' * len(ids))})",
                                top=len(ids), with_status=False)
        conn = self.ensure()
        cur = conn.cursor()
        try:
            cur.execute(sql, list(ids))
            columns = [col[0] for col in cur.description]
            return [{col: jsonable(val) for col, val in zip(columns, row)} for row in cur.fetchall()]
        finally:
            cur.close()

    def discover(self) -> None:
        """Print tables + columns that look relevant, to help fill [Schema]."""
        conn = self.ensure()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION"
            )
            tables: Dict[str, List[str]] = {}
            for schema, table, column, dtype in cur.fetchall():
                tables.setdefault(f"{schema}.{table}", []).append(f"{column} ({dtype})")
        finally:
            cur.close()

        keywords = ("pend", "pat", "doc", "presc", "rx", "plan", "licen", "addr")
        print(f"\n{len(tables)} tables in database '{self.cfg.db_name}'. Relevant ones:\n")
        for name, cols in sorted(tables.items()):
            if any(k in name.lower() for k in keywords):
                print(f"== {name}")
                print("   " + ", ".join(cols))
        print("\nAll table names:\n  " + "\n  ".join(sorted(tables)))
        print("\nCopy the right names into the [Schema] section of config.ini.")


    def max_pending_id(self) -> int:
        s = self.cfg.schema
        conn = self.ensure()
        cur = conn.cursor()
        try:
            cur.execute(f"SELECT MAX({s['pending_id']}) FROM {s['pending_table']}")
            value = cur.fetchone()[0]
            return int(value) if value is not None else 0
        finally:
            cur.close()

    def profile_table(self, table: str) -> None:
        """Print per-column non-empty counts for one table. Shows NO row values."""
        if not IDENT_RE.match(table):
            raise ValueError(f"{table!r} is not a valid table name")
        schema, _, name = table.rpartition(".")
        schema = schema or "dbo"
        conn = self.ensure()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
                [schema, name],
            )
            cols = [(c, t) for c, t in cur.fetchall()]
            if not cols:
                print(f"Table {schema}.{name} not found.")
                return
            quote = lambda c: "[" + c.replace("]", "]]") + "]"
            # DATALENGTH works on text/ntext/image columns, where COUNT(col) is illegal.
            counts = ", ".join(
                f"SUM(CASE WHEN DATALENGTH({quote(c)}) > 0 THEN 1 ELSE 0 END)" for c, _ in cols
            )
            cur.execute(f"SELECT COUNT(*), {counts} FROM [{schema}].[{name}] WITH (NOLOCK)")
            row = cur.fetchone()
        finally:
            cur.close()
        total = int(row[0])
        print(f"\n{schema}.{name}: {total} rows\n")
        print(f"  {'column':<30} {'type':<14} {'non-empty':>10}")
        for (col, dtype), n in zip(cols, row[1:]):
            n = int(n or 0)
            pct = f"{100.0 * n / total:5.1f}%" if total else "   n/a"
            print(f"  {col:<30} {dtype:<14} {n:>10}  {pct}")
        print("\nA column that should hold real data but is ~0% filled is the wrong column.")

    def fetch_actual_rx(self, planned: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Find the prescription staff actually entered for a pending Rx (read-only)."""
        r = self.cfg.rx_schema
        cols = ["rx_pat_id", "rx_doc_id", "rx_drug_id", "rx_qty", "rx_refills", "rx_sig"]
        select = ", ".join(f"{r[c]} AS {c}" for c in cols if r[c])
        if not r["rx_table"] or not select:
            return None
        conn = self.ensure()
        cur = conn.cursor()
        try:
            if r["rx_link_col"]:
                cur.execute(f"SELECT TOP 1 {select} FROM {r['rx_table']} WHERE {r['rx_link_col']} = ?",
                            [planned["pending_rx_id"]])
            elif r["rx_pat_id"] and r["rx_drug_id"] and r["rx_created"]:
                cur.execute(
                    f"SELECT TOP 1 {select} FROM {r['rx_table']} "
                    f"WHERE {r['rx_pat_id']} = ? AND {r['rx_drug_id']} = ? AND {r['rx_created']} >= ? "
                    f"ORDER BY {r['rx_created']} ASC",
                    [planned["pat_id"], planned["drug_id"], planned["date_created"]],
                )
            else:
                return None
            row = cur.fetchone()
            if row is None:
                return {}
            return {col[0]: jsonable(val) for col, val in zip(cur.description, row)}
        finally:
            cur.close()

    def schema_report(self, out_path: Path) -> None:
        """Write column names + types (NO row data, so no PHI) for KNOWN_TABLES and
        print a proposed [Schema] block. Safe to share with your developer."""
        conn = self.ensure()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE, IS_NULLABLE "
                "FROM INFORMATION_SCHEMA.COLUMNS ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION"
            )
            cols: Dict[str, List[Tuple[str, str, str]]] = {}
            full: Dict[str, str] = {}
            for schema, table, column, dtype, nullable in cur.fetchall():
                key = table.lower()
                full[key] = f"{schema}.{table}"
                cols.setdefault(key, []).append((column, dtype, nullable))
            cur.execute(
                "SELECT k.TABLE_NAME, k.COLUMN_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS t "
                "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE k ON t.CONSTRAINT_NAME = k.CONSTRAINT_NAME "
                "WHERE t.CONSTRAINT_TYPE = 'PRIMARY KEY'"
            )
            pks: Dict[str, List[str]] = {}
            for table, column in cur.fetchall():
                pks.setdefault(table.lower(), []).append(column)
        finally:
            cur.close()

        lines: List[str] = [f"PharmFlow schema report | database={self.cfg.db_name} | host={socket.gethostname()}", ""]
        for name in KNOWN_TABLES:
            key = name.lower()
            if key not in cols:
                lines += [f"== {name}: NOT FOUND", ""]
                continue
            pk = ", ".join(pks.get(key, [])) or "(none)"
            lines.append(f"== {full[key]}   PK: {pk}")
            lines += [f"   {c:<28} {t}{'' if n == 'YES' else '  NOT NULL'}" for c, t, n in cols[key]]
            lines.append("")

        def names(table: str) -> List[str]:
            return [c for c, _, _ in cols.get(table.lower(), [])]

        def pick(table: str, *needles: str) -> str:
            cands = names(table)
            # exact matches first (in needle order), then substring matches; very short
            # needles (e.g. "din", "id") only count as exact to avoid false hits like "Pending".
            found = [c for n in needles for c in cands if c.lower() == n]
            found += [c for c in cands if c not in found and any(len(n) > 3 and n in c.lower() for n in needles)]
            if not found:
                return "?"
            return found[0] + ("   # CHECK, also: " + ", ".join(found[1:4]) if len(found) > 1 else "")

        def tbl(name: str) -> str:
            return full.get(name.lower(), f"dbo.{name}")

        pend_pk = pks.get("pendingnewrx", [])
        lines += [
            "---- PROPOSED [Schema] (heuristic - verify every line marked CHECK or ?) ----",
            "[Schema]",
            f"pending_table = {tbl('PendingNewRx')}",
            f"pending_id = {pend_pk[0] if len(pend_pk) == 1 else pick('PendingNewRx', 'pendingrxid', 'id')}",
            f"pending_pat_id = {pick('PendingNewRx', 'patid', 'patientid')}",
            f"pending_doc_id = {pick('PendingNewRx', 'docid', 'doctorid', 'prescriber')}",
            f"pending_drug_id = {pick('PendingNewRx', 'drugid', 'drug', 'din')}",
            f"pending_qty = {pick('PendingNewRx', 'qty', 'quantity')}",
            f"pending_refills = {pick('PendingNewRx', 'refill')}",
            f"pending_sig = {pick('PendingNewRx', 'sig')}",
            f"pending_created = {pick('PendingNewRx', 'datecreated', 'created', 'date')}",
            f"pending_status = {pick('PendingNewRx', 'status')}",
            f"pat_table = {tbl('Pat')}",
            f"pat_id = {pick('Pat', 'patid', 'id')}",
            f"pat_first = {pick('Pat', 'first', 'fname')}",
            f"pat_last = {pick('Pat', 'last', 'lname')}",
            f"pat_dob = {pick('Pat', 'birth', 'dob')}",
            f"addr_table = {tbl('PatAdd')}",
            f"addr_pat_id = {pick('PatAdd', 'patid')}",
            f"addr_line = {pick('PatAdd', 'address1', 'addr1', 'street', 'address')}",
            f"plan_table = {tbl('PatPln')}",
            f"plan_pat_id = {pick('PatPln', 'patid')}",
            f"plan_id = {pick('PatPln', 'planid', 'plan')}",
            f"doc_table = {tbl('Doc')}",
            f"doc_id = {pick('Doc', 'docid', 'id')}",
            f"doc_first = {pick('Doc', 'first', 'fname')}",
            f"doc_last = {pick('Doc', 'last', 'lname')}",
            f"lic_table = {tbl('DocLicence')}",
            f"lic_doc_id = {pick('DocLicence', 'docid')}",
            f"lic_num = {pick('DocLicence', 'licen', 'number', 'num')}",
        ]
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        print(f"\nSaved to {out_path}  (column names only - contains no patient data)")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# ---------------------------------------------------------------------------
# Inbound faxes: Kroll Inbound Docs (dbo.Mail + attachments), read-only
# ---------------------------------------------------------------------------


def fetch_inbound_faxes(conn, after_mail_id: int = 0, limit: int = 50,
                        since_hours: Optional[float] = None) -> List[Dict[str, Any]]:
    """Inbound fax list (Kroll "Inbound Docs"): dbo.Mail rows with MessageType 19 from the fax service (SRFax),
    each with its image in dbo.MailAttachment -> MailAttachmentContent. SELECT only, newest first."""
    sql = (
        "SELECT TOP (?) m.Id, m.DateCreated, m.MailFrom, a.Id, a.MailAttachmentContentId, a.ContentMimeType "
        "FROM dbo.Mail m WITH (NOLOCK) JOIN dbo.MailAttachment a WITH (NOLOCK) ON a.MailId = m.Id "
        "WHERE m.MessageType = 19 AND m.MessageId LIKE 'SRFax.%' AND m.Id > ? "
        + ("AND m.DateCreated >= DATEADD(minute, -?, GETDATE()) " if since_hours else "")
        + "ORDER BY m.Id DESC"
    )
    params: List[Any] = [int(limit), int(after_mail_id)]
    if since_hours:
        params.append(int(since_hours * 60))
    cur = conn.cursor()
    try:
        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
    finally:
        cur.close()
    return [{"mail_id": r[0], "received": r[1], "from": (r[2] or ""), "attachment_id": r[3],
             "content_id": r[4], "mime": r[5]} for r in rows]


def fetch_kroll_pending_ids(conn, days: int = 60) -> List[int]:
    """Mail ids of inbound faxes still in Kroll's Inbound Docs 'Pending' list: unread and not deleted for the recipient
    (checked against Kroll's own count: 7 in the list = 7 here). SELECT only."""
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT DISTINCT m.Id FROM dbo.Mail m WITH (NOLOCK) JOIN dbo.MailRecipient r WITH (NOLOCK) ON r.MailId = m.Id "
            "WHERE m.MessageType = 19 AND m.MessageId LIKE 'SRFax.%' AND r.DateRead IS NULL AND r.DateDeleted IS NULL "
            "AND m.DateCreated >= DATEADD(day, -?, GETDATE())", (int(days),))
        return [int(r[0]) for r in cur.fetchall()]
    finally:
        cur.close()


def load_mail_attachment_bytes(conn, content_id: Any) -> Optional[bytes]:
    """Image bytes of one inbound fax from dbo.MailAttachmentContent (the binary column is found by itself)."""
    if not content_id:
        return None
    cur = conn.cursor()
    try:
        cur.execute("SELECT TOP 1 * FROM dbo.MailAttachmentContent WITH (NOLOCK) WHERE Id = ?", (content_id,))
        row = cur.fetchone()
        if not row:
            return None
        cols = [c[0] for c in cur.description]
    finally:
        cur.close()
    best, comp = None, None
    for name, val in zip(cols, row):
        if isinstance(val, (bytes, bytearray, memoryview)):
            b = bytes(val)
            if best is None or len(b) > len(best):
                best = b
        elif "compression" in name.lower():
            comp = val
    if best is None or len(best) < 32:
        return None
    return _decode_content(best, comp)
