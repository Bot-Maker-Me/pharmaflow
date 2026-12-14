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


def _find_all_by_id(root: Any, auto_id: str) -> Optional[List[Any]]:
    """Every descendant of `root` with this automation id in ONE UIA call (walking the tree control by control costs a
    COM round trip per control: seconds on a busy Kroll screen). None = not available here, walk instead."""
    try:
        from pywinauto.uia_defines import IUIA
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_element_info import UIAElementInfo
        iuia = IUIA()
        cond = iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_AutomationIdPropertyId, auto_id)
        arr = root.element_info.element.FindAll(iuia.tree_scope["descendants"], cond)
        return [UIAWrapper(UIAElementInfo(arr.GetElement(i))) for i in range(arr.Length)]
    except Exception:  # noqa: BLE001
        return None


def _screen_texts(fast: bool = True) -> List[str]:
    """Every control's text on Kroll's windows, in screen order. Fast path: one UIA call per window that returns all names
    at once (cached); falls back to walking control by control."""
    texts: List[str] = []
    for w in kroll_windows():
        try:
            if not fast:
                raise RuntimeError("walk")
            from pywinauto.uia_defines import IUIA
            iuia = IUIA()
            req = iuia.iuia.CreateCacheRequest()
            req.AddProperty(iuia.UIA_dll.UIA_NamePropertyId)
            arr = w.element_info.element.FindAllBuildCache(iuia.tree_scope["descendants"], iuia.true_condition, req)
            texts += [str(arr.GetElement(i).CachedName or "") for i in range(arr.Length)]
            continue
        except Exception:  # noqa: BLE001
            pass
        for c in _walk(w):
            try:
                texts.append(c.window_text())
            except Exception:  # noqa: BLE001
                texts.append("")
    return texts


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
        return pack_sizes_from_texts(_screen_texts()) or pack_sizes_from_texts(_screen_texts(fast=False))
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
        n = count_from_texts(_screen_texts())
        return n if n is not None else count_from_texts(_screen_texts(fast=False))   # the counter may only show via the walk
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


