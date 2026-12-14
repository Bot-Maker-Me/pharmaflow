"""Kroll driver, part 1 of 4: pure logic (no screen, no Windows). Everything here is tested in helper/tests.

  dates and the sender's number      parse_kroll_dt, sender_number, digits
  which fax row is the staff's fax   match_row (sender's number + closest time within 10 min)
  counters and pack sizes            count_from_texts, pack_sizes_from_texts, pick_pack
  which history row is this drug     history_match (Kroll's product names or the generic, same strength)
Screen ids and window classes of Kroll are kept here too, so every other part reads them from one place.
"""
import datetime as dt
import re
from typing import Any, Dict, List, Optional


FAX_LIST_ID = "Grid_dbgGrid"
DEST_ID = "cmbDestination"
PROCESS_BTN_ID = "btnProcess"
SORT_CLASS = "TDocumentReconciliationForm"
DROPOFF_CLASS = "TRxWorkflowDropOffForm"
USE_TO_PROCESS = "process prescription"          # the choice "Use to process prescription(s)"
STEP_TIMEOUT = 12.0


# ---------- pure helpers (tested without Kroll) ----------
def parse_kroll_dt(text: str) -> Optional[dt.datetime]:
    """'27/11/2026 7:22:42 PM', '27/11/2026 19:22', '2026-11-27 19:22:42' or '2026/11/27 19:22' (Sort Pages) -> datetime."""
    t = (text or "").strip()
    m = re.match(r"^(\d{4})[-/](\d{2})[-/](\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$", t)
    if m:
        y, mo, d, h, mi, s = (int(x or 0) for x in m.groups())
        return dt.datetime(y, mo, d, h, mi, s)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])?$", t)
    if not m:
        return None
    d, mo, y, h, mi, s, ap = m.groups()
    h = int(h)
    if ap:
        h = h % 12 + (12 if ap.lower() == "pm" else 0)
    try:
        return dt.datetime(int(y), int(mo), int(d), h, int(mi), int(s or 0))
    except ValueError:
        return None


def digits(text: str) -> List[str]:
    return re.findall(r"\d{7,}", text or "")


def sender_number(text: str) -> str:
    """The SENDER's number in a fax description: '19052251269 (14504977782)' -> 5225... (the first number; the one in brackets
    can be the fax service's line, shared by many faxes). 'Unite (19056879338)' -> the bracket number (no number before it)."""
    t = re.sub(r"^\s*fax\s+", "", text or "", flags=re.I)
    d = digits(t.split("(")[0]) or digits(t)
    return d[0][-10:] if d else ""


