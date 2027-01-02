"""Security chunk A: S1 admin-only routes (ADMIN_USER_IDS) + S2 CORS (CORS_ALLOWED_ORIGINS)
+ S9 access list (ALLOWED_USER_IDS, checked by the REAL Clerk gate with Clerk's SDK doubled).

Offline (stubs + network block from test_fieldpulse_sync). The Clerk gate is replaced by a
tiny hook that sets g.clerk_user_id from the X-Test-User header (the real gate is used
for the 401 checks). Run:

    /tmp/vi-f88/bin/python -m unittest test_security -v
"""

import importlib
import logging
import os
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from flask import Flask, g, request

import auth  # imports no stubbed module (no jobs / queue_setup / storage)

# F-117: this file touches NOTHING in sys.modules when it is loaded. The shared stubs
# (test_fieldpulse_sync: env scrub, network block, jobs/queue_setup/storage stubs + the
# names other suites need) and the panels/orchestrator are imported when the tests RUN.
# test_customer_source replaces sys.modules["jobs"] / ["queue_setup"] at load time and
# test_fieldpulse_sync adds names to whatever stub exists when IT is first loaded, so a
# load-time import here (first in the run) left later suites with a stale stub or a stub
# missing names: the combined run depended on the order of the test modules.


def setUpModule():
    import test_fieldpulse_sync  # noqa: F401


def _mod(name):
    return importlib.import_module(name)

ADMIN = "user_2nickADMIN"
MIKE = "user_2mikeADMIN"
OTHER = "user_2someoneELSE"
IDS_ENV = f" {ADMIN} , ,{MIKE},"            # spaces + empties must be ignored

# Every admin-only route: (method, path, module, function the route calls).
ADMIN_ROUTES = [
    ("post", "/admin/consultations/job_1/send", "admin_panel", "request_manual_send"),
    ("post", "/admin/consultations/job_1/reprocess", "admin_panel", "request_reprocess"),
    ("delete", "/admin/consultations/job_1", "admin_panel", "delete_consultation"),
    ("post", "/documents/customers/42/send", "documents_panel", "request_send"),
    ("delete", "/documents/doc_0123456789ab", "documents_panel", "delete_document"),
    # Deprecated sync routes (mock FieldPulse writer + Claude in-request); app never calls them.
    ("post", "/process-transcript", None, "_handle"),
    ("post", "/test-with-sample", None, "_handle"),
    ("post", "/process-consultation", None, "_handle_consultation"),
    ("post", "/test-consultation-sample", None, "_handle_consultation"),
]

# Reads / uploads: any signed-in user.
OPEN_ROUTES = [
    ("get", "/admin/consultations", "admin_panel", "list_consultations"),
    ("get", "/admin/consultations/job_1", "admin_panel", "consultation_detail"),
    ("get", "/admin/consultations/job_1/audio-url", "admin_panel", "audio_url"),
    ("get", "/documents/customers", "documents_panel", "list_customers"),
    ("get", "/documents/customers/42", "documents_panel", "customer_detail"),
    ("get", "/documents/doc_0123456789ab", "documents_panel", "document_detail"),
    ("post", "/documents/upload-url", "documents_panel", "upload_url"),
]

