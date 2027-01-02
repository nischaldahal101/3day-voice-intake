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

    # --- Quick record (transcript only) ---------------------------------------------

    def run_quick(self, jobrow, summarize=None):
        summarize = summarize or (lambda t: {"summary": "Plain summary."})
        with mock.patch.object(self.w, "summarize_transcript",
                               side_effect=lambda t: (self.calls.append(("summarize", t))
                                                      or summarize(t))), \
                mock.patch.object(self.w, "extract_consultation",
                               side_effect=AssertionError("no Claude call")), \
                mock.patch.object(self.w, "_match_materials",
                                  side_effect=AssertionError("no catalog match")), \
                mock.patch.object(self.w, "sync_consultation",
                                  side_effect=AssertionError("no FieldPulse")), \
                mock.patch.object(self.w, "get_job", return_value=jobrow), \
                mock.patch.object(self.w, "update_job_status",
                                  side_effect=lambda *a, **k: self.calls.append(("update", a, k))), \
                mock.patch.object(self.w, "download_audio",
                                  side_effect=lambda *a: self.calls.append(("download",))), \
                mock.patch.object(self.w, "transcribe",
                                  side_effect=lambda p: (self.calls.append(("transcribe",))
                                                         or ("quick words", 3.5))):
            self.w.process_consultation_job(jobrow["id"])

    def test_transcript_only_transcribes_saves_and_finishes_without_ai_or_fieldpulse(self):
        self.run_quick({"id": "job_q", "audio_key": "consultations/a-1.m4a",
                        "customer_id": None, "mode": "transcript_only"})
        kinds = [c[0] for c in self.calls]
        self.assertEqual(kinds, ["update", "download", "transcribe", "update", "summarize", "update"])
        ups = self.updates()
        self.assertEqual([u[0] for u in ups], ["processing", "processing", "done"])
        self.assertEqual(ups[1][1]["result"]["transcript"], "quick words")     # F-206 save
        self.assertEqual(ups[2][1]["result"], {
            "input": "audio", "transcript": "quick words", "transcript_chars": 11,
            "transcription_seconds": 3.5, "extraction": None, "transcript_only": True,
            "summary": "Plain summary.",
            "fieldpulse_sync": {"status": "skipped",
                                "message": "Transcript only: nothing sent to FieldPulse."}})

    def test_transcript_only_process_again_with_a_saved_transcript_just_finishes(self):
        self.run_quick({"id": "job_q", "audio_key": "consultations/a-1.m4a", "status": "queued",
                        "mode": "transcript_only",
                        "result": {"input": "audio", "transcript": "saved quick", "transcript_chars": 11,
                                   "transcription_seconds": 2.0, "extraction": None}})
        kinds = [c[0] for c in self.calls]
        self.assertNotIn("download", kinds)
        self.assertNotIn("transcribe", kinds)
        ups = self.updates()
        self.assertEqual([u[0] for u in ups], ["processing", "done"])
        done = ups[-1][1]["result"]
        self.assertEqual((done["transcript"], done["transcription_seconds"], done["transcript_only"]),
                         ("saved quick", 2.0, True))
        self.assertIn(("summarize", "saved quick"), self.calls)      # the summary is made again
        self.assertEqual(done["summary"], "Plain summary.")

    def test_transcript_only_title_goes_to_the_column_not_the_result(self):
        self.run_quick({"id": "job_q", "audio_key": "consultations/a-1.m4a",
                        "customer_id": None, "mode": "transcript_only"},
                       summarize=lambda t: {"summary": "Plain.", "title": "Deck plans"})
        last = self.updates()[-1]
        self.assertEqual(last[0], "done")
        self.assertEqual(last[1]["suggest_title"], "Deck plans")
        self.assertNotIn("title", last[1]["result"])
        self.assertEqual(last[1]["result"]["summary"], "Plain.")

    def test_transcript_only_summary_failure_still_finishes_with_the_transcript(self):
        fail = {"summary_failure": {"message": extractor.SUMMARY_FAILED, "at": "2026-12-30T10:00:00"}}
        self.run_quick({"id": "job_q", "audio_key": "consultations/a-1.m4a",
                        "customer_id": None, "mode": "transcript_only"}, summarize=lambda t: fail)
        ups = self.updates()
        self.assertEqual([u[0] for u in ups], ["processing", "processing", "done"])
        res = ups[-1][1]["result"]
        self.assertEqual((res["transcript"], res["transcript_only"], res["summary_failure"]),
                         ("quick words", True, fail["summary_failure"]))
        self.assertNotIn("summary", res)
        self.assertEqual(res["fieldpulse_sync"]["status"], "skipped")
        self.assertNotIn("error", ups[-1][1])

    def test_transcript_only_process_again_replaces_an_old_summary_failure(self):
        self.run_quick({"id": "job_q", "audio_key": "consultations/a-1.m4a", "status": "queued",
                        "mode": "transcript_only",
                        "result": {"input": "audio", "transcript": "saved quick", "transcript_chars": 11,
                                   "transcription_seconds": 2.0, "extraction": None,
                                   "transcript_only": True,
                                   "summary_failure": {"message": "x", "at": "y"}}})
        res = self.updates()[-1][1]["result"]
        self.assertEqual(res["summary"], "Plain summary.")
        self.assertNotIn("summary_failure", res)

    def test_normal_consultation_never_makes_a_plain_summary(self):
        with mock.patch.object(self.w, "summarize_transcript",
                               side_effect=AssertionError("no plain summary")):
            self.run_job({"id": "job_n", "audio_key": "consultations/a-1.m4a", "customer_id": "1"})
        res = self.updates()[-1][1]["result"]
        self.assertNotIn("summary", res)
        self.assertNotIn("transcript_only", res)

    def test_transcript_only_transcription_failure_fails_the_job(self):
        from transcriber import TranscriptionError

        def bad(p):
            raise TranscriptionError("Transcription returned an empty transcript")
        with mock.patch.object(self.w, "transcribe", side_effect=bad), \
                mock.patch.object(self.w, "extract_consultation", side_effect=AssertionError("no")), \
                mock.patch.object(self.w, "get_job", return_value={
                    "id": "job_q", "audio_key": "consultations/a.m4a", "mode": "transcript_only"}), \
                mock.patch.object(self.w, "download_audio", lambda *a: None), \
                mock.patch.object(self.w, "update_job_status",
                                  side_effect=lambda *a, **k: self.calls.append(("update", a, k))), \
                self.assertRaises(TranscriptionError):
            self.w.process_consultation_job("job_q")
        self.assertEqual(self.updates()[-1][0], "failed")

    def test_other_modes_run_the_normal_pipeline(self):
        for mode in (None, "", "TRANSCRIPT_ONLY", "x"):
            with self.subTest(mode=mode):
                self.calls = []
                self.run_job({"id": "job_n", "audio_key": "consultations/a-1.m4a",
                              "customer_id": "1", "mode": mode})
                kinds = [c[0] for c in self.calls]
                self.assertIn("extract", kinds)
                self.assertIn("sync", kinds)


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

    def restore(self, job_id, error, status="failed"):
        self.restored.append(error)
        self.row.update(status=status, error=error)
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

    def test_transcript_only_job_in_the_detail_and_process_again(self):
        quick = failed_job(mode="transcript_only", customer_id=None, customer=None,
                           error="Transcription failed: x", result=None)
        code, body = self.call(quick)
        self.assertEqual((code, body["from"]), (202, "recording"))
        quick = failed_job(mode="transcript_only", customer_id=None, customer=None)
        self.assertEqual(self.call(quick)[1]["from"], "transcript")
        done = failed_job(mode="transcript_only", customer_id=None, customer=None, status="done",
                          error=None,
                          result={"input": "audio", "transcript": "quick words", "transcript_chars": 11,
                                  "transcription_seconds": 3.5, "extraction": None,
                                  "transcript_only": True,
                                  "fieldpulse_sync": {"status": "skipped", "message": "Transcript only: "
                                                      "nothing sent to FieldPulse."}})
        with mock.patch.object(ap.jobs, "get_job", return_value=done), \
                mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
            code, d = ap.consultation_detail("job_abc")
        self.assertEqual(code, 200)
        self.assertEqual((d["transcript_only"], d["can_send"], d["transcript"], d["customer_name"]),
                         (True, False, "quick words", None))
        self.assertEqual(d["fieldpulse_status"], "not_sent")
        # A normal job says False.
        with mock.patch.object(ap.jobs, "get_job", return_value=failed_job()), \
                mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
            self.assertFalse(ap.consultation_detail("job_abc")[1]["transcript_only"])

    def test_transcript_only_list_row(self):
        rows = [{"id": "job_q", "status": "done", "customer_id": None, "customer": None,
                 "source": "3day-app-record", "mode": "transcript_only", "has_audio": True,
                 "has_paste": False, "input": "audio",
                 "sync": {"status": "skipped", "steps": []}, "writes": [], "legacy_mock": False,
                 "created_at": "2026-12-29T10:00:00+00:00"},
                {"id": "job_n", "status": "done", "customer_id": "4", "customer": {"display_name": "Ann"},
                 "source": "3day-app-record", "has_audio": True, "has_paste": False,
                 "sync": {"status": "dry_run", "steps": []}, "writes": [], "legacy_mock": False,
                 "created_at": "2026-12-29T09:00:00+00:00"}]
        with mock.patch.object(ap.jobs, "list_jobs_for_admin", return_value=rows, create=True):
            code, body = ap.list_consultations()
        self.assertEqual(code, 200)
        q, n = body["items"]
        self.assertEqual((q["transcript_only"], q["customer_name"], q["fieldpulse_status"],
                          q["needs_attention"]), (True, None, "not_sent", False))
        self.assertFalse(n["transcript_only"])
        # Manual send refused: there is nothing extracted to send.
        with mock.patch.object(ap.jobs, "get_job", return_value=failed_job(
                mode="transcript_only", status="done", result={"transcript": "t", "extraction": None})):
            self.assertEqual(ap.request_manual_send("job_abc")[0], 409)


