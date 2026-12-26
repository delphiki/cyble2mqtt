"""Tests for the Home Assistant statistics push (python3 -m unittest discover -s tests)."""
import datetime as dt
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

os.environ["TZ"] = "Europe/Paris"                      # the fictional frames are stamped in that zone
import time  # noqa: E402
time.tzset()

import hastats  # noqa: E402
import synth  # noqa: E402


def _server_frame(text):
    """A server-side (unmasked) text frame, the mirror of hastats.encode_frame."""
    b = text.encode()
    n = len(b)
    hdr = bytearray([0x81])
    if n < 126:
        hdr.append(n)
    elif n < 65536:
        hdr.append(126)
        hdr += struct.pack(">H", n)
    else:
        hdr.append(127)
        hdr += struct.pack(">Q", n)
    return bytes(hdr) + b


class FrameCodec(unittest.TestCase):
    def test_round_trip(self):
        for text in ("hi", "x" * 200, "y" * 70000, json.dumps({"a": list(range(500))})):
            frame = hastats.encode_frame(text)             # masked (client -> server)
            buf = {"p": 0}

            def recv(k):
                s = frame[buf["p"]:buf["p"] + k]
                buf["p"] += k
                return s

            opcode, payload = hastats.read_frame(recv)
            self.assertEqual(opcode, 0x1)
            self.assertEqual(payload.decode(), text)

    def test_url(self):
        self.assertEqual(hastats._ws_url("http://ha:8123"), "ws://ha:8123/api/websocket")
        self.assertEqual(hastats._ws_url("https://ha/"), "wss://ha/api/websocket")
        self.assertEqual(hastats._ws_url("ws://ha/api/websocket"), "ws://ha/api/websocket")
        self.assertEqual(hastats._ws_url("ha:8123"), "ws://ha:8123/api/websocket")
        # Supervisor proxy (add-on): kept as-is, not suffixed with /api/websocket
        self.assertEqual(hastats._ws_url("ws://supervisor/core/websocket"), "ws://supervisor/core/websocket")


