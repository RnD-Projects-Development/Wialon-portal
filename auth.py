"""
Portal sign-in
==============
Username/email + password login for the portal. Each account belongs to one client - "unilever", "sos",
"tcs" or "ffc" - and that decides which interface it can open: a Unilever account gets /unilever, /dashboard
and the Wialon /api/* routes; an SOS account gets /sos, /sos/dashboard and /api/sos/* (the same portal
over SOS's own Wialon account, see tenants.py); a TCS account gets /tcs and /api/tcs/*; an FFC account
gets /fleet-safety/ (FFC Fleet Safety, a separate app mounted by app.py, which checks this same cookie in
ffc/auth.py). None can reach another's pages or data.

Accounts live in the Supabase `accounts` table (supabase_auth_schema.sql). Supabase is used only as
Postgres - not Supabase Auth - and is reached with the service role key, because the table has RLS on
and no policies. The browser never sees a Supabase key.

On login the backend issues its own JWT (HS256, JWT_SECRET_KEY) in an HttpOnly cookie. Every request
is gated in one before_request hook rather than per-route decorators, so a route added later is
protected by default. A token is rejected when its account is gone or when it was issued before the
account's password_changed_at, so resetting a password (create_account.py --reset-password) signs out
every device using the old one.

Config (.env):
  JWT_SECRET_KEY             required; the app refuses to start without it
  JWT_ALGORITHM              HS256 (default), HS384 or HS512
  JWT_EXPIRE_MINUTES         token and cookie lifetime, default 1440
  SUPABASE_SERVICE_ROLE_KEY  service role key; falls back to SUPABASE_KEY
  AUTH_COOKIE_SECURE         default true; false only for plain-http access other than localhost
  AUTH_TRUST_PROXY           true when behind nginx, so rate limits use X-Forwarded-For
"""

import os
import re
import time
import threading
import functools
import mimetypes
from collections import deque
from datetime import datetime, timezone
from urllib.parse import urlparse

import jwt
from passlib.hash import pbkdf2_sha256
from flask import Blueprint, Response, g, jsonify, redirect, request
from werkzeug.exceptions import HTTPException

import supabase_client  # noqa: F401  (loads .env into os.environ)
import tenants

# client -> its home page
CLIENTS = {"unilever": "/unilever", "sos": "/sos", "tcs": "/tcs", "ffc": "/fleet-safety/", "agtl": "/agtl/"}

COOKIE_NAME = "portal_session"
JWT_ALGORITHM = (os.environ.get("JWT_ALGORITHM") or "HS256").strip()
if JWT_ALGORITHM not in ("HS256", "HS384", "HS512"):
    raise RuntimeError(f"JWT_ALGORITHM must be HS256, HS384 or HS512, not {JWT_ALGORITHM}")
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES") or 1440)
COOKIE_SECURE = (os.environ.get("AUTH_COOKIE_SECURE") or "true").strip().lower() != "false"
TRUST_PROXY = (os.environ.get("AUTH_TRUST_PROXY") or "").strip().lower() == "true"
MIN_PASSWORD_LENGTH = 12    # checked when a password is set, never at sign-in: older ones keep working
ACCOUNT_CACHE_SEC = 30      # how long a request may reuse an account lookup instead of asking Supabase

# reachable without a session
PUBLIC_PATHS = {"/login", "/api/login", "/api/logout", "/auth.js", "/favicon.ico"}
# the sign-in page's own images (static/login/)
PUBLIC_PREFIX = "/static/login/"
# need a session, but belong to no one client
SHARED_PATHS = {"/", "/api/me"}
# the look every portal shares (theme.py): the TPL logo and the fonts. Any signed-in account may load
# them; without this they counted as Unilever's, so TCS and SOS pages showed a broken logo and no fonts.
SHARED_PREFIXES = ("/static/img/", "/static/fonts/")

ACCOUNT_FIELDS = "id,username,email,name,client,password_hash,password_changed_at"


# --------------------------------------------------------------------------- identifiers

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{3,30}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_username(value):
    return str(value or "").strip()


def normalize_email(value):
    return str(value or "").strip().lower()


def valid_username(value):
    return bool(USERNAME_RE.match(normalize_username(value)))


def valid_email(value):
    return bool(EMAIL_RE.match(normalize_email(value)))


def classify_identifier(value):
    """The login field's one rule: containing "@" makes it an email, otherwise it is a username.
    Returns (column, normalised value). Usernames cannot contain "@", so the two never overlap."""
    if "@" in str(value or ""):
        return "email", normalize_email(value)
    return "username", normalize_username(value)


