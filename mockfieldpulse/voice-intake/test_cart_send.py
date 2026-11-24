"""Stage E6: a LINKED Ferguson cart FILLS the customer's existing FieldPulse estimate
(fieldpulse_sync.fill_cart_estimate plan / apply / undo, the worker jobs, the /carts/<id>/fill
routes, the write-mode gate). Replaced E4 (new draft estimate + material list). Offline: no
network, no Postgres, no Redis (test_carts' FakeCartDB holds jobs.py's cart / fill / snapshot
/ lease rules in memory; FakeFieldPulse below stands in for fs._fill_http and keeps the
estimates). All data is MADE UP. The real SQL is in test_carts_db.py.

Run: /tmp/vi-cartmode/bin/python -m unittest test_cart_send
"""

import copy
import json
import os
import re
import unittest
from unittest import mock

import test_carts as tc  # noqa: F401  (env scrub, network block, stubs via test_fieldpulse_sync)
from test_estimate_fill import bath_estimate  # noqa: E402
from test_ferguson_cart import cart_html, direct_email  # noqa: E402

import estimate_fill as ef  # noqa: E402
import fieldpulse_sync as fs  # noqa: E402
import ferguson_cart  # noqa: E402

CID = "101"
CID_INT = 101
OTHER_CID = "102"
LIVE = {"FIELDPULSE_WRITE_MODE": "live", "FIELDPULSE_WRITE_BASE_URL": "https://fp.invalid",
        "FIELDPULSE_WRITE_API_KEY": "k-test"}


def estimate(eid, cid, status=ef.ACCEPTED_STATUS, **over):
    return bath_estimate(id=eid, customer_id=cid, status_id=status, **over)


class FakeFieldPulse:
    """GET /estimates?page=N&limit=100, GET /estimates/<id>, PUT /estimates/<id> (full-body
    replace: new line ids, a new updated_at). `after_put` may change the stored estimate
    like FieldPulse could; `put_answer` replaces the PUT's answer."""

    def __init__(self):
        self.estimates, self.calls, self.n = {}, [], 0
        self.after_put = None
        self.put_answer = None
        self.list_error = None

    def add(self, est):
        self.estimates[est["id"]] = copy.deepcopy(est)
        self.totals = getattr(self, "totals", {})
        self.totals[est["id"]] = est.get("total")    # FieldPulse recomputes it on every PUT
        return est["id"]

    def __call__(self, method, path, body, cfg):
        self.calls.append((method, path, copy.deepcopy(body)))
        self.check(method, path, body, cfg)          # the real allowlist runs first
        m = re.fullmatch(r"/estimates\?page=(\d+)&limit=100", path)
        if m:
            if self.list_error:
                return self.list_error
            page = int(m.group(1))
            rows = [{k: v for k, v in e.items() if k != "line_items"}
                    for _, e in sorted(self.estimates.items())]
            return 200, {"error": False, "response": rows[(page - 1) * 100: page * 100]}
        eid = int(path.rsplit("/", 1)[1])
        est = self.estimates.get(eid)
        if est is None:
            return 404, {"error": True, "message": "Not found"}
        if method == "GET":
            return 200, {"error": False, "response": copy.deepcopy(est)}
        if self.put_answer:
            answer, self.put_answer = self.put_answer, None
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.n += 1
        for k, v in body.items():
            if k != "line_items":
                est[k] = v
        lines = []
        for li, ln in enumerate(body["line_items"]):
            comps = [{**{k: v for k, v in c.items() if k != "id"}, "id": 90000 + self.n * 100 + ci}
                     for ci, c in enumerate(ln["line_components"])]
            lines.append({**{k: v for k, v in ln.items() if k != "line_components"},
                          "id": 80000 + self.n * 100 + li, "line_components": comps})
        est["line_items"] = lines
        est["updated_at"] = f"2026-11-22 10:{self.n:02d}:00"
        est["total"] = self.totals.get(eid, est.get("total"))
        if self.after_put:
            self.after_put(est)
        return 200, {"error": False, "response": {"id": eid}}

    def methods(self):
        return [(m, p.split("?")[0]) for m, p, _ in self.calls]

    def puts(self):
        return [b for m, _, b in self.calls if m == "PUT"]


