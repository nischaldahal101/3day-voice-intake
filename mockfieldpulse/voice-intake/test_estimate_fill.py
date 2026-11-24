"""Stage E6: estimate_fill.py (pure): picking the target estimate, matching vendor products
to template lines, the plan, the full-body PUT and the after-write check. All data is MADE
UP (pricebook item ids and template line titles are the ones in docs/FIELDPULSE_API.md).

Run: /tmp/vi-cartmode/bin/python -m unittest test_estimate_fill
"""

import copy
import json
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

    def test_no_line_or_no_type_is_pickable_never_added(self):
        # E6b: no type / no line of that type -> "Which line?" with no suggestion (any line
        # may be picked, default Skip); nothing is ever added.
        p = self.plan([product("t", "Toilet"), product("x", None), product("y", "Spaceship")])
        self.assertEqual([a["product"]["ref"] for a in p["ambiguous"]], ["t", "x", "y"])
        self.assertEqual([a["candidates"] for a in p["ambiguous"]], [[], [], []])
        self.assertEqual((p["matched"], p["not_on_estimate"]), ([], []))
        self.assertIn("type couldn't be identified", p["ambiguous"][1]["reason"])
        self.assertIn("No Toilet line", p["ambiguous"][0]["reason"])
        # An estimate with no fillable line at all: still never added.
        est = bath_estimate()
        est["line_items"] = [est["line_items"][2]]                 # only the adjustment
        p = self.plan([product("x", None)], est)
        self.assertEqual([n["product"]["ref"] for n in p["not_on_estimate"]], ["x"])
        self.assertEqual(p["lines"], [])

    def test_keyword_fallback_skips_mapped_lines(self):
        est = bath_estimate()
        est["line_items"][1]["line_components"].append(comp("Toilet - Comfort Height", 7100001))
        p = self.plan([product("t", "Toilet"), product("u", "Tub")], est)
        self.assertEqual(p["matched"][0]["title"], "Toilet - Comfort Height")
        # "Tub" never lands on the mapped "Tub/Shower Fixtures and Valve" line by itself.
        self.assertEqual(p["ambiguous"][0]["product"]["ref"], "u")
        self.assertEqual(p["ambiguous"][0]["candidates"], [])

    def test_final_price_adjustment_never_matches(self):
        est = bath_estimate()
        p = self.plan([product("x", "Appliance")], est)
        self.assertEqual(p["ambiguous"][0]["product"]["ref"], "x")
        self.assertNotIn("2.0", [c["key"] for c in p["lines"]])
        self.assertEqual(len(p["lines"]), 7)
        with self.assertRaises(ValueError):
            self.plan([product("x", "Appliance")], est, choices={"x": "2.0"})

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
            self.plan(prods, choices={"a": "2.0"})                    # the adjustment line
        with self.assertRaises(ValueError):
            self.plan(prods, choices={"a": "9.9"})                    # no such line
        p3 = self.plan(prods, choices={"a": "0.0", "b": "1.0"})       # E6b: ANY fillable line
        self.assertEqual({m["product"]["ref"]: m["title"] for m in p3["matched"]},
                         {"a": "Onyx/Swan Shower w/base", "b": "Tub/Shower Fixtures and Valve"})
        # E6b: a matched product takes a pick too (same line = confirmed; "x" no such product).
        same = self.plan([product("c", "Faucet", room="Kitchen")], choices={"c": "1.2"})
        self.assertTrue(same["matched"][0]["chosen"])
        with self.assertRaises(ValueError):
            self.plan([product("c", "Faucet", room="Kitchen")], choices={"x": "1.2"})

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


