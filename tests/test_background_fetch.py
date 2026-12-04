"""Early hi-res download: handed over by key, errors surface, one in flight."""
import threading
import time
import unittest

import lms_cover_display as mod


class FakeClient:
    def __init__(self, delay=0.05, fail=False):
        self.delay, self.fail, self.calls = delay, fail, []
        self.gate = threading.Event()

    def get_bytes(self, url):
        self.calls.append(url)
        self.gate.wait(5)
        time.sleep(self.delay)
        if self.fail:
            raise OSError("boom")
        return b"bytes:" + url.encode()

    get_fast_bytes = get_bytes     # the app's immediate-paint fetch


class FakeDisplay:
    def decode_cover(self, data):
        return data


class TestBackgroundFetch(unittest.TestCase):
    def test_hands_over_bytes_for_its_key(self):
        c, bf = FakeClient(), mod._BackgroundFetch()
        bf.start(c, "k1", "u1")
        c.gate.set()
        self.assertEqual(mod._fetch_cover(c, FakeDisplay(), "u1", bf, "k1"),
                         b"bytes:u1")
        self.assertEqual(c.calls, ["u1"])          # no second request

    def test_other_key_fetches_synchronously(self):
        c, bf = FakeClient(), mod._BackgroundFetch()
        bf.start(c, "k1", "u1")
        c.gate.set()
        self.assertEqual(mod._fetch_cover(c, FakeDisplay(), "u2", bf, "k2"),
                         b"bytes:u2")

    def test_error_is_a_failed_fetch(self):
        c, bf = FakeClient(fail=True), mod._BackgroundFetch()
        bf.start(c, "k1", "u1")
        c.gate.set()
        self.assertIsNone(mod._fetch_cover(c, FakeDisplay(), "u1", bf, "k1"))
        self.assertEqual(c.calls, ["u1"])          # not retried inline

    def test_one_in_flight(self):
        c, bf = FakeClient(), mod._BackgroundFetch()
        bf.start(c, "k1", "u1")
        bf.start(c, "k2", "u2")                    # busy: ignored
        c.gate.set()
        self.assertIsNone(bf.take("k2"))
        self.assertEqual(bf.take("k1"), b"bytes:u1")
        self.assertIsNone(bf.take("k1"))           # taken once



class TestReadyBusy(unittest.TestCase):
    def test_ready_busy_and_predecoded_png(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (4, 3), (1, 2, 3)).save(buf, "PNG")
        png = buf.getvalue()

        class C:
            def __init__(self):
                self.gate = threading.Event()

            def get_bytes(self, url):
                self.gate.wait(5)
                return png

        c = C()
        bf = mod._BackgroundFetch()
        bf.start(c, "k", "u")
        self.assertTrue(bf.busy("k"))
        self.assertFalse(bf.ready("k"))
        self.assertFalse(bf.busy("other"))
        c.gate.set()
        for _ in range(100):
            if bf.ready("k"):
                break
            time.sleep(0.01)
        self.assertTrue(bf.ready("k"))
        mode, size, raw = bf.take("k")          # decoded on the worker thread
        self.assertEqual((mode, size, raw[:3]), ("RGB", (4, 3), bytes((1, 2, 3))))

if __name__ == "__main__":
    unittest.main()
