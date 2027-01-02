"""Security chunk B, S3: rate limits (ratelimit.py) on the writing routes.

Offline: the shared stubs from test_fieldpulse_sync (env scrub, network block, jobs /
queue_setup / storage stubs), a FakeRedis injected into ratelimit, a fake clock, and the
Clerk gate replaced by a hook that sets g.clerk_user_id from X-Test-User. All data is
made up. Run:

    /tmp/vi-f88/bin/python -m unittest test_ratelimit -v
"""

import importlib
import logging
import os
import unittest
from contextlib import ExitStack
from unittest import mock

from flask import Flask, g, request

import ratelimit


def setUpModule():
    import test_fieldpulse_sync  # noqa: F401  (stubs + network block, at run time like test_security)


USER_A = "user_2testAAAA"
USER_B = "user_2testBBBB"
T0 = 1_800_000_000.0 - (1_800_000_000 % 3600) + 10    # 10 s into an hour window


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.calls = 0

    def get(self, key):
        self.calls += 1
        v = self.data.get(key)
        return None if v is None else str(v).encode()

    def pipeline(self, transaction=True):
        return _Pipe(self)


class _Pipe:
    def __init__(self, r):
        self.r, self.ops = r, []

    def incr(self, key):
        self.ops.append(("incr", key))

    def expire(self, key, secs):
        self.ops.append(("expire", key))

    def execute(self):
        self.r.calls += 1
        out = []
        for op, key in self.ops:
            if op == "incr":
                self.r.data[key] = self.r.data.get(key, 0) + 1
                out.append(self.r.data[key])
            else:
                out.append(True)
        return out


class BrokenRedis:
    def __init__(self):
        import redis
        self.exc = redis.exceptions.ConnectionError
        self.calls = 0

    def get(self, key):
        self.calls += 1
        raise self.exc("connection refused")

    def pipeline(self, transaction=True):
        self.calls += 1
        raise self.exc("connection refused")


class LimiterCase(unittest.TestCase):
    def use(self, client):
        self.clock = [T0]
        st = ExitStack()
        st.enter_context(mock.patch.object(ratelimit, "_client", client))
        st.enter_context(mock.patch.object(ratelimit, "_now", lambda: self.clock[0]))
        st.enter_context(mock.patch.object(ratelimit, "_skip_until", 0.0))
        st.enter_context(mock.patch.object(ratelimit, "_last_warning", 0.0))
        self.addCleanup(st.close)


class RoutesBase(LimiterCase):
    @classmethod
    def setUpClass(cls):
        import orchestrator
        cls.orch = orchestrator
        cls.client = orchestrator.app.test_client()

    def setUp(self):
        self.redis = FakeRedis()
        self.use(self.redis)

        def fake_gate():
            if request.method == "OPTIONS" or request.path in self.orch._PUBLIC_PATHS:
                return None
            g.clerk_user_id = request.headers.get("X-Test-User")
            return None
        st = ExitStack()
        st.enter_context(mock.patch.dict(self.orch.app.before_request_funcs, {None: [fake_gate]}))
        st.enter_context(mock.patch.dict(os.environ, {"ADMIN_USER_IDS": USER_A,
                                                        "INBOUND_EMAIL_SECRET": "good"}))
        st.enter_context(mock.patch.object(self.orch, "generate_upload_url",
                                           return_value="https://r2.invalid/put"))
        cp = importlib.import_module("carts_panel")
        st.enter_context(mock.patch.object(cp, "request_send", return_value=(202, {"ok": 1})))
        st.enter_context(mock.patch.object(cp, "delete_cart", return_value=(200, {"ok": 1})))
        st.enter_context(mock.patch.object(cp, "list_carts", return_value=(200, {"items": []})))
        st.enter_context(mock.patch.object(cp, "receive_inbound", self.fake_inbound))
        self.addCleanup(st.close)
        self.inbound_calls = []

    def fake_inbound(self, secret, length, read):
        self.inbound_calls.append(secret)
        if secret == "good":
            return 202, {"status": "accepted"}
        return 401, {"error": "unauthorized"}

    def upload_url(self, user, **headers):
        h = {"X-Test-User": user} if user else {}
        h.update(headers)
        return self.client.post("/consultation/upload-url", headers=h,
                                json={"filename": "a.webm", "content_type": "audio/webm"})



