"""Decoding tests on fictional frames (python3 -m unittest discover -s tests)."""
import datetime as dt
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

    def test_relayed_header_from_a_repeater_of_another_series(self):
        # seen once: an address in 18 c9 and byte 21 = 09, the "relayed" bit still set
        other = bytes.fromhex("18c901020304")
        p = bytearray(synth.homerider_payload(relayed=True, sender=other))
        p[21] = 0x09
        h = homerider.read_header(synth.homerider_raw(bytes(p)))
        self.assertEqual(h["meter"], synth.METER.hex())
        self.assertTrue(h["relayed"])
        self.assertEqual(h["repeater"], other.hex())

    def test_another_sender_without_the_relayed_bit_is_rejected(self):
        p = synth.homerider_payload(relayed=False, sender=bytes.fromhex("18c901020304"))
        self.assertIsNone(homerider.read_header(synth.homerider_raw(p)))

    def test_inconsistent_header_rejected(self):
        p = bytearray(self.payload)
        p[12] ^= 0x01
        self.assertIsNone(homerider.read_header(synth.homerider_raw(bytes(p))))


class HomeriderRecord(unittest.TestCase):
    """The application record: de-interleaving, parity code, and the fields it shares with LoRa."""

    def test_application_bytes(self):
        p = synth.homerider_payload(counter=7)
        self.assertEqual(homerider.application(p), synth.application_record(counter=7))
        self.assertIsNone(homerider.application(p[:200]))

    def test_daily_record_is_the_lora_record(self):
        # the Homerider frame carries bytes 14..64 of the LoRa frame: same parser, same fields
        p = synth.homerider_payload(counter=7, index_l=0x12345678, yesterday_l=70000, hour=20)
        expected = lora.read_reading(synth.lora_payload(counter=7, index_l=0x12345678, yesterday_l=70000, hour=20))
        del expected["meter"]
        self.assertEqual(homerider.decode_daily(p), expected)
        self.assertEqual(expected["index_l"], 0x12345678)       # the full 32-bit index, no anchor needed

    def test_other_frame_type_has_no_daily_record(self):
        app = bytearray(synth.application_record())
        app[50:52] = b"\x52\x61"                                 # not the 04 20 marker of a daily record
        p = synth.homerider_payload()[:42] + synth.interleave(bytes(app))
        self.assertIsNone(homerider.decode_daily(p))

    def test_decode_needs_full_frame(self):
        self.assertIsNone(homerider.decode_daily(b"\x00" * 150))

    def test_parity_code(self):
        self.assertEqual(homerider.parity(0x0000), 0x0000)
        self.assertEqual(homerider.parity(0x0008), 0xa196)       # as observed on real frames
        self.assertEqual(homerider.parity(0x0003), homerider.parity(1) ^ homerider.parity(2))   # linear
        # a [32,16] code of minimum distance 8: three wrong bits in a word can never go unnoticed
        weights = [bin(d).count("1") + bin(homerider.parity(d)).count("1") for d in range(1, 1 << 16)]
        self.assertEqual(min(weights), 8)

    def test_parity_ok(self):
        p = synth.homerider_payload()
        self.assertTrue(all(homerider.parity_ok(p, pair) for pair in range(6)))
        bad = bytearray(p)
        bad[42 + 32 * 3 + 5] ^= 0x20                             # one data bit of the 4th pair
        self.assertFalse(homerider.parity_ok(bytes(bad), 3))
        self.assertTrue(homerider.parity_ok(bytes(bad), 2))


