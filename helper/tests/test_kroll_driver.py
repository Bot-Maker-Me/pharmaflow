"""kroll_driver: the decisions behind every Kroll click (which fax row, which history Rx, which drug row) and the
open-fax flow against a fake Kroll that behaves like the real one did in the bug reports."""
import sys
import types
import unittest
from unittest import mock

from . import _env  # noqa: F401  (sets up the path and the stand-in libraries)
k = _env.Everywhere(*_env.KROLL)

FAX_ROWS = [{"date": d, "desc": x} for d, x in [
    ("14/12/2026 07:15", "19052251269 (14504977782)"), ("14/12/2026 06:56", "19056413693 (19056413693)"),
    ("14/12/2026 06:29", "19056413693 (19056413693)"), ("14/12/2026 06:04", "Unite (19056879338)"),
    ("14/12/2026 08:03", "18883332984 (14504977767)")]]


class Parsing(unittest.TestCase):
    def test_dates(self):
        for text in ("27/11/2026 7:22:42 PM", "27/11/2026 19:22", "2026-11-27 19:22:42", "2026/11/27 19:22"):
            got = k.parse_kroll_dt(text)
            self.assertEqual((got.year, got.month, got.day, got.hour, got.minute), (2026, 11, 27, 19, 22), text)
        self.assertIsNone(k.parse_kroll_dt("Callback"))

    def test_sender_number_ignores_the_shared_fax_line(self):
        self.assertEqual(k.sender_number("19052251269 (14504977782)"), "9052251269")
        self.assertEqual(k.sender_number("Fax Unite (19056879338)"), "9056879338")
        self.assertEqual(k.sender_number("Unknown"), "")

    def test_records_found_counter(self):
        self.assertEqual(k.count_from_texts(["Patient Search", "3", "Records Found"]), 3)
        self.assertEqual(k.count_from_texts(["No Records Found"]), 0)
        self.assertIsNone(k.count_from_texts(["nothing here"]))


class FaxRowMatch(unittest.TestCase):
    def pick(self, received, sender):
        m = k.match_row(FAX_ROWS, received, sender)
        return m["row"]["date"] if m["ok"] else None

    def test_real_faxes_find_their_row(self):
        self.assertEqual(self.pick("2026-12-14 06:57:00", "Fax 19056413693 (19056413693)"), "14/12/2026 06:56")
        self.assertEqual(self.pick("2026-12-14 06:30:12", "Fax 19056413693 (19056413693)"), "14/12/2026 06:29")
        self.assertEqual(self.pick("2026-12-14 07:15:41", "Fax 19052251269 (14504977782)"), "14/12/2026 07:15")
        self.assertEqual(self.pick("2026-12-14 06:04:57", "Fax Unite (19056879338)"), "14/12/2026 06:04")

    def test_long_fax_up_to_10_minutes_is_flagged(self):
        m = k.match_row(FAX_ROWS, "2026-12-14 07:02:00", "Fax 19056413693 (19056413693)")
        self.assertEqual((m["row"]["date"], m.get("far")), ("14/12/2026 06:56", 6))

    def test_shared_fax_service_line_does_not_match_another_sender(self):
        m = k.match_row(FAX_ROWS, "2026-12-14 08:07:43", "Fax 19052251271 (14504977767)")
        self.assertFalse(m["ok"])
        self.assertIn("0 from that number", m["error"])


PROFILE = [["11", "5682540", "09/12/2026", "Jamp-Fer** 300mg"], ["12", "5682539", "09/12/2026", "Mint-Ezetimibe** 10mg"],
           ["16", "5682535", "09/12/2026", "Mint-Atorvastatin** 80mg"], ["17", "5682534", "09/12/2026", "Jamp-ASA 81MG EC BLUE** 81mg"],
           ["18", "9245299", "09/12/2026", "Extension (PartFill) (Backdated)", "M-Eslon 10mg"],
           ["19", "5681770", "07/12/2026", "Clotrimaderm Cream 1%"]]


