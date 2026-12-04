"""Background PNG decode (PIL) gives the same cover surface as decode_cover
(pygame / SDL_image) — opaque RGB, opaque RGBA and real transparency."""
import io
import mmap
import os
import random
import unittest

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
import lms_cover_display as mod
from PIL import Image


def png(mode, alpha=None, size=(97, 61)):
    rnd = random.Random(3)
    img = Image.new(mode, size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            c = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
            px[x, y] = c if mode == "RGB" else c + ((alpha if alpha is not None else rnd.randrange(256)),)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class TestPredecode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pygame
        pygame.init()
        d = mod.Display.__new__(mod.Display)
        d.pygame = pygame
        cls.d = d

    def same(self, data):
        a = self.d.decode_cover(data)
        dec = mod._predecode(data)
        self.assertIsNotNone(dec)
        b = self.d.surface_from_decoded(*dec)
        self.assertEqual(a.get_size(), b.get_size())
        self.assertEqual(self.d.pygame.image.tostring(a, "RGB"),
                         self.d.pygame.image.tostring(b, "RGB"))

    def test_rgb(self):
        self.same(png("RGB"))

    def test_rgba_opaque(self):
        self.same(png("RGBA", alpha=255))

    def test_rgba_transparent(self):
        self.same(png("RGBA"))

    def test_jpeg_left_to_pygame(self):
        buf = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buf, "JPEG")
        self.assertIsNone(mod._predecode(buf.getvalue()))


if __name__ == "__main__":
    unittest.main()
