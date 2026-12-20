"""What is logged when rtl_sdr stops (python3 -m unittest discover -s tests)."""
import os
import queue
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import cyble2mqtt  # noqa: E402

CONFIG = {"input": "", "device": "0", "freq": 868e6, "rate": 2.4e6, "gain": 32.8, "ppm": 0}


def _run_reader(script):
    """Runs the reader against a fake rtl_sdr and returns the log lines it wrote."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "rtl_sdr")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + script)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        q = queue.Queue()
        with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]}):
            with unittest.TestCase().assertLogs(cyble2mqtt.log, "ERROR") as logs:
                cyble2mqtt.reader(CONFIG, q, threading.Event())
        return q, logs.output


class RtlSdrStops(unittest.TestCase):
    def test_the_reason_given_by_rtl_sdr_is_logged(self):
        _, logs = _run_reader("echo 'usb_claim_interface error -6' >&2\nexit 1\n")
        self.assertTrue(any("usb_claim_interface error -6" in line for line in logs), logs)

    def test_the_exit_code_is_logged(self):
        _, logs = _run_reader("exit 3\n")
        self.assertTrue(any("code 3" in line for line in logs), logs)

    def test_only_the_last_lines_are_kept(self):
        _, logs = _run_reader("i=0; while [ $i -lt 200 ]; do echo \"line $i\" >&2; i=$((i+1)); done\nexit 1\n")
        text = "\n".join(logs)
        self.assertIn("line 199", text)
        self.assertNotIn("line 0\n", text + "\n")

    def test_the_end_of_the_stream_is_still_signalled(self):
        q, _ = _run_reader("exit 1\n")
        self.assertIsNone(q.get_nowait())


if __name__ == "__main__":
    unittest.main()
