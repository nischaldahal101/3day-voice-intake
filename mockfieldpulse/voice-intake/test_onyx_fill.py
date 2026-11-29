"""Stage O2: an Onyx vendor document FILLS the customer's existing FieldPulse estimate with the
SAME engine as a Ferguson cart (fieldpulse_sync.fill_document_estimate: plan / apply / undo),
the /documents/<id>/fill routes (Apply / Undo admin-only), the delete guard and the worker's
plan trigger. Offline: no network, no Postgres, no Redis (test_cart_send's FakeFieldPulse +
test_carts' FakeCartDB, extended with the vendor document rows). All data is MADE UP.

Run: /tmp/vi-o1/bin/python -m unittest test_onyx_fill
"""

import copy
import json
import os
import unittest
from unittest import mock

import test_cart_send as tcs  # noqa: F401  (env scrub, network block, cart test fakes)
import test_carts as tc  # noqa: E402
from test_onyx_order import item, kit, raw_onyx  # noqa: E402

import documents_panel as dp  # noqa: E402
import estimate_fill as ef  # noqa: E402
import fieldpulse_sync as fs  # noqa: E402
import onyx_order  # noqa: E402

DOC = "doc_0000000000a1"
CID = tcs.CID          # "101"
EST = 901
ADMIN, MEMBER = "user_admin_test", "user_member_test"


def onyx_result(job_name="Testerson", mismatch=False):
    r = onyx_order.read(raw_onyx(kits=[kit(1234.56, base={
        "size": '36" x 36"', "color": "Glacier", "finish": "Gloss Smooth", "curb": "Mid Height",
        "drain": "Center Drain"}, walls={"height": '75 1/4"', "color": "Mist", "style": "Shiplap"})],
        items=[item("Mist Gloss Smooth Liberty Corner Caddy", 77.70, color="Mist")],
        total=1312.26), job_name, "1234567")
    checks = list(r["checks"])
    if mismatch:
        checks.append({"level": "warn", "code": "job_name_mismatch",
                       "message": "The document's job name does not contain the customer's last name."})
    return {"vendor": "Onyx", "document_type": "order", "document_number": "1234567",
            "document_date": None, "job_name": job_name, "lines": r["lines"],
            "totals": {"subtotal": None, "tax": None, "freight": None, "total": 1312.26},
            "checks": checks, "onyx": r["onyx"]}


def doc_row(doc_id=DOC, customer=CID, result=None, status="done"):
    return {"id": doc_id, "status": status, "customer_id": customer,
            "customer": {"id": customer, "display_name": "Pat Testerson"},
            "filename": "Made up order.pdf", "file_key": f"vendor-docs/{doc_id}.pdf",
            "file_size": 1000, "result": result if result is not None else onyx_result(),
            "error": None, "stuck": False, "estimate_fill": None,
            "created_at": "2026-11-28T10:00:00+00:00", "updated_at": "2026-11-28T10:00:00+00:00"}


class FakeDocStore(tc.FakeCartDB):
    """FakeCartDB (leases, snapshots, memory) + jobs.py's vendor document fill rules."""

    def __init__(self, base):
        self.__dict__.update(base.__dict__)       # the same carts / leases / snapshots
        self.docs = {}
        self.queued = []

    def get_vendor_document(self, doc_id):
        d = self.docs.get(doc_id)
        return copy.deepcopy(d) if d else None

    def set_document_fill(self, doc_id, record, started_at):
        d = self.docs.get(doc_id)
        if not d:
            return False
        new = json.loads(json.dumps(record))
        old = d.get("estimate_fill") or {}
        pend = old.get("pending")
        if isinstance(pend, dict) and str(pend.get("at") or "") > str(started_at or ""):
            new.update(pending=pend, chosen_estimate_id=old.get("chosen_estimate_id"))
        d["estimate_fill"] = new
        return True

    def set_document_fill_pending(self, doc_id, pending, chosen_estimate_id=tc.FakeCartDB._UNSET):
        d = self.docs.get(doc_id)
        if not d:
            return False
        rec = dict(d.get("estimate_fill") or {})
        rec["pending"] = json.loads(json.dumps(pending))
        if chosen_estimate_id is not tc.FakeCartDB._UNSET:
            rec["chosen_estimate_id"] = chosen_estimate_id
        d["estimate_fill"] = rec
        return True

    def delete_vendor_document(self, doc_id, unresolved=()):
        d = self.docs.get(doc_id)
        if d is None:
            return None
        rec = d.get("estimate_fill") or {}
        pending = rec.get("pending") if isinstance(rec.get("pending"), dict) else None
        applied = rec.get("applied")
        if f"doc:{doc_id}" in (self.leases or {}) or (pending and dp.fill_panel.fresh(pending.get("at"))):
            return {"deleted": False, "document": d, "reason": "busy", "fill_busy": True}
        if isinstance(applied, dict) and applied.get("status") in unresolved:
            return {"deleted": False, "document": d, "reason": "unresolved", "fill_busy": True}
        del self.docs[doc_id]
        return {"deleted": True, "document": d}