class TestQuickSummaryReprocess(unittest.TestCase):
    """A DONE Quick record whose plain summary failed may be processed again (summary only)."""

    def quick_done(self, **result):
        base = {"input": "audio", "transcript": "quick words", "transcript_chars": 11,
                "transcription_seconds": 3.5, "extraction": None, "transcript_only": True,
                "fieldpulse_sync": {"status": "skipped", "message": "x"}}
        base.update(result)
        return failed_job(mode="transcript_only", customer_id=None, customer=None, status="done",
                          error=None, result=base)

    def call(self, row, enqueue=None):
        self.db, self.queued = FakeRequeue(row), []
        with mock.patch.object(ap.jobs, "requeue_job", self.db.requeue, create=True), \
                mock.patch.object(ap.jobs, "restore_failed_job", self.db.restore, create=True), \
                mock.patch.object(ap.queue_setup, "enqueue_consultation",
                                  side_effect=enqueue or (lambda jid: self.queued.append(jid))):
            return ap.request_reprocess("job_abc")

    def detail(self, row):
        with mock.patch.object(ap.jobs, "get_job", return_value=row), \
                mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
            return ap.consultation_detail("job_abc")[1]

    def test_done_with_summary_failure_can_be_processed_again(self):
        row = self.quick_done(summary_failure={"message": extractor.SUMMARY_FAILED, "at": "t"})
        d = self.detail(row)
        self.assertEqual((d["can_reprocess"], d["reprocess_from"], d["summary"]),
                         (True, "transcript", None))
        self.assertEqual(d["summary_failure"]["message"], extractor.SUMMARY_FAILED)
        code, body = self.call(row)
        self.assertEqual((code, body["from"]), (202, "transcript"))
        self.assertEqual(self.queued, ["job_abc"])

    def test_queue_down_puts_it_back_to_done(self):
        def boom(jid):
            raise ConnectionError("redis down")
        code, _ = self.call(self.quick_done(summary_failure={"message": "x", "at": "t"}), enqueue=boom)
        self.assertEqual(code, 503)
        self.assertEqual((self.db.row["status"], self.db.row["error"]), ("done", None))

    def test_done_with_a_summary_or_normal_done_is_refused(self):
        for row in (self.quick_done(summary="Plain."),
                    self.quick_done(summary_failure={"message": "x"}, transcript=""),
                    failed_job(status="done", summary_failure={"message": "x"})):
            with self.subTest(row=row["result"].get("summary")):
                self.assertEqual(self.call(row)[0], 409)
                self.assertEqual(self.queued, [])

    def test_detail_shows_the_summary_only_for_quick_jobs(self):
        d = self.detail(self.quick_done(summary="We talked about the deck."))
        self.assertEqual((d["summary"], d["summary_failure"], d["can_reprocess"]),
                         ("We talked about the deck.", None, False))
        n = self.detail(failed_job(status="done", result={"transcript": "t", "summary": "x",
                                                          "extraction": {"summary": "y"}}))
        self.assertEqual((n["summary"], n["summary_failure"]), (None, None))