# Ferguson carts: owner-scoped, NOT admin-only.
CART_ROUTES = [
    ("get", "/carts/address", "cart_address"),
    ("get", "/carts", "list_carts"),
    ("get", "/carts/cart_1", "cart_detail"),
    ("delete", "/carts/cart_1", "delete_cart"),
    ("post", "/carts/cart_1/match", "request_match"),
    ("post", "/carts/cart_1/send", "request_send"),
    ("post", "/carts/cart_1/customer", "link_customer"),
    # E6: fill the customer's existing estimate (owner-scoped, not admin-only).
    ("post", "/carts/cart_1/fill", "request_fill"),
    ("post", "/carts/cart_1/fill/estimate", "request_fill"),
    ("post", "/carts/cart_1/fill/apply", "request_fill"),
    ("post", "/carts/cart_1/fill/undo", "request_fill"),
]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import orchestrator
        cls.orch = orchestrator
        cls.client = orchestrator.app.test_client()

    def as_user(self, admin_ids):
        """Clerk gate replaced: X-Test-User -> g.clerk_user_id. ADMIN_USER_IDS = admin_ids
        (None = unset)."""
        def fake_gate():
            if request.method == "OPTIONS" or request.path in self.orch._PUBLIC_PATHS:
                return None
            g.clerk_user_id = request.headers.get("X-Test-User")
            return None
        st = ExitStack()
        st.enter_context(mock.patch.dict(self.orch.app.before_request_funcs, {None: [fake_gate]}))
        env = {k: v for k, v in os.environ.items()
               if k not in ("ADMIN_USER_IDS", "ALLOWED_USER_IDS")}
        if admin_ids is not None:
            env["ADMIN_USER_IDS"] = admin_ids
        st.enter_context(mock.patch.dict(os.environ, env, clear=True))
        return st

    def stub_targets(self, routes):
        """Every route target returns (200, {"ran": name}); returns the calls dict."""
        calls = {}
        st = ExitStack()
        for _m, _p, mod, name in routes:
            target = _mod(mod) if mod is not None else self.orch

            def fake(*a, _n=name, _t=target, **k):
                calls.setdefault(_n, []).append((a, k))
                if _t is self.orch:
                    return self.orch.jsonify({"ran": _n}), 200
                return 200, {"ran": _n}
            st.enter_context(mock.patch.object(target, name, fake))
        return st, calls

    def call(self, method, path, user=None, **kw):
        headers = {"X-Test-User": user} if user else {}
        body = {"transcript": "hello there", "customer_id": 42} if method == "post" else None
        if body is not None:
            kw.setdefault("json", body)
        return getattr(self.client, method)(path, headers=headers, **kw)


