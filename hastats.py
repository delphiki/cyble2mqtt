"""Push the meter index to Home Assistant long-term statistics, dated on the right day.

The Index sensor is a ``total_increasing`` published over MQTT: Home Assistant builds its
statistics from the moment the state is *recorded* (~20:55, when the LoRa frame arrives), so the
Energy dashboard puts the whole day's consumption in the 20:00 bar of the reading day. But the
reading itself carries the index **at midnight**, so we already know the real day.

This module writes the index straight into Home Assistant's statistics table, one row per day at
that midnight, through the WebSocket API (``recorder/import_statistics``). The Energy dashboard then
computes each day's consumption as the difference between two midnights and places it on the real
day. Rows are upserted by timestamp, so a daily live push and a one-off ``--backfill`` of the whole
history both work and can be repeated safely.

Usage (backfill the whole history from frames.jsonl):
    HA_URL=http://homeassistant.local:8123 HA_TOKEN=... METER="5322 ..." python3 hastats.py --backfill
    python3 hastats.py --backfill --dry-run        # print what would be sent, connect to nothing

No extra dependency: the tiny WebSocket client below uses the standard library only.
"""
import base64
import bisect
import datetime as dt
import json
import logging
import os
import socket
import ssl
import struct
import sys
from urllib.parse import urlsplit

import homerider
import lora

log = logging.getLogger("cyble2mqtt.hastats")


# --- what to send -----------------------------------------------------------------------------
def statistic_id(meter):
    """External-statistic id for a meter. The part before ':' is the source and must match it."""
    return f"cyble2mqtt:{meter}_water"


def _homerider_records(row):
    """What a logged Homerider frame holds, as far as its own blocks vouch for it: (daily, monthly)."""
    info = homerider.decode_from_copies([(homerider.payload(bytes.fromhex(row["hex"])), row.get("blocks") or "")])
    return (info["daily"], info["monthly"]) if info else (None, None)


def _fill_from_month(by_day, table):
    """Adds to by_day ({date: index_l}) the midnights of one month, from its table of daily consumptions.

    The table gives differences only: it needs a reading somewhere between the 1st of that month and
    the 1st of the next to hang on. Readings always win, and a table that disagrees with two of them
    is left out altogether rather than trusted.
    """
    year, month = (int(x) for x in table["month"].split("-"))
    first = dt.date(year, month, 1)
    before = [0]                                         # litres used in the month before each midnight
    for litres in table["daily_l"]:
        before.append(before[-1] + litres)
    days = [first + dt.timedelta(days=k) for k in range(len(before))]
    starts = {by_day[d] - used for d, used in zip(days, before) if d in by_day}
    if len(starts) != 1:
        if starts:
            log.warning("the monthly frame of %s disagrees with the readings: not used", table["month"])
        return
    start = starts.pop()
    for d, used in zip(days, before):
        by_day.setdefault(d, start + used)


def index_series_from_frames(path):
    """Reads frames.jsonl and returns [(midnight_datetime, index_l), ...], one row per day, sorted.

    A daily LoRa frame reports the index at the midnight of its own day, so a day heard twice
    (morning and evening) collapses to a single row (the later value wins). The Homerider frame
    carries the same record: it stands in on a day whose LoRa frame was missed. A monthly frame, LoRa
    or Homerider, then fills the days of the previous month that no reading covers.
    """
    by_day, from_homerider, months = {}, {}, {}
    try:
        f = open(path)
    except OSError as e:
        log.warning("cannot read %s: %s", path, e)
        return []
    with f:
        for line in f:
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(row["t"])
                if row.get("path") == "lora":
                    frame = bytes.fromhex(row["hex"])
                    rd, hr, monthly = lora.read_reading(frame), None, lora.read_monthly(frame)
                else:
                    rd, (hr, monthly) = None, _homerider_records(row)
                table = lora.month_table(monthly, when.date()) if monthly else None
            except (ValueError, KeyError, TypeError, IndexError, struct.error):
                continue
            if rd:
                by_day[when.date()] = rd["index_l"]     # same day heard twice: keep the later reading
            elif hr:
                from_homerider[when.date()] = hr["index_l"]
            elif table:
                months[table["month"]] = table
    for day, index_l in from_homerider.items():         # only where no LoRa reading exists
        by_day.setdefault(day, index_l)
    for month in sorted(months, reverse=True):           # latest first: a filled month anchors the one before
        _fill_from_month(by_day, months[month])
    # local midnight of each day (naive -> local zone, so a month that spans a clock change stays right)
    return [(dt.datetime.combine(d, dt.time()).astimezone(), v) for d, v in sorted(by_day.items())]


