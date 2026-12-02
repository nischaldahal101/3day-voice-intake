"""Stage O1: Onyx order preview reader. Offline: the Claude client is faked, no network,
no FieldPulse. All names, numbers and prices are MADE UP (no real customers or PDFs).

Run: /tmp/vi-py314/bin/python -m unittest test_onyx_order
"""

import copy
import os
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
            item('(2) Mist 96" Long Flat Trim', 60.0, quantity=2),
            item('#4 (3) Mist 96" Long Flat Trim', 90.0, item_no="#6000009"),   # count in title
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
    """O2: one product per kit (Mike's labels as the fill text) + ONE for every add-on."""

    def setUp(self):
        self.block = oo.read(raw_onyx(kits=[kit(1234.56, curb="x", base={
            "size": '36" x 36"', "color": "Glacier", "finish": "Gloss Smooth",
            "curb": "Mid Height", "drain": "Center Drain"},
            walls={"height": '75 1/4"', "color": "Mist", "style": "Shiplap"})],
            items=[item("Mist Gloss Smooth Liberty Corner Caddy", 77.70,
                        color="Mist", finish="Gloss Smooth"),
                   item("Liberty Corner Foot Shelf", 20.0, item_no="#6000002")]))["onyx"]

    def products(self, block=None):
        return oo.fill_products(json.loads(json.dumps(block or self.block)))   # as stored

    def test_kit_labels_text(self):
        k, acc = self.products()
        self.assertEqual((k["ref"], k["item_type"], k["quantity"], k["unit_price"], k["source"]),
                         ("kit0", "Shower Base", 1, Decimal("1234.56"), "onyx"))
        self.assertEqual(k["block"], 'Base Size- 36" x 36"\nBase Height- Mid\nBase Color- Glacier\n'
                                     'Drain- center\nWall Style- Shiplap\nWall Height- 75 1/4"\n'
                                     'Wall Color- Mist')
        self.assertIsNone(k["price_note"])
        self.assertEqual(list(k["labels"]), list(oo.LABEL_KEYS))

    def test_null_label_keeps_label(self):
        self.assertEqual(oo.labels_text({}), "\n".join(f"{k}-" for k in oo.LABEL_KEYS))
        self.assertEqual(oo.kit_labels({}), dict.fromkeys(oo.LABEL_KEYS))
        for curb, want in (("Low Profile", "Low"), ("Mid Height", "Mid"), ("High", "High"),
                           ("Low/Mid", "Low/Mid"), ("Custom 4 in", "Custom 4 in")):
            self.assertEqual(oo.kit_labels({"base": {"curb": curb}})["Base Height"], want)

    def test_drain_uses_mikes_tokens(self):
        # 2026-12-01: his template says "Drain- LH, RH, center"; the stored value stays Center/Left/Right.
        for stored, want in (("Left", "LH"), ("Right", "RH"), ("Center", "center"), ("Left Drain", "LH"),
                             ("centre", "center"), ("Drain from Rear/Left", None), ("Left/Right", None),
                             (None, None), ("", None)):
            with self.subTest(stored=stored):
                labels = oo.kit_labels({"base": {"drain": stored}})
                self.assertEqual(labels["Drain"], want)
                self.assertIn(f"Drain- {want}" if want else "\nDrain-\n", oo.labels_text(labels))

    def test_accessories_one_product_sum(self):
        _k, acc = self.products()
        self.assertEqual((acc["ref"], acc["item_type"], acc["quantity"], acc["unit_price"]),
                         ("accessories", "Corner Seat", 1, Decimal("97.70")))
        self.assertEqual(acc["block"], "Onyx accessories:\n"
                         "- 1 x Mist Gloss Smooth Liberty Corner Caddy (Mist Gloss Smooth)\n"
                         "- 1 x Liberty Corner Foot Shelf (White Gloss Smooth)")
        self.assertIsNone(acc["price_note"])
        self.assertEqual(len([p for p in self.products() if p["item_type"] == "Niche"]), 0)

    def test_accessories_quantity_and_missing_cost(self):
        b = oo.read(raw_onyx(kits=[], items=[
            item("Corner Seat", 50.0),
            item('(2) Flat Trim', 60.0, item_no="#6000003"),              # cost maybe for both
            item("Custom Slab", None, None, item_no="#6000004")]))["onyx"]
        (acc,) = self.products(b)
        self.assertIsNone(acc["unit_price"])
        self.assertIn("Flat Trim", acc["price_note"])
        self.assertIn("Custom Slab", acc["price_note"])
        self.assertNotIn("Corner Seat;", acc["price_note"])
        self.assertIn("- 2 x (2) Flat Trim", acc["block"])
        # unit cost x quantity when the unit cost is known
        b2 = json.loads(json.dumps(b))
        b2["items"] = [dict(b2["items"][0], quantity=3)]
        (acc2,) = self.products(b2)
        self.assertEqual(acc2["unit_price"], Decimal("150.00"))

    def test_kit_without_cost_and_two_kits(self):
        b = oo.read(raw_onyx(kits=[kit(None, None), kit(900.0, kit_id="#7000009", number="#2")]))["onyx"]
        k1, k2 = self.products(b)
        self.assertEqual((k1["ref"], k2["ref"]), ("kit0", "kit1"))
        self.assertIsNone(k1["unit_price"])
        self.assertIn("no cost for this kit", k1["price_note"])
        self.assertEqual(k2["unit_price"], Decimal("900.00"))

    def test_garbage_block(self):
        self.assertEqual(oo.fill_products(None), [])
        self.assertEqual(oo.fill_products({"kits": "x", "items": [1, None]}), [])
        k, acc = oo.fill_products({"kits": [{"cost": 12.5}], "items": [{"unit_cost": 5}]})
        self.assertIsNone(k["unit_price"])              # stored money is a string; else null
        self.assertIsNone(acc["unit_price"])

    def test_plan_on_mikes_template(self):
        """The Bathroom template (fixture: made-up values): the kit fills the Shower Base line
        (template labels replaced), the add-ons fill Corner Seat / Accessories ("-")."""
        est = {"id": 1, "line_items": [{"line_title": "Shower and Glass", "line_components": [
            {"item_id": 8880606, "title": "Onyx/Swan Shower w/base",
             "description": "Base Size- L x W\nBase Height- Low, Mid, High\nBase Color-\nDrain-\n"
                            "Wall Style-\nWall Height-\nWall Color-",
             "unit_cost": "1600.00", "unit_price": "3200.00", "quantity": 1},
            {"item_id": 8880558, "title": "Onyx Corner Seat / Accessories", "description": "-",
             "unit_cost": "300.00", "unit_price": "600.00", "quantity": 1}]}]}
        plan = estimate_fill.build_plan(est, self.products())
        by = {m["product"]["ref"]: m for m in plan["matched"]}
        self.assertEqual(set(by), {"kit0", "accessories"})
        self.assertEqual(by["kit0"]["new_description"], self.products()[0]["block"])
        self.assertEqual((by["kit0"]["old_unit_cost"], by["kit0"]["new_unit_cost"]),
                         ("1600.00", "1234.56"))
        self.assertEqual(by["kit0"]["flags"], [])
        self.assertEqual(by["accessories"]["new_unit_cost"], "97.70")
        self.assertTrue(by["accessories"]["new_description"].startswith("Onyx accessories:"))
        self.assertEqual(by["kit0"]["product"]["name"], self.products()[0]["title"])
        self.assertEqual(plan["ambiguous"], [])

    def test_two_kits_one_line_asks(self):
        b = oo.read(raw_onyx(kits=[kit(), kit(900.0, kit_id="#7000009", number="#2")]))["onyx"]
        est = {"id": 1, "line_items": [{"line_title": "Shower and Glass", "line_components": [
            {"item_id": 8880606, "title": "Onyx/Swan Shower w/base", "description": "",
             "unit_cost": "0", "quantity": 1}]}]}
        plan = estimate_fill.build_plan(est, self.products(b))
        self.assertEqual(plan["matched"], [])
        self.assertEqual({a["product"]["ref"] for a in plan["ambiguous"]}, {"kit0", "kit1"})

    def test_types_exist_in_estimate_fill(self):
        for t in ("Shower Base", "Corner Seat"):
            self.assertIn(t, estimate_fill.TYPE_ITEM_IDS)


