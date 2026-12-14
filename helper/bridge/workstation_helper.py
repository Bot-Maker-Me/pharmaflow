"""
workstation_helper.py - the PharmFlow helper on each STAFF PC (next to Kroll). Types into Kroll for staff.

The web app calls it on http://127.0.0.1:48120 (never reachable from the network):
  POST /kroll/open-fax   "Do it": find the fax in Inbound Docs and open it as a prescription (kroll_driver)
  POST /autofill         one Kroll step: patient | doctor | history | drug | sig | qty (_kroll_step)
  GET  /health           the app's "Local Helper Connected" light

The steps (all in _kroll_step)
  patient   F3, name, Enter; reads any patient comment pop-up and shows it in the app
  doctor    F7, #licence (Kroll's licence search), Enter on the doctor
  history   Shift+F3 (Patient Profile, nothing typed there), picks the drug's most recent Rx + Enter;
            if Kroll's list cannot be read, takes the same product through the drug search by DIN
  drug      F5 by the DIN PharmFlow picked (else the name), the right strength/pack, Enter (_new_drug)
  sig, qty  clicks the labelled box on the Rx form and replaces its text
  A step that needs a person returns a message starting with "!" and "Do it" stops there.

Safety: origin allow-list + optional token; only types when Kroll is in front; one step at a time; never logs patient
data. Updates itself from the cloud (check_update) and rolls back if the new version does not start.
Tests: helper/tests/test_steps.py.  First run: python workstation_helper.py --dry-run --verbose
"""

from __future__ import annotations

import argparse
import configparser
import base64
import hashlib
import hmac
import json
import logging
import os
import py_compile
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

# Screen scaling: UI Automation reports physical pixels, so the whole process must be DPI-aware BEFORE pywinauto / pyautogui load.
# Otherwise a mouse click meant for a row in Kroll's list lands at a scaled-down position (it hit the "Modify Rx" button).
try:
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        ctypes.windll.user32.SetProcessDPIAware()
except Exception:  # noqa: BLE001 - not Windows / already set
    pass

from flask import Flask, jsonify, request

try:
    import pyautogui
    import pyperclip
except Exception:
    pyautogui = None
    pyperclip = None

VERSION = "1.5.38"
DEFAULT_PORT = 48120
DEFAULT_HOST = "127.0.0.1"
TARGET_SYSTEMS = ("KROLL", "PROPELRX", "WINRX")
CONFIG_PATH = Path(__file__).resolve().parent / "config.ini"
BASE_DIR = Path(__file__).resolve().parent
UPDATE_URL = "https://pharmaflow-swart.vercel.app/api/agent-update"
MODULE_NAME = re.compile(r"^[a-z][a-z0-9_]*\.py$")     # update files are plain names in this folder (no paths, no *.prev.py)
PENDING_UPDATE = BASE_DIR / "update_pending.json"
UPDATE_EVERY_SEC = 600

DEFAULT_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "https://pharmaflow-swart.vercel.app",
]

DEFAULT_WINDOW_HINTS: Dict[str, str] = {
    "KROLL": "fill.exe",
    "PROPELRX": "propel",
    "WINRX": "winrx",
}

DIN_RE = re.compile(r"^\d{8}$")
MAX_FIELD_LEN = 300

app = Flask(__name__)
log = logging.getLogger("pharmflow.helper")


class Settings:
    allowed_origins: List[str] = list(DEFAULT_ORIGINS)
    token: str = ""
    dry_run: bool = False
    auto_update: bool = True
    require_window_check: bool = True
    window_hints: Dict[str, str] = dict(DEFAULT_WINDOW_HINTS)
    step_delay: float = 0.4
    wait_for_window: float = 10.0


SETTINGS = Settings()
_autofill_lock = threading.Lock()
_lock_since = 0.0
_LOCK_MAX_SEC = 120


def _grab():
    """Take the autofill lock without waiting. A run that has held it for 2+ minutes is stuck (staff closed the window
    mid-run, Kroll hung): drop that lock and use a fresh one, so one stuck run never blocks the helper until a restart."""
    global _autofill_lock, _lock_since
    lk = _autofill_lock
    if lk.acquire(blocking=False):
        _lock_since = time.monotonic()
        return lk
    if time.monotonic() - _lock_since > _LOCK_MAX_SEC:
        log.warning("Autofill lock was held for over %ss: starting fresh", _LOCK_MAX_SEC)
        _autofill_lock = threading.Lock()
        _autofill_lock.acquire()
        _lock_since = time.monotonic()
        return _autofill_lock
    return None


def _drop(lk) -> None:
    try:
        lk.release()
    except RuntimeError:
        pass

if pyautogui is not None:
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.25


class KeystrokeUnavailable(RuntimeError):
    pass


class ValidationError(ValueError):
    pass


class WrongWindow(RuntimeError):
    pass


def load_config(path: Path = CONFIG_PATH) -> None:
    if not path.exists():
        return
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path, encoding="utf-8")
    if not cp.has_section("Helper"):
        return
    origins = cp.get("Helper", "ALLOWED_ORIGINS", fallback="").strip()
    if origins:
        SETTINGS.allowed_origins = [o.strip().rstrip("/") for o in origins.split(",") if o.strip()]
    SETTINGS.token = cp.get("Helper", "TOKEN", fallback="").strip()
    SETTINGS.auto_update = cp.getboolean("Helper", "AUTO_UPDATE", fallback=True)
    SETTINGS.require_window_check = cp.getboolean("Helper", "REQUIRE_WINDOW_CHECK", fallback=True)
    SETTINGS.step_delay = cp.getfloat("Helper", "STEP_DELAY_SEC", fallback=0.4)
    SETTINGS.wait_for_window = cp.getfloat("Helper", "WAIT_FOR_WINDOW_SEC", fallback=10.0)
    for system in TARGET_SYSTEMS:
        hint = cp.get("Helper", f"WINDOW_{system}", fallback="").strip()
        if hint:
            SETTINGS.window_hints[system] = hint.lower()