# --- modules that send no LoRa frame (family B) ------------------------------------------------
# Their record is not a reading at midnight: it holds the index when the module transmits, twice a
# day, what was used since the last midnights and, on one variant, 24 hourly volumes. So their
# statistics are hourly: every figure the frames give is a point (time, index), and the index at
# the end of each clock hour is read off the line through those points.

def family_b_transmissions(path):
    """Reads frames.jsonl and returns [(time, record), ...]: the family-B record of each transmission."""
    out = []
    try:
        f = open(path)
    except OSError:
        return out
    with f:
        for line in f:
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(row["t"]).astimezone()
                if row.get("path") == "lora":
                    continue
                info = homerider.decode_from_copies([(homerider.payload(bytes.fromhex(row["hex"])),
                                                      row.get("blocks") or "")])
            except (ValueError, KeyError, TypeError, IndexError, struct.error):
                continue
            rec = info and info["family_b"]
            # a transmission is logged twice (direct, then relayed a few seconds later)
            if rec and (not out or (when - out[-1][0]).total_seconds() > 60):
                out.append((when, rec))
    return out


def family_b_midnights(path):
    """Reads frames.jsonl and returns {midnight: index} from the history frames (see homerider.read_history).

    A later frame repeats the midnights of the one before; they agree, so the last one read is kept.
    """
    out = {}
    try:
        f = open(path)
    except OSError:
        return out
    with f:
        for line in f:
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(row["t"]).astimezone()
                if row.get("path") == "lora":
                    continue
                info = homerider.decode_from_copies([(homerider.payload(bytes.fromhex(row["hex"])),
                                                      row.get("blocks") or "")])
            except (ValueError, KeyError, TypeError, IndexError, struct.error):
                continue
            days = info and info["history"] and homerider.history_days(info["history"], when)
            for day, index_l in (days or {}).items():
                out[dt.datetime.combine(day, dt.time()).astimezone()] = index_l
    return out


def _family_b_points(transmissions, midnights=None):
    """Every (time in seconds, index) the records give, sorted: transmissions, midnights, profile hours.

    midnights: {midnight: index} from the history frames, exact like the midnights of the records.
    """
    live = [(when.timestamp(), rec["index_l"]) for when, rec in transmissions]
    extra, hours_of = {}, {}
    for midnight, index_l in (midnights or {}).items():
        extra[midnight.timestamp()] = index_l
    known = {"seen": [], "lag_h": None}
    for when, rec in transmissions:
        if "hourly_l" in rec:
            homerider.track_profile_lag(known, when.timestamp(), rec["index_l"], rec["hourly_l"])
        day = when.replace(hour=0, minute=0, second=0, microsecond=0)
        if when - day < dt.timedelta(minutes=15):        # the module's clock runs a few minutes late:
            continue                                     # its midnights may still be yesterday's
        back = [(1, "since_midnight_1d_l"), (2, "since_midnight_2d_l")] + [(0, "today_l")] * ("today_l" in rec)
        for days, key in back:
            midnight = dt.datetime.combine(when.date() - dt.timedelta(days=days), dt.time()).astimezone()
            extra[midnight.timestamp()] = rec["index_l"] - rec[key]
    # The lag of the profile is a constant of the module: once learnt, it dates the profiles sent
    # before it was known too. Two transmissions in a row are 12 of the hours of a later profile,
    # scaled so that they add up to what the index gained: the profile never moves a reading.
    lag = known["lag_h"]
    for k in range(len(transmissions) - 1 if lag is not None else 0):
        (ta, a), (tb, b) = ((w.timestamp(), r) for w, r in transmissions[k:k + 2])
        if not homerider.half_day(ta, tb):
            continue
        after = transmissions[k + 2] if k + 2 < len(transmissions) else None
        if after and homerider.half_day(tb, after[0].timestamp()) and "hourly_l" in after[1]:
            hours = after[1]["hourly_l"][lag:lag + 12]
        elif lag == 0 and "hourly_l" in b:
            hours = b["hourly_l"][12:]
        else:
            continue
        used, total = b["index_l"] - a["index_l"], sum(hours)
        if total <= 0 or abs(total - used) > max(2.0, 0.05 * used):
            continue
        done = 0.0
        for j, litres in enumerate(hours[:-1]):
            done += litres
            hours_of[ta + (j + 1) * (tb - ta) / 12] = a["index_l"] + used * done / total

    # The transmitted indexes are the reference. A midnight that would make the index go back or
    # pass the next transmitted one is left out; an hour of the profile, good to 2 %, gives way to
    # the exact figures around it.
    points = dict(live)
    for source, exact in ((extra, True), (hours_of, False)):
        times = sorted(points)
        values = [points[t] for t in times]
        for t, v in source.items():
            if t in points:
                continue
            k = bisect.bisect(times, t)
            lo = values[k - 1] if k else v
            hi = values[k] if k < len(values) else v
            if lo <= v <= hi:
                points[t] = v
            elif not exact and lo <= hi:
                points[t] = min(max(v, lo), hi)
    return sorted(points.items())


