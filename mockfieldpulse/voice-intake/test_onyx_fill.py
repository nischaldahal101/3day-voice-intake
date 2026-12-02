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
        self.fills = {}

    def get_vendor_document(self, doc_id):
        d = self.docs.get(doc_id)
        return copy.deepcopy(d) if d else None

    def update_vendor_document(self, doc_id, status, result=None, error=None):
        """jobs.update_vendor_document: "done" bumps the customer's source_rev in the SAME
        write (F-150)."""
        d = self.docs.get(doc_id)
        if d is None:
            return None
        was_done = d.get("status") == "done"
        d["status"] = status
        if result is not None:
            d["result"] = result
        if (status == "done" or was_done) and d.get("customer_id"):     # F-150 / F-153
            self.bump_customer_source(d["customer_id"])
        return copy.deepcopy(d)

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

    # --- O3: customer-level fill record + removed items (jobs.vendor_customer_fills) ---------
    def list_customer_vendor_documents(self, customer_id, limit=500):
        rows = sorted((d for d in self.docs.values() if d.get("customer_id") == str(customer_id)),
                      key=lambda d: (d["created_at"], d["id"]))
        return copy.deepcopy(rows[:limit])

    def get_vendor_material_list(self, customer_id):
        return None

    def get_customer_fill(self, customer_id):
        f = self.fills.get(str(customer_id)) or {}
        return {"customer_id": str(customer_id), "estimate_fill": copy.deepcopy(f.get("estimate_fill")),
                "removed_items": list(f.get("removed_items") or []), "source_rev": f.get("source_rev", 0)}

    def bump_customer_source(self, customer_id):
        row = self._fill_row(customer_id)
        row["source_rev"] = row.get("source_rev", 0) + 1
        return row["source_rev"]

    def _fill_row(self, customer_id):
        return self.fills.setdefault(str(customer_id), {"estimate_fill": None, "removed_items": []})

    def set_customer_fill(self, customer_id, record, started_at, expect_rev=None):
        row = self._fill_row(customer_id)
        if expect_rev is not None and row.get("source_rev", 0) != expect_rev:
            return False                                    # F-146: same rule as the SQL
        new = json.loads(json.dumps(record))
        pend = (row["estimate_fill"] or {}).get("pending")
        if isinstance(pend, dict) and str(pend.get("at") or "") > str(started_at or ""):
            new.update(pending=pend, chosen_estimate_id=row["estimate_fill"].get("chosen_estimate_id"))
        row["estimate_fill"] = new
        return True

    def set_customer_fill_pending(self, customer_id, pending, chosen_estimate_id=tc.FakeCartDB._UNSET):
        row = self._fill_row(customer_id)
        rec = dict(row["estimate_fill"] or {})
        rec["pending"] = json.loads(json.dumps(pending))
        if chosen_estimate_id is not tc.FakeCartDB._UNSET:
            rec["chosen_estimate_id"] = chosen_estimate_id
        row["estimate_fill"] = rec
        return True

    def set_removed_item(self, customer_id, key, removed):
        row = self._fill_row(customer_id)
        if ((row["estimate_fill"] or {}).get("applied") or {}).get("status") == "sending":
            return None                                     # F-146: same rule as the SQL
        row["source_rev"] = row.get("source_rev", 0) + 1
        row["removed_items"] = [k for k in row["removed_items"] if k != key] + ([key] if removed else [])
        return list(row["removed_items"])

    def delete_vendor_document(self, doc_id, unresolved=()):
        d = self.docs.get(doc_id)
        if d is None:
            return None
        rec = d.get("estimate_fill") or {}
        pending = rec.get("pending") if isinstance(rec.get("pending"), dict) else None
        applied = rec.get("applied")
        crec = (self.fills.get(str(d.get("customer_id"))) or {}).get("estimate_fill") or {}
        cpend = crec.get("pending") if isinstance(crec.get("pending"), dict) else None
        if isinstance(crec.get("applied"), dict) and crec["applied"].get("status") in unresolved:
            applied = crec["applied"]
        if f"vdc:{d.get('customer_id')}" in (self.leases or {}) or \
                (cpend and dp.fill_panel.fresh(cpend.get("at"))):
            return {"deleted": False, "document": d, "reason": "busy", "fill_busy": True}
        if f"doc:{doc_id}" in (self.leases or {}) or (pending and dp.fill_panel.fresh(pending.get("at"))):
            return {"deleted": False, "document": d, "reason": "busy", "fill_busy": True}
        if isinstance(applied, dict) and applied.get("status") in unresolved:
            return {"deleted": False, "document": d, "reason": "unresolved", "fill_busy": True}
        del self.docs[doc_id]
        self.bump_customer_source(d.get("customer_id"))
        return {"deleted": True, "document": d}