# --------------------------------------------------------------------------- passwords

def hash_password(password):
    return pbkdf2_sha256.hash(password)


def verify_password(password, password_hash):
    try:
        return pbkdf2_sha256.verify(password, password_hash)
    except (ValueError, TypeError):
        return False


# what people type to get past a length rule; compared with case, spaces and punctuation removed
COMMON_PASSWORDS = {
    "password1234", "password12345", "password123456", "passwordpassword", "123456789012", "1234567890123",
    "12345678901234", "1234567890123456", "123456123456", "qwertyuiop12", "qwertyuiop123", "qwertyuiopasdf",
    "qwerty123456", "1q2w3e4r5t6y", "administrator", "administrator1", "administrator123", "admin1234567",
    "admin12345678", "adminadminadmin", "adminpassword", "changeme1234", "changemenow123", "welcome12345",
    "welcome123456", "letmein12345", "iloveyou1234", "pakistan1234", "pakistan12345", "trakker12345",
    "tpltrakker123", "tpltrakker1234",
}


def password_problem(password, username=""):
    """Why a new password is not acceptable, as a sentence to show, or None when it is fine."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(set(password)) < 5:
        return "Password repeats too few characters."
    plain = re.sub(r"[\W_]", "", password.lower())
    if plain in COMMON_PASSWORDS:
        return "That password is too common."
    name = re.sub(r"[\W_]", "", str(username or "").lower())
    if name and name in plain:
        return "Password must not contain the username."
    return None


# verified against when no account matches, so an unknown username costs the same time as a known one
_DUMMY_HASH = hash_password("not-a-real-password")


# --------------------------------------------------------------------------- account store

class AccountStore:
    """The accounts table in Supabase. Kept behind one small class so tests can swap in a fake."""

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    def _db(self):
        with self._lock:
            if self._client is None:
                from supabase import create_client
                import supabase_http
                url = os.environ.get("SUPABASE_URL", "").strip()
                key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY") or "").strip()
                if not (url and key):
                    raise RuntimeError("Supabase is not configured (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY)")
                self._client = create_client(url, key, supabase_http.options())
            return self._client

    def find(self, column, value):
        rows = self._db().table("accounts").select(ACCOUNT_FIELDS).eq(column, value).limit(1).execute().data
        return rows[0] if rows else None

    def get(self, account_id):
        rows = self._db().table("accounts").select(ACCOUNT_FIELDS).eq("id", account_id).limit(1).execute().data
        return rows[0] if rows else None

    def touch_login(self, account_id):
        self._db().table("accounts").update({"last_logged_in": _now().isoformat()}).eq("id", account_id).execute()

    def create(self, row):
        return self._db().table("accounts").insert(row).execute().data[0]

    def set_password(self, account_id, password_hash):
        self._db().table("accounts").update({
            "password_hash": password_hash, "password_changed_at": _now().isoformat(),
        }).eq("id", account_id).execute()


STORE = AccountStore()

_cache_lock = threading.Lock()
_account_cache = {}   # id -> (expires_at, account)


def _cached_account(account_id):
    now = time.time()
    with _cache_lock:
        hit = _account_cache.get(account_id)
        if hit and hit[0] > now:
            return hit[1]
    account = STORE.get(account_id)
    with _cache_lock:
        _account_cache[account_id] = (now + ACCOUNT_CACHE_SEC, account)
    return account


def account_payload(account):
    """The one shape an account is returned in. Never includes password_hash."""
    return {k: account.get(k) or "" for k in ("id", "username", "email", "name", "client")}


# --------------------------------------------------------------------------- tokens

def _now():
    return datetime.now(timezone.utc)


def _secret():
    return os.environ.get("JWT_SECRET_KEY", "").strip()


def create_token(account_id):
    now = int(time.time())
    return jwt.encode({"sub": str(account_id), "iat": now, "exp": now + JWT_EXPIRE_MINUTES * 60},
                      _secret(), algorithm=JWT_ALGORITHM)


def _parse_ts(value):
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def account_from_token(token):
    """The account a token belongs to, or None when the token is bad, expired, its account is gone,
    or it was issued before the account's password last changed."""
    if not token:
        return None
    try:
        claims = jwt.decode(token, _secret(), algorithms=[JWT_ALGORITHM], options={"require": ["sub", "iat", "exp"]})
    except jwt.PyJWTError:
        return None
    try:
        account = _cached_account(claims["sub"])
    except Exception as e:
        print(f"[Auth] account lookup failed: {e}")
        return None
    if not account:
        return None
    changed = account.get("password_changed_at")
    # iat is whole seconds, so compare against the change time floored to the second
    if changed and int(claims["iat"]) < int(_parse_ts(changed).timestamp()):
        return None
    return account


