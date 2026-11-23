"""Stage E6: estimate_fill.py (pure): picking the target estimate, matching vendor products
to template lines, the plan, the full-body PUT and the after-write check. All data is MADE
UP (pricebook item ids and template line titles are the ones in docs/FIELDPULSE_API.md).

Run: /tmp/vi-cartmode/bin/python -m unittest test_estimate_fill
"""

import copy
import unittest
from decimal import Decimal

import estimate_fill as ef

CID = 101


def comp(title, item_id, desc="", cost="0.00", price="0.00", qty=1, method="set_price_manually",
         **extra):
    return {"id": 50000 + item_id % 1000, "item_id": item_id, "title": title, "description": desc,
            "sku": None, "quantity": qty, "unit_price": price, "unit_cost": cost, "taxable": False,
            "price_update_method": method, "type": "product", "unit_measure": None,
            "automatic_markup_percentage": None, "is_hidden": False, "tax_rate": None,
            "created_at": "2026-11-01 10:00:00", **extra}


def line(n, title, comps, **extra):
    return {"id": 70000 + n, "line_number": n, "line_type": "group", "line_title": title,
            "line_description": None, "line_quantity": 1, "line_price_visibility": "group",
            "line_visibility": "all", "group_number": 1, "is_optional": False,
            "is_selected": True, "line_components": comps, "subtotal": "123.00", **extra}


def bath_estimate(**over):
    est = {
        "id": 23800001, "customer_id": CID, "job_id": None, "project_id": 4401,
        "title": "Bathroom Estimate Template 2026_02_10", "tax_rate": "7.00",
        "status_id": ef.ACCEPTED_STATUS, "status_workflow_id": 327306,
        "notes": "Customer-visible note by Mike", "internal_notes": "Mike internal",
        "reference": "REF-1", "due_date": "1767225600", "commission_recipient_id": None,
        "commission_type": None, "commission_percent": None,
        "total": "18500.00", "subtotal": "17290.00", "cost_total": "9100.00",
        "estimate_accept_at": "2026-11-20 15:00:00", "contract_id": 107000,
        "created_at": "2026-11-10 09:00:00", "updated_at": "2026-11-21 08:00:00",
        "deleted_at": None, "is_template": False,
        "line_items": [
            line(0, "Shower and Glass", [
                comp("Onyx/Swan Shower w/base", 8880606, "Base Size- L x W\nBase Color-",
                     "1500.00", "3000.00"),
                comp("Niche", 8024740, "", "100.00", "200.00"),
                comp("Onyx Corner Seat / Accessories", 8880558, "", "80.00", "160.00"),
            ]),
            line(1, "Mechanicals / Subcontracts", [
                comp("Tub/Shower Fixtures and Valve", 8880618, "Brand-\nColor-\nHandles-",
                     "300.00", "650.00"),
                comp("Faucet - Bathroom", 8880612, "brand model color finish notes",
                     "150.00", "320.00", method="automatic_markup",
                     automatic_markup_percentage=100),
                comp("Faucet - Kitchen", 8880607, "Brand-\nColor-", "200.00", "410.00"),
                comp("Plumbing", 7000001, "", "900.00", "1800.00", method="automatic_markup"),
            ]),
            line(2, "Other Direct Cost(s)", [
                comp("Final Price Adjustment", ef.FINAL_ADJUSTMENT_ITEM_ID, "", "0.00", "-250.00"),
            ]),
        ],
    }
    est.update(over)
    return est


def product(ref, item_type, room="Master Bath", brand="Testbrand", model="TB-100",
            finish="Brushed Nickel", qty=1, price="245.10"):
    return {"ref": ref, "item_type": item_type, "room": room, "brand": brand, "model": model,
            "finish": finish, "quantity": qty,
            "unit_price": Decimal(price) if price is not None else None, "source": "test"}