def family_b_series(transmissions, spread=False, midnights=None):
    """[(end of a clock hour, index), ...] from the family-B records of frames.jsonl.

    Between two points an hour apart or less (the hours of a profile) the index is read on the
    straight line. On a longer stretch nothing says when the water ran: it is all put where the
    stretch ends, or drawn evenly along it with spread=True (cosmetic, like HA_SPREAD on family A).
    """
    pts = _family_b_points(transmissions, midnights)
    rows, i = [], 0
    for hour in range(int(-(-pts[0][0] // 3600)), int(pts[-1][0] // 3600) + 1) if pts else ():
        t = hour * 3600
        while i + 2 < len(pts) and pts[i + 1][0] < t:
            i += 1
        (t1, v1), (t2, v2) = pts[i], pts[min(i + 1, len(pts) - 1)]
        if t >= t2:
            v = v2
        elif t > t1 and (spread or t2 - t1 <= 3900):
            v = v1 + (v2 - v1) * (t - t1) / (t2 - t1)
        else:
            v = v1
        rows.append((dt.datetime.fromtimestamp(t).astimezone(), v))
    return rows


def series_from_frames(path, spread=False):
    """The statistics rows of frames.jsonl and their kind: (rows, hourly).

    A module that sends the reading at midnight gives one row per day (index_series_from_frames);
    one that does not gives one row per hour (family_b_series).
    """
    rows = index_series_from_frames(path)
    if rows:
        return rows, False
    return family_b_series(family_b_transmissions(path), spread, family_b_midnights(path)), True


def build_import_message(meter, rows, unit="L", name="Water (cyble2mqtt)", statistic=None, spread=False,
                         hourly=False):
    """Builds the recorder/import_statistics command. rows: [(midnight_datetime, index_l), ...].

    The index is cumulative, so it is both the ``state`` and the running ``sum``; Home Assistant
    derives each period's consumption from the jump to the next row.

    Home Assistant treats a period's ``sum`` as the total at the **end** of that period, and shows
    the consumption of the period starting at T as sum(T) - sum(previous). Our reading is the index at
    **midnight** of its reception day D, i.e. the total at the *end of day D-1*. So a daily row is placed
    at the start of the previous day (D-1): the consumption of day D-1 then lands on day D-1, instead
    of a day late and bunched at midnight.

    With ``spread=True``, each day is filled with 24 hourly rows interpolating the cumulative index
    linearly between two consecutive daily readings, so a day's consumption is drawn evenly across its
    hours instead of as one block at 00:00. (We have no sub-daily resolution, so this is a cosmetic even
    split; the daily and monthly totals are identical.)

    With ``hourly=True`` the rows are already [(end of a clock hour, index), ...] (see
    family_b_series): each one is placed at the start of its hour, and ``spread`` does nothing here.
    """
    sid = statistic or statistic_id(meter)
    scale = 1e-3 if unit in ("m³", "m3") else 1         # the index is in litres

    def val(x):
        v = x * scale
        return round(v, 3) if isinstance(v, float) else v

    rows = sorted(rows)
    # The Energy dashboard reads only the jumps between consecutive sums, not the absolute value. If
    # the first sum were the meter index (~554000 L), the first bar would show that whole index as
    # "consumption". So the running sum is anchored to 0 at the first reading (sum = index - baseline);
    # the first point then adds nothing, while every later jump is unchanged. The state keeps the real
    # index, for the statistics graph.
    base = rows[0][1] if rows else 0

    def point(when, index):
        return {"start": when.isoformat(), "state": val(index), "sum": val(index - base)}

    def block(d, v):                                     # one daily point at the previous day's start
        return point(d - dt.timedelta(days=1), v)

    stats = []
    if hourly:
        stats = [point(t - dt.timedelta(hours=1), v) for t, v in rows]
    elif spread:
        for (ma, sa), (mb, sb) in zip(rows, rows[1:]):
            if mb - ma == dt.timedelta(days=1):         # fill day `ma` (00:00 ma -> 00:00 mb) hour by hour
                conso = sb - sa
                for h in range(24):
                    stats.append(point(ma + dt.timedelta(hours=h), sa + conso * (h + 1) / 24.0))
            else:                                        # a gap: fall back to one daily block
                stats.append(block(mb, sb))
        if not stats:                                    # fewer than two readings: keep a daily point
            stats = [block(d, v) for d, v in rows]
    else:
        stats = [block(d, v) for d, v in rows]

    return {
        "type": "recorder/import_statistics",
        "metadata": {
            "has_mean": False,
            "has_sum": True,
            "name": name,
            "source": sid.split(":")[0],
            "statistic_id": sid,
            "unit_of_measurement": unit,
        },
        "stats": stats,
    }


# --- minimal WebSocket client (stdlib only) ---------------------------------------------------
def _ws_url(base):
    base = base.rstrip("/")
    if base.startswith(("ws://", "wss://")):
        u = base
    elif base.startswith("https://"):
        u = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        u = "ws://" + base[len("http://"):]
    else:
        u = "ws://" + base
    if not u.endswith("websocket"):                     # leave /core/websocket (Supervisor proxy) as-is
        u += "/api/websocket"
    return u


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed by the server")
        buf += chunk
    return buf


def encode_frame(text):
    """Client text frame (always masked, as the protocol requires for client -> server)."""
    b = text.encode()
    n = len(b)
    hdr = bytearray([0x81])                              # FIN + opcode 1 (text)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr += struct.pack(">H", n)
    else:
        hdr.append(0x80 | 127)
        hdr += struct.pack(">Q", n)
    mask = os.urandom(4)
    hdr += mask
    return bytes(hdr) + bytes(c ^ mask[i % 4] for i, c in enumerate(b))


def read_frame(recv):
    """Reads one frame. recv(n) returns exactly n bytes. Returns (opcode, payload_bytes)."""
    b0, b1 = recv(2)
    opcode = b0 & 0x0F
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", recv(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", recv(8))[0]
    key = recv(4) if (b1 & 0x80) else b""
    payload = recv(n)
    if key:
        payload = bytes(c ^ key[i % 4] for i, c in enumerate(payload))
    return opcode, payload


def _ws_call(ha_url, token, command, timeout=15):
    """Opens a WebSocket, authenticates, sends one command, returns its result (raises on failure)."""
    u = urlsplit(_ws_url(ha_url))
    secure = u.scheme == "wss"
    port = u.port or (443 if secure else 80)
    sock = socket.create_connection((u.hostname, port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        sock.sendall(req.encode())
        # Read the HTTP response without swallowing the first WebSocket frame that may follow it
        # in the same TCP segment: keep whatever comes after the blank line in a buffer.
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake failed (connection closed)")
            buf += chunk
        head, _, rest = bytes(buf).partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("WebSocket upgrade refused: " + head.split(b"\r\n", 1)[0].decode(errors="replace"))

        pending = bytearray(rest)

        def recv(n):
            while len(pending) < n:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket closed by the server")
                pending.extend(chunk)
            out = bytes(pending[:n])
            del pending[:n]
            return out

        send = lambda obj: sock.sendall(encode_frame(json.dumps(obj)))

        def recv_json():
            while True:
                opcode, data = read_frame(recv)
                if opcode == 0x8:
                    raise ConnectionError("WebSocket closed by the server")
                if opcode in (0x0, 0x1, 0x2):
                    return json.loads(data)
                # ping/pong and other control frames: ignore

        msg = recv_json()
        if msg.get("type") != "auth_required":
            raise ConnectionError(f"unexpected first message: {msg}")
        send({"type": "auth", "access_token": token})
        msg = recv_json()
        if msg.get("type") != "auth_ok":
            raise ConnectionError(f"authentication rejected: {msg.get('message') or msg}")
        send(dict(command, id=1))
        while True:
            msg = recv_json()
            if msg.get("type") == "result" and msg.get("id") == 1:
                if not msg.get("success"):
                    raise ConnectionError(f"import_statistics failed: {msg.get('error')}")
                return msg
    finally:
        try:
            sock.close()
        except OSError:
            pass


# --- the thing the rest of the program uses ---------------------------------------------------
class HAStats:
    """Pushes the index to Home Assistant statistics. Built only when HA_URL and HA_TOKEN are set."""

    def __init__(self, c):
        self.url = c["ha_url"]
        self.token = c["ha_token"]
        self.meter = c["meter"]
        self.unit = c.get("ha_unit") or "L"
        self.sid = c.get("ha_statistic") or statistic_id(self.meter)
        self.spread = bool(c.get("ha_spread"))

    def push_rows(self, rows, timeout=15, hourly=False):
        if not rows:
            return
        msg = build_import_message(self.meter, rows, self.unit, statistic=self.sid, spread=self.spread,
                                   hourly=hourly)
        _ws_call(self.url, self.token, msg, timeout=timeout)

    def push_frames(self, frames_path, timeout=15):
        """Send everything frames.jsonl holds: the sum is anchored on the first row, so every push
        must carry the whole series to share that baseline. Returns the rows pushed."""
        rows, hourly = series_from_frames(frames_path, self.spread)
        self.push_rows(rows, timeout=timeout, hourly=hourly)
        return rows

    def clear(self, timeout=15):
        """Delete the statistic on Home Assistant (used before a clean re-import)."""
        _ws_call(self.url, self.token,
                 {"type": "recorder/clear_statistics", "statistic_ids": [self.sid]}, timeout=timeout)

    def backfill(self, frames_path, timeout=30):
        """Replay every reading in frames.jsonl into statistics. Returns the rows pushed."""
        return self.push_frames(frames_path, timeout=timeout)


def _main():
    import argparse

    import cyble2mqtt                                    # imported here to avoid a circular import

    logging.basicConfig(level="INFO", format=cyble2mqtt.LOG_FORMAT)
    ap = argparse.ArgumentParser(description="Push the meter index to Home Assistant statistics on the right day.")
    ap.add_argument("--backfill", action="store_true",
                    help="replay every reading in frames.jsonl (the default action)")
    ap.add_argument("--reset", action="store_true",
                    help="clear the statistic on Home Assistant first, then re-import from scratch")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent; connect to nothing")
    ap.add_argument("--spread", dest="spread", action="store_true", default=None,
                    help="spread each day's consumption over its 24 hours (overrides HA_SPREAD)")
    ap.add_argument("--no-spread", dest="spread", action="store_false",
                    help="one daily point per day (overrides HA_SPREAD)")
    ap.add_argument("--data", help="data directory (default: $DATA_DIR or /data)")
    args = ap.parse_args()

    c = cyble2mqtt.config()
    logging.getLogger().setLevel(c["log_level"])
    frames = os.path.join(args.data or c["data"], "frames.jsonl")
    spread = c.get("ha_spread") if args.spread is None else args.spread
    rows, hourly = series_from_frames(frames, spread)
    if not rows:
        sys.exit(f"no readings found in {frames}")
    log.info("%d %s rows, %s to %s", len(rows), "hourly" if hourly else "daily", rows[0][0].date(), rows[-1][0].date())

    sid = c.get("ha_statistic") or statistic_id(c["meter"])
    msg = build_import_message(c["meter"], rows, c.get("ha_unit") or "L", statistic=sid, spread=spread,
                               hourly=hourly)
    if args.dry_run:
        print(json.dumps(msg, indent=2))
        return
    if not (c["ha_url"] and c["ha_token"]):
        sys.exit("HA_URL and HA_TOKEN must be set (a Home Assistant long-lived access token)")
    if args.reset:
        _ws_call(c["ha_url"], c["ha_token"],
                 {"type": "recorder/clear_statistics", "statistic_ids": [sid]}, timeout=30)
        log.info("cleared statistic %s", sid)
    _ws_call(c["ha_url"], c["ha_token"], msg, timeout=30)
    log.info("pushed %d rows to statistic %s", len(msg["stats"]), sid)


if __name__ == "__main__":
    _main()