class TestFewerPicks(unittest.TestCase):
    """E6b (2026-11-23): every line pickable, the AI guess shown, per-user line memory."""

    def delta_kallista(self, kallista_type):
        return [product("item0", "Faucet", room="Master Bath", brand="Delta", model="3545-DST",
                        finish="Chrome", price="210.00"),
                product("item1", kallista_type, room="Master Bath", brand="Kallista",
                        model="P24483-CR", finish="Polished Chrome", price="380.00")]

    def test_both_called_faucet_kallista_pickable_onto_valve_line(self):
        prods = self.delta_kallista("Faucet")
        p = ef.build_plan(bath_estimate(), prods)
        self.assertEqual([a["product"]["ref"] for a in p["ambiguous"]], ["item0", "item1"])
        for a in p["ambiguous"]:
            self.assertEqual([c["title"] for c in a["candidates"]], ["Faucet - Bathroom"])
            self.assertEqual(a["product"]["item_type"], "Faucet")
        keys = {c["title"]: c["key"] for c in p["lines"]}
        p2 = ef.build_plan(bath_estimate(), prods,
                           {"item0": keys["Faucet - Bathroom"],
                            "item1": keys["Tub/Shower Fixtures and Valve"]})
        got = {m["product"]["ref"]: m["title"] for m in p2["matched"]}
        self.assertEqual(got, {"item0": "Faucet - Bathroom",
                               "item1": "Tub/Shower Fixtures and Valve"})
        self.assertEqual(ef.picks_to_remember(p2), {"delta|3545 dst": 8880612,
                                                    "kallista|p24483 cr": 8880618})

    def test_kallista_not_identified_delta_matched_zero_picks(self):
        p = ef.build_plan(bath_estimate(), self.delta_kallista(None))
        self.assertEqual([(m["product"]["ref"], m["title"]) for m in p["matched"]],
                         [("item0", "Faucet - Bathroom")])
        a = p["ambiguous"][0]
        self.assertEqual((a["product"]["ref"], a["candidates"]), ("item1", []))
        self.assertIsNone(a["product"]["item_type"])
        keys = {c["title"]: c["key"] for c in p["lines"]}
        p2 = ef.build_plan(bath_estimate(), self.delta_kallista(None),
                           {"item1": keys["Tub/Shower Fixtures and Valve"]})
        self.assertEqual(len(p2["matched"]), 2)
        with self.assertRaises(ValueError):            # the faucet line is Delta's
            ef.build_plan(bath_estimate(), self.delta_kallista(None),
                          {"item1": keys["Faucet - Bathroom"]})

    def test_remembered_line_beats_the_ai_type(self):
        mem = {ef.memory_key("Kallista", "P24483-CR"): 8880618}
        p = ef.build_plan(bath_estimate(), self.delta_kallista("Faucet"), remembered=mem)
        got = {m["product"]["ref"]: (m["title"], m["flags"][:1]) for m in p["matched"]}
        self.assertEqual(got, {"item0": ("Faucet - Bathroom", []),
                               "item1": ("Tub/Shower Fixtures and Valve", ["remembered"])})
        self.assertEqual(p["ambiguous"], [])
        self.assertEqual(p["memory"], mem)
        self.assertEqual(ef.picks_to_remember(p), {})           # not a user pick
        # Not on this estimate -> the type decides as before; memory for others is dropped.
        est = bath_estimate()
        del est["line_items"][1]["line_components"][0]
        p = ef.build_plan(est, self.delta_kallista("Faucet"),
                          remembered={**mem, "other|x 1": 8880603})
        self.assertEqual(p["memory"], mem)
        self.assertEqual([a["product"]["ref"] for a in p["ambiguous"]], ["item0", "item1"])

    def test_remembered_room_narrowing(self):
        mem = {ef.memory_key("Testbrand", "TB-100"): 8880612}
        est = bath_estimate()
        comps = est["line_items"][1]["line_components"]
        comps.append(comp("Faucet - Bathroom", 8880612, ""))
        comps[-1]["title"] = "Faucet - Kitchen island"          # same item id, kitchen title
        p = ef.build_plan(est, [product("a", None, room="Kitchen")], remembered=mem)
        self.assertEqual(p["matched"][0]["title"], "Faucet - Kitchen island")
        self.assertIn("remembered", p["matched"][0]["flags"])
        p = ef.build_plan(est, [product("a", None, room="Upstairs")], remembered=mem)
        self.assertEqual(len(p["ambiguous"][0]["candidates"]), 2)
        self.assertIn("last time", p["ambiguous"][0]["reason"])

    def test_matched_row_can_move_skip_and_free_its_line(self):
        prods = [product("a", "Faucet", room="Bath", brand="Delta", model="3545-DST"),
                 product("b", "Shower Valve", brand="Kallista", model="P24483-CR")]
        p = ef.build_plan(bath_estimate(), prods)
        keys = {m["product"]["ref"]: m["key"] for m in p["matched"]}
        self.assertEqual(keys, {"a": "1.1", "b": "1.0"})
        # Swap them: each move frees the line the other takes.
        sw = ef.build_plan(bath_estimate(), prods, {"a": "1.0", "b": "1.1"})
        self.assertEqual({m["product"]["ref"]: m["title"] for m in sw["matched"]},
                         {"a": "Tub/Shower Fixtures and Valve", "b": "Faucet - Bathroom"})
        self.assertTrue(all(m["chosen"] for m in sw["matched"]))
        self.assertEqual(ef.picks_to_remember(sw), {"delta|3545 dst": 8880618,
                                                    "kallista|p24483 cr": 8880612})
        # Move onto a line another (unmoved) product keeps -> refused.
        with self.assertRaises(ValueError):
            ef.build_plan(bath_estimate(), prods, {"a": "1.0"})
        # Move onto a free line; skip; the adjustment / unknown keys refused.
        mv = ef.build_plan(bath_estimate(), prods, {"a": "0.1"})
        self.assertEqual({m["product"]["ref"]: m["title"] for m in mv["matched"]},
                         {"a": "Niche", "b": "Tub/Shower Fixtures and Valve"})
        sk = ef.build_plan(bath_estimate(), prods, {"b": "skip"})
        self.assertEqual([x["product"]["ref"] for x in sk["skipped"]], ["b"])
        self.assertEqual(ef.picks_to_remember(sk), {})
        for bad in ("2.0", "9.9", 5):
            with self.assertRaises(ValueError):
                ef.build_plan(bath_estimate(), prods, {"a": bad})
        # A remembered match moved by the user loses the "remembered" flag.
        mem = {ef.memory_key("Delta", "3545-DST"): 8880612}
        r = ef.build_plan(bath_estimate(), prods, {"a": "0.1"}, remembered=mem)
        m = next(x for x in r["matched"] if x["product"]["ref"] == "a")
        self.assertNotIn("remembered", m["flags"])

    def test_memory_key_and_bad_memory(self):
        self.assertEqual(ef.memory_key(" Delta ", "3545-DST"), "delta|3545 dst")
        self.assertEqual(ef.memory_key(None, "3545 dst"), "|3545 dst")
        self.assertIsNone(ef.memory_key("Delta", None))
        self.assertIsNone(ef.memory_key("Delta", " - "))
        bad = {ef.memory_key("Testbrand", "TB-100"): ef.FINAL_ADJUSTMENT_ITEM_ID}
        p = ef.build_plan(bath_estimate(), [product("a", "Faucet", room="Bath")], remembered=bad)
        self.assertEqual(p["memory"], {})
        self.assertEqual(p["matched"][0]["flags"], [])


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
        a = {"tax_rate": "7.00", "line_items": [{"line_components": [{"quantity": 1}]}]}
        self.assertTrue(ef.bodies_match(
            a, {"tax_rate": 7, "line_items": [{"line_components": [{"quantity": "1"}]}]}))
        self.assertFalse(ef.bodies_match(
            a, {"tax_rate": "7.01", "line_items": [{"line_components": [{"quantity": 1}]}]}))

    def test_f136_text_fields_compare_as_exact_text(self):
        # F-136: numeric-looking TEXT is text; only number fields are numbers.
        self.assertFalse(ef.bodies_match({"reference": "123"}, {"reference": "00123"}))
        self.assertFalse(ef.bodies_match("123", "00123", "reference"))
        self.assertFalse(ef.bodies_match("1.50", "1.5", "notes"))
        self.assertTrue(ef.bodies_match(" 123\r\n", "123", "reference"))   # outer spaces only
        self.assertTrue(ef.bodies_match(None, "", "notes"))
        self.assertTrue(ef.bodies_match(123, "123", "sku"))      # same text, other JSON type
        # Money / quantity / ids keep FieldPulse's number formatting tolerance.
        for key, a, b in (("unit_cost", "250.00", 250), ("unit_price", "1800", 1800.0),
                          ("quantity", "1", 1), ("item_id", "8880612", 8880612),
                          ("tax_rate", "7.00", 7), ("due_date", "1767225600", 1767225600),
                          ("total", "18500.00", 18500)):
            with self.subTest(key=key):
                self.assertTrue(ef.bodies_match(a, b, key))
        self.assertFalse(ef.bodies_match("250.00", "250.01", "unit_cost"))
        # Flags: 1 == true, "false" == false.
        self.assertTrue(ef.bodies_match(True, 1, "taxable"))
        self.assertTrue(ef.bodies_match("false", False, "is_hidden"))
        self.assertFalse(ef.bodies_match(True, False, "is_optional"))

    def test_f136_check_unchanged_sku_title_leading_zeros(self):
        before = bath_estimate()
        before["line_items"][0]["line_components"][1]["sku"] = "123"
        after = copy.deepcopy(before)
        after["line_items"][0]["line_components"][1]["sku"] = "00123"
        self.assertTrue(any("SKU" in d for d in ef.check_unchanged(before, after)))
        after = copy.deepcopy(before)
        after["line_items"][0]["line_components"][1]["unit_price"] = 200   # "200.00" echo
        after["line_items"][0]["line_components"][1]["unit_cost"] = 100.0
        self.assertEqual(ef.check_unchanged(before, after), [])

    def test_f136_restore_diffs_reference_and_description(self):
        saved = bath_estimate(reference="123")
        saved["line_items"][0]["line_components"][1]["description"] = "123"
        after = copy.deepcopy(saved)
        after["reference"] = "00123"
        self.assertTrue(any(d.startswith("reference") for d in ef.restore_diffs(saved, after)))
        after = copy.deepcopy(saved)
        after["line_items"][0]["line_components"][1]["description"] = "00123"
        self.assertNotEqual(ef.restore_diffs(saved, after), [])
        after = copy.deepcopy(saved)
        after["tax_rate"] = 7                                 # number echo, not a difference
        after["line_items"][0]["line_components"][1]["unit_cost"] = 100
        self.assertEqual(ef.restore_diffs(saved, after), [])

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


