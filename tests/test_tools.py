"""Tests for tools/check_decoding.py, on fictional frames."""
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "..", "tools")
sys.path.insert(0, HERE)
sys.path.insert(0, TOOLS)
import synth  # noqa: E402

import check_decoding  # noqa: E402


def lora_row(day, hour=20, **reading):
    return {"t": f"{day}T{hour:02d}:54:40.000+01:00", "path": "lora", "hex": synth.lora_payload(**reading).hex()}


def homerider_row(day, hour=20, blocks="v" * 15, flip=None, **kw):
    payload = bytearray(synth.homerider_payload(**kw))
    if flip is not None:
        payload[flip] ^= 0x20                          # a bit error, as a weak signal leaves
    return {"t": f"{day}T{hour:02d}:55:20.000+01:00", "path": "direct", "repeater": None, "level": 25.0,
            "blocks": blocks, "hex": synth.homerider_raw(bytes(payload)).hex()}


class CheckDecoding(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.frames = os.path.join(self.dir.name, "frames.jsonl")

    def write(self, rows):
        with open(self.frames, "w") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    def report(self, readings=None):
        out = io.StringIO()
        return check_decoding.report(self.frames, readings, out=out), out.getvalue()

    def test_family_a_lora_and_homerider_agree(self):
        self.write([lora_row("2026-01-15", index_l=1000, yesterday_l=30),
                    homerider_row("2026-01-15", index_l=1000, yesterday_l=30)])
        res, text = self.report()
        self.assertEqual(res["family"], "A")
        self.assertEqual(res["days"], {dt.date(2026, 1, 15): 1000})
        self.assertEqual(res["disagree"], [])
        self.assertIn("2026-01-15", text)

    def test_reports_a_homerider_index_that_differs_from_lora(self):
        self.write([lora_row("2026-01-15", index_l=1000), homerider_row("2026-01-15", index_l=1001)])
        res, _ = self.report()
        self.assertEqual(res["disagree"], [(dt.date(2026, 1, 15), 1000, 1001)])

    def test_compares_with_the_published_readings(self):
        self.write([lora_row("2026-01-15", index_l=1000), lora_row("2026-01-16", index_l=1040)])
        res, text = self.report({dt.date(2026, 1, 15): 1000, dt.date(2026, 1, 16): 1041, dt.date(2026, 1, 17): 1100})
        self.assertEqual((res["checked"], res["exact"]), (2, 1))
        self.assertEqual(res["mismatches"], [(dt.date(2026, 1, 16), 1040, 1041)])
        self.assertIn("1/2", text)

    def test_family_b_midnight_index_is_yesterdays(self):
        app = synth.family_b_application(variant=4, index_l=5000, since_1d_l=300, since_2d_l=450, today_l=100)
        self.write([homerider_row("2026-01-15", application=app)])
        res, _ = self.report({dt.date(2026, 1, 14): 4700, dt.date(2026, 1, 15): 4900})
        self.assertEqual(res["family"], "B")
        # index - since yesterday's midnight, and on this variant index - since this morning's
        self.assertEqual(res["days"], {dt.date(2026, 1, 14): 4700, dt.date(2026, 1, 15): 4900})
        self.assertEqual((res["checked"], res["exact"]), (2, 2))

    def test_a_damaged_frame_is_counted_not_read(self):
        # the pair of blocks that holds the index: wrong CRC and a parity that no longer holds
        self.write([homerider_row("2026-01-15", blocks="vvvvvvvvvxvvvvv", flip=42 + 96 + 5, index_l=1000)])
        res, _ = self.report()
        self.assertEqual(res["days"], {})
        self.assertEqual(res["kinds"]["damaged"], 1)

    def test_command_line(self):
        self.write([lora_row("2026-01-15", index_l=1000)])
        readings = os.path.join(self.dir.name, "readings.json")
        with open(readings, "w") as f:
            json.dump({"2026-01-15": 1000}, f)
        run = subprocess.run([sys.executable, os.path.join(TOOLS, "check_decoding.py"), self.frames, readings],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("1/1", run.stdout)


if __name__ == "__main__":
    unittest.main()
