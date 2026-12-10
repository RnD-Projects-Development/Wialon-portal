"""Sign-in for FFC: the portal's own.

There is no FFC login page and no FFC password. The portal's sign-in page (/login, auth.py one folder up)
issues its session cookie, and FFC reads that same cookie here. An account opens FFC only when its
client is "ffc"; any other account is sent back to the portal, which sends it to its own home.

FFC's users table holds just the role for each account (admin: settings, users, vehicle edits, uploads,
sending; viewer: dashboard, vehicles, events, exports, read only). The first account to open FFC becomes
its admin. Accounts are made and passwords reset with the portal's create_account.py --client ffc.
"""
from datetime import datetime, timedelta
from functools import wraps

from flask import flash, g, redirect, url_for

import auth as portal_auth   # the portal's auth.py: the portal folder is on sys.path

from . import db as dbm

CLIENT = "ffc"
PORTAL_LOGIN = "/login"
PORTAL_HOME = "/"


def signed_in_account():
    """The portal account behind this request's session cookie, or None."""
    return portal_auth.account_from_token(portal_auth._request_token())


def load_current_user():
    """Sets g.account (the portal account, any client) and g.user (FFC's row, only for an active
    FFC account)."""
    g.user = None
    g.account = signed_in_account()
    if g.account and g.account.get("client") == CLIENT:
        db = dbm.get_db()
        u = dbm.user_for_account(db, g.account)
        if u and u["active"]:
            g.user = u
            # "Last login" on the Users tab: last seen, written at most every 10 minutes
            now = dbm.now_iso()
            if (u["last_login"] or "") < (datetime.now() - timedelta(minutes=10)).isoformat(timespec="seconds"):
                db.execute("UPDATE users SET last_login = ? WHERE id = ?", (now, u["id"]))
                db.commit()


def sign_out_response():
    """Clear the portal's session cookie and go to the portal's sign-in page."""
    return portal_auth._clear_session_cookie(redirect(PORTAL_LOGIN))


def is_admin():
    return bool(getattr(g, "user", None)) and g.user["role"] == "admin"


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not getattr(g, "user", None):
            return redirect(PORTAL_LOGIN)
        return fn(*a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not getattr(g, "user", None):
            return redirect(PORTAL_LOGIN)
        if not is_admin():
            flash("Admin access required for that action.", "danger")
            return redirect(url_for("dashboard"))
        return fn(*a, **kw)
    return wrapper
