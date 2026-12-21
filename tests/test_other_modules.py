"""What the log says about frames of other modules (python3 -m unittest discover -s tests)."""
import logging
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import synth  # noqa: E402
from synth import homerider  # noqa: E402
import cyble2mqtt  # noqa: E402

OTHER = bytes.fromhex("5381aabbccdd")             # fictional address of a neighbouring module


def _raw_from(address):
    """A whole Homerider frame whose header names the given module."""
    p = bytearray(synth.homerider_payload())
    a = address
    p[4:10] = a                                    # transmitter: the module itself (direct frame)
    p[12:20] = bytes([a[0], 0x22, a[2], a[1], a[4], a[3], 0x40, a[5]])
    return synth.homerider_raw(bytes(p))


class _Output:
    base = "cyble2mqtt/123456789abc"

    def pub(self, topic, payload, retain=True):
        pass


class _Decoding(unittest.TestCase):
    """A decoder fed with ready-made decoding results instead of radio samples."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False,
             "freq": synth.CENTRE, "rate": synth.RATE}
        self.dec = cyble2mqtt.Decoder(c, _Output())

    def _feed(self, res):
        """One burst whose decoding gives res."""
        self.dec._decode = lambda iq, centre: res
        self.dec.burst({"t0": 0.0, "iq": b"", "centre": synth.CENTRE, "i0": 0, "n": 1, "level": 20.0})

    def _decoded(self, res):
        """Feeds that burst and returns the lines it logged, debug included."""
        with self.assertLogs(cyble2mqtt.log, logging.DEBUG) as logs:
            self._feed(res)
        return logs.output

    def _decoding_line(self, res):
        return next(line for line in self._decoded(res) if "decoding" in line)


class FrameOfAnotherModule(_Decoding):
    def _burst(self, address):
        raw = _raw_from(address)
        self.assertEqual(homerider.read_header(raw)["meter"], address.hex())      # the fixture names that module
        self._feed((raw, None, True, "v" * 15))

    def test_its_address_is_logged_at_debug_level(self):
        with self.assertLogs(cyble2mqtt.log, logging.DEBUG) as logs:
            self._burst(OTHER)
        self.assertTrue(any("another module" in line and "5381 AABB CCDD" in line for line in logs.output),
                        logs.output)

    def test_nothing_about_it_is_logged_above_debug(self):
        with self.assertNoLogs(cyble2mqtt.log, logging.INFO):
            self._burst(OTHER)

    def test_no_such_line_for_the_configured_module(self):
        with self.assertLogs(cyble2mqtt.log, logging.DEBUG) as logs:
            self._burst(synth.METER)
        self.assertFalse(any("another module" in line for line in logs.output), logs.output)


class DecodingLineNamesTheModule(_Decoding):
    """Every decoded burst says which module it comes from, so that a filtered log is enough to tell
    a mistyped METER from a module out of range."""

    def test_another_module(self):
        line = self._decoding_line((_raw_from(OTHER), None, True, "v" * 15))
        self.assertIn("[5381 AABB CCDD] decoding 868.0000 MHz: 264 bytes, complete=True", line)

    def test_the_configured_module(self):
        line = self._decoding_line((_raw_from(synth.METER), None, True, "v" * 15))
        self.assertIn("[1234 5678 9ABC] decoding", line)

    def test_a_frame_cut_short_whose_header_survived(self):
        line = self._decoding_line((_raw_from(OTHER)[:60], None, False, "vvv?"))
        self.assertIn("[5381 AABB CCDD] decoding", line)
        self.assertIn("complete=False", line)

    def test_no_address_from_a_damaged_header(self):
        line = self._decoding_line((_raw_from(OTHER), None, True, "vxv" + "v" * 12))
        self.assertIn("[unreadable header] decoding", line)
        self.assertNotIn("AABB", line)

    def test_no_prefix_when_nothing_is_decoded(self):
        line = self._decoding_line(None)
        self.assertIn("DEBUG:cyble2mqtt:decoding 868.0000 MHz: nothing", line)


class FrameWithAnUnreadableHeader(_Decoding):
    """A whole frame whose header names no module is dropped: at debug level its bytes are logged,
    the only way for a user to report a module whose header is laid out differently."""

    def setUp(self):
        super().setUp()
        p = bytearray(homerider.payload(_raw_from(OTHER)))
        p[12] ^= 0xFF                                  # the address copy no longer matches the transmitter
        self.raw = synth.homerider_raw(bytes(p))
        self.assertIsNone(homerider.read_header(self.raw))

    def test_its_bytes_and_blocks_are_logged_at_debug_level(self):
        lines = self._decoded((self.raw, None, True, "v" * 15))
        self.assertTrue(any("[unreadable header]" in line and self.raw.hex() in line and "v" * 15 in line
                            for line in lines), lines)

    def test_nothing_about_it_is_logged_above_debug(self):
        with self.assertNoLogs(cyble2mqtt.log, logging.INFO):
            self._feed((self.raw, None, True, "v" * 15))


if __name__ == "__main__":
    unittest.main()
