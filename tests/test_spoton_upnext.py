"""Spot On Connect: the next track (for the cover prefetch) from Spot On's
Up Next menu when the LMS playlist holds only the current track."""
import types
import unittest

import lms_cover_display as mod

CUR = "spoton://track:6wWlaSxOrBizAcpqkuv1FJ"
NXT = "spoton://track:4WNXN6Q1nV4MjENjF1Jaqg"
ART = "/imageproxy/https%3A%2F%2Fi.scdn.co%2Fimage%2Fab67616d0000b273c784264da17e3438c37c2e01/image.png"


class FakeClient(mod.LMSClient):
    def __init__(self, queue, home=None, fail=False):
        self.cfg = types.SimpleNamespace(base_url="http://lms:9000", cover_px=1536)
        self.calls = []
        self.queue, self.fail = queue, fail
        self.home = home if home is not None else [
            {"id": "0.0", "type": "playlist", "image": "plugins/SpotOn/html/images/MTL_icon_history.png"},
            {"id": "0.1", "type": "link", "image": "plugins/SpotOn/html/images/playlist.png"}]

    def request(self, player, cmd):
        self.calls.append(cmd)
        if cmd[0] == "status":
            return {"playlist_loop": [{"url": CUR, "remote": 1, "artwork_url": ART.replace("c784", "4442")}]}
        if self.fail:
            raise OSError("unknown command")
        if "item_id:0" in cmd:
            return {"loop_loop": self.home}
        return {"loop_loop": self.queue}

    def _fill_library_artwork(self, loop):
        pass


QUEUE = [{"name": "Nyt soi: A", "url": CUR, "image": "x"},
         {"name": "B", "url": NXT, "image": ART},
         {"name": "C", "url": "spoton://track:zzz", "image": "y"}]


class TestUpNext(unittest.TestCase):
    def test_next_entry_appended_and_cached(self):
        c = FakeClient(QUEUE)
        st = c.status("p1")
        loop = st["playlist_loop"]
        self.assertEqual(len(loop), 2)
        self.assertEqual(loop[1]["url"], NXT)
        key, url, hires = mod._art_url(c.cfg, loop[1])
        self.assertIn("ab67616d0000b273c784264da17e3438c37c2e01", url)
        self.assertIn("ab67616d000082c1c784264da17e3438c37c2e01", hires)
        n = len(c.calls)
        c.status("p1")                                   # same track: no new menu calls
        self.assertEqual(len(c.calls), n + 1)

    def test_queue_without_current_track_gives_nothing(self):
        c = FakeClient([{"name": "B", "url": NXT, "image": ART}])
        self.assertEqual(len(c.status("p1")["playlist_loop"]), 1)

    def test_cli_error_backs_off(self):
        c = FakeClient(QUEUE, fail=True)
        self.assertEqual(len(c.status("p1")["playlist_loop"]), 1)
        self.assertGreater(c._upnext["off_until"], 0)
        n = len(c.calls)
        c.status("p1")                                   # backing off: status only
        self.assertEqual(len(c.calls), n + 1)

    def test_not_spoton(self):
        c = FakeClient(QUEUE)
        self.assertIsNone(c._spoton_up_next("p1", "file:///music/a.flac"))
        self.assertEqual(c.calls, [])


if __name__ == "__main__":
    unittest.main()
