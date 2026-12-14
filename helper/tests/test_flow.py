"""flow.py (the Kroll server agent): fax pages, the drug pick (patient history through Health Canada's generic first,
then the pharmacy's usual product) and small helpers. A fake Kroll database answers the queries."""
import io
import logging
import types
import unittest
from unittest import mock

from . import _env  # noqa: F401
import flow


try:
    import PIL  # noqa: F401
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


@unittest.skipUnless(HAS_PIL, "Pillow not installed here")
class Pages(unittest.TestCase):
    def tiff(self, n):
        from PIL import Image, ImageDraw
        pages = []
        for i in range(n):
            im = Image.new("1", (1728, 2200), 1)
            ImageDraw.Draw(im).text((100, 100 + i * 300), f"PAGE {i + 1}", fill=0)
            pages.append(im)
        buf = io.BytesIO()
        pages[0].save(buf, format="TIFF", save_all=True, append_images=pages[1:], compression="group4")
        return buf.getvalue()

    def test_every_page_of_every_attachment(self):
        self.assertEqual(len(flow.fax_page_urls([self.tiff(4)])), 4)
        self.assertEqual(len(flow.fax_page_urls([self.tiff(1), self.tiff(2)])), 3)

    def test_fits_one_upload(self):
        urls = flow.fax_page_urls([self.tiff(8)])
        self.assertLessEqual(sum(map(len, urls)), flow.FAX_PAGES_B64_BUDGET)
        self.assertTrue(all(u.startswith("data:image/jpeg;base64,") for u in urls))


PRODUCTS = {
    "crestor": [{"drug_id": 1, "din": "02265540", "name": "Crestor 5mg TAB", "uses": 117, "level": 1},
                {"drug_id": 2, "din": "02247162", "name": "Crestor 5mg TAB (old)", "uses": 3, "level": 1}],
    "rosuvastatin": [{"drug_id": 10, "din": "02337975", "name": "Apo-Rosuvastatin 5mg", "uses": 900, "level": 1},
                     {"drug_id": 11, "din": "02378523", "name": "Mint-Rosuvastatin 5mg", "uses": 40, "level": 1}],
}


class FakeDB:
    cfg = types.SimpleNamespace(rx_schema={"rx_table": "Rx", "rx_pat_id": "PatID", "rx_drug_id": "DrgID", "rx_created": "Created",
                                           "rx_id": "ID", "rx_sig": "Sig"})
    log = logging.getLogger("test")

    def search_drugs(self, name, strength=""):
        key = next((key for key in PRODUCTS if key in name.lower()), None)
        return [dict(p) for p in PRODUCTS.get(key, [])]


class FakeCursor:
    def __init__(self, history):
        self.history, self.rows, self.description = history, [], [("rx_drug_id",), ("rx_sig",), ("rx_created",)]

    def execute(self, query, params):
        self.rows = [(d, "1 TAB PO OD", "2026-11-01") for d in self.history if d in set(params[1:])]

    def fetchall(self):
        return self.rows


class DrugPick(unittest.TestCase):
    MED = {"drug_name": "Crestor (Tablet)", "strength": "5 mg", "generic_name": "rosuvastatin"}

    def pick(self, history):
        with mock.patch.object(flow, "dose_splits", lambda db, med: []), mock.patch.object(flow, "_drug_sigs", lambda db, cur, ids: []):
            drug, _last, _fill = flow._enrich_drug(FakeDB(), FakeCursor(history), dict(self.MED), {"status": "exact", "pat_id": 7})
        return {c["din"]: c["name"] for c in drug["candidates"]}.get(drug["pick"]), drug["reason"]

    def test_patients_own_generic_beats_the_brand_on_the_fax(self):
        name, reason = self.pick([10])
        self.assertEqual(name, "Apo-Rosuvastatin 5mg")
        self.assertIn("found through Health Canada", reason)

    def test_no_history_takes_the_pharmacys_usual_product(self):
        self.assertEqual(self.pick([])[0], "Crestor 5mg TAB")

    def test_patient_on_the_brand_keeps_the_brand(self):
        self.assertEqual(self.pick([1, 10])[0], "Crestor 5mg TAB")