class Base(tcs.Base):
    def setUp(self):
        super().setUp()
        self.store = FakeDocStore(self.db)
        self.store.docs[DOC] = doc_row()
        p = mock.patch.object(fs, "_STORE", self.store)
        p.start()
        self.addCleanup(p.stop)
        for name in ("get_vendor_document", "set_document_fill_pending", "delete_vendor_document",
                     "list_customer_vendor_documents", "get_vendor_material_list", "get_customer_fill",
                     "set_customer_fill_pending", "set_removed_item", "bump_customer_source"):
            p = mock.patch.object(dp.jobs, name, getattr(self.store, name), create=True)
            p.start()
            self.addCleanup(p.stop)
        self.doc_jobs = []
        p = mock.patch.object(dp.queue_setup, "enqueue_document_fill", create=True,
                              side_effect=lambda d, a, ch=None, ex=None: self.doc_jobs.append((d, a, ch, ex)))
        p.start()
        self.addCleanup(p.stop)
        self.cust_jobs, self.list_jobs = [], []
        p = mock.patch.object(dp.queue_setup, "enqueue_customer_fill", create=True,
                              side_effect=lambda c, a, ch=None, ex=None: self.cust_jobs.append((c, a, ch, ex)))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(dp.queue_setup, "enqueue_vendor_materials", create=True,
                              side_effect=lambda c, m=False, cu=None: self.list_jobs.append((c, m)))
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

    # O3: the customer-level fill
    def crec(self):
        return (self.store.fills.get(CID) or {}).get("estimate_fill")

    def cexpect(self, action):
        rec = self.crec() or {}
        if action == "apply":
            return {"preview_id": rec.get("preview_id"), "estimate_id": (rec.get("estimate") or {}).get("id")}
        if action == "undo":
            a = rec.get("applied") or {}
            return {"estimate_id": a.get("estimate_id"), "snapshot_id": a.get("snapshot_id")}
        return None

    def cfill(self, action="plan", choices=None, expect="screen"):
        if expect == "screen":
            expect = self.cexpect(action)
        return fs.fill_customer_estimate(CID, action, choices, expect)

    def cget(self):
        with self.as_doc_user(MEMBER, False):
            return self.client.get(f"/documents/customers/{CID}").get_json()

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
        self.set_shower_text(self.shower().replace("Drain- center", "Drain- Left (Mike moved it)"))
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertIn("kept_text", m["flags"])
        self.assertIn("Drain- Left (Mike moved it)", m["new_description"])

    def test_old_center_block_reapplied_appends(self):
        # 2026-12-01 drain tokens: a line filled before ("Drain- Center") is no longer our exact block, so a
        # re-apply keeps it and appends the new block (the accepted F-140 trade-off); nothing breaks.
        self.dfill("plan")
        self.dfill("apply", {})
        old = self.shower().replace("Drain- center", "Drain- Center")
        self.set_shower_text(old)
        self.dfill("plan")
        m = next(m for m in self.drec()["plan"]["matched"] if m["product"]["ref"] == "kit0")
        self.assertIn("kept_text", m["flags"])
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        self.assertTrue(self.shower().startswith(old + "\n\n"))
        self.assertIn("Drain- center", self.shower())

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


class TestDocumentPageO3(Base):
    """O3: the document page no longer offers a new Apply; an earlier O2 record keeps its
    history and Undo."""

    def test_document_routes_point_to_the_customer_page(self):
        for path in (f"/documents/{DOC}/fill", f"/documents/{DOC}/fill/estimate"):
            code, out = self.dpost(path, body={"estimate_id": EST})
            self.assertEqual((code, out["error"]), (409, dp.FILL_ON_CUSTOMER_PAGE))
        code, out = self.dpost(f"/documents/{DOC}/fill/apply", user=ADMIN, admin=True, body={})
        self.assertEqual(code, 409)
        self.assertEqual((self.doc_jobs, self.cust_jobs), ([], []))
        d = self.dget()
        self.assertEqual((d["fill_customer_page"], d["fill_note"]), (CID, dp.FILL_ON_CUSTOMER_PAGE))
        self.assertNotIn("fill", d)                        # no earlier record: no card

    def test_earlier_o2_record_history_and_undo_still_work(self):
        self.dfill("plan")
        self.assertEqual(self.dfill("apply", {})["status"], "applied")   # an O2-era Apply
        v = self.dget()["fill"]
        self.assertEqual((v["can_apply"], v["can_check"], v["can_undo"]), (False, False, True))
        self.assertTrue(v["history"])
        code, _ = self.dpost(f"/documents/{DOC}/fill/undo", body=self.dexpect("undo"))
        self.assertEqual(code, 403)                        # admin only
        code, _ = self.dpost(f"/documents/{DOC}/fill/undo", user=ADMIN, admin=True,
                             body=self.dexpect("undo"))
        self.assertEqual(code, 202)
        self.assertEqual(self.doc_jobs[-1][1], "undo")
        self.store.docs[DOC]["estimate_fill"]["pending"] = None
        self.assertEqual(self.dfill("undo")["status"], "preview")

    def test_non_onyx_document_has_no_fill(self):
        self.store.docs["doc_0000000000d1"] = doc_row("doc_0000000000d1", result={
            "vendor": "Ferguson", "lines": [], "checks": [], "totals": {}})
        plain = self.dget("doc_0000000000d1")
        for k in ("fill", "fill_customer_page", "fill_eligible"):
            self.assertNotIn(k, plain)


DOC2 = "doc_0000000000a2"