class HomeriderCombine(unittest.TestCase):
    """Block-combining across the direct frame and its relayed copy, and partial decoding.

    The two copies of one transmission carry the same daily record; the header (blocks 0-2) aside,
    each block is identical, so a block lost in one can be taken from the other.
    """

    @staticmethod
    def _damage(payload, block, mark="x"):
        """(payload, status) for a 15-block frame with one block's bytes flipped and marked."""
        a = 0 if block == 0 else 10 + 16 * (block - 1)
        b = 10 if block == 0 else 10 + 16 * block
        p = bytearray(payload)
        for i in range(a, b):
            p[i] ^= 0xFF
        s = list("v" * 15)
        s[block] = mark
        return bytes(p), "".join(s)

    def test_merge_takes_each_block_from_a_good_copy(self):
        good = synth.homerider_payload(counter=7)
        direct = self._damage(good, 9)     # the direct frame lost block 9 (part of the index)
        relay = self._damage(good, 11)     # the relayed copy lost block 11
        merged_p, merged_s = homerider.merge([direct, relay])
        self.assertEqual(merged_s, "v" * 15)
        self.assertEqual(merged_p, good)

    def test_combining_recovers_the_reading(self):
        good = synth.homerider_payload(counter=7)
        info = homerider.decode_from_copies([self._damage(good, 9), self._damage(good, 11)])
        self.assertEqual(info["daily"], homerider.decode_daily(good))
        self.assertEqual(info["frame_type"], "daily")

    def test_decodes_despite_an_unrelated_damaged_block(self):
        # a single copy, damaged on block 5 (outside the daily record): the reading still decodes
        good = synth.homerider_payload(counter=7)
        info = homerider.decode_from_copies([self._damage(good, 5)])
        self.assertEqual(info["daily"], homerider.decode_daily(good))
        self.assertEqual(info["frame_type"], "damaged")

    def test_no_decode_when_a_daily_block_is_lost_in_every_copy(self):
        good = synth.homerider_payload(counter=7)
        info = homerider.decode_from_copies([self._damage(good, 9), self._damage(good, 9)])
        self.assertIsNone(info["daily"])

    def test_a_lost_temperature_block_only_costs_the_temperature(self):
        # the latest temperature sits in the last pair of blocks; the reading is in an earlier one
        good = synth.homerider_payload(counter=7)
        daily = homerider.decode_from_copies([self._damage(good, 13)])["daily"]
        self.assertEqual(daily["index_l"], synth.INDEX_L)
        self.assertNotIn("temperature_dc", daily)
        self.assertEqual(daily["temperature_history_dc"], list(synth.TEMP_HISTORY_DC))

    def test_parity_vouches_for_a_block_whose_crc_was_cut_off(self):
        # a direct frame often ends before the check bytes of its last block ('?'): the parity
        # code of the record still proves that the data bytes are right
        good = synth.homerider_payload(counter=7)
        info = homerider.decode_from_copies([(good, "v" * 14 + "?")])
        self.assertEqual(info["daily"], homerider.decode_daily(good))


class HomeriderMonthly(unittest.TestCase):
    """The monthly frame travels in the same container as the daily one."""

    def setUp(self):
        self.lora_frame = synth.lora_monthly_payload(month=11, offset_l=105, counter=8)
        self.p = synth.homerider_payload(lora_frame=self.lora_frame)
        self.expected = lora.read_monthly(self.lora_frame)
        del self.expected["meter"]

    def test_monthly_record_is_decoded(self):
        info = homerider.decode_from_copies([(self.p, "v" * 15)])
        self.assertEqual(info["monthly"], self.expected)
        self.assertIsNone(info["daily"])
        self.assertEqual(info["frame_type"], "monthly")

    def test_daily_frame_has_no_monthly_record(self):
        info = homerider.decode_from_copies([(synth.homerider_payload(), "v" * 15)])
        self.assertIsNone(info["monthly"])
        self.assertEqual(info["frame_type"], "daily")

    def test_no_monthly_record_when_one_of_its_blocks_is_lost(self):
        bad = bytearray(self.p)
        bad[42 + 32 * 4 + 5] ^= 0x20                             # a data bit of the 5th pair: days 13 to 23
        info = homerider.decode_from_copies([(bytes(bad), "v" * 11 + "x" + "v" * 3)])
        self.assertIsNone(info["monthly"])


