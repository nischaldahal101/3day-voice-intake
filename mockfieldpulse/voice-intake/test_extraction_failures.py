"""Offline tests for F-206: consultation extraction failures + "Process again".

- extractor.parse_json_reply: fenced / prose-wrapped / two objects / braces in strings /
  cut-off replies (never a partial or nested object).
- extractor._extract: ONE retry for an unreadable or cut-off reply, fixed messages,
  raw reply + stop_reason kept on the exception, no transcript / reply text in logs.
- worker.process_consultation_job: transcript saved before extraction, kept (plus a bounded
  reply excerpt) on the failed row, reused by a re-queued job (no download / transcription).
- admin_panel.request_reprocess + POST /admin/consultations/<id>/reprocess: 404 / 409 / 202 /
  503 rules, detail fields for a failed row with a transcript but no extraction.

No network, no Postgres, no Redis (test_fieldpulse_sync's stubs). Run:

    python -m unittest test_extraction_failures -v
"""

import logging
import sys
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_fieldpulse_sync  # noqa: E402,F401  (env, no-network, module stubs)

import anthropic  # noqa: E402
import httpx  # noqa: E402

import admin_panel as ap  # noqa: E402
import extractor  # noqa: E402
from extractor import ExtractionError, parse_json_reply  # noqa: E402

TRANSCRIPT = "REP: hello Mrs PlantedCustomerZelda, so the bathroom"


def reply(text, stop="end_turn"):
    return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=text)],
                                 stop_reason=stop)


# --- Parsing -------------------------------------------------------------------------