def _request_token():
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get(COOKIE_NAME)


def _set_session_cookie(response, token):
    response.set_cookie(COOKIE_NAME, token, max_age=JWT_EXPIRE_MINUTES * 60, httponly=True,
                        secure=COOKIE_SECURE, samesite="Lax", path="/")
    return response


def _clear_session_cookie(response):
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True, secure=COOKIE_SECURE, samesite="Lax")
    return response


# --------------------------------------------------------------------------- rate limiting

class RateLimiter:
    """Sliding-window counter per key, in memory. Fine for this one-process app (see the note at the
    foot of app.py); would need Redis if the portal ever ran as several processes."""

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key, limit, window_sec):
        """Record one attempt; False when the key has already used `limit` in the last window."""
        now = time.time()
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - window_sec:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True

    def reset(self):
        with self._lock:
            self._hits.clear()


LIMITER = RateLimiter()
LOGIN_LIMIT_PER_IDENTIFIER = (5, 60)
LOGIN_LIMIT_PER_IP = (20, 60)


def _client_ip():
    if TRUST_PROXY:
        # nginx appends the address it saw, so the last hop is the one a client cannot forge
        forwarded = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if forwarded:
            return forwarded[-1]
    return request.remote_addr or "-"


def _log_refused(reason, account=None):
    """One line in the server log per refused sign-in. Names only a real account: what was typed for an
    unknown one is left out, because people type passwords into the username box by mistake."""
    who = account["username"] if account else "-"
    print(f"[Auth] {_now().isoformat(timespec='seconds')} sign-in refused: {reason}, account={who}, ip={_client_ip()!r}",
          flush=True)


# --------------------------------------------------------------------------- response headers

SECURITY_HEADERS = [
    ("X-Frame-Options", "SAMEORIGIN"),                       # no other site may show these pages in a frame
    ("Content-Security-Policy", "frame-ancestors 'self'"),   # the same rule, for current browsers
    ("X-Content-Type-Options", "nosniff"),                   # a file is only ever what its type says
    ("Referrer-Policy", "strict-origin-when-cross-origin"),  # other sites see our address, not the page
]


def security_headers(wsgi_app):
    """Wraps the whole site, so the mounted apps (FFC, TCS trips, AGTL) get the headers as well. A header
    a response already carries is left as it is.

    HTML pages are also marked no-store, so Back after signing out or switching accounts asks the server
    instead of showing the last account's page from the browser's cache. Only pages: report data keeps its
    "no-cache" and ETag (send_cached, TCS trips' /api/data), so an unchanged report still costs a 304 and
    the gate still checks the account before the browser may reuse its copy. Static files are untouched."""
    # Python on Windows takes file types from the registry, where another program may have made .js
    # text/plain; with nosniff the browser would then refuse the script
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")

    def wrapped(environ, start_response):
        def start(status, headers, exc_info=None):
            have = {name.lower() for name, _ in headers}
            headers = list(headers) + [h for h in SECURITY_HEADERS if h[0].lower() not in have]
            kind = next((v for n, v in headers if n.lower() == "content-type"), "")
            if kind.lower().startswith("text/html") and "cache-control" not in have:
                headers.append(("Cache-Control", "no-store"))
            return start_response(status, headers, exc_info)
        return wsgi_app(environ, start)
    return wrapped


# --------------------------------------------------------------------------- the gate

def path_client(path):
    """Which client a path belongs to: /tcs is TCS, /fleet-safety is FFC, /sos and /api/sos/* are SOS, and
    everything else is the Unilever (Wialon) portal. (FFC's paths only reach this app when FFC is not
    running, for its 503 page: otherwise FFC's own app takes them.)"""
    if path == "/tcs" or path.startswith("/tcs/") or path.startswith("/api/tcs/"):
        return "tcs"
    if path == "/fleet-safety" or path.startswith("/fleet-safety/"):
        return "ffc"
    if path == "/agtl" or path.startswith("/agtl/"):
        return "agtl"
    tenant = tenants.for_path(path)
    return tenant.key if tenant else "unilever"


def _deny(status, detail):
    return jsonify({"detail": detail}), status