class Base(tc.Base):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, LIVE)
        self.env.start()
        self.addCleanup(self.env.stop)
        p = mock.patch.object(fs, "_STORE", self.db)
        p.start()
        self.addCleanup(p.stop)
        self.fp = FakeFieldPulse()
        self.fp.check = check_only
        p = mock.patch.object(fs, "_fill_http", side_effect=self.fp)
        p.start()
        self.addCleanup(p.stop)
        self.n_carts = 0
        p = mock.patch.object(fs, "_send", side_effect=AssertionError("cart flow used _send"))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("time.sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)
        self.c1 = self.new_cart()

    def new_cart(self, html=None, customer=CID, types=("Faucet", "Faucet")):
        # A different expiry per cart: the same raw bytes would be the SAME cart.
        self.n_carts += 1
        html = html or cart_html(project="Testproject", expires=f"12/{9 + self.n_carts}/2026")
        raw = tc.with_headers(direct_email(html), tc.FERGUSON_AR)
        cart_id = self.inbound(raw)[1]["cart_id"]
        if customer:
            self.link(cart_id, customer)
        if types is not None:
            parsed = self.db.carts[cart_id]["parsed"]
            for it, t in zip(parsed["items"], types):
                it["item_type"] = t
            parsed["item_types"] = {"source": "ai", "at": "2026-11-22T00:00:00+00:00"}
        return cart_id

    def link(self, cart_id, customer):
        self.db.carts[cart_id].update(
            status="linked", fieldpulse_customer_id=customer,
            customer={"id": int(customer), "display_name": "Testproject"},
            customer_match={"match": "auto", "state": "done", "reason": "x", "at": "x"})

    def run_fill(self, action="plan", choices=None, cart_id=None, expect="screen"):
        """expect="screen" = what the page shows right now (what the app sends, F-124)."""
        if expect == "screen":
            expect = self.screen_expect(action, cart_id)
        return fs.fill_cart_estimate(tc.USER_A, cart_id or self.c1, action, choices, expect)

    def screen_expect(self, action, cart_id=None):
        rec = self.cart(cart_id).get("estimate_fill") or {}
        if action == "apply":
            return {"preview_id": rec.get("preview_id"),
                    "estimate_id": (rec.get("estimate") or {}).get("id")}
        if action == "undo":
            a = rec.get("applied") or {}
            return {"estimate_id": a.get("estimate_id"), "snapshot_id": a.get("snapshot_id")}
        return None

    def screen_body(self, action, cart_id=None, **extra):
        """The JSON the app posts for apply / undo (lib/api.js)."""
        return {**(self.screen_expect(action, cart_id) or {}), **extra}

    def cart(self, cart_id=None):
        return self.db.carts[cart_id or self.c1]

    def rec(self, cart_id=None):
        return self.cart(cart_id)["estimate_fill"]

    def post(self, path, user=tc.USER_A, body=None, customers=None):
        with self.as_user(user), \
                mock.patch.object(tc.cp.customer_source, "list_customers",
                                  return_value=customers or []):
            r = self.client.post(path, json=body)
        return r.status_code, r.get_json()

    def detail(self, cart_id=None):
        with self.as_user(tc.USER_A):
            return self.client.get(f"/carts/{cart_id or self.c1}").get_json()

    def stored(self, eid=901):
        return self.fp.estimates[eid]

    def comp(self, eid, title):
        return next(c for ln in self.stored(eid)["line_items"] for c in ln["line_components"]
                    if c["title"] == title)


class _Stop(Exception):
    pass


_REAL_FILL_HTTP = fs._fill_http


def check_only(method, path, body, cfg):
    """The real _fill_http allowlist (it raises _NotDelivered before any HTTP for anything
    else); the HTTP call itself is stopped."""
    import requests
    with mock.patch.object(requests, "get", side_effect=_Stop), \
            mock.patch.object(requests, "put", side_effect=_Stop), \
            mock.patch.object(requests, "post", side_effect=AssertionError("POST")):
        try:
            _REAL_FILL_HTTP(method, path, body, cfg)
        except _Stop:
            pass


class TestPlan(Base):
    def test_plan_is_read_only_and_previews(self):
        self.fp.add(estimate(901, CID_INT))
        self.fp.add(estimate(902, 555))                       # another customer's estimate
        out = self.run_fill("plan")
        self.assertEqual(out["status"], "preview")
        self.assertEqual({m for m, _ in self.fp.methods()}, {"GET"})
        self.assertEqual(self.fp.methods(), [("GET", "/estimates"), ("GET", "/estimates/901")])
        rec = self.rec()
        self.assertEqual(rec["estimate"]["id"], 901)
        self.assertEqual(rec["fingerprint"], "2026-11-21 08:00:00")
        got = {m["product"]["ref"]: m["title"] for m in rec["plan"]["matched"]}
        self.assertEqual(got, {"item0": "Faucet - Bathroom", "item1": "Faucet - Kitchen"})
        k = next(m for m in rec["plan"]["matched"] if m["product"]["ref"] == "item1")
        self.assertIn("quantity_differs", k["flags"])          # 2 @ 46.67 vs line qty 1
        self.assertEqual(k["new_unit_cost"], "46.67")
        self.assertIn("Preview ready", rec["message"])
        d = self.detail()
        self.assertEqual((d["fill"]["state"], d["fill"]["label"]), ("preview", "Preview ready"))
        self.assertTrue(d["fill"]["can_apply"])
        self.assertFalse(d["fill"]["can_undo"])
        with self.as_user(tc.USER_A):
            items = self.client.get("/carts").get_json()["items"]
        self.assertEqual({i["id"]: i["fill_state"] for i in items}[self.c1], "preview")

    def test_target_choice_flow(self):
        self.fp.add(estimate(901, CID_INT, status=ef.DRAFT_STATUS))
        self.fp.add(estimate(903, CID_INT, status=ef.PRESENTED_STATUS, title="Kitchen v2"))
        self.assertEqual(self.run_fill("plan")["status"], "needs_estimate")
        d = self.detail()["fill"]
        self.assertEqual((d["state"], d["can_choose"]), ("attention", True))
        self.assertEqual({c["id"] for c in d["candidates"]}, {901, 903})
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/estimate", body={"estimate_id": 777})[0],
                         400)
        code, out = self.post(f"/carts/{self.c1}/fill/estimate", body={"estimate_id": 903})
        self.assertEqual((code, out["action"]), (202, "plan"))
        self.assertEqual(self.sends[-1][2], "plan")
        self.assertEqual(self.rec()["chosen_estimate_id"], 903)
        self.assertTrue(self.detail()["fill"]["busy"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill")[0], 409)        # still running
        self.assertEqual(self.run_fill("plan")["status"], "preview")
        self.assertEqual(self.rec()["estimate"]["id"], 903)
        self.assertFalse(self.detail()["fill"]["busy"])

    def test_no_estimate_and_list_error(self):
        self.assertEqual(self.run_fill("plan")["status"], "no_estimate")
        self.assertEqual(self.rec()["message"], fs.FILL_NO_ESTIMATE)
        self.fp.list_error = (500, {"error": True, "message": "boom"})
        self.assertEqual(self.run_fill("plan")["status"], "attention")
        self.assertIn("Couldn't read the estimates", self.rec()["error"])

    def test_list_that_ignores_page_is_refused(self):
        for i in range(100):
            self.fp.add(estimate(10000 + i, 555))
        real = self.fp.__call__

        def same_page(method, path, body, cfg):
            return real(method, re.sub(r"page=\d+", "page=1", path), body, cfg)
        self.fp.check = lambda *a: None
        with mock.patch.object(fs, "_fill_http", side_effect=same_page):
            out = self.run_fill("plan")
        self.assertEqual(out["status"], "attention")
        self.assertIn("didn't page as expected", self.rec()["error"])

    def test_pages_until_short_page(self):
        for i in range(150):
            self.fp.add(estimate(10000 + i, 555))
        self.fp.add(estimate(901, CID_INT))
        self.assertEqual(self.run_fill("plan")["status"], "preview")
        self.assertEqual([p for m, p, _ in self.fp.calls if "page=" in p],
                         ["/estimates?page=1&limit=100", "/estimates?page=2&limit=100"])


class TestApply(Base):
    def planned(self, **over):
        self.fp.add(estimate(901, CID_INT, **over))
        self.assertEqual(self.run_fill("plan")["status"], "preview")
        self.fp.calls.clear()

    def test_apply_changes_only_description_and_cost(self):
        self.planned()
        before = copy.deepcopy(self.stored())
        out = self.run_fill("apply")
        self.assertEqual(out["status"], "applied")
        self.assertEqual(self.fp.methods(), [("GET", "/estimates/901"), ("PUT", "/estimates/901"),
                                             ("GET", "/estimates/901")])
        # Snapshot BEFORE the PUT = the exact GET.
        snap = self.db.snapshots[1]
        self.assertEqual(snap["estimate"], before)
        self.assertEqual(snap["reason"], "before_apply")
        body = self.fp.puts()[0]
        self.assertTrue(ef.bodies_match(body, ef.build_put_body(before, self.rec()["plan"])))
        bath = self.comp(901, "Faucet - Bathroom")
        self.assertEqual(bath["description"], "Brand- Testbrand\nModel- TB-100\nColor- White")
        self.assertEqual(bath["unit_cost"], 1409.42)
        self.assertEqual(bath["unit_price"], "320.00")             # customer price untouched
        self.assertEqual(bath["price_update_method"], "automatic_markup")
        after = self.stored()
        self.assertEqual(ef.check_unchanged(before, after), [])
        self.assertEqual(self.rec()["message"], fs.FILL_APPLIED)
        self.assertEqual(self.rec()["applied"]["after_updated_at"], after["updated_at"])
        d = self.detail()["fill"]
        self.assertEqual((d["state"], d["can_undo"], d["can_apply"]), ("applied", True, False))
        self.assertTrue(d["applied"]["as_planned"])
        self.assertIn("total", d["applied"]["checked"])
        self.assertEqual(self.cart()["status"], "linked")           # relink stays possible

    def test_apply_with_due_date_string_as_the_get_gives_it(self):
        self.planned(due_date="2026-12-22 14:00:00")          # AITEST shape, 2026-11-22
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertEqual(self.fp.puts()[0]["due_date"], 1797948000)

    def test_null_due_date_is_omitted(self):
        self.planned(due_date=None)
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertNotIn("due_date", self.fp.puts()[0])

    def test_choices_for_ambiguous_lines(self):
        cart = self.new_cart(types=("Faucet", "Faucet"))
        self.cart(cart)["parsed"]["items"][1]["room"] = "Upstairs"     # no room hint
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan", cart_id=cart)
        plan = self.rec(cart)["plan"]
        self.assertEqual([a["product"]["ref"] for a in plan["ambiguous"]], ["item1"])
        url = f"/carts/{cart}/fill/apply"
        b = lambda ch: self.screen_body("apply", cart, choices=ch)  # noqa: E731
        self.assertEqual(self.post(url, body=b({"item1": "9.9"}))[0], 400)
        self.assertEqual(self.post(url, body=b({"item0": "1.2", "item1": "1.2"}))[0], 400)
        self.assertEqual(self.post(url, body=b({"item9": "1.2"}))[0], 400)       # no such product
        self.assertEqual(self.post(url, body=b({"item1": "1.1"}))[0], 400)  # taken
        code, _ = self.post(url, body=b({"item1": "1.2"}))
        self.assertEqual(code, 202)
        self.assertEqual(self.sends[-1], (tc.USER_A, cart, "apply", {"item1": "1.2"}))
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"}, cart_id=cart)["status"], "applied")
        self.assertEqual(self.comp(901, "Faucet - Kitchen")["description"],
                         "Brand- Otherbrand Co\nModel- OB-200-NODRAIN\nColor- Polished White")

    def test_stale_fingerprint_no_write(self):
        self.planned()
        self.stored()["updated_at"] = "2026-11-21 09:30:00"            # Mike edited it
        self.stored()["line_items"][1]["line_components"][1]["description"] = "Mike typed this"
        out = self.run_fill("apply")
        self.assertEqual(out["status"], "preview")
        self.assertEqual(self.rec()["message"], fs.FILL_STALE)
        self.assertEqual(self.fp.puts(), [])
        self.assertEqual(self.db.snapshots, None)
        self.assertEqual(self.rec()["fingerprint"], "2026-11-21 09:30:00")   # re-planned
        m = next(m for m in self.rec()["plan"]["matched"] if m["title"] == "Faucet - Bathroom")
        self.assertIn("kept_text", m["flags"])

    def test_verify_mismatch_restores_automatically(self):
        self.planned()
        before = copy.deepcopy(self.stored())

        def qbo_sync(est):                   # FieldPulse moves the total after our PUT
            est["total"] = "17290.00"
            self.fp.after_put = None
        self.fp.after_put = qbo_sync
        out = self.run_fill("apply")
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.rec()["message"], fs.FILL_RESTORED)
        puts = self.fp.puts()
        self.assertEqual(len(puts), 2)
        self.assertEqual(puts[1], ef.build_put_body(before))           # the snapshot, put back
        self.assertEqual(self.comp(901, "Faucet - Bathroom")["description"],
                         "brand model color finish notes")
        self.assertIn("Total changed", self.rec()["last"]["diffs"][0])
        self.assertEqual(self.detail()["fill"]["label"], "Needs attention")
        self.assertFalse(self.detail()["fill"]["can_undo"])

    def test_restore_that_fails_says_so(self):
        self.planned()

        def keep_breaking(est):
            est["total"] = "1.00"
        self.fp.after_put = keep_breaking
        self.assertEqual(self.run_fill("apply")["status"], "attention")
        self.assertTrue(self.rec()["message"].startswith(fs.FILL_NOT_RESTORED))
        self.assertIn("Total changed", self.rec()["message"])
        self.assertEqual(len(self.fp.puts()), 2)

    def test_side_change_outside_lines_is_named(self):
        self.planned()

        def commission(est):                 # seen in the docs' write test (field omitted)
            est["commission_recipient_id"] = 261000
        self.fp.after_put = commission
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertIn("FieldPulse also changed: commission_recipient_id", self.rec()["message"])
        self.assertEqual(self.rec()["applied"]["side_changes"], ["commission_recipient_id"])
        self.assertTrue(self.rec()["applied"]["as_planned"])

    def test_put_error_without_change_is_failed(self):
        self.planned()
        self.fp.put_answer = (422, {"error": True, "message": "due_date must be an integer"})
        self.assertEqual(self.run_fill("apply")["status"], "failed")
        self.assertIn("due_date must be an integer", self.rec()["error"])
        self.assertFalse(self.detail()["fill"]["can_undo"])
        self.assertTrue(self.detail()["fill"]["can_apply"])

    def test_not_delivered_keeps_nothing_changed(self):
        self.planned()
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.assertEqual(self.run_fill("apply")["status"], "failed")
        self.assertEqual(len(self.fp.puts()), 1)
        self.assertNotIn(("GET", "/estimates/901"), self.fp.methods()[2:])

    def test_answer_lost_then_read_back(self):
        self.planned()
        self.fp.put_answer = fs._OutcomeUnknown("ReadTimeout: no response")
        self.assertEqual(self.run_fill("apply")["status"], "failed")     # read back: unchanged
        self.assertIn("no answer", self.rec()["error"])

    def test_apply_estimate_moved_to_other_customer(self):
        self.planned()
        self.stored()["customer_id"] = 555
        self.assertEqual(self.run_fill("apply")["status"], "attention")
        self.assertEqual(self.fp.puts(), [])

    def test_nothing_to_apply_route(self):
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/apply")[0], 409)
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo")[0], 409)
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/nope")[0], 404)


class TestUndo(Base):
    def applied(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        self.original = copy.deepcopy(self.stored())
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.fp.calls.clear()

    def test_undo_restores(self):
        self.applied()
        code, out = self.post(f"/carts/{self.c1}/fill/undo", body=self.screen_body("undo"))
        self.assertEqual((code, out["action"]), (202, "undo"))
        out = self.run_fill("undo")
        self.assertEqual(out["status"], "preview")
        self.assertEqual(self.rec()["message"], fs.FILL_UNDONE)
        self.assertEqual(self.fp.puts(), [ef.build_put_body(self.original)])
        self.assertTrue(ef.bodies_match(ef.build_put_body(self.stored()),
                                        ef.build_put_body(self.original)))
        self.assertIsNone(self.rec()["applied"])
        self.assertTrue(self.detail()["fill"]["can_apply"])              # can fill again

    def test_undo_refused_when_edited_since(self):
        self.applied()
        # R6: a CONTENT change (Mike accepted it in FieldPulse), not just an updated_at bump.
        self.stored().update(updated_at="2026-11-22 11:59:00", status_id=ef.SENT_STATUS)
        out = self.run_fill("undo")
        self.assertEqual(self.rec()["error"], fs.FILL_UNDO_EDITED_WHAT.format(
            what="the status changed (Accepted → Sent)"))
        self.assertEqual(self.rec()["applied"]["edited_changes"],
                         ["the status changed (Accepted → Sent)"])
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.fp.puts(), [])
        view = self.detail()["fill"]
        self.assertFalse(view["can_undo"])          # R3: edited since -> never offered again
        self.assertTrue(view["fix_by_hand"])
        self.assertTrue(view["applied"]["saved_lines"])

    def test_undo_mismatch_needs_attention(self):
        self.applied()

        def drift(est):
            est["line_items"][0]["line_components"][0]["description"] = "changed by FieldPulse"
        self.fp.after_put = drift
        self.assertEqual(self.run_fill("undo")["status"], "attention")
        self.assertTrue(self.rec()["message"].startswith(fs.FILL_UNDO_MISMATCH))
        self.assertIn("line text is not what was sent", self.rec()["message"])
        self.assertEqual(self.rec()["applied"]["status"], "undo_unclear")
        self.assertTrue(self.detail()["fill"]["can_undo"])               # retry stays possible

    def test_undo_not_in_dry_run(self):
        self.applied()
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "dry_run"}):
            self.run_fill("undo")
        self.assertIn("write mode is dry_run", self.rec()["error"])
        self.assertEqual(self.fp.puts(), [])


