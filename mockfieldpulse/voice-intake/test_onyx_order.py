"""Stage O1: Onyx order preview reader. Offline: the Claude client is faked, no network,
no FieldPulse. All names, numbers and prices are MADE UP (no real customers or PDFs).

Run: /tmp/vi-py314/bin/python -m unittest test_onyx_order
"""

import copy
import json
import unittest
from decimal import Decimal

import test_fieldpulse_sync  # noqa: F401  (env scrub, network block)
from test_vendor_documents import Base, doc, ln  # noqa: E402

import estimate_fill  # noqa: E402
import onyx_order as oo  # noqa: E402
import vendor_documents as vd  # noqa: E402
import vendor_materials as vm  # noqa: E402

KIT_ID = "#7000001"


def kit(price=1111.11, label="Total Cost for Standard Shower Kit #7000002", **kw):
    k = {"number": "#1", "title": 'White 84" Tall Wavy Tile 60" X 32" Standard Shower Kit',
         "kit_id": KIT_ID, "price": price, "price_label": label,
         "base": {"size": '60" x 32"', "color": "White", "finish": "Gloss Smooth",
                  "curb": "Low Profile", "drain": "Center Drain"},
         "walls": {"height": '84"', "color": "White", "style": "Wavy Tile"},
         "parts": [{"title": 'White Gloss Smooth 60" x 32" Low Profile Center Drain Shower Base',
                    "item": "#5000001"},
                   {"title": "Cast Brass Shower Drain in Matte Black Finish", "item": "#5000002"}]}
    k.update(kw)
    return k


def item(title, price=None, label="Cost", **kw):
    i = {"number": "#2", "title": title, "item_no": "#6000001", "part_of_kit": None,
         "color": "White", "finish": "Gloss Smooth", "quantity": None, "price": price,
         "price_label": label if price is not None else None}
    i.update(kw)
    return i


def raw_onyx(kits=None, items=None, total=None, total_label="Total Cost (Does NOT Include Sales Tax)",
             **kw):
    o = {"order_preview": True, "reference": "1234567", "po": "00099",
         "order_total": total, "order_total_label": total_label if total is not None else None,
         "kits": [kit()] if kits is None else kits, "items": items or []}
    o.update(kw)
    return o


def codes(checks, level=None):
    return [c["code"] for c in checks if level is None or c["level"] == level]


class TestDetection(unittest.TestCase):
    def test_vendor_or_markers(self):
        self.assertTrue(oo.is_onyx("Onyx", {}))
        self.assertTrue(oo.is_onyx("The Onyx Collection, Inc", {}))
        self.assertTrue(oo.is_onyx(None, {"order_preview": True}))
        self.assertTrue(oo.is_onyx("Unknown seller", {"order_preview": True}))
        self.assertFalse(oo.is_onyx("Ferguson", {"order_preview": False}))
        self.assertFalse(oo.is_onyx("Ferguson", {}))
        self.assertFalse(oo.is_onyx("Onyx", None))        # no structured block: as today
        self.assertFalse(oo.is_onyx("Onyxx Tiles", {}))
        self.assertFalse(oo.is_onyx(None, {"order_preview": "yes"}))