class TestPlainSummary(unittest.TestCase):
    LONG = ("REP: hello Mrs PlantedCustomerZelda we talked about the deck stain and agreed to "
            "call back Friday about the colour")

    def test_too_short_text_matches_the_app(self):
        # UI-56: the app shows this fixed sentence without a Copy button by matching it exactly
        # (3day-app/src/lib/quickRecord.js SUMMARY_TOO_SHORT_TEXT); the two must stay equal.
        app = (Path(__file__).resolve().parent.parent.parent / "3day-app/src/lib/quickRecord.js").read_text()
        self.assertIn("export const SUMMARY_TOO_SHORT_TEXT = '%s'" % extractor.SUMMARY_TOO_SHORT, app)

    def run_sum(self, transcript, create):
        client = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))
        client.with_options = lambda **kw: client
        with mock.patch.object(extractor, "_client", client):
            with self.assertLogs("voice_intake.extractor", level="INFO") as logs:
                out = extractor.summarize_transcript(transcript)
        joined = "\n".join(logs.output)
        self.assertNotIn("PlantedCustomerZelda", joined)       # never the transcript
        self.assertNotIn("SECRETSUMMARY", joined)               # never the summary
        return out

    def test_success_one_call_plain_text(self):
        create = mock.Mock(return_value=reply("SECRETSUMMARY They talked about the deck.\n- Call Friday"))
        out = self.run_sum(self.LONG, create)
        self.assertEqual(out, {"summary": "SECRETSUMMARY They talked about the deck.\n- Call Friday",
                               "title": None})                  # no "Title:" line = no title
        self.assertEqual(create.call_count, 1)
        kw = create.call_args.kwargs
        self.assertEqual((kw["model"], kw["max_tokens"], kw["system"]),
                         (extractor.MODEL, extractor.SUMMARY_MAX_TOKENS, extractor.SUMMARY_PROMPT))
        self.assertLessEqual(kw["max_tokens"], 1500)
        self.assertIn(self.LONG, kw["messages"][0]["content"])

    def test_claude_failure_is_a_summary_failure_not_an_exception(self):
        req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        for exc in (anthropic.APIConnectionError(request=req), RuntimeError("x")):
            with self.subTest(exc=type(exc).__name__):
                out = self.run_sum(self.LONG, mock.Mock(side_effect=exc))
                self.assertEqual(set(out), {"summary_failure"})
                self.assertEqual(out["summary_failure"]["message"], extractor.SUMMARY_FAILED)
                self.assertTrue(out["summary_failure"]["at"])

    def test_empty_or_cut_off_reply_is_a_failure(self):
        out = self.run_sum(self.LONG, mock.Mock(return_value=reply("   ")))
        self.assertEqual(out["summary_failure"]["message"], extractor.SUMMARY_FAILED)
        out = self.run_sum(self.LONG, mock.Mock(return_value=reply("SECRETSUMMARY half", "max_tokens")))
        self.assertEqual(out["summary_failure"]["message"], extractor.SUMMARY_CUT_OFF)

    def test_job_timeout_is_not_swallowed(self):
        class JobTimeoutException(Exception):
            pass
        client = types.SimpleNamespace(messages=types.SimpleNamespace(
            create=mock.Mock(side_effect=JobTimeoutException())))
        client.with_options = lambda **kw: client
        with mock.patch.object(extractor, "_client", client), self.assertRaises(JobTimeoutException):
            extractor.summarize_transcript(self.LONG)

    def test_too_short_transcript_says_so_without_a_call(self):
        for t in ("", "   ", "Hello? Testing one two.", None):
            with self.subTest(t=t):
                create = mock.Mock(side_effect=AssertionError("no call"))
                self.assertEqual(self.run_sum(t, create), {"summary": extractor.SUMMARY_TOO_SHORT})

    def test_long_reply_is_capped(self):
        out = self.run_sum(self.LONG, mock.Mock(return_value=reply("a" * 30000)))
        self.assertEqual(len(out["summary"]), extractor.SUMMARY_MAX_CHARS)
        import admin_panel
        self.assertEqual(admin_panel.SUMMARY_SHOWN_CHARS, extractor.SUMMARY_MAX_CHARS)

    def test_prompts_are_plain_no_sales_or_cost_schema(self):
        for prompt in (extractor.SUMMARY_PROMPT, extractor.SUMMARY_PROMPT_LONG):
            p = prompt.lower()
            for word in ("close score", "close_score", "likelihood", "budget", "cost", "price",
                         "material", "json", "{", "customer", "financing", "score", "dollar",
                         "$", "estimate", "quote"):
                self.assertNotIn(word, p)
            for word in ("plain", "decisions", "next steps", "too short", "never add",
                         "title: ", "never guess", "only if that name was said"):
                self.assertIn(word, p)
            self.assertNotEqual(prompt, extractor.SYSTEM_PROMPT_CONSULT)
        long_p = extractor.SUMMARY_PROMPT_LONG
        for line in ("Key points:", "Decisions:", "Next steps:"):
            self.assertIn("\n" + line + "\n", long_p)
        self.assertIn("up to 15", long_p)
        self.assertIn("Leave out a section completely", long_p)
        self.assertIn("up to 6", extractor.SUMMARY_PROMPT)
        self.assertNotIn("Key points", extractor.SUMMARY_PROMPT)

    # --- Longer summaries + the suggested title (2026-12-30) ---------------------

    def long_transcript(self, words):
        return " ".join(["PlantedCustomerZelda"] + ["word"] * (words - 1))

    def test_length_picks_the_prompt_and_max_tokens(self):
        cases = ((extractor.SUMMARY_LONG_WORDS - 1, extractor.SUMMARY_PROMPT, extractor.SUMMARY_MAX_TOKENS),
                 (extractor.SUMMARY_LONG_WORDS, extractor.SUMMARY_PROMPT_LONG,
                  extractor.SUMMARY_MAX_TOKENS_LONG))
        self.assertEqual((extractor.SUMMARY_MAX_TOKENS, extractor.SUMMARY_MAX_TOKENS_LONG), (1000, 2500))
        for words, prompt, tokens in cases:
            with self.subTest(words=words):
                create = mock.Mock(return_value=reply("Title: Deck plans\n\nSECRETSUMMARY ok."))
                self.run_sum(self.long_transcript(words), create)
                kw = create.call_args.kwargs
                self.assertEqual((kw["system"], kw["max_tokens"]), (prompt, tokens))

    def test_long_reply_with_sections_is_kept_as_written(self):
        body = ("SECRETSUMMARY They went over the whole job.\n\nKey points:\n- Deck is 12 by 16\n"
                "\nNext steps:\n- Send photos Friday")
        out = self.run_sum(self.long_transcript(2000),
                           mock.Mock(return_value=reply("Title: Deck walk-through\n\n" + body)))
        self.assertEqual(out, {"summary": body, "title": "Deck walk-through"})

    def test_title_line_is_split_off_and_cleaned(self):
        cases = {
            "Title: Deck stain call": "Deck stain call",
            "**Title:** \"Deck stain call\"": "Deck stain call",
            "# Title - Deck stain call.": "Deck stain call",
            "title:   Deck\u0007 stain\u202e  call  ": "Deck stain call",
            "Title: " + "word " * 30: None,          # replaced below by a length check
            "Title:": None,
            "Title: ***": None,
        }
        for line, want in cases.items():
            with self.subTest(line=line[:30]):
                title, body = extractor.split_summary_reply(line + "\n\nSECRETSUMMARY body")
                self.assertEqual(body, "SECRETSUMMARY body")
                if line.startswith("Title: word"):
                    self.assertLessEqual(len(title), extractor.SUMMARY_TITLE_MAX)
                    self.assertFalse(title.endswith(" "))
                    self.assertTrue(title.startswith("word word"))
                else:
                    self.assertEqual(title, want)

    def test_no_title_line_keeps_the_whole_reply(self):
        for text in ("Title insurance: was discussed.",
                     "Title-company paperwork is due Friday.\n- Sign it",
                     "Title -company paperwork.",
                     "- Title: a bullet stays a bullet"):
            with self.subTest(text=text):
                self.assertEqual(extractor.split_summary_reply(text), (None, text))
        self.assertEqual(extractor.split_summary_reply("\n\nTitle: X\nbody"), ("X", "body"))

    def test_ai2_title_markdown_and_lead_in_forms(self):
        cases = {
            "**Title**: Deck call\n\nBody": ("Deck call", "Body"),
            "__Title__ : Deck call\nBody": ("Deck call", "Body"),
            "## Title\nDeck call\n\nBody": ("Deck call", "Body"),
            "**Title**\nDeck call\nBody": ("Deck call", "Body"),
            "Title \u2014 Deck call\nBody": ("Deck call", "Body"),
            "\n\n  \nTitle: Deck call\n\nBody": ("Deck call", "Body"),
            "Here is the summary:\nTitle: Deck call\n\nBody": ("Deck call", "Body"),
            "Sure:\n\n**Title:** Deck call\n\nBody": ("Deck call", "Body"),
            # "Title:" + a blank line: the summary keeps its first line
            "Title:\n\nBody line one\nBody two": (None, "Body line one\nBody two"),
            "## Title\n- first bullet\n- second": (None, "- first bullet\n- second"),
        }
        for reply, want in cases.items():
            with self.subTest(reply=reply[:30]):
                self.assertEqual(extractor.split_summary_reply(reply), want)

    def test_ai2_title_never_left_in_the_summary(self):
        # a title line later in the reply (after real text) is still taken out, and used
        reply = "Opening paragraph.\n\nSECRET more text\n\nTitle: Late name\n- bullet"
        title, body = extractor.split_summary_reply(reply)
        self.assertEqual(title, "Late name")
        self.assertEqual(body, "Opening paragraph.\n\nSECRET more text\n\n- bullet")
        self.assertNotIn("Title", body)
        # a real paragraph before an early title line is kept (only "...:" lead-ins are dropped)
        title, body = extractor.split_summary_reply("They met at noon.\nTitle: Deck\nMore.")
        self.assertEqual((title, body), ("Deck", "They met at noon.\nMore."))

    def test_title_only_reply_is_a_failure(self):
        out = self.run_sum(self.LONG, mock.Mock(return_value=reply("Title: SECRETSUMMARY")))
        self.assertEqual(out["summary_failure"]["message"], extractor.SUMMARY_FAILED)

    def test_title_never_in_logs(self):
        create = mock.Mock(return_value=reply("Title: SECRETSUMMARY name\n\nSECRETSUMMARY body"))
        out = self.run_sum(self.LONG, create)           # run_sum asserts no SECRETSUMMARY in logs
        self.assertEqual(out["title"], "SECRETSUMMARY name")