class Base(tcs.Base):
    def setUp(self):
        super().setUp()
        self.store = FakeDocStore(self.db)
        self.store.docs[DOC] = doc_row()
        p = mock.patch.object(fs, "_STORE", self.store)
        p.start()
        self.addCleanup(p.stop)
        for name in ("get_vendor_document", "set_document_fill_pending", "delete_vendor_document"):
            p = mock.patch.object(dp.jobs, name, getattr(self.store, name), create=True)
            p.start()
            self.addCleanup(p.stop)
        self.doc_jobs = []
        p = mock.patch.object(dp.queue_setup, "enqueue_document_fill", create=True,
                              side_effect=lambda d, a, ch=None, ex=None: self.doc_jobs.append((d, a, ch, ex)))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(dp.storage, "delete_audio", lambda k: None)
        p.start()
        self.addCleanup(p.stop)
        self.fp.add(tcs.estimate(EST, int(CID)))

    def drec(self, doc_id=DOC):
        return self.store.docs[doc_id]["estimate_fill"]

    def dexpect(self, action, doc_id=DOC):
        rec = self.drec(doc_id) or {}
        if action == "apply":
            return {"preview_id": rec.get("preview_id"), "estimate_id": (rec.get("estimate") or {}).get("id")}
        if action == "undo":
            a = rec.get("applied") or {}
            return {"estimate_id": a.get("estimate_id"), "snapshot_id": a.get("snapshot_id")}
        return None

    def dfill(self, action="plan", choices=None, doc_id=DOC, expect="screen"):
        if expect == "screen":
            expect = self.dexpect(action, doc_id)
        return fs.fill_document_estimate(doc_id, action, choices, expect)

    def comps(self, eid=EST):
        return {c["title"]: c for ln in self.fp.estimates[eid]["line_items"]
                for c in ln["line_components"]}

    def as_doc_user(self, user, admin):
        return tc._combined(self.as_user(user), mock.patch.object(
            dp_auth(), "admin_problem", lambda uid: None if admin else "admin_only"))

    def dpost(self, path, user=MEMBER, admin=False, body=None):
        with self.as_doc_user(user, admin):
            r = self.client.post(path, json=body)
        return r.status_code, r.get_json()

    def dget(self, doc_id=DOC):
        with self.as_doc_user(MEMBER, False):
            return self.client.get(f"/documents/{doc_id}").get_json()


def dp_auth():
    import auth
    return auth