class SeriesAndMessage(unittest.TestCase):
    def _frames_file(self, rows):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            for t, idx in rows:
                p = synth.lora_payload(index_l=idx)
                f.write(json.dumps({"t": t, "path": "lora", "hex": p.hex()}) + "\n")
            f.write(json.dumps({"t": "2026-11-29T20:55:00+01:00", "path": "direct", "hex": "00"}) + "\n")
        return path

    def test_series_one_row_per_day_last_wins(self):
        path = self._frames_file([
            ("2026-11-27T08:55:00+01:00", 554447),
            ("2026-11-27T20:55:00+01:00", 554447),         # same day, heard again
            ("2026-11-28T20:55:30+01:00", 554898),
        ])
        try:
            rows = hastats.index_series_from_frames(path)
        finally:
            os.unlink(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0].isoformat(), "2026-11-27T00:00:00+01:00")
        self.assertEqual([v for _, v in rows], [554447, 554898])

    # --- the monthly frame fills the days nobody heard -------------------------------------------
    NOV = [300 + d for d in range(30)]                       # fictional litres of each day of November

    def _history_file(self, rows):
        """rows: (time, kind, value) with kind 'reading' (index), 'monthly-hr' or 'monthly-lora' (daily list)."""
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            for t, kind, value in rows:
                if kind == "reading":
                    row = {"path": "lora", "hex": synth.lora_payload(index_l=value).hex()}
                elif kind == "reading-hr-short":
                    raw = synth.homerider_raw(synth.homerider_payload(index_l=value, short=True))
                    row = {"path": "direct", "hex": raw.hex(), "blocks": "v" * 9}
                elif kind in ("reading-hr", "reading-hr-damaged"):
                    raw = bytearray(synth.homerider_raw(synth.homerider_payload(index_l=value)))
                    blocks = "v" * 15
                    if kind == "reading-hr-damaged":             # the blocks holding the index: wrong CRC, wrong parity
                        raw[10 + 2 + 9 * 18 + 3] ^= 0x10
                        blocks = "v" * 9 + "xx" + "v" * 4
                    row = {"path": "direct", "hex": bytes(raw).hex(), "blocks": blocks}
                else:
                    frame = synth.lora_monthly_payload(month=11, daily_l=value, offset_l=min(value) - 1)
                    if kind == "monthly-lora":
                        row = {"path": "lora", "hex": frame.hex()}
                    else:
                        raw = synth.homerider_raw(synth.homerider_payload(lora_frame=frame))
                        row = {"path": "direct", "hex": raw.hex(), "blocks": "v" * 15}
                f.write(json.dumps({"t": t, **row}) + "\n")
        return path

    def _series(self, rows):
        path = self._history_file(rows)
        try:
            return {d.astimezone().date().isoformat(): v for d, v in hastats.index_series_from_frames(path)}
        finally:
            os.unlink(path)

    def test_monthly_frame_fills_the_previous_month(self):
        got = self._series([("2026-12-01T08:55:00+01:00", "reading", 500000),
                            ("2026-12-02T08:55:00+01:00", "reading", 500400),
                            ("2026-12-03T11:12:00+01:00", "monthly-hr", self.NOV)])
        self.assertEqual(len(got), 32)                           # 30 days of November + the two readings
        self.assertEqual(got["2026-11-30"], 500000 - self.NOV[29])
        self.assertEqual(got["2026-11-01"], 500000 - sum(self.NOV))
        self.assertEqual(got["2026-12-02"], 500400)

    def test_monthly_lora_frame_fills_the_previous_month_too(self):
        got = self._series([("2026-12-01T08:55:00+01:00", "reading", 500000),
                            ("2026-12-03T11:11:30+01:00", "monthly-lora", self.NOV)])
        self.assertEqual(got["2026-11-01"], 500000 - sum(self.NOV))

    def test_a_reading_inside_the_month_anchors_it_as_well(self):
        got = self._series([("2026-11-10T08:55:00+01:00", "reading", 400000),
                            ("2026-12-03T11:12:00+01:00", "monthly-hr", self.NOV)])
        self.assertEqual(got["2026-11-09"], 400000 - self.NOV[8])
        self.assertEqual(got["2026-12-01"], 400000 + sum(self.NOV[9:]))

    def test_monthly_frame_without_any_reading_to_anchor_it_adds_nothing(self):
        got = self._series([("2026-12-05T08:55:00+01:00", "reading", 500000),
                            ("2026-12-07T11:12:00+01:00", "monthly-hr", self.NOV)])
        self.assertEqual(got, {"2026-12-05": 500000})

    def test_monthly_frame_that_contradicts_the_readings_is_left_out(self):
        got = self._series([("2026-11-30T08:55:00+01:00", "reading", 499000),      # the table says 329 L that day
                            ("2026-12-01T08:55:00+01:00", "reading", 500000),
                            ("2026-12-03T11:12:00+01:00", "monthly-hr", self.NOV)])
        self.assertEqual(got, {"2026-11-30": 499000, "2026-12-01": 500000})

    # --- a morning without its LoRa frame ---------------------------------------------------------
    def test_homerider_frame_gives_the_day_its_lora_frame_missed(self):
        got = self._series([("2026-12-18T08:54:00+01:00", "reading", 564636),
                            ("2026-12-19T08:55:19+01:00", "reading-hr", 564991)])
        self.assertEqual(got, {"2026-12-18": 564636, "2026-12-19": 564991})

    def test_lora_reading_wins_over_the_homerider_frame_of_the_same_day(self):
        got = self._series([("2026-12-19T08:55:19+01:00", "reading-hr", 111111),
                            ("2026-12-19T08:54:55+01:00", "reading", 564991)])
        self.assertEqual(got, {"2026-12-19": 564991})

    def test_homerider_frame_with_damaged_reading_blocks_is_not_used(self):
        got = self._series([("2026-12-18T08:54:00+01:00", "reading", 564636),
                            ("2026-12-19T08:55:19+01:00", "reading-hr-damaged", 564991)])
        self.assertEqual(got, {"2026-12-18": 564636})

    def test_short_homerider_frame_gives_the_day(self):
        got = self._series([("2026-12-19T19:28:56+01:00", "reading-hr-short", 413881)])
        self.assertEqual(got, {"2026-12-19": 413881})

    def test_series_missing_file(self):
        self.assertEqual(hastats.index_series_from_frames("/nonexistent/frames.jsonl"), [])

    def test_build_message(self):
        d = dt.datetime.fromisoformat("2026-11-27T00:00:00+01:00")
        msg = hastats.build_import_message("123456789abc", [(d, 554447)])
        self.assertEqual(msg["type"], "recorder/import_statistics")
        meta = msg["metadata"]
        self.assertEqual(meta["statistic_id"], "cyble2mqtt:123456789abc_water")
        self.assertEqual(meta["source"], "cyble2mqtt")   # must equal the prefix of statistic_id
        self.assertTrue(meta["has_sum"])
        self.assertFalse(meta["has_mean"])
        self.assertEqual(meta["unit_of_measurement"], "L")
        # index at midnight of D is the total at the end of D-1 (placed at D-1's start); the sum is
        # anchored to 0 on the first reading, the state keeps the real index
        self.assertEqual(msg["stats"], [{"start": "2026-11-26T00:00:00+01:00", "state": 554447, "sum": 0}])

    def test_build_message_m3(self):
        d = dt.datetime.fromisoformat("2026-11-27T00:00:00+01:00")
        msg = hastats.build_import_message("123456789abc", [(d, 554447)], unit="m³")
        self.assertEqual(msg["metadata"]["unit_of_measurement"], "m³")
        self.assertEqual(msg["stats"][0]["start"], "2026-11-26T00:00:00+01:00")   # shifted to the previous day
        self.assertEqual(msg["stats"][0]["state"], 554.447)                       # real index, in m³
        self.assertEqual(msg["stats"][0]["sum"], 0)                               # anchored to 0 on the first reading

    def test_first_point_has_no_consumption_spike(self):
        rows = [(dt.datetime.fromisoformat(f"2026-11-{d}T00:00:00+01:00"), v)
                for d, v in [(27, 554447), (28, 554898)]]
        stats = hastats.build_import_message("m", rows)["stats"]
        self.assertEqual(stats[0]["sum"], 0)                                      # no 554447 L spike on day one

    def test_consumption_lands_on_the_right_day(self):
        # Readings: index at midnight of 27, 28, 29 Nov. Consumption of the 27th = idx(28)-idx(27) = 451.
        rows = [(dt.datetime.fromisoformat(f"2026-11-{d}T00:00:00+01:00"), v)
                for d, v in [(27, 554447), (28, 554898), (29, 555272)]]
        stats = {s["start"][:10]: s["sum"] for s in hastats.build_import_message("m", rows)["stats"]}
        # HA shows, for the period starting at day X 00:00, sum(X) - sum(X-1)
        day27 = stats["2026-11-27"] - stats["2026-11-26"]
        self.assertEqual(day27, 451)                                               # consumption of the 27th, on the 27th

    def test_spread_over_24_hours(self):
        rows = [(dt.datetime.fromisoformat(f"2026-11-{d}T00:00:00+01:00"), v)
                for d, v in [(27, 554447), (28, 554898), (29, 555272)]]
        stats = hastats.build_import_message("m", rows, spread=True)["stats"]
        self.assertEqual(len(stats), 48)                                           # two full days, 24 rows each
        self.assertEqual(stats[0]["start"], "2026-11-27T00:00:00+01:00")           # day 27 filled in place
        self.assertEqual(stats[1]["start"], "2026-11-27T01:00:00+01:00")
        self.assertEqual(stats[24]["start"], "2026-11-28T00:00:00+01:00")          # next day
        self.assertEqual(stats[23]["sum"], 451)                                    # last hour reaches the day's total (anchored at 0)
        self.assertEqual(stats[0]["sum"], round(451 / 24, 3))                      # first hour = 1/24 of the day, no spike
        # each hour carries ~1/24, give or take rounding to the litre's thousandth
        deltas = {round(stats[i]["sum"] - stats[i - 1]["sum"], 3) for i in range(1, 24)}
        self.assertLessEqual(deltas, {18.791, 18.792})