class TestQuickTitle(unittest.TestCase):
    """Rename a Quick record (admin_panel.rename_consultation + POST .../title) and where the
    title shows (list row + search, detail, reprocess_makes_summary)."""

    def rename(self, raw, result=True):
        seen = []
        with mock.patch.object(ap.jobs, "rename_quick_job", create=True,
                               side_effect=lambda jid, t: seen.append(t) or result):
            with self.assertLogs("voice_intake.admin_panel", level="INFO") as logs:
                ap.logger.info("start")
                out = ap.rename_consultation("job_q", raw)
        self.assertNotIn("SECRETNAME", "\n".join(logs.output))
        return out, seen

    def test_rename_cleans_and_saves(self):
        (code, body), seen = self.rename("  SECRETNAME\tdeck\u0000 \u202eplan\n ")
        self.assertEqual((code, body), (200, {"id": "job_q", "title": "SECRETNAME deck plan"}))
        self.assertEqual(seen, ["SECRETNAME deck plan"])
        (code, body), _ = self.rename("Family \U0001F468\u200d\U0001F469 call")
        self.assertEqual(body["title"], "Family \U0001F468\u200d\U0001F469 call")   # emoji joiner kept

    def test_rename_length_and_type_rules(self):
        for raw in (None, "", "   ", "\u0000\u0007", 12, ["x"], "x" * 81):
            with self.subTest(raw=str(raw)[:10]):
                (code, _), seen = self.rename(raw)
                self.assertEqual(code, 400)
                self.assertEqual(seen, [])
        self.assertEqual(self.rename("x" * 80)[0][0], 200)
        self.assertEqual(self.rename("x")[0][0], 200)

    def test_ai3_blank_looking_names_refused_and_length_in_code_points(self):
        for raw in ("\u200d", "\u3164", " \u200d\u3164 ", "\u115f\u1160", "\uffa0", "\u2800\u2800",
                    "\ufe0f", "\u0301\u200b", "\u180e"):
            with self.subTest(raw=ascii(raw)):
                (code, body), seen = self.rename(raw)
                self.assertEqual((code, body), (400, {"error": "Type a name."}))
                self.assertEqual(seen, [])
        self.assertEqual(self.rename("\u3164Deck")[0][0], 200)          # a visible letter is enough
        # 80 emoji = 80 code points (160 UTF-16 units): allowed; 81 refused (the app counts the same way)
        self.assertEqual(self.rename("\U0001F600" * 80)[0][0], 200)
        self.assertEqual(self.rename("\U0001F600" * 81)[0][0], 400)

    def test_rename_unknown_or_not_quick(self):
        self.assertEqual(self.rename("Deck", result=None)[0][0], 404)
        code, body = self.rename("Deck", result=False)[0]
        self.assertEqual((code, body["error"]), (409, "Only a quick record can be renamed."))

    def list_rows(self, rows, q=""):
        with mock.patch.object(ap.jobs, "list_jobs_for_admin", return_value=rows, create=True):
            return ap.list_consultations(search=q)[1]["items"]

    def test_list_title_and_search(self):
        rows = [{"id": "job_q", "mode": "transcript_only", "title": "Deck plans", "status": "done"},
                {"id": "job_n", "mode": None, "title": "stray", "status": "done",
                 "customer": {"display_name": "Ann"}}]
        items = self.list_rows(rows)
        self.assertEqual([i["title"] for i in items], ["Deck plans", None])   # normal: never a title
        self.assertEqual([i["id"] for i in self.list_rows(rows, "deck")], ["job_q"])
        self.assertEqual(self.list_rows(rows, "stray"), [])

    def test_detail_title(self):
        def detail(row):
            with mock.patch.object(ap.jobs, "get_job", return_value=row), \
                    mock.patch.object(ap.jobs, "list_fieldpulse_writes", return_value=[], create=True):
                return ap.consultation_detail("job_q")[1]
        self.assertEqual(detail(failed_job(mode="transcript_only", title="Deck"))["title"], "Deck")
        self.assertIsNone(detail(failed_job(mode="transcript_only"))["title"])
        self.assertIsNone(detail(failed_job(title="Deck"))["title"])

    def test_reprocess_makes_summary(self):
        quick_failed = failed_job(mode="transcript_only", customer_id=None, customer=None)
        quick_done_ok = dict(quick_failed, status="done", result={"transcript": "t", "summary": "x"})
        cases = ((quick_failed, True), (quick_done_ok, False), (failed_job(), False), (None, False))
        for row, want in cases:
            with self.subTest(want=want), mock.patch.object(ap.jobs, "get_job", return_value=row):
                self.assertIs(ap.reprocess_makes_summary("job_abc"), want)