class TestEngine(Base):
    def test_plan_is_read_only_kit_and_accessories(self):
        out = self.dfill("plan")
        self.assertEqual((out["status"], out["document_id"]), ("preview", DOC))
        self.assertNotIn("cart_id", out)
        self.assertTrue(all(m == "GET" for m, _ in self.fp.methods()))
        plan = self.drec()["plan"]
        by = {m["product"]["ref"]: m for m in plan["matched"]}
        self.assertEqual(set(by), {"kit0", "accessories"})
        self.assertEqual(by["kit0"]["item_id"], 8880606)
        self.assertEqual(by["accessories"]["item_id"], 8880558)        # never the Niche line
        self.assertEqual(by["kit0"]["new_unit_cost"], "1234.56")
        self.assertIn('Base Size- 36" x 36"', by["kit0"]["new_description"])
        self.assertEqual(plan["memory"], {})
        self.assertEqual(self.db.carts[self.c1].get("estimate_fill"), None)  # carts untouched

    def test_apply_changes_only_text_and_cost_then_undo(self):
        self.dfill("plan")
        before = copy.deepcopy(self.fp.estimates[EST])
        out = self.dfill("apply", {})
        self.assertEqual(out["status"], "applied", out)
        (put,) = self.fp.puts()
        after = self.comps()
        self.assertEqual(ef._dec(after["Onyx/Swan Shower w/base"]["unit_cost"]), ef._dec("1234.56"))
        self.assertTrue(after["Onyx/Swan Shower w/base"]["description"].startswith("Base Size- 36"))
        self.assertEqual(ef._dec(after["Onyx Corner Seat / Accessories"]["unit_cost"]), ef._dec("77.70"))
        old = {c["title"]: c for ln in before["line_items"] for c in ln["line_components"]}
        for title, c in after.items():
            for k in ("unit_price", "quantity", "title", "item_id", "price_update_method"):
                self.assertEqual(c.get(k), old[title].get(k), (title, k))
            if title not in ("Onyx/Swan Shower w/base", "Onyx Corner Seat / Accessories"):
                self.assertEqual((c["description"], c["unit_cost"]),
                                 (old[title]["description"], old[title]["unit_cost"]), title)
        self.assertEqual(self.fp.estimates[EST]["total"], before["total"])
        a = self.drec()["applied"]
        snap = self.store.snapshots[a["snapshot_id"]]
        self.assertEqual((snap["user"], snap["cart_id"]), (fs.DOC_FILL_SCOPE, DOC))
        self.assertEqual(self.store.memory, None)            # no line memory for documents
        self.assertEqual(self.dfill("undo")["status"], "preview")
        self.assertEqual(self.comps()["Onyx/Swan Shower w/base"]["unit_cost"],
                         old["Onyx/Swan Shower w/base"]["unit_cost"])
        self.assertEqual(self.drec()["undone"]["status"], "undone")
        self.assertFalse([m for m, _ in self.fp.methods() if m not in ("GET", "PUT")])

    def test_dry_run_and_gate(self):
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "dry_run"}):
            self.dfill("plan")
            self.assertEqual(self.dfill("apply", {})["status"], "dry_run")
        self.assertEqual(self.fp.puts(), [])
        with mock.patch.dict(os.environ, {"FIELDPULSE_CART_WRITE_MODE": "test_customer_only",
                                          "FIELDPULSE_TEST_CUSTOMER_ID": "999"}):
            self.dfill("plan")
            out = self.dfill("apply", {})
        self.assertEqual(out["status"], "refused")
        self.assertEqual(self.fp.puts(), [])
        # FIELDPULSE_WRITE_MODE rules when the cart override is unset (consultations unaffected).
        with mock.patch.dict(os.environ, {"FIELDPULSE_WRITE_MODE": "dry_run"}):
            os.environ.pop("FIELDPULSE_CART_WRITE_MODE", None)
            self.dfill("plan")
            self.assertEqual(self.dfill("apply", {})["status"], "dry_run")

    def test_refusals_without_fieldpulse_io(self):
        cases = {
            "non_onyx": doc_row("doc_0000000000b1", result={"vendor": "Ferguson", "lines": [{"name": "x"}],
                                                             "checks": [], "totals": {}}),
            "mock_customer": doc_row("doc_0000000000b2", customer="cust_123"),
            "not_read": doc_row("doc_0000000000b3", status="processing"),
            "no_customer": doc_row("doc_0000000000b4", customer=None),
        }
        for name, row in cases.items():
            with self.subTest(name):
                self.store.docs[row["id"]] = row
                self.fp.calls.clear()
                out = self.dfill("plan", doc_id=row["id"])
                self.assertEqual(out["status"], "refused", out)
                self.assertEqual(self.fp.calls, [])
        self.assertEqual(self.dfill("plan", doc_id="doc_00000000ffff", expect=None)["status"],
                         "skipped")

    def test_document_lease_and_shared_estimate_lease(self):
        self.store.leases = {f"doc:{DOC}": "someone"}
        clock = iter(range(0, 10_000, 30))
        with mock.patch("time.monotonic", lambda: next(clock)):
            self.assertEqual(self.dfill("plan")["status"], "busy")
        self.store.leases = {}
        self.dfill("plan")
        self.store.leases = {f"est:{EST}": "a cart job"}
        self.assertEqual(self.dfill("apply", {})["status"], "attention")
        self.assertEqual(self.fp.puts(), [])

    def test_cart_and_document_fill_independently(self):
        self.run_fill("plan")
        self.dfill("plan")
        self.assertIn("preview_id", self.rec())
        self.assertNotEqual(self.rec()["preview_id"], self.drec()["preview_id"])

    def test_deleted_before_put_sends_nothing(self):
        self.dfill("plan")
        real = self.store.set_document_fill

        def vanish(doc_id, rec, started):
            if rec.get("state") == "applying":
                self.store.docs.pop(doc_id, None)
            return real(doc_id, rec, started)
        with mock.patch.object(self.store, "set_document_fill", side_effect=vanish):
            out = self.dfill("apply", {})
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(self.fp.puts(), [])


