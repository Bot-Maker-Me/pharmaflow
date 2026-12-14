"""Kroll driver, part 4 of 4: opening a fax as a prescription ("Do it" in the app).

  select_row / select_row_keys   highlight the staff's fax in Inbound Docs
  F2, then sort_window_date      the Sort Pages window must show the same fax, else close it unprocessed and retry
  choose_destination             'Use to process prescription(s)', tried 4 ways, each checked; staff can pick it
  open_fax_as_prescription       the whole sequence, with how long each stage took
"""
import datetime as dt
import re
import time
from typing import Any, Dict, List, Optional

from kroll_text import DEST_ID, DROPOFF_CLASS, parse_kroll_dt, PROCESS_BTN_ID, SORT_CLASS, USE_TO_PROCESS
from kroll_screen import _focus_main, _nodes, _text, _walk, fax_grid, find, kroll_windows, read_fax_rows, snapshot, wait_for


# ---------- Open a fax (Do it): select the row, F2, check, Use to process, Process ----------


def _dpi_aware() -> None:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass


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
