"""Decoding tests on fictional frames (python3 -m unittest discover -s tests)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
import synth  # noqa: E402
from synth import homerider, lora  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
# FULL_TESTS=0 skips the slow LoRa demodulation and the whole-program replay (minutes each under QEMU)
slow = unittest.skipUnless(os.environ.get("FULL_TESTS", "1") == "1", "slow test, FULL_TESTS=0")
APP = os.path.join(HERE, "..", "cyble2mqtt.py")


class HomeriderFrame(unittest.TestCase):
    def setUp(self):
        self.payload = synth.homerider_payload(counter=5)
        self.raw = synth.homerider_raw(self.payload)

    def test_layout(self):
        self.assertEqual(len(self.raw), homerider.raw_length(0xE9))
        self.assertEqual(homerider.payload(self.raw), self.payload)

    def test_block_crc_is_little_endian(self):
        blk, chk = self.raw[:10], self.raw[10:12]
        self.assertTrue(homerider.block_ok(blk, chk))
        self.assertFalse(homerider.block_ok(blk, chk[::-1]))

    def test_header(self):
        h = homerider.read_header(self.raw)
        self.assertEqual(h["meter"], synth.METER.hex())
        self.assertFalse(h["relayed"])
        self.assertEqual(h["counter"], 5)
        self.assertEqual(homerider.frame_type(h["payload"]), "daily")

    def test_family(self):
        # the synthetic frame uses the family-A markers (byte 23 low nibble 8, byte 24 0x33)
        self.assertEqual(homerider.family(self.payload), "A")
        p = bytearray(self.payload)
        p[23], p[24] = (p[23] & 0xf0) | 0x06, 0x03     # family-B markers
        self.assertEqual(homerider.family(bytes(p)), "B")
        p[24] = 0x99                                    # unknown
        self.assertIsNone(homerider.family(bytes(p)))

    def test_relayed_header(self):
        h = homerider.read_header(synth.homerider_raw(synth.homerider_payload(relayed=True)))
        self.assertEqual(h["meter"], synth.METER.hex())
        self.assertTrue(h["relayed"])
        self.assertEqual(h["repeater"], synth.REPEATER.hex())

    def test_inconsistent_header_rejected(self):
        p = bytearray(self.payload)
        p[12] ^= 0x01
        self.assertIsNone(homerider.read_header(synth.homerider_raw(bytes(p))))


class HomeriderDaily(unittest.TestCase):
    """The proprietary daily record (bit-plane layout) and the 16-bit index lift."""

    def test_decode_round_trip(self):
        p = synth.encode_daily(synth.homerider_payload(counter=7))
        self.assertEqual(homerider.decode_daily(p), {
            "index16": synth.DAILY["index16"], "yesterday_l": synth.DAILY["yesterday_l"],
            "temperature_dc": synth.DAILY["temperature_dc"],
            "consumption_2d_l": synth.DAILY["consumption_2d_l"],
            "night_time_s": synth.DAILY["night_time_s"]})

    def test_decode_other_values(self):
        p = synth.encode_daily(synth.homerider_payload(), index16=0x0001, yesterday_l=0,
                               temperature_dc=0x4B, consumption_2d_l=0, night_time_s=1)
        d = homerider.decode_daily(p)
        self.assertEqual((d["index16"], d["yesterday_l"], d["night_time_s"]), (1, 0, 1))

    def test_decode_needs_full_frame(self):
        self.assertIsNone(homerider.decode_daily(b"\x00" * 150))

    def test_lift_index(self):
        import cyble2mqtt
        lift = cyble2mqtt.lift_index
        self.assertIsNone(lift(0x1234, None, None))              # no reference yet
        self.assertEqual(lift(0x1234, None, 0x51234), 0x51234)   # anchored on a known reading
        self.assertEqual(lift(0x0100, 0x5FF00, None), 0x60100)   # low bits wrapped past 65535
        self.assertEqual(lift(0x0100, None, 0x5FF00), 0x60100)   # same, from the anchor directly
        self.assertEqual(lift(0x3000, 0x12000, None), 0x13000)   # ordinary increment, no wrap


class HomeriderCombine(unittest.TestCase):
    """Block-combining across the direct frame and its relayed copy, and partial decoding.

    The two copies of one transmission carry the same daily record; the header (blocks 0-2) aside,
    each block is identical, so a block lost in one can be taken from the other.
    """

    @staticmethod
    def _damage(payload, block):
        """(payload, status) for a 15-block frame with one block's bytes flipped and marked 'x'."""
        a = 0 if block == 0 else 10 + 16 * (block - 1)
        b = 10 if block == 0 else 10 + 16 * block
        p = bytearray(payload)
        for i in range(a, b):
            p[i] ^= 0xFF
        s = list("v" * 15)
        s[block] = "x"
        return bytes(p), "".join(s)

    def test_merge_takes_each_block_from_a_good_copy(self):
        good = synth.encode_daily(synth.homerider_payload(counter=7))
        direct = self._damage(good, 9)     # the direct frame lost block 9 (part of the index)
        relay = self._damage(good, 11)     # the relayed copy lost block 11 (the temperature)
        merged_p, merged_s = homerider.merge([direct, relay])
        self.assertEqual(merged_s, "v" * 15)
        self.assertEqual(merged_p, good)

    def test_combining_recovers_the_reading(self):
        good = synth.encode_daily(synth.homerider_payload(counter=7))
        info = homerider.decode_from_copies([self._damage(good, 9), self._damage(good, 11)])
        self.assertEqual(info["daily"], homerider.decode_daily(good))
        self.assertEqual(info["frame_type"], "daily")

    def test_decodes_despite_an_unrelated_damaged_block(self):
        # a single copy, damaged on block 5 (outside the daily record): the reading still decodes
        good = synth.encode_daily(synth.homerider_payload(counter=7))
        info = homerider.decode_from_copies([self._damage(good, 5)])
        self.assertEqual(info["daily"], homerider.decode_daily(good))
        self.assertEqual(info["frame_type"], "damaged")

    def test_no_decode_when_a_daily_block_is_lost_in_every_copy(self):
        good = synth.encode_daily(synth.homerider_payload(counter=7))
        info = homerider.decode_from_copies([self._damage(good, 9), self._damage(good, 9)])
        self.assertIsNone(info["daily"])


