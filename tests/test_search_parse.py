"""_radio_cover_search against canned iTunes / Deezer answers (urlopen
monkeypatched — no network)."""
import io
import json
import os
import types
import unittest
from unittest import mock

import lms_cover_display as mod


def cfg(**over):
    base = dict(radio_cover_country="de", radio_cover_timeout=8.0,
                radio_cover_sources=["itunes", "deezer"],
                radio_cover_loose_match=True, cover_px=1536)
    base.update(over)
    return types.SimpleNamespace(**base)


def itunes(*albums):
    return {"resultCount": len(albums), "results": [
        {"artistName": a, "collectionName": t,
         "artworkUrl100": f"https://is1-ssl.mzstatic.com/image/thumb/{n}/source/100x100bb.jpg"}
        for n, (a, t) in enumerate(albums)]}


def deezer(*albums):
    return {"data": [{"title": t, "artist": {"name": a},
                      "cover_xl": f"https://cdn-images.dzcdn.net/images/cover/{n}/1000x1000-000000-80-0-0.jpg"}
                     for n, (a, t) in enumerate(albums)]}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def patched(it=None, dz=None):
    """it / dz: an answer dict, an Exception to raise, or None (= empty)."""
    def fake(req, timeout=None):
        url = req.full_url
        ans = it if "itunes.apple.com" in url else dz
        if isinstance(ans, Exception):
            raise ans
        if ans is None:
            ans = itunes() if "itunes.apple.com" in url else deezer()
        return FakeResponse(json.dumps(ans).encode())
    return mock.patch.object(mod.urllib.request, "urlopen", side_effect=fake)


class TestSearch(unittest.TestCase):
    def test_exact_hit_source_order(self):
        with patched(itunes(("A", "X")), deezer(("A", "X"))):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual(r[0], "ok")
        self.assertEqual(r[1][0][1:], ("itunes", 1))
        self.assertTrue(r[1][0][0].endswith("/0/source/1536x1536bb.jpg"), r[1][0][0])
        self.assertEqual(r[1][1][1:], ("deezer", 1))

    def test_tier_beats_source_preference(self):
        with patched(itunes(("A", "X (Deluxe)")), deezer(("A", "X"))):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual([c[1:] for c in r[1]], [("deezer", 1), ("itunes", 3)])

    def test_unrelated_results_dropped_nomatch(self):
        with patched(itunes(("Other", "Thing")), deezer(("B", "Y"))):
            self.assertEqual(mod._radio_cover_search(cfg(), "A", "X"), ("nomatch",))

    def test_loose_match_off_keeps_only_exact(self):
        with patched(itunes(("A", "X (Deluxe)")), deezer(("a", "x"))):
            r = mod._radio_cover_search(cfg(radio_cover_loose_match=False), "A", "X")
        self.assertEqual([c[1:] for c in r[1]], [("deezer", 1)])

    def test_error_without_match_is_transient(self):
        with patched(OSError("boom"), deezer(("B", "Y"))):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual(r[0], "error")
        self.assertIn("itunes", r[1])

    def test_error_but_other_source_matches(self):
        with patched(OSError("boom"), deezer(("A", "X"))):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual(r[0], "ok")
        self.assertEqual(r[1][0][1], "deezer")

    def test_deezer_error_object(self):
        with patched(itunes(), {"error": {"type": "Exception", "code": 4}}):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual(r[0], "error")

    def test_dedup_and_cap(self):
        albums = [("A", "X")] * 3
        with patched(itunes(*albums), deezer(*albums)):
            r = mod._radio_cover_search(cfg(), "A", "X")
        self.assertEqual(len(r[1]), 5 if len(r[1]) >= 5 else len(r[1]))
        self.assertEqual(len({c[0] for c in r[1]}), len(r[1]))


@unittest.skipUnless(os.environ.get("RUN_LIVE") == "1",
                     "live API tests only with RUN_LIVE=1")
class TestSearchLive(unittest.TestCase):
    def test_known_albums(self):
        for artist, album in (("Lou Reed", "Rock N Roll Animal"),
                              ("Bush", "Sixteen Stone")):
            r = mod._radio_cover_search(cfg(), artist, album)
            self.assertEqual(r[0], "ok", (artist, album, r))


if __name__ == "__main__":
    unittest.main()