class TestRead(unittest.TestCase):
    def test_kit_and_items_cost_pdf(self):
        r = oo.read(raw_onyx(items=[
            item("White Gloss Smooth 24 Inch X 13 Inch Liberty Enclosed Corner Seat", 50.5),
            item("White Gloss Smooth Liberty Wide Recessed Caddy", 40.0, item_no="#6000002"),
            item("Liberty Corner Foot Shelf", 10.0, item_no="#6000003"),
        ], total="$1,211.61"), "Testerson", "1234567")
        o = r["onyx"]
        self.assertEqual(o["price_kind"], "cost")
        self.assertEqual((o["reference"], o["po"], o["job_name"]), ("1234567", "00099", "Testerson"))
        (k,) = o["kits"]
        self.assertEqual(k["cost"], "1111.11")
        self.assertEqual(k["kit_id"], KIT_ID)
        self.assertEqual(k["type_guess"], "Shower Base")
        self.assertEqual(k["base"], {"size": '60" x 32"', "color": "White", "finish": "Gloss Smooth",
                                     "curb": "Low Profile", "drain": "Center"})
        self.assertEqual(k["walls"], {"height": '84"', "color": "White", "style": "Wavy Tile"})
        self.assertEqual([set(p) for p in k["parts"]], [{"title", "item"}] * 2)   # no price key
        self.assertEqual([i["type_guess"] for i in o["items"]], ["Corner Seat", "Niche", None])
        self.assertEqual([i["cost"] for i in o["items"]], ["50.50", "40.00", "10.00"])
        self.assertEqual([i["unit_cost"] for i in o["items"]], ["50.50", "40.00", "10.00"])
        self.assertEqual(o["order_total_cost"], "1211.61")
        self.assertEqual(codes(r["checks"]), ["onyx_total"])
        # One generic line per kit + one per item; kit parts are not lines.
        self.assertEqual(len(r["lines"]), 4)
        self.assertEqual(r["lines"][0]["unit_price"], 1111.11)
        self.assertEqual(r["lines"][0]["quantity"], 1)
        self.assertIn("Kit includes:", r["lines"][0]["details"])
        self.assertIn("Center drain", r["lines"][0]["details"])

    def test_part_of_kit_items_become_parts_never_priced(self):
        r = oo.read(raw_onyx(items=[
            item("White Base Shoe", 9.99, part_of_kit="7000001", item_no="#5000003"),
            item("Clear Silicone", None, part_of_kit="#7000001", item_no="#5000004"),
            item("Corner Seat", 50.0),
        ]))
        (k,) = r["onyx"]["kits"]
        self.assertEqual([p["item"] for p in k["parts"]][-2:], ["#5000003", "#5000004"])
        self.assertEqual([i["title"] for i in r["onyx"]["items"]], ["Corner Seat"])
        self.assertNotIn("9.99", json.dumps(r))      # a part's price is never kept

    def test_parts_of_an_unknown_kit(self):
        r = oo.read(raw_onyx(kits=[], items=[item("Panel", part_of_kit="#7999999")]))
        (k,) = r["onyx"]["kits"]
        self.assertEqual((k["kit_id"], k["title"], k["cost"]), ("7999999", None, None))
        self.assertIn("onyx_kit_not_found", codes(r["checks"], "warn"))

    def test_list_prices(self):
        r = oo.read(raw_onyx(kits=[kit(1500.0, "List Price")],
                             items=[item("Corner Seat", 99.0, "List")],
                             total=1599.0, total_label="Total List Price"))
        o = r["onyx"]
        self.assertEqual(o["price_kind"], "list")
        self.assertIsNone(o["kits"][0]["cost"])
        self.assertIsNone(o["items"][0]["cost"])
        self.assertIsNone(o["order_total_cost"])
        self.assertEqual(codes(r["checks"]), ["onyx_list_prices"])
        self.assertIn("Save it from Onyx with 'my cost'", r["checks"][0]["message"])
        self.assertTrue(all(l["unit_price"] is None and l["line_total"] is None for l in r["lines"]))

    def test_no_prices(self):
        r = oo.read(raw_onyx(kits=[kit(None, None)], items=[item("Corner Seat")]))
        self.assertEqual(r["onyx"]["price_kind"], "none")
        self.assertEqual(codes(r["checks"]), ["onyx_no_prices"])

    def test_unclear_and_mixed_prices(self):
        r = oo.read(raw_onyx(kits=[kit(1000.0, None)], items=[item("Corner Seat", 50.0, "Price")]))
        self.assertEqual(r["onyx"]["price_kind"], "unclear")
        self.assertIsNone(r["onyx"]["kits"][0]["cost"])
        self.assertEqual(codes(r["checks"]), ["onyx_unclear_prices"])
        r = oo.read(raw_onyx(kits=[kit(1000.0)], items=[item("Corner Seat", 50.0, "List Price")]))
        self.assertEqual(r["onyx"]["price_kind"], "unclear")
        self.assertEqual(r["onyx"]["kits"][0]["cost"], "1000.00")    # the cost stays a cost
        self.assertIsNone(r["onyx"]["items"][0]["cost"])
        self.assertIn("onyx_list_prices", codes(r["checks"]))

    def test_quantity_over_one_keeps_amount_no_unit_cost(self):
        r = oo.read(raw_onyx(kits=[], items=[
            item('(2) Breeze 96" Long Flat Trim', 60.0, quantity=2),
            item('#4 (3) Breeze 96" Long Flat Trim', 90.0, item_no="#6000009"),   # count in title
        ]))
        a, b = r["onyx"]["items"]
        self.assertEqual((a["quantity"], a["cost"], a["unit_cost"]), (2, "60.00", None))
        self.assertEqual((b["quantity"], b["cost"], b["unit_cost"]), (3, "90.00", None))
        self.assertEqual(codes(r["checks"]), ["onyx_quantity_cost"] * 2)
        self.assertIn("check whether the cost is per piece", r["checks"][0]["message"])
        self.assertEqual((r["lines"][0]["unit_price"], r["lines"][0]["line_total"]), (None, 60.0))

    def test_total_check(self):
        r = oo.read(raw_onyx(items=[item("Corner Seat", 50.0)], total=1200.0))
        self.assertEqual(codes(r["checks"], "warn"), ["onyx_total_mismatch"])
        self.assertIn("$1,161.11", r["checks"][0]["message"])
        r = oo.read(raw_onyx(items=[item("Corner Seat", 50.0)], total=1161.15))   # within 5 cents
        self.assertEqual(codes(r["checks"]), ["onyx_total"])
        r = oo.read(raw_onyx(items=[item("Corner Seat", None, None), item("Caddy", 5.0)],
                             total=1116.11))
        self.assertEqual(codes(r["checks"]), ["onyx_total_unchecked"])
        r = oo.read(raw_onyx(total=None))
        self.assertEqual(codes(r["checks"]), [])

    def test_bad_values_null_flagged(self):
        r = oo.read(raw_onyx(kits=[kit("about 1000", "Cost", base={"drain": "Drain from Rear/Left"})],
                             items=[item("Seat", -5, quantity="lots"), {"junk": 1}, "x", item(None, item_no=None)]))
        o = r["onyx"]
        self.assertIsNone(o["kits"][0]["cost"])
        self.assertIsNone(o["kits"][0]["base"]["drain"])
        self.assertEqual(len(o["items"]), 1)
        self.assertEqual((o["items"][0]["cost"], o["items"][0]["quantity"]), (None, None))

    def test_nothing_read(self):
        r = oo.read({"order_preview": True, "kits": [], "items": []})
        self.assertEqual(r["lines"], [])
        self.assertIn("onyx_not_structured", codes(r["checks"], "warn"))

    def test_drain_and_size(self):
        self.assertEqual(oo._drain("Left Drain"), "Left")
        self.assertEqual(oo._drain("centre"), "Center")
        self.assertIsNone(oo._drain("Left/Right"))
        self.assertIsNone(oo._drain(None))
        self.assertEqual(oo._size('60 in x 34 in'), '60" x 34"')
        self.assertEqual(oo._size("Custom"), "Custom")

    def test_f138_fractional_sizes_never_corrupted(self):
        cases = {'61 1/2" x 35"': '61 1/2" x 35"', '61" x 35 1/2"': '61" x 35 1/2"',
                 '61 1/2 x 35 1/2': '61 1/2" x 35 1/2"', '60.5" X 34"': '60.5" x 34"',
                 '1/2" x 3/4"': '1/2" x 3/4"',
                 # anything that isn't exactly two measurements stays as printed
                 '60" x 34" x 3"': '60" x 34" x 3"', 'approx 60 x 34': 'approx 60 x 34',
                 '61-1/2" x 35"': '61-1/2" x 35"', '60" x 34" Left': '60" x 34" Left'}
        for printed, want in cases.items():
            with self.subTest(printed):
                r = oo.read(raw_onyx(kits=[kit(base={"size": printed})]))
                self.assertEqual(r["onyx"]["kits"][0]["base"]["size"], want)
                (p,) = oo.fill_products(json.loads(json.dumps(r["onyx"])))
                self.assertEqual(p["labels"]["Base Size"], want)
                self.assertEqual(oo.kit_labels({"base": {"size": printed}})["Base Size"], want)