class TestRound2(Base):
    MIKES = ("Base Size- 48 x 36\nBase Height- High\nBase Color- Customer approved Sand\nDrain- Left\n"
             "Wall Style- Keep existing tile\nWall Height- 96 inches\nWall Color- Match existing")

    def set_shower_text(self, text):
        for ln in self.fp.estimates[EST]["line_items"]:
            for c in ln["line_components"]:
                if c["title"] == "Onyx/Swan Shower w/base":
                    c["description"] = text
        self.fp.estimates[EST]["updated_at"] = "2026-11-28 09:%02d:00" % (len(self.fp.calls) % 60)

    def shower(self):
        return self.comps()["Onyx/Swan Shower w/base"]["description"]

    def test_f140_hand_filled_form_survives_apply(self):
        self.set_shower_text(self.MIKES)
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertIn("kept_text", m["flags"])
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        self.assertTrue(self.shower().startswith(self.MIKES + "\n\n"))
        self.assertIn('Base Size- 36" x 36"', self.shower())

    def test_f142_undo_then_apply_again_same_text_is_a_noop_for_text(self):
        self.dfill("plan")
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        block = self.shower()
        self.assertEqual(self.dfill("undo")["status"], "preview")
        self.assertNotEqual(self.shower(), block)                 # the template is back
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        self.assertEqual(self.shower(), block)                    # same text, nothing doubled
        # Check again on the filled line: its text is unchanged (no-op), no second block.
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertEqual((m["description_changes"], m["flags"]), (False, ["already_filled"]))

    def test_f142_changed_pdf_appends_second_block_with_kept_text(self):
        """The accepted trade-off: no ownership record, so a changed PDF on a line filled
        earlier appends (kept_text), it never replaces."""
        self.dfill("plan")
        self.dfill("apply", {})
        first = self.shower()
        r = onyx_result()
        r["onyx"]["kits"][0]["base"]["size"] = '60" x 32"'
        self.store.docs[DOC]["result"] = r
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertIn("kept_text", m["flags"])
        self.assertTrue(m["new_description"].startswith(first + "\n\n"))
        self.assertIn('Base Size- 60" x 32"', m["new_description"])
        self.assertNotIn("our_texts", self.drec()["applied"])
        self.assertNotIn("ours", self.drec()["plan"])

    TEMPLATE = ("Base Size- L x W\nBase Height- Low, Mid, High\nBase Color-\nDrain- LH, RH, center\n"
                "Wall Style-\nWall Height-\nWall Color-")

    def kit_row(self):
        return next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")

    def test_f143_exact_template_replaced_through_apply(self):
        for text in (self.TEMPLATE, self.TEMPLATE.replace("\n", "\r\n"), self.TEMPLATE.replace("\n", "  \n")):
            with self.subTest(text=repr(text[:30])):
                self.set_shower_text(text)
                self.dfill("plan")
                self.assertNotIn("kept_text", self.kit_row()["flags"])
                self.assertEqual(self.dfill("apply", {})["status"], "applied")
                self.assertTrue(self.shower().startswith('Base Size- 36" x 36"'))
                self.assertNotIn("L x W", self.shower())
                self.dfill("undo")

    def test_f143_real_drain_coordinates_survive_apply(self):
        text = self.TEMPLATE.replace("Drain- LH, RH, center", "Drain- Left/rear")
        self.set_shower_text(text)
        self.dfill("plan")
        self.assertIn("kept_text", self.kit_row()["flags"])
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        (put,) = self.fp.puts()
        sent = next(c for ln in put["line_items"] for c in ln["line_components"]
                    if c["title"] == "Onyx/Swan Shower w/base")["description"]
        self.assertTrue(sent.startswith(text + "\n\n"))
        self.assertIn("Drain- Left/rear", self.shower())

    def test_f143_narrowed_or_real_answers_kept(self):
        for text in ("Drain- LH", "Base Height- Low, Mid", "Base Height- Mid, Low, High",
                     "Base Size- 60x36", "Base Height - Low Profile"):
            with self.subTest(text=text):
                self.set_shower_text(text)
                self.dfill("plan")
                row = self.kit_row()
                self.assertIn("kept_text", row["flags"])
                self.assertTrue(row["new_description"].startswith(text + "\n\n"))

    def test_f144_label_word_note_survives_apply(self):
        text = self.TEMPLATE + "\nNo wall trim"
        self.set_shower_text(text)
        self.dfill("plan")
        self.assertIn("kept_text", self.kit_row()["flags"])
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        (put,) = self.fp.puts()
        sent = next(c for ln in put["line_items"] for c in ln["line_components"]
                    if c["title"] == "Onyx/Swan Shower w/base")["description"]
        self.assertTrue(sent.startswith(text + "\n\n"))
        self.assertIn("No wall trim", self.shower())

    def test_f144_old_labels_only_forms_replaced_through_apply(self):
        for text in ("Base Height - \nWalls Style - \nWalls Color - \nWalls Height -",
                     "Base Height - \r\nBase Color-\r\nWalls Style - \r\nWalls Color - \r\nWalls Height -  "):
            with self.subTest(text=repr(text)):
                self.set_shower_text(text)
                self.dfill("plan")
                self.assertNotIn("kept_text", self.kit_row()["flags"])
                self.assertEqual(self.dfill("apply", {})["status"], "applied")
                self.assertTrue(self.shower().startswith('Base Size- 36" x 36"'))
                self.assertNotIn("Walls", self.shower())
                self.dfill("undo")

    def test_f140_hand_edit_to_an_app_block_kept(self):
        self.dfill("plan")
        self.dfill("apply", {})
        self.set_shower_text(self.shower().replace("Drain- Center", "Drain- Left (Mike moved it)"))
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertIn("kept_text", m["flags"])
        self.assertIn("Drain- Left (Mike moved it)", m["new_description"])

    def test_f141_long_accessory_list_end_to_end(self):
        items = [item(f"Accessory {i:02d} Liberty Custom Shower Wall Trim Molding Extension", 10.0,
                      item_no=f"#61{i:05d}") for i in range(1, 36)]
        r = onyx_order.read(raw_onyx(kits=[], items=items), "Testerson", "1234567")
        self.store.docs[DOC]["result"] = dict(onyx_result(), lines=r["lines"], onyx=r["onyx"])
        self.dfill("plan")
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        (put,) = self.fp.puts()
        sent = next(c for ln in put["line_items"] for c in ln["line_components"]
                    if c["title"] == "Onyx Corner Seat / Accessories")
        self.assertEqual(sent["description"].count("\n- "), 35)
        self.assertIn("Accessory 35", sent["description"])
        self.assertEqual(ef._dec(sent["unit_cost"]), ef._dec("350.00"))


