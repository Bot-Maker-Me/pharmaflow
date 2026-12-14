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

    def test_names_and_dins(self):
        self.assertEqual(flow.split_patient_name("Grimo, Cheryl"), ("Cheryl", "Grimo"))
        self.assertEqual(flow.split_patient_name("Cheryl Marie Grimo"), ("Cheryl", "Grimo"))
        self.assertTrue(flow.din_check_ok("02019930"))
        self.assertFalse(flow.din_check_ok("123"))


if __name__ == "__main__":
    unittest.main()