class TestCustomerFill(Base):
    """O3: one fill per customer from ALL its Onyx documents, minus removed items."""

    def add_second_doc(self, **kw):
        r = onyx_order.read(raw_onyx(kits=[kit(500.0, kit_id="#7000009", number="#1",
                                               base={"size": '48" x 32"'})],
                                     items=[item("Corner Shelf", 20.0, item_no="#6100001")]),
                            kw.get("job_name", "Testerson"), "7654321")
        res = dict(onyx_result(), lines=r["lines"], onyx=r["onyx"], job_name=kw.get("job_name", "Testerson"))
        if kw.get("mismatch"):
            res["checks"] = res["checks"] + [{"level": "warn", "code": "job_name_mismatch",
                                              "message": "The job name does not match."}]
        row = doc_row(DOC2, result=res)
        row["created_at"] = "2026-11-29T10:00:00+00:00"
        self.store.docs[DOC2] = row

    def test_products_across_documents_and_plan(self):
        self.add_second_doc()
        out = self.cfill("plan")
        self.assertEqual((out["status"], out["customer_id"]), ("preview", CID))
        plan = self.crec()["plan"]
        refs = sorted(m["product"]["ref"] for m in plan["matched"]) + \
            sorted(a["product"]["ref"] for a in plan["ambiguous"])
        self.assertEqual(sorted(refs), ["accessories", "kit0", "kit1"])     # 2 kits, ONE accessories
        acc = next(m for m in plan["matched"] if m["product"]["ref"] == "accessories")
        self.assertEqual(acc["new_unit_cost"], "97.70")                   # 77.70 + 20.00
        self.assertIn("Corner Shelf", acc["new_description"])
        self.assertEqual({a["product"]["ref"] for a in plan["ambiguous"]}, {"kit0", "kit1"})
        self.assertTrue(all(m == "GET" for m, _ in self.fp.methods()))

    def test_removed_items_left_out_of_fill_and_list(self):
        self.add_second_doc()
        doc2 = self.store.docs[DOC2]
        kit_key, shelf_key = f"{DOC2}:0", f"{DOC2}:1"
        code, out = self.dpost(f"/documents/customers/{CID}/items/remove", body={"key": kit_key})
        self.assertEqual((code, out["removed_items"]), (202, [kit_key]))
        self.assertEqual(self.list_jobs[-1], (CID, False))               # automatic list sync
        self.assertEqual(self.cust_jobs[-1][:2], (CID, "plan"))
        self.dpost(f"/documents/customers/{CID}/items/remove", body={"key": shelf_key})
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.cfill("plan")
        plan = self.crec()["plan"]
        refs = {m["product"]["ref"] for m in plan["matched"]} | {a["product"]["ref"] for a in plan["ambiguous"]}
        self.assertEqual(refs, {"kit0", "accessories"})                   # only DOC's kit + caddy
        acc = next(m for m in plan["matched"] if m["product"]["ref"] == "accessories")
        self.assertEqual(acc["new_unit_cost"], "77.70")
        self.assertNotIn("Corner Shelf", acc["new_description"])
        d = self.cget()
        titles = [l["title"] for sec in d["preview"]["sections"] for l in sec["lines"]]
        self.assertNotIn("Corner Shelf", titles)
        self.assertEqual({r["key"] for r in d["preview"]["removed"]}, {kit_key, shelf_key})
        self.assertTrue(all(l["keys"] for sec in d["preview"]["sections"] for l in sec["lines"]))
        self.assertEqual(doc2["result"], self.store.docs[DOC2]["result"])  # document untouched
        # Put back.
        code, out = self.dpost(f"/documents/customers/{CID}/items/restore", body={"key": shelf_key})
        self.assertEqual((code, out["removed_items"]), (202, [kit_key]))
        code, _ = self.dpost(f"/documents/customers/{CID}/items/restore", body={"key": shelf_key})
        self.assertEqual(code, 404)
        for bad in ({"key": "nope"}, {"key": f"{DOC2}:99"}, {}):
            code, _ = self.dpost(f"/documents/customers/{CID}/items/remove", body=bad)
            self.assertIn(code, (400, 404))

    def test_everything_removed_refuses(self):
        for i in range(2):
            self.dpost(f"/documents/customers/{CID}/items/remove", body={"key": f"{DOC}:{i}"})
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.assertEqual(self.cfill("plan")["status"], "refused")
        self.assertEqual(self.crec()["error"], fs.CUSTOMER_ALL_REMOVED)
        self.assertEqual(self.fp.calls, [])

    def test_apply_undo_admin_only_and_409s(self):
        self.cfill("plan")
        body = {"choices": {}, **self.cexpect("apply")}
        base = f"/documents/customers/{CID}/fill"
        self.assertEqual(self.dpost(base + "/apply", body=body)[0], 403)
        code, out = self.dpost(base + "/apply", user=ADMIN, admin=True,
                               body={**body, "preview_id": "stale"})
        self.assertEqual((code, out["error"]), (409, dp.fill_panel.REVIEW_NOTE))
        code, _ = self.dpost(base + "/apply", user=ADMIN, admin=True, body=body)
        self.assertEqual(code, 202)
        self.assertEqual(self.cust_jobs[-1][1], "apply")
        code, out = self.dpost(base)                                    # busy (pending < 5 min)
        self.assertEqual(code, 409)
        self.assertIn("customer", out["error"])
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.assertEqual(self.cfill("apply", {})["status"], "applied")
        self.assertEqual(self.dpost(base + "/undo", body=self.cexpect("undo"))[0], 403)
        self.assertEqual(self.dpost(base + "/undo", user=ADMIN, admin=True, body=self.cexpect("undo"))[0], 202)
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.assertEqual(self.cfill("undo")["status"], "preview")
        a = self.store.snapshots[max(self.store.snapshots)]
        self.assertEqual((a["user"], a["cart_id"]), (fs.DOC_FILL_SCOPE, CID))

    def test_customer_lease_shared_estimate_lease_and_delete_guard(self):
        self.store.leases = {f"vdc:{CID}": "someone"}
        clock = iter(range(0, 10_000, 30))
        with mock.patch("time.monotonic", lambda: next(clock)):
            self.assertEqual(self.cfill("plan")["status"], "busy")
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC}").status_code, 409)
        self.store.leases = {}
        self.dpost(f"/documents/customers/{CID}/fill")                  # pending
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC}").status_code, 409)
        self.store.fills[CID]["estimate_fill"] = {"applied": {"status": "sending"}}
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC}").status_code, 409)
        self.store.fills[CID]["estimate_fill"] = {"applied": {"status": "applied"}}
        self.cust_jobs.clear()
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC}").status_code, 200)
        self.assertEqual(self.cust_jobs[-1][:2], (CID, "plan"))         # re-plan after a delete

    def test_detail_fields_and_job_name_warnings(self):
        self.add_second_doc(mismatch=True)
        d = self.cget()
        self.assertTrue(d["fill_eligible"])
        self.assertEqual([w["document_id"] for w in d["job_name_warnings"]], [DOC2])
        self.assertTrue(d["fill"]["can_check"])

    def test_mock_customer_and_no_onyx(self):
        self.store.docs[DOC]["customer_id"] = "cust_9"
        self.store.docs["doc_0000000000f1"] = doc_row("doc_0000000000f1", customer="555",
                                                      result={"vendor": "Ferguson", "lines": [{"name": "x"}],
                                                              "checks": [], "totals": {}})
        self.assertEqual(self.dpost("/documents/customers/555/fill")[0], 409)
        self.assertFalse(dp.queue_customer_fill_plan("cust_9"))
        self.assertFalse(dp.queue_customer_fill_plan("555"))            # no Onyx document
        self.assertEqual(self.cust_jobs, [])