class TestParse(unittest.TestCase):
    def test_plain_and_fenced(self):
        self.assertEqual(parse_json_reply('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_json_reply('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_json_reply('```\n{"a": 1}\n```'), {"a": 1})

    def test_prose_around_the_object(self):
        self.assertEqual(parse_json_reply('Here is the JSON:\n{"a": {"b": [1, 2]}}\nHope it helps.'),
                         {"a": {"b": [1, 2]}})
        self.assertEqual(parse_json_reply('Sure!\n```json\n{"a": 1}\n```\nDone.'), {"a": 1})

    def test_prose_with_braces_before_the_object(self):
        self.assertEqual(parse_json_reply('The {short} recording: {"a": 1}'), {"a": 1})

    def test_two_objects_first_wins(self):
        self.assertEqual(parse_json_reply('{"a": 1}\n{"a": 2}'), {"a": 1})

    def test_braces_and_escaped_quotes_inside_strings(self):
        text = 'Note: {"quote": "she said \\"{ok}\\" and }", "n": {"x": "{"}} trailing'
        self.assertEqual(parse_json_reply(text), {"quote": 'she said "{ok}" and }', "n": {"x": "{"}})

    def test_cut_off_reply_is_none_and_never_a_nested_piece(self):
        self.assertIsNone(parse_json_reply('{"client": {"name": "A"}, "sales": {"close'))
        self.assertIsNone(parse_json_reply('Here: {"client": {"name": "A"}, "notes": "cut'))

    def test_broken_outer_object_never_returns_its_inside(self):
        # The outer object closes but isn't valid JSON: skipped whole, inner never returned.
        self.assertIsNone(parse_json_reply('{"client": {"name": "A"}, oops}'))
        self.assertEqual(parse_json_reply('{"client": {"name": "A"}, oops} {"ok": true}'),
                         {"ok": True})

    def test_not_an_object(self):
        for text in ('[1, 2]', '"text"', 'I could not find a consultation in this transcript.',
                     '', None):
            with self.subTest(text=text):
                self.assertIsNone(parse_json_reply(text))


# --- The one retry -------------------------------------------------------------------

class TestRetry(unittest.TestCase):
    def run_extract(self, *replies):
        create = mock.Mock(side_effect=list(replies))
        with mock.patch.object(extractor, "_client", types.SimpleNamespace(
                messages=types.SimpleNamespace(create=create))):
            with self.assertLogs("voice_intake.extractor", level="INFO") as logs:
                try:
                    out = extractor._extract("SYSTEM", TRANSCRIPT, "Consultation",
                                             user_message="Consultation date: x\n\n" + TRANSCRIPT)
                except ExtractionError as exc:
                    out = exc
        joined = "\n".join(logs.output)
        self.assertNotIn("PlantedCustomerZelda", joined)       # never the transcript
        self.assertNotIn("SECRETREPLY", joined)                 # never the reply
        return out, create

    def test_good_reply_one_call(self):
        out, create = self.run_extract(reply('{"a": 1}'))
        self.assertEqual(out, {"a": 1})
        self.assertEqual(create.call_count, 1)
        self.assertIsInstance(create.call_args.kwargs["messages"][0]["content"], str)

    def test_prose_then_json_retries_once_with_a_reminder(self):
        out, create = self.run_extract(reply("SECRETREPLY no consultation here"), reply('{"a": 1}'))
        self.assertEqual(out, {"a": 1})
        self.assertEqual(create.call_count, 2)
        first, second = (c.kwargs for c in create.call_args_list)
        content = second["messages"][0]["content"]
        self.assertEqual(content[0], {"type": "text", "text": first["messages"][0]["content"]})
        self.assertIn("only the JSON object", content[1]["text"])
        self.assertEqual(first["system"], second["system"])
        self.assertEqual((first["model"], first["max_tokens"]), (second["model"], second["max_tokens"]))

    def test_unreadable_twice_fixed_message_and_raw_kept(self):
        out, create = self.run_extract(reply("SECRETREPLY one"), reply("SECRETREPLY two"))
        self.assertIsInstance(out, ExtractionError)
        self.assertEqual(str(out), "The AI summary couldn't be read (twice).")
        self.assertEqual(out.raw_response, "SECRETREPLY two")
        self.assertEqual(out.stop_reason, "end_turn")
        self.assertEqual(create.call_count, 2)

    def test_array_reply_counts_as_unreadable(self):
        out, _ = self.run_extract(reply("[1]"), reply("[2]"))
        self.assertEqual(str(out), extractor.UNREADABLE_MESSAGE)

    def test_cut_off_twice_has_its_own_message(self):
        out, create = self.run_extract(reply('{"a": 1, "SECRETREPLY', "max_tokens"),
                                       reply('{"a": 1}', "max_tokens"))
        self.assertEqual(str(out), "The consultation was too long for one AI summary.")
        self.assertEqual(out.stop_reason, "max_tokens")
        self.assertIn("cut off", create.call_args.kwargs["messages"][0]["content"][1]["text"])

    def test_cut_off_then_good(self):
        out, create = self.run_extract(reply('{"a": ', "max_tokens"), reply('{"a": 1}'))
        self.assertEqual(out, {"a": 1})
        self.assertEqual(create.call_count, 2)

    def test_cut_off_then_prose_uses_the_last_reason(self):
        out, _ = self.run_extract(reply('{"a": ', "max_tokens"), reply("SECRETREPLY"))
        self.assertEqual(str(out), extractor.UNREADABLE_MESSAGE)

    def test_api_error_is_not_retried_here(self):
        err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.invalid"))
        out, create = self.run_extract(err)
        self.assertTrue(str(out).startswith("Claude API error"))
        self.assertEqual(create.call_count, 1)

    def test_stop_reason_is_logged(self):
        create = mock.Mock(side_effect=[reply("x", "max_tokens"), reply("y", "max_tokens")])
        with mock.patch.object(extractor, "_client", types.SimpleNamespace(
                messages=types.SimpleNamespace(create=create))), \
                self.assertLogs("voice_intake.extractor", level="INFO") as logs, \
                self.assertRaises(ExtractionError):
            extractor._extract("S", TRANSCRIPT, "Consultation")
        self.assertIn("stop_reason=max_tokens", "\n".join(logs.output))

    def test_prompt_covers_short_and_test_recordings(self):
        self.assertIn("not a consultation at all", extractor.SYSTEM_PROMPT_CONSULT)
        self.assertIn("Never answer in prose instead of the JSON", extractor.SYSTEM_PROMPT_CONSULT)

    def test_fixed_messages_stay_readable_in_sentry(self):
        import observability as obs
        for msg in (extractor.UNREADABLE_MESSAGE, extractor.TRUNCATED_MESSAGE):
            self.assertEqual(obs._safe_value(msg, "ExtractionError", "extractor", None), msg)
        # A message with anything appended is not readable as a whole.
        self.assertEqual(obs._safe_value(extractor.UNREADABLE_MESSAGE + " Zelda",
                                         "ExtractionError", "extractor", None), "[redacted]")


# --- Worker ----------------------------------------------------------------------------

class TestWorker(unittest.TestCase):
    def setUp(self):
        import worker
        self.w = worker
        self.calls = []

    def run_job(self, jobrow, extract=None):
        w = self.w
        extract = extract or (lambda t, **kw: {"project_type": "bath"})
        with mock.patch.object(w, "get_job", return_value=jobrow), \
                mock.patch.object(w, "update_job_status",
                                  side_effect=lambda *a, **k: self.calls.append(("update", a, k))), \
                mock.patch.object(w, "download_audio",
                                  side_effect=lambda *a: self.calls.append(("download",))), \
                mock.patch.object(w, "transcribe",
                                  side_effect=lambda p: (self.calls.append(("transcribe",))
                                                         or ("audio text", 12.0))), \
                mock.patch.object(w, "extract_consultation",
                                  side_effect=lambda t, **kw: (self.calls.append(("extract", t))
                                                               or extract(t, **kw))), \
                mock.patch.object(w, "_match_materials", lambda *a: None), \
                mock.patch.object(w, "sync_consultation",
                                  side_effect=lambda j, ex: (self.calls.append(("sync",))
                                                             or {"status": "dry_run", "steps": []})):
            w.process_consultation_job(jobrow["id"])

    def updates(self):
        return [(c[1][1], c[2]) for c in self.calls if c[0] == "update"]

    def test_failed_extraction_keeps_transcript_and_a_bounded_excerpt(self):
        raw = "SECRETREPLY\x00\x07 " + "x" * 5000

        def boom(t, **kw):
            raise ExtractionError(extractor.UNREADABLE_MESSAGE, raw_response=raw,
                                  stop_reason="end_turn")
        with self.assertRaises(ExtractionError):
            self.run_job({"id": "job_f", "audio_key": "consultations/a-1.m4a", "customer_id": "1"},
                         extract=boom)
        ups = self.updates()
        self.assertEqual([u[0] for u in ups], ["processing", "processing", "failed"])
        self.assertEqual(ups[1][1]["result"]["transcript"], "audio text")       # saved early
        failed = ups[2][1]
        self.assertEqual(failed["error"], "Extraction failed: The AI summary couldn't be read (twice).")
        res = failed["result"]
        self.assertEqual((res["transcript"], res["transcript_chars"], res["transcription_seconds"],
                          res["input"], res["extraction"]), ("audio text", 10, 12.0, "audio", None))
        self.assertNotIn("fieldpulse_sync", res)
        fail = res["extraction_failure"]
        self.assertEqual(fail["stop_reason"], "end_turn")
        self.assertEqual(fail["raw_response_chars"], len(raw))
        self.assertLessEqual(len(fail["raw_response_excerpt"]), self.w.RAW_EXCERPT_CHARS)
        self.assertNotIn("\x00", fail["raw_response_excerpt"])
        self.assertTrue(fail["raw_response_excerpt"].startswith("SECRETREPLY"))
        self.assertNotIn("sync", [c[0] for c in self.calls])

    def test_failed_save_with_result_falls_back_to_error_only(self):
        seen = []

        def upd(*a, **k):
            seen.append(k)
            if a[1] == "failed" and k.get("result") is not None:
                raise RuntimeError("too big")
        with mock.patch.object(self.w, "update_job_status", side_effect=upd):
            self.w._fail("job_x", "Extraction failed: x", result={"transcript": "t"})
        self.assertEqual(len(seen), 2)
        self.assertIsNone(seen[1].get("result"))
        self.assertEqual(seen[1]["error"], "Extraction failed: x")

    def test_transcription_failure_leaves_result_untouched(self):
        from transcriber import TranscriptionError

        def bad(p):
            raise TranscriptionError("Transcription returned an empty transcript")
        with mock.patch.object(self.w, "transcribe", side_effect=bad), \
                mock.patch.object(self.w, "get_job", return_value={"id": "job_t",
                                                                    "audio_key": "consultations/a.m4a"}), \
                mock.patch.object(self.w, "download_audio", lambda *a: None), \
                mock.patch.object(self.w, "update_job_status",
                                  side_effect=lambda *a, **k: self.calls.append(("update", a, k))), \
                self.assertRaises(TranscriptionError):
            self.w.process_consultation_job("job_t")
        last = self.updates()[-1]
        self.assertEqual(last[0], "failed")
        self.assertIsNone(last[1].get("result"))

    def test_reprocess_reuses_the_saved_transcript(self):
        row = {"id": "job_r", "audio_key": "consultations/a-1.m4a", "customer_id": "1",
               "status": "queued",
               "result": {"input": "audio", "transcript": "saved words", "transcript_chars": 11,
                          "transcription_seconds": 7.5, "extraction": None,
                          "extraction_failure": {"message": "old"}}}
        self.run_job(row)
        kinds = [c[0] for c in self.calls]
        self.assertNotIn("download", kinds)
        self.assertNotIn("transcribe", kinds)
        self.assertIn(("extract", "saved words"), self.calls)
        ups = self.updates()
        self.assertEqual([u[0] for u in ups], ["processing", "processing", "done"])
        done = ups[-1][1]["result"]
        self.assertEqual((done["input"], done["transcription_seconds"], done["transcript"]),
                         ("audio", 7.5, "saved words"))
        self.assertNotIn("extraction_failure", done)
        self.assertEqual(done["extraction"], {"project_type": "bath"})
        self.assertIn("sync", kinds)

    def test_reprocess_without_transcript_runs_the_whole_job(self):
        self.run_job({"id": "job_w", "audio_key": "consultations/a-1.m4a", "customer_id": "1",
                      "status": "queued", "result": {"transcript": "   "}})
        kinds = [c[0] for c in self.calls]
        self.assertIn("download", kinds)
        self.assertIn(("extract", "audio text"), self.calls)


# --- Process again (admin_panel + route) -----------------------------------------------

def failed_job(**kw):
    row = {"id": "job_abc", "status": "failed", "audio_key": "consultations/a-1.m4a",
           "transcript": None, "error": "Extraction failed: The AI summary couldn't be read (twice).",
           "result": {"input": "audio", "transcript": "saved words", "transcript_chars": 11,
                      "transcription_seconds": 7.5, "extraction": None,
                      "extraction_failure": {"message": extractor.UNREADABLE_MESSAGE,
                                             "stop_reason": "end_turn",
                                             "raw_response_excerpt": "Sorry, no", "raw_response_chars": 9}},
           "customer_id": "42", "customer": {"id": "42", "display_name": "Ann"},
           "source": "3day-app-record", "created_at": "2026-12-28T20:17:00+00:00",
           "updated_at": "2026-12-28T20:18:00+00:00"}
    row.update(kw)
    return row


class FakeRequeue:
    """jobs.requeue_job semantics: guard under the 'lock', then status queued + error cleared."""
    def __init__(self, row):
        self.row, self.restored = row, []

    def requeue(self, job_id, guard):
        if self.row is None:
            return None
        before = dict(self.row)
        reason = guard(before)
        if reason:
            return {"requeued": False, "reason": reason, "job": before}
        self.row.update(status="queued", error=None)
        return {"requeued": True, "job": before}

    def restore(self, job_id, error):
        self.restored.append(error)
        self.row.update(status="failed", error=error)
        return True


class TestRequestReprocess(unittest.TestCase):
    def call(self, row, enqueue=None):
        self.db, self.queued = FakeRequeue(row), []
        with mock.patch.object(ap.jobs, "requeue_job", self.db.requeue, create=True), \
                mock.patch.object(ap.jobs, "restore_failed_job", self.db.restore, create=True), \
                mock.patch.object(ap.queue_setup, "enqueue_consultation",
                                  side_effect=enqueue or (lambda jid: self.queued.append(jid))):
            return ap.request_reprocess("job_abc")

    def test_missing_is_404(self):
        self.assertEqual(self.call(None)[0], 404)

    def test_only_failed_jobs(self):
        for status in ("queued", "processing", "done"):
            with self.subTest(status=status):
                code, body = self.call(failed_job(status=status))
                self.assertEqual(code, 409)
                self.assertIn("failed", body["error"])
                self.assertEqual(self.queued, [])
                self.assertEqual(self.db.row["status"], status)

    def test_nothing_saved_is_409(self):
        code, body = self.call(failed_job(audio_key=None, result=None))
        self.assertEqual(code, 409)
        self.assertEqual(self.queued, [])

    def test_from_saved_transcript(self):
        code, body = self.call(failed_job())
        self.assertEqual((code, body), (202, {"id": "job_abc", "status": "queued", "from": "transcript"}))
        self.assertEqual(self.queued, ["job_abc"])
        self.assertEqual((self.db.row["status"], self.db.row["error"]), ("queued", None))
        # The saved transcript stays for the worker.
        self.assertEqual(self.db.row["result"]["transcript"], "saved words")

    def test_from_pasted_transcript_and_from_recording(self):
        self.assertEqual(self.call(failed_job(audio_key=None, transcript="REP: hi", result=None))[1]["from"],
                         "transcript")
        self.assertEqual(self.call(failed_job(result=None))[1]["from"], "recording")

    def test_queue_down_puts_it_back_to_failed_with_the_old_error(self):
        def boom(jid):
            raise ConnectionError("redis down")
        code, body = self.call(failed_job(), enqueue=boom)
        self.assertEqual(code, 503)
        self.assertEqual(self.db.row["status"], "failed")
        self.assertEqual(self.db.restored, [failed_job()["error"]])

    def test_detail_of_a_failed_row_with_transcript_but_no_extraction(self):
        with mock.patch.object(ap.jobs, "get_job", return_value=failed_job()), \
                mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
            code, d = ap.consultation_detail("job_abc")
        self.assertEqual(code, 200)
        self.assertEqual((d["can_reprocess"], d["reprocess_from"], d["can_send"]),
                         (True, "transcript", False))
        self.assertIsNone(d["extraction"])
        self.assertEqual(d["transcript"], "saved words")
        self.assertEqual(d["extraction_failure"]["stop_reason"], "end_turn")
        self.assertEqual(d["fieldpulse_status"], "not_attempted")
        # Not failed any more (re-queued) -> no stale failure shown, no button.
        with mock.patch.object(ap.jobs, "get_job", return_value=failed_job(status="processing")), \
                mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
            code, d = ap.consultation_detail("job_abc")
        self.assertEqual((d["can_reprocess"], d["extraction_failure"]), (False, None))


class TestReprocessRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import orchestrator
        cls.orch = orchestrator
        cls.client = orchestrator.app.test_client()

    def as_admin(self):
        app = self.orch.app
        hooks = [f for f in app.before_request_funcs.get(None, [])
                 if f.__name__ != "_require_clerk_session"]
        st = ExitStack()
        st.enter_context(mock.patch.dict(app.before_request_funcs, {None: hooks}))
        st.enter_context(mock.patch.object(self.orch.auth, "admin_problem", return_value=None))
        return st

    def test_route_is_thin(self):
        db = FakeRequeue(failed_job())
        queued = []
        with self.as_admin(), \
                mock.patch.object(ap.jobs, "requeue_job", db.requeue, create=True), \
                mock.patch.object(ap.jobs, "restore_failed_job", db.restore, create=True), \
                mock.patch.object(ap.queue_setup, "enqueue_consultation", queued.append):
            r = self.client.post("/admin/consultations/job_abc/reprocess")
            self.assertEqual((r.status_code, r.get_json()["status"]), (202, "queued"))
            r = self.client.post("/admin/consultations/job_abc/reprocess")    # now queued
            self.assertEqual(r.status_code, 409)
        self.assertEqual(queued, ["job_abc"])

    def test_requires_a_session(self):
        app = self.orch.app
        with mock.patch.dict(app.before_request_funcs, {None: [self.orch._require_clerk_session]}), \
                mock.patch.object(ap.jobs, "requeue_job", side_effect=AssertionError("no auth"),
                                  create=True):
            r = self.client.post("/admin/consultations/job_abc/reprocess")
        self.assertEqual(r.status_code, 401)

    def test_route_limit_and_admin_only(self):
        import auth
        import ratelimit
        view = self.orch.app.view_functions["admin_consultation_reprocess"]
        self.assertEqual(getattr(view, "rate_limit", None), ratelimit.UPLOAD)
        chain, v = [], view
        while v is not None:
            chain.append(v.__code__)
            v = getattr(v, "__wrapped__", None)
        self.assertIn(auth.admin_only(lambda: None).__code__, chain)


if __name__ == "__main__":
    logging.disable(logging.NOTSET)
    unittest.main()