class TestTemplateDetection(unittest.TestCase):
    """O2: Mike's shower-line label template counts as labels-only; real answers don't."""

    TEMPLATE = ("Base Size- L x W\nBase Height- Low, Mid, High\nBase Color-\nDrain- LH, RH, center\n"
                "Wall Style-\nWall Height-\nWall Color-")
    OLD_FORMS = ("Base Height - \nWalls Style - \nWalls Color - \nWalls Height -",
                 "Base Height - \nBase Color-\nWalls Style - \nWalls Color - \nWalls Height -")

    def test_f143_exact_template_and_old_forms_are_blank(self):
        T = self.TEMPLATE
        for text in (T, T.replace("\n", "\r\n"), T.replace("\n", "   \n") + "  ",
                     "base size-  l  X  w\nBASE HEIGHT- low ,mid,  high\nDrain-lh,rh , CENTER",
                     "Base Size- L x W Base Height- Low, Mid, High Base Color- Drain- LH, RH, center",
                     *self.OLD_FORMS, "-", "", "Base Color-\nDrain-",
                     "BASE COLOR -  Drain- Walls Height \u2013", "walls   style:"):
            with self.subTest(text=text):
                self.assertTrue(estimate_fill.is_blank_template(text))

    def test_f143_anything_else_is_a_real_value(self):
        for text in ("Drain- Left/rear", "Drain- LH", "Drain- center", "Drain- LH, RH",
                     "Base Height- Low, Mid", "Base Height- Mid, Low, High", "Base Height- Low",
                     "Base Size- 60x36", "Base Height - Low Profile", "Base Height - Low Profile 60x36",
                     'Base Height - 1-1/2"', "Base Height- Low, Mid, ...", "Base Size: W x L",
                     "Wall Style- \u2026", "Drain- Center, Left, Right", "Base Size- 36 x 36",
                     "Base Size- L x W\nBase Color- Glacier", "Base Size- L x W\nCustomer wants a bench",
                     self.TEMPLATE.replace("Drain- LH, RH, center", "Drain- Left/rear")):
            with self.subTest(text=text):
                self.assertFalse(estimate_fill.is_blank_template(text))
                p = estimate_fill._product({"ref": "kit0", "block": "Base Size- 9\" x 9\""})
                new, flag = estimate_fill._new_description(text, p)
                self.assertEqual(flag, "kept_text")
                self.assertTrue(new.startswith(text.rstrip()))

    F144_NOTES = ("No wall trim", "Wall trim", "No drain", "Base", "Height", "Wall", "Style",
                  "Base color wall", "Drain Wall")

    def test_f144_label_word_notes_are_real_text(self):
        prod = estimate_fill._product({"ref": "kit0", "block": "Base Size- 9\" x 9\""})
        for note in self.F144_NOTES:
            for text in (note, self.TEMPLATE + "\n" + note, note + "\n" + self.TEMPLATE):
                with self.subTest(text=text):
                    self.assertFalse(estimate_fill.is_blank_template(text))
                    new, flag = estimate_fill._new_description(text, prod)
                    self.assertEqual(flag, "kept_text")
                    self.assertTrue(new.startswith(text))
        # Ferguson's generic label words are no longer "blank" for a vendor block either.
        self.assertFalse(estimate_fill.is_blank_template("Brand-\nColor-\nHandles-"))
        self.assertTrue(estimate_fill.is_blank_template("Brand-\nColor-\nHandles-", prompts=False))

    def test_f143_carts_keep_heads_rule(self):
        """Without a vendor block (carts) prompts and the plural labels are never blank."""
        for text in (self.TEMPLATE, "Drain- LH, RH, center", *self.OLD_FORMS):
            with self.subTest(text=text):
                self.assertFalse(estimate_fill.is_blank_template(text, prompts=False))

    def test_f140_format_is_not_provenance(self):
        prod = estimate_fill._product({"ref": "kit0", "item_type": "Shower Base",
                                       "block": "\n".join(f"{k}- new" for k in estimate_fill.SHOWER_LABELS)})
        mikes = ("Base Size- 48 x 36\nBase Height- High\nBase Color- Customer approved Sand\n"
                 "Drain- Left\nWall Style- Keep existing tile\nWall Height- 96 inches\n"
                 "Wall Color- Match existing")
        new, flag = estimate_fill._new_description(mikes, prod)
        self.assertEqual(flag, "kept_text")
        self.assertTrue(new.startswith(mikes + "\n\n"))
        # F-142: no ownership record. A full block of the same format with other values is
        # Mike's (kept + appended); the block we'd write now, exactly (CRLF / trailing spaces
        # ignored) -> unchanged.
        other = "\n".join(f"{k}- old" for k in estimate_fill.SHOWER_LABELS)
        self.assertEqual(estimate_fill._new_description(other, prod)[1], "kept_text")
        same = prod["block"].replace("\n", "  \r\n") + "\r\n"
        self.assertEqual(estimate_fill._new_description(same, prod), (same, "already_filled"))
        acc = estimate_fill._product({"ref": "accessories", "block": "Onyx accessories:\n- 1 x New"})
        self.assertEqual(estimate_fill._new_description("Onyx accessories:\n- 1 x Old", acc)[1], "kept_text")
        self.assertEqual(estimate_fill._new_description("-", acc), (acc["block"], None))
        new, flag = estimate_fill._new_description("Mike: client wants grey grout", prod)
        self.assertEqual(flag, "kept_text")
        self.assertEqual(estimate_fill._new_description(new, prod)[1], "already_filled")

    def test_f140_cart_descriptions_same_as_head(self):
        """A Ferguson product (no vendor block) gets exactly HEAD's _new_description result."""
        import importlib.util
        import subprocess
        import tempfile
        src = subprocess.run(["git", "show", "HEAD:mockfieldpulse/voice-intake/estimate_fill.py"],
                             capture_output=True, text=True, check=True,
                             cwd=os.path.dirname(os.path.abspath(__file__))).stdout
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write(src)
        spec = importlib.util.spec_from_file_location("estimate_fill_head", f.name)
        head = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(head)
        os.unlink(f.name)
        raw = {"ref": "item0", "item_type": "Shower Base", "brand": "Testbrand", "model": "TB-1",
               "finish": "White", "quantity": 1, "unit_price": None}
        texts = ("", "-", "Base Size- L x W\nBase Color-",
                 "Base Size- 48 x 36\nBase Height- High\nBase Color- Sand\nDrain- Left\n"
                 "Wall Style- Tile\nWall Height- 96\nWall Color- Match",
                 "Brand- Old\nModel- X\nColor- Red", "brand model color finish notes",
                 "Mike's own words", "Brand- Testbrand\nModel- TB-1\nColor- White",
                 "Drain- LH, RH, center", TestTemplateDetection.TEMPLATE, *TestTemplateDetection.OLD_FORMS,
                 "No wall trim", TestTemplateDetection.TEMPLATE + "\nNo wall trim", "Base color wall")
        for t in texts:
            with self.subTest(t=t):
                self.assertEqual(estimate_fill._new_description(t, estimate_fill._product(raw)),
                                 head._new_description(t, head._product(raw)))