def _gate():
    path = request.path
    is_api = path.startswith("/api/")

    # Cookies ride along on cross-site requests, so refuse a state-changing request from another origin.
    # SameSite=Lax already stops cross-site POSTs carrying the cookie; this covers older browsers too.
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and origin != "null" and urlparse(origin).netloc != request.host:
            return _deny(403, "Cross-origin request refused")

    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIX):
        return None

    account = account_from_token(_request_token())
    if not account:
        if is_api:
            return _deny(401, "Not authenticated")
        return _clear_session_cookie(redirect("/login"))
    g.current_account = account

    home = CLIENTS.get(account.get("client"))
    if not home:
        # Sign the account out rather than redirect it: /login would see a valid cookie and send it back
        # to /, and the two would bounce forever (an account whose client this code does not know)
        if is_api:
            return _deny(403, "This account has no portal assigned")
        return _clear_session_cookie(redirect("/login?no_portal=1"))
    if path == "/":
        return redirect(home)
    if path in SHARED_PATHS or path.startswith(SHARED_PREFIXES):
        return None
    if path_client(path) != account["client"]:
        return _deny(403, "Not available for this account") if is_api else redirect(home)
    return None


def login_required(view):
    """For a view that must be signed in regardless of the gate (the gate already covers every route;
    this is for code paths that want the check spelled out). Exposes g.current_account."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        account = getattr(g, "current_account", None) or account_from_token(_request_token())
        if not account:
            return _deny(401, "Not authenticated")
        g.current_account = account
        return view(*args, **kwargs)
    return wrapper


# --------------------------------------------------------------------------- routes

bp = Blueprint("auth", __name__)


@bp.route("/api/login", methods=["POST"])
def api_login():
    body = request.get_json(silent=True) or {}
    identifier = str(body.get("identifier") or "")
    password = str(body.get("password") or "")
    column, value = classify_identifier(identifier)

    if not LIMITER.hit(("login-ip", _client_ip()), *LOGIN_LIMIT_PER_IP) or \
       not LIMITER.hit(("login-id", value.lower()), *LOGIN_LIMIT_PER_IDENTIFIER):
        _log_refused("too many attempts")
        return _deny(429, "Too many sign-in attempts. Please wait a minute and try again.")

    if not value or not password:
        return _deny(400, "Enter your username or email and your password")

    try:
        account = STORE.find(column, value)
    except Exception as e:
        print(f"[Auth] login lookup failed: {e}")
        return _deny(503, "Sign-in is unavailable right now. Please try again shortly.")

    # Same work and same answer whether the account is missing or the password is wrong
    if not verify_password(password, account["password_hash"] if account else _DUMMY_HASH) or not account:
        _log_refused("wrong password" if account else "unknown account", account)
        return _deny(401, "Invalid credentials")

    if account.get("client") not in CLIENTS:
        # a real account, but no portal it can open: no session, so it can never loop between pages
        _log_refused("no portal assigned", account)
        return _deny(403, "This account has no portal assigned. Please contact the administrator.")

    try:
        STORE.touch_login(account["id"])
    except Exception as e:
        print(f"[Auth] could not record last_logged_in: {e}")

    response = jsonify({
        "account": account_payload(account),
        "redirect": CLIENTS[account["client"]],
    })
    return _set_session_cookie(response, create_token(account["id"]))


@bp.route("/api/logout", methods=["POST"])
def api_logout():
    return _clear_session_cookie(jsonify({"message": "Logged out"}))


@bp.route("/api/me")
@login_required
def api_me():
    return jsonify(account_payload(g.current_account))


@bp.route("/login")
def login_page():
    """Same rule as the gate: only an account with a portal is sent on. Anything else gets the form, with
    its cookie cleared, so /login and / can never send a browser back and forth."""
    account = account_from_token(_request_token())
    if account and account.get("client") in CLIENTS:
        return redirect(CLIENTS[account["client"]])
    response = Response(_login_html(), mimetype="text/html")
    return _clear_session_cookie(response) if request.cookies.get(COOKIE_NAME) else response


@bp.route("/auth.js")
def auth_js():
    return Response(PAGE_SCRIPT, mimetype="application/javascript")


def _api_error(e):
    """JSON {detail} for every /api error, so Flask's HTML error pages never reach the API. A portal that
    is not running (503) names its cause, such as a missing .env entry, in the log only: users get a plain
    message."""
    is_api = request.path.startswith("/api/")
    if isinstance(e, HTTPException) and e.code == 503:
        print(f"[Portal] 503 on {request.path}: {e.description}")
        return _deny(503, UNAVAILABLE) if is_api else Response(UNAVAILABLE_HTML, status=503, mimetype="text/html")
    if not is_api:
        return e
    if isinstance(e, HTTPException):
        return _deny(e.code, e.description or e.name)
    print(f"[Auth] unhandled error on {request.path}: {e!r}")
    return _deny(500, "Internal server error")


def init_app(app):
    """Wire sign-in into the app. Refuses to start without JWT_SECRET_KEY: there is no default."""
    if not _secret():
        raise RuntimeError("JWT_SECRET_KEY is not set. Add a long random value to .env "
                           "(python -c \"import secrets; print(secrets.token_urlsafe(48))\").")
    app.register_blueprint(bp)
    app.before_request(_gate)
    app.register_error_handler(HTTPException, _api_error)


# --------------------------------------------------------------------------- frontend

UNAVAILABLE = "This portal is temporarily unavailable. Please try again shortly."

# Shown in place of a portal that is not running. The reason goes to the server log (_api_error).
UNAVAILABLE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Temporarily unavailable · TPL Trakker</title>
  <link rel="icon" type="image/png" href="/static/login/mark.png">
  <style>
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 1.5rem;
           font-family: Inter, system-ui, -apple-system, 'Segoe UI', sans-serif; color: #101114; background: #f8f8f9; }
    main { width: 100%; max-width: 27rem; padding: 2rem; text-align: center; background: #fff;
           border: 1px solid #e7e8ec; border-radius: .75rem; box-shadow: 0 .75rem 2rem -.75rem rgba(16,17,20,.1); }
    img { height: 3rem; }
    h1 { margin: 1rem 0 .5rem; font-size: 1.4rem; }
    p { margin: 0 0 1.5rem; line-height: 1.5; color: #5d616b; }
    button { padding: .7rem 1.25rem; margin: .25rem; font: inherit; font-weight: 600; cursor: pointer;
             border: 1px solid #ad282c; border-radius: .4rem; background: #ad282c; color: #fff; }
    button.plain { background: #fff; color: #ad282c; }
  </style>
</head>
<body>
  <main>
    <img src="/static/login/mark.png" alt="">
    <h1>Temporarily unavailable</h1>
    <p>""" + UNAVAILABLE + """ If this continues, contact your administrator.</p>
    <button onclick="location.reload()">Try again</button>
    <button class="plain" onclick="portalSignOut()">Sign out</button>
  </main>
  <script src="/auth.js"></script>
</body>
</html>
"""