def match_row(rows: List[Dict[str, str]], received_label: str, from_label: str) -> Dict[str, Any]:
    """Pick the list row for one fax: a shared phone number and a close time. The list shows no seconds and its time can
    be a minute or two off the database time, so a row with the same phone number may differ by up to 3 minutes; a row
    matched on time alone (unknown sender) must be within a minute. The closest row wins; a tie needs a person."""
    want = parse_kroll_dt(received_label)
    sender = sender_number(from_label)
    nums = {sender} if sender else set()
    hits = []
    for r in rows:
        got = parse_kroll_dt(r.get("date", ""))
        if not (want and got):
            continue
        gap = abs((got - want).total_seconds())
        same_phone = bool(sender and sender == sender_number(r.get("desc", "")))
        unknown = "unknown" in r.get("desc", "").lower()
        # Same sender: the database time is when the fax finished arriving, Kroll's list shows when it started, so a long
        # multi-page fax can differ by several minutes. Up to 10 minutes; the closest row wins and the Sort Pages date check
        # after F2 still guards the choice. Unknown sender (time only): 3 minutes.
        if same_phone and gap <= 600:
            hits.append((gap, r))
        elif (not nums or unknown) and gap <= 180:
            hits.append((gap, r))
    if not hits:
        near = sorted(((abs((parse_kroll_dt(r.get("date", "")) - want).total_seconds()) if want and parse_kroll_dt(r.get("date", "")) else 1e9, r)
                       for r in rows), key=lambda h: h[0])[:3]
        same = [r for r in rows if sender and sender == sender_number(r.get("desc", ""))]
        seen = ", ".join(f"{r.get('date')} {r.get('desc', '')[:24]}" for _, r in near)
        return {"ok": False, "error": (f"looking for {received_label} from {from_label or 'unknown sender'}; Kroll's Pending list has "
                                       f"{len(rows)} faxes, {len(same)} from that number. Closest in time: {seen or 'none'}. "
                                       "If the fax was already processed in Kroll it is no longer in Pending.")}
    hits.sort(key=lambda h: h[0])
    if len(hits) > 1 and abs(hits[0][0] - hits[1][0]) < 20:
        # Kroll's list drops the seconds, so its minute is the fax time cut down to the minute: prefer that row.
        floor = want.replace(second=0, microsecond=0)
        exact = [h for h in hits if parse_kroll_dt(h[1].get("date", "")) == floor]
        if len(exact) == 1:
            return {"ok": True, "row": exact[0][1]}
        # Still several rows from the same sender in the same minute (two pages / the same fax sent twice): open the
        # first and tell staff to check the patient on the fax image.
        return {"ok": True, "row": (exact or hits)[0][1], "tie": len(exact or hits)}
    if hits[0][0] > 180:
        return {"ok": True, "row": hits[0][1], "far": int(hits[0][0] // 60)}
    return {"ok": True, "row": hits[0][1]}


def count_from_texts(texts: List[str]) -> Optional[int]:
    """Number of patients in Kroll's search result from the texts on screen: '0' ... 'No Records Found' / '1' ... 'Record Found'."""
    for i, t in enumerate(texts):
        low = (t or "").strip().lower()
        m = re.match(r"^(\d+)\s+records?\s+found$", low)
        if m:
            return int(m.group(1))
        if low.startswith("no record"):
            return 0
        if re.match(r"^records?\s+found$", low):
            for prev in reversed(texts[max(0, i - 4):i]):
                if re.fullmatch(r"\d+", (prev or "").strip()):
                    return int(prev.strip())
    return None


_STRENGTH_RE = re.compile(r"^[\d.,/ ]+\s*(mg|mcg|ug|g|ml|iu|units?|%)\b", re.I)


def pack_sizes_from_texts(texts: List[str]) -> List[int]:
    """Pack sizes of the drug rows Kroll lists, top to bottom: a whole number followed by a strength cell ('30', '10mg')."""
    out: List[int] = []
    for i in range(len(texts) - 1):
        a, b = (texts[i] or "").strip(), (texts[i + 1] or "").strip()
        if re.fullmatch(r"\d{1,5}", a) and _STRENGTH_RE.match(b):
            out.append(int(a))
    return out


def pick_pack(packs: List[int], qty: float) -> Optional[int]:
    """Index of the row whose pack size fits the quantity: exact pack first, else the largest pack that divides it evenly."""
    if not packs or qty <= 0:
        return None
    for i, p in enumerate(packs):
        if p == qty:
            return i
    fits = [(p, i) for i, p in enumerate(packs) if p > 0 and qty % p == 0]
    if fits:
        return max(fits)[1] if len({p for p, _ in fits}) > 1 else fits[0][1]
    return None


# ---------- Patient Profile (Shift+F3): which history row is this drug ----------
def _brand_heads(names: List[str]) -> List[str]:
    """'M-Eslon 10mg CAP (Extended...)' -> 'm-eslon'; 'Mint-Rosuvastatin** 20mg' -> 'mint-rosuvastatin'."""
    out: List[str] = []
    for n in names:
        head = re.split(r"\d", (n or "").lower(), maxsplit=1)[0]
        head = re.sub(r"[^a-z\- ]+", " ", head).split("(")[0].strip()
        first = head.split()[0] if head.split() else ""
        for h in (first,):
            h = h.strip("-")
            if len(h) >= 3 and h not in out and h not in ("tab", "tabs", "cap", "caps", "the"):
                out.append(h)
    return out


def history_match(rows_cells: List[List[str]], names: List[str], generic: str, strength: str) -> Optional[int]:
    """Index of the first (most recent) row whose drug cell is this drug: a product name Kroll uses for it (or the generic)
    and, when that cell shows a strength, the same strength. None = not in the rows given."""
    heads = _brand_heads(names)
    gen = re.sub(r"[^a-z]", "", (generic or "").lower())
    num_m = re.search(r"\d+(?:\.\d+)?", strength or "")
    num = num_m.group(0).rstrip("0").rstrip(".") if num_m and "." in num_m.group(0) else (num_m.group(0) if num_m else "")
    for i, cells in enumerate(rows_cells):
        for cell in cells:
            low = re.sub(r"[*]+", "", (cell or "").lower())
            words = re.sub(r"[^a-z0-9.\- ]+", " ", low)
            hit = any(re.search(rf"(?<![a-z]){re.escape(h)}(?![a-z])", words) for h in heads) or (len(gen) > 3 and gen in re.sub(r"[^a-z]", "", low))
            if not hit:
                continue
            if num and re.search(r"\d", words):
                if not re.search(rf"(?<![\d.]){re.escape(num)}(?:\.0+)?(?![\d.])", words):
                    break                                     # this drug at another strength: not this row
            return i
    return None


_DATE_CELL = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{4}\s*$")