class TestOrchestratorRoutes(RoutesBase):
    def test_allows_under_the_limit_then_429_with_retry_after(self):
        for i in range(ratelimit.UPLOAD):
            r = self.upload_url(USER_A)
            self.assertEqual(r.status_code, 200, (i, r.get_json()))
        r = self.upload_url(USER_A)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.get_json()["error"], "rate_limited")
        self.assertEqual(r.headers["Retry-After"], str(3600 - 10))
        self.assertEqual(r.get_json()["retry_after"], 3590)
        # next hour window: allowed again
        self.clock[0] = T0 + 3600
        self.assertEqual(self.upload_url(USER_A).status_code, 200)

    def test_per_user_isolation_and_per_route_budgets(self):
        for _ in range(ratelimit.UPLOAD + 1):
            self.upload_url(USER_A)
        self.assertEqual(self.upload_url(USER_A).status_code, 429)
        self.assertEqual(self.upload_url(USER_B).status_code, 200)       # other user
        r = self.client.post("/carts/cart_1/send", headers={"X-Test-User": USER_A})
        self.assertEqual(r.status_code, 202)                              # other route

    def test_keys_never_contain_user_ids_or_ips(self):
        self.upload_url(USER_A)
        self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "good"},
                         environ_base={"REMOTE_ADDR": "203.0.113.7"})
        joined = " ".join(self.redis.data)
        self.assertNotIn(USER_A, joined)
        self.assertNotIn("203.0.113.7", joined)
        self.assertTrue(all(k.startswith("rl:v1:") for k in self.redis.data))

    def test_limits_per_group(self):
        cases = [("post", "/carts/cart_1/send", ratelimit.FIELDPULSE),
                 ("delete", "/carts/cart_1", ratelimit.DELETE)]
        for method, path, n in cases:
            with self.subTest(path=path):
                for _ in range(n):
                    r = getattr(self.client, method)(path, headers={"X-Test-User": USER_B})
                    self.assertNotEqual(r.status_code, 429)
                r = getattr(self.client, method)(path, headers={"X-Test-User": USER_B})
                self.assertEqual(r.status_code, 429)

    def test_reads_and_health_are_not_limited(self):
        with mock.patch.object(self.orch.jobs, "db_ping", return_value=True, create=True):
            for _ in range(300):
                self.assertEqual(self.client.get("/health").status_code, 200)
                self.assertEqual(self.client.get("/me", headers={"X-Test-User": USER_A}).status_code,
                                 200)
                self.assertEqual(self.client.get("/carts", headers={"X-Test-User": USER_A}).status_code,
                                 200)
        self.assertEqual(self.redis.calls, 0)

    def test_every_route_is_classified(self):
        """Every POST/DELETE except the deprecated admin-only mock routes has a limit; no
        GET has one. A new writing route fails here until it is classified."""
        limited, unlimited_writes, limited_reads = {}, set(), set()
        for rule in self.orch.app.url_map.iter_rules():
            view = self.orch.app.view_functions[rule.endpoint]
            n = getattr(view, "rate_limit", None)
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                key = (method, rule.rule)
                if method == "GET":
                    if n is not None:
                        limited_reads.add(key)
                elif n is None:
                    unlimited_writes.add(key)
                else:
                    limited[key] = n
        self.assertEqual(limited_reads, set())
        self.assertEqual(unlimited_writes, {
            ("POST", "/process-transcript"), ("POST", "/test-with-sample"),
            ("POST", "/process-consultation"), ("POST", "/test-consultation-sample"),
        })
        U, F, D = ratelimit.UPLOAD, ratelimit.FIELDPULSE, ratelimit.DELETE
        self.assertEqual(limited, {
            ("POST", "/consultation/upload-url"): U, ("POST", "/consultation/submit"): U,
            ("POST", "/documents/upload-url"): U, ("POST", "/documents/submit"): U,
            ("POST", "/admin/consultations/<job_id>/send"): F,
            ("POST", "/admin/consultations/<job_id>/reprocess"): U,   # F-206 Process again
            ("POST", "/documents/customers/<customer_id>/send"): F,
            ("POST", "/carts/<cart_id>/send"): F, ("POST", "/carts/<cart_id>/match"): F,
            ("POST", "/carts/<cart_id>/customer"): F,
            ("POST", "/carts/<cart_id>/fill"): F, ("POST", "/carts/<cart_id>/fill/<action>"): F,
            # O2: an Onyx vendor document fills the estimate (same budget as carts).
            ("POST", "/documents/<doc_id>/fill"): F, ("POST", "/documents/<doc_id>/fill/estimate"): F,
            ("POST", "/documents/<doc_id>/fill/<action>"): F,
            # O3: the customer page fill + ✕ / Put back.
            ("POST", "/documents/customers/<customer_id>/fill"): F,
            ("POST", "/documents/customers/<customer_id>/fill/estimate"): F,
            ("POST", "/documents/customers/<customer_id>/fill/<action>"): F,
            ("POST", "/documents/customers/<customer_id>/items/<action>"): F,
            ("DELETE", "/admin/consultations/<job_id>"): D, ("DELETE", "/documents/<doc_id>"): D,
            ("DELETE", "/carts/<cart_id>"): D,
            ("POST", "/inbound/cart"): ratelimit.INBOUND,
            ("POST", "/admin/consultations/<job_id>/title"): ratelimit.RENAME,  # rename a Quick record
        })

    def test_admin_check_still_applies_under_the_limit(self):
        r = self.client.delete("/admin/consultations/job_1", headers={"X-Test-User": USER_B})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.get_json(), {"error": "admin_only"})

    def test_inbound_valid_email_accepted_and_bad_secret_does_not_use_the_budget(self):
        ip = {"REMOTE_ADDR": "198.51.100.20"}
        for _ in range(ratelimit.INBOUND + 50):
            r = self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "bad"},
                                 environ_base=ip)
            self.assertEqual(r.status_code, 401)
        r = self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "good"},
                             environ_base=ip)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.get_json(), {"status": "accepted"})
        for _ in range(ratelimit.INBOUND - 1):
            self.assertEqual(self.client.post("/inbound/cart", headers={
                "X-Inbound-Secret": "good"}, environ_base=ip).status_code, 202)
        n = len(self.inbound_calls)
        r = self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "good"},
                             environ_base=ip)
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(self.inbound_calls), n)          # refused before the handler
        # another IP has its own budget
        self.assertEqual(self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "good"},
                                          environ_base={"REMOTE_ADDR": "198.51.100.21"}
                                          ).status_code, 202)

    def exhaust_inbound(self, ip):
        for _ in range(ratelimit.INBOUND):
            self.assertEqual(self.client.post("/inbound/cart", headers={
                "X-Inbound-Secret": "good"}, environ_base=ip).status_code, 202)
        self.assertEqual(self.client.post("/inbound/cart", headers={
            "X-Inbound-Secret": "good"}, environ_base=ip).status_code, 429)

    def test_f120_wrong_or_missing_secret_stays_401_at_an_exhausted_quota(self):
        ip = {"REMOTE_ADDR": "198.51.100.40"}
        self.exhaust_inbound(ip)
        n, before = len(self.inbound_calls), dict(self.redis.data)
        for headers in ({"X-Inbound-Secret": "bad"}, {}, {"X-Inbound-Secret": ""}):
            with self.subTest(headers=headers):
                r = self.client.post("/inbound/cart", headers=headers, environ_base=ip)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.get_json(), {"error": "unauthorized"})
                self.assertNotIn("Retry-After", r.headers)
        self.assertEqual(len(self.inbound_calls), n)          # handler never entered
        self.assertEqual(self.redis.data, before)             # counter untouched

    def test_f120_unset_config_stays_503_at_an_exhausted_quota(self):
        ip = {"REMOTE_ADDR": "198.51.100.41"}
        self.exhaust_inbound(ip)
        n = len(self.inbound_calls)
        for value in (None, "", "   "):
            env = {k: v for k, v in os.environ.items() if k != "INBOUND_EMAIL_SECRET"}
            if value is not None:
                env["INBOUND_EMAIL_SECRET"] = value
            with self.subTest(value=value), mock.patch.dict(os.environ, env, clear=True):
                r = self.client.post("/inbound/cart", headers={"X-Inbound-Secret": "good"},
                                     environ_base=ip)
                self.assertEqual(r.status_code, 503)
                self.assertEqual(r.get_json(), {"error": "Inbound email is not configured."})
        self.assertEqual(len(self.inbound_calls), n)

    def test_f120_real_receive_inbound_keeps_its_own_guard(self):
        cp = importlib.import_module("carts_panel")
        self.assertEqual(cp.inbound_guard("good"), None)
        self.assertEqual(cp.inbound_guard("bad"), (401, {"error": "unauthorized"}))
        self.assertEqual(cp.inbound_guard(None), (401, {"error": "unauthorized"}))
        with mock.patch.dict(os.environ, {"INBOUND_EMAIL_SECRET": ""}):
            self.assertEqual(cp.inbound_guard("good")[0], 503)

    def test_inbound_keyed_by_one_proxy_hop(self):
        """Render's proxy appends the real address: the LAST X-Forwarded-For entry counts, so
        a client-sent X-Forwarded-For can't move it to a fresh budget."""
        for i in range(ratelimit.INBOUND):
            self.client.post("/inbound/cart", headers={
                "X-Inbound-Secret": "good", "X-Forwarded-For": f"10.0.0.{i % 250}, 198.51.100.30"},
                environ_base={"REMOTE_ADDR": "10.10.10.10"})
        r = self.client.post("/inbound/cart", headers={
            "X-Inbound-Secret": "good", "X-Forwarded-For": "1.2.3.4, 198.51.100.30"},
            environ_base={"REMOTE_ADDR": "10.10.10.10"})
        self.assertEqual(r.status_code, 429)
        r = self.client.post("/inbound/cart", headers={
            "X-Inbound-Secret": "good", "X-Forwarded-For": "198.51.100.31"},
            environ_base={"REMOTE_ADDR": "10.10.10.10"})
        self.assertEqual(r.status_code, 202)