class TestPickTarget(unittest.TestCase):
    def est(self, eid, status, cid=CID, created="2026-11-01", **kw):
        return {"id": eid, "customer_id": cid, "status_id": status, "title": f"E{eid}",
                "total": "100.00", "created_at": created, **kw}

    def test_one_accepted_wins_over_open_ones(self):
        rows = [self.est(1, ef.DRAFT_STATUS), self.est(2, ef.ACCEPTED_STATUS),
                self.est(3, ef.SENT_STATUS), self.est(9, ef.ACCEPTED_STATUS, cid=999)]
        out = ef.pick_target(rows, CID)
        self.assertEqual((out["state"], out["target_id"]), ("target", 2))
        self.assertEqual({c["id"] for c in out["candidates"]}, {1, 2, 3})    # other customer out

    def test_no_accepted_one_open(self):
        for status in ef.OPEN_STATUSES:
            with self.subTest(status=status):
                out = ef.pick_target([self.est(5, status), self.est(6, 1793993)], CID)
                self.assertEqual((out["state"], out["target_id"]), ("target", 5))

    def test_several_means_choice(self):
        for rows in ([self.est(1, ef.ACCEPTED_STATUS), self.est(2, ef.ACCEPTED_STATUS)],
                     [self.est(1, ef.DRAFT_STATUS), self.est(2, ef.PRESENTED_STATUS)],
                     [self.est(1, 1793993)]):
            with self.subTest(rows=[r["status_id"] for r in rows]):
                out = ef.pick_target(rows, CID)
                self.assertEqual((out["state"], out["target_id"]), ("choose", None))
                self.assertEqual(len(out["candidates"]), len(rows))
                self.assertEqual(set(out["candidates"][0]),
                                 {"id", "title", "status_id", "status", "total", "created_at",
                                  "updated_at"})

    def test_choice_used_only_when_rule_has_none(self):
        rows = [self.est(1, ef.DRAFT_STATUS), self.est(2, ef.PRESENTED_STATUS)]
        out = ef.pick_target(rows, CID, chosen_id=2)
        self.assertEqual((out["state"], out["target_id"], out["chosen"]), ("target", 2, True))
        self.assertEqual(ef.pick_target(rows, CID, chosen_id=77)["state"], "choose")
        rows.append(self.est(3, ef.ACCEPTED_STATUS))
        self.assertEqual(ef.pick_target(rows, CID, chosen_id=2)["target_id"], 3)

    def test_deleted_templates_other_customers_skipped(self):
        rows = [self.est(1, ef.ACCEPTED_STATUS, deleted_at="2026-11-02"),
                self.est(2, ef.ACCEPTED_STATUS, is_template=True),
                self.est(3, ef.ACCEPTED_STATUS, cid="101"),          # digit string id
                self.est(4, ef.ACCEPTED_STATUS, cid=None)]
        out = ef.pick_target(rows, CID)
        self.assertEqual(out["target_id"], 3)
        self.assertEqual(ef.pick_target([], CID)["state"], "none")
        self.assertEqual(ef.pick_target(rows[:2], CID)["state"], "none")


