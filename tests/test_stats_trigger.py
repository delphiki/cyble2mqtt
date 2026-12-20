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

    def push_frames(self, path):
        self.pushes.append(path)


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

    def test_family_b_reading_is_pushed(self):
        rec = homerider.read_family_b(synth.family_b_application())
        self.dec._family_b_reading(rec, T0, self.ref, has_lora=False)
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
        self.assertEqual(reading["consumption_16d_l"], synth.CONSUMPTION_16D)
        self.assertNotIn("night_time", reading)

    def test_a_day_without_water_publishes_no_temperature(self):
        frame = bytearray(synth.lora_payload())
        frame[56], frame[38] = 213, 213
        daily = homerider.decode_daily(synth.homerider_payload(lora_frame=bytes(frame)))
        self.dec._homerider_reading(daily, T0, self.ref, has_lora=True)
        (reading,) = self.out.readings()
        self.assertIsNone(reading["temperature_c"])
        self.assertEqual(reading["temperature_history_c"],
                         [None] + [t / 10 for t in synth.TEMP_HISTORY_DC[1:]])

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


class HourlyProfile(unittest.TestCase):
    """Family B, variant 0: the 24 hourly volumes are published once their lag is known."""

    H = 3600

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False}
        self.out = _Output()
        self.dec = cyble2mqtt.Decoder(c, self.out)
        self.ref = {"h": {"counter": 10}, "level": 28.2}

    def _send(self, t, index_l, hourly_l=synth.HOURLY_L):
        rec = homerider.read_family_b(synth.family_b_application(variant=0, index_l=index_l, since_1d_l=10,
                                                                 since_2d_l=20, hourly_l=hourly_l))
        self.dec._family_b_reading(rec, t, self.ref, has_lora=False)
        return [p for topic, p in self.out.sent if topic == "homerider"][-1]

    def _three(self, lag, gap=12 * 3600):
        used = sum(synth.HOURLY_L[lag:lag + 12])
        self._send(T0, 1000)
        self._send(T0 + gap, 1000 + used)
        return self._send(T0 + 2 * gap, 1000 + used + 50)

    def test_nothing_is_published_before_the_lag_is_known(self):
        self.assertNotIn("hourly_l", self._send(T0, 1000))
        self.assertNotIn("hourly_l", self._send(T0 + 12 * self.H, 1100))

    def test_third_transmission_dates_the_profile(self):
        hr = self._three(lag=11)
        self.assertEqual(len(hr["hourly_l"]), 24)
        end = dt.datetime.fromtimestamp(T0 + 24 * self.H - 11 * self.H).astimezone()
        self.assertEqual(hr["hourly_end"], end.isoformat(timespec="seconds"))

    def test_lag_survives_a_restart_and_a_day_that_tells_nothing(self):
        self._three(lag=1)
        again = cyble2mqtt.Decoder(self.dec.c, self.out)
        self.dec = again
        hr = self._send(T0 + 60 * self.H, 5000)                  # no neighbours 12 h apart
        end = dt.datetime.fromtimestamp(T0 + 60 * self.H - self.H).astimezone()
        self.assertEqual(hr["hourly_end"], end.isoformat(timespec="seconds"))

    def test_transmissions_not_12_hours_apart_teach_nothing(self):
        self.assertNotIn("hourly_l", self._three(lag=0, gap=24 * 3600))

    def test_a_contradicted_lag_is_forgotten(self):
        self._three(lag=0)
        used = sum(synth.HOURLY_L[11:23])
        hr = self._send(T0 + 36 * self.H, 1000 + sum(synth.HOURLY_L[0:12]) + 50 + used)
        hr = self._send(T0 + 48 * self.H, 9000)                  # says 11 h where 0 h was learnt
        self.assertNotIn("hourly_l", hr)


class Discovery(unittest.TestCase):
    """The entities announced to Home Assistant."""

    def setUp(self):
        c = {"prefix": "cyble2mqtt", "meter": synth.METER.hex(), "discovery": "homeassistant", "mqtt_host": ""}
        self.out = cyble2mqtt.Output(c)
        self.sent = {}
        self.out.pub = lambda topic, payload, retain=True: self.sent.__setitem__(topic, payload)
        self.out.announce()

    def _config(self, obj):
        return self.sent["homeassistant/sensor/cyble_%s/%s/config" % (synth.METER.hex(), obj)]

    def test_the_sixteen_day_consumption_is_a_sensor_in_litres(self):
        conf = self._config("consumption_16d")
        self.assertEqual((conf["unit_of_measurement"], conf["device_class"]), ("L", "water"))
        self.assertIn("consumption_16d_l", conf["value_template"])

    def test_the_daily_event_time_is_withdrawn(self):
        # it was never a time: an empty retained config removes the entity from Home Assistant
        self.assertEqual(self._config("guess_night_time"), "")
