"""AGTL Tractor Telemetry — a Flask app served inside the Wialon portal.

The portal mounts this app at /agtl (app.py, DispatcherMiddleware), so every path below sits under that
prefix and url_for() adds it. It runs in the portal's process, signs in through the portal's accounts
(agtl/auth.py, client "agtl") and keeps its telemetry in its own SQLite file (agtl/telemetry.db).

Live data: a background poller (agtl/wialon_poller.py) logs in to the tpl_AGTL Wialon account with
AGTL_WIALON_TOKEN, reads each unit's sensors and pushes readings into the dashboard. Without the token
the poller stays off and the pages show no data.
"""
from .app import create_app, start_background_jobs, URL_PREFIX  # noqa: F401