class TestRoutes(Base):
    def test_check_again_any_user_queues_plan(self):
        code, out = self.dpost(f"/documents/{DOC}/fill")
        self.assertEqual((code, out["action"]), (202, "plan"))
        self.assertEqual(self.doc_jobs, [(DOC, "plan", None, None)])
        self.assertEqual(self.drec()["pending"]["action"], "plan")
        code, out = self.dpost(f"/documents/{DOC}/fill")
        self.assertEqual(code, 409)                              # busy (pending < 5 min)
        self.assertIn("document", out["error"])

    def test_apply_and_undo_admin_only(self):
        self.dfill("plan")
        body = {"choices": {}, **self.dexpect("apply")}
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", body=body)
        self.assertEqual((code, out["error"]), (403, "admin_only"))
        self.assertEqual(self.doc_jobs, [])
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", user=ADMIN, admin=True, body=body)
        self.assertEqual(code, 202, out)
        self.assertEqual(self.doc_jobs[-1][3], self.dexpect("apply") | {})
        code, _ = self.dpost(f"/documents/{DOC}/fill/undo", body={"estimate_id": 1, "snapshot_id": 1})
        self.assertEqual(code, 403)

    def test_apply_409_rules(self):
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", user=ADMIN, admin=True,
                               body={"choices": {}})
        self.assertEqual(code, 409)                              # no preview yet
        self.dfill("plan")
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", user=ADMIN, admin=True,
                               body={"choices": {}, "preview_id": "stale", "estimate_id": EST})
        self.assertEqual((code, out["error"]), (409, dp.fill_panel.REVIEW_NOTE))
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", user=ADMIN, admin=True,
                               body={"choices": {"kit0": "9.9"}, **self.dexpect("apply")})
        self.assertEqual(code, 400)
        code, _ = self.dpost(f"/documents/{DOC}/fill/undo", user=ADMIN, admin=True,
                             body={"estimate_id": EST, "snapshot_id": 1})
        self.assertEqual(code, 409)                              # nothing to undo
        code, _ = self.dpost(f"/documents/{DOC}/fill/bogus", user=ADMIN, admin=True)
        self.assertEqual(code, 404)
        self.assertEqual(self.doc_jobs, [])

    def test_non_onyx_and_unknown(self):
        self.store.docs["doc_0000000000c1"] = doc_row("doc_0000000000c1", result={
            "vendor": "Ferguson", "lines": [], "checks": [], "totals": {}})
        code, out = self.dpost("/documents/doc_0000000000c1/fill")
        self.assertEqual(code, 409)
        code, _ = self.dpost("/documents/doc_00000000ffff/fill")
        self.assertEqual(code, 404)
        self.store.docs["doc_0000000000c2"] = doc_row("doc_0000000000c2", customer="cust_9")
        code, out = self.dpost("/documents/doc_0000000000c2/fill")
        self.assertEqual(code, 409)
        self.assertEqual(self.doc_jobs, [])

    def test_choose_estimate(self):
        self.fp.add(tcs.estimate(902, int(CID)))           # two accepted -> "Which estimate?"
        self.dfill("plan")
        self.assertEqual(self.drec()["state"], "needs_estimate")
        code, _ = self.dpost(f"/documents/{DOC}/fill/estimate", body={"estimate_id": 12345})
        self.assertEqual(code, 400)
        code, _ = self.dpost(f"/documents/{DOC}/fill/estimate", body={"estimate_id": 902})
        self.assertEqual(code, 202)
        self.assertEqual(self.drec()["chosen_estimate_id"], 902)

    def test_detail_fill_fields_and_job_name_warning(self):
        self.store.docs[DOC]["result"] = onyx_result(mismatch=True)
        d = self.dget()
        self.assertTrue(d["fill_eligible"])
        self.assertIn("job name", d["job_name_warning"])
        self.assertTrue(d["fill"]["can_check"])
        self.store.docs["doc_0000000000d1"] = doc_row("doc_0000000000d1", result={
            "vendor": "Ferguson", "lines": [], "checks": [], "totals": {}})
        plain = self.dget("doc_0000000000d1")
        for k in ("fill", "fill_eligible", "job_name_warning"):
            self.assertNotIn(k, plain)

    def test_delete_blocked_while_busy_or_unresolved(self):
        self.dpost(f"/documents/{DOC}/fill")                  # pending (< 5 min)
        with self.as_doc_user(ADMIN, True):
            r = self.client.delete(f"/documents/{DOC}")
        self.assertEqual(r.status_code, 409)
        self.store.docs[DOC]["estimate_fill"] = {"applied": {"status": "sending"}}
        with self.as_doc_user(ADMIN, True):
            r = self.client.delete(f"/documents/{DOC}")
        self.assertEqual(r.status_code, 409)
        self.store.docs[DOC]["estimate_fill"] = {"applied": {"status": "applied"}}
        with self.as_doc_user(ADMIN, True):
            r = self.client.delete(f"/documents/{DOC}")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(DOC, self.store.docs)