class TestGate(Base):
    def planned(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        self.fp.calls.clear()

    def test_dry_run_records_and_sends_nothing(self):
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "dry_run"}):
            self.planned()
            out = self.run_fill("apply")
        self.assertEqual(out["status"], "dry_run")
        self.assertEqual(self.fp.puts(), [])
        self.assertIsNone(self.db.snapshots)
        req = self.rec()["last"]["request"]
        self.assertEqual((req["method"], req["path"], req["mode"]), ("PUT", "/estimates/901", "dry_run"))
        self.assertEqual(req["body"], ef.build_put_body(self.stored(), self.rec()["plan"]))
        d = self.detail()["fill"]
        self.assertEqual(d["label"], "Preview ready")
        self.assertTrue(d["can_apply"])

    def test_test_customer_only(self):
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "test_customer_only",
                                          "FIELDPULSE_TEST_CUSTOMER_ID": OTHER_CID}):
            self.planned()
            self.run_fill("apply")
            self.assertIn("not the test customer", self.rec()["error"])
            self.assertEqual(self.fp.puts(), [])
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "test_customer_only",
                                          "FIELDPULSE_TEST_CUSTOMER_ID": CID}):
            self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertEqual(len(self.fp.puts()), 1)

    def test_cart_mode_overrides_main_mode(self):
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "test_customer_only",
                                          "FIELDPULSE_TEST_CUSTOMER_ID": OTHER_CID,
                                          "FIELDPULSE_CART_WRITE_MODE": "live"}):
            self.planned()
            self.assertEqual(self.run_fill("apply")["status"], "applied")
            self.assertEqual(self.rec()["mode"], "live")
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "live",
                                          "FIELDPULSE_CART_WRITE_MODE": "dry_run"}):
            self.assertEqual(fs._config(cart=True)["mode"], "dry_run")
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "OFF"}):
            self.assertEqual(self.run_fill("plan")["status"], "off")

    def test_never_reads_read_vars(self):
        import inspect
        src = inspect.getsource(fs)
        self.assertNotIn('environ.get("FIELDPULSE_READ', src)
        env = {k: v for k, v in os.environ.items() if not k.startswith("FIELDPULSE_WRITE_")}
        env.update(FIELDPULSE_READ_BASE_URL="https://read.invalid", FIELDPULSE_READ_API_KEY="r",
                   FIELDPULSE_CART_WRITE_MODE="live")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.run_fill("plan")["status"], "needs_config")
        self.assertEqual(self.fp.calls, [])

    def test_no_post_anywhere_in_the_cart_flow(self):
        self.planned()
        self.run_fill("apply")
        self.run_fill("undo")
        self.assertEqual({m for m, _, _ in self.fp.calls}, {"GET", "PUT"})
        cfg = fs._config(cart=True)
        import requests
        with mock.patch.object(requests, "post", side_effect=AssertionError("POST")), \
                mock.patch.object(requests, "put", side_effect=AssertionError("PUT")), \
                mock.patch.object(requests, "get", side_effect=AssertionError("GET")):
            for method, path, body in (("POST", "/estimates", {}), ("POST", "/material-lists", {}),
                                       ("PUT", "/material-lists/5", {}), ("DELETE", "/estimates/5", None),
                                       ("GET", "/estimates?page=1&limit=100&x=1", None),
                                       ("GET", "/customers/5", None), ("PUT", "/estimates/0", {}),
                                       ("PUT", "/estimates/5", None)):
                with self.subTest(method=method, path=path), self.assertRaises(fs._NotDelivered):
                    _REAL_FILL_HTTP(method, path, body, cfg)
            dry = {**cfg, "mode": "dry_run"}
            with self.assertRaises(fs._NotDelivered):
                _REAL_FILL_HTTP("PUT", "/estimates/5", {}, dry)
        # _send (consultations / vendor lists) can no longer touch an estimate.
        self.assertFalse(fs._VENDOR_PUT_PATH.fullmatch("/estimates/5"))
        self.assertFalse(hasattr(fs, "sync_cart"))
        import carts_panel
        import worker
        for mod in (fs, carts_panel, worker):
            text = open(mod.__file__).read()
            self.assertNotIn("build_estimate_body(", text)
            self.assertNotIn("build_material_list_body(", text)