def profile_screen() -> Optional[bool]:
    """True when Kroll's PATIENT PROFILE is on screen: it has a bright lime-green OK button at the top right that the Rx Dropoff
    form does not. Read from the screen picture because Kroll does not expose these controls to Windows (F7 greyed, Modify, labels
    were all unreadable). None = could not look."""
    try:
        from PIL import ImageGrab
        for w in kroll_windows():
            if "dropoff" not in (w.window_text() or "").lower():
                continue
            r = w.rectangle()
            box = (r.left + int(r.width() * 0.45), r.top + int(r.height() * 0.08), r.right - 10, r.top + int(r.height() * 0.24))
            img = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
            img = img.resize((max(img.width // 2, 1), max(img.height // 2, 1)))
            lime = sum(1 for (a, b, c) in img.getdata() if a < 70 and b > 215 and c < 70)
            return lime > 120
        return None
    except Exception:  # noqa: BLE001
        return None


def read_and_close_comment(close: bool = True) -> Optional[str]:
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
            if close:
                try:
                    ok_btn.invoke()               # UI Automation press: no mouse position involved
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


# ---------- Patient Profile (Shift+F3): pick the drug's most recent Rx ----------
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


def profile_window() -> Optional[Any]:
    """Kroll's 'Patient Profile for <name>' window (Shift+F3), or None."""
    for w in kroll_windows():
        for c in [w] + list(_safe_children(w)):
            try:
                if (c.window_text() or "").lower().startswith("patient profile"):
                    return c
            except Exception:  # noqa: BLE001
                continue
    return None


def _safe_children(c: Any) -> List[Any]:
    try:
        return list(c.children())
    except Exception:  # noqa: BLE001
        return []


def _rows_with_cells(grid: Any) -> List[Dict[str, Any]]:
    """Every row of a Kroll list with ALL its cells: one cached UIA call, else walking."""
    try:
        from pywinauto.uia_defines import IUIA
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_element_info import UIAElementInfo
        iuia = IUIA()
        req = iuia.iuia.CreateCacheRequest()
        for prop in (iuia.UIA_dll.UIA_NamePropertyId, iuia.UIA_dll.UIA_AutomationIdPropertyId):
            req.AddProperty(prop)
        req.TreeScope = iuia.tree_scope["subtree"]
        el = grid.element_info.element.BuildUpdatedCache(req)
        kids = el.GetCachedChildren()
        out = []
        for i in range(kids.Length if kids else 0):
            r = kids.GetElement(i)
            if not (r.CachedAutomationId or "").startswith("Row "):
                continue
            cells = r.GetCachedChildren()
            out.append({"cells": [str(cells.GetElement(j).CachedName or "") for j in range(cells.Length if cells else 0)],
                        "ctrl": UIAWrapper(UIAElementInfo(r))})
        if out:
            return out
    except Exception:  # noqa: BLE001
        pass
    out = []
    for r in _safe_children(grid):
        try:
            if (r.element_info.automation_id or "").startswith("Row "):
                out.append({"cells": [_text(k) for k in r.children()], "ctrl": r})
        except Exception:  # noqa: BLE001
            continue
    return out


def profile_grid(win: Any) -> Optional[Any]:
    """The Rx list inside the Patient Profile window: the control whose children are 'Row ...'."""
    for c in _walk(win):
        try:
            kids = c.children()
        except Exception:  # noqa: BLE001
            continue
        if any((k.element_info.automation_id or "").startswith("Row ") for k in kids[:3]):
            return c
    return None


# ---------- One-call snapshot of a Kroll window ----------
# Walking Kroll's controls one by one costs a Windows round trip per control (seconds). One UIA call with a cache request
# returns the whole tree with names, types, rectangles and checkbox states; everything below reads that snapshot.
_CT = {}


def _ct(name: str) -> int:
    if not _CT:
        try:
            from pywinauto.uia_defines import IUIA
            d = IUIA().UIA_dll
            for k in ("Edit", "CheckBox", "DataItem", "ListItem", "Text", "Custom", "Table", "DataGrid", "List", "Window", "Pane"):
                _CT[k] = int(getattr(d, f"UIA_{k}ControlTypeId"))
        except Exception:  # noqa: BLE001
            pass
    return _CT.get(name, -1)


def snapshot(win: Any, max_nodes: int = 8000) -> Optional[Dict[str, Any]]:
    """The window's whole control tree in ONE UIA call: {name, ct, id, rect, toggle, kids}. None = not available."""
    try:
        from pywinauto.uia_defines import IUIA
        iuia = IUIA()
        d = iuia.UIA_dll
        req = iuia.iuia.CreateCacheRequest()
        for prop in (d.UIA_NamePropertyId, d.UIA_ControlTypePropertyId, d.UIA_AutomationIdPropertyId,
                     d.UIA_BoundingRectanglePropertyId, d.UIA_ValueValuePropertyId, d.UIA_ToggleToggleStatePropertyId,
                     d.UIA_IsOffscreenPropertyId):
            req.AddProperty(prop)
        req.TreeScope = iuia.tree_scope["subtree"]
        root = win.element_info.element.BuildUpdatedCache(req)
    except Exception:  # noqa: BLE001
        return None
    count = [0]

    def node(el: Any) -> Dict[str, Any]:
        count[0] += 1
        try:
            r = el.CachedBoundingRectangle
            rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:  # noqa: BLE001
            rect = (0, 0, 0, 0)
        name = ""
        try:
            name = str(el.CachedName or "")
        except Exception:  # noqa: BLE001
            pass
        value = ""
        try:
            value = str(el.GetCachedPropertyValue(d.UIA_ValueValuePropertyId) or "")
        except Exception:  # noqa: BLE001
            pass
        toggle = None
        try:
            toggle = int(el.GetCachedPropertyValue(d.UIA_ToggleToggleStatePropertyId))
        except Exception:  # noqa: BLE001
            pass
        offscreen = False
        try:
            offscreen = bool(el.GetCachedPropertyValue(d.UIA_IsOffscreenPropertyId))
        except Exception:  # noqa: BLE001
            pass
        n = {"name": name.strip(), "value": value.strip(), "ct": int(el.CachedControlType or 0), "id": str(el.CachedAutomationId or ""),
             "rect": rect, "toggle": toggle, "off": offscreen, "kids": []}
        try:
            kids = el.GetCachedChildren()
        except Exception:  # noqa: BLE001
            kids = None
        if kids is not None and count[0] < max_nodes:
            for i in range(kids.Length):
                n["kids"].append(node(kids.GetElement(i)))
        return n

    return node(root)


def _nodes(n: Optional[Dict[str, Any]]):
    if not n:
        return
    yield n
    for k in n["kids"]:
        yield from _nodes(k)


def _visible(n: Dict[str, Any]) -> bool:
    l, t, r, b = n["rect"]
    return not n.get("off") and r - l > 2 and b - t > 2


def _click_rect(rect: Tuple[int, int, int, int], dx: Optional[int] = None) -> None:
    from pywinauto import mouse
    l, t, r, b = rect
    mouse.click(button="left", coords=(l + (dx if dx is not None else min(60, max((r - l) // 4, 8))), (t + b) // 2))


def _node_text(n: Dict[str, Any]) -> str:
    return (n.get("name") or n.get("value") or "").strip()


def snap_label_edit(tree: Dict[str, Any], label_test, below: bool = True) -> Optional[Dict[str, Any]]:
    """The edit box of a label (same line to its right, else just below) from a snapshot."""
    edit = _ct("Edit")
    edits = [n for n in _nodes(tree) if n["ct"] == edit and _visible(n)]
    labels = [n for n in _nodes(tree) if n["ct"] != edit and _visible(n) and _node_text(n)
              and label_test(_node_text(n).lower().rstrip(":").strip())]
    for lab in labels:
        ll, lt, lr, lb = lab["rect"]
        cy = (lt + lb) // 2
        right = [(e["rect"][0] - lr, e) for e in edits if e["rect"][0] >= ll + 5 and e["rect"][1] - 6 <= cy <= e["rect"][3] + 6
                 and e["rect"][2] - e["rect"][0] > 20]
        if right:
            return min(right, key=lambda x: x[0])[1]
        if below:
            under = [(e["rect"][1] - lb, e) for e in edits if lb - 6 <= e["rect"][1] <= lb + 45 and abs(e["rect"][0] - ll) <= 60
                     and e["rect"][2] - e["rect"][0] > 40]
            if under:
                return min(under, key=lambda x: x[0])[1]
    return None


def snap_checkbox(tree: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    cb = _ct("CheckBox")
    return next((n for n in _nodes(tree) if n["ct"] == cb and _node_text(n).lower() == name and _visible(n)), None)


def snap_untick(tree: Dict[str, Any], name: str) -> None:
    box = snap_checkbox(tree, name)
    if box is not None and box.get("toggle") == 1:
        _click_rect(box["rect"], dx=8)
        time.sleep(0.4)


def snap_lists(tree: Dict[str, Any]) -> List[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
    """Every list-like control in the snapshot with its rows: a container whose children are rows (each a run of cells,
    or one item with a name). Rows are {cells, rect}."""
    out = []
    for n in _nodes(tree):
        kids = [k for k in n["kids"] if _visible(k)]
        if len(kids) < 1:
            continue
        rows = []
        for k in kids:
            cells = [_node_text(c) for c in k["kids"]]
            if not any(cells):
                cells = [_node_text(k)]
            if any(cells) and (k["id"].startswith("Row ") or len(k["kids"]) >= 2 or k["ct"] in (_ct("DataItem"), _ct("ListItem"))):
                rows.append({"cells": cells, "rect": k["rect"]})
        if rows:
            out.append((n, rows))
    return out


def _rows_by(tree: Optional[Dict[str, Any]], score) -> List[Dict[str, Any]]:
    """The rows of the list in the snapshot that best fits `score(cells) -> bool`."""
    best, best_n = [], 0
    for _n, rows in snap_lists(tree) if tree else []:
        hits = sum(1 for r in rows if score(r["cells"]))
        if hits > best_n:
            best, best_n = rows, hits
    return best


_DATE_CELL = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{4}\s*$")


def pick_from_history(names: List[str], generic: str, strength: str, log=print) -> Dict[str, Any]:
    """In the open Patient Profile (Shift+F3): find this drug's most recent Rx (top first, paging down), click it and press
    Enter. NEVER types text here (letters are commands: I = inactivate, F = refill, D = detail). {"why": "unreadable"} =
    Kroll does not expose this list's rows: the caller closes it and uses the drug search instead."""
    from pywinauto.keyboard import send_keys
    win = None
    end = time.monotonic() + 4.0
    while win is None and time.monotonic() < end:
        win = profile_window()
        if win is None:
            time.sleep(0.3)
    if win is None:
        return {"ok": False, "why": "no_window"}
    is_rx_row = lambda cells: any(_DATE_CELL.match(c or "") for c in cells)
    rows = _rows_by(snapshot(win), is_rx_row)
    if not rows:                                               # snapshot unavailable or empty: the older readers
        grid = profile_grid(win)
        rows = [{"cells": r["cells"], "rect": tuple(getattr(r["ctrl"].rectangle(), a) for a in ("left", "top", "right", "bottom"))}
                for r in (_rows_with_cells(grid) if grid is not None else [])]
    if not rows:
        log("history list not readable through UI Automation")
        return {"ok": False, "why": "unreadable"}
    try:
        _click_rect(rows[0]["rect"])                          # focus the list (selects row 1 only)
        time.sleep(0.3)
        send_keys("^{HOME}")
        time.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass
    last_first = None
    for _page in range(15):                                    # up to ~300 Rxs, newest first
        rows = _rows_by(snapshot(win), is_rx_row) or rows
        idx = history_match([r["cells"] for r in rows], names, generic, strength)
        if idx is not None:
            row = rows[idx]
            _click_rect(row["rect"])
            time.sleep(0.4)
            send_keys("{ENTER}")
            closed_by = time.monotonic() + 3.0
            while time.monotonic() < closed_by and profile_window() is not None:
                time.sleep(0.25)
            label = " ".join(c for c in row["cells"] if c and re.search(r"[A-Za-z]", c))[:80]
            return {"ok": True, "row": label, "closed": profile_window() is None}
        first = "|".join(rows[0]["cells"])
        if first == last_first:                               # paging no longer moves: the end of the list
            break
        last_first = first
        send_keys("{PGDN}")
        time.sleep(0.5)
    send_keys("{ESC}")                                        # Back to Patient: nothing chosen
    time.sleep(0.5)
    return {"ok": False, "why": "not_found"}


def close_profile() -> None:
    """Close the Patient Profile without doing anything (Esc = Back to Patient)."""
    from pywinauto.keyboard import send_keys
    if profile_window() is not None:
        send_keys("{ESC}")
        end = time.monotonic() + 2.0
        while time.monotonic() < end and profile_window() is not None:
            time.sleep(0.25)


def rx_window() -> Optional[Any]:
    """Kroll's '1-Rx Dropoff Form' window (else the first Kroll window)."""
    wins = kroll_windows()
    for w in wins:
        try:
            if "dropoff" in (w.window_text() or "").lower().replace(" ", "").replace("-", ""):
                return w
        except Exception:  # noqa: BLE001
            continue
    return wins[0] if wins else None


def _row_grids(win: Any) -> List[Any]:
    """Every list in the window that has 'Row ...' children (one cached UIA call; walking as the fallback)."""
    out: List[Any] = []
    try:
        from pywinauto.uia_defines import IUIA
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_element_info import UIAElementInfo
        iuia = IUIA()
        req = iuia.iuia.CreateCacheRequest()
        req.AddProperty(iuia.UIA_dll.UIA_AutomationIdPropertyId)
        arr = win.element_info.element.FindAllBuildCache(iuia.tree_scope["descendants"], iuia.true_condition, req)
        walker = iuia.iuia.ControlViewWalker
        seen = set()
        for i in range(arr.Length):
            el = arr.GetElement(i)
            if (el.CachedAutomationId or "").startswith("Row "):
                parent = walker.GetParentElement(el)
                key = tuple(parent.GetRuntimeId() or ())
                if key not in seen:
                    seen.add(key)
                    out.append(UIAWrapper(UIAElementInfo(parent)))
        return out
    except Exception:  # noqa: BLE001
        pass
    for c in _walk(win):
        try:
            if any((k.element_info.automation_id or "").startswith("Row ") for k in c.children()[:3]):
                out.append(c)
        except Exception:  # noqa: BLE001
            continue
    return out


def choose_drug_row(rows_cells: List[List[str]], din: str, names: List[str], generic: str, strength: str, qty: float) -> Optional[int]:
    """Which row of Kroll's drug search to take: the row(s) with our DIN (a DIN search lists one row per pack size: the pack
    that fits the quantity), else the product name / generic at the same strength. None = no safe choice."""
    want = (din or "").lstrip("0")
    def has_din(cells: List[str]) -> bool:
        return bool(want) and any(re.sub(r"\D", "", c).lstrip("0") == want for c in cells if re.fullmatch(r"\s*\d{5,8}\s*", c or ""))
    num_m = re.search(r"\d+(?:\.\d+)?", strength or "")
    num = num_m.group(0) if num_m else ""

    def strength_ok(cells: List[str]) -> bool:
        """The row's strength cells (a number with a unit) must include ours; rows that show none are accepted."""
        if not num:
            return True
        strs = [c for c in cells if re.search(r"\d\s*(mg|mcg|ug|g|ml|iu|units?|%)", (c or "").lower())]
        if not strs:
            return True
        return any(re.search(rf"(?<![\d.]){re.escape(num)}(?:\.0+)?(?![\d.])", c) for c in strs)

    idxs = [i for i, cells in enumerate(rows_cells) if has_din(cells)]
    if not idxs:
        idxs = [i for i, cells in enumerate(rows_cells) if history_match([cells], names, generic, strength) == 0 and strength_ok(cells)]
    if not idxs:
        return None
    packs = []
    for i in idxs:
        p = pack_sizes_from_texts(rows_cells[i])
        packs.append(p[0] if p else 0)
    if qty > 0 and any(packs):
        j = pick_pack(packs, qty)
        if j is not None:
            return idxs[j]
    return idxs[0]


def drug_search_ready(timeout: float = 4.0) -> bool:
    """After F5: wait for Kroll's drug search (its 'Mixture' / 'Advanced' boxes or 'Search Criteria'), untick 'Advanced',
    and click into 'Search Criteria' when it can be found (Kroll puts the cursor there by itself anyway)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        win = rx_window()
        tree = snapshot(win) if win is not None else None
        if tree is not None:
            box = snap_label_edit(tree, lambda t: t == "search criteria")
            if box is not None or snap_checkbox(tree, "mixture") is not None:
                snap_untick(tree, "advanced")
                if box is not None:
                    _click_rect(box["rect"])
                    time.sleep(0.2)
                return True
        time.sleep(0.3)
    return False


def pick_drug(din: str, names: List[str], generic: str, strength: str, qty: float, log=print) -> Dict[str, Any]:
    """In Kroll's drug search (after the search ran): choose the product row, click it and press Enter. When the list
    cannot be read but the search was by DIN, Enter takes the highlighted first row (that DIN's product)."""
    from pywinauto.keyboard import send_keys
    win = rx_window()
    if win is None:
        return {"ok": False, "why": "no_window"}
    is_drug_row = lambda cells: any(re.fullmatch(r"\s*\d{5,8}\s*", c or "") for c in cells) or \
        any(re.search(r"\d\s*(mg|mcg|ug|g|ml|iu|units?|%)", (c or "").lower()) for c in cells)
    rows: List[Dict[str, Any]] = []
    end = time.monotonic() + 4.0
    while time.monotonic() < end:
        rows = _rows_by(snapshot(win), is_drug_row)
        if rows and choose_drug_row([r["cells"] for r in rows], din, names, generic, strength, qty) is not None:
            break
        time.sleep(0.4)
    if not rows:
        if din:                                               # a DIN search lists only that product: take the top row
            send_keys("{ENTER}")
            time.sleep(1.0)
            return {"ok": True, "row": f"DIN {din} (the first pack Kroll listed)", "closed": True, "blind": True}
        return {"ok": False, "why": "no_rows"}
    idx = choose_drug_row([r["cells"] for r in rows], din, names, generic, strength, qty)
    if idx is None:
        return {"ok": False, "why": "no_match", "count": len(rows)}
    row = rows[idx]
    _click_rect(row["rect"])
    time.sleep(0.4)
    send_keys("{ENTER}")
    closed = False
    end = time.monotonic() + 3.0
    while time.monotonic() < end:
        time.sleep(0.3)
        tree = snapshot(rx_window()) if rx_window() is not None else None
        if tree is None or snap_checkbox(tree, "mixture") is None:
            closed = True
            break
    label = " ".join(c for c in row["cells"] if (c or "").strip())[:90]
    return {"ok": True, "row": label, "closed": closed}


def focus_form_field(labels: List[str]) -> bool:
    """Click into a field of the Rx Dropoff Form by its label ('sig', 'disp qty', ...). False = not found (nothing clicked)."""
    win = rx_window()
    tree = snapshot(win) if win is not None else None
    if tree is None:
        return False
    for lab in labels:
        box = snap_label_edit(tree, lambda t, lab=lab: t == lab, below=False)
        if box is not None:
            _click_rect(box["rect"])
            time.sleep(0.2)
            return True
    return False


def doctor_search_ready() -> bool:
    """Kroll's doctor search (F7): untick 'Advanced' (with it ticked the typing lands in the Address box and nothing is
    found) and click the main '[Last, First] [.Code] OR [Phone]' box when it can be found. One snapshot per window."""
    for w in kroll_windows():
        tree = snapshot(w)
        if tree is None:
            continue
        adv = snap_checkbox(tree, "advanced")
        box = snap_label_edit(tree, lambda t: t.startswith("[last, first]"))
        if adv is None and box is None:
            continue
        snap_untick(tree, "advanced")
        if box is not None:
            _click_rect(box["rect"])
            time.sleep(0.3)
        return True
    return False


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


def _grid_rows_fast(grid: Any) -> List[Dict[str, Any]]:
    """The whole list (rows and their first cells) in ONE UIA call via a cached subtree, instead of a call per cell."""
    from pywinauto.uia_defines import IUIA
    from pywinauto.controls.uiawrapper import UIAWrapper
    from pywinauto.uia_element_info import UIAElementInfo
    iuia = IUIA()
    req = iuia.iuia.CreateCacheRequest()
    for prop in (iuia.UIA_dll.UIA_NamePropertyId, iuia.UIA_dll.UIA_AutomationIdPropertyId, iuia.UIA_dll.UIA_ValueValuePropertyId):
        req.AddProperty(prop)
    req.TreeScope = iuia.tree_scope["subtree"]
    el = grid.element_info.element.BuildUpdatedCache(req)
    kids = el.GetCachedChildren()
    rows: List[Dict[str, Any]] = []
    for i in range(kids.Length if kids else 0):
        r = kids.GetElement(i)
        if not (r.CachedAutomationId or "").startswith("Row "):
            continue
        cells = r.GetCachedChildren()
        vals = []
        for j in range(min(cells.Length if cells else 0, 3)):
            c = cells.GetElement(j)
            v = c.CachedName or ""
            if not v:
                try:
                    v = c.GetCachedPropertyValue(iuia.UIA_dll.UIA_ValueValuePropertyId) or ""
                except Exception:  # noqa: BLE001
                    v = ""
            vals.append(str(v).strip())
        if len(vals) >= 2:
            rows.append({"date": vals[0], "desc": vals[1], "ctrl": UIAWrapper(UIAElementInfo(r))})
    return rows


def _grid_rows(grid: Any) -> List[Dict[str, Any]]:
    try:
        fast = _grid_rows_fast(grid)
        if any(parse_kroll_dt(r["date"]) for r in fast):
            return fast
    except Exception:  # noqa: BLE001
        pass
    rows: List[Dict[str, Any]] = []
    try:
        kids = grid.children()
    except Exception:  # noqa: BLE001
        return rows
    for r in kids:
        try:
            if not (r.element_info.automation_id or "").startswith("Row "):
                continue
            cells = [_text(k) for k in r.children()[:2]]
        except Exception:  # noqa: BLE001
            continue
        if len(cells) >= 2:
            rows.append({"date": cells[0], "desc": cells[1], "ctrl": r})
    return rows


LAST_GRID_NOTE = ""
_GRID_CACHE: Tuple[Any, float] = (None, 0.0)


def fax_grid() -> Optional[Any]:
    """THE Inbound Docs list. Kroll uses the same control id (Grid_dbgGrid) for other lists too (Callbacks, Mail, ...), so the
    first one found can be an empty or unrelated list: pick the visible one whose rows are fax rows (a date + a sender)."""
    global LAST_GRID_NOTE, _GRID_CACHE
    cached, when = _GRID_CACHE
    if cached is not None and time.monotonic() - when < 90:
        try:                                              # still on screen and still the fax list: reuse it (no search)
            if cached.is_visible() and any(parse_kroll_dt(r["date"]) for r in _grid_rows(cached)[:3]):
                return cached
        except Exception:  # noqa: BLE001
            pass
        _GRID_CACHE = (None, 0.0)
    grids: List[Any] = []
    wins = kroll_windows()
    for w in wins:
        fast = _find_all_by_id(w, FAX_LIST_ID)
        if fast is not None:
            grids += fast
            continue
        for c in _walk(w):
            try:
                if c.element_info.automation_id == FAX_LIST_ID:
                    grids.append(c)
            except Exception:  # noqa: BLE001
                continue
    best, best_score = None, -1
    for g in grids:
        rows = _grid_rows(g)
        faxlike = sum(1 for r in rows if parse_kroll_dt(r["date"]) and digits(r["desc"]))
        try:
            visible = bool(g.is_visible())
        except Exception:  # noqa: BLE001
            visible = False
        score = faxlike * 10 + (5 if visible else 0)
        if score > best_score:
            best, best_score = g, score
    LAST_GRID_NOTE = f"Kroll windows: {len(wins)}, lists named {FAX_LIST_ID}: {len(grids)}"
    if best is not None and best_score >= 10:
        _GRID_CACHE = (best, time.monotonic())
    return best


def show_kroll() -> None:
    """Un-minimise Kroll's windows and bring the one holding the fax list to the front (a minimised window hides its rows)."""
    restored = False
    for w in kroll_windows():
        try:
            if w.is_minimized():
                w.restore()
                restored = True
        except Exception:  # noqa: BLE001
            pass
    if restored:
        time.sleep(0.5)
    try:
        g = fax_grid()
        (g.top_level_parent() if g is not None else kroll_windows()[0]).set_focus()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.25)


def read_fax_rows() -> List[Dict[str, Any]]:
    """Rows of the Inbound Docs list as {date, desc, ctrl}. Only rows Kroll currently shows."""
    grid = fax_grid()
    return _grid_rows(grid) if grid is not None else []


def _focus_main() -> None:
    grid = fax_grid()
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
        grid = fax_grid()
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


def thumb_diff(a: List[int], b: List[int]) -> float:
    """Mean absolute difference (0-255) between two small grey thumbnails of the same size."""
    if not a or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def preview_thumb(grid: Any) -> Optional[List[int]]:
    """Small grey thumbnail of Kroll's fax preview (the area right of the list). Compared before/after a selection: if the
    selection really changed the loaded fax, the picture changes. Reads the screen only."""
    try:
        from PIL import ImageGrab
        g = grid.rectangle()
        win = grid.top_level_parent().rectangle()
        box = (g.right + 12, g.top + 8, win.right - 12, g.bottom - 8)
        if box[2] - box[0] < 80 or box[3] - box[1] < 80:
            return None
        img = ImageGrab.grab(bbox=box, all_screens=True).convert("L").resize((64, 64))
        return list(img.getdata())
    except Exception:  # noqa: BLE001
        return None


def _wait_preview(grid: Any, old: Optional[List[int]], timeout: float) -> Optional[List[int]]:
    """Wait until Kroll's preview differs from `old` and has stopped changing (finished drawing). The new picture, or None."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        time.sleep(0.25)
        now = preview_thumb(grid)
        if old is not None and now is not None and thumb_diff(old, now) > 3.0:
            settle = time.monotonic() + 4.0
            while time.monotonic() < settle:                    # a multi-page fax draws in steps: wait for a still picture
                time.sleep(0.3)
                nxt = preview_thumb(grid)
                if nxt is not None and thumb_diff(now, nxt) <= 1.5:
                    return nxt
                now = nxt if nxt is not None else now
            return now
    return None


def select_row(row: Dict[str, Any], log=print) -> bool:
    """Make `row` the fax Kroll has LOADED (F2 processes the loaded document, not the row that merely has the cursor).
    The blue highlight alone is never trusted: Kroll can highlight one row while still showing (and F2-processing) another,
    usually the last fax it loaded. So: click the row, step ONE row away with the arrow key and wait for that fax to load,
    step back and wait for the preview to change again, then check the highlight is on our row. Otherwise nothing is opened."""
    global LAST_SELECT_NOTE
    LAST_SELECT_NOTE = ""
    from pywinauto import mouse
    from pywinauto.keyboard import send_keys

    def same(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        return a["date"] == b["date"] and a["desc"] == b["desc"]

    rows = read_fax_rows()
    rows = [rows[i] for i in sorted(range(len(rows)), key=lambda i: rows[i]["ctrl"].rectangle().top)]
    idx = next((i for i, r in enumerate(rows) if same(r, row)), None)
    if idx is None:
        log("the fax is no longer in the list")
        return False
    grid = fax_grid()
    if grid is None:
        LAST_SELECT_NOTE = " The fax list was not found."
        return False
    try:
        _focus_main()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.5)                                              # Kroll can refresh the list when it comes to the front
    fresh = read_fax_rows()
    fresh = [fresh[i] for i in sorted(range(len(fresh)), key=lambda i: fresh[i]["ctrl"].rectangle().top)]
    j = next((i for i, r in enumerate(fresh) if same(r, row)), None)
    if j is not None:
        rows, idx = fresh, j
    grid = fax_grid() or grid

    g, rc = grid.rectangle(), rows[idx]["ctrl"].rectangle()
    if rc.top < g.top - 2 or rc.bottom > g.bottom + 2 or rc.height() < 6:
        LAST_SELECT_NOTE = " The fax row is not fully visible in Kroll's list (scroll the list so it shows, or select the fax yourself)."
        return False
    x, y = rc.left + min(60, max(rc.width() // 4, 10)), (rc.top + rc.bottom) // 2
    if not (g.left <= x <= g.right and g.top <= y <= g.bottom):
        LAST_SELECT_NOTE = " The click position was outside Kroll's list, so nothing was clicked."
        return False

    for attempt in (1, 2):
        mouse.click(button="left", coords=(x, y))               # puts the keyboard in the list and the cursor on our row
        time.sleep(0.6)
        if len(rows) == 1:                                       # nothing else to load: the only fax is the loaded one
            log("only one fax in the list")
            return True
        away, back = ("{DOWN}", "{UP}") if idx < len(rows) - 1 else ("{UP}", "{DOWN}")
        start = preview_thumb(grid)
        send_keys(away)                                          # load the neighbour (forces Kroll to change the loaded fax)
        mid = _wait_preview(grid, start, 4.0) or preview_thumb(grid)   # no change = the neighbour was the stale fax: fine
        send_keys(back)                                          # back to our row: Kroll must load it now
        got = _wait_preview(grid, mid, 10.0)
        marked = highlighted_rows(rows)
        # Kroll's highlight can lag and its header text may not be readable, so these only decide together: the preview
        # changed back to a fax, or the highlight is on our row. The real check comes after F2 (the Sort Pages date).
        if (got is not None and marked in ([idx], [])) or marked == [idx]:
            log(f"row {idx + 1} of {len(rows)} selected (attempt {attempt}, preview changed: {got is not None}, highlight {marked or 'unreadable'})")
            return True
        log(f"attempt {attempt}: row {idx + 1} not selected (preview changed: {got is not None}, highlight {marked})")
    LAST_SELECT_NOTE = (" Kroll did not load this fax in its preview, so F2 would have opened a different fax. Nothing was opened. "
                        "Click the fax in Kroll yourself, wait for its picture to show, then press Do it again.")
    return False


def select_row_keys(row: Dict[str, Any], log=print) -> bool:
    """Select a row with the keyboard only (Ctrl+Home, then Down): moves Kroll's own current record, which is what F2 opens."""
    from pywinauto import mouse
    from pywinauto.keyboard import send_keys
    rows = read_fax_rows()
    rows = [rows[i] for i in sorted(range(len(rows)), key=lambda i: rows[i]["ctrl"].rectangle().top)]
    idx = next((i for i, r in enumerate(rows) if r["date"] == row["date"] and r["desc"] == row["desc"]), None)
    grid = fax_grid()
    if idx is None or grid is None:
        return False
    try:
        rc = rows[0]["ctrl"].rectangle()
        mouse.click(button="left", coords=(rc.left + min(60, max(rc.width() // 4, 10)), (rc.top + rc.bottom) // 2))
    except Exception:  # noqa: BLE001
        _focus_main()
    time.sleep(1.0)
    send_keys("^{HOME}")
    time.sleep(1.0)
    for _ in range(idx):
        send_keys("{DOWN}")
        time.sleep(0.35)
    time.sleep(2.0)                                               # let Kroll load the fax under the cursor
    log(f"row {idx + 1} of {len(rows)} selected with the keyboard")
    return True


def _texts_of(ctrl: Any) -> List[str]:
    out: List[str] = []
    for c in _walk(ctrl):
        is_edit = (getattr(c.element_info, "control_type", "") or "") == "Edit"
        for get in ((lambda: c.window_text(), lambda: c.element_info.name, lambda: c.iface_value.CurrentValue) if is_edit
                    else (lambda: c.element_info.name,)):
            try:
                v = (get() or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if v and v not in out:
                out.append(v)
    return out


def sort_window_date() -> Optional[dt.datetime]:
    """The 'Date' Kroll shows in the Sort Pages window = when the fax that F2 opened arrived. None = not readable."""
    sw = find(class_name=SORT_CLASS)
    if sw is None:
        return None
    tree = snapshot(sw)
    texts = [x for n in _nodes(tree) for x in (n["name"], n["value"]) if x] if tree else []
    for t in texts + _texts_of(sw):
        got = parse_kroll_dt(t)
        if got:
            return got
        m = re.search(r"\d{4}[-/]\d{2}[-/]\d{2}\s+\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?", t)
        if m and parse_kroll_dt(m.group(0)):
            return parse_kroll_dt(m.group(0))
    return None


def close_sort_window(log=print) -> bool:
    """Close the Sort Pages window WITHOUT processing (the window's own close, like the X): the fax stays Pending."""
    sw = find(class_name=SORT_CLASS)
    if sw is None:
        return True
    try:
        sw.close()
    except Exception as exc:  # noqa: BLE001
        log(f"could not close the Sort Pages window: {exc}")
        return False
    end = time.monotonic() + 6.0
    while time.monotonic() < end:
        time.sleep(0.4)
        if find(class_name=SORT_CLASS) is None:
            return True
    return False


LAST_OPEN_NOTE = ""


DEST_SEEN = ""


def _combo_value(combo: Any) -> str:
    """What the destination box shows now, read every way Kroll may expose it."""
    vals = []
    for get in (lambda: combo.iface_value.CurrentValue, lambda: combo.selected_text(), lambda: combo.window_text(),
                lambda: combo.element_info.name):
        try:
            v = get()
            if v:
                vals.append(str(v))
        except Exception:  # noqa: BLE001
            continue
    try:
        import win32gui  # type: ignore
        h = combo.handle
        if h:
            vals.append(win32gui.GetWindowText(h) or "")
    except Exception:  # noqa: BLE001
        pass
    return " | ".join(vals).lower()


def choose_destination(combo: Any, log=print) -> bool:
    """Set Kroll's Sort Pages destination to 'Use to process prescription(s)'. Four independent ways, each checked:
    1 UIA select, 2 the drop-down's own list (a separate popup window in Kroll, not inside the box), 3 the keyboard one item
    at a time (no type-ahead: in this box every letter jumps to another item), 4 Windows' own combo-box message."""
    global DEST_SEEN
    from pywinauto.keyboard import send_keys
    done = lambda: USE_TO_PROCESS in _combo_value(combo)
    if done():
        return True
    seen: List[str] = []
    # 1. UIA select by text
    try:
        texts = [t for t in (combo.texts() or []) if t]
        seen += texts
        target = next((t for t in texts if USE_TO_PROCESS in t.lower()), None)
        if target:
            combo.select(target)
            time.sleep(0.5)
            if done():
                log("destination chosen (select)")
                return True
    except Exception as exc:  # noqa: BLE001
        log(f"destination: select failed ({str(exc)[:80]})")
    # 2. open the list and click the item wherever Kroll draws it (inside the box, or a popup list window of Kroll)
    try:
        try:
            combo.expand()
        except Exception:  # noqa: BLE001
            combo.click_input()
        time.sleep(0.6)
        pools = [combo] + list(kroll_windows())
        try:
            from pywinauto import Desktop
            pools += [w for w in Desktop(backend="uia").windows() if (w.element_info.class_name or "") in ("ComboLBox", "TComboBoxListBox", "#32769")]
        except Exception:  # noqa: BLE001
            pass
        hit = None
        for pool in pools:
            for c in _walk(pool):
                try:
                    if (c.element_info.control_type or "") in ("ListItem", "MenuItem", "DataItem", "Text"):
                        t = _text(c)
                        if t and t not in seen:
                            seen.append(t)
                        if USE_TO_PROCESS in t.lower() and c.is_visible():
                            hit = c
                            break
                except Exception:  # noqa: BLE001
                    continue
            if hit is not None:
                break
        if hit is not None:
            try:
                hit.select()
            except Exception:  # noqa: BLE001
                hit.click_input()
            time.sleep(0.6)
            if done():
                log("destination chosen (list item)")
                return True
        try:
            combo.collapse()
        except Exception:  # noqa: BLE001
            send_keys("{ESC}")
        time.sleep(0.3)
    except Exception as exc:  # noqa: BLE001
        log(f"destination: list failed ({str(exc)[:80]})")
    # 3. keyboard, one item at a time, checking each (Home first; down then up)
    try:
        try:
            combo.top_level_parent().set_focus()
        except Exception:  # noqa: BLE001
            pass
        combo.set_focus()
        time.sleep(0.3)
        send_keys("{HOME}")
        time.sleep(0.4)
        if done():
            log("destination chosen (keyboard)")
            return True
        for key in ("{DOWN}", "{UP}"):
            for _ in range(20):
                send_keys(key)
                time.sleep(0.35)
                if done():
                    log("destination chosen (keyboard)")
                    return True
    except Exception as exc:  # noqa: BLE001
        log(f"destination: keyboard failed ({str(exc)[:80]})")
    # 4. Windows' combo-box message (CB_SELECTSTRING + change notice), through the win32 backend
    try:
        from pywinauto.controls.win32_controls import ComboBoxWrapper
        h = combo.handle
        if h:
            w32 = ComboBoxWrapper(h)
            items = [t for t in w32.item_texts() if t]
            seen += [t for t in items if t not in seen]
            target = next((t for t in items if USE_TO_PROCESS in t.lower()), None)
            if target:
                w32.select(target)
                time.sleep(0.6)
                if done():
                    log("destination chosen (win32)")
                    return True
    except Exception as exc:  # noqa: BLE001
        log(f"destination: win32 failed ({str(exc)[:80]})")
    DEST_SEEN = "; ".join(seen[:12])
    log(f"destination not chosen; box shows '{_combo_value(combo)}'; items seen: {DEST_SEEN or 'none'}")
    return False


def open_fax_as_prescription(row: Dict[str, Any], log=print) -> Dict[str, Any]:
    """Select the row, F2, 'Use to process prescription(s)', Process. Stops when the Rx Dropoff Form is open."""
    from pywinauto.keyboard import send_keys

    def fail(step: str, why: str) -> Dict[str, Any]:
        return {"ok": False, "step": step, "error": why}

    global LAST_OPEN_NOTE
    LAST_OPEN_NOTE = ""
    _dpi_aware()
    want = parse_kroll_dt(row.get("date", ""))
    for attempt in (1, 2):
        log(f"1/5 selecting the fax in Inbound Docs (attempt {attempt})")
        picked = select_row(row, log) if attempt == 1 else select_row_keys(row, log)
        if not picked:
            if attempt == 1:
                continue
            return fail("select", "could not select the right fax (nothing was opened)." + LAST_SELECT_NOTE)

        log("2/5 pressing F2")
        send_keys("{F2}")
        if wait_for(class_name=SORT_CLASS) is None:
            return fail("F2", "the sort-pages window did not open")
        # Kroll's F2 does not always open the row on screen (it opened the last fax while another was shown): the Sort
        # Pages window says which fax it really is. A different fax is closed unprocessed and the fax selected again.
        got = sort_window_date()
        if got is None:
            LAST_OPEN_NOTE = " Could not read the fax date in Kroll's Sort Pages window: check the fax shown is the right one."
            log("Sort Pages date not readable: not verified")
            break
        if want is None or abs((got - want).total_seconds()) <= 180:
            log(f"Sort Pages shows the fax from {got:%Y-%m-%d %H:%M}: the right fax")
            break
        log(f"F2 opened the fax from {got:%Y-%m-%d %H:%M}, not {row.get('date')}: closing it unprocessed")
        if not close_sort_window(log):
            return fail("F2", f"Kroll opened a different fax (received {got:%Y-%m-%d %H:%M}). Nothing was processed: close Kroll's "
                              "Sort Pages window yourself (the X), then press Do it again.")
        time.sleep(1.0)
        if attempt == 2:
            return fail("F2", f"Kroll kept opening a different fax (received {got:%Y-%m-%d %H:%M}) and it was closed unprocessed. "
                              "Click the fax in Kroll yourself, press F2 there, then use the steps below.")

    log("3/5 choosing 'Use to process prescription(s)'")
    combo = wait_for(DEST_ID, timeout=3)
    if combo is None:
        # A fax with several pages opens with its pages under "Unprocessed Pages" and no document yet: add one (the green +)
        # so the destination box appears. Only buttons that clearly ADD a document are pressed; never delete / remove / process.
        sw = find(class_name=SORT_CLASS)
        names: List[str] = []
        if sw is not None:
            try:
                for c in _walk(sw):
                    nm = (_text(c) or "").strip()
                    aid = (c.element_info.automation_id or "").strip()
                    if nm or aid:
                        names.append(f"{(c.element_info.control_type or '?')}:{nm or '-'}|{aid or '-'}")
            except Exception:  # noqa: BLE001
                pass
            for c in _walk(sw):
                try:
                    low = f"{_text(c)} {c.element_info.automation_id or ''}".lower()
                    if re.search(r"\b(add|new|create)\b|btnadd|btnnew", low) and not re.search(r"delete|remove|process|save|later|cancel|close|star|favou?rite", low):
                        log(f"adding a document with '{_text(c) or c.element_info.automation_id}'")
                        try:
                            c.invoke()
                        except Exception:  # noqa: BLE001
                            c.click_input()
                        break
                except Exception:  # noqa: BLE001
                    continue
            combo = wait_for(DEST_ID, timeout=5)
        if combo is None:
            seen = "; ".join(dict.fromkeys(names))[:600]
            return fail("destination", "the destination box was not found (this fax may have several pages: add a document with the green + in Kroll, "
                                       "then press Do it again). Window controls: " + (seen or "none readable"))

    ok_dest = choose_destination(combo, log)
    if not ok_dest:
        # Never get stuck here: staff pick it in Kroll (2 clicks) and the steps carry on once the Rx Dropoff Form opens.
        log("could not choose 'Use to process prescription(s)': waiting for staff to pick it and press Process")
        LAST_OPEN_NOTE = (" PharmFlow could not choose 'Use to process prescription(s)' itself: you picked it in Kroll, "
                          "so it carried on.")
        if wait_for(class_name=DROPOFF_CLASS, timeout=75) is None:
            return fail("destination", "could not choose 'Use to process prescription(s)' in Kroll's Sort Pages window (nothing was "
                                       "processed). Pick it in the <Unknown> box at the top, press Process, then press Do it's "
                                       "steps 1-4 below." + (f" Kroll listed: {DEST_SEEN}" if DEST_SEEN else ""))
        return {"ok": True, "step": "dropoff-open"}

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
        print(f"(Kroll windows seen: {len(kroll_windows())}; list control found: {fax_grid() is not None}; {LAST_GRID_NOTE})")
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