class HomeriderFamilyB(unittest.TestCase):
    """Modules that send no LoRa frame carry another record: the index when they transmit and what
    was used since the last two midnights."""

    def test_index_and_midnight_references(self):
        app = synth.family_b_application(variant=0, index_l=628305, since_1d_l=141, since_2d_l=235)
        rec = homerider.read_family_b(app)
        self.assertEqual({k: rec[k] for k in ("variant", "index_l", "since_midnight_1d_l", "since_midnight_2d_l",
                                              "index_midnight_l", "day_before_l")},
                         {"variant": 0, "index_l": 628305, "since_midnight_1d_l": 141,
                          "since_midnight_2d_l": 235, "index_midnight_l": 628164, "day_before_l": 94})

    def _marked(self, first, kind, **kw):
        app = bytearray(synth.family_b_application(**kw))
        app[0], app[5] = first, kind
        return bytes(app)

    def test_record_with_other_values_in_bytes_0_and_5_is_read(self):
        # seen on 3 modules: 0c .. 65 fd, 0c .. 66 fd and 00 .. 63 fd instead of 08 .. 63 fd
        for first, kind in ((0x0c, 0x65), (0x0c, 0x66), (0x00, 0x63)):
            rec = homerider.read_family_b(self._marked(first, kind, index_l=38479610, since_1d_l=8854, since_2d_l=14509))
            self.assertIsNotNone(rec, (first, kind))
            self.assertEqual((rec["index_l"], rec["index_midnight_l"], rec["day_before_l"]), (38479610, 38470756, 5655))

    def test_bytes_never_seen_on_these_modules_are_not_a_family_b_record(self):
        self.assertIsNone(homerider.read_family_b(self._marked(0x08, 0x21)))
        app = bytearray(synth.family_b_application())
        app[6] = 0x00
        self.assertIsNone(homerider.read_family_b(bytes(app)))

    def test_such_a_record_is_not_taken_for_the_record_of_a_lora_module(self):
        p = synth.homerider_payload(application=self._marked(0x0c, 0x65))
        info = homerider.decode_from_copies([(p, "v" * 15)])
        self.assertIsNotNone(info["family_b"])
        self.assertEqual((info["daily"], info["monthly"], info["record"]), (None, None, None))

    def test_a_record_that_is_read_tells_the_family_when_the_header_marker_does_not(self):
        p = bytearray(synth.homerider_payload(application=synth.family_b_application()))
        p[24] = 0x67                                             # seen once, on a record that reads
        info = homerider.decode_from_copies([(bytes(p), "v" * 15)])
        self.assertIsNotNone(info["family_b"])
        self.assertEqual(info["family"], "B")

    def test_variant_0_gives_a_24_hour_total_and_its_hourly_profile(self):
        rec = homerider.read_family_b(synth.family_b_application(variant=0))
        self.assertEqual(rec["window_l"], sum(synth.HOURLY_L))
        self.assertEqual(len(rec["hourly_l"]), 24)
        for got, sent in zip(rec["hourly_l"], synth.HOURLY_L):   # one byte per hour, log scale: ~2 %
            self.assertAlmostEqual(got, sent, delta=max(0.5, 0.03 * sent))
        self.assertEqual(rec["hourly_l"][0], 0)                  # an hour without water is exactly 0

    def test_variant_4_has_no_hourly_profile(self):
        self.assertNotIn("hourly_l", homerider.read_family_b(synth.family_b_application(variant=4)))

    def test_shares_that_do_not_add_up_are_not_a_profile(self):
        app = bytearray(synth.family_b_application(variant=0))
        app[34:58] = bytes([200] * 24)                           # 24 hours at 12 % each
        rec = homerider.read_family_b(bytes(app))
        self.assertEqual(rec["index_l"], 2563848)                # the rest of the record still reads
        self.assertNotIn("hourly_l", rec)

    def test_variant_4_also_gives_today_and_yesterday(self):
        app = synth.family_b_application(variant=4, index_l=2563053, since_1d_l=499, since_2d_l=785,
                                         today_l=229, history_l=(207, 185, 501))
        rec = homerider.read_family_b(app)
        self.assertEqual((rec["today_l"], rec["yesterday_l"], rec["day_before_l"]), (229, 270, 286))
        self.assertEqual(rec["history_l"], [207, 185, 501])      # the three days before those

    def test_byte_57_not_byte_3_tells_the_days_layout(self):
        # seen on three modules: byte 3 = 0, yet the record holds today and the days before
        app = synth.family_b_application(variant=0, days=True, index_l=2563053, since_1d_l=499, since_2d_l=785,
                                         today_l=229, history_l=(207, 185, 501))
        rec = homerider.read_family_b(app)
        self.assertEqual((rec["today_l"], rec["yesterday_l"]), (229, 270))
        self.assertEqual(rec["history_l"], [207, 185, 501])
        self.assertNotIn("hourly_l", rec)                        # not 24 hours made up from those bytes
        self.assertNotIn("window_l", rec)

    def test_byte_57_not_byte_3_tells_the_hourly_layout(self):
        # seen on two modules: byte 3 = 4, yet the record holds a 24 h total and its hourly shares
        rec = homerider.read_family_b(synth.family_b_application(variant=4, days=False))
        self.assertEqual(rec["window_l"], sum(synth.HOURLY_L))
        self.assertEqual(len(rec["hourly_l"]), 24)
        self.assertNotIn("today_l", rec)

    MIDNIGHTS = [500000 + 200 * k + 7 * (k % 3) for k in range(17)]     # fictional, oldest first

    def test_history_frame_gives_the_index_at_17_midnights(self):
        p = synth.homerider_payload(history=synth.history_application(self.MIDNIGHTS, clock_s=472_347_904))
        self.assertEqual(len(p), 202)
        rec = homerider.read_history(p)
        self.assertEqual(rec["midnights_l"], self.MIDNIGHTS)
        self.assertEqual(rec["clock_s"], 472_347_904)
        info = homerider.decode_from_copies([(p, "v" * 13)])
        self.assertEqual(info["frame_type"], "history")
        self.assertEqual(info["history"]["midnights_l"], self.MIDNIGHTS)
        self.assertEqual(info["family"], "B")                    # only these modules send it

    def test_history_frame_is_dated_from_the_day_it_is_received(self):
        rec = homerider.read_history(synth.homerider_payload(history=synth.history_application(self.MIDNIGHTS)))
        days = homerider.history_days(rec, dt.datetime.fromisoformat("2026-12-20T09:52:00+01:00"))
        self.assertEqual(len(days), 17)
        self.assertEqual(days[dt.date(2026, 12, 20)], self.MIDNIGHTS[-1])   # this morning's midnight
        self.assertEqual(days[dt.date(2026, 12, 4)], self.MIDNIGHTS[0])     # 16 days back
        # just after midnight the module's clock, a few minutes late, may still be on the day before
        self.assertIsNone(homerider.history_days(rec, dt.datetime.fromisoformat("2026-12-20T00:05:00+01:00")))

    def test_history_frame_with_a_lost_block_is_not_read(self):
        p = synth.homerider_payload(history=synth.history_application(self.MIDNIGHTS))
        damaged = bytearray(p)
        damaged[100] ^= 0x10                                     # one bit: neither the CRC nor the parity holds
        info = homerider.decode_from_copies([(bytes(damaged), "vvvvvvxvvvvvv")])
        self.assertIsNone(info["history"])
        self.assertEqual(info["frame_type"], "damaged")

    def test_indexes_that_go_back_are_not_a_history(self):
        wrong = list(self.MIDNIGHTS)
        wrong[5] = wrong[4] - 1
        p = synth.homerider_payload(history=synth.history_application(wrong))
        self.assertIsNone(homerider.read_history(p))
        self.assertEqual(homerider.decode_from_copies([(p, "v" * 13)])["frame_type"], "unknown")

    def test_profile_lag_is_found_from_what_was_used_between_two_transmissions(self):
        # the profile is the 24 h that end 0, 1 or 11 h before the transmission: what the index gained
        # between the two transmissions before this one is the sum of 12 of its hours
        hourly = homerider.read_family_b(synth.family_b_application(variant=0))["hourly_l"]
        for lag in (0, 1, 11):
            self.assertEqual(homerider.profile_lag(sum(synth.HOURLY_L[lag:lag + 12]), hourly), lag)

    def test_profile_lag_is_not_guessed(self):
        hourly = homerider.read_family_b(synth.family_b_application(variant=0))["hourly_l"]
        self.assertIsNone(homerider.profile_lag(999, hourly))    # matches no window
        flat = [10.0] * 24
        self.assertIsNone(homerider.profile_lag(120, flat))      # matches all three: tells nothing

    def test_a_family_a_record_is_not_read_as_family_b(self):
        self.assertIsNone(homerider.read_family_b(synth.application_record()))

    def test_inconsistent_counters_are_rejected(self):
        # less used since two midnights ago than since the last one: not this record
        self.assertIsNone(homerider.read_family_b(synth.family_b_application(since_1d_l=500, since_2d_l=400)))

    def test_family_b_frame_has_no_daily_record(self):
        app = bytearray(synth.family_b_application())
        app[44] = 0x5A                                           # bytes that happen to look like a daily record
        app[50:52] = b"\x04\x20"
        p = synth.homerider_payload(application=bytes(app))
        self.assertIsNone(homerider.decode_daily(p))

    def test_decoded_from_the_copies_of_a_transmission(self):
        p = synth.homerider_payload(application=synth.family_b_application(variant=4))
        info = homerider.decode_from_copies([(p, "v" * 15)])
        self.assertEqual(info["family"], "B")
        self.assertIsNone(info["daily"])
        self.assertEqual(info["family_b"]["index_l"], 2563848)
        self.assertEqual(info["family_b"]["yesterday_l"], 270)

    def test_not_decoded_when_its_blocks_are_damaged(self):
        p = bytearray(synth.homerider_payload(application=synth.family_b_application()))
        p[42 + 5] ^= 0x20                                        # one bit of the first pair of blocks
        info = homerider.decode_from_copies([(bytes(p), "vvvxvvvvvvvvvvv")])
        self.assertIsNone(info["family_b"])

    def test_hourly_profile_left_out_when_its_last_blocks_are_damaged(self):
        # the profile runs over application bytes 34-57: its last ten hours sit in the fourth pair of blocks
        p = bytearray(synth.homerider_payload(application=synth.family_b_application(variant=0)))
        p[42 + 96 + 1] ^= 0x80                                   # one bit there: an hour without water gains 2 L,
                                                                 # too little for the shares to stop adding up
        info = homerider.decode_from_copies([(bytes(p), "vvvvvvvvvxvvvvv")])
        self.assertEqual(info["family_b"]["index_l"], 2563848)   # the reading does not depend on them
        self.assertNotIn("hourly_l", info["family_b"])
        whole = homerider.decode_from_copies([(synth.homerider_payload(application=synth.family_b_application()),
                                               "v" * 15)])
        self.assertEqual(len(whole["family_b"]["hourly_l"]), 24)

    def test_family_a_frame_has_no_family_b_record(self):
        info = homerider.decode_from_copies([(synth.homerider_payload(), "v" * 15)])
        self.assertIsNone(info["family_b"])