class HomeriderRadio(unittest.TestCase):
    def test_direct_frame(self):
        raw = synth.homerider_raw(synth.homerider_payload())
        res = homerider.decode(synth.fsk_iq(raw, 4800, 90e3, 5e3), 90e3, synth.RATE)
        self.assertIsNotNone(res)
        by, rate, complete, blocks = res
        self.assertEqual((rate, complete, blocks), (2400, True, "v" * 15))
        self.assertEqual(by, raw)

    def test_relayed_frame_with_clock_drift(self):
        """Fast repeater frames used to slip a chip: the clock is now tracked on every transition."""
        raw = synth.homerider_raw(synth.homerider_payload(relayed=True))
        iq = synth.fsk_iq(raw, 19200, 500e3, 12e3, clock_ppm=300, preamble_s=0.1)
        by, rate, complete, blocks = homerider.decode(iq, 500e3, synth.RATE)
        self.assertEqual((rate, blocks), (9600, "v" * 15))
        self.assertEqual(by, raw)

    def test_weak_bit_repaired_by_crc(self):
        raw = synth.homerider_raw(synth.homerider_payload())
        by, _, _, blocks = homerider.decode(synth.fsk_iq(raw, 4800, 90e3, 5e3, weak_bit=700), 90e3, synth.RATE)
        self.assertIn("r", blocks)
        self.assertNotIn("x", blocks)
        self.assertEqual(by, raw)

    def test_noise_is_not_a_frame(self):
        self.assertIsNone(homerider.decode(synth.noise_cu8(1.0), 90e3, synth.RATE))


class LoRaFrame(unittest.TestCase):
    def test_reading_fields(self):
        rd = lora.read_reading(synth.lora_payload(hour=20))
        self.assertEqual(rd, {"meter": synth.METER.hex(), "counter": 5, "index_l": synth.INDEX_L,
                              "hour": 20, "yesterday_l": synth.YESTERDAY_L,
                              "consumption_2d_l": synth.CONSUMPTION_2D, "night_time_s": synth.NIGHT_TIME_S,
                              "temperature_dc": synth.TEMP_DC, "temperature_prev_dc": synth.TEMP_PREV_DC,
                              "temperature_prev2_dc": synth.TEMP_PREV2_DC})

    def test_temperature_history(self):
        # the LoRa frame carries three days of temperature: today (38), yesterday (39), two days ago (40)
        rd = lora.read_reading(synth.lora_payload())
        self.assertEqual((rd["temperature_dc"], rd["temperature_prev_dc"], rd["temperature_prev2_dc"]),
                         (synth.TEMP_DC, synth.TEMP_PREV_DC, synth.TEMP_PREV2_DC))

    def test_other_frame_type_has_no_reading(self):
        p = bytearray(synth.lora_payload())
        p[20:22] = b"\x1e\xc7"
        self.assertIsNone(lora.read_reading(bytes(p)))

    def test_symbols_round_trip(self):
        p = synth.lora_payload()
        self.assertEqual(lora.decode_symbols(synth.lora_symbols(p)), (p, True))