# Loaded by every portal page: sends a page back to /login when its session lapses mid-use, and
# gives the header's sign-out button something to call.
PAGE_SCRIPT = r"""
(function () {
  const nativeFetch = window.fetch.bind(window);
  window.fetch = async function (...args) {
    const res = await nativeFetch(...args);
    if (res.status === 401) window.location.href = '/login';
    return res;
  };
  // A page the browser kept whole in memory (Back / Forward) comes back without asking the server, and may
  // be another account's: hide it and load it afresh, so the server decides what this account sees.
  window.addEventListener('pageshow', function (e) {
    if (!e.persisted) return;
    document.documentElement.style.visibility = 'hidden';
    window.location.reload();
  });
  window.portalSignOut = function () {
    // never let the network call hold the person on the page
    nativeFetch('/api/logout', { method: 'POST' }).catch(() => {}).finally(() => { window.location.href = '/login'; });
    setTimeout(() => { window.location.href = '/login'; }, 1500);
  };
})();
"""



# Where "Contact us." points. Unset, the link shows a short note instead of going anywhere.
CONTACT_URL = (os.environ.get("AUTH_CONTACT_URL") or "").strip()


def _login_html():
    from html import escape
    href = escape(CONTACT_URL, quote=True) if CONTACT_URL else "#"
    return LOGIN_HTML.replace("{{CONTACT_HREF}}", href)