class TestTitleRoute(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import orchestrator
        cls.orch = orchestrator
        cls.client = orchestrator.app.test_client()

    def signed_in(self):
        app = self.orch.app
        hooks = [f for f in app.before_request_funcs.get(None, [])
                 if f.__name__ != "_require_clerk_session"]
        return mock.patch.dict(app.before_request_funcs, {None: hooks})

    def test_any_signed_in_user_and_limit(self):
        import ratelimit
        view = self.orch.app.view_functions["admin_consultation_title"]
        self.assertEqual(view.rate_limit, ratelimit.RENAME)
        with self.signed_in(), \
                mock.patch.object(self.orch.auth, "admin_problem",
                                  side_effect=AssertionError("not admin-only"), create=True), \
                mock.patch.object(ap.jobs, "rename_quick_job", return_value=True, create=True):
            r = self.client.post("/admin/consultations/job_q/title", json={"title": " Deck "})
            self.assertEqual((r.status_code, r.get_json()), (200, {"id": "job_q", "title": "Deck"}))
            r = self.client.post("/admin/consultations/job_q/title", data="nope")
            self.assertEqual(r.status_code, 400)

    def test_requires_a_session(self):
        app = self.orch.app
        with mock.patch.dict(app.before_request_funcs, {None: [self.orch._require_clerk_session]}), \
                mock.patch.object(ap.jobs, "rename_quick_job", side_effect=AssertionError("no auth"),
                                  create=True):
            r = self.client.post("/admin/consultations/job_q/title", json={"title": "x"})
        self.assertEqual(r.status_code, 401)

    def test_job_status_carries_the_title_for_quick_jobs_only(self):
        rows = {"q": {"id": "q", "status": "queued", "created_at": None, "updated_at": None,
                      "mode": "transcript_only", "title": "Deck"},
                "n": {"id": "n", "status": "queued", "created_at": None, "updated_at": None,
                      "mode": None, "title": "Deck"}}
        with self.signed_in(), mock.patch.object(self.orch, "get_job", side_effect=rows.get):
            self.assertEqual(self.client.get("/job-status/q").get_json()["title"], "Deck")
            self.assertIsNone(self.client.get("/job-status/n").get_json()["title"])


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
