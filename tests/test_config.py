"""Configuration tests: environment, Home Assistant app options, and what the app declares."""
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
import cyble2mqtt  # noqa: E402


def app_schema():
    """Option names declared in the schema of the Home Assistant app (ha-app/config.yaml)."""
    with open(os.path.join(ROOT, "ha-app", "config.yaml")) as f:
        text = f.read()
    return re.findall(r"^  ([a-z_0-9]+):", text.split("\nschema:\n", 1)[1], re.M)


class Config(unittest.TestCase):
    def config(self, options=None, **env):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "options.json")
            if options is not None:
                with open(path, "w") as f:
                    json.dump(options, f)
            with mock.patch.object(cyble2mqtt, "OPTIONS", path), \
                    mock.patch.dict(os.environ, {"METER": "1234 5678 9ABC", **env}, clear=True):
                return cyble2mqtt.config()

    def test_log_level_defaults_to_info(self):
        self.assertEqual(self.config()["log_level"], "INFO")

    def test_log_level_from_the_environment(self):
        self.assertEqual(self.config(LOG_LEVEL="debug")["log_level"], "DEBUG")

    def test_log_level_from_the_app_options(self):
        self.assertEqual(self.config({"meter": "1234 5678 9ABC", "log_level": "DEBUG"})["log_level"], "DEBUG")

    def test_save_all_iq_is_off_by_default(self):
        self.assertFalse(self.config()["save_all_iq"])

    def test_save_all_iq_from_the_environment(self):
        self.assertTrue(self.config(SAVE_ALL_IQ="1")["save_all_iq"])

    def test_save_all_iq_from_the_app_options(self):
        self.assertTrue(self.config({"meter": "1234 5678 9ABC", "save_all_iq": True})["save_all_iq"])

    def test_save_all_iq_limit_defaults_to_500_mb(self):
        self.assertEqual(self.config()["save_all_iq_max_mb"], 500)

    def test_save_all_iq_limit_from_the_environment(self):
        self.assertEqual(self.config(SAVE_ALL_IQ_MAX_MB="2000")["save_all_iq_max_mb"], 2000)

    def test_the_app_declares_the_save_all_iq_options(self):
        self.assertIn("save_all_iq", app_schema())
        self.assertIn("save_all_iq_max_mb", app_schema())

    def test_unknown_log_level_falls_back_to_info(self):
        with self.assertLogs("cyble2mqtt", "WARNING"):
            self.assertEqual(self.config(LOG_LEVEL="chatty")["log_level"], "INFO")

    def test_app_options_reach_the_configuration(self):
        c = self.config({"meter": "1234 5678 9ABC", "rtl_freq": 868.1e6, "rtl_rate": 1.8e6, "mqtt_prefix": "water",
                         "discovery_prefix": "ha", "ha_statistic": "cyble2mqtt:mine"})
        self.assertEqual((c["freq"], c["rate"], c["prefix"], c["discovery"], c["ha_statistic"]),
                         (868.1e6, 1.8e6, "water", "ha", "cyble2mqtt:mine"))


@unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "ha-app")), "ha-app/ is not in the Docker build context")
class HomeAssistantApp(unittest.TestCase):
    def test_every_declared_option_is_read(self):
        with open(os.path.join(ROOT, "cyble2mqtt.py")) as f:
            source = f.read()
        unread = [o for o in app_schema() if f'get("{o.upper()}"' not in source]
        self.assertEqual(unread, [])

    def test_every_declared_option_is_documented(self):
        with open(os.path.join(ROOT, "ha-app", "DOCS.md")) as f:
            docs = f.read()
        missing = [o for o in app_schema() if f"`{o}`" not in docs]
        self.assertEqual(missing, [])

    def test_the_options_the_readme_relies_on_are_declared(self):
        # the README tells users to set LOG_LEVEL=DEBUG; tuning and topic settings mirror the environment
        for option in ("log_level", "rtl_freq", "rtl_rate", "mqtt_prefix", "discovery_prefix", "ha_statistic"):
            self.assertIn(option, app_schema())


if __name__ == "__main__":
    unittest.main()
