"""Security chunk B, S4: upload limits on /consultation/upload-url + /consultation/submit
(audio) and storage.check_upload (shared with /documents/submit, see test_documents).

Offline: shared stubs from test_fieldpulse_sync; the REAL storage.py loaded under a
private name with a fake boto client / fake HEAD. All data is made up. Run:

    /tmp/vi-f88/bin/python -m unittest test_upload_limits -v
"""

import importlib.util
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from flask import g, request

_HERE = Path(__file__).resolve().parent
KEY = "consultations/0f0e0d0c-0b0a-4908-8706-050403020100.m4a"
MB = 1024 * 1024


def setUpModule():
    import test_fieldpulse_sync  # noqa: F401


def _real_storage():
    spec = importlib.util.spec_from_file_location("storage_s4_real", _HERE / "storage.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import orchestrator
        cls.orch = orchestrator
        cls.client = orchestrator.app.test_client()
        cls.storage = _real_storage()

    def setUp(self):
        self.head = {"size": 50 * MB, "content_type": "audio/x-m4a"}
        self.deleted, self.created, self.queued = [], [], []

        def gate():
            if request.method == "OPTIONS" or request.path in self.orch._PUBLIC_PATHS:
                return None
            g.clerk_user_id = "user_2uploadTEST"
        st = ExitStack()
        st.enter_context(mock.patch.dict(self.orch.app.before_request_funcs, {None: [gate]}))
        st.enter_context(mock.patch.object(self.orch, "generate_upload_url",
                                           return_value="https://r2.invalid/put"))
        st.enter_context(mock.patch.object(self.orch, "check_upload", self.storage.check_upload))
        st.enter_context(mock.patch.object(self.storage, "object_head",
                                           lambda k: None if self.head is None else dict(self.head)))
        st.enter_context(mock.patch.object(self.storage, "delete_audio", self.deleted.append))
        st.enter_context(mock.patch.object(
            self.orch, "create_job",
            side_effect=lambda **kw: self.created.append(kw) or {"id": "job-1", "status": "queued"}))
        st.enter_context(mock.patch.object(self.orch, "enqueue_consultation", self.queued.append))
        self.addCleanup(st.close)


class TestUploadUrl(Base):
    def post(self, **body):
        b = {"filename": "Voice memo.m4a", "content_type": "audio/x-m4a"}
        b.update(body)
        return self.client.post("/consultation/upload-url", json=b)

    def test_types_the_app_produces_are_allowed(self):
        for ct in ("audio/webm", "audio/webm;codecs=opus", "audio/mp4", "audio/ogg",
                   "audio/x-m4a", "audio/m4a", "audio/aac", "audio/mpeg", "audio/wav",
                   "audio/x-wav", "video/webm", "AUDIO/MP4"):
            with self.subTest(ct=ct):
                r = self.post(content_type=ct)
                self.assertEqual(r.status_code, 200, r.get_json())

    def test_other_types_rejected_with_a_clear_message_before_any_url(self):
        for ct in ("text/html", "application/octet-stream", "video/mp4", "image/png",
                   "application/pdf", "audio/x-evil", "audio", "audio/"):
            with self.subTest(ct=ct):
                r = self.post(content_type=ct)
                self.assertEqual(r.status_code, 400)
                self.assertIn("can't be uploaded", r.get_json()["error"])
        self.orch.generate_upload_url.assert_not_called()

    def test_size_optional_and_capped_at_500_mb(self):
        self.assertEqual(self.post().status_code, 200)                    # old app: no size
        self.assertEqual(self.post(size=500 * MB).status_code, 200)
        r = self.post(size=500 * MB + 1)
        self.assertEqual(r.status_code, 413)
        self.assertIn("500 MB", r.get_json()["error"])
        for bad in (0, -1, "12", True, 1.5):
            with self.subTest(size=bad):
                self.assertEqual(self.post(size=bad).status_code, 400)

    def test_presign_expiry_is_15_minutes(self):
        s = self.storage
        with mock.patch.multiple(s, R2_ENDPOINT_URL="https://r2.invalid", R2_ACCESS_KEY_ID="a",
                                 R2_SECRET_ACCESS_KEY="b", R2_BUCKET_NAME="bucket"), \
                mock.patch.object(s._client, "generate_presigned_url",
                                  return_value="https://r2.invalid/put") as gen:
            s.generate_upload_url(KEY, "audio/x-m4a")
            s.vendor_document_upload()
        for call in gen.call_args_list:
            self.assertEqual(call.kwargs["ExpiresIn"], 900)
        self.assertEqual(gen.call_args_list[0].kwargs["Params"]["ContentType"], "audio/x-m4a")
        self.assertEqual(gen.call_args_list[1].kwargs["Params"]["ContentType"], "application/pdf")


class TestAppTypesMatchServer(Base):
    """F-119: the app resolves empty/generic file types from the extension
    (3day-app/src/lib/audioType.js). Its list must equal the server allowlist, and every
    type it can resolve to must be accepted by /consultation/upload-url."""

    def js(self):
        import re
        text = (_HERE.parent.parent / "3day-app/src/lib/audioType.js").read_text()
        allow = re.search(r"AUDIO_CONTENT_TYPES = new Set\(\[(.*?)\]\)", text, re.S).group(1)
        by_ext = re.search(r"BY_EXTENSION = \{(.*?)\}", text, re.S).group(1)
        return (set(re.findall(r"'([^']+)'", allow)),
                set(re.findall(r":\s*'([^']+)'", by_ext)))

    def test_lists_match_and_resolved_types_are_accepted(self):
        allow, resolved = self.js()
        self.assertEqual(allow, set(self.orch.AUDIO_CONTENT_TYPES))
        self.assertTrue(resolved)
        for ct in sorted(resolved):
            with self.subTest(ct=ct):
                self.assertIn(ct, self.orch.AUDIO_CONTENT_TYPES)
                r = self.client.post("/consultation/upload-url", json={
                    "filename": "Voice Memo.m4a", "content_type": ct, "size": 1234})
                self.assertEqual(r.status_code, 200, r.get_json())

    def test_generic_octet_stream_still_refused_by_the_server(self):
        for ct in ("application/octet-stream", ""):
            r = self.client.post("/consultation/upload-url", json={
                "filename": "Voice Memo.m4a", "content_type": ct})
            self.assertEqual(r.status_code, 400)


class TestSubmit(Base):
    def post(self, key=KEY):
        return self.client.post("/consultation/submit", json={"audio_key": key, "customer_id": 42})

    def test_normal_audio_goes_through(self):
        r = self.post()
        self.assertEqual(r.status_code, 202, r.get_json())
        self.assertEqual(self.created[-1]["audio_key"], KEY)
        self.assertEqual(self.queued, ["job-1"])
        self.assertEqual(self.deleted, [])
        self.head = {"size": 500 * MB, "content_type": "audio/webm;codecs=opus"}
        self.assertEqual(self.post().status_code, 202)

    def test_missing_object_404_nothing_deleted_no_job(self):
        self.head = None
        r = self.post()
        self.assertEqual(r.status_code, 404)
        self.assertEqual((self.created, self.deleted), ([], []))

    def test_rejected_objects_are_deleted_and_no_job(self):
        cases = [({"size": 500 * MB + 1, "content_type": "audio/mp4"}, 413, "500 MB"),
                 ({"size": 1000, "content_type": "text/html"}, 400, "not an allowed audio type"),
                 ({"size": 1000, "content_type": ""}, 400, "not an allowed audio type"),
                 ({"size": 1000, "content_type": "application/pdf"}, 400, "not an allowed"),
                 ({"size": 0, "content_type": "audio/mp4"}, 400, "empty")]
        for head, code, text in cases:
            with self.subTest(head=head):
                self.head = head
                self.deleted.clear()
                r = self.post()
                self.assertEqual(r.status_code, code, r.get_json())
                self.assertIn(text, r.get_json()["error"])
                self.assertEqual(self.deleted, [KEY])
        self.assertEqual(self.created, [])
        self.assertEqual(self.queued, [])

    def test_foreign_or_arbitrary_keys_refused_before_any_r2_call(self):
        heads = []
        with mock.patch.object(self.storage, "object_head", heads.append):
            for key in ("vendor-docs/0f0e0d0c-0b0a-4908-8706-050403020100.pdf",
                        "ferguson-carts/user_x/abc.eml", "consultations/../vendor-docs/x.pdf",
                        "consultations/a/b.m4a", "other/abc.m4a", "consultations/abc.m4a?x=1"):
                with self.subTest(key=key):
                    self.assertEqual(self.post(key).status_code, 400)
        self.assertEqual((heads, self.deleted, self.created), ([], [], []))

    def test_head_failure_is_502_and_nothing_deleted(self):
        def boom(k):
            raise self.storage.StorageError("Failed to check")
        with mock.patch.object(self.storage, "object_head", boom), \
                mock.patch.object(self.orch, "StorageError", self.storage.StorageError):
            self.assertEqual(self.post().status_code, 502)
        self.assertEqual((self.deleted, self.created), ([], []))

    def test_paste_path_untouched(self):
        heads = []
        with mock.patch.object(self.storage, "object_head", heads.append):
            r = self.client.post("/consultation/submit", json={
                "transcript": "REP: hello there. HOMEOWNER: hi, nice to meet you."})
        self.assertEqual(r.status_code, 202, r.get_json())
        self.assertEqual(heads, [])


class TestQuickRecordSubmit(Base):
    def post(self, **body):
        return self.client.post("/consultation/submit", json=body)

    def test_transcript_only_audio_without_customer_is_queued_with_the_mode(self):
        r = self.post(audio_key=KEY, mode="transcript_only", customer_id=None, customer=None,
                      source="3day-app-record")
        self.assertEqual(r.status_code, 202, r.get_json())
        self.assertEqual((self.created[-1]["mode"], self.created[-1]["customer_id"],
                          self.created[-1]["customer"], self.created[-1]["audio_key"]),
                         ("transcript_only", None, None, KEY))
        self.assertEqual(self.queued, ["job-1"])

    def test_other_or_absent_mode_is_a_normal_consultation(self):
        for mode in (None, "", "TRANSCRIPT_ONLY", "summary", 1, ["transcript_only"]):
            with self.subTest(mode=mode):
                body = {"audio_key": KEY, "customer_id": 42}
                if mode is not None:
                    body["mode"] = mode
                r = self.post(**body)
                self.assertEqual(r.status_code, 202, r.get_json())
                self.assertIsNone(self.created[-1]["mode"])

    def test_transcript_only_with_paste_or_customer_is_400_and_nothing_checked(self):
        heads = []
        with mock.patch.object(self.storage, "object_head", heads.append):
            for body in ({"transcript": "REP: hello there, this is a pasted text.",
                          "mode": "transcript_only"},
                         {"audio_key": KEY, "customer_id": 42, "mode": "transcript_only"},
                         {"audio_key": KEY, "customer_id": "cust_abc", "mode": "transcript_only",
                          "customer": {"id": "cust_abc", "display_name": "Ann"}}):
                with self.subTest(body=body):
                    r = self.post(**body)
                    self.assertEqual(r.status_code, 400, r.get_json())
                    self.assertIn("Transcript only", r.get_json()["error"])
        self.assertEqual((heads, self.created, self.queued, self.deleted), ([], [], [], []))

    def test_job_status_says_transcript_only(self):
        row = {"id": "job_q", "status": "done", "mode": "transcript_only",
               "created_at": "2026-12-29T10:00:00+00:00", "updated_at": "2026-12-29T10:01:00+00:00",
               "result": {"transcript": "quick words", "transcript_only": True}}
        with mock.patch.object(self.orch, "get_job", return_value=row):
            d = self.client.get("/job-status/job_q").get_json()
        self.assertEqual((d["transcript_only"], d["result"]["transcript"]), (True, "quick words"))
        with mock.patch.object(self.orch, "get_job", return_value={**row, "mode": None}):
            self.assertFalse(self.client.get("/job-status/job_q").get_json()["transcript_only"])


class TestCheckUpload(unittest.TestCase):
    def setUp(self):
        self.s = _real_storage()

    def test_delete_failure_keeps_the_answer(self):
        s = self.s

        def fail(k):
            raise s.StorageError("down")
        with mock.patch.object(s, "object_head", lambda k: {"size": 10, "content_type": "x/y"}), \
                mock.patch.object(s, "delete_audio", fail):
            self.assertEqual(s.check_upload(KEY, {"audio/mp4"}, 100), ("wrong_type", 10))

    def test_order_and_ok(self):
        s = self.s
        with mock.patch.object(s, "delete_audio", lambda k: None):
            for head, want in (({"size": 5, "content_type": "audio/mp4"}, (None, 5)),
                               ({"size": 500, "content_type": "text/html"}, ("wrong_type", 500)),
                               ({"size": 500, "content_type": "audio/mp4"}, ("too_large", 500))):
                with mock.patch.object(s, "object_head", lambda k, h=head: h):
                    self.assertEqual(s.check_upload(KEY, {"audio/mp4"}, 100), want)

    def test_object_head_reads_type_and_size(self):
        s = self.s
        with mock.patch.multiple(s, R2_ENDPOINT_URL="https://r2.invalid", R2_ACCESS_KEY_ID="a",
                                 R2_SECRET_ACCESS_KEY="b", R2_BUCKET_NAME="bucket"), \
                mock.patch.object(s._client, "head_object",
                                  return_value={"ContentLength": 42, "ContentType": "audio/mp4"}):
            self.assertEqual(s.object_head(KEY), {"size": 42, "content_type": "audio/mp4"})
            self.assertEqual(s.object_size(KEY), 42)
        with mock.patch.multiple(s, R2_ENDPOINT_URL="https://r2.invalid", R2_ACCESS_KEY_ID="a",
                                 R2_SECRET_ACCESS_KEY="b", R2_BUCKET_NAME="bucket"), \
                mock.patch.object(s._client, "head_object", return_value={"ContentLength": 1}):
            self.assertEqual(s.object_head(KEY), {"size": 1, "content_type": ""})


if __name__ == "__main__":
    unittest.main()