class TestCommissionO3(Base):
    """O3 (VERIFIED on AITEST 2026-11-29): FieldPulse fills an empty commission_recipient_id on
    a PUT and won't clear it back. Undo / restore: that difference alone counts as done."""

    def fieldpulse_sets_commission(self, est):
        if est.get("commission_recipient_id") in (None, ""):
            est["commission_recipient_id"] = 261600

    def test_preview_notice_then_undo_done_with_note(self):
        self.cfill("plan")
        self.assertEqual(self.crec()["notice"], fs.FILL_COMMISSION_NOTE)
        self.assertEqual(self.cget()["fill"]["notice"], fs.FILL_COMMISSION_NOTE)
        self.fp.after_put = self.fieldpulse_sets_commission
        self.assertEqual(self.cfill("apply", {})["status"], "applied")
        self.assertIn("commission_recipient_id", self.crec()["applied"]["side_changes"])
        out = self.cfill("undo")
        self.assertEqual(out["status"], "preview", out)
        self.assertIn(fs.FILL_UNDONE_KEPT.format(what="commission recipient"), self.crec()["message"])
        self.assertEqual(self.crec()["undone"]["kept_by_fieldpulse"], ["commission_recipient_id"])
        self.assertEqual(self.fp.estimates[EST]["commission_recipient_id"], 261600)

    def test_other_difference_still_needs_attention(self):
        self.cfill("plan")
        self.fp.after_put = self.fieldpulse_sets_commission
        self.cfill("apply", {})

        def also_reference(est):
            self.fieldpulse_sets_commission(est)
            if est.get("reference") == "REF-1":
                est["reference"] = "REF-CHANGED-BY-PUT"
        self.fp.after_put = also_reference
        self.assertEqual(self.cfill("undo")["status"], "attention")

    def test_restore_after_total_change_keeps_commission_quietly(self):
        self.cfill("plan")

        def total_and_commission(est):
            self.fieldpulse_sets_commission(est)
            if self.fp.n == 1:
                est["total"] = "1.00"
        self.fp.after_put = total_and_commission
        out = self.cfill("apply", {})
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.crec()["applied"]["status"], "restored")
        self.assertIn("FieldPulse kept the commission recipient", self.crec()["message"])

    def test_cart_undo_same_rule(self):
        self.run_fill("plan")
        self.assertEqual(self.rec()["notice"], fs.FILL_COMMISSION_NOTE)
        self.fp.after_put = self.fieldpulse_sets_commission
        self.assertEqual(self.run_fill("apply", {})["status"], "applied")
        self.assertEqual(self.run_fill("undo")["status"], "preview")
        self.assertIn("FieldPulse kept the commission recipient", self.rec()["message"])

    def test_no_notice_when_commission_set(self):
        self.fp.estimates[EST]["commission_recipient_id"] = 777
        self.cfill("plan")
        self.assertNotIn("notice", self.crec())


