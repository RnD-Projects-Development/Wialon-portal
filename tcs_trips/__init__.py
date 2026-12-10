"""
TCS Trip Report (/tcs/trips)
============================
The standalone TCS "Fence-Based Trip Report" (geofence trips, round trips, lanes & SLA, exceptions, hub
dwell, fuel uploads, map), mounted inside the portal as the third tab of the TCS interface, next to Data
Stream (/tcs) and Daily Summary (/tcs/summary).

  webapp.py        the report's Flask app (pages + REST API), behind the portal's sign-in (tcs accounts)
  feed.py          positions from FleetView (fleetview_client), nightly / catch-up / today, then the engine
  fence_engine.py  positions -> fence visits, trips, round trips, stops, exceptions (unchanged)
  import_fences.py the platform geofence export (.gexp) reader; tcs_geofences.gexp holds TCS's 103 fences
  templates/, static/  the report's pages, Leaflet and the logos

app.py mounts it with DispatcherMiddleware at URL_PREFIX, the same way as FFC at /fleet-safety.
"""

URL_PREFIX = "/tcs/trips"


def create_app(start_jobs=False):
    from .webapp import app
    if start_jobs:
        start_background_jobs()
    return app


def start_background_jobs():
    from . import feed
    feed.start_scheduler()