class HomeriderShortFrame(unittest.TestCase):
    """Some modules send a 138-byte frame: the same record, without the 44 leading application bytes.

    Bytes 14..17 of the record travel in the header (bytes 22..25) and bytes 18..64 in three pairs
    of blocks instead of six.
    """

    def test_whole_short_frame_is_not_incomplete(self):
        p = synth.homerider_payload(counter=11, short=True)
        self.assertEqual(len(p), 138)
        self.assertEqual(homerider.frame_type(p), "daily")
        self.assertEqual(homerider.frame_type(p[:100]), "incomplete")      # a frame really cut short

    def test_whole_frame_of_another_length_is_unknown_not_incomplete(self):
        # the length byte says how long the frame is: received whole but of a length never seen
        p = bytearray(synth.homerider_payload(counter=11)[:170])
        p[0] = len(p) - 1
        info = homerider.decode_from_copies([(bytes(p), "v" * 11)])
        self.assertEqual(info["frame_type"], "unknown")
        self.assertEqual((info["daily"], info["monthly"], info["family_b"]), (None, None, None))
        p[0] = 0xE9                                                        # the same bytes, cut short
        self.assertEqual(homerider.frame_type(bytes(p)), "incomplete")

    def test_daily_record_is_the_lora_record(self):
        p = synth.homerider_payload(counter=11, short=True, index_l=413881, yesterday_l=566, hour=19)
        expected = lora.read_reading(synth.lora_payload(counter=11, index_l=413881, yesterday_l=566, hour=19))
        del expected["meter"]
        self.assertEqual(homerider.decode_daily(p), expected)
        info = homerider.decode_from_copies([(p, "v" * 9)])
        self.assertEqual(info["daily"], expected)
        self.assertEqual(info["frame_type"], "daily")
        self.assertIsNone(info["family_b"])

    def test_monthly_record_is_the_lora_record(self):
        frame = synth.lora_monthly_payload(month=11, offset_l=105, counter=15)
        p = synth.homerider_payload(counter=15, short=True, lora_frame=frame)
        info = homerider.decode_from_copies([(p, "v" * 9)])
        self.assertEqual(info["monthly"], lora.read_monthly_record(frame))
        self.assertEqual(info["frame_type"], "monthly")
        self.assertIsNone(info["daily"])

    def test_record_of_another_type_is_neither(self):
        frame = bytearray(synth.lora_payload(counter=11))
        frame[14] = 0xBB
        p = synth.homerider_payload(counter=11, short=True, lora_frame=bytes(frame))
        info = homerider.decode_from_copies([(p, "v" * 9)])
        self.assertEqual((info["daily"], info["monthly"], info["frame_type"]), (None, None, "other"))

    @staticmethod
    def _damage(p, block):
        p = bytearray(p)
        start = 10 + 16 * (block - 1)
        p[start + 3] ^= 0x10                    # one bit: the block CRC and the parity both fail
        s = list("v" * 9)
        s[block] = "x"
        return bytes(p), "".join(s)

    def test_no_reading_when_its_blocks_are_lost(self):
        good = synth.homerider_payload(counter=11, short=True)
        info = homerider.decode_from_copies([self._damage(good, 3)])
        self.assertIsNone(info["daily"])
        self.assertEqual(info["frame_type"], "damaged")

    def test_no_reading_when_the_header_block_of_the_record_is_lost(self):
        # bytes 22..25 hold the record type: without them the record cannot be told apart
        good = synth.homerider_payload(counter=11, short=True)
        self.assertIsNone(homerider.decode_from_copies([self._damage(good, 1)])["daily"])

    def test_a_lost_temperature_block_only_costs_the_temperature(self):
        good = synth.homerider_payload(counter=11, short=True)
        daily = homerider.decode_from_copies([self._damage(good, 7)])["daily"]
        self.assertEqual(daily["index_l"], synth.INDEX_L)
        self.assertNotIn("temperature_dc", daily)
        self.assertEqual(daily["temperature_history_dc"], list(synth.TEMP_HISTORY_DC))

    def test_no_monthly_table_when_one_of_its_blocks_is_lost(self):
        frame = synth.lora_monthly_payload(month=11, offset_l=105, counter=15)
        good = synth.homerider_payload(counter=15, short=True, lora_frame=frame)
        self.assertIsNone(homerider.decode_from_copies([self._damage(good, 6)])["monthly"])

    def test_raw_frame_round_trip(self):
        p = synth.homerider_payload(counter=11, short=True)
        raw = synth.homerider_raw(p)
        self.assertEqual(len(raw), homerider.raw_length(raw[0]))
        self.assertEqual(homerider.payload(raw), p)
        self.assertEqual(homerider.read_header(raw)["counter"], 11)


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
                              "consumption_2d_l": synth.CONSUMPTION_2D, "consumption_16d_l": synth.CONSUMPTION_16D,
                              "temperature_dc": synth.TEMP_DC,
                              "temperature_history_dc": list(synth.TEMP_HISTORY_DC)})

    def test_latest_temperature_is_byte_56(self):
        # byte 56 is the freshest measurement; bytes 38-40 repeat it 2, 3 and 4 days later
        p = bytearray(synth.lora_payload())
        p[56], p[38] = 111, 99
        rd = lora.read_reading(bytes(p))
        self.assertEqual((rd["temperature_dc"], rd["temperature_history_dc"][0]), (111, 99))

    def test_a_day_without_water_has_no_temperature(self):
        # the module then stores 213 instead of a measurement
        p = bytearray(synth.lora_payload(yesterday_l=0))
        p[56] = 213
        self.assertIsNone(lora.read_reading(bytes(p))["temperature_dc"])

    def test_213_on_a_day_with_water_is_a_real_temperature(self):
        # 21.3 degC is a plausible reading in summer: only a day without water makes it a marker
        p = bytearray(synth.lora_payload())
        p[56] = 213
        self.assertEqual(lora.read_reading(bytes(p))["temperature_dc"], 213)

    def test_the_temperature_history_is_left_as_sent(self):
        # nothing in the record tells whether an older 213 was a marker or 21.3 degC
        p = bytearray(synth.lora_payload(yesterday_l=0))
        p[39] = 213
        self.assertEqual(lora.read_reading(bytes(p))["temperature_history_dc"],
                         [synth.TEMP_HISTORY_DC[0], 213, synth.TEMP_HISTORY_DC[2]])

    def test_other_frame_type_has_no_reading(self):
        p = bytearray(synth.lora_payload())
        p[20:22] = b"\x1e\xc7"
        self.assertIsNone(lora.read_reading(bytes(p)))

    def test_daily_record_whose_flag_byte_is_clear(self):
        # byte 21 is a flag, not a constant: some modules send 04 00 with the very same record
        p = bytearray(synth.lora_payload())
        p[20:22] = b"\x04\x00"
        self.assertEqual(lora.read_reading(bytes(p))["index_l"], synth.INDEX_L)

    def test_record_of_another_type_is_not_a_reading(self):
        p = bytearray(synth.lora_payload())
        p[14] = (p[14] & 0xF0) | 0x0B               # a third record type, whatever bytes 20-21 hold
        self.assertIsNone(lora.read_reading(bytes(p)))

    def test_monthly_frame_lists_each_day_of_a_month(self):
        rec = lora.read_monthly(synth.lora_monthly_payload(month=11, offset_l=105, counter=8))
        self.assertEqual(rec, {"meter": synth.METER.hex(), "counter": 8, "month": 11, "offset_l": 105,
                               "values": [v - 105 for v in synth.MONTH_DAILY_L] + [0]})

    def test_monthly_and_daily_frames_are_told_apart(self):
        self.assertIsNone(lora.read_monthly(synth.lora_payload()))
        monthly = bytearray(synth.lora_monthly_payload())
        monthly[20:22] = b"\x04\x20"                # data bytes that happen to look like the daily marker
        self.assertIsNone(lora.read_reading(bytes(monthly)))

    def test_monthly_frame_with_an_impossible_month_is_rejected(self):
        self.assertIsNone(lora.read_monthly(synth.lora_monthly_payload(month=13)))

    def test_month_table_adds_the_offset_and_drops_missing_days(self):
        import datetime as dt
        rec = lora.read_monthly(synth.lora_monthly_payload(month=11, offset_l=105))
        table = lora.month_table(rec, dt.date(2026, 12, 3))
        self.assertEqual(table, {"month": "2026-11", "daily_l": synth.MONTH_DAILY_L,
                                 "total_l": sum(synth.MONTH_DAILY_L), "offset_l": 105})

    def test_month_table_keeps_days_without_consumption(self):
        import datetime as dt
        days = [500] * 22 + [0, 1] + [300] * 7                  # a 31-day month, with nobody home on two days
        rec = lora.read_monthly(synth.lora_monthly_payload(month=10, daily_l=days, offset_l=0))
        self.assertEqual(lora.month_table(rec, dt.date(2026, 11, 27))["daily_l"], days)

    def test_month_table_of_december_received_in_january(self):
        import datetime as dt
        rec = lora.read_monthly(synth.lora_monthly_payload(month=12, daily_l=[400] * 31, offset_l=0))
        self.assertEqual(lora.month_table(rec, dt.date(2027, 1, 3))["month"], "2026-12")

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
            self.assertEqual(reading["temperature_c"], synth.TEMP_DC / 10)
            self.assertEqual(reading["consumption_16d_l"], synth.CONSUMPTION_16D)
            self.assertNotIn("night_time", reading)
            # the Homerider frame alone yields the same absolute index as LoRa
            self.assertNotIn("does not match", log)
            self.assertIn('/homerider {"index_l": %d,' % synth.INDEX_L, log)


    def test_replay_of_a_monthly_frame(self):
        frame = synth.lora_monthly_payload(month=12, daily_l=[400 + d for d in range(31)], offset_l=399)
        parts = [synth.noise_cu8(1.5, seed=20),
                 synth.fsk_iq(synth.homerider_raw(synth.homerider_payload(lora_frame=frame)), 4800, 90e3, 5e3, seed=21),
                 synth.noise_cu8(1.5, seed=22)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "replay.cu8")
            np.concatenate(parts).tofile(path)
            env = dict(os.environ, METER="5322 12.34.56.78.9A.BC", INPUT=path, INPUT_START="2027-01-03T11:12:00",
                       DATA_DIR=os.path.join(d, "data"), MQTT_HOST="", TZ="Europe/Paris", DECODE_WORKERS="1")
            out = subprocess.run([sys.executable, APP], env=env, capture_output=True, text=True, timeout=int(os.environ.get("TEST_TIMEOUT", 600)))
            log = out.stdout + out.stderr
            self.assertEqual(out.returncode, 0, log)
            with open(os.path.join(d, "data", "state.json")) as fh:
                state = json.load(fh)
            self.assertEqual(state["published"]["frame_type"], "monthly")
            self.assertEqual(state["monthly"]["month"], "2026-12")
            self.assertEqual(state["monthly"]["daily_l"], [400 + d for d in range(31)])
            self.assertEqual(state["monthly"]["total_l"], sum(400 + d for d in range(31)))
            self.assertIn(" MQTT cyble2mqtt/123456789abc/monthly ", log)
            self.assertNotIn("/reading ", log)                   # a monthly frame is not a reading


    def test_replay_of_a_family_b_frame(self):
        app = synth.family_b_application(variant=4, index_l=2563053, since_1d_l=499, since_2d_l=785, today_l=229)
        parts = [synth.noise_cu8(1.5, seed=30),
                 synth.fsk_iq(synth.homerider_raw(synth.homerider_payload(application=app)), 4800, 90e3, 5e3, seed=31),
                 synth.noise_cu8(1.5, seed=32)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "replay.cu8")
            np.concatenate(parts).tofile(path)
            env = dict(os.environ, METER="5322 12.34.56.78.9A.BC", INPUT=path, INPUT_START="2026-11-27T16:13:00",
                       DATA_DIR=os.path.join(d, "data"), MQTT_HOST="", TZ="Europe/Paris", DECODE_WORKERS="1")
            out = subprocess.run([sys.executable, APP], env=env, capture_output=True, text=True, timeout=int(os.environ.get("TEST_TIMEOUT", 600)))
            log = out.stdout + out.stderr
            self.assertEqual(out.returncode, 0, log)
            with open(os.path.join(d, "data", "state.json")) as fh:
                state = json.load(fh)
            self.assertEqual(state["published"]["meter_mode"], "Homerider (decoded)")
            hr = state["hr"]
            self.assertEqual(hr["index_l"], 2563053)             # the index when the module transmitted
            self.assertTrue(hr["index_time"].startswith("2026-11-27T16:13:"), hr)
            self.assertEqual(hr["index_midnight_l"], 2563053 - 499)
            self.assertEqual(hr["index_midnight_time"], "2026-11-26T00:00:00+01:00")
            self.assertEqual((hr["today_l"], hr["yesterday_l"], hr["day_before_l"]), (229, 270, 286))
            self.assertIn(" MQTT cyble2mqtt/123456789abc/reading ", log)   # no LoRa: this is the reading

    def test_replay_of_a_history_frame(self):
        midnights = [800000 + 150 * k for k in range(17)]
        payload = synth.homerider_payload(history=synth.history_application(midnights))
        parts = [synth.noise_cu8(1.5, seed=50),
                 synth.fsk_iq(synth.homerider_raw(payload), 4800, 90e3, 5e3, seed=51),
                 synth.noise_cu8(1.5, seed=52)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "replay.cu8")
            np.concatenate(parts).tofile(path)
            env = dict(os.environ, METER="5322 12.34.56.78.9A.BC", INPUT=path, INPUT_START="2026-12-20T09:52:00",
                       DATA_DIR=os.path.join(d, "data"), MQTT_HOST="", TZ="Europe/Paris", DECODE_WORKERS="1")
            out = subprocess.run([sys.executable, APP], env=env, capture_output=True, text=True, timeout=int(os.environ.get("TEST_TIMEOUT", 600)))
            log = out.stdout + out.stderr
            self.assertEqual(out.returncode, 0, log)
            self.assertNotIn("unknown length", log)
            with open(os.path.join(d, "data", "state.json")) as fh:
                state = json.load(fh)
            self.assertEqual(state["published"]["frame_type"], "history")
            self.assertEqual(state["published"]["meter_mode"], "Homerider (decoded)")
            hist = state["history"]
            self.assertEqual(hist["midnight_l"]["2026-12-20"], midnights[-1])
            self.assertEqual(hist["midnight_l"]["2026-12-04"], midnights[0])
            self.assertEqual(hist["daily_l"]["2026-12-19"], 150)             # used on the 19th
            self.assertEqual(len(hist["daily_l"]), 16)
            self.assertIn(" MQTT cyble2mqtt/123456789abc/history ", log)

    def test_replay_of_a_short_frame(self):
        payload = synth.homerider_payload(counter=11, short=True, index_l=413881, yesterday_l=566)
        parts = [synth.noise_cu8(1.5, seed=40),
                 synth.fsk_iq(synth.homerider_raw(payload), 4800, 90e3, 5e3, seed=41),
                 synth.noise_cu8(1.5, seed=42)]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "replay.cu8")
            np.concatenate(parts).tofile(path)
            env = dict(os.environ, METER="5322 12.34.56.78.9A.BC", INPUT=path, INPUT_START="2026-12-19T19:28:00",
                       DATA_DIR=os.path.join(d, "data"), MQTT_HOST="", TZ="Europe/Paris", DECODE_WORKERS="1")
            out = subprocess.run([sys.executable, APP], env=env, capture_output=True, text=True, timeout=int(os.environ.get("TEST_TIMEOUT", 600)))
            log = out.stdout + out.stderr
            self.assertEqual(out.returncode, 0, log)
            with open(os.path.join(d, "data", "state.json")) as fh:
                state = json.load(fh)
            self.assertEqual(state["published"]["frame_type"], "daily")
            self.assertEqual(state["published"]["meter_mode"], "Homerider (decoded)")
            self.assertEqual(state["hr"]["index_l"], 413881)
            self.assertEqual(state["hr"]["index_time"], "2026-12-19T00:00:00+01:00")
            self.assertEqual(state["reading_published"]["yesterday_l"], 566)   # no LoRa: this is the reading
            self.assertIn(" MQTT cyble2mqtt/123456789abc/reading ", log)


if __name__ == "__main__":
    unittest.main()
