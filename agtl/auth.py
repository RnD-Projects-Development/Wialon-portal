"""Sign-in for AGTL: the portal's own.

There is no AGTL login page and no AGTL password. The portal's sign-in page (/login, auth.py one folder
up) issues its session cookie, and AGTL reads that same cookie here. An account opens AGTL only when its
client is "agtl"; any other account is sent back to the portal, which sends it to its own home.

Accounts are made and passwords reset with the portal's create_account.py --client agtl.
"""
from flask import g, redirect

import auth as portal_auth   # the portal's auth.py: the portal folder is on sys.path

CLIENT = "agtl"
PORTAL_LOGIN = "/login"
PORTAL_HOME = "/"


def signed_in_account():
    """The portal account behind this request's session cookie, or None."""
    return portal_auth.account_from_token(portal_auth._request_token())


def load_current_user():
    """Sets g.account (the portal account, any client) and g.user (the username, only for an AGTL
    account). Pages and APIs check g.user."""
    g.account = signed_in_account()
    g.user = None
    if g.account and g.account.get("client") == CLIENT:
        g.user = g.account.get("name") or g.account.get("username") or "AGTL"


def sign_out_response():
    """Clear the portal's session cookie and go to the portal's sign-in page."""
    return portal_auth._clear_session_cookie(redirect(PORTAL_LOGIN))