class HistoryMatch(unittest.TestCase):
    def name(self, names, generic, strength):
        i = k.history_match(PROFILE, names, generic, strength)
        return PROFILE[i][-1] if i is not None else None

    def test_same_product_same_strength(self):
        self.assertEqual(self.name(["M-Eslon 10mg CAP (Extended Release Capsule)"], "morphine", "10 mg"), "M-Eslon 10mg")

    def test_other_strength_is_not_this_drug(self):
        self.assertIsNone(self.name(["M-Eslon 10mg CAP"], "morphine", "30 mg"))

    def test_brand_on_fax_matches_the_patients_generic(self):
        self.assertEqual(self.name(["Lipitor 80mg"], "atorvastatin", "80 mg"), "Mint-Atorvastatin** 80mg")

    def test_percent_and_odd_names(self):
        self.assertEqual(self.name(["Jamp-ASA 81MG EC"], "acetylsalicylic acid", "81 mg"), "Jamp-ASA 81MG EC BLUE** 81mg")
        self.assertEqual(self.name(["Clotrimaderm Cream 1%"], "clotrimazole", "1 %"), "Clotrimaderm Cream 1%")


DRUGS = [["1", "M-Eslon", "100", "10mg", "MORPHINE SULFATE", "40", "02019930", "", "CAP"],
         ["2", "M-Eslon", "60", "10mg", "MORPHINE SULFATE", "0", "02019930", "", "CAP"],
         ["3", "M-Eslon", "100", "30mg", "MORPHINE SULFATE", "12", "02177749", "", "CAP"],
         ["4", "Kadian", "100", "10mg", "MORPHINE SULFATE", "0", "02184435", "", "CAP"]]


class DrugRowChoice(unittest.TestCase):
    def test_din_row_with_the_pack_that_fits(self):
        self.assertEqual(k.choose_drug_row(DRUGS, "02019930", [], "", "10 mg", 60), 1)
        self.assertEqual(k.choose_drug_row(DRUGS, "02019930", [], "", "10 mg", 336), 0)

    def test_name_search_respects_strength(self):
        self.assertEqual(k.choose_drug_row(DRUGS, "", ["M-Eslon 30mg CAP"], "morphine", "30 mg", 100), 2)
        self.assertIsNone(k.choose_drug_row(DRUGS, "", ["M-Eslon 15mg"], "morphine", "15 mg", 60))

    def test_pick_pack(self):
        self.assertEqual(k.pick_pack([100, 30], 30), 1)
        self.assertEqual(k.pick_pack([100, 30], 90), 1)
        self.assertIsNone(k.pick_pack([100, 60], 7))


class FakeKroll:
    """Inbound Docs list where a click moves the highlight and preview but NOT Kroll's current record (the bug in the
    videos); the arrow keys move both. F2 opens Sort Pages for the current record."""

    def __init__(self, dates, start):
        self.dates, self.shown, self.record, self.sort, self.closed = dates, start, start, None, 0
        self.rows = [{"date": d, "desc": "19052279110 (19052279110)", "ctrl": self._ctrl(i)} for i, d in enumerate(dates)]

    def _ctrl(self, i):
        rect = types.SimpleNamespace(top=100 + i * 20, bottom=118 + i * 20, left=0, right=400, height=lambda: 18, width=lambda: 400)
        return types.SimpleNamespace(rectangle=lambda: rect)

    def click(self, button, coords):
        self.shown = (coords[1] - 100) // 20

    def keys(self, key, **_):
        if key == "{F2}":
            self.sort = types.SimpleNamespace(close=self._close)
        elif key == "^{HOME}":
            self.shown = self.record = 0
        elif key in ("{DOWN}", "{UP}"):
            self.shown = max(0, min(len(self.dates) - 1, self.shown + (1 if key == "{DOWN}" else -1)))
            self.record = self.shown

    def _close(self):
        self.sort, self.closed = None, self.closed + 1

    def patches(self, sort_date=None):
        grid = types.SimpleNamespace(rectangle=lambda: types.SimpleNamespace(top=90, bottom=400, left=0, right=400))
        stop = RuntimeError("reached the destination step")

        def wait_for(auto_id="", class_name="", timeout=0):
            if class_name == k.SORT_CLASS:
                return self.sort
            raise stop
        return [mock.patch.object(k, name, value) for name, value in dict(
            read_fax_rows=lambda: list(self.rows), fax_grid=lambda: grid, _focus_main=lambda: None, _dpi_aware=lambda: None,
            preview_thumb=lambda g: [self.shown * 20] * 4, highlighted_rows=lambda rows: [self.shown],
            find=lambda auto_id="", class_name="": self.sort if class_name == k.SORT_CLASS else None, wait_for=wait_for,
            sort_window_date=sort_date or (lambda: k.parse_kroll_dt(self.dates[self.record]) if self.sort else None)).items()] + [
            mock.patch.object(k.time, "sleep", lambda *_: None), mock.patch.dict(sys.modules, _env.fake_pywinauto(self.click, self.keys))]


