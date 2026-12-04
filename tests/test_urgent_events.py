"""Fade abort only on events that change what the panel shows."""
import socket
import unittest

import lms_cover_display as mod

MAC = "00%3A04%3A20%3A12%3A34%3A56"


class FakeListener:
    def __init__(self, data):
        self.a, self.b = socket.socketpair()
        self.a.setblocking(False)
        if data:
            self.b.sendall(data.encode())
        self._sock = self.a
        self.connected = True

    def fileno(self):
        return self.a.fileno()

    def close(self):
        self.a.close()
        self.b.close()


class TestUrgent(unittest.TestCase):
    def check(self, data, expect):
        lst = FakeListener(data)
        try:
            self.assertEqual(mod._events_urgent(lst), expect, data)
            if data:                                  # peeked, not consumed
                self.assertEqual(lst.a.recv(8192).decode(), data)
        finally:
            lst.close()

    def test_nothing_queued(self):
        self.check("", False)

    def test_metadata_only(self):
        self.check(f"{MAC} newmetadata\n{MAC} playlist addtracks x\n", False)

    def test_newsong(self):
        self.check(f"{MAC} newmetadata\n{MAC} playlist newsong Foo%20Bar 3\n", True)

    def test_pause_and_power(self):
        self.check(f"{MAC} playlist pause 1\n", True)
        self.check(f"{MAC} power 0\n", True)

    def test_repeated_newsong_of_current_title_is_not_urgent(self):
        lst = FakeListener(f"{MAC} playlist jump 4\n{MAC} playlist newsong Foo%20Bar 4\n")
        try:
            self.assertFalse(mod._events_urgent(lst, "Foo Bar"))
            self.assertTrue(mod._events_urgent(lst, "Other"))
        finally:
            lst.close()

    def test_stream_current_title_with_artist_suffix(self):
        self.assertFalse(mod._urgent_line(
            f"{MAC} playlist newsong Imik%20Si%20Mik%20-%20Hindi%20Zahra 0", "Imik Si Mik"))
        self.assertTrue(mod._urgent_line(
            f"{MAC} playlist newsong Stand%20Up%20-%20Hindi%20Zahra 1", "Imik Si Mik"))

    def test_line_parser(self):
        self.assertTrue(mod._urgent_line(f"{MAC} client disconnect"))
        self.assertFalse(mod._urgent_line(f"{MAC} playlist open spoton://x"))
        self.assertFalse(mod._urgent_line("garbage"))


if __name__ == "__main__":
    unittest.main()