@slow
class LoRaRadio(unittest.TestCase):
    def test_decode_on_usual_channel(self):
        p = synth.lora_payload()
        res = lora.decode(synth.lora_iq(p), synth.CENTRE, synth.RATE)
        self.assertEqual(res, (p, True, 867.7e6))

    def test_decode_on_another_channel(self):
        p = synth.lora_payload(index_l=654321)
        payload, ok, channel = lora.decode(synth.lora_iq(p, channel=868.1e6, cfo_hz=-2100), synth.CENTRE, synth.RATE)
        self.assertEqual((payload, ok, channel), (p, True, 868.1e6))

    def test_noise_is_not_a_frame(self):
        self.assertIsNone(lora.decode(synth.noise_cu8(3.3), synth.CENTRE, synth.RATE))


@slow
class EndToEnd(unittest.TestCase):
    """Whole program on a fictional recording: LoRa frame, direct and relayed Homerider frames,
    plus a LoRa frame from another meter that must be ignored."""

    def test_replay(self):
        other = bytes.fromhex("aabbccddeeff")
        parts = [synth.noise_cu8(1.5, seed=10),
                 synth.lora_iq(synth.lora_payload(meter=other, index_l=999999), seed=11),
                 synth.noise_cu8(2.0, seed=12),
                 synth.lora_iq(synth.lora_payload(), seed=13),
                 synth.noise_cu8(2.0, seed=14),
                 synth.fsk_iq(synth.homerider_raw(synth.homerider_payload()), 4800, 90e3, 5e3, seed=15),
                 synth.noise_cu8(1.0, seed=16),
                 synth.fsk_iq(synth.homerider_raw(synth.homerider_payload(relayed=True)), 19200, 500e3, 12e3,
                              preamble_s=0.1, seed=17),
                 synth.noise_cu8(1.5, seed=18)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "replay.cu8")
            np.concatenate(parts).tofile(path)
            env = dict(os.environ, METER="5322 12.34.56.78.9A.BC", INPUT=path, INPUT_START="2026-01-15T08:54:00",
                       DATA_DIR=os.path.join(d, "data"), MQTT_HOST="", TZ="Europe/Paris", DECODE_WORKERS="1")
            out = subprocess.run([sys.executable, APP], env=env, capture_output=True, text=True, timeout=int(os.environ.get("TEST_TIMEOUT", 600)))
            log = out.stdout + out.stderr
            self.assertEqual(out.returncode, 0, log)
            msgs = {}
            for line in log.splitlines():
                if " MQTT cyble2mqtt/" in line and not line.rstrip().endswith("…"):
                    topic, payload = line.split(" MQTT ", 1)[1].split(" ", 1)
                    msgs.setdefault(topic.rsplit("/", 1)[1], []).append(payload)
            # family A: exactly one reading, published from LoRa and not a second one from Homerider
            # (counted on the log line, which may be truncated; fields read from the durable state)
            reading_lines = [ln for ln in log.splitlines() if " MQTT cyble2mqtt/123456789abc/reading " in ln]
            self.assertEqual(len(reading_lines), 1, log)
            state = json.loads(msgs["state"][-1])
            self.assertEqual(state["radio_path"], "direct + relay")
            self.assertEqual(state["frame_type"], "daily")
            self.assertEqual(state["transmission_counter"], 5)
            with open(os.path.join(d, "data", "state.json")) as fh:
                reading = json.load(fh)["reading"]
            self.assertEqual(reading["index_l"], synth.INDEX_L)
            self.assertEqual(reading["yesterday_l"], synth.YESTERDAY_L)
            self.assertEqual(reading["index_time"], "2026-01-15T00:00:00+01:00")
            self.assertEqual(reading["consumption_2d_l"], synth.CONSUMPTION_2D)
            self.assertEqual(reading["temperature_prev_c"], synth.TEMP_PREV_DC / 10)


if __name__ == "__main__":
    unittest.main()