class TestO3Round2(Base):
    """F-145 – F-149 (O3 round 2)."""

    def setter(self, value):
        def put_hook(est):
            est["commission_recipient_id"] = value
        return put_hook

    # --- F-145: only the exact value FieldPulse set on that Apply is excused ---------------
    def test_f145_new_value_on_undo_is_a_real_difference(self):
        self.cfill("plan")
        self.fp.after_put = self.setter(261600)
        self.assertEqual(self.cfill("apply", {})["status"], "applied")
        self.assertEqual(self.crec()["applied"]["side_values"], {"commission_recipient_id": 261600})
        self.fp.after_put = self.setter(999999)
        self.assertEqual(self.cfill("undo")["status"], "attention")
        self.assertNotIn("kept the commission", self.crec()["message"])

    def test_f145_same_value_on_undo_is_done(self):
        self.cfill("plan")
        self.fp.after_put = self.setter(261600)
        self.cfill("apply", {})
        self.assertEqual(self.cfill("undo")["status"], "preview")

    def test_f145_new_value_on_restore_is_not_restored(self):
        self.cfill("plan")

        def hook(est):
            if self.fp.n == 1:
                est["commission_recipient_id"] = 261600
                est["total"] = "1.00"
            else:
                est["commission_recipient_id"] = 999999
        self.fp.after_put = hook
        self.assertEqual(self.cfill("apply", {})["status"], "attention")
        self.assertEqual(self.crec()["applied"]["status"], "restore_failed")

    def test_f145_noncommission_new_value_and_legacy_record(self):
        self.cfill("plan")

        def ref(value):
            def hook(est):
                est["reference"] = value
            return hook
        self.fp.after_put = ref("ADDED-ON-APPLY")
        self.cfill("apply", {})
        self.fp.after_put = ref("DIFFERENT-ON-UNDO")
        self.assertEqual(self.cfill("undo")["status"], "attention")
        # A record from before F-145 (names only, no values): O3b excuses ONLY the verified case
        # (commission recipient empty in the saved copy, set now, nothing else different).
        self.store.fills[CID]["estimate_fill"] = None
        self.fp.after_put = None
        self.fp.estimates[EST]["reference"] = "REF-1"
        self.fp.estimates[EST]["updated_at"] = "2026-11-29 09:59:00"
        self.cfill("plan")
        self.fp.after_put = self.setter(261600)
        self.cfill("apply", {})
        self.store.fills[CID]["estimate_fill"]["applied"].pop("side_values")
        self.assertEqual(self.cfill("undo")["status"], "preview")
        self.assertEqual(self.crec()["undone"]["kept_by_fieldpulse"], ["commission_recipient_id"])

    # --- F-146: Apply writes exactly the reviewed inputs ------------------------------------
    def test_f146_new_document_after_preview_replans_no_write(self):
        self.cfill("plan")
        expect = self.cexpect("apply")
        TestCustomerFill.add_second_doc(self)
        res = self.store.docs[DOC2]["result"]
        self.store.docs[DOC2].update(status="processing", result=None)
        self.store.update_vendor_document(DOC2, "done", result=res)       # bumps the rev (F-150)
        out = self.cfill("apply", {}, expect=expect)
        self.assertEqual(out["status"], "preview")
        self.assertEqual(self.crec()["message"], fs.FILL_SOURCE_CHANGED)
        self.assertEqual(self.fp.puts(), [])

    def test_f146_remove_during_apply_sends_nothing(self):
        self.cfill("plan")
        real = self.fp.__call__
        state = {"gets": 0}

        def http(method, path, body, cfg):
            out = real(method, path, body, cfg)
            if method == "GET" and path == f"/estimates/{EST}":
                state["gets"] += 1
                if state["gets"] == 1:   # the Apply's fresh GET: a remove commits meanwhile
                    self.assertIsNotNone(self.store.set_removed_item(CID, f"{DOC}:1", True))
            return out
        with mock.patch.object(fs, "_fill_http", side_effect=http):
            out = self.cfill("apply", {})
        self.assertEqual((out["status"], out["message"]), ("attention", fs.FILL_SOURCE_CHANGED_NOW))
        self.assertEqual(self.fp.puts(), [])
        self.assertIsNone(self.crec()["applied"])                # no "sending" left behind

    def test_f146_remove_refused_while_sending_and_delete_bumps_rev(self):
        self.cfill("plan")
        self.store.fills[CID]["estimate_fill"]["applied"] = {"status": "sending"}
        code, out = self.dpost(f"/documents/customers/{CID}/items/remove", body={"key": f"{DOC}:1"})
        self.assertEqual(code, 409)
        self.store.fills[CID]["estimate_fill"]["applied"] = None
        rev = self.store.fills[CID].get("source_rev", 0)
        TestCustomerFill.add_second_doc(self)
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC2}").status_code, 200)
        self.assertEqual(self.store.fills[CID]["source_rev"], rev + 1)

    def test_f150_done_document_is_never_visible_at_the_old_revision(self):
        """The Apply runs right after the read became visible and BEFORE any plan is queued
        (the worker's gap): it still re-plans, writing nothing the preview didn't show."""
        self.cfill("plan")
        expect = self.cexpect("apply")
        TestCustomerFill.add_second_doc(self)
        res = self.store.docs[DOC2]["result"]
        self.store.docs[DOC2].update(status="processing", result=None)
        self.store.update_vendor_document(DOC2, "done", result=res)
        self.assertEqual(self.cust_jobs, [])                          # no plan queued yet
        out = self.cfill("apply", {}, expect=expect)
        self.assertEqual((out["status"], self.crec()["message"]), ("preview", fs.FILL_SOURCE_CHANGED))
        self.assertEqual(self.fp.puts(), [])
        self.assertIn("Corner Shelf", next(m for m in self.crec()["plan"]["matched"]
                                           if m["product"]["ref"] == "accessories")["new_description"])

    def test_f150_worker_done_hook_order(self):
        """worker.process_vendor_document: the rev is already bumped when the materials hook
        runs (before queue_fill_plan); queue_fill_plan no longer bumps (no double bump)."""
        import worker
        TestCustomerFill.add_second_doc(self)
        res = self.store.docs[DOC2]["result"]
        self.store.docs[DOC2].update(status="queued", result=None)
        seen = {}
        with mock.patch.object(worker, "get_vendor_document", self.store.get_vendor_document), \
                mock.patch.object(worker, "update_vendor_document", self.store.update_vendor_document), \
                mock.patch.object(worker, "download_bytes", return_value=b"%PDF-1.4"), \
                mock.patch.object(worker, "_read_vendor_pdf", return_value=res), \
                mock.patch.object(worker, "queue_vendor_materials",
                                  side_effect=lambda *a, **k: seen.setdefault("rev", self.store.fills[CID]["source_rev"])):
            worker.process_vendor_document(DOC2)
        self.assertEqual(seen["rev"], 1)
        self.assertEqual(self.store.fills[CID]["source_rev"], 1)
        self.assertEqual(self.cust_jobs[-1][:2], (CID, "plan"))

    def test_f153_replayed_job_on_done_document_is_a_noop(self):
        import worker
        rev = self.store.fills.get(CID, {}).get("source_rev", 0)
        with mock.patch.object(worker, "get_vendor_document", self.store.get_vendor_document), \
                mock.patch.object(worker, "update_vendor_document",
                                  side_effect=AssertionError("a done document was re-read")), \
                mock.patch.object(worker, "download_bytes",
                                  side_effect=AssertionError("a done document was re-read")):
            worker.process_vendor_document(DOC)
        self.assertEqual(self.store.docs[DOC]["status"], "done")
        self.assertEqual(self.store.fills.get(CID, {}).get("source_rev", 0), rev)

    # --- F-151: legacy recovery whatever was removed ----------------------------------------
    def test_f151_legacy_recheck_reachable_after_everything_removed(self):
        self.dfill("plan")
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.dfill("apply", {})                                   # O2 write, unchecked
        for i in range(2):
            self.dpost(f"/documents/customers/{CID}/items/remove", body={"key": f"{DOC}:{i}"})
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        v = self.cget()["fill"]
        self.assertTrue(v["can_check"])
        self.assertFalse(v["can_apply"])
        self.assertEqual(self.dpost(f"/documents/customers/{CID}/fill")[0], 202)
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.cfill("plan")
        self.assertEqual(self.drec()["applied"]["status"], "checked_later")
        self.assertEqual(self.dpost(f"/documents/{DOC}/fill")[0], 409)   # obsolete route

    # --- F-152: restore keeps the Apply's side evidence -------------------------------------
    def restore_fail_then_undo(self, run, rec):
        def hook(est):
            if self.fp.n == 1:                       # the Apply: total moves + commission set
                est["commission_recipient_id"] = 261600
                est["total"] = "1.00"
            elif self.fp.n == 2:                     # the restore: an unrelated notes difference
                est["notes"] = "changed by FieldPulse"
        self.fp.after_put = hook
        run("apply", {})
        a = rec()["applied"]
        self.assertEqual((a["status"], a["side_values"]), ("restore_failed", {"commission_recipient_id": 261600}))
        # Undo: notes back to the saved copy; FieldPulse won't clear the recipient (AITEST).
        self.fp.after_put = lambda est: est.update(commission_recipient_id=261600)
        return run("undo")

    def test_f152_restore_failure_keeps_side_evidence_for_undo(self):
        self.cfill("plan")
        out = self.restore_fail_then_undo(self.cfill, self.crec)
        self.assertEqual(out["status"], "preview", out)
        self.assertIn("kept the commission recipient", self.crec()["message"])

    def test_f152_cart_restore_failure_then_undo(self):
        self.run_fill("plan")
        out = self.restore_fail_then_undo(self.run_fill, self.rec)
        self.assertEqual(out["status"], "preview", out)
        self.assertIn("kept the commission recipient", self.rec()["message"])

    def test_f152_different_value_still_not_excused(self):
        self.cfill("plan")

        def hook(est):
            if self.fp.n == 1:
                est["commission_recipient_id"] = 261600
                est["total"] = "1.00"
            elif self.fp.n == 2:
                est["notes"] = "changed by FieldPulse"
            else:
                est["commission_recipient_id"] = 999999
        self.fp.after_put = hook
        self.cfill("apply", {})
        self.assertEqual(self.cfill("undo")["status"], "attention")

    # --- F-147: recovery without products / documents ---------------------------------------
    def test_f147_undo_and_check_after_everything_removed(self):
        self.cfill("plan")
        self.assertEqual(self.cfill("apply", {})["status"], "applied")
        for i in range(2):
            self.assertEqual(self.dpost(f"/documents/customers/{CID}/items/remove",
                                        body={"key": f"{DOC}:{i}"})[0], 202)
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.assertEqual(self.cfill("plan")["status"], "preview")         # read-only re-check
        self.assertIsNone(self.crec()["preview_id"])                      # nothing to apply
        self.assertIn(fs.CUSTOMER_ALL_REMOVED, self.crec()["message"])
        v = self.cget()["fill"]
        self.assertEqual((v["can_undo"], v["can_apply"], v["can_check"]), (True, False, True))
        self.assertEqual(len(self.cget()["preview"]["removed"]), 2)        # Put back reachable
        self.assertEqual(self.cfill("undo")["status"], "preview")
        self.assertEqual(len(self.fp.puts()), 2)

    def test_f147_undo_after_last_document_deleted(self):
        self.cfill("plan")
        self.cfill("apply", {})
        with self.as_doc_user(ADMIN, True):
            self.assertEqual(self.client.delete(f"/documents/{DOC}").status_code, 200)
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        v = self.cget()["fill"]
        self.assertTrue(v["can_undo"])
        code, _ = self.dpost(f"/documents/customers/{CID}/fill/undo", user=ADMIN, admin=True,
                             body=self.cexpect("undo"))
        self.assertEqual(code, 202)
        self.store.fills[CID]["estimate_fill"]["pending"] = None
        self.assertEqual(self.cfill("undo")["status"], "preview")

    # --- F-148: an earlier document write blocks a customer Apply ---------------------------
    def test_f148_unconfirmable_legacy_write_blocks_apply(self):
        """An earlier O2 write that can't be confirmed (here: no saved copy) keeps blocking."""
        self.store.docs[DOC]["estimate_fill"] = {"state": "attention", "history": [{}],
                                                 "applied": {"status": "unchecked", "estimate_id": EST,
                                                             "snapshot_id": 4242, "at": "x"}}
        TestCustomerFill.add_second_doc(self)
        self.cfill("plan")                                   # re-check: no saved copy -> still unconfirmed
        self.assertEqual(self.drec()["applied"]["status"], "unchecked")
        v = self.cget()["fill"]
        self.assertFalse(v["can_apply"])
        self.assertIn("isn't confirmed yet", v["apply_blocked"])
        code, _ = self.dpost(f"/documents/customers/{CID}/fill/apply", user=ADMIN, admin=True,
                             body={"choices": {}, **self.cexpect("apply")})
        self.assertEqual(code, 409)
        out = self.cfill("apply", {})                      # the worker refuses too
        self.assertEqual(out["status"], "attention")
        self.assertIn("isn't confirmed yet", out["message"])
        self.assertEqual(self.fp.puts(), [])
        self.assertEqual(self.dpost(f"/documents/{DOC}/fill")[0], 409)   # obsolete route

    def test_f148_customer_check_again_reconciles_a_legacy_write(self):
        self.dfill("plan")
        with mock.patch.object(fs._FillCtx, "_read_back", return_value=None):
            self.assertEqual(self.dfill("apply", {})["status"], "attention")   # O2, unchecked
        self.assertEqual(self.drec()["applied"]["status"], "unchecked")
        self.assertFalse(self.dget()["fill"]["can_check"])
        self.assertEqual(self.dpost(f"/documents/{DOC}/fill")[0], 409)       # obsolete route
        n = len(self.fp.calls)
        self.cfill("plan")                                  # the customer page's Check again
        self.assertTrue(all(m == "GET" for m, _, _ in self.fp.calls[n:]))
        self.assertEqual(self.drec()["applied"]["status"], "checked_later")  # on the estimate as sent
        self.assertIsNone(self.cget()["fill"]["apply_blocked"])

    def test_f148_undoable_legacy_write_on_same_estimate_blocks(self):
        self.dfill("plan")
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        self.cfill("plan")
        self.assertIn("can still be undone", self.cget()["fill"]["apply_blocked"])
        self.assertEqual(self.cfill("apply", {})["status"], "attention")

    # --- F-149: an unreadable removal state never fills ------------------------------------
    def test_f149_removal_read_error_no_fill(self):
        with mock.patch.object(self.store, "get_customer_fill", side_effect=ConnectionError("db")):
            out = self.cfill("plan", expect=None)
        self.assertEqual(out["status"], "attention")
        self.assertEqual(self.fp.calls, [])


