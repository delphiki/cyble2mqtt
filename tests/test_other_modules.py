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


class FrameOfAnotherModule(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False,
             "freq": synth.CENTRE, "rate": synth.RATE}
        self.dec = cyble2mqtt.Decoder(c, _Output())

    def _burst(self, address):
        raw = _raw_from(address)
        self.assertEqual(homerider.read_header(raw)["meter"], address.hex())      # the fixture names that module
        self.dec._decode = lambda iq, centre: (raw, None, True, "v" * 15)
        self.dec.burst({"t0": 0.0, "iq": b"", "centre": synth.CENTRE, "i0": 0, "n": 1, "level": 20.0})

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


if __name__ == "__main__":
    unittest.main()