class TestAdminRoutes(Base):
    def test_admin_allowed_on_every_admin_route(self):
        for uid in (ADMIN, MIKE):
            st, calls = self.stub_targets(ADMIN_ROUTES)
            with st, self.as_user(IDS_ENV):
                for method, path, _mod, name in ADMIN_ROUTES:
                    with self.subTest(user=uid, path=path):
                        r = self.call(method, path, uid)
                        self.assertEqual(r.status_code, 200, r.get_json())
                        self.assertEqual(r.get_json(), {"ran": name})
            self.assertEqual(sum(len(v) for v in calls.values()), len(ADMIN_ROUTES))

    def test_admin_user_id_reaches_the_panel(self):
        st, calls = self.stub_targets(ADMIN_ROUTES[:4])
        with st, self.as_user(IDS_ENV):
            self.call("delete", "/admin/consultations/job_1", ADMIN)
        self.assertEqual(calls["delete_consultation"][0][1].get("user_id"), ADMIN)

    def test_non_admin_403_on_every_admin_route_and_nothing_runs(self):
        st, calls = self.stub_targets(ADMIN_ROUTES)
        with st, self.as_user(IDS_ENV):
            for method, path, _mod, _name in ADMIN_ROUTES:
                for uid in (OTHER, ADMIN.lower(), f" {ADMIN}", ""):
                    with self.subTest(path=path, user=uid):
                        r = self.call(method, path, uid or None)
                        self.assertEqual(r.status_code, 403)
                        self.assertEqual(r.get_json(), {"error": "admin_only"})
        self.assertEqual(calls, {})

    def test_403_is_readable_by_the_browser(self):
        """The app must be able to read the 403 body (CORS headers on the error too)."""
        with self.as_user(IDS_ENV):
            r = self.client.delete("/documents/doc_0123456789ab", headers={
                "X-Test-User": OTHER, "Origin": "http://localhost:5173"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "http://localhost:5173")

    def test_unset_or_empty_env_fails_closed(self):
        for env in (None, "", " , ,"):
            st, calls = self.stub_targets(ADMIN_ROUTES)
            with st, self.as_user(env):
                for method, path, _mod, _name in ADMIN_ROUTES:
                    for uid in (ADMIN, OTHER):
                        with self.subTest(env=env, path=path, user=uid):
                            r = self.call(method, path, uid)
                            self.assertEqual(r.status_code, 403)
                            self.assertEqual(r.get_json(), {"error": "admin_not_configured"})
            self.assertEqual(calls, {})

    def test_no_session_stays_401(self):
        st, calls = self.stub_targets(ADMIN_ROUTES)
        with st, mock.patch.dict(self.orch.app.before_request_funcs,
                                 {None: [self.orch._require_clerk_session]}), \
                mock.patch.dict(os.environ, {"ADMIN_USER_IDS": IDS_ENV}):
            for method, path, _mod, _name in ADMIN_ROUTES + [("get", "/me", None, "")]:
                for headers in ({}, {"Authorization": "Bearer not-a-real-token"}):
                    with self.subTest(path=path, headers=bool(headers)):
                        r = getattr(self.client, method)(path, headers=headers)
                        self.assertEqual(r.status_code, 401)
        self.assertEqual(calls, {})

    def test_reads_and_uploads_open_to_any_signed_in_user(self):
        for env in (IDS_ENV, None):
            st, calls = self.stub_targets(OPEN_ROUTES)
            with st, self.as_user(env):
                for method, path, _mod, name in OPEN_ROUTES:
                    with self.subTest(env=env, path=path):
                        kw = {"json": {"filename": "a.pdf", "size": 9}} if method == "post" else {}
                        r = getattr(self.client, method)(path, headers={"X-Test-User": OTHER}, **kw)
                        self.assertEqual(r.status_code, 200, r.get_json())
                        self.assertEqual(r.get_json(), {"ran": name})

    def test_every_writing_route_is_classified(self):
        """Every POST/DELETE route is admin-only, owner-scoped (carts), public with its own
        secret (/inbound/cart), or one of the known any-user uploads. A new one fails here."""
        wrapper_code = auth.admin_only(lambda: None).__code__
        admin_rules, other_writes = set(), set()
        for rule in self.orch.app.url_map.iter_rules():
            for method in rule.methods & {"POST", "DELETE", "PUT", "PATCH"}:
                view = self.orch.app.view_functions[rule.endpoint]
                key = (method, rule.rule)
                # S3: @ratelimit.limit may wrap @auth.admin_only; walk the wraps chain.
                chain = []
                while view is not None:
                    chain.append(view.__code__)
                    view = getattr(view, "__wrapped__", None)
                (admin_rules if wrapper_code in chain else other_writes).add(key)
        self.assertEqual(admin_rules, {
            ("POST", "/admin/consultations/<job_id>/send"),
            ("POST", "/admin/consultations/<job_id>/reprocess"),     # F-206 Process again
            ("DELETE", "/admin/consultations/<job_id>"),
            ("POST", "/documents/customers/<customer_id>/send"),
            ("DELETE", "/documents/<doc_id>"),
            ("POST", "/documents/<doc_id>/fill/<action>"),      # O2: Apply / Undo
            ("POST", "/documents/customers/<customer_id>/fill/<action>"),   # O3: Apply / Undo
            ("POST", "/process-transcript"), ("POST", "/test-with-sample"),
            ("POST", "/process-consultation"), ("POST", "/test-consultation-sample"),
        })
        self.assertEqual({k for k in other_writes if not k[1].startswith("/carts")}, {
            ("POST", "/consultation/upload-url"), ("POST", "/consultation/submit"),
            ("POST", "/documents/upload-url"), ("POST", "/documents/submit"),
            ("POST", "/inbound/cart"),
            # O2: Check again / pick an estimate = read-only preview, any signed-in user.
            ("POST", "/documents/<doc_id>/fill"), ("POST", "/documents/<doc_id>/fill/estimate"),
            # O3: customer page Check again / pick an estimate / ✕ / Put back = any signed-in user.
            ("POST", "/documents/customers/<customer_id>/fill"),
            ("POST", "/documents/customers/<customer_id>/fill/estimate"),
            ("POST", "/documents/customers/<customer_id>/items/<action>"),
            # Rename a Quick record (2026-12-30) = any signed-in user.
            ("POST", "/admin/consultations/<job_id>/title"),
        })


class TestMe(Base):
    def test_me_returns_only_the_flag(self):
        for env, uid, want in ((IDS_ENV, ADMIN, True), (IDS_ENV, MIKE, True),
                               (IDS_ENV, OTHER, False), (None, ADMIN, False), ("", ADMIN, False)):
            with self.subTest(env=env, uid=uid), self.as_user(env):
                r = self.client.get("/me", headers={"X-Test-User": uid})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.get_json(), {"is_admin": want})