class TestProducts(unittest.TestCase):
    def setUp(self):
        self.block = oo.read(raw_onyx(items=[
            item("Liberty Corner Seat", 50.5),
            item("Recessed Niche", 20.0, item_no="#6000002", quantity=2),
            item("Custom Slab", None, None, item_no="#6000003"),
        ]))["onyx"]

    def test_one_per_kit_and_item(self):
        ps = oo.fill_products(json.loads(json.dumps(self.block)))   # as stored (JSONB)
        self.assertEqual([p["ref"] for p in ps], ["kit0", "item0", "item1", "item2"])
        k = ps[0]
        self.assertEqual((k["item_type"], k["quantity"], k["unit_price"], k["source"], k["brand"]),
                         ("Shower Base", 1, Decimal("1111.11"), "onyx", "Onyx"))
        self.assertEqual(k["labels"], {"Base Size": '60" x 32"', "Base Height": "Low Profile",
                                       "Base Color": "White", "Drain": "Center",
                                       "Wall Style": "Wavy Tile", "Wall Height": '84"',
                                       "Wall Color": "White"})
        self.assertEqual([p["item_type"] for p in ps[1:]], ["Corner Seat", "Niche", None])
        self.assertEqual([p["unit_price"] for p in ps[1:]], [Decimal("50.50"), None, None])
        self.assertEqual(ps[2]["quantity"], 2)
        self.assertEqual(ps[1]["finish"], "White Gloss Smooth")

    def test_labels_null_when_missing(self):
        self.assertEqual(oo.kit_labels({}), dict.fromkeys(oo.LABEL_KEYS))
        self.assertEqual(list(oo.kit_labels({}).keys()), list(oo.LABEL_KEYS))

    def test_types_exist_in_estimate_fill_and_plan_reads_them(self):
        for t in ("Shower Base", "Corner Seat", "Niche"):
            self.assertIn(t, estimate_fill.TYPE_ITEM_IDS)
        est = {"id": 1, "line_items": [
            {"line_title": "Shower", "line_components": [
                {"item_id": 8880606, "title": "Onyx Shower w/base", "description": "",
                 "unit_cost": 0, "quantity": 1}]},
            {"line_title": "Seat", "line_components": [
                {"item_id": 8880558, "title": "Onyx Corner Seat", "description": "",
                 "unit_cost": 0, "quantity": 1}]}]}
        plan = estimate_fill.build_plan(est, oo.fill_products(self.block))
        matched = {m["product"]["ref"] if "product" in m else m.get("ref") for m in plan["matched"]}
        self.assertTrue({"kit0", "item0"} <= matched, plan)

    def test_garbage_block(self):
        self.assertEqual(oo.fill_products(None), [])
        self.assertEqual(oo.fill_products({"kits": "x", "items": [1, None]}), [])
        ps = oo.fill_products({"kits": [{"cost": 12.5}], "items": [{"type_guess": "Faucet"}]})
        self.assertIsNone(ps[0]["unit_price"])          # stored money is a string; else null
        self.assertIsNone(ps[1]["item_type"])           # only Onyx guesses are trusted


