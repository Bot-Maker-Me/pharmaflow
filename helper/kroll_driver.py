"""Kroll driver: command line for testing on a PC (the code is in kroll_text, kroll_screen, kroll_rx, kroll_fax).

  python kroll_driver.py --test-first        open the newest Pending fax (first test on a new PC)
  python kroll_driver.py --test-fax "2026-11-28 06:58:25" 19056413693   open one specific fax
Tests: helper/tests/test_kroll_driver.py (a fake Kroll that behaves like the real one did in the bug reports).
"""
import argparse
import sys

from kroll_text import match_row
import kroll_screen
from kroll_screen import fax_grid, kroll_windows, read_fax_rows
from kroll_fax import open_fax_as_prescription


# ---------- Command line ----------


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-first", action="store_true")
    ap.add_argument("--test-fax", nargs=2, metavar=("RECEIVED", "NUMBER"))
    a = ap.parse_args()
    rows = read_fax_rows()
    if not rows:
        print("Could not read Kroll's Inbound Docs list. Open Kroll to Inbound Docs (Show: Pending) first.")
        print(f"(Kroll windows seen: {len(kroll_windows())}; list control found: {fax_grid() is not None}; {kroll_screen.LAST_GRID_NOTE})")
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
