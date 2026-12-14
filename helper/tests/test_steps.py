"""workstation_helper: the keys each Kroll step presses (recorded, nothing is typed anywhere) and input checks."""
import unittest
from unittest import mock

from . import _env  # noqa: F401
k = _env.Everywhere(*_env.KROLL)
import workstation_helper as w


class Keys:
    def __init__(self):
        self.log = []

    def press(self, key):
        self.log.append(key)

    def hotkey(self, *keys):
        self.log.append("+".join(keys))

    def paste(self, text):
        self.log.append(f"type {text}")

    type_text = paste


def data(**extra):
    base = {"patient_lookup": "", "prescriber_license": "90353", "din_code": "02019930", "drug_name": "morphine",
            "quantity": "336", "sig_text": "1 CAP PO BID"}
    return w.validate_data({**base, **extra}, ("drug_name",))


class Steps(unittest.TestCase):
    def setUp(self):
        quiet = dict(comment_dialog_open=lambda: False, profile_screen=lambda: False, profile_open=lambda: False,
                     doctor_search_ready=lambda: True, drug_search_ready=lambda: True, close_profile=lambda: None)
        patches = [mock.patch.object(w.SETTINGS, "dry_run", False), mock.patch.object(w.time, "sleep", lambda *_: None)]
        patches += [mock.patch.object(k, n, v) for n, v in quiet.items()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_step(self, step, d, **driver):
        keys = Keys()
        with mock.patch.multiple(k, **driver) if driver else mock.patch.object(k, "time", k.time):
            msg = w._kroll_step(keys, step, d)
        return msg, keys.log

    def test_history_never_types_into_the_profile(self):
        msg, keys = self.run_step("history", data(history_names=["M-Eslon 10mg CAP"], strength="10 mg"),
                                  pick_from_history=lambda *a, **kw: {"ok": True, "row": "M-Eslon 10mg", "closed": True})
        self.assertEqual(keys, ["shift+f3"])
        self.assertIn("M-Eslon 10mg", msg)

    def test_history_not_there_says_so(self):
        msg, _ = self.run_step("history", data(), pick_from_history=lambda *a, **kw: {"ok": False, "why": "not_found"})
        self.assertIn("not in the patient's history", msg)

    def test_unreadable_history_takes_the_product_by_din(self):
        msg, keys = self.run_step("history", data(drug_search="02019930", strength="10 mg"),
                                  pick_from_history=lambda *a, **kw: {"ok": False, "why": "unreadable"},
                                  pick_drug=lambda *a, **kw: {"ok": True, "row": "M-Eslon 100 10mg", "closed": True})
        self.assertEqual(keys, ["shift+f3", "f5", "ctrl+a", "type 02019930", "enter"])
        self.assertFalse(msg.startswith("!"))

    def test_doctor_by_licence_then_enter(self):
        hits = iter([2, 0])
        msg, keys = self.run_step("doctor", data(), patient_hits=lambda: next(hits, 0))
        self.assertEqual(keys, ["f7", "ctrl+a", "type #90353", "enter", "enter"])
        self.assertFalse(msg.startswith("!"))

    def test_sig_in_do_it_never_types_into_an_unknown_box(self):
        msg, keys = self.run_step("sig", data(auto=True), focus_form_field=lambda labels: False)
        self.assertTrue(msg.startswith("!"))
        self.assertEqual(keys, [])

    def test_sig_found_replaces_the_text(self):
        _, keys = self.run_step("sig", data(auto=True), focus_form_field=lambda labels: True)
        self.assertEqual(keys, ["ctrl+a", "type 1 CAP PO BID"])


class Validation(unittest.TestCase):
    def test_rejects_bad_input(self):
        with self.assertRaises(w.ValidationError):
            w.validate_data({"drug_name": "x", "din_code": "123"}, ("drug_name",))
        with self.assertRaises(w.ValidationError):
            w.validate_data({"drug_name": "a\x07b"}, ("drug_name",))

    def test_extras_are_cleaned(self):
        d = data(history_names=["A 10mg", "bad\x00name", ""], strength="10 mg", auto=True)
        self.assertEqual((d["history_names"], d["strength"], d["auto"]), ("A 10mg", "10 mg", "1"))


if __name__ == "__main__":
    unittest.main()


class UpdateNames(unittest.TestCase):
    def test_only_plain_module_names_are_accepted(self):
        ok = [n for n in ("kroll_driver.py", "fax_open.py", "../x.py", "a.prev.py", "a.new.py", "X.py", "c:\\x.py") if w.MODULE_NAME.match(n)]
        self.assertEqual(ok, ["kroll_driver.py", "fax_open.py"])


class UpdateCheck(unittest.TestCase):
    """check_files: an update is tested as a whole (new files + every other module) before anything is swapped in."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "workstation_helper.py").write_text("import kroll_driver\n")
        (self.dir / "kroll_driver.py").write_text("OLD = 1\n")
        (self.dir / "kroll_driver.prev.py").write_text("this backup is not a module (\n")

    def check(self, **files):
        with mock.patch.object(w, "BASE_DIR", self.dir):
            w.check_files({n.replace("__", "."): t.encode() for n, t in files.items()})

    def test_a_complete_split_passes(self):
        self.check(workstation_helper__py="import kroll_screen, kroll_driver\nassert kroll_screen.NEW\n", kroll_screen__py="NEW = 1\n")
        self.assertFalse((self.dir / "_update_check").exists())          # the scratch folder is cleaned up
        self.assertEqual((self.dir / "kroll_driver.py").read_text(), "OLD = 1\n")   # nothing live was touched

    def test_a_missing_module_is_refused(self):
        with self.assertRaises(RuntimeError):
            self.check(workstation_helper__py="import kroll_screen\n")

    def test_a_broken_module_is_refused(self):
        with self.assertRaises(Exception):
            self.check(workstation_helper__py="import kroll_screen\n", kroll_screen__py="def broken(:\n")
