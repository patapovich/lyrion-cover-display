"""gl_render's lookup tables reproduce pygame's integer smoothscale filters
(the GPU shaders only evaluate them), checked against a pure-Python model of
pygame 2.1's filter_expand / filter_shrink."""
import unittest

try:
    import gl_render as g
except Exception:  # noqa: BLE001  (no GL libraries needed: tables only)
    g = None


def expand_ref(vals, dst):
    src = len(vals)
    out = []
    for i in range(dst):
        idx0 = i * (src - 1) // dst
        m1 = 0x10000 * ((i * (src - 1)) % dst) // dst
        out.append((vals[idx0] * (0x10000 - m1) + vals[idx0 + 1] * m1) >> 16)
    return out


def shrink_ref(vals, dst):
    src = len(vals)
    xspace = 0x10000 * src // dst
    xrecip = (1 << 32) // xspace
    out, acc, xc = [], 0, xspace
    for p in vals:
        if xc > 0x10000:
            acc += p
            xc -= 0x10000
        else:
            xfrac = 0x10000 - xc
            out.append(((acc + ((p * xc) >> 16)) * xrecip) >> 16 & 0xFF)
            acc = (p * xfrac) >> 16
            xc = xspace - xfrac
    return out


def shrink_from_rows(vals, rows, xrecip):
    """What FS_SHRINK computes from the table rows."""
    out = []
    for f0, cfrac, nf, bc in rows:
        acc = (vals[f0 - 1] * cfrac) >> 16 if f0 else 0
        acc += sum(vals[f0:f0 + nf])
        acc += (vals[f0 + nf] * bc) >> 16
        out.append((acc * xrecip) >> 16 & 0xFF)
    return out


@unittest.skipIf(g is None, "gl_render not importable")
class TestShrinkRows(unittest.TestCase):
    def test_shrink_tables_match_pygame_model(self):
        import random
        rnd = random.Random(7)
        for src, dst in ((1536, 19), (2048, 25), (300, 7), (97, 13)):
            vals = [rnd.randrange(256) for _ in range(src)]
            rows, xrecip = g._shrink_rows(src, dst)
            self.assertEqual(len(rows), dst)
            self.assertEqual(shrink_from_rows(vals, rows, xrecip), shrink_ref(vals, dst))


class TestExpandModel(unittest.TestCase):
    def test_expand_endpoints(self):
        vals = list(range(0, 256, 5))
        out = expand_ref(vals, 200)
        self.assertEqual(len(out), 200)
        self.assertEqual(out[0], vals[0])
        self.assertTrue(all(0 <= v <= 255 for v in out))



@unittest.skipIf(g is None, "gl_render not importable")
class TestFitWithin(unittest.TestCase):
    def test_fits(self):
        self.assertIsNone(g._fit_within(1536, 1536, 1536))
        self.assertIsNone(g._fit_within(600, 600, 1536))

    def test_square_too_big(self):
        self.assertEqual(g._fit_within(2160, 2160, 1536), (1536, 1536))

    def test_aspect_kept(self):
        self.assertEqual(g._fit_within(3000, 2000, 1536), (1536, 1024))
        self.assertEqual(g._fit_within(1000, 4000, 1536), (384, 1536))


if __name__ == "__main__":
    unittest.main()