class TestWorkerTrigger(Base):
    def test_plan_queued_only_for_fillable_onyx(self):
        self.assertTrue(dp.queue_fill_plan(self.store.get_vendor_document(DOC)))
        self.assertEqual(self.doc_jobs[-1][:2], (DOC, "plan"))
        self.doc_jobs.clear()
        for row in (doc_row("doc_0000000000e1", result={"vendor": "Ferguson", "lines": [{"name": "x"}],
                                                        "checks": [], "totals": {}}),
                    doc_row("doc_0000000000e2", customer="cust_1"),
                    doc_row("doc_0000000000e3", result=dict(onyx_result(), lines=[]))):
            self.store.docs[row["id"]] = row
            self.assertFalse(dp.queue_fill_plan(row))
        self.assertFalse(dp.queue_fill_plan(None))
        self.assertEqual(self.doc_jobs, [])

    def test_queue_failure_is_best_effort(self):
        with mock.patch.object(dp.queue_setup, "enqueue_document_fill", create=True,
                               side_effect=ConnectionError("redis down")):
            self.assertFalse(dp.queue_fill_plan(self.store.get_vendor_document(DOC)))
        self.assertIsNone(self.drec()["pending"])

    def test_worker_job_calls_engine(self):
        import worker
        with mock.patch.object(worker.fieldpulse_sync, "fill_document_estimate",
                               return_value={"status": "preview"}) as f:
            self.assertEqual(worker.fill_document_estimate(DOC, "plan"), "preview")
        f.assert_called_once_with(DOC, "plan", None, None)


if __name__ == "__main__":
    unittest.main()