class TestReader(Base):
    """Through vendor_documents.read_vendor_document (the same single Claude call)."""

    def onyx_doc(self, **kw):
        return doc([ln(part_number="#5000001", name="Shower Base"),          # parts as lines
                    ln(part_number="#5000002", name="Drain"),
                    ln(part_number="#6000001", name="Corner Seat", unit_price=50.5)],
                   vendor="Onyx", document_type="order", document_number="1234567",
                   job_name="Testerson",
                   totals={"subtotal": None, "tax": None, "freight": None, "total": 1161.61},
                   onyx=raw_onyx(items=[item("Corner Seat", 50.5)], total=1161.61), **kw)

    def test_onyx_lines_replaced_and_checks(self):
        r = self.read(self.onyx_doc(), customer="Pat Testerson")
        self.assertEqual([l["name"] for l in r["lines"]],
                         ['White 84" Tall Wavy Tile 60" X 32" Standard Shower Kit', "Corner Seat"])
        self.assertEqual(set(r["lines"][0]), {"part_number", "name", "details", "notes",
                                              "quantity", "unit", "unit_price", "line_total"})
        self.assertEqual(codes(r["checks"]), ["onyx_total", "job_name_match"])
        self.assertNotIn("unpriced_lines", codes(r["checks"]))
        self.assertEqual(r["onyx"]["price_kind"], "cost")

    def test_job_name_mismatch_still_warns(self):
        r = self.read(self.onyx_doc(), customer="Pat Otherperson")
        self.assertIn("job_name_mismatch", codes(r["checks"], "warn"))

    def test_private_text_scrubbed_in_onyx_block(self):
        d = self.onyx_doc()
        d["onyx"]["po"] = "Tel 555-123-4567"
        d["onyx"]["items"][0]["finish"] = "email x@y.test"
        r = self.read(d)
        self.assertNotIn("555-123", json.dumps(r))
        self.assertNotIn("x@y.test", json.dumps(r))

    def test_non_onyx_unchanged(self):
        base = doc([ln(name="Widget", quantity=1, unit_price=5.0)], vendor="Ferguson")
        plain = self.read(copy.deepcopy(base))
        with_null = self.read(dict(copy.deepcopy(base), onyx=None))
        confused = self.read(dict(copy.deepcopy(base), onyx={"order_preview": False, "kits": []}))
        self.assertNotIn("onyx", plain)
        self.assertEqual(plain, with_null)
        self.assertEqual(plain, confused)

    def test_onyx_vendor_without_block_as_today(self):
        r = self.read(doc([ln(part_number="#1", name="Shower Kit", quantity=1)], vendor="Onyx"))
        self.assertNotIn("onyx", r)
        self.assertEqual(codes(r["checks"]), ["unpriced_lines"])

    def test_f139_empty_block_lists_nothing_unchecked(self):
        """Recognised Onyx, no usable kit/item: the model's lines (an unlabeled price and a
        separate kit part) are evidence only; the combined material list gets nothing."""
        for block in ({"order_preview": True, "kits": [], "items": [], "order_total": 2000,
                       "order_total_label": "Total List Price"},
                      {"order_preview": True, "kits": "junk", "items": [{"x": 1}, None]},
                      {}):
            with self.subTest(block=block):
                d = doc([ln(part_number="KIT-90001", name="Shower Kit", quantity=1, unit_price=2000.0),
                         ln(part_number="B-1", name="Base", quantity=1, unit_price=500.0,
                            details="Part of Kit: kit-90001")],
                        vendor="Onyx", document_type="order", onyx=block)
                r = self.read(d)
                self.assertEqual(r["lines"], [])
                self.assertIn("onyx_not_structured", codes(r["checks"], "warn"))
                self.assertNotIn("no_lines", codes(r["checks"]))
                evidence = r["onyx"]["lines_as_read"]
                self.assertEqual([l["unit_price"] for l in evidence], [2000.0, 500.0])
                self.assertNotIn("_printed_total", evidence[0])
                built = vm.build_material_list([{"id": "doc_000000000002", "status": "done",
                                                 "created_at": "2026-11-27T10:00:00+00:00",
                                                 "filename": "Made up.pdf", "result": r}])
                self.assertEqual((built["sections"], built["line_count"]), ([], 0))
        # The list-price total still gives the list note.
        d = doc([ln(name="Shower Kit", unit_price=2000.0)], vendor="Onyx",
                onyx={"order_preview": True, "order_total": 2000, "order_total_label": "Total List Price"})
        self.assertIn("onyx_list_prices", codes(self.read(d)["checks"], "warn"))

    def test_f139_structured_read_has_no_evidence_key(self):
        self.assertNotIn("lines_as_read", self.read(self.onyx_doc())["onyx"])

    def test_prompt_mentions_onyx_rules(self):
        for needle in ("ORDER PREVIEW", "order_preview", "Never treat a list price as a cost",
                       "never give a part a price", '"onyx": null'):
            self.assertIn(needle, vd.SYSTEM_PROMPT)


class TestMaterialList(Base):
    def test_no_double_count_one_line_per_kit(self):
        r = self.read(TestReader.onyx_doc(self))
        built = vm.build_material_list([{"id": "doc_000000000001", "status": "done",
                                         "created_at": "2026-11-27T10:00:00+00:00",
                                         "filename": "Made up.pdf", "result": r}])
        (sec,) = built["sections"]
        self.assertEqual(sec["vendor"], "Onyx")
        self.assertEqual([(l["title"][:20], l["unit_price"]) for l in sec["lines"]],
                         [('White 84" Tall Wavy ', 1111.11), ("Corner Seat", 50.5)])
        self.assertEqual(built["line_count"], 2)
        self.assertNotIn(vm.FLAG_NO_PRICE, sec["lines"][0]["flags"])


if __name__ == "__main__":
    unittest.main()
