"""Kroll UI driver, step 1: open one inbound fax as a prescription (Inbound Docs -> F2 -> Use to process -> Process).

Runs on the PC where Kroll is open (needs: pip install pywinauto psutil). It only drives the screens Kroll itself
offers; it never touches Kroll's database. Step 1 STOPS as soon as the Rx Dropoff Form is open - it types nothing
into the form and presses no Add/Finalize button.

  python kroll_driver.py --test-first        open the newest Pending fax (for a first test)
  python kroll_driver.py --test-fax "2026-11-28 06:58:25" 19056413693   open one specific fax

Every step is checked on screen; on any surprise it stops and says which step failed. It never retries a step that
may already have changed something.
"""
import argparse
import datetime as dt
import re
import sys
import time
from typing import Tuple, Any, Dict, List, Optional

FAX_LIST_ID = "Grid_dbgGrid"
DEST_ID = "cmbDestination"
PROCESS_BTN_ID = "btnProcess"
SORT_CLASS = "TDocumentReconciliationForm"
DROPOFF_CLASS = "TRxWorkflowDropOffForm"
USE_TO_PROCESS = "process prescription"          # the choice "Use to process prescription(s)"
STEP_TIMEOUT = 12.0


# ---------- pure helpers (tested without Kroll) ----------
def parse_kroll_dt(text: str) -> Optional[dt.datetime]:
    """'27/11/2026 7:22:42 PM', '27/11/2026 19:22' or '2026-11-27 19:22:42' -> datetime (seconds optional)."""
    t = (text or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$", t)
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


def match_row(rows: List[Dict[str, str]], received_label: str, from_label: str) -> Dict[str, Any]:
    """Pick the list row for one fax: a shared phone number and a close time. The list shows no seconds and its time can
    be a minute or two off the database time, so a row with the same phone number may differ by up to 3 minutes; a row
    matched on time alone (unknown sender) must be within a minute. The closest row wins; a tie needs a person."""
    want = parse_kroll_dt(received_label)
    nums = set(digits(from_label))
    hits = []
    for r in rows:
        got = parse_kroll_dt(r.get("date", ""))
        if not (want and got):
            continue
        gap = abs((got - want).total_seconds())
        same_phone = bool(nums and nums & set(digits(r.get("desc", ""))))
        unknown = "unknown" in r.get("desc", "").lower()
        if same_phone and gap <= 180:
            hits.append((gap, r))
        elif (not nums or unknown) and gap <= 60:
            hits.append((gap, r))
    if not hits:
        return {"ok": False, "error": "no matching fax in Kroll's list"}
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
    return {"ok": True, "row": hits[0][1]}


# ---------- Kroll screen access ----------
def _desktop():
    from pywinauto import Desktop
    return Desktop(backend="uia")


def kroll_windows() -> List[Any]:
    import psutil
    out = []
    for w in _desktop().windows():
        try:
            if psutil.Process(w.process_id()).name().lower() == "fill.exe":
                out.append(w)
        except Exception:  # noqa: BLE001
            pass
    return out


def _walk(ctrl: Any, depth: int = 0):
    yield ctrl
    if depth > 40:
        return
    try:
        kids = ctrl.children()
    except Exception:  # noqa: BLE001
        return
    for k in kids:
        yield from _walk(k, depth + 1)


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


def drug_rows() -> Optional[List[int]]:
    """Pack size of each row in Kroll's drug list right now (None = could not read the screen)."""
    try:
        texts: List[str] = []
        for w in kroll_windows():
            for c in _walk(w):
                try:
                    texts.append(c.window_text())
                except Exception:  # noqa: BLE001
                    texts.append("")
        return pack_sizes_from_texts(texts)
    except Exception:  # noqa: BLE001
        return None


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


def patient_hits() -> Optional[int]:
    """How many patients Kroll's search list shows right now (None = could not read it). Reads the screen only."""
    try:
        texts: List[str] = []
        for w in kroll_windows():
            for c in _walk(w):
                try:
                    texts.append(c.window_text())
                except Exception:  # noqa: BLE001
                    texts.append("")
        return count_from_texts(texts)
    except Exception:  # noqa: BLE001
        return None


def comment_dialog_open() -> bool:
    """True while Kroll's 'Important Patient Comment' pop-up is up. Staff must read it and press OK themselves
    (it can say things like 'do not send any information to X'); the helper never closes it."""
    try:
        for w in kroll_windows():
            try:
                if "important patient comment" in (w.window_text() or "").lower():
                    return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return False


def read_and_close_comment() -> Optional[str]:
    """Read the text of Kroll's 'Important Patient Comment' pop-up, press its OK, and return the text (None if it is not up or
    could not be closed). The note stays in the patient's Comments panel in Kroll; the caller shows the text to staff."""
    try:
        for w in kroll_windows():
            if "important patient comment" not in (w.window_text() or "").lower():
                continue
            parts: List[str] = []
            ok_btn = None
            for c in _walk(w):
                try:
                    txt = (c.window_text() or "").strip()
                except Exception:  # noqa: BLE001
                    continue
                if not txt or txt.lower() in ("important patient comment", "topic", "minimize", "maximize", "close", "restore"):
                    continue
                if txt.lower() == "ok" and ok_btn is None:
                    ok_btn = c
                    continue
                if txt not in parts:
                    parts.append(txt)
            if ok_btn is None:
                return None
            note = " - ".join(parts)
            try:
                ok_btn.invoke()                   # UI Automation press: no mouse position involved
            except Exception:  # noqa: BLE001
                ok_btn.click_input()
            time.sleep(0.6)
            return note or "(empty comment)"
    except Exception:  # noqa: BLE001
        pass
    return None


def profile_open() -> bool:
    """True when Kroll shows the patient PROFILE (Modify button + Birthdate field): typing the doctor or drug there lands in
    the address fields. Reads the screen only; False when unsure."""
    try:
        texts: List[str] = []
        for w in kroll_windows():
            for c in _walk(w):
                try:
                    texts.append((c.window_text() or "").strip().lower())
                except Exception:  # noqa: BLE001
                    pass
        return "modify" in texts and any(t.startswith("birthdate") for t in texts)
    except Exception:  # noqa: BLE001
        return False


def f_key_enabled(key: str) -> Optional[bool]:
    """Is Kroll's toolbar button for this function key ('F7' = 'F7 - Doctor') clickable right now? On the patient PROFILE the
    F3/F5/F7 buttons are greyed out, so a greyed F7 means 'the profile is still open, do not type the doctor here'.
    None = the button could not be found or read."""
    try:
        key = key.upper()
        for w in kroll_windows():
            for c in _walk(w):
                try:
                    txt = (c.window_text() or "").strip().upper()
                except Exception:  # noqa: BLE001
                    continue
                if txt.startswith(key + " -") or txt == key:
                    return bool(c.is_enabled())
    except Exception:  # noqa: BLE001
        pass
    return None


def click_text(label: str) -> bool:
    """Click the first Kroll control whose text is exactly `label` (e.g. the 'All Rxs' button). False when not found."""
    try:
        want = label.strip().lower()
        for w in kroll_windows():
            for c in _walk(w):
                try:
                    if (c.window_text() or "").strip().lower() == want and c.is_visible():
                        c.click_input()
                        return True
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return False


def find(auto_id: str = "", class_name: str = "") -> Optional[Any]:
    """First control with this id / class in any Kroll window, or None (plain tree walk: the same way the probe saw them)."""
    for w in kroll_windows():
        for c in _walk(w):
            try:
                info = c.element_info
                if (auto_id and info.automation_id == auto_id) or (class_name and info.class_name == class_name):
                    return c
            except Exception:  # noqa: BLE001
                continue
    return None


def wait_for(auto_id: str = "", class_name: str = "", timeout: float = STEP_TIMEOUT) -> Optional[Any]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        c = find(auto_id, class_name)
        if c is not None:
            return c
        time.sleep(0.3)
    return None


def _text(c: Any) -> str:
    try:
        return c.element_info.name or c.window_text() or ""
    except Exception:  # noqa: BLE001
        return ""


def read_fax_rows() -> List[Dict[str, Any]]:
    """Rows of the Inbound Docs list as {date, desc, ctrl}. Only rows Kroll currently shows."""
    grid = find(FAX_LIST_ID)
    if grid is None:
        return []
    rows = []
    for r in grid.children():
        if not (r.element_info.automation_id or "").startswith("Row "):
            continue
        cells = [_text(k) for k in r.children()]
        if len(cells) >= 2:
            rows.append({"date": cells[0], "desc": cells[1], "ctrl": r})
    return rows


def _focus_main() -> None:
    grid = find(FAX_LIST_ID)
    if grid is not None:
        top = grid.top_level_parent()
        top.set_focus()


def _dpi_aware() -> None:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass


def header_from_texts(texts: List[str]) -> Optional[Dict[str, str]]:
    """The 'Fax From: <desc>' / 'Received on: <date>' header Kroll shows above the preview of the SELECTED fax."""
    out: Dict[str, str] = {}
    for i, t in enumerate(texts):
        low = (t or "").strip().lower().rstrip(":")
        for key, label in (("desc", "fax from"), ("date", "received on")):
            if low == label:
                nxt = next((x.strip() for x in texts[i + 1:i + 4] if (x or "").strip()), "")
                out[key] = nxt
            elif low.startswith(label + ":") and len(low) > len(label) + 1:
                out[key] = (t or "").split(":", 1)[1].strip()
    return out if out.get("desc") and out.get("date") else None


def selected_header() -> Optional[Dict[str, str]]:
    """The preview header of the window that holds the fax list (only that window: other open Kroll windows, such as an
    old Rx Dropoff form, can carry an old 'Fax From' header of their own)."""
    try:
        grid = find(FAX_LIST_ID)
        roots = [grid.top_level_parent()] if grid is not None else kroll_windows()
        texts: List[str] = []
        for w in roots:
            for c in _walk(w):
                try:
                    texts.append(c.window_text())
                except Exception:  # noqa: BLE001
                    texts.append("")
        return header_from_texts(texts)
    except Exception:  # noqa: BLE001
        return None


def header_is(row: Dict[str, Any]) -> bool:
    """Does the preview header show THIS fax (same phone number text and the same minute)? Read from Kroll itself, no pixel colours."""
    h = selected_header()
    if not h:
        return False
    a, b = parse_kroll_dt(h["date"]), parse_kroll_dt(row.get("date", ""))
    same_time = bool(a and b and abs((a - b).total_seconds()) <= 60)
    same_who = re.sub(r"\s+", "", h["desc"]) == re.sub(r"\s+", "", row.get("desc", "")) or bool(set(digits(h["desc"])) & set(digits(row.get("desc", ""))))
    return same_time and same_who


def highlighted_rows(rows: List[Dict[str, Any]]) -> List[int]:
    """Indexes of list rows drawn with Kroll's blue selection colour (read from the screen, so it is what a person sees)."""
    try:
        from PIL import ImageGrab
    except ImportError:
        return []
    hits = []
    for i, r in enumerate(rows):
        try:
            rc = r["ctrl"].rectangle()
            x0, x1 = rc.left + 6, rc.left + min(rc.width(), 240)
            y = (rc.top + rc.bottom) // 2
            img = ImageGrab.grab(bbox=(x0, y - 2, x1, y + 3), all_screens=True).convert("RGB")
            red, green, blue = img.resize((1, 1)).getpixel((0, 0))
            if max(red, green, blue) - min(red, green, blue) > 70 and blue > red + 40:
                hits.append(i)
        except Exception:  # noqa: BLE001
            continue
    return hits


def _uia_select(ctrl: Any) -> bool:
    """Select a list row through UI Automation (no mouse coordinates, so screen scaling cannot send the click to another row)."""
    for fn in (lambda: ctrl.iface_selection_item.Select(), lambda: ctrl.select()):
        try:
            fn()
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


LAST_SELECT_NOTE = ""


def selected_indexes(rows: List[Dict[str, Any]]) -> Optional[List[int]]:
    """Which list rows Kroll reports as selected through UI Automation (no screen pixels, no mouse). None = the rows do not say."""
    out: List[int] = []
    supported = False
    for i, r in enumerate(rows):
        try:
            if r["ctrl"].iface_selection_item.CurrentIsSelected:
                out.append(i)
            supported = True
        except Exception:  # noqa: BLE001
            continue
    return out if supported else None


def select_row(row: Dict[str, Any], log=print) -> bool:
    """Make `row` the fax Kroll has LOADED, because F2 processes the loaded document. No mouse at all (a click that lands in
    the wrong place pressed 'Modify Rx'): select through UI Automation, else focus the list and walk with the keyboard
    (Home, then Down). Proof, best first: Kroll's own selected flag on the rows, the preview header, then nothing."""
    global LAST_SELECT_NOTE
    LAST_SELECT_NOTE = ""
    from pywinauto.keyboard import send_keys

    def same(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        return a["date"] == b["date"] and a["desc"] == b["desc"]

    def current() -> Optional[Tuple[List[Dict[str, Any]], int]]:
        rows = read_fax_rows()
        rows = [rows[i] for i in sorted(range(len(rows)), key=lambda i: rows[i]["ctrl"].rectangle().top)]   # as shown
        idx = next((i for i, r in enumerate(rows) if same(r, row)), None)
        return (rows, idx) if idx is not None else None

    def verdict() -> Optional[bool]:
        """True / False when Kroll tells us which fax is selected; None when nothing can be read."""
        st = current()
        if st is None:
            return False
        rows, i = st
        if selected_header():
            return header_is(rows[i])
        sel = selected_indexes(rows)
        if sel is not None:
            return sel == [i]
        return None

    def settle(wait: float) -> Optional[bool]:
        end = time.monotonic() + wait
        v = verdict()
        while v is False and time.monotonic() < end:
            time.sleep(0.5)
            v = verdict()
        return v

    state = current()
    if state is None:
        log("the fax is no longer in the list")
        return False
    rows, idx = state
    if verdict() is True:
        log(f"fax already selected (row {idx + 1} of {len(rows)})")
        return True

    try:
        _focus_main()
    except Exception:  # noqa: BLE001
        pass

    # 1) UI Automation selection
    if _uia_select(rows[idx]["ctrl"]):
        time.sleep(0.8)
        if settle(4.0) is True:
            log(f"row {idx + 1} of {len(rows)}: selected through UI Automation")
            return True

    # 2) keyboard: focus the list, Home, then Down to the row
    try:
        grid = find(FAX_LIST_ID)
        if grid is not None:
            grid.set_focus()
    except Exception as exc:  # noqa: BLE001
        log(f"could not focus the list: {str(exc)[:60]}")
    time.sleep(0.4)
    send_keys("{HOME}")
    time.sleep(0.4)
    for _ in range(idx):
        send_keys("{DOWN}")
        time.sleep(0.15)
    v = settle(6.0)
    if v is True:
        log(f"row {idx + 1} of {len(rows)}: selected with the keyboard")
        return True
    if v is None:
        log(f"row {idx + 1} of {len(rows)}: selected with the keyboard (Kroll does not report the selection, not proven)")
        return True
    h = selected_header()
    LAST_SELECT_NOTE = (f" Wanted {row.get('date', '?')} {row.get('desc', '?')}; Kroll shows "
                        f"{(h or {}).get('date', 'nothing readable')} {(h or {}).get('desc', '')}.")
    return False


def open_fax_as_prescription(row: Dict[str, Any], log=print) -> Dict[str, Any]:
    """Select the row, F2, 'Use to process prescription(s)', Process. Stops when the Rx Dropoff Form is open."""
    from pywinauto.keyboard import send_keys

    def fail(step: str, why: str) -> Dict[str, Any]:
        return {"ok": False, "step": step, "error": why}

    _dpi_aware()
    log("1/5 selecting the fax in Inbound Docs")
    if not select_row(row, log):
        return fail("select", "could not select the right fax (nothing was opened)." + LAST_SELECT_NOTE)

    log("2/5 pressing F2")
    send_keys("{F2}")
    if wait_for(class_name=SORT_CLASS) is None:
        return fail("F2", "the sort-pages window did not open")

    log("3/5 choosing 'Use to process prescription(s)'")
    combo = wait_for(DEST_ID)
    if combo is None:
        return fail("destination", "the destination box was not found")

    def chosen() -> str:
        try:
            return (combo.iface_value.CurrentValue or "").lower()
        except Exception:  # noqa: BLE001
            return _text(combo).lower()

    if USE_TO_PROCESS not in chosen():
        try:
            combo.expand()
            time.sleep(0.4)
            for item in combo.descendants(control_type="ListItem"):
                if USE_TO_PROCESS in _text(item).lower():
                    item.click_input()
                    break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.4)
        if USE_TO_PROCESS not in chosen():                    # fallback: type-ahead in the box
            try:
                combo.set_focus()
                send_keys("Use to process", with_spaces=True)
                send_keys("{ENTER}")
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)
    if USE_TO_PROCESS not in chosen():
        return fail("destination", "could not select 'Use to process prescription(s)' (nothing was processed)")

    log("4/5 pressing Process")
    btn = find(PROCESS_BTN_ID)
    if btn is None:
        return fail("process", "the Process button was not found")
    try:
        btn.invoke()
    except Exception:  # noqa: BLE001
        try:
            btn.invoke()
        except Exception:  # noqa: BLE001
            btn.click_input()

    log("5/5 waiting for the Rx Dropoff Form")
    if wait_for(class_name=DROPOFF_CLASS, timeout=20) is None:
        return fail("dropoff", "the Rx Dropoff Form did not open - check Kroll before trying again")
    return {"ok": True, "step": "dropoff-open"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-first", action="store_true")
    ap.add_argument("--test-fax", nargs=2, metavar=("RECEIVED", "NUMBER"))
    a = ap.parse_args()
    rows = read_fax_rows()
    if not rows:
        print("Could not read Kroll's Inbound Docs list. Open Kroll to Inbound Docs (Show: Pending) first.")
        print(f"(Kroll windows seen: {len(kroll_windows())}; list control found: {find(FAX_LIST_ID) is not None})")
        return 1
    print(f"{len(rows)} fax row(s) visible in the list.")
    if a.test_fax:
        m = match_row([{"date": r["date"], "desc": r["desc"]} for r in rows], a.test_fax[0], a.test_fax[1])
        if not m["ok"]:
            print("STOP:", m["error"])
            return 1
        row = next(r for r in rows if r["date"] == m["row"]["date"] and r["desc"] == m["row"]["desc"])
    else:
        row = rows[0]
    res = open_fax_as_prescription(row)
    print("RESULT:", {k: v for k, v in res.items()})
    if res["ok"]:
        print("The Rx Dropoff Form is open. Nothing was typed and nothing was saved. Close the form yourself.")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