class TestRoutesAndLinking(Base):
    def test_link_and_auto_match_queue_a_plan(self):
        c2 = self.new_cart(customer=None)
        code, _ = self.post(f"/carts/{c2}/customer", body={"customer_id": CID},
                            customers=[{"id": 101, "display_name": "Testproject"}])
        self.assertEqual(code, 200)
        self.assertEqual(self.sends[-1][1:3], (c2, "plan"))
        self.assertEqual(self.detail(c2)["fill"]["state"], "working")

    def test_send_route_is_check_again(self):
        code, out = self.post(f"/carts/{self.c1}/send")
        self.assertEqual((code, out["action"]), (202, "plan"))
        self.assertEqual(self.sends[-1][2], "plan")

    def test_queue_down(self):
        with mock.patch.object(tc.cp.queue_setup, "enqueue_cart_fill",
                               side_effect=ConnectionError("redis down")):
            self.assertEqual(self.post(f"/carts/{self.c1}/fill")[0], 503)
        self.assertFalse(self.detail()["fill"]["busy"])

    def test_owner_scoped_and_needs_link(self):
        self.assertEqual(self.post(f"/carts/{self.c1}/fill", user=tc.USER_B)[0], 404)
        c2 = self.new_cart(customer=None)
        self.assertEqual(self.post(f"/carts/{c2}/fill")[0], 409)
        self.cart()["ok"] = False
        code, out = self.post(f"/carts/{self.c1}/fill")
        self.assertEqual(code, 409)
        self.assertEqual(out["error"], fs.CART_NOT_READ)

    def test_old_e4_record_stays_readable(self):
        self.cart().update(status="sent", fieldpulse={
            "status": "sent", "message": "Sent: draft estimate and material list are in FieldPulse.",
            "at": "2026-11-13T10:00:00+00:00", "mode": "live", "estimate_id": 23683613,
            "list_id": 1051, "steps": {}})
        d = self.detail()
        self.assertEqual((d["fieldpulse"]["state"], d["fieldpulse"]["estimate_id"]), ("sent", 23683613))
        self.assertNotIn("can_send", d["fieldpulse"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill")[0], 202)    # a sent cart can fill

    def test_worker_crash_is_recorded(self):
        self.fp.add(estimate(901, CID_INT))
        with mock.patch.object(ef, "build_plan", side_effect=RuntimeError("bug")):
            out = self.run_fill("plan")
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.rec()["state"], "attention")
        self.assertEqual(self.db.leases, {})                     # lease released


class FakeAIResponse:
    def __init__(self, text):
        self.content = [type("B", (), {"type": "text", "text": text})()]


class TestItemTypes(Base):
    """The worker's product-type step (carts_panel.ensure_item_types): ONE Claude call per
    cart, only brand/model/finish/url slug sent, result stored and reused; AI trouble ->
    null types + flag, the send still goes ahead. Claude is always mocked."""

    def setUp(self):
        super().setUp()
        import extractor
        self.ex = extractor
        self.calls = []
        parsed = self.cart()["parsed"]                 # this step starts from an untyped cart
        parsed.pop("item_types")
        for it in parsed["items"]:
            it.pop("item_type", None)

    def ai(self, answer):
        """Patch the shared client's one-shot call; answer = JSON text or an Exception."""
        def create(**kw):
            self.calls.append(kw)
            if isinstance(answer, Exception):
                raise answer
            return FakeAIResponse(answer)

        def with_options(**kw):
            assert kw == {"max_retries": 0, "timeout": self.ex._TYPE_TIMEOUT_S}, kw
            return mock.Mock(messages=mock.Mock(create=create))
        return mock.patch.object(self.ex._client, "with_options", with_options)

    def ensure(self, cart_id=None):
        return tc.cp.ensure_item_types(tc.USER_A, cart_id or self.c1)

    GOOD = '{"types": [{"index": 0, "type": "Faucet"}, {"index": 1, "type": "toilet"}]}'

    def test_types_stored_once_and_used_in_titles(self):
        with self.ai(self.GOOD):
            self.assertEqual(self.ensure(), "stored")
            self.assertEqual(self.ensure(), "exists")            # no second call
        self.assertEqual(len(self.calls), 1)
        parsed = self.cart()["parsed"]
        self.assertEqual([it["item_type"] for it in parsed["items"]], ["Faucet", "Toilet"])
        self.assertEqual(parsed["item_types"]["source"], "ai")
        # The plan uses the stored types: the bathroom faucet fills "Faucet - Bathroom".
        self.fp.add(estimate(901, CID_INT))
        out = fs.fill_cart_estimate(tc.USER_A, self.c1, "plan")
        self.assertEqual(out["status"], "preview")
        titles = [m["title"] for m in self.rec()["plan"]["matched"]]
        self.assertIn("Faucet - Bathroom", titles)
        with self.as_user(tc.USER_A):
            d = self.client.get(f"/carts/{self.c1}").get_json()
        self.assertEqual([it["item_type"] for it in d["cart"]["items"]], ["Faucet", "Toilet"])
        self.assertEqual(d["cart"]["item_types"]["source"], "ai")

    def test_only_brand_model_finish_slug_reach_claude(self):
        with self.ai(self.GOOD):
            self.ensure()
        sent = json.loads(self.calls[0]["messages"][0]["content"])
        self.assertEqual(set(sent), {"types", "lines"})
        self.assertEqual(sent["types"], list(ferguson_cart.ITEM_TYPES))
        for ln in sent["lines"]:
            self.assertEqual(set(ln), {"index", "brand", "model", "finish", "url_slug"})
        self.assertEqual(sent["lines"][0], {"index": 0, "brand": "Testbrand", "model": "TB-100",
                                            "finish": "White", "url_slug": "testbrand-tb-100"})
        everything = json.dumps(self.calls[0])
        for secret in ("Testproject", "testproject", "fergusonhome.com", tc.USER_A, "101"):
            self.assertNotIn(secret, everything)

    def test_unknown_or_unsure_type_is_null_and_flagged(self):
        with self.ai('{"types": [{"index": 0, "type": "Spaceship"}, {"index": 1, "type": null}]}'):
            self.ensure()
        parsed = self.cart()["parsed"]
        self.assertEqual([it["item_type"] for it in parsed["items"]], [None, None])
        self.assertEqual(parsed["item_types"]["source"], "ai")
    def test_f111_conflicting_duplicate_answers_are_null(self):
        lines = [{"brand": "Testbrand", "model": "TB-1"}, {"brand": "Testbrand", "model": "TB-2"}]
        vocab = ferguson_cart.ITEM_TYPES
        cases = (
            # type vs type, in both orders: null (never "first wins")
            ('[{"index":0,"type":"Faucet"},{"index":0,"type":"Toilet"},{"index":1,"type":"Toilet"}]',
             [None, "Toilet"]),
            ('[{"index":0,"type":"Toilet"},{"index":0,"type":"Faucet"}]', [None, None]),
            # type vs null, null vs type, type vs an unknown word: null
            ('[{"index":0,"type":"Faucet"},{"index":0,"type":null}]', [None, None]),
            ('[{"index":0,"type":null},{"index":0,"type":"Faucet"}]', [None, None]),
            ('[{"index":0,"type":"Faucet"},{"index":0,"type":"Spaceship"}]', [None, None]),
            # identical repeats (case/space differences only) are the same answer
            ('[{"index":0,"type":"Faucet"},{"index":0,"type":" faucet "},{"index":1,"type":"Toilet"}]',
             ["Faucet", "Toilet"]),
        )
        for rows, want in cases:
            with self.subTest(rows=rows), self.ai('{"types": %s}' % rows):
                self.assertEqual(self.ex.classify_product_types(lines, vocab), want)
        # End to end: the conflicting line is stored null and titled by brand/model.
        with self.ai('{"types": [{"index": 0, "type": "Faucet"}, {"index": 0, "type": "Toilet"},'
                     ' {"index": 1, "type": "Toilet"}]}'):
            self.ensure()
        parsed = self.cart()["parsed"]
        self.assertEqual([it["item_type"] for it in parsed["items"]], [None, "Toilet"])
    def test_ai_failure_all_null_fill_goes_ahead(self):
        import anthropic
        for answer in (anthropic.APIConnectionError(request=mock.Mock()), "not json",
                       '{"types": "x"}'):
            with self.subTest(answer=str(answer)[:20]):
                self.cart()["parsed"].pop("item_types", None)
                with self.ai(answer):
                    self.assertEqual(self.ensure(), "stored")
                parsed = self.cart()["parsed"]
                self.assertEqual(parsed["item_types"]["source"], "unavailable")
                self.assertEqual([it["item_type"] for it in parsed["items"]], [None, None])
        self.fp.add(estimate(901, CID_INT))
        self.assertEqual(fs.fill_cart_estimate(tc.USER_A, self.c1, "plan")["status"], "preview")
        plan = self.rec()["plan"]                         # no type -> not matched, pickable
        self.assertEqual((len(plan["ambiguous"]), plan["matched"]), (2, []))
        self.assertTrue(all(a["candidates"] == [] for a in plan["ambiguous"]))

    def test_no_api_key_is_unavailable(self):
        import sys
        with mock.patch.dict(sys.modules, {"extractor": None}):    # import fails
            self.assertEqual(self.ensure(), "stored")
        self.assertEqual(self.cart()["parsed"]["item_types"]["source"], "unavailable")

    def test_job_deadline_is_not_swallowed(self):
        class JobTimeoutException(Exception):
            pass
        with self.ai(JobTimeoutException("deadline")):
            with self.assertRaises(JobTimeoutException):
                self.ensure()
        self.assertNotIn("item_types", self.cart()["parsed"])

    def test_first_result_wins(self):
        with self.ai(self.GOOD):
            self.ensure()
        stored = json.loads(json.dumps(self.cart()["parsed"]))
        self.cart()["parsed"].pop("item_types")
        self.cart()["parsed"]["item_types"] = stored["item_types"]
        self.assertFalse(self.db.set_cart_item_types(tc.USER_A, self.c1, {"items": []}))
        self.assertEqual(self.cart()["parsed"]["items"], stored["items"])

    def test_unusable_carts_never_call_claude(self):
        unlinked = self.new_cart(customer=None, types=None)
        bad = self.new_cart(cart_html(project="Testproject", subtotal="$1.00"), types=None)
        self.cart(bad)["ok"] = False
        with self.ai(self.GOOD):
            for cid in (unlinked, bad, "cart_000000000fff"):
                self.assertEqual(self.ensure(cid), "skipped")
        self.assertEqual(self.calls, [])

    def test_worker_types_before_plan_and_apply_not_undo(self):
        import worker
        for action, want in (("plan", ["types", "fill"]), ("apply", ["types", "fill"]),
                             ("undo", ["fill"])):
            order = []
            with self.subTest(action=action), \
                    mock.patch.object(tc.cp, "ensure_item_types",
                                      side_effect=lambda *a: order.append("types")), \
                    mock.patch.object(worker.fieldpulse_sync, "fill_cart_estimate",
                                      side_effect=lambda *a, **k: order.append("fill") or
                                      {"status": "preview"}):
                worker.fill_cart_estimate(tc.USER_A, self.c1, action)
                self.assertEqual(order, want)

    def test_retired_e4_job_only_plans(self):
        import worker
        with mock.patch.object(tc.cp, "ensure_item_types"), \
                mock.patch.object(worker.fieldpulse_sync, "fill_cart_estimate",
                                  return_value={"status": "preview"}) as fill:
            worker.send_cart_to_fieldpulse(tc.USER_A, self.c1, True)
        fill.assert_called_once_with(tc.USER_A, self.c1, "plan", None, None)



class TestRound2Findings(Base):
    """E6 Round 1 backtester findings F-122 .. F-126 (repros from the review log, now
    asserting the FIXED behaviour)."""

    def applied(self, cid=CID_INT):
        self.fp.add(estimate(901, cid))
        self.run_fill("plan")
        self.original = copy.deepcopy(self.stored())
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.fp.calls.clear()

    # F-122 ---------------------------------------------------------------------------------
    def test_f122_undo_with_changed_total_and_accept_date_is_not_success(self):
        self.applied()

        def drift(est):
            est["total"] = "1.00"
            est["estimate_accept_at"] = None
        self.fp.after_put = drift
        out = self.run_fill("undo")
        self.assertEqual(out["status"], "attention")
        rec = self.rec()
        self.assertNotEqual(rec["message"], fs.FILL_UNDONE)
        self.assertIn("Total changed", rec["message"])
        self.assertIn("Accepted date changed", " ".join(rec["last"]["diffs"]))
        self.assertEqual(rec["applied"]["status"], "undo_unclear")     # recovery handle kept
        view = self.detail()["fill"]
        self.assertEqual(view["state"], "attention")
        self.assertTrue(view["can_undo"])                              # Undo can be retried
        self.assertFalse(view["verified"])
        # The state right before the Undo PUT was saved too.
        self.assertEqual([v["reason"] for v in self.db.snapshots.values()],
                         ["before_apply", "before_undo"])

    def test_f122_undo_checks_cost_and_text_against_the_snapshot(self):
        self.applied()

        def drift(est):
            est["line_items"][1]["line_components"][1]["unit_cost"] = "99999.00"
        self.fp.after_put = drift
        self.assertEqual(self.run_fill("undo")["status"], "attention")
        self.assertIn("my price is 99999.00", self.rec()["message"])

    # F-123 ---------------------------------------------------------------------------------
    def relink_to_102(self):
        self.fp.add(estimate(902, 102))
        code, _ = self.post(f"/carts/{self.c1}/customer", body={"customer_id": 102},
                            customers=[{"id": 102, "display_name": "Other customer"}])
        self.assertEqual(code, 200)

    def test_f123_undo_gate_uses_the_customer_the_estimate_was_written_for(self):
        self.applied()
        self.relink_to_102()
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "test_customer_only",
                                         "FIELDPULSE_TEST_CUSTOMER_ID": "102"}):
            self.run_fill("plan")
            view = self.detail()["fill"]
            self.assertEqual(view["estimate"]["id"], 902)
            # The page shows Undo's REAL target (the confirmation uses it).
            self.assertEqual((view["applied"]["estimate_id"], view["applied"]["customer_id"],
                              view["applied"]["estimate"]["id"]), (901, 101, 901))
            if view["can_undo"]:
                self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo",
                                           body=self.screen_body("undo"))[0], 202)
            self.fp.calls.clear()
            self.run_fill("undo")
        self.assertEqual(self.fp.puts(), [])
        self.assertNotIn(("PUT", "/estimates/901"), self.fp.methods())
        self.assertIn("test_customer_only", self.rec()["error"])

    def test_f123_live_undo_after_relink_restores_901_then_previews_902(self):
        self.applied()
        self.relink_to_102()
        self.run_fill("plan")
        self.fp.calls.clear()
        out = self.run_fill("undo")
        puts = [p for m, p in self.fp.methods() if m == "PUT"]
        self.assertEqual(puts, ["/estimates/901"])
        self.assertTrue(ef.bodies_match(ef.build_put_body(self.stored(901)),
                                        ef.build_put_body(self.original)))
        self.assertEqual(out["status"], "preview")
        self.assertEqual(self.rec()["estimate"]["id"], 902)          # the CURRENT customer's
        self.assertIsNone(self.rec()["applied"])
        self.assertTrue(self.rec()["message"].startswith(fs.FILL_UNDONE))

    def test_f123_snapshot_of_another_customer_is_refused(self):
        self.applied()
        sid = self.rec()["applied"]["snapshot_id"]
        self.db.snapshots[sid]["estimate"]["customer_id"] = 555      # doesn't fit the write
        self.run_fill("undo")
        self.assertEqual(self.fp.puts(), [])
        self.assertIn("saved copy", self.rec()["error"])

    def test_f123_estimate_moved_to_another_customer_is_not_undone(self):
        self.applied()
        self.stored()["customer_id"] = 102
        self.run_fill("undo")
        self.assertEqual(self.fp.puts(), [])
        self.assertIn("isn't on the customer", self.rec()["error"])

    def test_f123_stale_undo_target_refused(self):
        self.applied()
        url = f"/carts/{self.c1}/fill/undo"
        self.assertEqual(self.post(url)[0], 409)                         # no binding
        self.assertEqual(self.post(url, body={"estimate_id": 901, "snapshot_id": 999})[0], 409)
        self.run_fill("undo", expect={"estimate_id": 901, "snapshot_id": 999})
        self.run_fill("undo", expect=None)                               # job queued pre-fix
        self.assertEqual(self.fp.puts(), [])
        self.assertEqual(self.rec()["error"], fs.FILL_UNDO_REVIEW)

    # F-124 ---------------------------------------------------------------------------------
    def test_f124_old_browser_preview_cannot_apply_a_new_target(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        old_screen = self.screen_body("apply", choices={})
        self.assertEqual(old_screen["estimate_id"], 901)
        self.stored(901)["status_id"] = ef.DRAFT_STATUS
        self.fp.add(estimate(902, CID_INT))
        self.run_fill("plan")                                            # tab B: Check again
        self.assertEqual(self.rec()["estimate"]["id"], 902)
        url = f"/carts/{self.c1}/fill/apply"
        self.assertEqual(self.post(url, body=old_screen)[0], 409)
        self.assertEqual(self.post(url, body={"choices": {}})[0], 409)   # no binding at all
        self.fp.calls.clear()
        # The same old binding reaching the worker (queued before tab B's check) writes nothing.
        self.run_fill("apply", {}, expect={k: old_screen[k] for k in ("preview_id", "estimate_id")})
        self.run_fill("apply", {}, expect=None)
        self.assertEqual(self.fp.puts(), [])
        self.assertEqual(self.rec()["error"], fs.FILL_REVIEW_AGAIN)
        # The current screen's binding works.
        self.assertEqual(self.post(url, body=self.screen_body("apply", choices={}))[0], 202)
        self.assertEqual(self.send_expects[-1]["estimate_id"], 902)
        self.assertEqual(self.run_fill("apply", {})["status"], "applied")
        self.assertEqual([p for m, p in self.fp.methods() if m == "PUT"], ["/estimates/902"])

    def test_f124_same_target_new_preview_also_refused(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        old = self.screen_expect("apply")
        self.run_fill("plan")                     # same estimate, new preview id
        self.run_fill("apply", {}, expect=old)
        self.assertEqual(self.fp.puts(), [])

    # F-125 ---------------------------------------------------------------------------------
    def test_f125_partial_restore_is_not_restored(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")

        def drift(est):
            if self.fp.n == 1:
                est["total"] = "1.00"
            else:
                est["line_items"][1]["line_components"][1]["description"] = "NOT RESTORED"
                est["line_items"][1]["line_components"][1]["unit_cost"] = "99999.00"
        self.fp.after_put = drift
        self.run_fill("apply")
        rec = self.rec()
        self.assertNotEqual(rec["message"], fs.FILL_RESTORED)
        self.assertTrue(rec["message"].startswith(fs.FILL_NOT_RESTORED))
        self.assertIn("line text is not what was sent", rec["message"])
        self.assertEqual(rec["applied"]["status"], "restore_failed")
        self.assertTrue(rec["last"]["restore_diffs"])
        view = self.detail()["fill"]
        self.assertTrue(view["can_undo"])          # Undo = put the saved copy back again
        self.assertEqual(view["state"], "attention")
        self.fp.after_put = None
        self.run_fill("undo")
        self.assertEqual(self.comp(901, "Faucet - Bathroom")["unit_cost"], "150.00")
        self.assertTrue(self.rec()["message"].startswith(fs.FILL_UNDONE))

    def test_f125_full_restore_still_says_restored(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        self.fp.after_put = lambda est: est.update(total="1.00") if self.fp.n == 1 else None
        self.run_fill("apply")
        self.assertEqual(self.rec()["message"], fs.FILL_RESTORED)
        self.assertEqual(self.rec()["applied"]["status"], "restored")

    # F-126 ---------------------------------------------------------------------------------
    def test_f126_check_again_keeps_an_unchecked_bad_write_in_attention(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        self.fp.after_put = lambda est: est.update(total="1.00")
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.assertEqual(self.run_fill("apply")["status"], "attention")
        self.assertEqual(self.rec()["applied"]["status"], "unchecked")
        self.assertFalse(self.detail()["fill"]["can_apply"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill")[0], 202)
        self.fp.calls.clear()
        self.run_fill("plan")
        self.assertEqual(self.fp.puts(), [])                              # plan never writes
        view = self.detail()["fill"]
        self.assertEqual(view["state"], "attention")
        self.assertFalse(view["verified"])
        self.assertIn("Total changed", view["error"])
        self.assertFalse(view["can_apply"])
        # R3 (F-128): never read back in the same job -> no Undo; fix by hand, saved values shown.
        self.assertFalse(view["can_undo"])
        self.assertTrue(view["fix_by_hand"])
        self.assertIn(fs.FILL_FIX_BY_HAND, view["error"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo", body={
            "estimate_id": 901, "snapshot_id": self.rec()["applied"]["snapshot_id"]})[0], 409)
        self.assertEqual(self.run_fill("undo")["status"], "attention")
        self.assertEqual(self.fp.puts(), [])

    def test_f126_check_again_verifies_a_good_unchecked_write(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.run_fill("apply")
        self.assertEqual(self.detail()["fill"]["state"], "attention")
        self.run_fill("plan")
        view = self.detail()["fill"]
        # R3 rule 1: Check again never makes "Applied / Total checked"; no Undo either.
        self.assertEqual((view["state"], view["applied"]["status"]), ("preview", "checked_later"))
        self.assertFalse(view["verified"])
        self.assertFalse(view["can_undo"])
        self.assertIn(fs.FILL_RECONCILED_ON_ESTIMATE, view["message"])

    def test_f126_interrupted_send_that_never_landed_resolves(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        with mock.patch.object(fs._FillCtx, "_put", side_effect=_Stop()):
            with self.assertRaises(_Stop):
                fs._fill(tc.USER_A, self.c1, "apply", {}, "2000-01-01T00:00:00+00:00",
                         self.screen_expect("apply"))
        self.assertEqual(self.rec()["applied"]["status"], "sending")
        self.run_fill("plan")
        view = self.detail()["fill"]
        self.assertEqual(view["state"], "preview")
        self.assertIsNone(view["applied"])
        self.assertIn(fs.FILL_RECONCILED_ORIGINAL, view["message"])
        self.assertTrue(view["can_apply"])

    def test_f126_pill_never_applied_for_unconfirmed_write(self):
        for status in fs.FILL_UNRESOLVED:
            rec = {"state": "preview", "plan": {"change_count": 1}, "preview_id": "p",
                   "estimate": {"id": 901}, "at": "2026-11-22T10:00:00+00:00",
                   "applied": {"status": status, "estimate_id": 901, "snapshot_id": 1}}
            view = tc.cp._fill_view({"status": "linked", "ok": True,
                                     "parsed": {"items": [{"model": "X"}]},
                                     "estimate_fill": rec})
            self.assertEqual(view["state"], "attention", status)
            self.assertFalse(view["verified"])
            self.assertFalse(view["can_apply"])
        self.assertEqual(tc.cp.fill_pill("preview", applied=False), "preview")
        self.assertEqual(tc.cp.fill_pill("preview", applied=True), "applied")



class TestRound3Findings(Base):
    """E6 Round 2 backtester findings F-125 (reopened), F-127 .. F-130, from
    /tmp/e6_round2_review_repros.py, asserting the FIXED behaviour (R3 rules: "applied" only
    from a same-job verify; Undo only from a same-job read-back state; Check again reads)."""

    def planned(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")

    def applied_ok(self):
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")

    # F-127 ---------------------------------------------------------------------------------
    def test_f127_undo_crash_then_check_again_is_never_applied(self):
        self.applied_ok()
        self.fp.after_put = lambda e: e.update(total="1.00", estimate_accept_at=None)
        with mock.patch.object(fs._FillCtx, "_read_back",
                               side_effect=RuntimeError("interrupted read-back")):
            self.assertEqual(self.run_fill("undo")["status"], "attention")
        a = self.rec()["applied"]
        self.assertEqual((a["status"], a["op"], a["after_updated_at"]), ("sending", "undo", None))
        view = self.detail()["fill"]
        self.assertFalse(view["verified"])
        self.assertFalse(view["can_undo"])
        self.assertFalse(view["can_apply"])
        self.assertTrue(view["fix_by_hand"])
        self.fp.calls.clear()
        self.run_fill("plan")                                       # Check again
        view = self.detail()["fill"]
        self.assertEqual(view["state"], "attention")
        self.assertFalse(view["verified"])
        self.assertFalse(view["can_apply"])
        self.assertFalse(view["can_undo"])
        self.assertIn("Total changed", view["error"])
        self.assertIn(fs.FILL_FIX_BY_HAND, view["error"])
        self.assertFalse(any(m != "GET" for m, _ in self.fp.methods()))

    def test_f127_undo_worker_dies_after_put(self):
        self.applied_ok()
        with mock.patch.object(fs._FillCtx, "_read_back", side_effect=_Stop()):
            with self.assertRaises(_Stop):           # no crash handler: a hard worker death
                fs._fill(tc.USER_A, self.c1, "undo", None, "2000-01-01T00:00:00+00:00",
                         self.screen_expect("undo"))
        self.assertEqual(self.rec()["applied"]["status"], "sending")
        self.assertFalse(self.detail()["fill"]["verified"])
        self.assertFalse(self.detail()["fill"]["can_undo"])
        # The Undo did land (the estimate is the saved copy) -> Check again resolves it.
        self.run_fill("plan")
        view = self.detail()["fill"]
        self.assertEqual(view["state"], "preview")
        self.assertIsNone(view["applied"])
        self.assertIn(fs.FILL_RECONCILED_ORIGINAL, view["message"])

    def test_f127_undo_not_delivered_keeps_the_verified_record(self):
        self.applied_ok()
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.run_fill("undo")
        self.assertEqual(self.rec()["applied"]["status"], "applied")
        self.assertTrue(self.detail()["fill"]["can_undo"])          # estimate untouched

    # F-128 ---------------------------------------------------------------------------------
    def test_f128_check_again_never_authorises_overwriting_later_edits(self):
        self.planned()
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.run_fill("apply")
        self.assertEqual(self.rec()["applied"]["status"], "unchecked")
        self.stored().update(notes="Mike added a signed scope change", total="20000.00",
                             updated_at="2026-11-22 12:00:00")
        self.comp(901, "Plumbing")["unit_price"] = "3300.00"
        self.fp.totals[901] = "20000.00"
        self.run_fill("plan")
        self.assertIsNone(self.rec()["applied"]["after_updated_at"])
        view = self.detail()["fill"]
        self.assertFalse(view["can_undo"])
        self.assertTrue(view["fix_by_hand"])
        self.assertTrue(view["applied"]["saved_lines"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo",
                                   body=self.screen_body("undo"))[0], 409)
        self.fp.calls.clear()
        self.run_fill("undo")
        self.assertEqual(self.fp.puts(), [])
        self.assertEqual(self.stored()["notes"], "Mike added a signed scope change")
        self.assertEqual(self.comp(901, "Plumbing")["unit_price"], "3300.00")

    def test_f128_edit_after_a_verified_apply_removes_undo_for_good(self):
        self.applied_ok()
        self.stored().update(updated_at="2026-11-22 12:30:00", notes="Mike's note")
        self.run_fill("undo")
        self.assertEqual(self.fp.puts()[1:], [])
        view = self.detail()["fill"]
        self.assertFalse(view["can_undo"])
        self.assertTrue(view["fix_by_hand"])
        self.stored()["updated_at"] = self.rec()["applied"]["before_updated_at"]
        self.assertFalse(self.detail()["fill"]["can_undo"])         # never offered again

    def test_f128_differs_check_again_keeps_undo_only_while_unchanged(self):
        self.planned()
        self.fp.after_put = lambda e: e["line_items"][0]["line_components"][0].update(
            description="trimmed by FieldPulse")
        self.assertEqual(self.run_fill("apply")["status"], "attention")
        self.assertEqual(self.rec()["applied"]["status"], "differs")
        self.fp.after_put = None
        self.run_fill("plan")
        self.assertTrue(self.detail()["fill"]["can_undo"])          # same-job read-back state
        self.stored()["updated_at"] = "2026-11-22 13:00:00"           # edited by hand
        self.run_fill("plan")
        view = self.detail()["fill"]
        self.assertFalse(view["can_undo"])
        self.assertTrue(view["fix_by_hand"])

    # F-125 ---------------------------------------------------------------------------------
    def test_f125_restore_must_match_every_saved_field(self):
        self.planned()

        def drift(e):
            if self.fp.n == 1:
                e["total"] = "1.00"
            else:
                e["notes"] = "WRONG CUSTOMER SCOPE"
        self.fp.after_put = drift
        self.assertEqual(self.run_fill("apply")["status"], "attention")
        rec = self.rec()
        self.assertEqual(rec["applied"]["status"], "restore_failed")
        self.assertTrue(rec["last"]["restore_diffs"])
        self.assertIn("notes", rec["message"])
        self.assertNotIn(rec["message"], (fs.FILL_RESTORED, fs.FILL_RESTORED_OTHER))
        view = self.detail()["fill"]
        self.assertTrue(view["can_undo"])                           # read back in this job
        self.assertFalse(view["verified"])

    def test_f125_restore_with_group_quantity_left_is_not_success(self):
        self.planned()

        def drift(e):
            if self.fp.n == 1:
                e["total"] = "1.00"
            else:
                e["line_items"][0]["line_quantity"] = 9
        self.fp.after_put = drift
        self.run_fill("apply")
        self.assertEqual(self.rec()["applied"]["status"], "restore_failed")

    def test_f125_full_restore_still_restored(self):
        self.planned()
        self.fp.after_put = lambda e: e.update(total="1.00") if self.fp.n == 1 else None
        self.run_fill("apply")
        self.assertEqual(self.rec()["applied"]["status"], "restored")
        self.assertEqual(self.rec()["last"]["restore_diffs"], [])

    # F-129 ---------------------------------------------------------------------------------
    def test_f129_group_quantity_change_is_caught_and_restored(self):
        self.planned()
        self.fp.after_put = lambda e: e["line_items"][0].update(line_quantity=9) \
            if self.fp.n == 1 else None
        self.assertEqual(self.run_fill("apply")["status"], "attention")
        rec = self.rec()
        self.assertIn("group quantity", " ".join(rec["last"]["diffs"]))
        self.assertEqual(rec["applied"]["status"], "restored")
        self.assertEqual(len(self.fp.puts()), 2)
        self.assertEqual(str(self.stored()["line_items"][0]["line_quantity"]), "1")

    def test_f129_other_group_fields_are_checked(self):
        for key, value in (("line_title", "Renamed"), ("line_visibility", 0),
                           ("line_price_visibility", "hidden"), ("group_number", 7),
                           ("line_type", "other")):
            with self.subTest(key=key):
                self.setUp()
                self.planned()
                self.fp.after_put = (lambda k, v: lambda e: e["line_items"][0].update({k: v})
                                     if self.fp.n == 1 else None)(key, value)
                self.run_fill("apply")
                self.assertNotEqual(self.rec()["applied"]["status"], "applied")

    # F-130 ---------------------------------------------------------------------------------
    def test_f130_retry_keeps_the_line_picks(self):
        self.cart()["parsed"]["items"][1]["room"] = "Upstairs"
        self.planned()
        self.assertEqual(len(self.rec()["plan"]["ambiguous"]), 1)
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"})["status"], "failed")
        view = self.detail()["fill"]
        self.assertTrue(view["can_apply"])
        self.assertEqual(view["plan"]["change_count"], 2)
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/apply",
                                   body=self.screen_body("apply", choices={}))[0], 202)
        self.assertEqual(self.run_fill("apply", {})["status"], "applied")
        self.assertNotEqual(self.comp(901, "Faucet - Kitchen")["description"], "Brand-\nColor-")
        self.assertEqual(self.rec()["plan"]["change_count"], 2)

    def test_f130_dry_run_then_apply_keeps_the_line_picks(self):
        import os
        self.cart()["parsed"]["items"][1]["room"] = "Upstairs"
        self.planned()
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "dry_run"}):
            self.assertEqual(self.run_fill("apply", {"item1": "1.2"})["status"], "dry_run")
        self.assertEqual(self.run_fill("apply", {})["status"], "applied")
        self.assertNotEqual(self.comp(901, "Faucet - Kitchen")["description"], "Brand-\nColor-")

    def test_f130_new_preview_drops_the_old_picks(self):
        self.cart()["parsed"]["items"][1]["room"] = "Upstairs"
        self.planned()
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.run_fill("apply", {"item1": "1.2"})
        self.assertEqual(self.rec()["choices"], {"item1": "1.2"})
        self.run_fill("plan")
        self.assertIsNone(self.rec()["choices"])
        self.assertEqual(len(self.rec()["plan"]["ambiguous"]), 1)


class TestRound4Findings(Base):
    """E6 Round 3 backtester findings F-130 (reopened), F-131, F-132, F-133, from
    /tmp/e6_round3_review_repros.py, asserting the FIXED behaviour."""

    def planned(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")

    # F-130 (reopened) ------------------------------------------------------------------------
    def test_f130_retry_uses_a_newly_picked_line(self):
        """Stored picks empty; the retry's new pick for a still-ambiguous product is used."""
        self.cart()["parsed"]["items"][1]["room"] = "Upstairs"
        self.planned()
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.assertEqual(self.run_fill("apply", {})["status"], "failed")
        self.assertEqual(self.rec()["choices"], {})
        self.assertEqual(len(self.detail()["fill"]["plan"]["ambiguous"]), 1)
        self.fp.put_answer = None
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/apply",
                                   body=self.screen_body("apply", choices={"item1": "1.2"}))[0], 202)
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"})["status"], "applied")
        self.assertTrue(self.comp(901, "Faucet - Kitchen")["description"].startswith(
            "Brand- Otherbrand"))
        self.assertEqual(self.rec()["choices"], {"item1": "1.2"})
        self.assertEqual(self.rec()["plan"]["ambiguous"], [])

    def test_f130_retry_merges_stored_and_new_picks(self):
        """Stored picks partly filled: the stored pick stays, the new one is added."""
        for it in self.cart()["parsed"]["items"]:
            it["room"] = "Upstairs"
        self.planned()
        amb = {a["product"]["ref"] for a in self.rec()["plan"]["ambiguous"]}
        self.assertEqual(amb, {"item0", "item1"})
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.assertEqual(self.run_fill("apply", {"item0": "1.1"})["status"], "failed")
        self.assertEqual(self.rec()["choices"], {"item0": "1.1"})
        still = [a["product"]["ref"] for a in self.detail()["fill"]["plan"]["ambiguous"]]
        self.assertEqual(still, ["item1"])
        self.fp.put_answer = None
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/apply",
                                   body=self.screen_body("apply", choices={"item1": "1.2"}))[0], 202)
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"})["status"], "applied")
        self.assertTrue(self.comp(901, "Faucet - Bathroom")["description"].startswith(
            "Brand- Testbrand"))
        self.assertTrue(self.comp(901, "Faucet - Kitchen")["description"].startswith(
            "Brand- Otherbrand"))
        self.assertEqual(self.rec()["choices"], {"item0": "1.1", "item1": "1.2"})

    def test_f130_retry_without_picks_uses_the_stored_ones(self):
        self.cart()["parsed"]["items"][1]["room"] = "Upstairs"
        self.planned()
        self.fp.put_answer = fs._NotDelivered("connect timeout")
        self.run_fill("apply", {"item1": "1.2"})
        self.fp.put_answer = None
        self.assertEqual(self.run_fill("apply", None)["status"], "applied")
        self.assertTrue(self.comp(901, "Faucet - Kitchen")["description"].startswith(
            "Brand- Otherbrand"))

    # F-131 ---------------------------------------------------------------------------------
    def test_f131_check_again_after_an_edit_drops_applied_and_undo(self):
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertTrue(self.detail()["fill"]["can_undo"])
        self.stored().update(total="20000.00", updated_at="2026-11-22 12:30:00")
        self.comp(901, "Plumbing")["unit_price"] = "3300.00"
        self.fp.calls.clear()
        self.run_fill("plan")
        self.assertEqual(self.fp.puts(), [])
        f = self.detail()["fill"]
        self.assertNotEqual(f["state"], "applied")
        self.assertFalse(f["verified"])
        self.assertFalse(f["can_undo"])
        self.assertTrue(f["fix_by_hand"])
        self.assertEqual(f["applied"]["status"], "edited")
        self.assertIn("Undo is no longer offered", f["message"])
        self.assertIsNone(self.rec()["applied"]["after_updated_at"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo",
                                   body=self.screen_body("undo"))[0], 409)
        # For good: a second Check again doesn't bring it back.
        self.run_fill("plan")
        self.assertFalse(self.detail()["fill"]["can_undo"])

    def test_f131_check_again_without_an_edit_keeps_applied(self):
        self.planned()
        self.run_fill("apply")
        self.run_fill("plan")
        f = self.detail()["fill"]
        self.assertTrue(f["verified"])
        self.assertTrue(f["can_undo"])
        self.assertFalse(f["fix_by_hand"])

    def test_f131_refused_undo_after_an_edit_is_not_applied_either(self):
        self.planned()
        self.run_fill("apply")
        self.stored().update(updated_at="2026-11-22 12:30:00", reference="QBO-1")
        self.assertEqual(self.run_fill("undo")["status"], "attention")
        f = self.detail()["fill"]
        self.assertFalse(f["verified"])
        self.assertFalse(f["can_undo"])
        self.assertTrue(f["fix_by_hand"])

    # F-131 R5: the edit is saved the moment it is read ---------------------------------------
    def assert_edited_for_good(self):
        f = self.detail()["fill"]
        self.assertEqual(f["applied"]["status"], "edited")
        self.assertNotEqual(f["state"], "applied")
        self.assertFalse(f["verified"])
        self.assertFalse(f["can_undo"])
        self.assertTrue(f["fix_by_hand"])
        self.assertIsNone(self.rec()["applied"]["after_updated_at"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo",
                                   body=self.screen_body("undo"))[0], 409)
        self.assertEqual(self.fp.puts(), [])
        return f

    def test_f131_r5_edit_kept_when_the_later_list_fails(self):
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.stored().update(total="20000.00", updated_at="2026-11-23 12:00:00")
        self.fp.list_error = (503, {"error": True})
        self.fp.calls.clear()
        self.assertEqual(self.run_fill("plan")["status"], "attention")
        self.assertEqual(self.fp.methods()[0], ("GET", "/estimates/901"))
        self.assert_edited_for_good()

    def test_f131_r5_edit_kept_after_a_relink_when_the_later_list_fails(self):
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.fp.add(estimate(902, 102))
        code, _ = self.post(f"/carts/{self.c1}/customer", body={"customer_id": 102},
                            customers=[{"id": 102, "display_name": "Other customer"}])
        self.assertEqual(code, 200)
        self.stored().update(updated_at="2026-11-23 12:00:00", total="20000.00")
        self.fp.list_error = (503, {"error": True})
        self.fp.calls.clear()
        self.run_fill("plan")
        f = self.assert_edited_for_good()
        self.assertEqual(f["applied"]["estimate_id"], 901)

    def test_f131_r5_edit_seen_by_the_second_get_is_saved(self):
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        original = self.fp.__call__
        gets = []

        def edit_between_gets(method, path, body, cfg):
            if method == "GET" and path == "/estimates/901":
                gets.append(path)
                if len(gets) == 2:
                    self.stored().update(total="20000.00", updated_at="2026-11-23 12:00:00")
            return original(method, path, body, cfg)
        self.fp.calls.clear()
        with mock.patch.object(fs, "_fill_http", side_effect=edit_between_gets):
            self.run_fill("plan")
        self.assertEqual(len(gets), 2)
        f = self.assert_edited_for_good()
        self.assertEqual(f["estimate"]["total"], "20000.00")
        self.assertEqual(f["state"], "preview")
        self.assertIn("Undo is no longer offered", f["message"])

    def test_f131_r5_edit_is_saved_before_the_next_read(self):
        """The edited record is in the store (request still pending) BEFORE the list read."""
        self.planned()
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.stored().update(updated_at="2026-11-23 12:00:00", status_id=ef.SENT_STATUS)
        original = self.fp.__call__
        seen = []

        def snoop(method, path, body, cfg):
            if path.startswith("/estimates?"):
                seen.append(self.rec()["applied"]["status"])
            return original(method, path, body, cfg)
        with mock.patch.object(fs, "_fill_http", side_effect=snoop):
            self.run_fill("plan")
        self.assertEqual(seen[:1], ["edited"])

    # F-132 ---------------------------------------------------------------------------------
    def test_f132_delete_is_refused_while_apply_runs(self):
        self.planned()
        original = self.fp.__call__
        codes = []

        def delete_during_read(method, path, body, cfg):
            result = original(method, path, body, cfg)
            if method == "GET" and path == "/estimates/901" and not codes:
                with self.as_user(tc.USER_A):
                    r = self.client.delete(f"/carts/{self.c1}")
                codes.append((r.status_code, r.get_json()))
            return result
        with mock.patch.object(fs, "_fill_http", side_effect=delete_during_read):
            self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertEqual(codes[0][0], 409)
        self.assertIn("Can't delete this cart", codes[0][1]["error"])
        self.assertIn(self.c1, self.db.carts)

    def test_f132_delete_is_refused_while_a_fill_is_queued_or_unconfirmed(self):
        self.planned()
        self.assertEqual(self.post(f"/carts/{self.c1}/fill")[0], 202)       # queued
        self.assertIsNotNone(self.detail()["fill"]["delete_blocked"])
        with self.as_user(tc.USER_A):
            self.assertEqual(self.client.delete(f"/carts/{self.c1}").status_code, 409)
        self.run_fill("plan")
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.assertEqual(self.run_fill("apply")["status"], "attention")     # unchecked
        f = self.detail()["fill"]
        self.assertIn("isn't confirmed", f["delete_blocked"])
        with self.as_user(tc.USER_A):
            r = self.client.delete(f"/carts/{self.c1}")
        self.assertEqual(r.status_code, 409)
        self.assertIn(self.c1, self.db.carts)
        # Once Check again confirms it, Delete works again.
        self.run_fill("plan")
        self.assertIsNone(self.detail()["fill"]["delete_blocked"])
        with self.as_user(tc.USER_A):
            self.assertEqual(self.client.delete(f"/carts/{self.c1}").status_code, 200)

    def test_f132_delete_under_the_job_lease_is_refused_by_the_store(self):
        self.db.leases = {f"cart:{self.c1}": "worker"}
        with self.as_user(tc.USER_A):
            self.assertEqual(self.client.delete(f"/carts/{self.c1}").status_code, 409)
        self.db.leases = {}
        with self.as_user(tc.USER_A):
            self.assertEqual(self.client.delete(f"/carts/{self.c1}").status_code, 200)

    def test_f132_no_put_when_the_pre_write_record_cant_be_saved(self):
        self.planned()
        real = self.db.set_cart_fill

        def gone_on_applying(user_id, cart_id, record, started_at):
            if record.get("state") == "applying":
                self.db.carts.pop(cart_id, None)        # deleted between the GET and the save
                return False
            return real(user_id, cart_id, record, started_at)
        with mock.patch.object(fs._STORE, "set_cart_fill", side_effect=gone_on_applying):
            out = self.run_fill("apply")
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(self.fp.puts(), [])

    # F-133 ---------------------------------------------------------------------------------
    def test_f133_component_identity_change_is_caught_and_restored(self):
        for field, value in (("item_id", 999999), ("title", "WRONG PRODUCT"),
                             ("price_update_method", "automatic_markup"), ("sku", "X-1"),
                             ("taxable", True), ("type", "service")):
            with self.subTest(field=field):
                self.fp.estimates.clear()
                self.planned()
                self.fp.calls.clear()

                def drift(e, field=field, value=value):
                    e["line_items"][0]["line_components"][0][field] = value
                self.fp.after_put = drift
                self.assertEqual(self.run_fill("apply")["status"], "attention")
                self.fp.after_put = None
                f = self.detail()["fill"]
                self.assertFalse(f["verified"])
                self.assertEqual(len(self.fp.puts()), 2)            # Apply + automatic restore


class TestE6bFewerPicks(Base):
    """E6b: any fillable line is pickable; a verified Apply's picks are remembered per user
    (brand+model -> item id) and used ahead of the AI type in the next plan."""
    KEY = "otherbrand co|ob 200 nodrain"

    def ambiguous_cart(self):
        cart = self.new_cart(types=("Faucet", "Faucet"))
        self.cart(cart)["parsed"]["items"][1]["room"] = "Upstairs"     # no room hint
        if 901 not in self.fp.estimates:
            self.fp.add(estimate(901, CID_INT))
        self.assertEqual(self.run_fill("plan", cart_id=cart)["status"], "preview")
        self.assertEqual([a["product"]["ref"] for a in self.rec(cart)["plan"]["ambiguous"]],
                         ["item1"])
        return cart

    def memory(self):
        return dict(self.db.memory or {})

    def test_route_accepts_any_fillable_line_refuses_adjustment_and_unknown(self):
        cart = self.ambiguous_cart()
        plan = self.rec(cart)["plan"]
        self.assertNotIn("2.0", {c["key"] for c in plan["lines"]})
        url = f"/carts/{cart}/fill/apply"
        b = lambda ch: self.screen_body("apply", cart, choices=ch)  # noqa: E731
        self.assertEqual(self.post(url, body=b({"item1": "2.0"}))[0], 400)    # adjustment
        self.assertEqual(self.post(url, body=b({"item1": "7.7"}))[0], 400)    # unknown
        self.assertEqual(self.post(url, body=b({"item1": "1.1"}))[0], 400)    # item0's line
        code, _ = self.post(url, body=b({"item1": "1.0"}))     # not a suggestion: allowed
        self.assertEqual(code, 202)
        self.assertEqual(self.run_fill("apply", {"item1": "1.0"}, cart_id=cart)["status"],
                         "applied")
        self.assertEqual(self.comp(901, "Tub/Shower Fixtures and Valve")["description"],
                         "Brand- Otherbrand Co\nModel- OB-200-NODRAIN\nColor- Polished White")
        self.assertEqual(self.memory(), {(tc.USER_A, self.KEY): 8880618})
        self.assertEqual({m for m, _ in self.fp.methods()}, {"GET", "PUT"})    # never POST

    def test_memory_only_after_verified_apply_and_used_next_plan(self):
        cart = self.ambiguous_cart()
        # dry run: recorded, nothing remembered
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "dry_run"}):
            self.assertEqual(self.run_fill("apply", {"item1": "1.2"}, cart_id=cart)["status"],
                             "dry_run")
        self.assertEqual(self.memory(), {})
        # refused by the gate: nothing remembered
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "test_customer_only",
                                          "FIELDPULSE_TEST_CUSTOMER_ID": "999"}):
            self.assertEqual(self.run_fill("apply", {"item1": "1.2"}, cart_id=cart)["status"],
                             "refused")
        self.assertEqual(self.memory(), {})
        # written but the read-back differs (unverified): nothing remembered
        def drift(e):
            e["line_items"][1]["line_components"][2]["description"] = "FieldPulse ate it"
        self.fp.after_put = drift
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"}, cart_id=cart)["status"],
                         "attention")
        self.fp.after_put = None
        self.assertEqual(self.rec(cart)["applied"]["status"], "differs")
        self.assertEqual(self.memory(), {})
        # A fresh estimate + a verified Apply: remembered.
        self.fp.estimates.clear()
        self.fp.add(estimate(901, CID_INT))
        self.db.carts.pop(cart)
        cart = self.ambiguous_cart()
        self.assertEqual(self.run_fill("apply", {"item1": "1.2"}, cart_id=cart)["status"],
                         "applied")
        self.assertEqual(self.memory(), {(tc.USER_A, self.KEY): 8880607})
        # Next cart, same products: placed like last time, zero picks.
        self.fp.estimates.clear()
        self.fp.add(estimate(901, CID_INT))
        nxt = self.new_cart(types=("Faucet", "Faucet"))
        self.cart(nxt)["parsed"]["items"][1]["room"] = "Upstairs"
        self.assertEqual(self.run_fill("plan", cart_id=nxt)["status"], "preview")
        plan = self.rec(nxt)["plan"]
        self.assertEqual(plan["ambiguous"], [])
        m = next(x for x in plan["matched"] if x["product"]["ref"] == "item1")
        self.assertEqual((m["title"], m["flags"][0]), ("Faucet - Kitchen", "remembered"))
        self.assertEqual(plan["memory"], {self.KEY: 8880607})
        # Apply uses the plan's stored memory, not a fresh read (memory changed meanwhile).
        self.db.memory[(tc.USER_A, self.KEY)] = 8880618
        self.assertEqual(self.run_fill("apply", cart_id=nxt)["status"], "applied")
        self.assertEqual(self.comp(901, "Faucet - Kitchen")["description"],
                         "Brand- Otherbrand Co\nModel- OB-200-NODRAIN\nColor- Polished White")
        # Another user has no memory.
        self.assertEqual(self.db.get_fill_memory("user_other", [self.KEY]), {})

    def test_matched_row_moved_by_user_route_worker_and_memory(self):
        cart = self.ambiguous_cart()                    # item0 matched on 1.1, item1 "Which line?"
        url = f"/carts/{cart}/fill/apply"
        b = lambda ch: self.screen_body("apply", cart, choices=ch)  # noqa: E731
        self.assertEqual(self.post(url, body=b({"item0": "2.0"}))[0], 400)       # adjustment
        self.assertEqual(self.post(url, body=b({"item0": "0.0", "item1": "0.0"}))[0], 400)
        # Moving item0 frees 1.1, so item1 may take it in the same Apply.
        code, _ = self.post(url, body=b({"item0": "1.0", "item1": "1.1"}))
        self.assertEqual(code, 202)
        out = self.run_fill("apply", {"item0": "1.0", "item1": "1.1"}, cart_id=cart)
        self.assertEqual(out["status"], "applied")
        self.assertEqual(self.comp(901, "Tub/Shower Fixtures and Valve")["description"],
                         "Brand- Testbrand\nModel- TB-100\nColor- White")
        self.assertEqual(self.comp(901, "Faucet - Bathroom")["description"],
                         "Brand- Otherbrand Co\nModel- OB-200-NODRAIN\nColor- Polished White")
        mem = self.memory()
        self.assertEqual(mem[(tc.USER_A, self.KEY)], 8880612)
        self.assertEqual(mem[(tc.USER_A, "testbrand|tb 100")], 8880618)    # moved row = user pick

    def test_no_picks_payload_unchanged_and_plain_message(self):
        cart = self.ambiguous_cart()
        msg = self.rec(cart)["message"]
        self.assertEqual(msg, "Preview ready: 1 line to fill; 1 product needs you to pick its "
                              "line (skipped if you don't). Nothing is changed until you press "
                              "Apply.")
        self.assertEqual(self.post(f"/carts/{cart}/fill/apply",
                                   body=self.screen_body("apply", cart, choices={}))[0], 202)
        self.assertEqual(self.sends[-1][3], {})
        self.assertEqual(self.run_fill("apply", {}, cart_id=cart)["status"], "applied")
        self.assertEqual(self.memory(), {})                 # no user pick -> nothing stored

    def test_preview_message_counts_only_real_decisions(self):
        m = fs._preview_message
        self.assertEqual(m({"change_count": 2, "ambiguous": [{"candidates": []}]}),
                         "Preview ready: 2 lines to fill; 1 product has no suggested line and "
                         "will be skipped unless you pick one. Apply works without any picks. "
                         "Nothing is changed until you press Apply.")
        self.assertEqual(m({"change_count": 1, "ambiguous": []}),
                         "Preview ready: 1 line to fill. Apply works without any picks. "
                         "Nothing is changed until you press Apply.")
        t = m({"change_count": 0, "ambiguous": [{"candidates": [{"key": "1.1"}]},
                                                {"candidates": [{"key": "1.1"}]},
                                                {"candidates": []}, {"candidates": []}]})
        self.assertIn("2 products need you to pick their line", t)
        self.assertIn("2 products have no suggested line", t)
        self.assertNotIn("without any picks", t)

    def test_memory_read_failure_falls_back_to_type(self):
        with mock.patch.object(self.db, "get_fill_memory", side_effect=RuntimeError("db")):
            cart = self.ambiguous_cart()
        self.assertEqual(self.rec(cart)["plan"]["memory"], {})