class TestMatching(unittest.TestCase):
    def plan(self, products, est=None, choices=None):
        return ef.build_plan(est or bath_estimate(), products, choices)

    def test_exact_by_item_id_and_room_narrowing(self):
        p = self.plan([product("a", "Faucet", room="Hall Bath"),
                       product("b", "Faucet", room="Kitchen", model="KF-2"),
                       product("c", "Shower Valve")])
        got = {m["product"]["ref"]: (m["title"], m["item_id"]) for m in p["matched"]}
        self.assertEqual(got, {"a": ("Faucet - Bathroom", 8880612),
                               "b": ("Faucet - Kitchen", 8880607),
                               "c": ("Tub/Shower Fixtures and Valve", 8880618)})
        self.assertEqual(p["ambiguous"], [])

    def test_no_room_hint_is_ambiguous(self):
        p = self.plan([product("a", "Faucet", room="Upstairs")])
        self.assertEqual(p["matched"], [])
        self.assertEqual([c["key"] for c in p["ambiguous"][0]["candidates"]], ["1.1", "1.2"])

    def test_single_candidate_other_room_asks(self):
        est = bath_estimate()
        del est["line_items"][1]["line_components"][2]          # no kitchen faucet line
        p = self.plan([product("a", "Faucet", room="Kitchen")], est)
        self.assertEqual(p["matched"], [])
        self.assertIn("another room", p["ambiguous"][0]["reason"])

    def test_none_is_not_on_estimate_never_added(self):
        p = self.plan([product("t", "Toilet"), product("x", None), product("y", "Spaceship")])
        self.assertEqual([n["product"]["ref"] for n in p["not_on_estimate"]], ["t", "x", "y"])
        self.assertEqual(p["matched"], [])
        self.assertIn("type couldn't be identified", p["not_on_estimate"][1]["reason"])

    def test_keyword_fallback_skips_mapped_lines(self):
        est = bath_estimate()
        est["line_items"][1]["line_components"].append(comp("Toilet - Comfort Height", 7100001))
        p = self.plan([product("t", "Toilet"), product("u", "Tub")], est)
        self.assertEqual(p["matched"][0]["title"], "Toilet - Comfort Height")
        # "Tub" never lands on the mapped "Tub/Shower Fixtures and Valve" line.
        self.assertEqual(p["not_on_estimate"][0]["product"]["ref"], "u")

    def test_final_price_adjustment_never_matches(self):
        est = bath_estimate()
        p = self.plan([product("x", "Appliance")], est)
        self.assertEqual(p["not_on_estimate"][0]["product"]["ref"], "x")

    def test_two_products_one_line_both_ambiguous_then_choice(self):
        prods = [product("a", "Shower Valve", model="V-1"), product("b", "Showerhead", model="S-2")]
        p = self.plan(prods)
        self.assertEqual(p["matched"], [])
        self.assertEqual([a["product"]["ref"] for a in p["ambiguous"]], ["a", "b"])
        p2 = self.plan(prods, choices={"a": "1.0", "b": "skip"})
        self.assertEqual([m["product"]["ref"] for m in p2["matched"]], ["a"])
        self.assertTrue(p2["matched"][0]["chosen"])
        self.assertEqual(p2["skipped"][0]["product"]["ref"], "b")
        with self.assertRaises(ValueError):
            self.plan(prods, choices={"a": "1.0", "b": "1.0"})
        with self.assertRaises(ValueError):
            self.plan(prods, choices={"a": "0.0"})                    # not a candidate
        with self.assertRaises(ValueError):
            self.plan([product("c", "Faucet", room="Kitchen")], choices={"c": "1.2"})  # not ambiguous

    def test_blank_template_is_replaced(self):
        p = self.plan([product("c", "Shower Valve", brand="Testbrand", model="TV-9",
                               finish=None)])
        m = p["matched"][0]
        self.assertEqual(m["old_description"], "Brand-\nColor-\nHandles-")
        self.assertEqual(m["new_description"], "Brand- Testbrand\nModel- TV-9\nColor- Not listed")
        self.assertEqual(m["flags"], [])
        p = self.plan([product("a", "Faucet", room="Bath")])
        self.assertEqual(p["matched"][0]["new_description"],
                         "Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel")

    def test_mikes_text_kept_and_flagged(self):
        est = bath_estimate()
        est["line_items"][1]["line_components"][0]["description"] = "Customer wants matte black"
        m = self.plan([product("c", "Shower Valve")], est)["matched"][0]
        self.assertEqual(m["new_description"], "Customer wants matte black\n\n"
                         "Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel")
        self.assertIn("kept_text", m["flags"])

    def test_already_filled_and_our_old_block(self):
        est = bath_estimate()
        c = est["line_items"][1]["line_components"][0]
        c["description"], c["unit_cost"] = ("Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel",
                                            "245.10")
        m = self.plan([product("c", "Shower Valve")], est)["matched"][0]
        self.assertFalse(m["changes"])
        self.assertIn("already_filled", m["flags"])
        c["description"] = "Brand- Oldbrand\nModel- OB-1\nColor- Red"     # our earlier fill
        m = self.plan([product("c", "Shower Valve")], est)["matched"][0]
        self.assertEqual(m["new_description"],
                         "Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel")
        self.assertNotIn("kept_text", m["flags"])

    def test_quantity_mismatch_flag_only(self):
        m = self.plan([product("c", "Shower Valve", qty=2)])["matched"][0]
        self.assertIn("quantity_differs", m["flags"])
        self.assertEqual((m["line_quantity"], m["product_quantity"]), (1, 2))

    def test_no_price_leaves_cost(self):
        m = self.plan([product("c", "Shower Valve", price=None)])["matched"][0]
        self.assertIn("no_price", m["flags"])
        self.assertFalse(m["cost_changes"])
        self.assertEqual(m["new_unit_cost"], m["old_unit_cost"])
        self.assertTrue(m["description_changes"])

    def test_cost_change(self):
        m = self.plan([product("c", "Shower Valve", price="412.5")])["matched"][0]
        self.assertEqual((m["old_unit_cost"], m["new_unit_cost"]), ("300.00", "412.50"))
        self.assertTrue(m["cost_changes"])


