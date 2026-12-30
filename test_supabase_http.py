"""
Tests for supabase_http.py: a dropped read is tried again, a write is not. No network.

  python -m unittest test_supabase_http -v
"""
import unittest
from unittest import mock

import httpx

import supabase_http


class Retry(unittest.TestCase):
    def send(self, method, *outcomes):
        with mock.patch.object(httpx.HTTPTransport, "handle_request", side_effect=outcomes) as sent, \
                mock.patch.object(supabase_http.time, "sleep"):
            try:
                result = supabase_http.RetryingTransport().handle_request(httpx.Request(method, "https://x.test/"))
            except httpx.TransportError as e:
                result = e
        return result, sent.call_count

    def test_a_dropped_read_is_tried_again(self):
        ok, drop = httpx.Response(200), httpx.ReadError("[WinError 10035]")
        self.assertEqual(self.send("GET", drop, drop, ok), (ok, 3))
        self.assertEqual(self.send("GET", drop, drop, drop), (drop, 3))

    def test_a_write_is_not_repeated(self):
        drop = httpx.ReadError("dropped")
        self.assertEqual(self.send("POST", drop), (drop, 1))


if __name__ == "__main__":
    unittest.main()