class TestF141LongAccessories(unittest.TestCase):
    def addons(self, n, title="Accessory {i:02d} Liberty Custom Shower Wall Trim Molding Extension"):
        return [item(title.format(i=i), 10.0, item_no=f"#61{i:05d}") for i in range(1, n + 1)]

    def test_all_rows_kept_cost_matches(self):
        b = oo.read(raw_onyx(kits=[], items=self.addons(35)))["onyx"]
        (acc,) = oo.fill_products(b)
        self.assertEqual(acc["block"].count("\n- "), 35)
        self.assertIn("Accessory 35", acc["block"])
        self.assertEqual(acc["unit_price"], Decimal("350.00"))
        self.assertIsNone(acc["hold"])
        self.assertLessEqual(len(acc["block"]), oo.ACCESSORIES_MAX_CHARS)

    def test_short_rows_when_long_then_hold(self):
        b = oo.read(raw_onyx(kits=[], items=self.addons(45, "Accessory {i:02d} " + "Long words " * 20)))["onyx"]
        (acc,) = oo.fill_products(b)
        self.assertEqual(acc["block"].count("\n- "), 45)          # every row, shortened
        self.assertNotIn("(White", acc["block"])
        self.assertLessEqual(len(acc["block"]), oo.ACCESSORIES_MAX_CHARS)
        self.assertEqual(acc["unit_price"], Decimal("450.00"))
        b = oo.read(raw_onyx(kits=[], items=self.addons(150, "Accessory {i:03d} " + "Long words " * 20)))["onyx"]
        (acc,) = oo.fill_products(b)
        self.assertIsNone(acc["unit_price"])
        self.assertIsNone(acc["block"])
        self.assertIn("Too many add-ons", acc["hold"])
        est = {"id": 1, "line_items": [{"line_title": "Shower and Glass", "line_components": [
            {"item_id": 8880558, "title": "Onyx Corner Seat / Accessories", "description": "-",
             "unit_cost": "300.00", "quantity": 1}]}]}
        (m,) = estimate_fill.build_plan(est, [acc])["matched"]
        self.assertEqual((m["changes"], m["new_description"], m["new_unit_cost"]), (False, "-", "300.00"))
        self.assertIn("Too many add-ons", m["flags"][0])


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