class TestFailOpen(RoutesBase):
    def setUp(self):
        super().setUp()
        self.broken = BrokenRedis()
        self.use(self.broken)

    def test_redis_down_allows_everything_with_one_warning_and_no_ids(self):
        with self.assertLogs("voice_intake.orchestrator.ratelimit", level="WARNING") as cm:
            for _ in range(ratelimit.UPLOAD * 3):
                self.assertEqual(self.upload_url(USER_A).status_code, 200)
            self.assertEqual(self.client.post("/inbound/cart", headers={
                "X-Inbound-Secret": "good"}, environ_base={"REMOTE_ADDR": "203.0.113.9"}
            ).status_code, 202)
        self.assertEqual(len(cm.output), 1, cm.output)
        self.assertNotIn(USER_A, cm.output[0])
        self.assertNotIn("203.0.113.9", cm.output[0])
        self.assertEqual(self.broken.calls, 1)        # then Redis is skipped for 30 s

    def test_retries_redis_after_the_pause_and_warns_at_most_once_a_minute(self):
        with self.assertLogs("voice_intake.orchestrator.ratelimit", level="WARNING") as cm:
            self.upload_url(USER_A)
            self.clock[0] += 31
            self.upload_url(USER_A)                   # tried again, failed again, no 2nd warning
            self.clock[0] += 31
            self.upload_url(USER_A)                   # > 60 s since the warning: warns again
        self.assertEqual(self.broken.calls, 3)
        self.assertEqual(len(cm.output), 2)

    def test_a_view_error_is_not_swallowed_as_a_redis_error(self):
        with mock.patch.object(self.orch, "generate_upload_url",
                               side_effect=self.orch.StorageError("x")):
            self.assertEqual(self.upload_url(USER_A).status_code, 502)

    def test_real_client_against_an_unreachable_port_fails_open_fast(self):
        import time
        with mock.patch.object(ratelimit, "_client", None), \
                mock.patch.dict(os.environ, {"REDIS_URL": "redis://127.0.0.1:9/0"}):
            t = time.monotonic()
            self.assertEqual(self.upload_url(USER_A).status_code, 200)
            self.assertLess(time.monotonic() - t, 2.0)