class FamilyBSeries(unittest.TestCase):
    """A module that sends no LoRa frame: its statistics come from the index it sends twice a day,
    the midnights it refers to and, on variant 0, its hourly profile."""

    BASE = 700000
    START = dt.datetime.fromisoformat("2026-12-01T00:00:00+01:00")

    def _index(self, when):
        """Fictional meter: every day uses synth.HOURLY_L, hour by hour, evenly within the hour."""
        hours = (when - self.START).total_seconds() / 3600
        whole = int(hours)
        used = sum(synth.HOURLY_L) * (whole // 24) + sum(synth.HOURLY_L[:whole % 24])
        return self.BASE + used + synth.HOURLY_L[whole % 24] * (hours - whole)

    def _file(self, times, lag=0, variant=0):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        self.addCleanup(os.unlink, path)
        with os.fdopen(fd, "w") as f:
            for t in times:
                when = dt.datetime.fromisoformat(t)
                day = when.replace(hour=0, minute=0, second=0, microsecond=0)
                index = round(self._index(when))
                end = when - dt.timedelta(hours=lag)
                hourly = [round(self._index(end - dt.timedelta(hours=23 - k)) - self._index(end - dt.timedelta(hours=24 - k)))
                          for k in range(24)]
                app = synth.family_b_application(
                    variant=variant, index_l=index, hourly_l=hourly,
                    since_1d_l=index - round(self._index(day - dt.timedelta(days=1))),
                    since_2d_l=index - round(self._index(day - dt.timedelta(days=2))),
                    today_l=index - round(self._index(day)))
                raw = synth.homerider_raw(synth.homerider_payload(application=app))
                for path_, delay in (("direct", 0), ("relay", 4)):       # heard twice, like a real one
                    f.write(json.dumps({"t": (when + dt.timedelta(seconds=delay)).isoformat(), "path": path_,
                                        "hex": raw.hex(), "blocks": "v" * 15}) + "\n")
        return path

    def _sums(self, times, spread=False, **kw):
        rows, hourly = hastats.series_from_frames(self._file(times, **kw), spread=spread)
        self.assertTrue(hourly)
        return {t.isoformat(): v for t, v in rows}

    TIMES = [f"2026-12-{d:02d}T{h}:00:00+01:00" for d in (10, 11, 12) for h in ("08", "20")]

    def test_family_a_series_is_unchanged(self):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        self.addCleanup(os.unlink, path)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"t": "2026-11-27T08:55:00+01:00", "path": "lora",
                                "hex": synth.lora_payload(index_l=554447).hex()}) + "\n")
        rows, hourly = hastats.series_from_frames(path)
        self.assertFalse(hourly)
        self.assertEqual([v for _, v in rows], [554447])

    def _with_history(self, received, times=()):
        """frames.jsonl with a history frame received at that time, after the usual transmissions."""
        path = self._file(times, variant=4)
        when = dt.datetime.fromisoformat(received)
        day = when.replace(hour=0, minute=0, second=0, microsecond=0)
        midnights = [round(self._index(day - dt.timedelta(days=16 - k))) for k in range(17)]
        raw = synth.homerider_raw(synth.homerider_payload(history=synth.history_application(midnights)))
        with open(path, "a") as f:
            for path_, delay in (("direct", 0), ("relay", 4)):
                f.write(json.dumps({"t": (when + dt.timedelta(seconds=delay)).isoformat(), "path": path_,
                                    "hex": raw.hex(), "blocks": "v" * 13}) + "\n")
        rows, hourly = hastats.series_from_frames(path)
        self.assertTrue(hourly)
        return {t.isoformat(): v for t, v in rows}

    def test_history_frame_fills_the_16_days_before(self):
        got = self._with_history("2026-12-28T10:00:00+01:00", self.TIMES)
        for day in range(12, 29):                                # 17 midnights, back to the 12th
            m = dt.datetime.fromisoformat(f"2026-12-{day:02d}T00:00:00+01:00")
            self.assertEqual(got[m.isoformat()], round(self._index(m)), day)
        d20 = got["2026-12-21T00:00:00+01:00"] - got["2026-12-20T00:00:00+01:00"]
        self.assertEqual(d20, sum(synth.HOURLY_L))               # a day no transmission was received on

    def test_history_frame_alone_gives_a_series(self):
        got = self._with_history("2026-12-28T10:00:00+01:00")
        self.assertEqual(got["2026-12-12T00:00:00+01:00"], round(self._index(dt.datetime.fromisoformat("2026-12-12T00:00:00+01:00"))))
        self.assertEqual(got["2026-12-28T00:00:00+01:00"], round(self._index(dt.datetime.fromisoformat("2026-12-28T00:00:00+01:00"))))

    def test_each_transmission_is_counted_once(self):
        got = self._sums(self.TIMES, variant=4)
        self.assertEqual(got["2026-12-10T08:00:00+01:00"], round(self._index(dt.datetime.fromisoformat(self.TIMES[0]))))

    def test_midnights_put_each_day_on_its_own_day(self):
        got = self._sums(self.TIMES, variant=4)
        for day in ("09", "10", "11", "12"):                     # the midnights the frames refer to
            m = dt.datetime.fromisoformat(f"2026-12-{day}T00:00:00+01:00")
            self.assertEqual(got[m.isoformat()], round(self._index(m)), day)
        d10 = got["2026-12-11T00:00:00+01:00"] - got["2026-12-10T00:00:00+01:00"]
        self.assertEqual(d10, sum(synth.HOURLY_L))

    def test_without_a_profile_the_water_lands_where_the_index_was_read(self):
        got = self._sums(self.TIMES, variant=4)
        # nothing is known between midnight and the 08:00 transmission: no litre is invented before it
        self.assertEqual(got["2026-12-11T07:00:00+01:00"], got["2026-12-11T00:00:00+01:00"])
        self.assertGreater(got["2026-12-11T08:00:00+01:00"], got["2026-12-11T07:00:00+01:00"])

    def test_spread_draws_those_stretches_evenly(self):
        got = self._sums(self.TIMES, variant=4, spread=True)
        a, b = got["2026-12-11T00:00:00+01:00"], got["2026-12-11T08:00:00+01:00"]
        self.assertAlmostEqual(got["2026-12-11T04:00:00+01:00"], (a + b) / 2, places=3)

    def test_the_profile_gives_the_hours(self):
        for lag in (0, 1, 11):
            got = self._sums(self.TIMES, lag=lag)
            # 10 Dec 20:00 -> 11 Dec 20:00 lies between transmissions that a later profile covers
            for h in range(21, 44):
                end = dt.datetime.fromisoformat("2026-12-10T00:00:00+01:00") + dt.timedelta(hours=h)
                used = got[end.isoformat()] - got[(end - dt.timedelta(hours=1)).isoformat()]
                sent = synth.HOURLY_L[(h - 1) % 24]
                self.assertAlmostEqual(used, sent, delta=max(1.0, 0.05 * sent), msg=(lag, h))

    def test_the_profile_never_moves_the_readings(self):
        got = self._sums(self.TIMES, lag=11)
        for t in self.TIMES:                                     # the index sent is the index kept
            self.assertEqual(got[t], round(self._index(dt.datetime.fromisoformat(t))))

    def test_hours_that_are_not_on_the_clock_are_cut_at_the_clock(self):
        times = [t.replace(":00:00+", ":30:00+") for t in self.TIMES]
        got = self._sums(times, lag=0)
        m = dt.datetime.fromisoformat("2026-12-11T00:00:00+01:00")
        self.assertEqual(got[m.isoformat()], round(self._index(m)))          # the midnight the module gives
        # 18:00-19:00 on the 11th: half of two of the module's hours
        used = got["2026-12-11T19:00:00+01:00"] - got["2026-12-11T18:00:00+01:00"]
        self.assertAlmostEqual(used, synth.HOURLY_L[18], delta=0.2 * synth.HOURLY_L[18])

    def test_hourly_message(self):
        rows = [(dt.datetime.fromisoformat("2026-12-11T08:00:00+01:00"), 700100),
                (dt.datetime.fromisoformat("2026-12-11T09:00:00+01:00"), 700112.5)]
        stats = hastats.build_import_message("m", rows, hourly=True)["stats"]
        # a row holds the total at the end of its hour
        self.assertEqual(stats, [{"start": "2026-12-11T07:00:00+01:00", "state": 700100, "sum": 0},
                                 {"start": "2026-12-11T08:00:00+01:00", "state": 700112.5, "sum": 12.5}])


