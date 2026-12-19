"""When the index is pushed to Home Assistant statistics (python3 -m unittest discover -s tests)."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import synth  # noqa: E402
from synth import homerider, lora  # noqa: E402
import cyble2mqtt  # noqa: E402

T0 = dt.datetime(2026, 12, 19, 8, 55, 19).timestamp()


class _Output:
    base = "cyble2mqtt/123456789abc"

    def __init__(self):
        self.sent = []

    def pub(self, topic, payload, retain=True):
        self.sent.append((topic.rsplit("/", 1)[1], payload))

    def readings(self):
        return [p for topic, p in self.sent if topic == "reading"]


class _Stats:
    sid = "cyble2mqtt:test_water"

    def __init__(self):
        self.pushes = []

    def push_rows(self, rows):
        self.pushes.append(rows)


class StatisticsPush(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False}
        self.dec = cyble2mqtt.Decoder(c, _Output())
        self.dec.hastats = self.stats = _Stats()
        self.ref = {"h": {"counter": 10}, "level": 28.2}

    def _pushes(self):
        if self.dec.stat_thread:
            self.dec.stat_thread.join(10)
        return len(self.stats.pushes)

    def _daily(self):
        return homerider.decode_daily(synth.homerider_payload())

    def test_homerider_reading_is_pushed_when_the_lora_frame_was_missed(self):
        self.dec.state["reading"] = {"index_l": 1, "index_time": "2026-12-18T00:00:00+01:00"}   # yesterday's
        self.dec._homerider_reading(self._daily(), T0, self.ref, has_lora=True)
        self.assertEqual(self._pushes(), 1)

    def test_homerider_reading_is_not_pushed_again_after_the_lora_one(self):
        midnight = dt.datetime.fromtimestamp(T0).astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        self.dec.state["reading"] = {"index_l": synth.INDEX_L, "index_time": midnight.isoformat(timespec="seconds")}
        self.dec._homerider_reading(self._daily(), T0, self.ref, has_lora=True)
        self.assertEqual(self._pushes(), 0)

    def test_new_monthly_table_is_pushed_once(self):
        record = lora.read_monthly(synth.lora_monthly_payload())
        self.dec._monthly(record, T0)
        self.assertEqual(self._pushes(), 1)
        self.dec._monthly(record, T0 + 20)                       # the same table again, by the other radio
        self.assertEqual(self._pushes(), 1)

    def test_nothing_is_pushed_without_home_assistant(self):
        self.dec.hastats = None
        self.dec._homerider_reading(self._daily(), T0, self.ref, has_lora=False)
        self.dec._monthly(lora.read_monthly(synth.lora_monthly_payload()), T0)
        self.assertEqual(len(self.stats.pushes), 0)


class ReadingWithoutLoRa(unittest.TestCase):
    """A transmission whose LoRa frame was missed: the Homerider frame, which carries the same
    record, feeds the Index and Consumption sensors instead."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False}
        self.out = _Output()
        self.dec = cyble2mqtt.Decoder(c, self.out)
        self.ref = {"h": {"counter": 10}, "level": 28.2}
        self.midnight = dt.datetime.fromtimestamp(T0).astimezone().replace(
            hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        self.daily = homerider.decode_daily(synth.homerider_payload())

    def test_homerider_reading_is_published_when_the_lora_frame_was_missed(self):
        self.dec.state["reading"] = {"index_l": synth.INDEX_L - 400, "index_time": "2026-12-18T00:00:00+01:00"}
        self.dec._homerider_reading(self.daily, T0, self.ref, has_lora=True)
        (reading,) = self.out.readings()
        self.assertEqual((reading["index_l"], reading["yesterday_l"], reading["index_time"]),
                         (synth.INDEX_L, synth.YESTERDAY_L, self.midnight))
        self.assertEqual(reading["temperature_c"], synth.TEMP_DC / 10)

    def test_no_second_reading_when_the_lora_frame_was_received(self):
        self.dec.state["reading"] = {"index_l": synth.INDEX_L, "index_time": self.midnight}
        self.dec._homerider_reading(self.daily, T0, self.ref, has_lora=True)
        self.assertEqual(self.out.readings(), [])

    def test_restart_republishes_the_latest_reading_not_an_older_lora_one(self):
        # an index going back would be taken for a meter reset by Home Assistant
        self.dec.state["reading"] = {"index_l": synth.INDEX_L - 400, "index_time": "2026-12-18T00:00:00+01:00"}
        self.dec._homerider_reading(self.daily, T0, self.ref, has_lora=True)
        again = cyble2mqtt.Decoder(self.dec.c, _Output())           # restart: state read back from disk
        again.republish()
        self.assertEqual([r["index_l"] for r in again.out.readings()], [synth.INDEX_L])

    def test_a_lora_reading_is_still_known_as_such_after_a_homerider_one(self):
        self.dec.state["reading"] = {"index_l": synth.INDEX_L - 400, "index_time": "2026-12-18T00:00:00+01:00"}
        self.dec._homerider_reading(self.daily, T0, self.ref, has_lora=True)
        self.assertEqual(self.dec.state["reading"]["index_time"], "2026-12-18T00:00:00+01:00")   # the LoRa one


class MonthlyLoRaFrameIsLogged(unittest.TestCase):
    def test_monthly_lora_frame_is_written_to_the_frame_log(self):
        # the statistics are rebuilt from frames.jsonl: a monthly frame heard over LoRa must be in it
        with tempfile.TemporaryDirectory() as d:
            c = {"data": d, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False,
                 "freq": 868.0e6, "rate": 2.4e6}
            dec = cyble2mqtt.Decoder(c, _Output())
            payload = synth.lora_monthly_payload()
            dec._run = lambda fn, *a: (payload, True, 867.7e6)
            self.assertTrue(dec._lora({"iq": None, "t0": T0, "level": 20.0}))
            with open(os.path.join(d, "frames.jsonl")) as f:
                rows = [json.loads(line) for line in f]
            self.assertEqual([(r["path"], r["hex"]) for r in rows], [("lora", payload.hex())])


if __name__ == "__main__":
    unittest.main()