def _require_backend() -> None:
    if pyautogui is None or pyperclip is None:
        raise KeystrokeUnavailable(
            "pyautogui / pyperclip are unavailable. Install them with "
            "`pip install -r requirements.txt` and run on an interactive Windows desktop."
        )


_api_ready = False


def _win_api():
    """ctypes user32/kernel32 with proper 64-bit handle types (done once)."""
    global _api_ready
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    if not _api_ready:
        H, B, D, I = wintypes.HWND, wintypes.BOOL, wintypes.DWORD, ctypes.c_int
        user32.GetForegroundWindow.restype = H
        user32.GetForegroundWindow.argtypes = []
        user32.IsWindowVisible.argtypes, user32.IsWindowVisible.restype = [H], B
        user32.IsIconic.argtypes, user32.IsIconic.restype = [H], B
        user32.ShowWindow.argtypes, user32.ShowWindow.restype = [H, I], B
        user32.BringWindowToTop.argtypes, user32.BringWindowToTop.restype = [H], B
        user32.SetForegroundWindow.argtypes, user32.SetForegroundWindow.restype = [H], B
        user32.GetWindowTextLengthW.argtypes, user32.GetWindowTextLengthW.restype = [H], I
        user32.GetWindowTextW.argtypes, user32.GetWindowTextW.restype = [H, wintypes.LPWSTR, I], I
        user32.GetWindowThreadProcessId.argtypes = [H, ctypes.POINTER(D)]
        user32.GetWindowThreadProcessId.restype = D
        user32.AttachThreadInput.argtypes, user32.AttachThreadInput.restype = [D, D, B], B
        kernel32.OpenProcess.argtypes = [D, B, D]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, D, wintypes.LPWSTR, ctypes.POINTER(D)]
        _api_ready = True
    return user32, kernel32


def foreground_window_title() -> str:
    if sys.platform != "win32":
        return ""
    import ctypes
    user32, _ = _win_api()
    hwnd = user32.GetForegroundWindow()
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def foreground_process_name(hwnd=None) -> str:
    """Program file name of a window (default: the front one), e.g. 'chrome.exe' (empty if unknown)."""
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        user32, kernel32 = _win_api()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd or user32.GetForegroundWindow(), ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(520)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value.replace("/", "\\").split("\\")[-1]
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass
    return ""


def foreground_window_info() -> str:
    """Window title plus program name; WINDOW_KROLL may match either."""
    title = foreground_window_title()
    exe = foreground_process_name()
    return f"{title} | {exe}" if exe else title


def _title_matches(title: str, hint: str) -> bool:
    """`hint` may hold several words separated by commas: any one of them matching is enough."""
    low = (title or "").lower()
    return bool(low) and any(h.strip() and h.strip() in low for h in hint.split(","))