class WebSocketCall(unittest.TestCase):
    """Drive _ws_call against a tiny in-process Home Assistant WebSocket server."""

    def test_full_flow(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        got = {}

        def serve():
            conn, _ = srv.accept()
            with conn:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                got["token_header"] = b"Sec-WebSocket-Key" in req
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n"
                             b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                recv = lambda n: hastats._recv_exact(conn, n)
                conn.sendall(_server_frame(json.dumps({"type": "auth_required"})))
                _, auth = hastats.read_frame(recv)
                got["auth"] = json.loads(auth)
                conn.sendall(_server_frame(json.dumps({"type": "auth_ok"})))
                _, cmd = hastats.read_frame(recv)
                got["cmd"] = json.loads(cmd)
                conn.sendall(_server_frame(json.dumps({"id": got["cmd"]["id"], "type": "result", "success": True})))

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        try:
            d = dt.datetime.fromisoformat("2026-11-27T00:00:00+01:00")
            msg = hastats.build_import_message("123456789abc", [(d, 554447)])
            res = hastats._ws_call(f"http://127.0.0.1:{port}", "secret-token", msg, timeout=5)
        finally:
            th.join(timeout=5)
            srv.close()
        self.assertTrue(res["success"])
        self.assertTrue(got["token_header"])
        self.assertEqual(got["auth"], {"type": "auth", "access_token": "secret-token"})
        self.assertEqual(got["cmd"]["type"], "recorder/import_statistics")
        self.assertEqual(got["cmd"]["id"], 1)
        self.assertEqual(got["cmd"]["stats"][0]["sum"], 0)        # single reading: anchored to 0

    def test_auth_failure_raises(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            with conn:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
                recv = lambda n: hastats._recv_exact(conn, n)
                conn.sendall(_server_frame(json.dumps({"type": "auth_required"})))
                hastats.read_frame(recv)
                conn.sendall(_server_frame(json.dumps({"type": "auth_invalid", "message": "bad token"})))

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        try:
            with self.assertRaises(ConnectionError):
                hastats._ws_call(f"http://127.0.0.1:{port}", "nope",
                                 {"type": "recorder/import_statistics"}, timeout=5)
        finally:
            th.join(timeout=5)
            srv.close()


if __name__ == "__main__":
    unittest.main()
