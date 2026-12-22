"""What is kept of the bursts that do not decode: their bytes in the log, their samples on disk
(python3 -m unittest discover -s tests)."""
import logging
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import synth  # noqa: E402
from synth import homerider  # noqa: E402
import cyble2mqtt  # noqa: E402
import test_other_modules  # noqa: E402

OFFSET = 90e3                                      # where the synthetic frames sit, from the centre


def _foreign_raw():
    """A whole frame laid out like a Homerider one, from another manufacturer (not 53 22)."""
    p = bytearray(synth.homerider_payload())
    p[2:4] = b"\x24\x23"
    return synth.homerider_raw(bytes(p))


class Demodulated(unittest.TestCase):
    """homerider.demodulated: what each chip rate reads in a burst, whether or not it is a frame."""

    def test_a_frame_of_another_manufacturer_is_not_decoded(self):
        iq = synth.fsk_iq(_foreign_raw(), 4800, OFFSET, 6e3)
        self.assertIsNone(homerider.decode(iq, OFFSET, synth.RATE))

    def test_but_its_bytes_are_read_at_its_chip_rate(self):
        raw = _foreign_raw()
        iq = synth.fsk_iq(raw, 4800, OFFSET, 6e3)
        self.assertEqual(dict(homerider.demodulated(iq, OFFSET, synth.RATE))[4800], raw)

    def test_both_chip_rates_are_reported(self):
        iq = synth.fsk_iq(_foreign_raw(), 4800, OFFSET, 6e3)
        self.assertEqual(sorted(c for c, _ in homerider.demodulated(iq, OFFSET, synth.RATE)), [4800, 19200])

    def test_noise_gives_no_synchronisation(self):
        got = homerider.demodulated(synth.noise_cu8(0.3), OFFSET, synth.RATE)
        self.assertEqual([by for _, by in got], [None, None])


class DecodingLineCarriesTheBytes(test_other_modules._Decoding):
    def test_of_a_decoded_frame(self):
        raw = synth.homerider_raw(synth.homerider_payload())
        self.assertIn(raw.hex(), self._decoding_line((raw, None, True, "v" * 15)))

    def test_of_a_burst_that_is_no_frame(self):
        self.dec._demodulated = lambda iq, centre: [(19200, None), (4800, b"\x1a\x2b\x3c")]
        line = self._decoding_line(None)
        self.assertIn("nothing", line)
        self.assertIn("4800 chips/s: 3 bytes 1a2b3c", line)

    def test_and_says_when_a_chip_rate_found_no_synchronisation(self):
        self.dec._demodulated = lambda iq, centre: [(19200, None), (4800, b"\x1a")]
        self.assertIn("19200 chips/s: no synchronisation", self._decoding_line(None))

    def test_nothing_is_demodulated_again_above_debug(self):
        self.dec._demodulated = lambda iq, centre: self.fail("demodulated although debug is off")
        cyble2mqtt.log.setLevel(logging.INFO)
        self.addCleanup(cyble2mqtt.log.setLevel, logging.NOTSET)
        self._feed(None)


class SaveAllIq(test_other_modules._Decoding):
    def _burst(self, t0, n=600, centre=868.2555e6):
        self.dec._decode = lambda iq, c: None
        self.dec._demodulated = lambda iq, c: []
        self.dec.burst({"t0": t0, "iq": np.full(n, 127, np.uint8), "centre": centre, "i0": int(t0 * 1e6), "n": 1,
                        "level": 20.0})

    def _files(self):
        d = os.path.join(self.dir.name, "iq-all")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def test_off_by_default(self):
        self._burst(1000.0)
        self.assertEqual(self._files(), [])

    def test_keeps_the_samples_of_a_burst_that_does_not_decode(self):
        self.dec.c["save_all_iq"] = True
        self._burst(1000.0)
        (name,) = self._files()
        self.assertEqual(os.path.getsize(os.path.join(self.dir.name, "iq-all", name)), 600)

    def test_the_file_name_tells_how_to_replay_it(self):
        self.dec.c["save_all_iq"] = True
        self._burst(1000.0)
        self.assertRegex(self._files()[0], r"^\d{8}-\d{6}-\d{3}_868\.2555M_2400k\.cu8$")

    def test_two_bursts_of_the_same_second_are_both_kept(self):
        self.dec.c["save_all_iq"] = True
        self._burst(1000.1)
        self._burst(1000.6)
        self.assertEqual(len(self._files()), 2)

    def test_the_oldest_files_go_when_the_limit_is_passed(self):
        self.dec.c.update(save_all_iq=True, save_all_iq_max_mb=1500 / 1e6)     # room for two bursts
        for t in (1000.0, 2000.0, 3000.0):
            self._burst(t)
        files = self._files()
        self.assertEqual(len(files), 2)
        first = cyble2mqtt.dt.datetime.fromtimestamp(1000.0).strftime("%Y%m%d-%H%M%S")
        self.assertFalse(any(f.startswith(first) for f in files), files)

    def test_the_burst_just_saved_is_kept_even_when_larger_than_the_limit(self):
        self.dec.c.update(save_all_iq=True, save_all_iq_max_mb=100 / 1e6)
        self._burst(1000.0)
        self.assertEqual(len(self._files()), 1)

    def test_the_frames_kept_by_save_iq_are_left_alone(self):
        os.makedirs(os.path.join(self.dir.name, "iq"))
        mine = os.path.join(self.dir.name, "iq", "19700101-000000_direct_868.0900M_2400k.cu8")
        with open(mine, "wb") as f:
            f.write(b"\0" * 5000)
        self.dec.c.update(save_all_iq=True, save_all_iq_max_mb=100 / 1e6)
        self._burst(1000.0)
        self.assertTrue(os.path.exists(mine))


if __name__ == "__main__":
    unittest.main()