class OpenFax(unittest.TestCase):
    DATES = ["13/12/2026 12:42", "13/12/2026 12:07", "13/12/2026 11:21", "10/12/2026 18:54"]

    def run_open(self, kroll, target, **kw):
        patches = kroll.patches(**kw)
        for p in patches:
            p.start()
        try:
            return k.open_fax_as_prescription(kroll.rows[target], log=lambda *_: None)
        except RuntimeError:
            return {"ok": True, "step": "destination"}
        finally:
            for p in reversed(patches):
                p.stop()

    def test_f2_opens_the_fax_that_was_asked_for(self):
        for target in (0, 2, 3):
            kroll = FakeKroll(self.DATES, start=3)          # Kroll's current record is the last (bottom) fax
            self.run_open(kroll, target)
            self.assertEqual(kroll.record, target, f"target {self.DATES[target]}")

    def test_a_wrong_fax_is_closed_unprocessed(self):
        kroll = FakeKroll(self.DATES, start=3)
        res = self.run_open(kroll, 0, sort_date=lambda: k.parse_kroll_dt(self.DATES[3]))   # Kroll always opens the last one
        self.assertFalse(res["ok"])
        self.assertEqual(kroll.closed, 2)
        self.assertIsNone(kroll.sort)


class Destination(unittest.TestCase):
    ITEMS = ["<Unknown>", "Patient document", "Use to process prescription(s)", "Delete"]

    def combo(self, mode):
        items, state = self.ITEMS, {"i": 0}
        box = types.SimpleNamespace(handle=None, element_info=types.SimpleNamespace(control_type="ComboBox", name="", automation_id=""),
                                    iface_value=None)
        type(box)  # SimpleNamespace allows attribute updates below
        box.state = state
        box.texts = (lambda: items) if mode == "select" else (lambda: (_ for _ in ()).throw(Exception("no texts")))
        box.select = lambda t: state.update(i=items.index(t)) if mode == "select" else None
        box.selected_text = lambda: items[state["i"]]
        box.window_text = lambda: ""
        box.children = lambda: []
        box.expand = box.collapse = box.click_input = lambda: None
        box.set_focus = lambda: None
        box.top_level_parent = lambda: types.SimpleNamespace(set_focus=lambda: None)
        popup_items = [types.SimpleNamespace(element_info=types.SimpleNamespace(control_type="ListItem", name=t, automation_id="", class_name=""),
                                             children=lambda: [], window_text=lambda t=t: t, is_visible=lambda: True,
                                             select=lambda t=t: state.update(i=items.index(t)) if mode == "list" else None,
                                             click_input=lambda t=t: state.update(i=items.index(t)) if mode == "list" else None) for t in items]
        popup = types.SimpleNamespace(element_info=types.SimpleNamespace(control_type="Window", name="", automation_id="", class_name="ComboLBox"),
                                      children=lambda: popup_items)

        def keys(key, **_):
            if mode != "keys":
                return
            state["i"] = 0 if key == "{HOME}" else max(0, min(len(items) - 1, state["i"] + (1 if key == "{DOWN}" else -1 if key == "{UP}" else 0)))
        return box, popup, keys

    def test_each_way_kroll_may_accept(self):
        for mode in ("select", "list", "keys"):
            box, popup, keys = self.combo(mode)
            with mock.patch.object(k, "kroll_windows", lambda: [popup]), mock.patch.object(k.time, "sleep", lambda *_: None), \
                    mock.patch.dict(sys.modules, {"pywinauto.keyboard": types.SimpleNamespace(send_keys=keys),
                                                  "pywinauto": types.SimpleNamespace(Desktop=lambda backend: types.SimpleNamespace(windows=lambda: []))}):
                self.assertTrue(k.choose_destination(box, log=lambda *_: None), mode)
                self.assertEqual(self.ITEMS[box.state["i"]], "Use to process prescription(s)", mode)

    def test_nothing_works_reports_false(self):
        box, popup, keys = self.combo("none")
        with mock.patch.object(k, "kroll_windows", lambda: [popup]), mock.patch.object(k.time, "sleep", lambda *_: None), \
                mock.patch.dict(sys.modules, {"pywinauto.keyboard": types.SimpleNamespace(send_keys=keys),
                                              "pywinauto": types.SimpleNamespace(Desktop=lambda backend: types.SimpleNamespace(windows=lambda: []))}):
            self.assertFalse(k.choose_destination(box, log=lambda *_: None))