class TestCartsUnaffected(Base):
    def test_cart_routes_work_for_their_owner_without_admin(self):
        for env in (IDS_ENV, None):
            calls = []
            st = ExitStack()
            carts_panel = _mod("carts_panel")
            for _m, _p, name in CART_ROUTES:
                st.enter_context(mock.patch.object(
                    carts_panel, name,
                    lambda *a, _n=name, **k: (calls.append((_n, a)) or (200, {"ran": _n}))))
            with st, self.as_user(env):
                for method, path, name in CART_ROUTES:
                    with self.subTest(env=env, path=path):
                        kw = {"json": {"customer_id": 5}} if method == "post" else {}
                        r = getattr(self.client, method)(path, headers={"X-Test-User": OTHER}, **kw)
                        self.assertEqual(r.status_code, 200, r.get_json())
                        self.assertEqual(r.get_json(), {"ran": name})
            # owner scoping unchanged: every panel call gets the signed-in user's id first
            self.assertEqual([a[0] for _n, a in calls], [OTHER] * len(CART_ROUTES))


class TestPublicServerToServer(Base):
    def test_health_and_inbound_cart_without_origin_or_session(self):
        real_gate = {None: [self.orch._require_clerk_session]}
        for env in (IDS_ENV, None):
            with self.subTest(env=env), \
                    mock.patch.dict(self.orch.app.before_request_funcs, real_gate), \
                    mock.patch.dict(os.environ, {"ADMIN_USER_IDS": env or "",
                                                 "INBOUND_EMAIL_SECRET": "s"}), \
                    mock.patch.object(self.orch.jobs, "db_ping", return_value=True, create=True), \
                    mock.patch.object(_mod("carts_panel"), "receive_inbound",
                                      return_value=(202, {"status": "dropped"})) as inbound:
                r = self.client.get("/health")
                self.assertEqual(r.status_code, 200)
                r = self.client.post("/inbound/cart", json={"to": "x"},
                                     headers={"X-Inbound-Secret": "s"})
                self.assertEqual(r.status_code, 202)
                self.assertEqual(r.get_json(), {"status": "dropped"})
                self.assertEqual(inbound.call_args[0][0], "s")