class TestR6ContentRule(Base):
    """R6 (AITEST 2026-11-23): the QuickBooks sync bumps updated_at after a verified Apply.
    Undo / Check again ask "did anyone change the CONTENT", not "was it touched"."""

    def applied(self, status=ef.ACCEPTED_STATUS):
        self.fp.add(estimate(901, CID_INT, status=status))
        self.run_fill("plan")
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.assertIsInstance(self.rec()["applied"]["written"], dict)
        self.n_puts = len(self.fp.puts())

    def sync_bump(self):
        self.stored().update(updated_at="2026-11-23 18:00:00", qbo_sync_token="42",
                             cost_total="1.00")

    def assert_undo_refused(self, what):
        out = self.run_fill("undo")
        self.assertEqual(out["status"], "attention")
        self.assertEqual(len(self.fp.puts()), self.n_puts)            # nothing written
        msg = self.rec()["error"]
        self.assertIn(what, msg)
        self.assertTrue(any(what in c for c in self.rec()["applied"]["edited_changes"]))
        self.assertTrue(msg.startswith("The estimate was edited after the app changed it ("))
        f = self.detail()["fill"]
        self.assertEqual(f["applied"]["status"], "edited")
        self.assertFalse(f["can_undo"])
        self.assertTrue(f["fix_by_hand"])
        self.assertTrue(any(what in c for c in f["applied"]["edited_changes"]))
        self.assertIn(what, f["error"])                                # shown on the card

    def test_written_is_the_verified_read_back(self):
        self.applied()
        self.assertTrue(ef.bodies_match(self.rec()["applied"]["written"]["body"],
                                        ef.build_put_body(self.stored())))
        self.assertEqual(ef.content_changes(self.rec()["applied"]["written"], self.stored()), [])

    def test_sync_bump_check_again_keeps_applied_then_undo_works(self):
        self.applied()
        self.sync_bump()
        self.run_fill("plan")
        f = self.detail()["fill"]
        self.assertEqual(f["applied"]["status"], "applied")
        self.assertTrue(f["verified"])
        self.assertTrue(f["can_undo"])
        self.assertFalse(f["fix_by_hand"])
        self.assertNotIn("edited_since", self.rec()["applied"])
        self.assertEqual(self.post(f"/carts/{self.c1}/fill/undo",
                                   body=self.screen_body("undo"))[0], 202)
        out = self.run_fill("undo")
        self.assertEqual(out["status"], "preview")
        self.assertEqual(self.rec()["message"], fs.FILL_UNDONE)
        self.assertEqual(self.fp.puts()[-1], ef.build_put_body(
            estimate(901, CID_INT)))                                    # the saved copy
        self.assertEqual([v["reason"] for v in self.db.snapshots.values()],
                         ["before_apply", "before_undo"])

    def test_sync_bump_then_undo_without_check_again(self):
        self.applied()
        self.sync_bump()
        self.assertEqual(self.run_fill("undo")["status"], "preview")
        self.assertEqual(self.rec()["message"], fs.FILL_UNDONE)

    def test_status_change_sent_to_accepted_refused_and_named(self):
        self.applied(status=ef.SENT_STATUS)
        self.stored().update(status_id=ef.ACCEPTED_STATUS, updated_at="2026-11-23 18:00:00")
        self.assert_undo_refused("the status changed (Sent → Accepted)")

    def test_description_change_refused(self):
        self.applied()
        self.sync_bump()
        self.comp(901, "Faucet - Bathroom")["description"] = "Mike rewrote this"
        self.assert_undo_refused("the Faucet - Bathroom line's text changed")

    def test_unit_cost_change_refused(self):
        self.applied()
        self.comp(901, "Faucet - Bathroom")["unit_cost"] = "1.00"
        self.assert_undo_refused("the Faucet - Bathroom line's my price changed")

    def test_unit_price_change_refused(self):
        self.applied()
        self.comp(901, "Plumbing")["unit_price"] = "1.00"
        self.assert_undo_refused("the Plumbing line's price changed ($1800.00 → $1.00)")

    def test_line_count_change_refused(self):
        self.applied()
        self.stored()["line_items"][1]["line_components"].pop()
        self.assert_undo_refused("a line was added to or removed from the Mechanicals / "
                                 "Subcontracts group")

    def test_check_again_content_change_marks_edited_and_names_it(self):
        self.applied()
        self.stored().update(status_id=ef.SENT_STATUS, updated_at="2026-11-23 18:00:00")
        self.run_fill("plan")
        f = self.detail()["fill"]
        self.assertEqual(f["applied"]["status"], "edited")
        self.assertFalse(f["can_undo"])
        self.assertTrue(f["fix_by_hand"])
        self.assertIn("the status changed (Accepted → Sent)", f["message"])
        self.assertEqual(f["applied"]["edited_changes"], ["the status changed (Accepted → Sent)"])
        # Never offered again, even once the content is back.
        self.stored()["status_id"] = ef.ACCEPTED_STATUS
        self.run_fill("plan")
        self.assertFalse(self.detail()["fill"]["can_undo"])

    def test_check_again_deleted_estimate_named(self):
        self.applied()
        self.stored()["deleted_at"] = "2026-11-23 18:00:00"
        self.run_fill("plan")
        self.assertEqual(self.rec()["applied"]["edited_changes"], ["the estimate was deleted"])
        self.assertEqual(self.rec()["applied"]["status"], "edited")

    def test_old_record_without_written_keeps_the_updated_at_rule(self):
        self.applied()
        self.rec()["applied"].pop("written")
        self.sync_bump()                                    # content unchanged
        out = self.run_fill("undo")
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.rec()["error"], fs.FILL_UNDO_EDITED)
        self.assertEqual(len(self.fp.puts()), self.n_puts)
        self.assertEqual(self.rec()["applied"]["status"], "edited")

    def test_old_record_check_again_keeps_the_updated_at_rule(self):
        self.applied()
        self.rec()["applied"].pop("written")
        self.sync_bump()
        self.run_fill("plan")
        self.assertEqual(self.rec()["applied"]["status"], "edited")
        self.assertIn(fs.FILL_EDITED_SINCE, self.rec()["message"])
        self.assertFalse(self.detail()["fill"]["can_undo"])

    def test_written_only_used_while_status_is_applied(self):
        """A record in another status (e.g. a failed Undo: undo_unclear) keeps updated_at."""
        self.applied()
        a = self.rec()["applied"]
        a["status"] = "undo_unclear"
        self.sync_bump()
        self.assertEqual(self.run_fill("undo")["status"], "attention")
        self.assertEqual(self.rec()["error"], fs.FILL_UNDO_EDITED)
        self.assertEqual(len(self.fp.puts()), self.n_puts)

    # F-136: numeric-looking TEXT is text ("123" -> "00123" is an edit); money stays numeric.
    def test_f136_reference_leading_zeros_refuses_undo(self):
        self.fp.add(estimate(901, CID_INT, reference="123"))
        self.run_fill("plan")
        self.assertEqual(self.run_fill("apply")["status"], "applied")
        self.n_puts = len(self.fp.puts())
        self.stored().update(reference="00123", updated_at="2026-11-23 18:00:00")
        self.assert_undo_refused("the reference changed")
        self.assertEqual(self.stored()["reference"], "00123")          # the edit is kept

    def test_f136_untouched_sku_and_description_check_again_then_undo(self):
        for field, what in (("sku", "the Niche line's item details changed"),
                            ("description", "the Niche line's text changed")):
            with self.subTest(field=field):
                self.setUp()
                est = estimate(901, CID_INT)
                next(c for ln in est["line_items"] for c in ln["line_components"]
                     if c["title"] == "Niche")[field] = "123"
                self.fp.add(est)
                self.run_fill("plan")
                self.assertEqual(self.run_fill("apply")["status"], "applied")
                self.n_puts = len(self.fp.puts())
                self.comp(901, "Niche")[field] = "00123"
                self.run_fill("plan")                                  # Check again
                f = self.detail()["fill"]
                self.assertEqual(f["applied"]["status"], "edited")
                self.assertFalse(f["can_undo"])
                self.assertIn(what, f["applied"]["edited_changes"])
                self.run_fill("undo")
                self.assertEqual(len(self.fp.puts()), self.n_puts)
                self.assertEqual(self.comp(901, "Niche")[field], "00123")

    def test_f136_money_echo_still_not_an_edit(self):
        self.applied()
        self.sync_bump()
        self.comp(901, "Niche")["unit_cost"] = 100                     # "100.00" as a number
        self.comp(901, "Plumbing")["unit_price"] = "1800"
        self.stored()["tax_rate"] = 7
        self.run_fill("plan")
        self.assertTrue(self.detail()["fill"]["can_undo"])
        self.assertEqual(self.run_fill("undo")["status"], "preview")
        self.assertEqual(self.rec()["message"], fs.FILL_UNDONE)

    # F-137: direct Undo on a deleted / gone estimate marks the record edited at once.
    def test_f137_direct_undo_on_deleted_or_missing_estimate(self):
        for how in ("soft", "404"):
            with self.subTest(how=how):
                self.setUp()
                self.applied()
                if how == "soft":
                    self.stored()["deleted_at"] = "2026-11-23 18:00:00"
                else:
                    del self.fp.estimates[901]
                out = self.run_fill("undo")
                self.assertEqual(out["status"], "attention")
                self.assertEqual(len(self.fp.puts()), self.n_puts)     # nothing written
                a = self.rec()["applied"]
                self.assertEqual(a["status"], "edited")
                self.assertIsNone(a["after_updated_at"])
                self.assertEqual(a["edited_changes"], ["the estimate was deleted"])
                self.assertEqual(self.rec()["error"], fs.FILL_UNDO_GONE)
                f = self.detail()["fill"]
                self.assertFalse(f["verified"])
                self.assertFalse(f["can_undo"])
                self.assertTrue(f["fix_by_hand"])
                # A second Undo has nothing to undo; still no PUT.
                self.run_fill("undo")
                self.assertEqual(len(self.fp.puts()), self.n_puts)

    def test_differs_apply_stores_no_written(self):
        self.fp.add(estimate(901, CID_INT))
        self.run_fill("plan")
        self.fp.after_put = lambda e: e["line_items"][1]["line_components"][1].update(
            description="trimmed by FieldPulse")
        self.run_fill("apply")
        self.assertEqual(self.rec()["applied"]["status"], "differs")
        self.assertNotIn("written", self.rec()["applied"])


if __name__ == "__main__":
    unittest.main()