class Helpers(unittest.TestCase):
    def test_sig_fix_safety(self):
        self.assertTrue(flow.sig_fix_is_safe("1 TAB PO OD", "1 TAB PO OD WITH FOOD"))
        self.assertFalse(flow.sig_fix_is_safe("1 TAB PO OD", "2 TAB PO OD"))

    def test_names(self):
        self.assertEqual(flow.split_patient_name("Grimo, Cheryl"), ("Cheryl", "Grimo"))
        self.assertEqual(flow.split_patient_name("Cheryl Marie Grimo"), ("Cheryl", "Grimo"))


if __name__ == "__main__":
    unittest.main()


class SelfUpdate(unittest.TestCase):
    """The agent's updater with several files: modules go in before the self-check and all come back out if it fails."""

    def setUp(self):
        import base64, hashlib, json, tempfile
        from pathlib import Path
        self.b64, self.sha, self.json = base64.b64encode, (lambda b: hashlib.sha256(b).hexdigest()), json
        self.dir = Path(tempfile.mkdtemp())
        self.me = self.dir / "flow.py"
        self.old = b'AGENT_CODE_VERSION = "1.0.0"\n' + b"#" * 60_000
        self.me.write_bytes(self.old)
        (self.dir / "kroll_sql.py").write_bytes(b"OLD = 1\n")
        (self.dir / "kroll_sql.prev.py").write_bytes(b"ignored backup\n")
        self.new = b'AGENT_CODE_VERSION = "99.0.0"\n' + b"#" * 60_000

    def run_update(self, selfcheck_ok, modules):
        body = {"update": True, "sha": self.sha(self.new), "content_b64": self.b64(self.new).decode(),
                "modules": [{"name": n, "sha": self.sha(b), "content_b64": self.b64(b).decode()} for n, b in modules]}
        sent = {}
        resp = types.SimpleNamespace(status_code=200, json=lambda: body)
        cloud = types.SimpleNamespace(session=types.SimpleNamespace(get=lambda url, timeout, params: sent.update(params) or resp),
                                      _sibling=lambda name: name)
        check = types.SimpleNamespace(returncode=0 if selfcheck_ok else 1, stdout="", stderr="boom")
        with mock.patch.object(flow, "__file__", str(self.me)), mock.patch.object(flow, "BASE_DIR", self.dir), \
                mock.patch.object(flow, "PENDING_UPDATE", self.dir / "update_pending.json"), \
                mock.patch.object(flow.subprocess, "run", lambda *a, **k: check), mock.patch.object(flow.sys, "platform", "linux"):
            done = flow.self_update(types.SimpleNamespace(store_id="s"), cloud, logging.getLogger("t"))
        return done, sent

    def test_modules_and_flow_swapped_in(self):
        done, sent = self.run_update(True, [("kroll_sql.py", b"NEW = 2\n"), ("fax_pages.py", b"PAGES = 1\n")])
        self.assertTrue(done)
        self.assertEqual(self.me.read_bytes(), self.new)
        self.assertEqual((self.dir / "kroll_sql.py").read_bytes(), b"NEW = 2\n")
        self.assertTrue((self.dir / "fax_pages.py").exists())
        self.assertEqual(sent["mods"].split(",")[0].split(":")[0], "kroll_sql.py")   # reports its modules, not the backups
        self.assertNotIn("prev", sent["mods"])
        pending = self.json.loads((self.dir / "update_pending.json").read_text())
        self.assertEqual((pending["modules"], pending["created"]), (["kroll_sql.py"], ["fax_pages.py"]))

    def test_failed_selfcheck_puts_everything_back(self):
        done, _ = self.run_update(False, [("kroll_sql.py", b"NEW = 2\n"), ("fax_pages.py", b"PAGES = 1\n")])
        self.assertFalse(done)
        self.assertEqual(self.me.read_bytes(), self.old)
        self.assertEqual((self.dir / "kroll_sql.py").read_bytes(), b"OLD = 1\n")
        self.assertFalse((self.dir / "fax_pages.py").exists())

    def test_a_path_as_module_name_is_refused(self):
        done, _ = self.run_update(True, [("../evil.py", b"X = 1\n")])
        self.assertFalse(done)
        self.assertEqual(self.me.read_bytes(), self.old)