class TestAccessList(Base):
    """S9: the REAL Clerk gate (_require_clerk_session) with Clerk's authenticate_request
    doubled: signed in as the X-Test-User header's id; no header = not signed in."""

    LISTED = "user_2listedPRIVATE"

    def gate(self, allowed, admins=IDS_ENV):
        def fake_auth(req, _opts):
            uid = req.headers.get("X-Test-User")
            return SimpleNamespace(is_signed_in=bool(uid), message=None if uid else "Not signed in.",
                                   payload={"sub": uid, "sid": "sess_1"} if uid else None)
        env = {k: v for k, v in os.environ.items()
               if k not in ("ADMIN_USER_IDS", "ALLOWED_USER_IDS")}
        if admins is not None:
            env["ADMIN_USER_IDS"] = admins
        if allowed is not None:
            env["ALLOWED_USER_IDS"] = allowed
        st = ExitStack()
        st.enter_context(mock.patch.dict(self.orch.app.before_request_funcs,
                                         {None: [self.orch._require_clerk_session]}))
        st.enter_context(mock.patch.object(self.orch._clerk_sdk, "authenticate_request", fake_auth))
        st.enter_context(mock.patch.dict(os.environ, env, clear=True))
        return st

    def test_unset_or_empty_list_allows_every_signed_in_user(self):
        for allowed in (None, "", " , ,"):
            st, calls = self.stub_targets(OPEN_ROUTES[:1])
            with st, self.gate(allowed):
                for uid in (OTHER, ADMIN):
                    with self.subTest(allowed=allowed, uid=uid):
                        r = self.client.get("/me", headers={"X-Test-User": uid})
                        self.assertEqual(r.status_code, 200)
                        self.assertEqual(r.get_json(), {"is_admin": uid == ADMIN})
                        r = self.client.get("/admin/consultations", headers={"X-Test-User": uid})
                        self.assertEqual(r.status_code, 200, r.get_json())
            self.assertEqual(len(calls["list_consultations"]), 2)

    def test_listed_and_admins_allowed_others_403_not_allowed(self):
        allowed = f" {self.LISTED} , ,"
        st, calls = self.stub_targets(OPEN_ROUTES[:1] + ADMIN_ROUTES[:2])
        with st, self.gate(allowed):
            for uid, want_admin in ((self.LISTED, False), (ADMIN, True), (MIKE, True)):
                with self.subTest(uid=uid):
                    r = self.client.get("/me", headers={"X-Test-User": uid})
                    self.assertEqual((r.status_code, r.get_json()), (200, {"is_admin": want_admin}))
                    r = self.client.get("/admin/consultations", headers={"X-Test-User": uid})
                    self.assertEqual(r.status_code, 200)
            # allowed but not an admin: admin_only keeps its own code
            r = self.client.post("/admin/consultations/job_1/send", json={},
                                 headers={"X-Test-User": self.LISTED})
            self.assertEqual((r.status_code, r.get_json()), (403, {"error": "admin_only"}))
            before = {k: len(v) for k, v in calls.items()}
            for method, path in (("get", "/me"), ("get", "/admin/consultations"),
                                 ("delete", "/admin/consultations/job_1"),
                                 ("post", "/consultation/upload-url"), ("get", "/carts"),
                                 ("get", "/no-such-route")):
                with self.subTest(path=path):
                    r = getattr(self.client, method)(path, headers={
                        "X-Test-User": OTHER, "Origin": "http://localhost:5173"})
                    self.assertEqual(r.status_code, 403)
                    self.assertEqual(r.get_json(), {"error": "not_allowed"})
                    # readable by the browser (CORS headers on the 403)
                    self.assertIsNotNone(r.headers.get("Access-Control-Allow-Origin"))
            self.assertEqual({k: len(v) for k, v in calls.items()}, before)

    def test_not_allowed_runs_before_the_rate_limiter(self):
        rl = _mod("ratelimit")
        with self.gate(self.LISTED), mock.patch.object(rl, "_incr") as incr:
            r = self.client.post("/consultation/upload-url", json={},
                                 headers={"X-Test-User": OTHER})
        self.assertEqual(r.status_code, 403)
        incr.assert_not_called()

    def test_admin_env_unset_list_only(self):
        with self.gate(self.LISTED, admins=None):
            r = self.client.get("/me", headers={"X-Test-User": self.LISTED})
            self.assertEqual((r.status_code, r.get_json()), (200, {"is_admin": False}))
            r = self.client.get("/me", headers={"X-Test-User": ADMIN})
            self.assertEqual((r.status_code, r.get_json()), (403, {"error": "not_allowed"}))

    def test_no_session_stays_401_with_the_list_set(self):
        with self.gate(self.LISTED):
            for path in ("/me", "/admin/consultations"):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(r.get_json()["status"], "unauthorized")

    def test_public_routes_and_preflight_unaffected(self):
        with self.gate(self.LISTED), \
                mock.patch.dict(os.environ, {"INBOUND_EMAIL_SECRET": "s"}), \
                mock.patch.object(self.orch.jobs, "db_ping", return_value=True, create=True), \
                mock.patch.object(_mod("carts_panel"), "receive_inbound",
                                  return_value=(202, {"status": "dropped"})):
            self.assertEqual(self.client.get("/health").status_code, 200)
            self.assertEqual(self.client.get("/health", headers={"X-Test-User": OTHER}).status_code, 200)
            r = self.client.post("/inbound/cart", json={"to": "x"},
                                 headers={"X-Inbound-Secret": "s", "X-Test-User": OTHER})
            self.assertEqual(r.status_code, 202)
            r = self.client.options("/me", headers={
                "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization"})
            self.assertEqual(r.status_code, 200)

    def test_ids_never_logged(self):
        with self.gate(self.LISTED), self.assertLogs("voice_intake", logging.DEBUG) as logs:
            self.client.get("/me", headers={"X-Test-User": OTHER})
            self.client.get("/me", headers={"X-Test-User": self.LISTED})
        text = "\n".join(logs.output)
        self.assertIn("not on ALLOWED_USER_IDS", text)
        for uid in (OTHER, self.LISTED, ADMIN, MIKE, "PRIVATE"):
            self.assertNotIn(uid, text)

    def test_helpers(self):
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": ADMIN, "ALLOWED_USER_IDS": self.LISTED}):
            self.assertIsNone(auth.access_problem(self.LISTED))
            self.assertIsNone(auth.access_problem(ADMIN))
            self.assertEqual(auth.access_problem(OTHER), "not_allowed")
            self.assertEqual(auth.access_problem(None), "not_allowed")
            self.assertEqual(auth.access_problem(""), "not_allowed")
            self.assertTrue(auth.is_access_list_configured())
        with mock.patch.dict(os.environ, {"ALLOWED_USER_IDS": " , "}):
            self.assertIsNone(auth.access_problem(None))
            self.assertFalse(auth.is_access_list_configured())


