"""Record type D (Diehl modules) and what is said of a record type that is not read
(python3 -m unittest discover -s tests)."""
import logging
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import synth  # noqa: E402
from synth import homerider, lora  # noqa: E402
import cyble2mqtt  # noqa: E402

WHOLE = "v" * 9                                    # block status of a short frame received whole


def _short(record, **kw):
    return synth.homerider_payload(short=True, lora_frame=record, counter=record[14] >> 4, **kw)


class RecordD(unittest.TestCase):
    def test_fields(self):
        rd = lora.read_diehl_record(synth.diehl_record())
        self.assertEqual(rd, {"counter": 15, "index_l": 1405145, "yesterday_l": 217,
                              "consumption_2d_l": 521, "consumption_16d_l": 7673})

    def test_another_record_type_is_not_read_as_d(self):
        self.assertIsNone(lora.read_diehl_record(synth.lora_payload()))
        self.assertIsNone(lora.read_record(synth.diehl_record()))

    def test_consumptions_that_do_not_grow_with_the_period_are_refused(self):
        # nothing else vouches for the layout: two days cannot be less than one, nor sixteen than two
        self.assertIsNone(lora.read_diehl_record(synth.diehl_record(yesterday_l=600, consumption_2d_l=521)))
        self.assertIsNone(lora.read_diehl_record(synth.diehl_record(consumption_2d_l=521, consumption_16d_l=400)))

    def test_short_frame_gives_the_reading(self):
        info = homerider.decode_from_copies([(_short(synth.diehl_record()), WHOLE)])
        self.assertEqual(info["frame_type"], "daily")
        self.assertEqual(info["record_type"], "D")
        self.assertEqual(info["daily"]["index_l"], 1405145)
        self.assertEqual(info["daily"]["yesterday_l"], 217)
        self.assertNotIn("temperature_dc", info["daily"])           # no temperature is read on this type

    def test_no_reading_when_its_blocks_are_damaged(self):
        p = bytearray(_short(synth.diehl_record()))
        p[42 + 5] ^= 0x10                                           # first pair of blocks: the reading
        info = homerider.decode_from_copies([(bytes(p), "vvvxvvvvv")])
        self.assertIsNone(info["daily"])


class RecordType(unittest.TestCase):
    def test_long_frame(self):
        info = homerider.decode_from_copies([(synth.homerider_payload(), "v" * 15)])
        self.assertEqual(info["record_type"], "A")
        monthly = synth.homerider_payload(lora_frame=synth.lora_monthly_payload())
        self.assertEqual(homerider.decode_from_copies([(monthly, "v" * 15)])["record_type"], "C")

    def test_family_b_has_none(self):
        p = synth.homerider_payload(application=synth.family_b_application())
        self.assertIsNone(homerider.decode_from_copies([(p, "v" * 15)])["record_type"])

    def test_none_when_the_block_holding_it_is_damaged(self):
        info = homerider.decode_from_copies([(_short(synth.diehl_record()), "vxvvvvvvv")])
        self.assertIsNone(info["record_type"])

    def test_unread_record_is_handed_over_as_it_is(self):
        record = synth.diehl_record(record_type=0x0E)
        info = homerider.decode_from_copies([(_short(record), WHOLE)])
        self.assertEqual(info["record_type"], "E")
        self.assertEqual(info["frame_type"], "other")
        self.assertIsNone(info["daily"])
        self.assertEqual(info["record"], record[14:65])


class _Output:
    base = "cyble2mqtt/123456789abc"

    def __init__(self):
        self.sent = {}

    def pub(self, topic, payload, retain=True):
        self.sent[topic.rsplit("/", 1)[1]] = payload

    def set_module(self, module):
        self.module = module


class Published(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        c = {"data": self.dir.name, "input": "", "input_start": "", "meter": synth.METER.hex(), "save_iq": False, "silence_h": 30,
             "freq": synth.CENTRE, "rate": synth.RATE}
        self.out = _Output()
        self.dec = cyble2mqtt.Decoder(c, self.out)

    def _transmission(self, record):
        raw = synth.homerider_raw(_short(record))
        h = homerider.read_header(raw)
        self.dec._frame({"t0": 1798000000.0, "level": 30.0, "centre": synth.CENTRE, "iq": b""}, raw, h, WHOLE)
        self.dec._publish()

    def test_type_d_feeds_the_reading(self):
        self._transmission(synth.diehl_record())
        self.assertEqual(self.out.sent["state"]["frame_type"], "daily")
        self.assertEqual(self.out.sent["state"]["record_type"], "D")
        self.assertEqual(self.out.sent["state"]["meter_mode"], "Homerider (decoded)")
        self.assertEqual(self.out.sent["reading"]["index_l"], 1405145)
        self.assertEqual(self.out.sent["reading"]["yesterday_l"], 217)
        self.assertEqual(self.out.sent["homerider"]["day_before_l"], 521 - 217)
        self.assertEqual(self.out.sent["frame"]["record_type"], "D")
        self.assertNotIn("record", self.out.sent["frame"])          # a record that is read needs no dump

    def test_type_d_names_the_module_as_a_diehl_one(self):
        self._transmission(synth.diehl_record())
        self.assertEqual(self.out.module, "diehl")
        again = cyble2mqtt.Decoder(self.dec.c, _Output())           # and it is remembered over a restart
        self.assertEqual(again.out.module, "diehl")

    def test_unread_type_is_named_and_dumped(self):
        record = synth.diehl_record(record_type=0x0E)
        with self.assertLogs(cyble2mqtt.log, logging.WARNING) as logs:
            self._transmission(record)
        self.assertEqual(self.out.sent["state"]["record_type"], "E")
        self.assertEqual(self.out.sent["frame"]["record"], record[14:65].hex())
        self.assertNotIn("reading", self.out.sent)
        self.assertTrue(any("record type E" in line and record[14:65].hex() in line for line in logs.output),
                        logs.output)

    def test_configuration_record_is_known_and_raises_no_warning(self):
        record = bytearray(synth.diehl_record(record_type=0x0B))
        with self.assertNoLogs(cyble2mqtt.log, logging.WARNING):
            self._transmission(bytes(record))
        self.assertEqual(self.out.sent["state"]["record_type"], "B")


class Device(unittest.TestCase):
    """The device Home Assistant shows is an Itron module until a record says it is another make."""

    def setUp(self):
        self.out = cyble2mqtt.Output({"prefix": "cyble2mqtt", "meter": synth.METER.hex(), "mqtt_host": "",
                                      "discovery": "homeassistant"})

    def test_itron_by_default(self):
        d = self.out._device()
        self.assertEqual((d["manufacturer"], d["model"]), ("Itron", "Cyble G3-ITR (Homerider)"))

    def test_diehl_once_known(self):
        with self.assertLogs(cyble2mqtt.log, logging.INFO) as logs:
            self.out.set_module("diehl")
        d = self.out._device()
        self.assertEqual((d["manufacturer"], d["model"]), ("Diehl Metering", "HRL-c-G3 (Homerider)"))
        # the entities are announced again, so that Home Assistant renames the device
        self.assertTrue(any("/config" in line and "Diehl Metering" in line for line in logs.output))

    def test_nothing_is_announced_again_when_nothing_changes(self):
        self.out.set_module("diehl")
        with self.assertNoLogs(cyble2mqtt.log, logging.INFO):
            self.out.set_module("diehl")


if __name__ == "__main__":
    unittest.main()
