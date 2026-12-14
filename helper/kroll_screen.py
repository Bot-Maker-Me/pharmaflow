"""Kroll driver, part 2 of 4: reading Kroll's screen (Windows UI Automation through pywinauto).

  Kroll's windows             kroll_windows, show_kroll, patient_hits, profile_screen, comment dialog
  one-call snapshot           snapshot(win) reads a whole window in ONE UIA call (fast); snap_* read from it
  Patient Profile list        profile_window, profile_grid, _rows_with_cells
  controls by id, fax list    find, wait_for, fax_grid (Inbound Docs, cached 90 s), read_fax_rows
Nothing here types into Kroll except clicks on a found control (_click_rect).
"""
import time
from typing import Tuple, Any, Dict, List, Optional

from kroll_text import count_from_texts, digits, FAX_LIST_ID, parse_kroll_dt, STEP_TIMEOUT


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


# ---------- Controls by id, and the Inbound Docs fax list (fax_grid, cached 90 s) ----------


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