class TestCors(unittest.TestCase):
    def app_with(self, value):
        env = {k: v for k, v in os.environ.items() if k != "CORS_ALLOWED_ORIGINS"}
        if value is not None:
            env["CORS_ALLOWED_ORIGINS"] = value
        with mock.patch.dict(os.environ, env, clear=True):
            app = Flask("cors_test")
            origins = auth.init_app(app)

        @app.get("/x")
        def x():
            return "ok"

        @app.post("/inbound/cart")
        def inbound():
            return "ok", 202
        return app.test_client(), origins

    def preflight(self, client, origin):
        return client.open("/x", method="OPTIONS", headers={
            "Origin": origin, "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "authorization, content-type, sentry-trace, baggage"})

    def test_set_echoes_allowed_and_omits_disallowed(self):
        client, origins = self.app_with(
            " https://app.example.com , https://threeday-voice-intake-1.onrender.com/ ,")
        self.assertEqual(origins, ["https://app.example.com",
                                   "https://threeday-voice-intake-1.onrender.com"])
        for o in ("https://app.example.com", "https://threeday-voice-intake-1.onrender.com"):
            r = client.get("/x", headers={"Origin": o})
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), o)
            p = self.preflight(client, o)
            self.assertEqual(p.headers.get("Access-Control-Allow-Origin"), o)
            allowed = p.headers.get("Access-Control-Allow-Headers", "").lower()
            for h in ("authorization", "content-type", "sentry-trace", "baggage"):
                self.assertIn(h, allowed)
            self.assertIn("DELETE", p.headers.get("Access-Control-Allow-Methods", ""))
        for bad in ("https://evil.example.com", "http://app.example.com",
                    "https://app.example.com.evil.com", "null"):
            with self.subTest(origin=bad):
                r = client.get("/x", headers={"Origin": bad})
                self.assertIsNone(r.headers.get("Access-Control-Allow-Origin"))
                self.assertIsNone(self.preflight(client, bad).headers.get(
                    "Access-Control-Allow-Origin"))

    def test_absent_allows_any_origin_with_one_warning(self):
        """Only an ABSENT variable keeps the old "*" (so a deploy without it changes nothing)."""
        with self.assertLogs("voice_intake.orchestrator.auth", logging.WARNING) as logs:
            client, origins = self.app_with(None)
        self.assertEqual(origins, "*")
        self.assertEqual(sum("CORS_ALLOWED_ORIGINS is not set" in m for m in logs.output), 1)
        for o in ("https://evil.example.com", "http://localhost:5173"):
            self.assertIn(client.get("/x", headers={"Origin": o})
                          .headers.get("Access-Control-Allow-Origin"), ("*", o))
            r = self.preflight(client, o)
            self.assertIn(r.headers.get("Access-Control-Allow-Origin"), ("*", o))

    def test_present_but_empty_allows_no_origin(self):
        """F-116: set to "" / spaces / only commas = set with nothing valid -> [] (no
        browser origin), the "no valid origin" error, never the "not set" warning."""
        for value in ("", "   ", " , ", ",,,"):
            with self.subTest(value=value), \
                    self.assertLogs("voice_intake.orchestrator.auth", logging.INFO) as logs:
                client, origins = self.app_with(value)
            self.assertEqual(origins, [])
            text = "\n".join(logs.output)
            self.assertNotIn("CORS_ALLOWED_ORIGINS is not set", text)
            self.assertIn("has no valid origin", text)
            for o in ("https://unlisted.example", "http://localhost:5173"):
                self.assertIsNone(client.get("/x", headers={"Origin": o})
                                  .headers.get("Access-Control-Allow-Origin"))
                self.assertIsNone(self.preflight(client, o)
                                  .headers.get("Access-Control-Allow-Origin"))
            # server-to-server (no Origin) still works
            self.assertEqual(client.post("/inbound/cart", json={}).status_code, 202)

    def test_invalid_entries_ignored_never_regex(self):
        client, origins = self.app_with("https://*.example.com,https://ok.example.com/path,"
                                        "https://good.example.com,  ^.*$ ")
        self.assertEqual(origins, ["https://good.example.com"])
        self.assertIsNone(client.get("/x", headers={"Origin": "https://a.example.com"})
                          .headers.get("Access-Control-Allow-Origin"))
        client, origins = self.app_with("*")
        self.assertEqual(origins, [])        # set but nothing valid: no browser origin
        self.assertIsNone(client.get("/x", headers={"Origin": "https://a.example.com"})
                          .headers.get("Access-Control-Allow-Origin"))

    def test_server_to_server_without_origin_unaffected(self):
        for value in (None, "https://app.example.com"):
            client, _ = self.app_with(value)
            with self.subTest(value=value):
                self.assertEqual(client.post("/inbound/cart", json={}).status_code, 202)
                self.assertEqual(client.get("/x").status_code, 200)

    def test_real_orchestrator_preflight_still_allows_the_app_headers(self):
        import orchestrator
        r = orchestrator.app.test_client().open(
            "/admin/consultations/job_1", method="OPTIONS", headers={
                "Origin": "http://localhost:5173", "Access-Control-Request-Method": "DELETE",
                "Access-Control-Request-Headers": "authorization, sentry-trace, baggage"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(r.headers.get("Access-Control-Allow-Origin"))


class TestNoUserIdsInActionLogs(Base):
    """F-118: the four successful admin actions, through the real routes and the real
    panel code (only jobs/queue/storage doubled on the panel's own module objects), log
    no Clerk user id anywhere under voice_intake.*; the DB audit field is kept."""

    PRIVATE = "user_review_PRIVATE_ID_0123456789"

    def test_successful_admin_actions_log_no_user_id(self):
        ap, dp = _mod("admin_panel"), _mod("documents_panel")
        done_job = {"id": "job_1", "status": "done", "audio_key": "consultations/a.webm",
                    "result": {"extraction": {"summary": "x"}}}
        doc = {"file_key": "vendor-docs/a.pdf", "customer_id": "42", "customer": {"id": 42}}
        saved = []
        st = ExitStack()
        for obj, name, value in (
                (ap.jobs, "get_job", lambda *a, **k: done_job),
                (ap.jobs, "save_manual_send", lambda jid, e: saved.append(e) or True),
                (ap.jobs, "delete_job", lambda *a, **k: {"deleted": True, "job": done_job,
                                                          "writes_deleted": 2}),
                (ap.queue_setup, "enqueue_manual_send", lambda *a, **k: None),
                (ap.storage, "delete_audio", lambda *a, **k: None),
                (dp.jobs, "delete_vendor_document",
                 lambda *a, **k: {"deleted": True, "document": doc}),
                (dp.jobs, "list_customer_vendor_documents", lambda *a, **k: [doc]),
                (dp.jobs, "get_vendor_material_list", lambda *a, **k: None),
                (dp.queue_setup, "enqueue_vendor_materials", lambda *a, **k: None),
                (dp.storage, "delete_audio", lambda *a, **k: None)):
            st.enter_context(mock.patch.object(obj, name, value, create=True))
        with st, self.as_user(f"{ADMIN},{self.PRIVATE}"), \
                self.assertLogs("voice_intake", logging.DEBUG) as logs:
            for method, path, want in (
                    ("post", "/admin/consultations/job_1/send", 202),
                    ("delete", "/admin/consultations/job_1", 200),
                    ("post", "/documents/customers/42/send", 202),
                    ("delete", "/documents/doc_0123456789ab", 200)):
                with self.subTest(path=path):
                    r = getattr(self.client, method)(
                        path, headers={"X-Test-User": self.PRIVATE},
                        **({"json": {"requested_by": "Nick"}} if method == "post" else {}))
                    self.assertEqual(r.status_code, want, r.get_json())
        text = "\n".join(logs.output)
        for needle in ("manual FieldPulse send queued", "consultation deleted",
                       "manual vendor list send queued", "vendor document deleted"):
            self.assertIn(needle, text)          # the success lines really ran
        self.assertNotIn(self.PRIVATE, text)
        self.assertNotIn("PRIVATE", text)
        # DB audit attribution kept on the manual-send entry
        self.assertEqual(saved[0].get("requested_by_user_id"), self.PRIVATE)


class TestStartupLogs(unittest.TestCase):
    def test_admin_warning_once_when_unset_and_no_ids_logged(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("ADMIN_USER_IDS", "ALLOWED_USER_IDS")}
        with mock.patch.dict(os.environ, env, clear=True), \
                self.assertLogs("voice_intake.orchestrator.auth", logging.INFO) as logs:
            auth.init_app(Flask("a"))
        self.assertEqual(sum("ADMIN_USER_IDS is not set" in m for m in logs.output), 1)
        self.assertEqual(sum("ALLOWED_USER_IDS is not set" in m for m in logs.output), 1)
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": IDS_ENV,
                                          "ALLOWED_USER_IDS": f"{OTHER}, x",
                                          "CORS_ALLOWED_ORIGINS": "https://app.example.com"}), \
                self.assertLogs("voice_intake.orchestrator.auth", logging.INFO) as logs:
            auth.init_app(Flask("b"))
            auth.admin_problem(OTHER)
        text = "\n".join(logs.output)
        self.assertNotIn("ADMIN_USER_IDS is not set", text)
        self.assertNotIn("ALLOWED_USER_IDS is not set", text)
        for uid in (ADMIN, MIKE, OTHER):
            self.assertNotIn(uid, text)

    def test_helpers(self):
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": IDS_ENV}):
            self.assertTrue(auth.is_admin(ADMIN))
            self.assertTrue(auth.is_admin(MIKE))
            self.assertFalse(auth.is_admin(OTHER))
            self.assertFalse(auth.is_admin(None))
            self.assertFalse(auth.is_admin(""))
            self.assertEqual(auth.admin_problem(OTHER), "admin_only")
        with mock.patch.dict(os.environ, {"ADMIN_USER_IDS": ""}):
            self.assertEqual(auth.admin_problem(ADMIN), "admin_not_configured")


if __name__ == "__main__":
    unittest.main(verbosity=2)