class TestIpFallback(LimiterCase):
    def test_no_user_id_keys_by_ip(self):
        self.redis = FakeRedis()
        self.use(self.redis)
        app = Flask("t")
        ratelimit.init_app(app)
        ratelimit.init_app(app)                         # idempotent: one ProxyFix only

        @app.post("/x")
        @ratelimit.limit(2)
        def x():
            return {"ok": True}
        c = app.test_client()
        a = {"REMOTE_ADDR": "192.0.2.1"}
        self.assertEqual([c.post("/x", environ_base=a).status_code for _ in range(3)],
                         [200, 200, 429])
        self.assertEqual(c.post("/x", environ_base={"REMOTE_ADDR": "192.0.2.2"}).status_code, 200)



# --- AI summary budget (Quick record, 2026-12-30) -----------------------------------------

class TestWindows(LimiterCase):
    """Optional windows on @limit and the in-view check(): own counters per window."""

    def app(self):
        self.redis = FakeRedis()
        self.use(self.redis)
        app = Flask("t")

        @app.post("/x")
        @ratelimit.limit(5)
        @ratelimit.limit(2, window=ratelimit.DAY_SECONDS)
        def x():
            return {"ok": True}

        @app.post("/c")
        def c():
            g.clerk_user_id = request.headers.get("X-Test-User")
            return ratelimit.check("thing", 2, window=60) or {"ok": True}
        return app.test_client()

    def test_stacked_decorators_keep_separate_keys(self):
        c = self.app()
        self.assertEqual([c.post("/x").status_code for _ in range(3)], [200, 200, 429])
        self.assertEqual(len(self.redis.data), 2)                     # hour key + day key
        self.assertTrue(any(":w86400:" in k for k in self.redis.data))
        self.clock[0] += 3600                                         # new hour, same day
        self.assertEqual(c.post("/x").status_code, 429)               # the daily limit holds

    def test_check_counts_only_when_called_and_resets_with_its_window(self):
        c = self.app()
        h = {"X-Test-User": USER_A}
        self.assertEqual([c.post("/c", headers=h).status_code for _ in range(3)], [200, 200, 429])
        r = c.post("/c", headers=h)
        self.assertLessEqual(int(r.headers["Retry-After"]), 60)
        self.assertEqual(c.post("/c", headers={"X-Test-User": USER_B}).status_code, 200)
        self.clock[0] += 60
        self.assertEqual(c.post("/c", headers=h).status_code, 200)
        self.assertNotIn(USER_A, " ".join(self.redis.data))