def _find_window(hint: str):
    """Handle of a visible top-level window whose title or program name matches `hint` (or None)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    user32, _ = _win_api()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _each(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        exe = foreground_process_name(hwnd)
        if _title_matches(f"{buf.value} | {exe}", hint):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(_each, 0)
    return found[0] if found else None


def _bring_to_front(hwnd) -> None:
    """Un-minimise a window and make it the front window (what clicking it would do)."""
    user32, kernel32 = _win_api()
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)            # SW_RESTORE
    user32.keybd_event(0x12, 0, 0, 0)         # tap Alt: Windows then allows the focus change
    user32.keybd_event(0x12, 0, 2, 0)
    fg_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)  # thread id
    my_thread = kernel32.GetCurrentThreadId()
    if fg_thread and fg_thread != my_thread:
        user32.AttachThreadInput(my_thread, fg_thread, True)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if fg_thread and fg_thread != my_thread:
        user32.AttachThreadInput(my_thread, fg_thread, False)


def _check_window(target: str) -> None:
    if not SETTINGS.require_window_check or SETTINGS.dry_run:
        return
    hint = SETTINGS.window_hints.get(target, "")
    # After pressing Push in the browser, the browser is in front: bring the pharmacy
    # program to the front by itself (staff can also click it), then check.
    deadline = time.time() + SETTINGS.wait_for_window
    title = foreground_window_info()
    while not _title_matches(title, hint) and time.time() < deadline:
        hwnd = _find_window(hint)
        if hwnd:
            try:
                _bring_to_front(hwnd)
            except Exception:  # noqa: BLE001
                log.exception("could not focus window")
            time.sleep(0.5)
        else:
            time.sleep(0.5)
        title = foreground_window_info()
    if _title_matches(title, hint):
        time.sleep(0.3)                       # let the window finish coming up before typing
    if not _title_matches(title, hint):
        seen = (title or "").strip()[:90] or "unknown"
        raise WrongWindow(
            f"Could not bring Kroll to the front (front window is '{seen}'; looking for '{hint}'). "
            "Make sure Kroll is open on this PC, then press Push again."
        )


class Typist:
    def press(self, key: str) -> None:
        log.debug("press %s", key)
        if not SETTINGS.dry_run:
            pyautogui.press(key)

    def hotkey(self, *keys: str) -> None:
        log.debug("hotkey %s", "+".join(keys))
        if not SETTINGS.dry_run:
            pyautogui.hotkey(*keys)

    def paste(self, text: str) -> None:
        log.debug("paste <%d chars>", len(text))
        if SETTINGS.dry_run:
            return
        previous: Optional[str]
        try:
            previous = pyperclip.paste()
        except Exception:
            previous = None
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.15)
        if previous is not None:
            pyperclip.copy(previous)

    def type_text(self, text: str) -> None:
        log.debug("type <%d chars>", len(text))
        if not SETTINGS.dry_run:
            pyautogui.typewrite(text)

    def wait(self) -> None:
        if not SETTINGS.dry_run:
            time.sleep(SETTINGS.step_delay)


# Step-by-step Kroll entry (Rx Dropoff Form). Staff keep the judgement calls (is it the right
# patient, is the drug in the history, which product); the helper does the typing for one step.
KROLL_STEPS = {
    "patient": ("patient_lookup",),
    "doctor": ("prescriber_license",),
    "history": ("drug_name",),
    "drug": ("drug_name",),
    "sig": ("sig_text",),
    "qty": ("quantity",),
}


def _new_drug(t: Typist, data: dict, term_override: str = "") -> str:
    """Kroll's drug search (F5): search the DIN of PharmFlow's pick (else the name), choose the product row, Enter."""
    names = [n for n in (data.get("history_names") or "").split("\n") if n]
    term = (term_override or str(data["drug_name"])).strip()
    # The app sends the DIN only when it is a Kroll product, else the drug name (every strength is listed, the row is
    # then chosen by Kroll's product names + strength). A fax DIN that is not a Kroll product only helps choose the row.
    din = term if re.fullmatch(r"\d{8}", term) else (data.get("din_code") or "")
    t.press("f5")
    if SETTINGS.dry_run:
        return f"dry-run: would search Kroll's drugs for {term}"
    import kroll_driver
    if not kroll_driver.drug_search_ready():
        return "!Kroll's drug search (F5) did not open. Make sure the Rx Dropoff Form is open, then press this step again."
    t.hotkey("ctrl", "a")
    t.paste(term)
    time.sleep(0.2)
    t.press("enter")                                       # runs the search
    time.sleep(1.0)
    try:
        qty = float(data.get("quantity") or 0)
    except ValueError:
        qty = 0.0
    generic = (data.get("drug_name") if not re.fullmatch(r"\d{8}", term) else "") or ""
    res = kroll_driver.pick_drug(din, names, generic, data.get("strength", ""), qty, log=log.info)
    if res.get("ok"):
        if not res.get("closed"):
            return f"!Chose {res.get('row')} in Kroll's drug search and pressed Enter, but the search is still open: check Kroll."
        return f"Drug chosen from the pharmacy's drugs: {res.get('row')}. Check it in Kroll."
    if res.get("why") == "no_rows":
        return f"!Kroll's drug search found nothing for {term}. Search for the drug in Kroll."
    if res.get("why") == "no_match":
        return (f"!Kroll lists {res.get('count')} products for {term} but none is {din or ''} {data.get('strength', '')}. "
                "Pick the product in Kroll.").replace("  ", " ")
    return "!Could not read Kroll's drug search. Pick the product in Kroll."


def _kroll_step(t: Typist, step: str, data: dict) -> str:
    if step == "patient":
        t.press("f3")
        t.paste(data["patient_lookup"])
        t.press("enter")                          # runs the search; the matching patients are listed
        if not SETTINGS.dry_run:
            time.sleep(1.2)
        hits = None
        try:
            import kroll_driver
            hits = kroll_driver.patient_hits()
        except Exception:  # noqa: BLE001 - reading the screen is optional
            pass
        if hits == 0:
            # The fax may misspell the name (fax "Saunders", Kroll "Saunder"): Kroll's search is a prefix search,
            # so retry with the last name cut short, then with the last name alone.
            raw = str(data["patient_lookup"])
            last, _, first = raw.partition(",")
            last, first = last.strip(), first.strip()
            tries = []
            if len(last) > 4:
                tries.append(f"{last[:-1]}, {first}" if first else last[:-1])
                tries.append(last[:-2])
            for q in tries:
                t.hotkey("ctrl", "a")
                t.paste(q)
                t.press("enter")
                if not SETTINGS.dry_run:
                    time.sleep(1.2)
                try:
                    import kroll_driver
                    hits = kroll_driver.patient_hits()
                except Exception:  # noqa: BLE001
                    hits = None
                if hits:
                    break
        if hits == 0:
            return "!Kroll found no patient with this name. Search for the patient yourself (or insert a new one)."
        if hits is not None and hits > 1:
            return (f"!Kroll lists {hits} patients with this name. Pick the right one (check the date of birth), "
                    "then press Enter on it.")
        t.press("enter")                          # one patient listed: open it (the patient profile shows)
        if not SETTINGS.dry_run:
            time.sleep(1.2)
        notes: list = []
        try:
            import kroll_driver
            if not SETTINGS.dry_run:
                # Important Patient Comment pop-ups: press OK on each (staff read the text in the step message and in Kroll).
                deadline = time.monotonic() + 3.5
                while time.monotonic() < deadline:
                    if kroll_driver.comment_dialog_open():
                        note = kroll_driver.read_and_close_comment(close=False)
                        if note:
                            notes.append(note)
                        t.press("enter")           # OK, exactly as staff do (the pop-up's OK button has the focus)
                        time.sleep(0.7)
                        if kroll_driver.comment_dialog_open():
                            kroll_driver.read_and_close_comment()      # Enter did not close it: press its OK button instead
                        if kroll_driver.comment_dialog_open():
                            return ("!Kroll shows an Important Patient Comment that could not be closed. Press OK (and OK on any "
                                    "other), press Enter, then press the next step.")
                        deadline = time.monotonic() + 2.0      # another pop-up may follow
                    else:
                        time.sleep(0.4)
                t.press("enter")                  # leave the patient profile for the Rx Dropoff form, as staff do
                time.sleep(1.2)
                for _ in range(3):                # still on the profile (its lime OK button is visible)? Enter again
                    if kroll_driver.profile_screen() is not True:
                        break
                    if kroll_driver.comment_dialog_open():
                        n2 = kroll_driver.read_and_close_comment(close=False)
                        if n2:
                            notes.append(n2)
                        t.press("enter")
                        time.sleep(0.7)
                    t.press("enter")
                    time.sleep(1.2)
                if kroll_driver.profile_screen() is True:
                    return ("!Kroll is still on the patient profile. Press OK / Enter there, then press the doctor step. "
                            "Nothing else was typed.")
        except Exception:  # noqa: BLE001 - reading the screen is optional
            pass
        note_txt = (" PATIENT NOTE IN KROLL (read it before filling): " + " | ".join(notes)) if notes else ""
        return ("Patient opened. Check the name and date of birth in Kroll." + note_txt)
    if step == "history":
        try:
            import kroll_driver
            if kroll_driver.comment_dialog_open():
                return "!Nothing typed: Kroll shows a patient comment pop-up. Press OK, then press this step again."
            if kroll_driver.profile_screen() is True or kroll_driver.profile_open():
                return "!Nothing typed: Kroll is still on the patient profile. Press Enter there, then press this step again."
        except Exception:  # noqa: BLE001
            pass
        t.hotkey("shift", "f3")                   # the patient's Rx history (Shift+F3): Kroll's Patient Profile, all Rxs
        if SETTINGS.dry_run:
            return "dry-run: would open the patient's history and pick the drug"
        # This list has NO search box and single letters are commands there (I = inactivate, F = refill, D = detail), so
        # nothing is typed: the helper reads the rows, clicks the drug's most recent Rx and presses Enter.
        names = [n for n in (data.get("history_names") or "").split("\n") if n]
        try:
            import kroll_driver
            res = kroll_driver.pick_from_history(names, data.get("drug_name", ""), data.get("strength", ""), log=log.info)
        except Exception as exc:  # noqa: BLE001
            log.exception("history pick failed")
            return f"!Opened the patient's history but could not read it ({str(exc)[:60]}). Pick the drug there and press Enter."
        if res.get("ok"):
            if not res.get("closed"):
                return (f"!Selected {res.get('row') or 'the drug'} in the patient's history and pressed Enter, but the history "
                        "window is still open: check Kroll.")
            return f"Drug picked from the patient's history: {res.get('row') or data.get('drug_name')}. Check it in Kroll."
        if res.get("why") == "not_found":
            return "This drug is not in the patient's history (closed it with Esc). Use the next step (New drug)."
        if res.get("why") == "no_window":
            return "!Shift+F3 did not open the patient's history. Open the patient first (step 1), then press this step again."
        # Kroll does not expose this list to UI Automation. PharmFlow already knows (from Kroll's database) which product the
        # patient got: close the history (Esc, nothing changed) and take that product through the drug search by its DIN.
        try:
            kroll_driver.close_profile()
        except Exception:  # noqa: BLE001
            pass
        term = data.get("drug_search") or ""
        if not term:
            return "!Could not read the patient's history list in Kroll (closed it). Use step 4 (New drug)."
        msg = _new_drug(t, data, term_override=term)
        if msg.startswith("!"):
            return msg
        return "Kroll's history list cannot be read, so the same product was taken through the drug search: " + msg
    if step == "doctor":
        try:
            import kroll_driver
            for _ in range(2):                                        # profile still open: typing here would change the address
                if kroll_driver.profile_screen() is not True:
                    break
                if kroll_driver.comment_dialog_open():
                    kroll_driver.read_and_close_comment()
                t.press("enter")
                time.sleep(1.2)
            if kroll_driver.profile_screen() is True:
                return "!Nothing typed: Kroll is still on the patient profile. Press OK / Enter there, then press this step again."
        except Exception:  # noqa: BLE001
            pass
    if step in ("doctor", "drug"):
        try:
            import kroll_driver
            if kroll_driver.comment_dialog_open():
                return "!Nothing typed: Kroll shows a patient comment pop-up. Read it, press OK in Kroll, then press this step again."
            if kroll_driver.profile_open():
                return ("!Nothing typed: Kroll is showing the patient profile (address fields). Close it without saving "
                        "(Cancel / Esc), get back to the Rx Dropoff form, then press this step again.")
        except Exception:  # noqa: BLE001 - reading the screen is optional
            pass
    if step == "doctor":
        lic = re.sub(r"[^0-9A-Za-z]", "", str(data["prescriber_license"]))
        t.press("f7")
        if not SETTINGS.dry_run:
            time.sleep(1.2)                       # the doctor search needs a moment to open before it takes typing
        n = None
        try:
            import kroll_driver
        except Exception:  # noqa: BLE001
            kroll_driver = None
        # Kroll's own rule (tooltip on the doctor search): a licence is typed as "#<licence>" in the main box. With
        # "Advanced" ticked the typing went into the Address box and nothing was found, so untick it first.
        for text in ("#" + lic, lic):
            if kroll_driver is not None and not SETTINGS.dry_run:
                try:
                    kroll_driver.doctor_search_ready()
                except Exception:  # noqa: BLE001
                    pass
            t.hotkey("ctrl", "a")
            t.paste(text)
            if not SETTINGS.dry_run:
                time.sleep(0.4)
            t.press("enter")
            if SETTINGS.dry_run:
                break
            time.sleep(1.5)
            try:
                n = kroll_driver.patient_hits() if kroll_driver is not None else None   # same "N Records Found" counter
            except Exception:  # noqa: BLE001
                n = None
            if n:
                break
        if n == 0:
            return "!Kroll found no doctor with this licence. Search for the doctor yourself."
        if SETTINGS.dry_run:
            return "Doctor searched from the licence number."
        # Listed: pick the top doctor (a #licence search lists only doctors with THIS licence: the same doctor, sometimes
        # entered twice) and go on. Kroll may need a second Enter (the doctor's address / location list): once more if the
        # search list is still up.
        t.press("enter")
        time.sleep(1.0)
        try:
            if kroll_driver is not None and kroll_driver.patient_hits():
                t.press("enter")
                time.sleep(0.8)
        except Exception:  # noqa: BLE001
            pass
        if n is not None and n > 1:
            return (f"Doctor set from the licence number (Kroll listed {n} with this licence, the same doctor entered more than once: "
                    "the top one was picked). Check the doctor name in Kroll.")
        return "Doctor set from the licence number. Check the doctor name in Kroll."
    if step == "drug":
        return _new_drug(t, data)
    if step in ("sig", "qty"):
        text = data["sig_text"] if step == "sig" else str(data["quantity"])
        labels = ["sig"] if step == "sig" else ["disp qty", "disp. qty", "dispense qty", "qty", "quantity"]
        found = False
        if not SETTINGS.dry_run:
            try:
                import kroll_driver
                found = kroll_driver.focus_form_field(labels)
            except Exception:  # noqa: BLE001
                found = False
        what = "Sig" if step == "sig" else "Quantity"
        if not found and data.get("auto"):
            return f"!Could not find the {what} box on the Rx Dropoff Form. Click it in Kroll and press the {what} step."
        if found:
            t.hotkey("ctrl", "a")                              # replace what is there (a copied Rx brings its old value)
        if step == "sig":
            t.paste(text)
        else:
            t.type_text(text)
        return f"{what} typed into Kroll's {what} box." if found else f"{what} typed into the box you had selected in Kroll."
    raise ValidationError(f"Unknown step: {step}")


def _autofill_kroll(t: Typist, data: dict) -> str:
    """TELUS Kroll: F3 patient, F7 prescriber, F5 drug, then sig + quantity."""
    t.press("f3")
    t.paste(data["patient_lookup"])
    t.press("enter")
    t.wait()

    t.press("f7")
    t.paste(data["prescriber_license"])
    t.press("enter")
    t.wait()

    if data.get("din_code"):
        t.press("f5")
        t.paste(data["din_code"])
        t.press("enter")
        t.wait()
    else:
        # No DIN on the fax: open Kroll's drug search with the drug name and STOP, because
        # typing the sig/quantity now would land in the wrong box. Staff pick the drug in Kroll.
        name = data.get("drug_name", "")
        if name:
            t.press("f5")
            t.paste(name)
            t.press("enter")
            return ("Patient and doctor entered. Drug search opened for '" + name + "' - pick the "
                    "drug in Kroll; sig and quantity were NOT typed (no DIN).")
        return "Patient and doctor entered. No DIN or drug name - nothing typed for the drug, sig or quantity."

    t.paste(data["sig_text"])
    t.press("tab")
    t.type_text(str(data["quantity"]))
    return "Autofill triggered into Kroll"


def _autofill_propelrx(t: Typist, data: dict) -> str:
    t.hotkey("ctrl", "n")
    t.wait()
    t.hotkey("ctrl", "f")
    t.paste(data["patient_lookup"])
    t.press("enter")
    t.wait()
    t.press("f2")
    t.paste(data["prescriber_license"])
    t.press("enter")
    t.wait()
    if data.get("din_code"):
        t.press("f6")
        t.paste(data["din_code"])
        t.press("enter")
        t.wait()
    t.paste(data["sig_text"])
    t.press("tab")
    t.type_text(str(data["quantity"]))
    return "Autofill triggered into Propel Rx"


def _autofill_winrx(t: Typist, data: dict) -> str:
    t.hotkey("alt", "c")
    t.paste(data["patient_lookup"])
    t.press("enter")
    t.wait()
    t.hotkey("alt", "d")
    t.paste(data["prescriber_license"])
    t.press("enter")
    t.wait()
    if data.get("din_code"):
        t.hotkey("alt", "p")
        t.paste(data["din_code"])
        t.press("enter")
        t.wait()
    t.paste(data["sig_text"])
    t.press("tab")
    t.type_text(str(data["quantity"]))
    return "Autofill triggered into WinRx"


DRIVERS: Dict[str, Callable[[Typist, dict], str]] = {
    "KROLL": _autofill_kroll,
    "PROPELRX": _autofill_propelrx,
    "WINRX": _autofill_winrx,
}


def validate_data(data: dict, required: Optional[tuple] = None) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    for key in ("patient_lookup", "prescriber_license", "din_code", "drug_name", "quantity", "sig_text"):
        value = data.get(key, "")
        value = "" if value is None else str(value).strip()
        if len(value) > MAX_FIELD_LEN:
            raise ValidationError(f"{key} is too long")
        if any(ord(ch) < 32 for ch in value):
            raise ValidationError(f"{key} contains control characters")
        clean[key] = value
    for key in (required or ("patient_lookup", "prescriber_license", "quantity", "sig_text")):
        if not clean[key]:
            raise ValidationError(f"Missing required field: {key}")
    if clean["din_code"] and not DIN_RE.match(clean["din_code"]):
        raise ValidationError("din_code must be exactly 8 digits")
    if (required is None or clean["quantity"]) and not re.match(r"^\d+(\.\d+)?$", clean["quantity"]):
        raise ValidationError("quantity must be a number")
    # History step extras: Kroll's product names for this drug and one unit's strength (used to find the row, never typed).
    names = data.get("history_names") or []
    if isinstance(names, list):
        ok = [str(n).strip()[:120] for n in names[:8] if n is not None and str(n).strip() and not any(ord(ch) < 32 for ch in str(n))]
        clean["history_names"] = "\n".join(ok)
    strength = "" if data.get("strength") is None else str(data.get("strength")).strip()
    clean["strength"] = strength[:40] if not any(ord(ch) < 32 for ch in strength) else ""
    clean["auto"] = "1" if data.get("auto") in (True, "1", 1, "true") else ""
    term = "" if data.get("drug_search") is None else str(data.get("drug_search")).strip()
    clean["drug_search"] = term[:120] if not any(ord(ch) < 32 for ch in term) else ""      # part of "Do it": never type into an unknown box
    return clean


def _origin_allowed(origin: Optional[str]) -> bool:
    return origin is not None and origin.rstrip("/") in SETTINGS.allowed_origins


@app.before_request
def guard():
    origin = request.headers.get("Origin")
    if origin is not None and not _origin_allowed(origin):
        log.warning("blocked request from origin %s", origin)
        return jsonify({"status": "error", "message": "Origin not allowed"}), 403
    if request.method == "OPTIONS":
        return None
    if request.path in ("/autofill", "/kroll/open-fax") and SETTINGS.token:
        supplied = request.headers.get("x-helper-token", "")
        if not hmac.compare_digest(supplied, SETTINGS.token):
            return jsonify({"status": "error", "message": "Invalid or missing helper token"}), 401
    return None


@app.after_request
def add_cors(response):
    origin = request.headers.get("Origin")
    if _origin_allowed(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, x-helper-token"
        if request.headers.get("Access-Control-Request-Private-Network") == "true":
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        response.headers["Access-Control-Max-Age"] = "600"
    return response


@app.route("/health", methods=["GET", "OPTIONS"])
def health():
    return jsonify({
        "status": "ok",
        "version": VERSION,
        "target_systems": list(TARGET_SYSTEMS),
        "keystrokes_available": pyautogui is not None,
        "dry_run": SETTINGS.dry_run,
        "token_required": bool(SETTINGS.token),
    })


@app.get("/")
def index():
    return health()


@app.route("/kroll/open-fax", methods=["POST", "OPTIONS"])
def kroll_open_fax():
    """Open one inbound fax as a prescription in Kroll (Inbound Docs -> F2 -> Use to process -> Process).
    Stops when the Rx Dropoff Form is open; types nothing into it."""
    if request.method == "OPTIONS":
        return ("", 204)
    body = request.get_json(silent=True) or {}
    received, sender = str(body.get("received") or ""), str(body.get("from") or "")
    if not received:
        return jsonify({"status": "error", "message": "received (fax time) is required"}), 400
    if SETTINGS.dry_run:
        return jsonify({"status": "ok", "message": "dry-run: would open the fax in Kroll"})
    lk = _grab()
    if lk is None:
        return jsonify({"status": "error", "message": "Another autofill is already running"}), 429
    try:
        try:
            import pythoncom  # type: ignore
            pythoncom.CoInitialize()
        except Exception:  # noqa: BLE001
            pass
        import kroll_driver
        t0 = time.monotonic()
        marks: list = [("find list", 0.0)]        # (stage, start second): each stage's time is shown, so slow parts are visible

        def mark(stage: str) -> None:
            if marks[-1][0] != stage:
                marks.append((stage, time.monotonic() - t0))

        def took() -> str:
            end = time.monotonic() - t0
            parts = [f"{name} {((marks[i + 1][1] if i + 1 < len(marks) else end) - at):.0f}s" for i, (name, at) in enumerate(marks)]
            return f" (took {end:.0f}s: {', '.join(parts)})"

        def stage_log(t: str) -> None:
            log.info("open-fax: %s", t)
            names = {"1/5": "select", "2/5": "F2", "3/5": "destination", "4/5": "Process", "5/5": "Rx form"}
            for key, name in names.items():
                if t.startswith(key):
                    mark(name)

        kroll_driver.show_kroll()                 # the browser is in front after pressing Do it; a minimised Kroll hides its list
        rows = []
        for _ in range(4):
            rows = kroll_driver.read_fax_rows()
            if rows:
                break
            time.sleep(0.8)
        if not rows:
            log.info("open-fax: no fax rows (%s)", kroll_driver.LAST_GRID_NOTE)
            return jsonify({"status": "error", "message": "Open Kroll on Inbound Docs (Show: Pending) first - the fax list was not found. "
                                                          f"({kroll_driver.LAST_GRID_NOTE})"}), 409
        log.info("open-fax: received=%r sender=%r; Kroll lists %s", received, sender, "; ".join(f"{r['date']} {r['desc']}" for r in rows))
        m = kroll_driver.match_row([{"date": r["date"], "desc": r["desc"]} for r in rows], received, sender)
        if not m["ok"]:
            return jsonify({"status": "error", "message": f"Fax not found in Kroll's Pending list: {m['error']}{took()}"}), 409
        log.info("open-fax: matched row date=%r desc=%r tie=%s", m["row"]["date"], m["row"]["desc"], m.get("tie"))
        row = next(r for r in rows if r["date"] == m["row"]["date"] and r["desc"] == m["row"]["desc"])
        res = kroll_driver.open_fax_as_prescription(row, log=stage_log)
        log.info("open-fax: timing%s", took())
        if not res["ok"]:
            return jsonify({"status": "error", "message": f"{res['step']}: {res['error']}{took()}"}), 409
        if getattr(kroll_driver, "LAST_OPEN_NOTE", ""):
            return jsonify({"status": "ok", "message": "Rx Dropoff Form is open." + kroll_driver.LAST_OPEN_NOTE + took()})
        if m.get("tie"):
            return jsonify({"status": "ok", "message": f"Rx Dropoff Form is open. {m['tie']} faxes from this sender arrived in the same minute: "
                                                       "check that the fax shown in Kroll is for this patient." + took()})
        if m.get("far"):
            return jsonify({"status": "ok", "message": f"Rx Dropoff Form is open. Kroll's time for this fax differs by {m['far']} min "
                                                       "(same sender): check the patient on the fax in Kroll." + took()})
        return jsonify({"status": "ok", "message": "Rx Dropoff Form is open" + took()})
    except ImportError:
        return jsonify({"status": "error", "message": "Automatic opening needs: pip install pywinauto psutil (run Install-Client-PC.bat again)"}), 503
    except Exception as exc:  # noqa: BLE001
        log.exception("open-fax failed")
        return jsonify({"status": "error", "message": f"Could not open the fax: {str(exc)[:100]}"}), 500
    finally:
        _drop(lk)


@app.route("/autofill", methods=["POST", "OPTIONS"])
def autofill():
    if request.method == "OPTIONS":
        return ("", 204)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "message": "Body must be JSON"}), 400
    target = str(payload.get("target_system", "KROLL")).upper()
    driver = DRIVERS.get(target)
    if driver is None:
        return jsonify({"status": "error", "message": f"Unknown target system: {target}"}), 400
    raw = payload.get("data")
    if not isinstance(raw, dict) or not raw:
        return jsonify({"status": "error", "message": "Missing 'data' object"}), 400
    step = str(payload.get("step") or "").lower()
    if step and (target != "KROLL" or step not in KROLL_STEPS):
        return jsonify({"status": "error", "message": f"Unknown step '{step}' for {target}"}), 400
    try:
        data = validate_data(raw, KROLL_STEPS[step] if step else None)
    except ValidationError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    lk = _grab()
    if lk is None:
        return jsonify({"status": "error", "message": "Another autofill is already running"}), 429
    try:
        if not SETTINGS.dry_run:
            _require_backend()
        _check_window(target)
        log.info("%s autofill start (step=%s)", target, step or "all")
        message = _kroll_step(Typist(), step, data) if step else driver(Typist(), data)
    except KeystrokeUnavailable as exc:
        return jsonify({"status": "error", "message": str(exc)}), 503
    except WrongWindow as exc:
        return jsonify({"status": "error", "message": str(exc)}), 409
    except Exception as exc:
        if pyautogui is not None and isinstance(exc, pyautogui.FailSafeException):
            return jsonify({"status": "error", "message": "Failsafe triggered; autofill aborted."}), 409
        log.exception("autofill failed")
        return jsonify({"status": "error", "message": f"Autofill failed: {exc}"}), 500
    finally:
        _drop(lk)
    if message.startswith("!"):                  # a step that needs a person: report it as not done so "Do it" stops here
        return jsonify({"status": "error", "message": message[1:]}), 409
    if SETTINGS.dry_run:
        message = f"[DRY RUN] {message} (no keys were sent)"
    return jsonify({"status": "success", "message": message, "target_system": target})



# ---------------------------------------------------------------------------
# Automatic updates: the cloud serves the helper files deployed with the site.
# ---------------------------------------------------------------------------
_ICON = None


def _ver_tuple(v: str):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def check_files(new_files: Dict[str, bytes]) -> None:
    """Test an update before it goes live (raises if it is broken).

    The new files are put in a scratch folder next to copies of every other module, under their real names, and the new
    helper is started there with --selfcheck, which loads every module it uses. So a split into several files is
    tested as a whole, never the new main file against the old modules.
    """
    folder = BASE_DIR / "_update_check"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    try:
        for p in BASE_DIR.glob("*.py"):
            if MODULE_NAME.match(p.name) and p.name not in new_files:
                shutil.copy2(p, folder / p.name)
        for name, raw in new_files.items():
            (folder / name).write_bytes(raw)
        for p in folder.glob("*.py"):
            py_compile.compile(str(p), doraise=True)
        chk = subprocess.run([sys.executable, str(folder / "workstation_helper.py"), "--selfcheck"], cwd=str(folder),
                             capture_output=True, text=True, timeout=120)
        if chk.returncode != 0:
            raise RuntimeError((chk.stdout + chk.stderr).strip()[-300:])
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def check_update() -> bool:
    """Download changed helper files, test them, swap them in and restart. True = restarting."""
    if not SETTINGS.auto_update:
        return False
    # Every .py here (not only the files this version knows): a file the cloud adds later is then fetched once, not forever.
    shas = ",".join(f"{p.name}:{_sha(p)}" for p in sorted(BASE_DIR.glob("*.py")) if MODULE_NAME.match(p.name))
    url = UPDATE_URL + "?" + urllib.parse.urlencode({"app": "helper", "version": VERSION, "shas": shas})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": f"PharmFlow-Helper/{VERSION}"}), timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        log.info("Update check skipped: %s", exc)
        return False
    if not data.get("update"):
        return False
    new_files = {}
    for f in data.get("files", []):
        name = f.get("name")
        raw = base64.b64decode(f.get("content_b64") or "")
        if not MODULE_NAME.match(str(name)) or hashlib.sha256(raw).hexdigest() != f.get("sha") or len(raw) < 200:
            log.warning("Update rejected: damaged download for %s", name)
            return False
        new_files[name] = raw
    if not new_files:
        return False
    if not _autofill_lock.acquire(blocking=False):            # never swap while staff are being typed into Kroll
        return False
    restarting = False
    try:
        try:
            check_files(new_files)
        except Exception as exc:  # noqa: BLE001
            log.error("Update rejected, staying on %s: %s", VERSION, exc)
            return False
        staged = {}
        for name, raw in new_files.items():
            tmp = BASE_DIR / (name[:-3] + ".new.py")
            tmp.write_bytes(raw)
            staged[name] = tmp
        backups = []
        for name, tmp in staged.items():
            cur = BASE_DIR / name
            if cur.exists():
                (BASE_DIR / (name[:-3] + ".prev.py")).write_bytes(cur.read_bytes())
                backups.append(name)
        created = [n for n in staged if n not in backups]
        PENDING_UPDATE.write_text(json.dumps({"from": VERSION, "files": backups, "created": created, "boots": 0}))
        for name, tmp in staged.items():
            os.replace(tmp, BASE_DIR / name)
        log.info("Helper updated from %s. Restarting.", VERSION)
        restarting = True                                      # the lock stays held until the process exits
        _restart()
        return True
    finally:
        if not restarting:
            _autofill_lock.release()


def _restart() -> None:
    args = " ".join(f'"{a}"' for a in sys.argv[1:])
    exe = sys.executable
    try:
        subprocess.Popen(f'cmd /c timeout /t 4 /nobreak >nul & cd /d "{BASE_DIR}" & start "" /min "{exe}" "{Path(__file__).resolve()}" {args}',
                         shell=True, creationflags=0x00000008 | 0x00000200, close_fds=True)
    except Exception as exc:  # noqa: BLE001
        log.error("Could not restart: %s", exc)
        return
    try:
        if _ICON is not None:
            _ICON.stop()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(0.5)
    os._exit(0)


def update_guard() -> None:
    """After an update: if the new files were started 3 times without staying up 3 minutes, put the old ones back."""
    if not PENDING_UPDATE.exists():
        return
    try:
        info = json.loads(PENDING_UPDATE.read_text())
    except Exception:  # noqa: BLE001
        PENDING_UPDATE.unlink(missing_ok=True)
        return
    info["boots"] = int(info.get("boots", 0)) + 1
    if info["boots"] >= 3:
        for name in info.get("files", []):
            prev = BASE_DIR / (name[:-3] + ".prev.py")
            if prev.exists():
                os.replace(prev, BASE_DIR / name)
        for name in info.get("created", []):                  # files the update added, which the old version never had
            (BASE_DIR / name).unlink(missing_ok=True)
        PENDING_UPDATE.unlink(missing_ok=True)
        log.error("Update did not start cleanly: went back to the previous version")
        _restart()
        return
    PENDING_UPDATE.write_text(json.dumps(info))


def _update_loop() -> None:
    time.sleep(90)
    started = time.monotonic() - 90
    while True:
        if PENDING_UPDATE.exists() and time.monotonic() - started > 180:
            PENDING_UPDATE.unlink(missing_ok=True)
            for prev in BASE_DIR.glob("*.prev.py"):          # the new version runs fine: the backups can go
                prev.unlink(missing_ok=True)
            log.info("Helper %s is running fine", VERSION)
        try:
            check_update()
        except Exception as exc:  # noqa: BLE001
            log.warning("Self-update failed: %s", exc)
        time.sleep(UPDATE_EVERY_SEC)


def _run_server(host: str, port: int) -> None:
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=4)
    except ImportError:
        app.run(host=host, port=port, threaded=True)


def _run_with_tray(host: str, port: int) -> bool:
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return False
    image = Image.new("RGB", (64, 64), "#4f46e5")
    draw = ImageDraw.Draw(image)
    draw.rectangle((16, 22, 48, 34), fill="white")
    draw.rectangle((28, 12, 36, 52), fill="white")
    server = threading.Thread(target=_run_server, args=(host, port), daemon=True)
    server.start()
    def on_quit(icon, _item):
        icon.stop()
    global _ICON
    icon = pystray.Icon("pharmflow", image, f"PharmFlow helper :{port}",
                        menu=pystray.Menu(pystray.MenuItem("Quit", on_quit)))
    _ICON = icon
    icon.run()
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="PharmFlow workstation helper")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--selfcheck", action="store_true", help="load the code, print OK and exit (used to test a downloaded update)")
    parser.add_argument("--show-window", action="store_true",
                        help="wait 5 s, print the title of the window you click into (use it to set WINDOW_KROLL), exit")
    args = parser.parse_args(argv)
    if args.selfcheck:
        __import__("kroll_driver")                           # load the Kroll code too: a broken download is caught before it goes live
        print(f"SELFCHECK OK version={VERSION}")
        return 0
    if args.show_window:
        print("Click into the Kroll window now (5 seconds)...")
        time.sleep(5)
        print(f"Window title: {foreground_window_title()!r}   program: {foreground_process_name()!r}")
        return 0
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    load_config()
    update_guard()
    SETTINGS.dry_run = args.dry_run
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log.error("Refusing to bind to %s - this helper must stay on loopback.", args.host)
        return 2
    log.info("PharmFlow workstation helper %s on http://%s:%s%s", VERSION, args.host, args.port,
             " [DRY RUN]" if SETTINGS.dry_run else "")
    threading.Thread(target=_update_loop, daemon=True).start()
    if not args.no_tray and _run_with_tray(args.host, args.port):
        return 0
    _run_server(args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