def node(name="", ct=5, kids=(), rect=(0, 0, 100, 20), toggle=None):
    return {"name": name, "value": "", "ct": ct, "id": "", "rect": rect, "toggle": toggle, "off": False, "kids": list(kids)}


CT = {"Edit": 1, "CheckBox": 2, "DataItem": 3, "ListItem": 4, "Text": 5, "Custom": 6, "Table": 7, "DataGrid": 8, "List": 9, "Window": 10, "Pane": 11}


class Screens(unittest.TestCase):
    """Screens read from one-call snapshots: the Patient Profile list and the doctor search."""

    def setUp(self):
        self.keys, self.clicks, self.open = [], [], True
        patches = [mock.patch.dict(k._CT, CT), mock.patch.object(k.time, "sleep", lambda *_: None),
                   mock.patch.dict(sys.modules, _env.fake_pywinauto(lambda button, coords: self.clicks.append(coords), self._key))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _key(self, key, **_):
        self.keys.append(key)
        if key in ("{ENTER}", "{ESC}"):
            self.open = False

    def profile(self, rows):
        return node("Patient Profile for Grimo, Cheryl", 10, [node("", 8, [node("", 3, [node(c) for c in r], rect=(30, 100 + i * 18, 900, 117 + i * 18))
                                                                         for i, r in enumerate(rows)])])

    def test_history_row_clicked_and_entered(self):
        rows = [["1", "5682550", "09/12/2026", "Auro-Venlafaxine XR** 75mg"], ["2", "5682541", "09/12/2026", "Mint-Furosemide** 40mg"]]
        with mock.patch.object(k, "profile_window", lambda: object() if self.open else None), \
                mock.patch.object(k, "snapshot", lambda w: self.profile(rows)):
            res = k.pick_from_history(["Mint-Furosemide** 40mg"], "furosemide", "40 mg", log=lambda *_: None)
        self.assertTrue(res["ok"])
        self.assertEqual(self.clicks[-1][1], 100 + 18 + 8)        # the second row's middle
        self.assertEqual(self.keys[-1], "{ENTER}")

    def test_unreadable_history_is_reported_not_guessed(self):
        with mock.patch.object(k, "profile_window", lambda: object()), mock.patch.object(k, "snapshot", lambda w: None), \
                mock.patch.object(k, "profile_grid", lambda w: None):
            self.assertEqual(k.pick_from_history(["M-Eslon 10mg"], "morphine", "10 mg", log=lambda *_: None), {"ok": False, "why": "unreadable"})
        self.assertEqual(self.keys, [])                           # nothing pressed in a list it cannot see

    def test_doctor_search_unticks_advanced_then_clicks_main_box(self):
        tree = node("1-Rx Dropoff Form", 10, [node("[Last, First] [.Code] OR [Phone]", 5, rect=(10, 40, 160, 54)), node("", 1, rect=(10, 58, 160, 78)),
                                              node("Address", 5, rect=(180, 60, 230, 74)), node("", 1, rect=(240, 58, 400, 78)),
                                              node("Advanced", 2, rect=(420, 60, 500, 76), toggle=1)])
        with mock.patch.object(k, "kroll_windows", lambda: [object()]), mock.patch.object(k, "snapshot", lambda w: tree):
            self.assertTrue(k.doctor_search_ready())
        self.assertEqual(self.clicks, [(428, 68), (47, 68)])     # the Advanced box, then the main search box (not Address)


if __name__ == "__main__":
    unittest.main()
