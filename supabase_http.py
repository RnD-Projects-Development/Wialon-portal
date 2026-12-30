"""The HTTP connection under every Supabase client the portal makes.

supabase-py's own is one HTTP/2 connection for all threads. On Windows two threads reading it at once can fail
with "[WinError 10035] A non-blocking socket operation could not be completed", which reached the violations
page as an error page (2026-12-30). Here each request has a connection of its own from a pool (HTTP/1.1), and a
read whose connection drops is tried again. Writes are never repeated: the first may have arrived.
"""
import time

import httpx

RETRY_WAITS = (0.3, 1.0)
TIMEOUT_SEC = 120          # supabase-py's own default for table calls


class RetryingTransport(httpx.HTTPTransport):
    def handle_request(self, request):
        for wait in (*RETRY_WAITS, None):
            try:
                return super().handle_request(request)
            except httpx.TransportError:
                if request.method not in ("GET", "HEAD") or wait is None:
                    raise
                time.sleep(wait)


def options():
    """create_client(url, key, options())"""
    from supabase import ClientOptions
    transport = RetryingTransport(http2=False, limits=httpx.Limits(max_connections=40, max_keepalive_connections=20))
    return ClientOptions(httpx_client=httpx.Client(transport=transport, timeout=TIMEOUT_SEC, follow_redirects=True))