class TestPutBody(unittest.TestCase):
    def test_body_is_the_get_with_only_planned_changes(self):
        est = bath_estimate()
        before = copy.deepcopy(est)
        plan = ef.build_plan(est, [product("c", "Shower Valve", price="412.50"),
                                   product("a", "Faucet", room="Hall Bath", price=None)])
        body = ef.build_put_body(est, plan)
        self.assertEqual(est, before)                         # the GET itself is not modified

        expected = {k: before[k] for k in ef.TOP_KEYS}
        expected["due_date"] = 1767225600                     # GET string -> int epoch
        expected["line_items"] = []
        for ln in before["line_items"]:
            out = {k: ln[k] for k in ef.LINE_KEYS}
            out["line_components"] = [{"id": c["item_id"], **{k: c[k] for k in ef.COMPONENT_KEYS}}
                                      for c in ln["line_components"]]
            expected["line_items"].append(out)
        valve = expected["line_items"][1]["line_components"][0]
        valve["description"] = "Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel"
        valve["unit_cost"] = 412.5
        faucet = expected["line_items"][1]["line_components"][1]
        faucet["description"] = "Brand- Testbrand\nModel- TB-100\nColor- Brushed Nickel"
        self.assertEqual(body, expected)
        self.assertIsInstance(body["due_date"], int)
        for k in ("commission_recipient_id", "commission_type", "commission_percent"):
            self.assertIn(k, body)
            self.assertIsNone(body[k])
        for k in ("total", "subtotal", "cost_total", "estimate_accept_at", "updated_at", "id"):
            self.assertNotIn(k, body)
        # Customer price, quantity, title, item id, price method: untouched everywhere.
        for b_ln, e_ln in zip(body["line_items"], before["line_items"]):
            for b, e in zip(b_ln["line_components"], e_ln["line_components"]):
                for k in ("unit_price", "quantity", "title", "item_id", "price_update_method"):
                    self.assertEqual(b[k], e[k])

    def test_commission_values_are_kept(self):
        est = bath_estimate(commission_recipient_id=261000, commission_type="percent",
                            commission_percent="5.00")
        body = ef.build_put_body(est)
        self.assertEqual((body["commission_recipient_id"], body["commission_type"],
                          body["commission_percent"]), (261000, "percent", "5.00"))

    def test_due_date_string_from_get_becomes_epoch(self):
        # Verified on AITEST 2026-11-22: GET '2026-12-22 14:00:00' <-> PUT 1797948000 (UTC).
        self.assertEqual(ef.build_put_body(bath_estimate(due_date="2026-12-22 14:00:00"))["due_date"],
                         1797948000)
        self.assertEqual(ef.build_put_body(bath_estimate(due_date="2026-12-22"))["due_date"],
                         1797897600)
        self.assertEqual(ef.build_put_body(bath_estimate(due_date=" 1797948000 "))["due_date"],
                         1797948000)
        for empty in (None, "", "  "):
            with self.subTest(empty=empty):
                self.assertNotIn("due_date", ef.build_put_body(bath_estimate(due_date=empty)))

    def test_unreadable_due_date_or_item_refused(self):
        for bad in ("12/22/2026", "2026-12-22T14:00:00Z", "soon", True, "2026-13-01"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ef.build_put_body(bath_estimate(due_date=bad))
        self.assertEqual(ef.build_put_body(bath_estimate(due_date=1767225600))["due_date"],
                         1767225600)
        est = bath_estimate()
        est["line_items"][0]["line_components"][0]["item_id"] = None
        with self.assertRaises(ValueError):
            ef.build_put_body(est)
        with self.assertRaises(ValueError):
            ef.build_put_body(bath_estimate(tax_rate=None))

    def test_plan_must_fit_the_estimate(self):
        est = bath_estimate()
        plan = ef.build_plan(est, [product("c", "Shower Valve")])
        est["line_items"][1]["line_components"][0]["description"] = "edited meanwhile"
        with self.assertRaises(ValueError):
            ef.build_put_body(est, plan)


class TestCheck(unittest.TestCase):
    def test_unchanged_and_every_kind_of_change(self):
        before = bath_estimate()
        self.assertEqual(ef.check_unchanged(before, copy.deepcopy(before)), [])
        same_numbers = copy.deepcopy(before)
        same_numbers["total"] = 18500
        same_numbers["line_items"][0]["line_components"][0]["unit_price"] = 3000
        self.assertEqual(ef.check_unchanged(before, same_numbers), [])
        cases = {
            "total": lambda e: e.update(total="18000.00"),
            "subtotal": lambda e: e.update(subtotal="1.00"),
            "status": lambda e: e.update(status_id=ef.SENT_STATUS),
            "accept": lambda e: e.update(estimate_accept_at=None),
            "lines": lambda e: e["line_items"].pop(),
            "price": lambda e: e["line_items"][1]["line_components"][1].update(unit_price="640.00"),
            "qty": lambda e: e["line_items"][1]["line_components"][1].update(quantity=2),
            "count": lambda e: e["line_items"][0]["line_components"].pop(),
        }
        for name, change in cases.items():
            after = copy.deepcopy(before)
            change(after)
            with self.subTest(name=name):
                self.assertNotEqual(ef.check_unchanged(before, after), [])
        self.assertNotEqual(ef.check_unchanged(before, None), [])

    def test_bodies_match_numbers_as_numbers(self):
        a = {"x": "100.00", "l": [{"q": 1}]}
        self.assertTrue(ef.bodies_match(a, {"x": 100, "l": [{"q": "1"}]}))
        self.assertFalse(ef.bodies_match(a, {"x": "100.01", "l": [{"q": 1}]}))

    def test_unwrap_and_pages(self):
        self.assertEqual(ef.unwrap({"error": False, "response": {"id": 5}}), {"id": 5})
        self.assertIsNone(ef.unwrap({"error": True, "response": {"id": 5}}))
        self.assertEqual(ef.page_items({"error": False, "response": [{"id": 1}, 7]}), [{"id": 1}])
        self.assertIsNone(ef.page_items({"error": False, "response": {"id": 1}}))


class TestVerifyWrite(unittest.TestCase):
    """F-122 / F-125: the one strict check after every write."""

    def setUp(self):
        self.before = bath_estimate()
        self.body = ef.build_put_body(self.before)

    def after(self):
        return copy.deepcopy(self.before)

    def test_identical_is_verified(self):
        self.assertEqual(ef.verify_write(self.before, self.body, self.after()), [])

    def test_numbers_as_numbers_and_text_whitespace(self):
        a = self.after()
        c = a["line_items"][0]["line_components"][0]
        c["unit_cost"] = float(c["unit_cost"]) if c.get("unit_cost") not in (None, "") else c.get("unit_cost")
        c["description"] = (c.get("description") or "").replace("\n", "\r\n") + "  "
        self.assertEqual(ef.verify_write(self.before, self.body, a), [])

    def test_every_protected_and_line_field(self):
        cases = {
            "Total": lambda a: a.update(total="1.00"),
            "Subtotal": lambda a: a.update(subtotal="2.00"),
            "Status": lambda a: a.update(status_id=ef.DRAFT_STATUS),
            "Accepted date": lambda a: a.update(estimate_accept_at=None),
            "Line count": lambda a: a["line_items"].pop(),
            "item count": lambda a: a["line_items"][0]["line_components"].pop(),
            "price changed": lambda a: a["line_items"][1]["line_components"][1].update(unit_price="1"),
            "quantity changed": lambda a: a["line_items"][1]["line_components"][1].update(quantity="9"),
            "line text": lambda a: a["line_items"][1]["line_components"][1].update(description="X"),
            "my price": lambda a: a["line_items"][1]["line_components"][1].update(unit_cost="99999.00"),
        }
        for word, change in cases.items():
            a = self.after()
            change(a)
            diffs = ef.verify_write(self.before, self.body, a)
            self.assertTrue(any(word in d for d in diffs), (word, diffs))

    def test_body_decides_text_and_cost(self):
        body = copy.deepcopy(self.body)
        body["line_items"][1]["line_components"][1]["description"] = "Brand- A"
        self.assertTrue(ef.verify_write(self.before, body, self.after()))   # not what was sent

    def test_unreadable(self):
        self.assertTrue(ef.verify_write(self.before, self.body, None))



class TestRound3Checks(unittest.TestCase):
    """F-129: group fields are protected; F-125: restore_diffs = the whole saved copy."""

    def setUp(self):
        self.saved = bath_estimate()

    def after(self):
        return copy.deepcopy(self.saved)

    def test_group_fields_are_protected(self):
        for key, value, word in (("line_quantity", 9, "group quantity"),
                                 ("line_title", "Renamed", "group title"),
                                 ("line_type", "other", "group type"),
                                 ("group_number", 77, "group number"),
                                 ("line_visibility", "nobody", "visibility"),
                                 ("line_price_visibility", "nobody", "price visibility")):
            with self.subTest(key=key):
                a = self.after()
                a["line_items"][0][key] = value
                d = ef.check_unchanged(self.saved, a)
                self.assertTrue(any(word in x for x in d), d)
                self.assertTrue(ef.verify_write(self.saved, ef.build_put_body(self.saved), a))

    def test_group_fields_numbers_and_blanks_compare_loosely(self):
        a = self.after()
        line = a["line_items"][0]
        line["line_quantity"] = str(line.get("line_quantity"))
        if self.saved["line_items"][0].get("line_title") is None:
            line["line_title"] = ""
        self.assertEqual(ef.check_unchanged(self.saved, a), [])

    def test_restore_diffs_identical(self):
        self.assertEqual(ef.restore_diffs(self.saved, self.after()), [])

    def test_restore_diffs_names_other_saved_fields(self):
        a = self.after()
        a["notes"] = "WRONG CUSTOMER SCOPE"
        d = ef.restore_diffs(self.saved, a)
        self.assertTrue(any(x.startswith("notes") for x in d), d)

    def test_restore_diffs_other_component_field(self):
        a = self.after()
        a["line_items"][0]["line_components"][0]["sku"] = "OTHER-SKU"
        self.assertTrue(ef.restore_diffs(self.saved, a))

    def test_restore_diffs_unreadable(self):
        self.assertTrue(ef.restore_diffs(self.saved, None))


class TestRound4Checks(unittest.TestCase):
    """F-133: what each item IS (item_id, title, pricing method, sku, taxable, type) is checked
    by check_unchanged -> verify_write -> restore_diffs; the regenerated row id is not."""

    def setUp(self):
        self.saved = bath_estimate()

    def test_component_identity_is_protected(self):
        body = ef.build_put_body(self.saved)
        for key, value, word in (("item_id", 999999, "pricebook item"),
                                 ("title", "WRONG PRODUCT", "title"),
                                 ("price_update_method", "automatic_markup", "pricing method"),
                                 ("sku", "X-1", "SKU"), ("taxable", True, "taxable"),
                                 ("type", "service", "item type")):
            with self.subTest(key=key):
                a = copy.deepcopy(self.saved)
                a["line_items"][0]["line_components"][0][key] = value
                for d in (ef.check_unchanged(self.saved, a), ef.verify_write(self.saved, body, a),
                          ef.restore_diffs(self.saved, a)):
                    self.assertTrue(any(word in x for x in d), d)

    def test_new_row_ids_and_blank_sku_are_not_differences(self):
        a = copy.deepcopy(self.saved)
        for ln in a["line_items"]:
            for c in ln["line_components"]:
                c["id"] = 123456789          # FieldPulse makes new row ids on a PUT
                if c.get("sku") is None:
                    c["sku"] = ""
        self.assertEqual(ef.check_unchanged(self.saved, a), [])


if __name__ == "__main__":
    unittest.main()