class TestO3bLegacyCommission(Base):
    """O3b: an O2 record from before F-145 (side_changes names, no side_values) whose Undo
    left ONLY the commission recipient FieldPulse added (it can't be cleared) resolves; any
    other shape stays strict."""

    def legacy_undo_unclear(self, *, saved_recipient=None, extra=None, side=("commission_recipient_id",)):
        """The document's O2 record as it was on AITEST: Undo done, status undo_unclear."""
        self.fp.estimates[EST]["commission_recipient_id"] = saved_recipient
        self.dfill("plan")
        self.fp.after_put = lambda est: est.update(commission_recipient_id=261618)
        self.assertEqual(self.dfill("apply", {})["status"], "applied")
        a = self.drec()["applied"]
        a.pop("side_values", None)                   # written before F-145
        a["side_changes"] = list(side)

        def undo_hook(est):
            est["commission_recipient_id"] = 261618   # FieldPulse won't clear it
            if extra:
                est.update(extra)
        self.fp.after_put = undo_hook
        with mock.patch.object(fs._FillCtx, "_excused", return_value=None):   # the old behaviour
            self.assertEqual(self.dfill("undo")["status"], "attention")
        self.assertEqual(self.drec()["applied"]["status"], "undo_unclear")
        # From here on FieldPulse keeps behaving like AITEST: a PUT never clears the recipient.
        self.fp.after_put = undo_hook

    def test_customer_check_again_resolves_the_stuck_record(self):
        self.legacy_undo_unclear()
        TestCustomerFill.add_second_doc(self)
        self.assertIn("Press Check again on this page first.", self.cget()["fill"]["apply_blocked"])
        n = len(self.fp.calls)
        self.cfill("plan")                                     # read-only re-check of the O2 record
        self.assertTrue(all(m == "GET" for m, _, _ in self.fp.calls[n:]))
        rec = self.drec()
        self.assertIsNone(rec["applied"])
        self.assertEqual((rec["undone"]["status"], rec["undone"]["kept_by_fieldpulse"]),
                         ("undone", ["commission_recipient_id"]))
        self.assertIn(fs.FILL_UNDONE_KEPT.format(what="commission recipient"), rec["message"])
        self.assertIsNone(self.cget()["fill"]["apply_blocked"])  # customer Apply unblocked

    def test_document_undo_resolves_the_stuck_record(self):
        self.legacy_undo_unclear()
        out = self.dfill("undo")                               # Undo again on the document page
        self.assertEqual(out["status"], "preview", out)
        self.assertIn("kept the commission recipient", self.drec()["message"])

    def test_negative_cases_stay_strict(self):
        cases = {
            "saved_value_set": dict(saved_recipient=555),
            "other_field_differs": dict(extra={"reference": "CHANGED"}),
            "side_changes_without_field": dict(side=("reference",)),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                self.legacy_undo_unclear(**kw)
                self.cfill("plan")
                self.assertEqual(self.drec()["applied"]["status"], "undo_unclear")
                self.assertIn("isn't confirmed yet", self.cget()["fill"]["apply_blocked"] or "")
                self.assertEqual(self.dfill("undo")["status"], "attention")

    def test_record_with_side_values_keeps_the_strict_rule(self):
        self.legacy_undo_unclear()
        a = self.drec()["applied"]
        a["side_values"] = {"commission_recipient_id": 999999}   # recorded: another value
        self.cfill("plan")
        self.assertEqual(self.drec()["applied"]["status"], "undo_unclear")

    def test_cart_same_rule(self):
        self.run_fill("plan")
        self.fp.after_put = lambda est: est.update(commission_recipient_id=261618)
        self.run_fill("apply", {})
        self.rec()["applied"].pop("side_values")
        self.assertEqual(self.run_fill("undo")["status"], "preview")
        self.assertIn("kept the commission recipient", self.rec()["message"])


class TestWorkerTrigger(Base):
    def test_plan_queued_for_the_customer_of_a_fillable_onyx_document(self):
        self.assertTrue(dp.queue_fill_plan(self.store.get_vendor_document(DOC)))
        self.assertEqual(self.cust_jobs[-1][:2], (CID, "plan"))
        self.assertEqual(self.doc_jobs, [])                     # never a document-level plan
        self.cust_jobs.clear()
        for row in (doc_row("doc_0000000000e1", result={"vendor": "Ferguson", "lines": [{"name": "x"}],
                                                        "checks": [], "totals": {}}),
                    doc_row("doc_0000000000e2", customer="cust_1"),
                    doc_row("doc_0000000000e3", result=dict(onyx_result(), lines=[]))):
            self.store.docs[row["id"]] = row
            self.assertFalse(dp.queue_fill_plan(row))
        self.assertFalse(dp.queue_fill_plan(None))
        self.assertEqual(self.cust_jobs, [])

    def test_queue_failure_is_best_effort(self):
        with mock.patch.object(dp.queue_setup, "enqueue_customer_fill", create=True,
                               side_effect=ConnectionError("redis down")):
            self.assertFalse(dp.queue_fill_plan(self.store.get_vendor_document(DOC)))
        self.assertIsNone(self.crec()["pending"])

    def test_worker_jobs_call_engine(self):
        import worker
        with mock.patch.object(worker.fieldpulse_sync, "fill_customer_estimate",
                               return_value={"status": "preview"}) as f:
            self.assertEqual(worker.fill_customer_estimate(CID, "plan"), "preview")
        f.assert_called_once_with(CID, "plan", None, None)
        with mock.patch.object(worker.fieldpulse_sync, "fill_document_estimate",
                               return_value={"status": "preview"}) as f:
            self.assertEqual(worker.fill_document_estimate(DOC, "undo"), "preview")


if __name__ == "__main__":
    unittest.main()