# The TPL Trakker sign-in page. Its images live in static/login/ and are served before sign-in
# (see _gate). The map panel is cropped from the design mockup in UI/.
LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Sign in · TPL Trakker</title>
  <link rel="icon" type="image/png" href="/static/login/mark.png">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Inter+Tight:wght@700;800&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #f8f8f9;
      --ink: #101114;
      --ink2: #1c1d21;
      --ink3: #5d616b;
      --muted: #8a8e97;
      --edge: #e7e8ec;
      --field-edge: #d9dbe1;
      --red: #ad282c;
      --red-hi: #b92d31;
      --red-soft: rgba(173, 40, 44, 0.14);
    }
    /* Everything below is in rem/em off this one size. It follows whichever of the window's width
       and height is tighter, so the whole page always fits on one screen with no scrolling. */
    html { font-size: clamp(10px, min(0.4vw + 7px, 2.35vh), 15px); }
    * { box-sizing: border-box; }
    html, body { margin: 0; height: 100%; }
    body {
      font-family: 'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif;
      color: var(--ink);
      background: radial-gradient(120% 90% at 20% 40%, #ffffff 0%, var(--bg) 60%, #f3f3f5 100%);
      -webkit-font-smoothing: antialiased;
      overflow-x: hidden;
    }

    /* ---------- map panel ---------- */
    .map {
      position: fixed; top: 0; right: 0; bottom: 0; width: 55%;
      background: url('/static/login/map.webp') left center / cover no-repeat;
      -webkit-mask-image: linear-gradient(to right, transparent 0%, #000 18%);
              mask-image: linear-gradient(to right, transparent 0%, #000 18%);
      pointer-events: none;
    }

    /* ---------- decorations ---------- */
    .deco { position: fixed; pointer-events: none; }
    .deco-arcs { top: 0; left: 0; width: 11rem; height: 11rem; }
    .deco-tiles { left: -2.5rem; bottom: -2.5rem; width: 14rem; height: 16.5rem; }

    /* ---------- layout ---------- */
    .shell {
      position: relative; z-index: 1;
      min-height: 100vh; min-height: 100dvh; width: 56%;
      display: flex; align-items: center; justify-content: center;
      padding: 2rem 1.5rem;
    }
    .col { width: 100%; max-width: 27rem; display: flex; flex-direction: column; align-items: center; }

    h1 {
      font-family: 'Inter Tight', 'Inter', sans-serif;
      font-weight: 800; font-size: 2.9rem;
      letter-spacing: -0.045em; line-height: 1;
      margin: 0; color: var(--ink); text-align: center;
    }
    h1 span { color: var(--red); }
    .sub {
      margin: 0.6rem 0 1.4rem; font-size: 1rem; font-weight: 500;
      color: var(--ink3); text-align: center; letter-spacing: -0.005em;
    }

    .card {
      width: 100%; background: #fff;
      border: 1px solid var(--edge); border-radius: 0.75rem;
      box-shadow: 0 1px 2px rgba(16,17,20,.04), 0 0.75rem 2rem -0.75rem rgba(16,17,20,.10);
      padding: 1.5rem 1.6rem 1.15rem;
    }

    label.lbl { display: block; font-size: 0.875rem; font-weight: 700; color: var(--ink2); margin: 0 0 0.45rem 0.125rem; letter-spacing: -0.01em; }
    .group + .group { margin-top: 1rem; }

    .field {
      display: flex; align-items: center; gap: 0.75em;
      height: 2.85rem; padding: 0 0.95em;
      font-size: 0.9rem;
      background: #fff; border: 1.5px solid var(--field-edge); border-radius: 0.5rem;
      transition: border-color 140ms, box-shadow 140ms;
    }
    .field:focus-within { border-color: var(--red); box-shadow: 0 0 0 0.25rem var(--red-soft); }
    .field.invalid { border-color: #d33a3f; }
    .field svg { flex: none; width: 1.3em; height: 1.3em; color: var(--muted); }
    .field input {
      flex: 1; min-width: 0; height: 100%; border: 0; outline: 0; background: transparent;
      font: 500 1em 'Inter', sans-serif; color: var(--ink);
    }
    .field input::placeholder { color: var(--muted); font-weight: 400; }
    .eye { flex: none; border: 0; background: none; padding: 0.3em; margin-right: -0.3em; cursor: pointer; color: var(--muted); display: flex; border-radius: 0.375em; font-size: 1em; }
    .eye:hover { color: var(--ink2); }
    .eye:focus-visible { outline: 2px solid var(--red); outline-offset: 2px; }
    .note { margin: 0.4rem 0.125rem 0; font-size: 0.8125rem; color: #c3323a; }
    .note[hidden] { display: none; }

    .alert {
      display: flex; gap: 0.6em; align-items: flex-start;
      margin-bottom: 1.25rem; padding: 0.75em 0.9em; border-radius: 0.5rem;
      background: #fdf0f0; border: 1px solid #f5d0d1; color: #8f1d22; font-size: 0.875rem; font-weight: 500;
    }
    .alert[hidden] { display: none; }
    .alert svg { flex: none; width: 1.25em; height: 1.25em; margin-top: 0.05em; }

    .btn {
      position: relative; width: 100%; height: 2.85rem; margin-top: 1.4rem;
      display: flex; align-items: center; justify-content: center; gap: 0.6em;
      border: 0; border-radius: 0.4rem; cursor: pointer;
      background: linear-gradient(180deg, var(--red-hi) 0%, var(--red) 55%, #a2252a 100%);
      color: #fff; font: 600 0.975rem 'Inter', sans-serif; letter-spacing: -0.01em;
      box-shadow: 0 1px 0 rgba(255,255,255,.18) inset, 0 0.375rem 1rem -0.375rem rgba(149,31,35,.55);
      transition: filter 140ms, transform 140ms, box-shadow 140ms;
    }
    .btn:hover:not(:disabled) { filter: brightness(1.06); box-shadow: 0 1px 0 rgba(255,255,255,.18) inset, 0 0.6rem 1.4rem -0.5rem rgba(149,31,35,.6); }
    .btn:active:not(:disabled) { transform: translateY(1px); }
    .btn:focus-visible { outline: 3px solid var(--red-soft); outline-offset: 3px; }
    .btn:disabled { opacity: .7; cursor: not-allowed; }
    .btn svg { width: 1.3em; height: 1.3em; }
    .btn .arrow { position: absolute; right: 1.1em; top: 50%; transform: translateY(-50%); transition: transform 160ms; }
    .btn:hover:not(:disabled) .arrow { transform: translate(0.2em, -50%); }
    .spin { display: none; animation: spin .8s linear infinite; }
    .btn.busy .spin { display: block; }
    .btn.busy .arrow { display: none; }
    @keyframes spin { to { transform: rotate(360deg); } }

    .brand { margin-top: 1.5rem; width: min(14rem, 65%); height: auto; display: block; }

    /* ---------- smaller screens ---------- */
    @media (max-width: 1100px) {
      .map { width: 100%; opacity: .22; -webkit-mask-image: none; mask-image: none; }
      .shell { width: 100%; }
    }
    @media (max-width: 560px) {
      html { font-size: clamp(12px, 1.75vh, 14px); }
      .shell { padding: 1.5rem 1rem; }
      h1 { font-size: 2.6rem; }
      .sub { font-size: 1rem; }
      .card { padding: 1.5rem 1.25rem 1.25rem; }
      .deco-tiles { width: 12rem; height: 14rem; opacity: .7; }
      .deco-arcs { width: 9rem; height: 9rem; }
    }
  </style>
</head>
<body>
  <div class="map" aria-hidden="true"></div>

  <svg class="deco deco-arcs" viewBox="0 0 220 220" aria-hidden="true">
    <circle cx="-60" cy="-40" r="180" fill="none" stroke="#c8494d" stroke-opacity=".35" stroke-width="1"/>
    <circle cx="-60" cy="-40" r="215" fill="none" stroke="#c8494d" stroke-opacity=".18" stroke-width="1"/>
    <circle cx="68" cy="97" r="5" fill="#c43d42"/>
  </svg>

  <svg class="deco deco-tiles" viewBox="0 0 300 360" aria-hidden="true">
    <defs>
      <linearGradient id="tr" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#d9686c"/><stop offset="1" stop-color="#b8383d"/>
      </linearGradient>
      <linearGradient id="tg" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#d4d5d9"/><stop offset="1" stop-color="#bfc1c6"/>
      </linearGradient>
      <linearGradient id="fade" x1="1" y1="0" x2="0" y2="1">
        <stop offset="0" stop-color="#fff" stop-opacity=".9"/><stop offset=".45" stop-color="#fff" stop-opacity="0"/>
      </linearGradient>
      <mask id="m"><rect width="300" height="360" fill="#fff"/><rect width="300" height="360" fill="url(#fade)"/></mask>
    </defs>
    <g mask="url(#m)" transform="translate(60 40) rotate(-32 120 160)">
      <rect x="40"  y="40"  width="72" height="72" fill="url(#tg)" opacity=".75"/>
      <rect x="40"  y="122" width="72" height="72" fill="url(#tr)" opacity=".8"/>
      <rect x="122" y="122" width="72" height="72" fill="url(#tg)" opacity=".7"/>
      <rect x="-42" y="122" width="72" height="72" fill="url(#tg)" opacity=".6"/>
      <rect x="40"  y="204" width="72" height="72" fill="url(#tr)" opacity=".95"/>
      <rect x="-42" y="204" width="72" height="72" fill="url(#tr)" opacity=".7"/>
      <rect x="122" y="204" width="72" height="72" fill="url(#tg)" opacity=".55"/>
      <rect x="40"  y="286" width="72" height="72" fill="url(#tg)" opacity=".6"/>
      <rect x="-42" y="286" width="72" height="72" fill="url(#tg)" opacity=".7"/>
      <rect x="122" y="286" width="72" height="72" fill="url(#tr)" opacity=".5"/>
    </g>
  </svg>

  <main class="shell">
    <div class="col">
      <h1>Welcome <span>back!</span></h1>
      <p class="sub">Sign in to access your TPL Trakker account</p>

      <form id="form" class="card" novalidate>
        <div id="error" class="alert" role="alert" hidden>
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 8v4M12 16h.01"/></svg>
          <span id="error-text"></span>
        </div>

        <div class="group">
          <label class="lbl" for="identifier">Username / Email</label>
          <div class="field">
            <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4.5 20.5c.9-3.6 3.9-5.5 7.5-5.5s6.6 1.9 7.5 5.5"/></svg>
            <input id="identifier" name="identifier" autocomplete="username" autocapitalize="none" spellcheck="false"
                   placeholder="e.g., alex@email.com or user123" required autofocus>
          </div>
          <p id="identifier-err" class="note" hidden></p>
        </div>

        <div class="group">
          <label class="lbl" for="password">Password</label>
          <div class="field">
            <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10.5" width="15" height="10.5" rx="2.2"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/><path d="M12 15v2"/></svg>
            <input id="password" name="password" type="password" autocomplete="current-password"
                   placeholder="Enter your password" required>
            <button type="button" id="toggle" class="eye" aria-label="Show password">
              <svg id="eye-open" width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>
              <svg id="eye-shut" width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" style="display:none"><path d="M3 3l18 18"/><path d="M10.6 5.1A10.6 10.6 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4.1M6.6 6.6C3.7 8.4 2 12 2 12s3.6 7 10 7c1.9 0 3.6-.6 5-1.4"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>
            </button>
          </div>
          <p id="password-err" class="note" hidden></p>
        </div>

        <button id="submit" type="submit" class="btn">
          <svg class="spin" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-6.2-8.6"/></svg>
          <span id="submit-text">Login with account</span>
          <svg class="arrow" width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12h16M14 6l6 6-6 6"/></svg>
        </button>
      </form>

      <img class="brand" src="/static/login/logo.png" alt="TPL Trakker" width="482" height="122">
    </div>
  </main>

  <script>
    const form = document.getElementById('form');
    const idInput = document.getElementById('identifier');
    const pwInput = document.getElementById('password');
    const submit = document.getElementById('submit');

    function fieldError(input, message) {
      const note = document.getElementById(input.id + '-err');
      input.closest('.field').classList.toggle('invalid', !!message);
      note.textContent = message || '';
      note.hidden = !message;
    }

    function showError(message) {
      document.getElementById('error-text').textContent = message || '';
      document.getElementById('error').hidden = !message;
    }

    // sent back here by the gate: signed in, but the account has no portal to open
    if (new URLSearchParams(location.search).has('no_portal')) {
      showError('This account has no portal assigned. Please contact the administrator.');
    }

    function busy(on) {
      submit.disabled = on;
      submit.classList.toggle('busy', on);
      document.getElementById('submit-text').textContent = on ? 'Signing in…' : 'Login with account';
    }

    document.getElementById('toggle').addEventListener('click', (e) => {
      const show = pwInput.type === 'password';
      pwInput.type = show ? 'text' : 'password';
      document.getElementById('eye-open').style.display = show ? 'none' : '';
      document.getElementById('eye-shut').style.display = show ? '' : 'none';
      e.currentTarget.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    });

    [idInput, pwInput].forEach(el => el.addEventListener('input', () => { fieldError(el, ''); showError(''); }));

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const identifier = idInput.value.trim();
      const password = pwInput.value;
      fieldError(idInput, identifier ? '' : 'Enter your username or email');
      fieldError(pwInput, password ? '' : 'Enter your password');
      if (!identifier || !password) return;

      busy(true);
      showError('');
      try {
        const res = await fetch('/api/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ identifier, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) { window.location.href = data.redirect || '/'; return; }
        showError(data.detail || 'Sign-in failed. Please try again.');
        if (res.status === 401) { pwInput.value = ''; pwInput.focus(); }
      } catch (err) {
        showError('Could not reach the server. Check your connection and try again.');
      }
      busy(false);
    });
  </script>
</body>
</html>
"""
