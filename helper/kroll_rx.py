"""Kroll driver, part 3 of 4: filling the Rx (the guided steps after the fax is open).

  history (Shift+F3)    pick_from_history: click the drug's row and press Enter; "unreadable" if Kroll hides the rows
  new drug (F5)         drug_search_ready, choose_drug_row, pick_drug (DIN row, pack that fits the quantity)
  Sig / Disp Qty        focus_form_field clicks the labelled box
  doctor (F7)           doctor_search_ready: untick Advanced, click the main search box
"""
import re
import time
from typing import Any, Dict, List, Optional

from kroll_text import _DATE_CELL, history_match, pack_sizes_from_texts, pick_pack
from kroll_screen import _click_rect, _rows_by, _rows_with_cells, kroll_windows, profile_grid, profile_window, snap_checkbox, snap_label_edit, snap_untick, snapshot


# ---------- Patient Profile (Shift+F3): find the drug's row, click it, Enter ----------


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


# ---------- New drug (F5) and the Rx form's fields ----------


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


# ---------- Doctor search (F7) ----------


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
