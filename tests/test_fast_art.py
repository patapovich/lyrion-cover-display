"""Fast 640 px Spotify covers straight from the CDN (kept-alive), with the
imageproxy as the fallback."""
import types
import unittest
from unittest import mock

import lms_cover_display as mod

FAST = ("http://lms:9000/imageproxy/https%3A%2F%2Fi.scdn.co%2Fimage%2F"
        "ab67616d0000b273387a29c90de3b2398c29c34f/image_1536x1536_o.png")
HIRES = FAST.replace("b273", "82c1")


def client():
    c = mod.LMSClient.__new__(mod.LMSClient)
    c.cfg = types.SimpleNamespace(request_timeout=5.0)
    import threading
    c._cdn, c._cdn_lock, c._cdn_off_until = None, threading.Lock(), 0.0
    c.get_bytes = mock.Mock(return_value=b"proxy")
    return c


class Resp:
    def __init__(self, status=200, data=b"jpeg"):
        self.status, self.data = status, data

    def read(self, n):
        return self.data


class TestFastArt(unittest.TestCase):
    def test_fast_class_direct_and_reused(self):
        c = client()
        conn = mock.Mock()
        conn.getresponse.return_value = Resp()
        with mock.patch("http.client.HTTPSConnection", return_value=conn) as mk:
            self.assertEqual(c.get_fast_bytes(FAST), b"jpeg")
            self.assertEqual(c.get_fast_bytes(FAST), b"jpeg")
        self.assertEqual(mk.call_count, 1)                       # kept alive
        conn.request.assert_called_with(
            "GET", "/image/ab67616d0000b273387a29c90de3b2398c29c34f", headers=mock.ANY)
        c.get_bytes.assert_not_called()

    def test_hires_and_other_art_via_proxy(self):
        c = client()
        with mock.patch("http.client.HTTPSConnection") as mk:
            self.assertEqual(c.get_fast_bytes(HIRES), b"proxy")
            self.assertEqual(c.get_fast_bytes("http://lms:9000/music/1/cover.png"), b"proxy")
            mk.assert_not_called()

    def test_stale_socket_retried_once_then_fallback_and_pause(self):
        c = client()
        conn = mock.Mock()
        conn.request.side_effect = OSError("reset")
        with mock.patch("http.client.HTTPSConnection", return_value=conn) as mk:
            self.assertEqual(c.get_fast_bytes(FAST), b"proxy")
            self.assertEqual(mk.call_count, 2)                   # one fresh retry
            self.assertEqual(c.get_fast_bytes(FAST), b"proxy")   # paused: no new tries
            self.assertEqual(mk.call_count, 2)

    def test_http_error_falls_back(self):
        c = client()
        conn = mock.Mock()
        conn.getresponse.return_value = Resp(status=404)
        with mock.patch("http.client.HTTPSConnection", return_value=conn):
            self.assertEqual(c.get_fast_bytes(FAST), b"proxy")


if __name__ == "__main__":
    unittest.main()
