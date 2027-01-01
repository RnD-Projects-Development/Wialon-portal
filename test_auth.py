"""
Tests for auth.py: login, the per-client gate, token rules and the login rate limit.
Supabase is replaced by an in-memory store and the portal by a few stand-in routes, so nothing here
touches the network or starts app.py's background jobs.

  python -m unittest test_auth -v      (or: pytest test_auth.py)
"""

import contextlib
import io
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-" + "x" * 32)

import jwt
from flask import Flask, abort, jsonify, request
from werkzeug.middleware.dispatcher import DispatcherMiddleware

import auth


class FakeStore:
    def __init__(self):
        self.rows = {}

    def add(self, username, password, client, email=None):
        row = {"id": str(uuid.uuid4()), "username": username, "email": email, "name": "", "client": client,
               "password_hash": auth.hash_password(password),
               "password_changed_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()}
        self.rows[row["id"]] = row
        return row

    def find(self, column, value):
        for row in self.rows.values():
            stored = row.get(column)
            if stored is not None and str(stored).lower() == str(value).lower():   # citext
                return dict(row)
        return None

    def get(self, account_id):
        row = self.rows.get(account_id)
        return dict(row) if row else None

    def touch_login(self, account_id):
        self.rows[account_id]["last_logged_in"] = datetime.now(timezone.utc).isoformat()

    def set_password(self, account_id, password_hash):
        self.rows[account_id].update(password_hash=password_hash,
                                     password_changed_at=datetime.now(timezone.utc).isoformat())


def make_app():
    app = Flask(__name__)
    auth.init_app(app)
    for path in ("/unilever", "/dashboard", "/api/summary", "/tcs", "/api/tcs/devices",
                 "/sos", "/sos/dashboard", "/api/sos/summary"):
        app.add_url_rule(path, path, (lambda p=path: {"ok": p}))
    app.add_url_rule("/api/review", "review", lambda: {"ok": True}, methods=["POST"])
    for path in ("/down", "/api/down"):      # a portal that is not running
        app.add_url_rule(path, path, lambda: abort(503, "set WIALON_TOKEN in .env and restart"))
    return app


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        auth.STORE = self.store
        auth.LIMITER.reset()
        auth._account_cache.clear()
        auth.COOKIE_SECURE = False   # the test client speaks http, which drops Secure cookies
        self.uni = self.store.add("Hiba.Uni", "secret123", "unilever", email="hiba@example.com")
        self.tcs = self.store.add("tcs_ops", "tcspass1", "tcs")
        self.sos = self.store.add("tpl_SOS", "sospass1", "sos")
        self.client = make_app().test_client()

    def login(self, identifier, password, client=None):
        return (client or self.client).post("/api/login", json={"identifier": identifier, "password": password})

    # ---- identifiers

    def test_identifier_rules(self):
        self.assertTrue(auth.valid_username("hiba.m_1"))
        self.assertFalse(auth.valid_username("ab"))
        self.assertFalse(auth.valid_username("has space"))
        self.assertFalse(auth.valid_username("a@b"))
        self.assertEqual(auth.classify_identifier("  Hiba@Example.COM "), ("email", "hiba@example.com"))
        self.assertEqual(auth.classify_identifier(" Hiba "), ("username", "Hiba"))
        self.assertTrue(auth.valid_email("a@b.co"))
        self.assertFalse(auth.valid_email("a@b"))

    # ---- login

    def test_login_by_username_case_insensitive_and_by_email(self):
        for ident in ("Hiba.Uni", "hiba.uni", "HIBA@example.com"):
            auth.LIMITER.reset()
            r = self.login(ident, "secret123")
            self.assertEqual(r.status_code, 200, ident)
            self.assertEqual(r.get_json()["redirect"], "/unilever")
            self.assertNotIn("password_hash", r.get_json()["account"])
            self.assertIn("HttpOnly", r.headers["Set-Cookie"])

    def test_unknown_account_and_wrong_password_look_the_same(self):
        a = self.login("nobody", "secret123")
        b = self.login("Hiba.Uni", "wrong-pass")
        self.assertEqual((a.status_code, a.get_json()), (401, {"detail": "Invalid credentials"}))
        self.assertEqual((b.status_code, b.get_json()), (401, {"detail": "Invalid credentials"}))

    def test_login_rate_limit_per_identifier(self):
        for _ in range(auth.LOGIN_LIMIT_PER_IDENTIFIER[0]):
            self.assertEqual(self.login("Hiba.Uni", "wrong").status_code, 401)
        r = self.login("hiba.uni", "secret123")
        self.assertEqual(r.status_code, 429)
        self.assertIn("detail", r.get_json())

    # ---- refused sign-ins in the log, new-password rules, response headers

    def test_refused_sign_ins_are_logged_without_what_was_typed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.login("Hiba.Uni", "typed-pass-1")
            self.login("typed-name", "typed-pass-2")
            for _ in range(auth.LOGIN_LIMIT_PER_IDENTIFIER[0]):
                self.login("Hiba.Uni", "typed-pass-1")
        log = out.getvalue()
        self.assertIn("wrong password, account=Hiba.Uni", log)
        self.assertIn("unknown account, account=-", log)
        self.assertIn("too many attempts", log)
        self.assertNotIn("typed-", log)

    def test_new_password_rules(self):
        for bad in ("short1", "elevenchars", "aaaaaaaaaaaaaa", "Password-1234", "my-hiba.uni-login-9"):
            self.assertTrue(auth.password_problem(bad, "Hiba.Uni"), bad)
        self.assertIsNone(auth.password_problem("copper lantern 48 river", "Hiba.Uni"))

    def test_short_existing_password_still_signs_in(self):
        self.store.add("old_user", "abc123", "tcs")
        self.assertEqual(self.login("old_user", "abc123").status_code, 200)

    def test_security_headers_cover_mounted_apps_and_keep_existing_ones(self):
        mounted = Flask("mounted")
        mounted.add_url_rule("/", "home", lambda: ("ok", 200, {"X-Frame-Options": "DENY"}))
        app = make_app()
        app.wsgi_app = auth.security_headers(DispatcherMiddleware(app.wsgi_app, {"/mounted": mounted}))
        client = app.test_client()
        r = client.get("/login")
        for name, value in auth.SECURITY_HEADERS:
            self.assertEqual(r.headers.getlist(name), [value])
        r = client.get("/mounted/")
        self.assertEqual(r.headers.getlist("X-Frame-Options"), ["DENY"])
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    def test_pages_are_not_kept_but_data_and_files_still_are(self):
        app = make_app()
        app.add_url_rule("/page", "page", lambda: "<p>fleet</p>")

        def data():
            r = jsonify(rows=[1, 2])
            r.headers["Cache-Control"] = "private, no-cache"
            r.set_etag("v1")
            return r.make_conditional(request)
        app.add_url_rule("/api/data", "data", data)
        app.wsgi_app = auth.security_headers(app.wsgi_app)
        client = app.test_client()
        self.login("Hiba.Uni", "secret123", client=client)
        self.assertEqual(client.get("/page").headers["Cache-Control"], "no-store")
        self.assertNotIn("no-store", client.get("/auth.js").headers.get("Cache-Control", ""))
        r = client.get("/api/data")
        self.assertEqual(r.headers["Cache-Control"], "private, no-cache")
        again = {"If-None-Match": r.headers["ETag"]}
        r = client.get("/api/data", headers=again)
        self.assertEqual((r.status_code, r.data), (304, b""))          # unchanged: nothing is sent again
        self.login("tcs_ops", "tcspass1", client=client)               # another organisation signs in
        self.assertEqual(client.get("/api/data", headers=again).status_code, 403)
        self.assertEqual(client.get("/page").headers["Location"], "/tcs")

    # ---- the gate

    def test_signed_out_requests_are_refused(self):
        self.assertEqual(self.client.get("/api/summary").status_code, 401)
        self.assertEqual(self.client.get("/api/summary").get_json(), {"detail": "Not authenticated"})
        page = self.client.get("/unilever")
        self.assertEqual((page.status_code, page.headers["Location"]), (302, "/login"))
        self.assertEqual(self.client.get("/login").status_code, 200)

    def test_each_client_sees_only_its_own_portal(self):
        self.login("Hiba.Uni", "secret123")
        self.assertEqual(self.client.get("/api/summary").status_code, 200)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/api/tcs/devices").status_code, 403)
        self.assertEqual(self.client.get("/tcs").headers["Location"], "/unilever")
        self.assertEqual(self.client.get("/").headers["Location"], "/unilever")

        other = make_app().test_client()
        self.login("tcs_ops", "tcspass1", client=other)
        self.assertEqual(other.get("/api/tcs/devices").status_code, 200)
        self.assertEqual(other.get("/api/summary").status_code, 403)
        self.assertEqual(other.get("/dashboard").headers["Location"], "/tcs")
        self.assertEqual(other.get("/api/me").get_json()["client"], "tcs")

    def test_account_without_a_portal_never_loops(self):
        """/login and / once bounced a browser between them forever for an account whose client the running
        code did not know (an FFC account on code without 'ffc'): signed in, but no home page."""
        self.store.add("orphan", "orphan123", "unilever")
        c = make_app().test_client()
        self.assertEqual(self.login("orphan", "orphan123", client=c).status_code, 200)
        orphan = next(a for a in self.store.rows.values() if a["username"] == "orphan")
        orphan["client"] = "retired-client"          # its client is no longer one this code serves
        auth._account_cache.clear()
        r = c.get("/")
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/login?no_portal=1"))
        self.assertIn("portal_session=;", r.headers["Set-Cookie"])        # signed out, not bounced
        page = c.get("/login?no_portal=1")
        self.assertEqual(page.status_code, 200)                            # the form, not another redirect
        self.assertEqual(c.get("/api/summary").status_code, 401)
        # and it cannot sign in again until it has a portal
        auth.LIMITER.reset()
        r = self.login("orphan", "orphan123", client=make_app().test_client())
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("Set-Cookie", r.headers)

    def test_login_page_sends_a_signed_in_account_straight_home(self):
        self.login("tcs_ops", "tcspass1")
        r = self.client.get("/login")
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/tcs"))

    def test_every_client_loads_the_shared_logo_and_fonts(self):
        """The TPL logo and the fonts (theme.py) belong to no one client; they once counted as Unilever's,
        which broke the logo and fonts on the TCS and SOS pages."""
        self.store.add("ffc_ops", "ffcpass1", "ffc")
        assets = ("/static/img/tpl-logo.svg", "/static/fonts/gudea-400-latin.woff2",
                  "/static/fonts/josefin-sans-latin.woff2")
        for user, pw in (("Hiba.Uni", "secret123"), ("tcs_ops", "tcspass1"), ("tpl_SOS", "sospass1"), ("ffc_ops", "ffcpass1")):
            c = make_app().test_client()
            self.assertEqual(self.login(user, pw, client=c).status_code, 200, user)
            for a in assets:
                self.assertEqual(c.get(a).status_code, 200, f"{user} {a}")
        # still not for anyone signed out
        self.assertEqual(self.client.get(assets[0]).headers["Location"], "/login")

    def test_sos_and_unilever_never_see_each_other(self):
        sos = make_app().test_client()
        r = self.login("tpl_sos", "sospass1", client=sos)
        self.assertEqual(r.get_json()["redirect"], "/sos")
        self.assertEqual(sos.get("/sos").status_code, 200)
        self.assertEqual(sos.get("/sos/dashboard").status_code, 200)
        self.assertEqual(sos.get("/api/sos/summary").status_code, 200)
        # Unilever's pages and data, and TCS's, are closed to it
        self.assertEqual(sos.get("/api/summary").status_code, 403)
        self.assertEqual(sos.get("/api/tcs/devices").status_code, 403)
        self.assertEqual(sos.get("/unilever").headers["Location"], "/sos")
        self.assertEqual(sos.get("/dashboard").headers["Location"], "/sos")
        self.assertEqual(sos.get("/").headers["Location"], "/sos")

        self.login("Hiba.Uni", "secret123")
        self.assertEqual(self.client.get("/api/sos/summary").status_code, 403)
        self.assertEqual(self.client.get("/sos").headers["Location"], "/unilever")
        self.assertEqual(self.client.get("/sos/dashboard").headers["Location"], "/unilever")

        tcs = make_app().test_client()
        self.login("tcs_ops", "tcspass1", client=tcs)
        self.assertEqual(tcs.get("/api/sos/summary").status_code, 403)

    def test_logout_clears_the_session(self):
        self.login("Hiba.Uni", "secret123")
        self.assertEqual(self.client.post("/api/logout").status_code, 200)
        self.assertEqual(self.client.get("/api/summary").status_code, 401)

    def test_cross_origin_post_is_refused(self):
        self.login("Hiba.Uni", "secret123")
        r = self.client.post("/api/review", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.client.post("/api/review", headers={"Origin": "http://localhost"}).status_code, 200)

    def test_api_errors_are_json(self):
        self.login("Hiba.Uni", "secret123")
        r = self.client.get("/api/does-not-exist")
        self.assertEqual(r.status_code, 404)
        self.assertIn("detail", r.get_json())

    # ---- tokens

    def test_old_token_rejected_after_password_reset(self):
        token = auth.create_token(self.uni["id"])
        self.assertIsNotNone(auth.account_from_token(token))
        time.sleep(1.1)   # iat is whole seconds
        self.store.set_password(self.uni["id"], auth.hash_password("newpass1"))
        auth._account_cache.clear()
        self.assertIsNone(auth.account_from_token(token))
        self.assertIsNotNone(auth.account_from_token(auth.create_token(self.uni["id"])))

    def test_unavailable_portal_hides_the_cause(self):
        self.login("Hiba.Uni", "secret123")
        for path in ("/down", "/api/down"):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 503)
            self.assertIn("temporarily unavailable", res.text)
            self.assertNotIn("TOKEN", res.text)
            self.assertNotIn(".env", res.text)
        self.assertEqual(self.client.get("/api/down").json, {"detail": auth.UNAVAILABLE})

    def test_expired_token_is_401(self):
        now = int(time.time())
        token = jwt.encode({"sub": self.uni["id"], "iat": now - 7200, "exp": now - 60},
                           os.environ["JWT_SECRET_KEY"], algorithm="HS256")
        r = self.client.get("/api/summary", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 401)

    def test_token_for_deleted_account_is_401(self):
        token = auth.create_token(self.tcs["id"])
        del self.store.rows[self.tcs["id"]]
        r = self.client.get("/api/tcs/devices", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 401)

    def test_refuses_to_start_without_secret(self):
        saved = os.environ.pop("JWT_SECRET_KEY")
        try:
            with self.assertRaises(RuntimeError):
                auth.init_app(Flask("x"))
        finally:
            os.environ["JWT_SECRET_KEY"] = saved


if __name__ == "__main__":
    unittest.main()