class TestAiSummaryBudget(RoutesBase):
    def setUp(self):
        super().setUp()
        self.created = []
        st = ExitStack()
        st.enter_context(mock.patch.object(self.orch, "check_upload", return_value=(None, 10)))
        st.enter_context(mock.patch.object(self.orch, "create_job", side_effect=self.fake_create))
        st.enter_context(mock.patch.object(self.orch, "enqueue_consultation", lambda jid: None))
        self.addCleanup(st.close)

    def fake_create(self, **kw):
        self.created.append(kw.get("mode"))
        return {"id": f"job_{len(self.created)}", "status": "queued"}

    def submit(self, user, quick=True):
        body = {"audio_key": "consultations/0123abcd-0000-4000-8000-000000000000.m4a"}
        if quick:
            body["mode"] = "transcript_only"
        else:
            body["customer_id"] = "42"
        return self.client.post("/consultation/submit", headers={"X-Test-User": user}, json=body)

    def ai_keys(self):
        return [k for k in self.redis.data if "chk:ai_summary" in k]

    def test_hourly_then_daily_counters_are_separate(self):
        H, D = ratelimit.AI_SUMMARY_HOURLY, ratelimit.AI_SUMMARY_DAILY
        self.assertEqual((H, D), (20, 60))
        d0 = 1_800_000_000 - (1_800_000_000 % 86400) + 10          # 10 s into a day
        sent = 0
        for hour in range(4):
            self.clock[0] = d0 + hour * 3600
            for _ in range(H):
                r = self.submit(USER_A)
                if sent < D:
                    self.assertEqual(r.status_code, 202, (hour, sent))
                    sent += 1
                else:
                    self.assertEqual(r.status_code, 429)
            if hour < 3:
                r = self.submit(USER_A)                        # the 21st in this hour
                self.assertEqual(r.status_code, 429)
                self.assertEqual(r.get_json()["error"], "rate_limited")
        self.assertEqual(self.created.count("transcript_only"), D)
        self.clock[0] = d0 + 4 * 3600                                 # fresh hour, same day
        r = self.submit(USER_A)
        self.assertEqual(r.status_code, 429)
        self.assertGreater(int(r.headers["Retry-After"]), 3600)      # the DAY window answers
        self.assertEqual(self.submit(USER_B).status_code, 202)        # another caller
        self.assertEqual(len({k.split(":")[5] for k in self.ai_keys() if ":w86400:" in k}), 2)

    def test_hourly_refusal_does_not_use_the_daily_budget(self):
        for _ in range(ratelimit.AI_SUMMARY_HOURLY + 10):
            self.submit(USER_A)
        day = [v for k, v in self.redis.data.items() if "chk:ai_summary:w86400:" in k]
        self.assertEqual(day, [ratelimit.AI_SUMMARY_HOURLY])

    def test_normal_submits_are_not_counted(self):
        n = ratelimit.UPLOAD - 1               # the UPLOAD limit still applies to every submit
        self.assertGreater(n, ratelimit.AI_SUMMARY_HOURLY)
        for _ in range(n):
            self.assertEqual(self.submit(USER_A, quick=False).status_code, 202)
        self.assertEqual(self.ai_keys(), [])
        self.assertEqual(self.submit(USER_A).status_code, 202)        # the AI budget is untouched

    def test_bad_quick_requests_are_refused_before_the_budget(self):
        r = self.client.post("/consultation/submit", headers={"X-Test-User": USER_A},
                             json={"mode": "transcript_only", "transcript": "x" * 50})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.ai_keys(), [])

    def test_reprocess_of_a_quick_record_uses_the_budget(self):
        import admin_panel
        calls = []
        with mock.patch.object(admin_panel, "reprocess_makes_summary", lambda jid: jid == "job_q"), \
                mock.patch.object(admin_panel, "request_reprocess",
                                  side_effect=lambda jid: calls.append(jid) or (202, {"ok": 1})):
            for _ in range(ratelimit.AI_SUMMARY_HOURLY):
                self.submit(USER_A)
            r = self.client.post("/admin/consultations/job_q/reprocess", headers={"X-Test-User": USER_A})
            self.assertEqual(r.status_code, 429)                      # shared with submit
            self.assertEqual(calls, [])
            r = self.client.post("/admin/consultations/job_n/reprocess", headers={"X-Test-User": USER_A})
            self.assertEqual(r.status_code, 202)                      # a normal job: not counted
            self.assertEqual(calls, ["job_n"])

    def test_fail_open(self):
        self.use(BrokenRedis())
        with self.assertLogs("voice_intake.orchestrator.ratelimit", level="WARNING"):
            for _ in range(ratelimit.AI_SUMMARY_DAILY + 5):
                self.assertEqual(self.submit(USER_A).status_code, 202)


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
