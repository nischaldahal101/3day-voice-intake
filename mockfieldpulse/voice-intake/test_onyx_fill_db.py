"""Real-Postgres + real-worker regressions for the O3 customer fill (F-153). SKIPPED unless
VI_TEST_DATABASE_URL points at a THROWAWAY database. Made-up data only; FieldPulse is the
offline FakeFieldPulse (no network). Runs in its own process:

    VI_TEST_DATABASE_URL=postgresql://localhost:5432/vi_test python -m unittest test_onyx_fill_db -v

The offline suites stub `jobs`; this file loads the REAL jobs.py under another name and hands
it to the worker and to fieldpulse_sync explicitly.
"""

import copy
import importlib.util
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

_URL = os.environ.get("VI_TEST_DATABASE_URL")
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))


@unittest.skipUnless(_URL, "set VI_TEST_DATABASE_URL to a throwaway Postgres to run")
class TestF153RealWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import test_cart_send as tc     # env scrub, network block, FakeFieldPulse
        import test_onyx_fill as t
        import fieldpulse_sync as fs
        import worker
        os.environ["DATABASE_URL"] = _URL
        spec = importlib.util.spec_from_file_location("o3_real_jobs", _HERE / "jobs.py")
        J = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = J
        spec.loader.exec_module(J)
        cls.J, cls.t, cls.tc, cls.fs, cls.worker = J, t, tc, fs, worker

    def setUp(self):
        self.cid = str(uuid.uuid4().int % 10**9 + 1000)
        tc, fs = self.tc, self.fs
        self.fp = tc.FakeFieldPulse()
        self.fp.check = tc.check_only
        self.fp.add(tc.estimate(901, int(self.cid)))
        for p in (mock.patch.dict(os.environ, tc.LIVE), mock.patch.object(fs, "_STORE", self.J),
                  mock.patch.object(fs, "_fill_http", side_effect=self.fp)):
            p.start()
            self.addCleanup(p.stop)

    def new_done(self, result):
        J = self.J
        d = J.create_vendor_document("vendor-docs/" + uuid.uuid4().hex + ".pdf",
                                     customer_id=self.cid, filename="Synthetic.pdf",
                                     customer={"id": self.cid, "display_name": "Synthetic"})
        J.update_vendor_document(d["id"], "done", result=result)
        return J.get_vendor_document(d["id"])

    def two_documents(self):
        """Two done Onyx documents: kit + caddy 77.70, and an extra 20.00 shelf (97.70)."""
        t = self.t
        one = self.new_done(t.onyx_result())
        res = copy.deepcopy(t.onyx_result())
        res["onyx"]["kits"] = []
        res["onyx"]["items"][0].update(title="Extra shelf", cost="20.00", unit_cost="20.00")
        res["lines"] = res["lines"][1:]
        two = self.new_done(res)
        return one, two, res

    def preview(self):
        self.fs.fill_customer_estimate(self.cid, "plan")
        rec = self.J.get_customer_fill(self.cid)["estimate_fill"]
        acc = next(m for m in rec["plan"]["matched"] if m["product"]["ref"] == "accessories")
        self.assertEqual(acc["new_unit_cost"], "97.70")
        return {"preview_id": rec["preview_id"], "estimate_id": 901}

    def run_worker(self, doc_id, result, download=None):
        w = self.worker
        with mock.patch.object(w, "get_vendor_document", self.J.get_vendor_document), \
                mock.patch.object(w, "update_vendor_document", self.J.update_vendor_document), \
                mock.patch.object(w, "download_bytes", side_effect=download or (lambda *a: b"%PDF-x")), \
                mock.patch.object(w, "_read_vendor_pdf", return_value=result), \
                mock.patch.object(w, "queue_vendor_materials", return_value=True), \
                mock.patch.object(self.t.dp, "queue_fill_plan", return_value=True):
            w.process_vendor_document(doc_id)

    def accessories_cost(self):
        return next(c for ln in self.fp.estimates[901]["line_items"] for c in ln["line_components"]
                    if c["title"] == "Onyx Corner Seat / Accessories")["unit_cost"]

    # (a) a replayed job on a done document is a no-op; the reviewed preview still applies.
    def test_replayed_job_on_done_document_is_a_noop(self):
        J = self.J
        _one, two, res = self.two_documents()
        expect = self.preview()
        rev = J.get_customer_fill(self.cid)["source_rev"]
        self.run_worker(two["id"], res, download=mock.Mock(side_effect=AssertionError("re-read")))
        self.assertEqual(J.get_vendor_document(two["id"])["status"], "done")
        self.assertEqual(J.get_customer_fill(self.cid)["source_rev"], rev)
        out = self.fs.fill_customer_estimate(self.cid, "apply", {}, expect)
        self.assertEqual(out["status"], "applied", out)
        import estimate_fill as ef
        self.assertEqual(ef._dec(self.accessories_cost()), ef._dec("97.70"))  # the reviewed cost

    # (b) a forced transition OUT of done bumps the revision: the stale Apply re-plans.
    def test_transition_out_of_done_bumps_and_stale_apply_replans(self):
        J, fs = self.J, self.fs
        _one, two, _res = self.two_documents()
        expect = self.preview()
        rev = J.get_customer_fill(self.cid)["source_rev"]
        J.update_vendor_document(two["id"], "failed", error="forced")
        self.assertEqual(J.get_customer_fill(self.cid)["source_rev"], rev + 1)
        out = fs.fill_customer_estimate(self.cid, "apply", {}, expect)
        self.assertEqual(out["status"], "preview", out)
        self.assertEqual(J.get_customer_fill(self.cid)["estimate_fill"]["message"],
                         fs.FILL_SOURCE_CHANGED)
        self.assertEqual(self.fp.puts(), [])

    # (c) an overlapping successful re-read (out of done, then done again) can't leave the old
    # preview applicable.
    def test_overlapping_successful_reread_cannot_leave_stale_preview(self):
        J, fs = self.J, self.fs
        _one, two, res = self.two_documents()
        expect = self.preview()
        rev = J.get_customer_fill(self.cid)["source_rev"]
        J.update_vendor_document(two["id"], "processing")                  # a forced re-read
        J.update_vendor_document(two["id"], "done", result=res)            # ... that succeeds
        self.assertEqual(J.get_customer_fill(self.cid)["source_rev"], rev + 2)
        out = fs.fill_customer_estimate(self.cid, "apply", {}, expect)
        self.assertEqual(out["status"], "preview", out)
        self.assertEqual(self.fp.puts(), [])

    def test_first_read_still_publishes_once(self):
        """The normal path (queued -> processing -> done) bumps exactly once."""
        J = self.J
        d = J.create_vendor_document("vendor-docs/" + uuid.uuid4().hex + ".pdf",
                                     customer_id=self.cid, filename="Synthetic.pdf")
        self.run_worker(d["id"], self.t.onyx_result())
        self.assertEqual(J.get_vendor_document(d["id"])["status"], "done")
        self.assertEqual(J.get_customer_fill(self.cid)["source_rev"], 1)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.J.pool.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    unittest.main()