class TestR6ContentChanges(unittest.TestCase):
    """R6: "did anyone change the content" (updated_at and fields outside the PUT body
    ignored), in plain words."""

    def setUp(self):
        self.est = bath_estimate(status_id=ef.SENT_STATUS)
        self.written = ef.written_content(self.est)

    def changes(self, **edit):
        cur = copy.deepcopy(self.est)
        cur.update(edit)
        return cur, ef.content_changes(self.written, cur)

    def comp_of(self, est, title):
        return next(c for ln in est["line_items"] for c in ln["line_components"]
                    if c["title"] == title)

    def test_written_is_json_safe_and_has_the_checked_fields(self):
        self.assertEqual(json.loads(json.dumps(self.written)), self.written)
        self.assertEqual(self.written["status_id"], ef.SENT_STATUS)
        self.assertEqual(self.written["total"], "18500.00")
        self.assertIsNone(ef.written_content({"line_items": []}))       # no tax rate
        self.assertIsNone(ef.written_content(None))

    def test_sync_bump_and_fields_outside_the_body_are_not_changes(self):
        cur, ch = self.changes(updated_at="2026-11-23 18:00:00", qbo_sync_token="7",
                               cost_total="9999.00", contract_id=1, created_at="x")
        self.assertEqual(ch, [])
        for ln in cur["line_items"]:                 # regenerated row ids don't count
            for i, c in enumerate(ln["line_components"]):
                c["id"] = 5550000 + i
        self.assertEqual(ef.content_changes(self.written, cur), [])
        # Same values in other spellings (FieldPulse echo): not a change either.
        cur["tax_rate"] = 7
        self.comp_of(cur, "Niche")["unit_cost"] = 100
        self.assertEqual(ef.content_changes(self.written, cur), [])

    def test_status_change_named_plainly(self):
        _cur, ch = self.changes(status_id=ef.ACCEPTED_STATUS)
        self.assertEqual(ch, ["the status changed (Sent → Accepted)"])

    def test_line_text_cost_price_and_counts(self):
        cur = copy.deepcopy(self.est)
        self.comp_of(cur, "Faucet - Bathroom")["description"] = "Mike's own words"
        self.comp_of(cur, "Niche")["unit_cost"] = "120.00"
        self.comp_of(cur, "Plumbing")["unit_price"] = "1900.00"
        cur["total"] = "18600.00"
        ch = ef.content_changes(self.written, cur)
        self.assertIn("the Faucet - Bathroom line's text changed", ch)
        self.assertIn("the Niche line's my price changed ($100.00 → $120.00)", ch)
        self.assertIn("the Plumbing line's price changed ($1800.00 → $1900.00)", ch)
        self.assertIn("the total changed ($18500.00 → $18600.00)", ch)
        cur = copy.deepcopy(self.est)
        cur["line_items"][1]["line_components"].pop()
        self.assertEqual(ef.content_changes(self.written, cur),
                         ["a line was added to or removed from the Mechanicals / Subcontracts group"])
        cur = copy.deepcopy(self.est)
        cur["line_items"].pop()
        self.assertEqual(ef.content_changes(self.written, cur),
                         ["a group of lines was added or removed (3 → 2 groups)"])

    def test_other_body_fields_and_deleted(self):
        _cur, ch = self.changes(notes="New customer note", due_date="2026-12-31")
        self.assertEqual(ch, ["the due date changed", "the notes changed"])
        self.assertEqual(ef.content_changes(self.written, None), ["the estimate was deleted"])
        self.assertEqual(self.changes(deleted_at="2026-11-23 10:00:00")[1],
                         ["the estimate was deleted"])
        with self.assertRaises(ValueError):
            ef.content_changes({"total": 1}, self.est)

    def test_f136_numeric_looking_text_is_a_change(self):
        est = bath_estimate(status_id=ef.SENT_STATUS, reference="123")
        self.comp_of(est, "Niche")["sku"] = "123"
        self.comp_of(est, "Niche")["description"] = "123"
        written = ef.written_content(est)
        for field, label in (("reference", "the reference changed"),):
            cur = copy.deepcopy(est)
            cur[field] = "00123"
            self.assertEqual(ef.content_changes(written, cur), [label])
        cur = copy.deepcopy(est)
        self.comp_of(cur, "Niche")["sku"] = "00123"
        self.assertEqual(ef.content_changes(written, cur),
                         ["the Niche line's item details changed"])
        cur = copy.deepcopy(est)
        self.comp_of(cur, "Niche")["description"] = "00123"
        self.assertEqual(ef.content_changes(written, cur), ["the Niche line's text changed"])
        # Money in FieldPulse's other spelling is still not a change.
        cur = copy.deepcopy(est)
        self.comp_of(cur, "Niche")["unit_cost"] = 100
        self.comp_of(cur, "Niche")["unit_price"] = "200"
        cur["total"] = 18500
        self.assertEqual(ef.content_changes(written, cur), [])

    def test_changes_text(self):
        self.assertEqual(ef.changes_text(["a"]), "a")
        self.assertEqual(ef.changes_text(["a", "b", "c", "d", "e"]),
                         "a; b; c; and 2 more changes")
        self.assertEqual(ef.changes_text(["a", "b", "c", "d"]), "a; b; c; and 1 more change")


if __name__ == "__main__":
    unittest.main()
