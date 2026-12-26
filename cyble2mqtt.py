#!/usr/bin/env python3
"""cyble2mqtt: listens to an Itron Cyble G3-ITR module (Homerider, 868 MHz) with an RTL-SDR dongle
and publishes its transmissions to MQTT, with Home Assistant discovery.

Only frames from the configured module are published and stored: other meters are ignored.
Configured with environment variables (see README.md), or /data/options.json as a Home Assistant app.
"""
import collections
import concurrent.futures
import datetime as dt
import json
import logging
import multiprocessing
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request

import numpy as np

import hastats
import homerider
import lora

VERSION = "0.16.1"
NFFT, SEGS = 1024, 32
BLOCK = NFFT * SEGS                     # samples per block (≈ 14 ms at 2.4 MS/s)
RTL_SDR_LINES = 8                       # last lines of rtl_sdr kept to explain why it stopped
WIN = np.hanning(NFFT).astype(np.float32)
LEARN_BLOCKS = 64
OPTIONS = "/data/options.json"          # written by the Supervisor when run as a Home Assistant app
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
log = logging.getLogger("cyble2mqtt")


def _read_as(attempts):
    """What each chip rate read in a burst that is no Homerider frame, for the log."""
    return "; ".join(f"{chips_s} chips/s: " + ("no synchronisation" if by is None else f"{len(by)} bytes {by.hex()}")
                     for chips_s, by in attempts) or "not demodulated"


# --- configuration ----------------------------------------------------------------------------
def config():
    opts = {}
    if os.path.exists(OPTIONS):                     # Home Assistant app
        try:
            with open(OPTIONS) as f:
                opts = {k.upper(): v for k, v in json.load(f).items()}
        except (OSError, ValueError):
            pass

    def get(k, d=""):
        v = opts.get(k, os.environ.get(k, d))
        return d if v in (None, "") else v

    addr = "".join(c for c in str(get("METER")).lower() if c in "0123456789abcdef")
    if len(addr) == 16 and addr.startswith("5322"):  # full label: manufacturer code + address
        addr = addr[4:]
    if len(addr) != 12:
        sys.exit("METER: module address expected (12 hex digits, e.g. 1234 5678 9ABC, printed on the label)")
    level = str(get("LOG_LEVEL", "INFO")).upper()
    if not isinstance(logging.getLevelName(level), int):
        log.warning("LOG_LEVEL: %s is not a level (DEBUG, INFO, WARNING, ERROR), INFO is used", level)
        level = "INFO"
    c = {
        "meter": addr, "log_level": level,
        "mqtt_host": get("MQTT_HOST"), "mqtt_port": int(get("MQTT_PORT", 1883)),
        "mqtt_user": get("MQTT_USER"), "mqtt_password": get("MQTT_PASSWORD"),
        "prefix": get("MQTT_PREFIX", "cyble2mqtt"), "discovery": get("DISCOVERY_PREFIX", "homeassistant"),
        "freq": float(get("RTL_FREQ", 868.0e6)), "rate": float(get("RTL_RATE", 2.4e6)),
        "gain": float(get("RTL_GAIN", 32.8)), "ppm": int(get("RTL_PPM", 0)), "device": str(get("RTL_DEVICE", "0")),
        "threshold": float(get("THRESHOLD_DB", 6.0)),
        "data": get("DATA_DIR", "/data"), "save_iq": str(get("SAVE_IQ", "0")).lower() in ("1", "true", "yes"),
        # Every burst handed to the decoders, decoded or not, in /data/iq-all/: the oldest go past the limit.
        "save_all_iq": str(get("SAVE_ALL_IQ", "0")).lower() in ("1", "true", "yes"),
        "save_all_iq_max_mb": float(get("SAVE_ALL_IQ_MAX_MB", 500)),
        "silence_h": float(get("SILENCE_MAX_H", 13)),
        "input": get("INPUT"), "input_start": get("INPUT_START"),
        "workers": int(get("DECODE_WORKERS", 1)),
        # Optional: push the index to Home Assistant statistics, dated on the real day (see hastats.py).
        "ha_url": get("HA_URL"), "ha_token": get("HA_TOKEN"),
        "ha_unit": get("HA_UNIT", "L"), "ha_statistic": get("HA_STATISTIC"),
        "ha_spread": str(get("HA_SPREAD", "0")).lower() in ("1", "true", "yes"),
    }
    if not c["mqtt_host"] and os.environ.get("SUPERVISOR_TOKEN"):   # app: broker credentials provided
        try:
            req = urllib.request.Request("http://supervisor/services/mqtt",
                                         headers={"Authorization": "Bearer " + os.environ["SUPERVISOR_TOKEN"]})
            m = json.load(urllib.request.urlopen(req, timeout=10))["data"]
            c.update(mqtt_host=m["host"], mqtt_port=int(m["port"]), mqtt_user=m.get("username", ""),
                     mqtt_password=m.get("password", ""))
        except Exception as e:                       # noqa: BLE001
            log.warning("no MQTT broker from the supervisor: %s", e)
    # As an app, reach Home Assistant through the Supervisor proxy: no URL or token to set by hand
    # (needs homeassistant_api: true). Opt out with the ha_stats option.
    if not c["ha_url"] and os.environ.get("SUPERVISOR_TOKEN") \
            and str(get("HA_STATS", "1")).lower() not in ("0", "false", "no"):
        c["ha_url"] = "ws://supervisor/core/websocket"
        c["ha_token"] = c["ha_token"] or os.environ["SUPERVISOR_TOKEN"]
    return c


# --- MQTT -------------------------------------------------------------------------------------
def _celsius(tenths):
    """Degrees from the record's tenths; None when the module had no measurement (see lora.read_record)."""
    return None if tenths is None else round(tenths / 10, 1)


class Output:
    """Publishes to MQTT (or to the log when no broker is configured)."""

    def __init__(self, c):
        self.c, self.base = c, f"{c['prefix']}/{c['meter']}"
        self.client = None
        self.module = None                           # the make of the module, once a record tells it
        if not c["mqtt_host"]:
            log.warning("MQTT_HOST is empty: messages are only written to the log")
            return
        import paho.mqtt.client as mqtt
        cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"cyble2mqtt-{c['meter']}")
        if c["mqtt_user"]:
            cl.username_pw_set(c["mqtt_user"], c["mqtt_password"])
        cl.will_set(f"{self.base}/availability", "offline", retain=True)
        cl.on_connect = lambda *a: self._connected()
        cl.reconnect_delay_set(1, 60)
        cl.connect_async(c["mqtt_host"], c["mqtt_port"], keepalive=60)
        cl.loop_start()
        self.client = cl

    def pub(self, topic, payload, retain=True):
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False)
        if self.client:
            self.client.publish(topic, payload, qos=1, retain=retain)
        log.info("MQTT %s %s", topic, payload if len(payload) < 300 else payload[:300] + "…")

    def _connected(self):
        log.info("connected to broker %s:%s", self.c["mqtt_host"], self.c["mqtt_port"])
        self.announce()
        self.pub(f"{self.base}/availability", "online")

    def set_module(self, module):
        """Names the device after the make a record gave away, and announces the entities again so
        that Home Assistant takes the new name."""
        if module != self.module:
            self.module = module
            self.announce()

    def _device(self):
        a = self.c["meter"]
        maker, model = MODULES.get(self.module, MODULES[None])
        return {"identifiers": [f"cyble_{a}"], "name": "Water meter",
                "manufacturer": maker, "model": model,
                "serial_number": _address(a), "sw_version": f"cyble2mqtt {VERSION}"}

    def _entity(self, comp, obj, conf):
        a = self.c["meter"]
        conf = {"unique_id": f"cyble_{a}_{obj}", "object_id": f"water_meter_{obj}", "device": self._device(),
                "availability_topic": f"{self.base}/availability",
                "origin": {"name": "cyble2mqtt", "sw_version": VERSION}, **conf}
        self.pub(f"{self.c['discovery']}/{comp}/cyble_{a}/{obj}/config", conf)

    def announce(self):
        st = f"{self.base}/state"
        self._entity("sensor", "last_transmission", {"name": "Last transmission", "state_topic": st,
                     "value_template": "{{ value_json.last_transmission }}", "device_class": "timestamp"})
        self._entity("sensor", "signal", {"name": "Signal", "state_topic": st, "unit_of_measurement": "dB",
                     "value_template": "{{ value_json.signal }}", "state_class": "measurement",
                     "entity_category": "diagnostic", "icon": "mdi:signal"})
        self._entity("sensor", "transmission_counter", {"name": "Transmission counter", "state_topic": st,
                     "value_template": "{{ value_json.transmission_counter }}", "entity_category": "diagnostic",
                     "icon": "mdi:counter"})
        self._entity("sensor", "radio_path", {"name": "Radio path", "state_topic": st,
                     "value_template": "{{ value_json.radio_path }}", "entity_category": "diagnostic",
                     "icon": "mdi:access-point-network"})
        self._entity("sensor", "frame_type", {"name": "Frame type", "state_topic": st,
                     "value_template": "{{ value_json.frame_type }}", "entity_category": "diagnostic",
                     "json_attributes_topic": f"{self.base}/frame", "icon": "mdi:file-code-outline"})
        self._entity("sensor", "meter_mode", {"name": "Meter mode", "state_topic": st,
                     "value_template": "{{ value_json.meter_mode }}", "entity_category": "diagnostic",
                     "json_attributes_topic": st,
                     "json_attributes_template": "{{ {'family': value_json.family, 'has_lora': value_json.has_lora} | tojson }}",
                     "icon": "mdi:radio-tower"})
        self._entity("binary_sensor", "silent", {"name": "Module silent", "state_topic": f"{self.base}/silent",
                     "device_class": "problem", "payload_on": "ON", "payload_off": "OFF"})
        rd = f"{self.base}/reading"                  # family A: reading at midnight; family B: at the transmission
        self._entity("sensor", "index", {"name": "Index", "state_topic": rd,
                     "value_template": "{{ value_json.index_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "state_class": "total_increasing", "icon": "mdi:water"})
        self._entity("sensor", "yesterday", {"name": "Consumption yesterday", "state_topic": rd,
                     "value_template": "{{ value_json.yesterday_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "icon": "mdi:water-outline"})
        self._entity("sensor", "index_time", {"name": "Index date", "state_topic": rd,
                     "value_template": "{{ value_json.index_time }}", "device_class": "timestamp",
                     "entity_category": "diagnostic"})
        # Once hypotheses, since confirmed: the LoRa and Homerider frames carry the same record.
        # "Night flow" was a wrong guess: the field is the two-day consumption (index[J]-index[J-2]).
        # The object ids keep the historical "guess_" prefix so the Home Assistant entities and
        # their history survive the rename.
        self._entity("sensor", "guess_temperature", {"name": "Temperature", "state_topic": rd,
                     "value_template": "{{ value_json.temperature_c }}", "unit_of_measurement": "°C",
                     "device_class": "temperature", "entity_category": "diagnostic", "icon": "mdi:thermometer-water"})
        self._entity("sensor", "guess_flow", {"name": "Consumption (last 2 days)", "state_topic": rd,
                     "value_template": "{{ value_json.consumption_2d_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "entity_category": "diagnostic", "icon": "mdi:water"})
        self._entity("sensor", "consumption_16d", {"name": "Consumption (last 16 days)", "state_topic": rd,
                     "value_template": "{{ value_json.consumption_16d_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "entity_category": "diagnostic", "icon": "mdi:water"})
        # "Daily event time" was a wrong guess too: those bytes are the 16-day consumption above. An
        # empty retained config removes the entity it had created in Home Assistant.
        self.pub(f"{self.c['discovery']}/sensor/cyble_{self.c['meter']}/guess_night_time/config", "")
        # The monthly frame: each day of the previous month (see lora.read_monthly_record).
        mo = f"{self.base}/monthly"
        self._entity("sensor", "last_month", {"name": "Consumption last month", "state_topic": mo,
                     "value_template": "{{ value_json.total_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "json_attributes_topic": mo, "icon": "mdi:calendar-month"})
        # Decoded straight from the Homerider frame (see homerider.application):
        # the reading source on a family-B meter, and a live cross-check of the index against LoRa on family A.
        hm = f"{self.base}/homerider"
        self._entity("sensor", "hr_index", {"name": "Index (Homerider)", "state_topic": hm,
                     "value_template": "{{ value_json.index_l }}", "unit_of_measurement": "L",
                     "device_class": "water", "state_class": "total_increasing", "entity_category": "diagnostic",
                     "enabled_by_default": False, "icon": "mdi:water-check"})

    def close(self):
        if self.client:
            self.pub(f"{self.base}/availability", "offline")
            time.sleep(0.5)
            self.client.loop_stop()
            self.client.disconnect()


# --- radio source -----------------------------------------------------------------------------
def _address(a):
    """Module address the way it is printed on the label and written in METER: 1234 5678 9ABC."""
    return " ".join([a[0:4], a[4:8], a[8:12]]).upper()


# What Home Assistant shows as the device. Nothing in the header tells the make of a module: it is an
# Itron Cyble until a record of a type only another make sends has been read.
MODULES = {None: ("Itron", "Cyble G3-ITR (Homerider)"), "diehl": ("Diehl Metering", "HRL-c-G3 (Homerider)")}

KNOWN_UNREAD = {f"{lora.CONFIGURATION:X}"}   # record types seen and left unread on purpose: no warning


def _sender(raw, blocks):
    """The module a decoded burst comes from, for the log: its address, or 'unreadable header'.

    The address is trusted only if the header blocks are sound (valid or repaired), so a frame cut
    short still names its module while a damaged one names none."""
    head = blocks[:homerider.SHARED_BLOCK]
    h = homerider.read_header(raw) if len(head) == homerider.SHARED_BLOCK and set(head) <= set("vr") else None
    return _address(h["meter"]) if h else "unreadable header"


def reader(c, q, stop):
    """Reads IQ blocks (dongle or file) in a separate thread, so no samples are lost while decoding.
    Each block is timestamped (wall clock, or reconstructed for a file)."""
    nb = BLOCK * 2
    proc = None
    if c["input"]:
        src = sys.stdin.buffer if c["input"] == "-" else open(c["input"], "rb")
        t0 = dt.datetime.fromisoformat(c["input_start"]).timestamp() if c["input_start"] else time.time()
    else:
        if not shutil.which("rtl_sdr"):
            sys.exit("rtl_sdr not found")
        cmd = ["rtl_sdr", "-d", c["device"], "-f", str(int(c["freq"])), "-s", str(int(c["rate"])), "-g", str(c["gain"])]
        if c["ppm"]:
            cmd += ["-p", str(c["ppm"])]
        proc = subprocess.Popen(cmd + ["-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        src = proc.stdout
        said = collections.deque(maxlen=RTL_SDR_LINES)      # what rtl_sdr last wrote, to explain why it stopped
        talk = threading.Thread(target=lambda: said.extend(proc.stderr), daemon=True)
        talk.start()
    n = dropped = 0
    try:
        while not stop.is_set():
            data = src.read(nb)
            if len(data) < nb:
                break
            ts = t0 + n * BLOCK / c["rate"] if c["input"] else time.time()
            n += 1
            item = (ts, np.frombuffer(data, dtype=np.uint8))
            if c["input"]:
                q.put(item)                          # replay: never drop, just wait
                continue
            try:
                q.put_nowait(item)                   # live: keep reading the dongle, whatever happens
            except queue.Full:
                dropped += 1
                if dropped % 100 == 1:
                    log.warning("CPU too slow: %d blocks of samples dropped so far (frames may be lost)", dropped)
    finally:
        if proc and not stop.is_set():
            _why_rtl_sdr_stopped(proc, talk, said)
        q.put(None)
        if proc:
            proc.terminate()
            talk.join(timeout=5)
            proc.stdout.close()
            proc.stderr.close()


def _why_rtl_sdr_stopped(proc, talk, said):
    """rtl_sdr ended on its own: logs its exit code and its last words (dongle unplugged, taken by another
    program, not found...), which is the only place the cause is given."""
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        code = None
    talk.join(timeout=5)
    lines = [line.decode(errors="replace").strip() for line in said]
    log.error("rtl_sdr stopped (exit code %s)%s", code,
              ": " + " | ".join(line for line in lines if line) if any(lines) else ", without a message")


# --- burst detection --------------------------------------------------------------------------
def psd(raw):
    x = raw.astype(np.float32) - 127.5
    iq = (x[0::2] + 1j * x[1::2]).reshape(SEGS, NFFT) * WIN
    return np.fft.fftshift(np.abs(np.fft.fft(iq, axis=1)) ** 2, axes=1).mean(axis=0)


def smooth(v, n):
    return np.convolve(v, np.ones(n, dtype=v.dtype) / n, mode="same")


def detector(c, q_blocks, q_bursts):
    """Splits the stream into bursts (same logic as capture_868.py) and passes on Homerider candidates."""
    block_s = BLOCK / c["rate"]
    bin_hz = c["rate"] / NFFT
    freqs = c["freq"] + (np.arange(NFFT) - NFFT // 2) * bin_hz
    dc = slice(NFFT // 2 - 3, NFFT // 2 + 4)
    floor, learn, pre, b, idx = None, [], None, None, 0
    while True:
        item = q_blocks.get()
        if item is None:
            break
        ts, raw = item
        idx += 1
        p = psd(raw)
        if floor is None:
            learn.append(p)
            if len(learn) == LEARN_BLOCKS:
                floor, learn = np.median(learn, axis=0), []
            continue
        ratio = p / floor
        ratio[dc] = 1
        trig = (10 * np.log10(smooth(ratio, 16)).max() > c["threshold"]
                or 10 * np.log10(ratio.max()) > c["threshold"] + 6)
        if b is None:
            if trig:
                b = {"t0": pre[0] if pre else ts, "i0": idx - (1 if pre else 0), "blocks": [pre[1]] if pre else [],
                     "hot": 0, "quiet": 0, "acc": np.zeros(NFFT)}
                pre = None
            else:
                floor = 0.99 * floor + 0.01 * p
                pre = (ts, raw)
        if b is not None:
            b["blocks"].append(raw)
            if trig:
                b["hot"] += 1
                b["quiet"] = 0
                b["acc"] += p
            else:
                b["quiet"] += 1
            too_long = len(b["blocks"]) * block_s > 10
            if b["quiet"] > 2 or too_long:
                if b["hot"]:
                    ex = 10 * np.log10(smooth(b["acc"] / b["hot"], 4) / smooth(floor, 4))
                    ex[dc] = 0
                    k = int(np.argmax(ex))
                    lim = max(3.0, ex[k] - 10)
                    lo = hi = k
                    while lo > 0 and ex[lo - 1] > lim:
                        lo -= 1
                    while hi < NFFT - 1 and ex[hi + 1] > lim:
                        hi += 1
                    centre = (freqs[lo] + freqs[hi]) / 2
                    duration = b["hot"] * block_s
                    log.debug("burst %.4f MHz, %.3f s, +%.1f dB", centre / 1e6, duration, ex[k])
                    homerider_like = 868.0e6 < centre < 868.7e6 and 0.2 <= duration <= 3.5
                    lora_like = 3.0 <= duration <= 3.6       # LoRa SF12 frame, whatever the centre found
                    if homerider_like or lora_like:
                        burst = {"t0": b["t0"], "i0": b["i0"], "n": len(b["blocks"]), "centre": centre,
                                      "level": round(float(ex[k]), 1), "duration": duration,
                                      "homerider": homerider_like, "lora": lora_like,
                                      "iq": np.concatenate(b["blocks"])}
                        try:
                            q_bursts.put(burst, block=bool(c["input"]))
                        except queue.Full:
                            log.warning("decoding too slow: burst at %.4f MHz dropped (%d waiting)",
                                        centre / 1e6, q_bursts.qsize())
                b = None
                if too_long:
                    floor = None
    q_bursts.put(None)


# --- decoding and transmissions ---------------------------------------------------------------
class Decoder:
    def __init__(self, c, output, pool=None):
        self.c, self.out, self.pool = c, output, pool
        os.makedirs(c["data"], exist_ok=True)
        self.p_state = os.path.join(c["data"], "state.json")
        try:
            self.state = json.load(open(self.p_state))
        except (OSError, ValueError):
            self.state = {}
        if self.state.get("module"):
            self.out.set_module(self.state["module"])
        self.hastats = hastats.HAStats(c) if c.get("ha_url") and c.get("ha_token") else None
        self.stat_thread = None      # last statistics push (see _push_stat_soon)
        self.pending = None          # undecoded burst, maybe the first half of a split frame
        self.transmission = None     # current transmission (direct frame + relayed copy, ~4 s apart)
        self.start = None
        self.silent = None
        self.t_burst = (dt.datetime.fromisoformat(c["input_start"]).timestamp()
                        if c["input"] and c["input_start"] else time.time())

    def now(self):
        # replayed file: time is that of the last processed burst (the detector reads much faster)
        return self.t_burst if self.c["input"] else time.time()

    def burst(self, s):
        self.t_burst = s["t0"]
        if self.c.get("save_all_iq"):
            self._keep_iq(s)
        if s.get("lora") and self._lora(s):
            return
        if not s.get("homerider", True):
            return
        res = self._decode(s["iq"], s["centre"])
        # Each decoded burst names its module, so that a filtered log still tells a mistyped METER
        # from a module out of range.
        if log.isEnabledFor(logging.DEBUG):
            # The bytes too: those of a frame to report it, those of a refused burst to tell what it is.
            log.debug("%sdecoding %.4f MHz: %s", "" if res is None else f"[{_sender(res[0], res[3])}] ",
                      s["centre"] / 1e6, f"nothing ({_read_as(self._demodulated(s['iq'], s['centre']))})"
                      if res is None else f"{len(res[0])} bytes, complete={res[2]}: {res[0].hex()}")
        if res is None or not res[2]:
            a = self.pending
            if a and abs(a["centre"] - s["centre"]) < 20e3 and 0 <= s["i0"] - (a["i0"] + a["n"]) <= int(1.0 * self.c["rate"] / BLOCK):
                gap = (s["i0"] - (a["i0"] + a["n"])) * BLOCK * 2
                iq = np.concatenate([a["iq"], np.full(gap, 127, np.uint8), s["iq"]])
                r2 = self._decode(iq, a["centre"])
                if r2 and r2[2]:
                    log.debug("frame rebuilt from two bursts")
                    s = {**a, "iq": iq, "level": max(a["level"], s["level"])}
                    res = r2
            if res is None or not res[2]:
                self.pending = s
                return
        self.pending = None
        raw, _, _, blocks = res
        h = homerider.read_header(raw)
        if not h or h["meter"] != self.c["meter"]:
            if h:                                    # tells a wrong METER setting from a module out of range
                log.debug("frame from another module (%s, %s, %.1f dB): ignored", _address(h["meter"]),
                          "relayed" if h["relayed"] else "direct", s["level"])
            else:                                    # bit errors, or a header laid out in a way never seen:
                log.debug("[unreadable header] whole frame that names no module (%.1f dB, blocks %s): "
                          "ignored. Its bytes, to report it: %s", s["level"], blocks, raw.hex())
            return
        self._frame(s, raw, h, blocks)

    def _lora(self, s):
        """LoRa frame of the module: meter reading at midnight and consumption of the previous day."""
        try:
            res = self._run(lora.decode, s["iq"], self.c["freq"], self.c["rate"])
        except Exception:                            # noqa: BLE001
            log.exception("LoRa decoding failed")
            return False
        if not res:
            return False
        payload, crc_ok, channel = res
        rd = lora.read_reading(payload) if crc_ok else None
        month = lora.read_monthly(payload) if crc_ok and not rd else None
        log.debug("LoRa frame on %.1f MHz: crc %s, %s", channel / 1e6, crc_ok,
                  "reading" if rd else "monthly" if month else "other")
        if month and month["meter"] == self.c["meter"]:
            # logged like a reading: the statistics are rebuilt from frames.jsonl
            when = dt.datetime.fromtimestamp(s["t0"]).astimezone()
            with open(os.path.join(self.c["data"], "frames.jsonl"), "a") as f:
                f.write(json.dumps({"t": when.isoformat(timespec="milliseconds"), "path": "lora",
                                    "channel_mhz": round(channel / 1e6, 1),
                                    "level": s["level"], "hex": payload.hex()}) + "\n")
            self._monthly(month, s["t0"])
        if not rd:
            return payload is not None and crc_ok       # a valid LoRa frame of another kind: nothing else to try
        if rd["meter"] != self.c["meter"]:
            return True                              # another meter: ignored
        when = dt.datetime.fromtimestamp(s["t0"]).astimezone()
        midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
        reading = {"index_l": rd["index_l"], "index_time": midnight.isoformat(timespec="seconds"),
                   "yesterday_l": rd["yesterday_l"], "received": when.isoformat(timespec="seconds"),
                   "counter": rd["counter"], "level": s["level"], "channel_mhz": round(channel / 1e6, 1),
                   "consumption_2d_l": rd["consumption_2d_l"],
                   "consumption_16d_l": rd["consumption_16d_l"],
                   "temperature_c": _celsius(rd["temperature_dc"]),
                   # the same measurement as it was 2, 3 and 4 days ago
                   "temperature_history_c": [round(t / 10, 1) for t in rd["temperature_history_dc"]]}
        log.info("LoRa reading from the meter: %s L at %s, %s L the day before",
                 rd["index_l"], reading["index_time"], rd["yesterday_l"])
        with open(os.path.join(self.c["data"], "frames.jsonl"), "a") as f:
            f.write(json.dumps({"t": when.isoformat(timespec="milliseconds"), "path": "lora",
                                "channel_mhz": round(channel / 1e6, 1),
                                "level": s["level"], "hex": payload.hex()}) + "\n")
        if self.c["save_iq"]:
            d = os.path.join(self.c["data"], "iq")
            os.makedirs(d, exist_ok=True)
            s["iq"].tofile(os.path.join(d, f"{when:%Y%m%d-%H%M%S}_lora_{self.c['rate'] / 1e3:g}k.cu8"))
        old = self.state.get("reading")
        if old and rd["index_l"] < old["index_l"]:
            log.warning("reading went down (%s -> %s L): published anyway", old["index_l"], rd["index_l"])
        self.state["reading"] = reading                  # the LoRa one: tells a LoRa module apart
        self.state["last"] = max(self.state.get("last") or 0, s["t0"])
        self._publish_reading(reading)
        self._push_stat_soon()
        return True

    def _publish_reading(self, reading):
        """What feeds the Index and Consumption sensors, whichever frame it came from. Kept so that a
        restart republishes this one and not an older reading (an index going back reads as a reset)."""
        self.out.pub(f"{self.out.base}/reading", reading)
        self.state["reading_published"] = reading
        self._save()

    def _push_stat_soon(self):
        """Push the series to Home Assistant, off the decode loop: a slow server must not stall capture."""
        if self.hastats:
            self.stat_thread = threading.Thread(target=self._push_stat, daemon=True)
            self.stat_thread.start()

    def _push_stat(self):
        # Re-push the whole series from frames.jsonl (which already holds the new reading): the sum is
        # anchored on the first reading, so every push must share that baseline to stay consistent.
        try:
            self.hastats.push_frames(os.path.join(self.c["data"], "frames.jsonl"))
            log.info("pushed the index to Home Assistant statistics (%s)", self.hastats.sid)
        except Exception as e:                           # noqa: BLE001
            log.warning("Home Assistant statistics push failed: %s", e)

    def _run(self, fn, *args):
        """Heavy decoding runs in a separate process: the burst detector keeps a CPU core and the
        interpreter lock for itself, so the dongle is read in time even on a small machine."""
        if not self.pool:
            return fn(*args)
        try:
            return self.pool.submit(fn, *args).result()
        except concurrent.futures.process.BrokenProcessPool:
            log.error("decoding process died, restarting it")
            self.pool = new_pool(self.c["workers"])
            return self.pool.submit(fn, *args).result()

    def _save(self):
        try:
            json.dump(self.state, open(self.p_state, "w"))
        except OSError:
            log.warning("cannot write %s", self.p_state)

    def _keep_iq(self, s):
        """SAVE_ALL_IQ: the samples of every burst handed to the decoders, to replay those that do not
        decode. Named after the time, so the oldest files are the first to go past the size limit."""
        d = os.path.join(self.c["data"], "iq-all")
        when = dt.datetime.fromtimestamp(s["t0"]).astimezone()
        name = (f"{when:%Y%m%d-%H%M%S}-{when.microsecond // 1000:03d}_{s['centre'] / 1e6:.4f}M_"
                f"{self.c['rate'] / 1e3:g}k.cu8")
        try:
            os.makedirs(d, exist_ok=True)
            np.asarray(s["iq"], np.uint8).tofile(os.path.join(d, name))
            sizes = {f: os.path.getsize(os.path.join(d, f)) for f in os.listdir(d) if f.endswith(".cu8")}
            total, limit = sum(sizes.values()), self.c.get("save_all_iq_max_mb", 500) * 1e6
            for f in sorted(sizes):
                if total <= limit or f == name:
                    break
                os.remove(os.path.join(d, f))
                total -= sizes[f]
        except OSError as e:
            log.warning("cannot keep the samples of a burst in %s: %s", d, e)

    def _demodulated(self, iq, centre):
        try:
            return self._run(homerider.demodulated, iq, centre - self.c["freq"], self.c["rate"])
        except Exception:                            # noqa: BLE001
            log.exception("demodulation failed")
            return []

    def _decode(self, iq, centre):
        try:
            return self._run(homerider.decode, iq, centre - self.c["freq"], self.c["rate"])
        except Exception:                            # noqa: BLE001
            log.exception("decoding failed")
            return None

    def _frame(self, s, raw, h, blocks):
        when = dt.datetime.fromtimestamp(s["t0"]).astimezone()
        path = "relay" if h["relayed"] else "direct"
        log.info("frame from the meter: %s, %s, %.1f dB, transmission #%X, blocks %s",
                 when.isoformat(timespec="seconds"), path, s["level"], h["counter"], blocks)
        with open(os.path.join(self.c["data"], "frames.jsonl"), "a") as f:
            f.write(json.dumps({"t": when.isoformat(timespec="milliseconds"), "path": path,
                                "repeater": h["repeater"], "level": s["level"], "blocks": blocks,
                                "hex": raw.hex()}) + "\n")
        if self.c["save_iq"]:
            d = os.path.join(self.c["data"], "iq")
            os.makedirs(d, exist_ok=True)
            s["iq"].tofile(os.path.join(d, f"{when:%Y%m%d-%H%M%S}_{path}_{s['centre'] / 1e6:.4f}M_{self.c['rate'] / 1e3:g}k.cu8"))
        e = self.transmission
        prev = e and (e["direct"] or e["relay"])
        if e is None or s["t0"] - e["t0"] > 60 or prev["h"]["counter"] != h["counter"]:
            if e:
                self._publish()
            e = self.transmission = {"t0": s["t0"], "direct": None, "relay": None}
        bad = blocks.count("x")
        old = e[path]
        if old is None or bad < old["bad"]:          # keep the best copy if the same path is heard twice
            e[path] = {"level": s["level"], "raw": raw, "h": h, "blocks": blocks, "bad": bad}

    def _publish(self):
        e, self.transmission = self.transmission, None
        d, r = e["direct"], e["relay"]
        ref = d or r
        path = " + ".join(k for k in ("direct", "relay") if e[k])
        # Combine the direct frame and its relayed copy block by block: a block one copy lost to a
        # bit error is taken from the other, so a weak transmission can still yield a full reading.
        info = homerider.decode_from_copies((x["h"]["payload"], x["blocks"]) for x in (d, r) if x)
        ftype = info["frame_type"]
        if ftype == "unknown":
            log.warning("whole frame of an unknown length (%d bytes): not read. Please report it, with the "
                        "'frame' line below, so that this form can be added", len(info["payload"]))
        # Family A broadcasts the reading over LoRa, B does not (its reading is decoded from the
        # Homerider frame instead). A seen LoRa reading proves A even if this frame's markers are unclear.
        has_lora = bool(self.state.get("reading"))
        fam = info["family"]
        if fam is None and has_lora:
            fam = "A"
        mode = {"A": "LoRa (clear)", "B": "Homerider (decoded)"}.get(fam, "unknown")
        if fam is None and info["short"] and (info["daily"] or info["monthly"]):
            mode = "Homerider (decoded)"                 # a short frame has no family marker
        when = dt.datetime.fromtimestamp(e["t0"]).astimezone().isoformat(timespec="seconds")
        state = {"last_transmission": when, "signal": d["level"] if d else None,
                 "signal_relay": r["level"] if r else None, "transmission_counter": ref["h"]["counter"],
                 "radio_path": path, "frame_type": ftype, "record_type": info["record_type"],
                 "meter_mode": mode, "family": fam, "has_lora": has_lora}
        base = self.out.base
        self.out.pub(f"{base}/state", state)
        frame = {"direct": d["raw"].hex() if d else None, "relayed": r["raw"].hex() if r else None,
                 "direct_blocks": d["blocks"] if d else None, "relayed_blocks": r["blocks"] if r else None,
                 "repeater": r["h"]["repeater"] if r else None, "time": when,
                 "record_type": info["record_type"]}
        # A record that is received whole but not read: say so, and hand it over de-interleaved, so
        # that the owner of a module never seen knows why there is no index and what to report.
        unread = info["record"] and not (info["daily"] or info["monthly"])
        if unread:
            frame["record"] = info["record"].hex()
            if info["record_type"] not in KNOWN_UNREAD:
                log.warning("record type %s is not read by this version: no index from this frame. Please "
                            "report it with your module's reference and these bytes: %s",
                            info["record_type"], frame["record"])
        self.out.pub(f"{base}/frame", frame)
        self.state.update(last=max(self.state.get("last") or 0, e["t0"]), published=state)
        self._save()
        if info["daily"] and info["record_type"] == f"{lora.DIEHL_DAILY:X}" and self.state.get("module") != "diehl":
            self.state["module"] = "diehl"           # kept: the device keeps its name over a restart
            self._save()
            self.out.set_module("diehl")
        if info["daily"]:
            self._homerider_reading(info["daily"], e["t0"], ref, has_lora)
        if info["monthly"]:
            self._monthly(info["monthly"], e["t0"])
        if info["family_b"]:
            self._family_b_reading(info["family_b"], e["t0"], ref, has_lora)
        if info["history"]:
            self._history(info["history"], e["t0"])
        self.check(force=True)

    def _monthly(self, record, t0):
        """Publish the monthly frame: the consumption of each day of the previous month.

        The module repeats it every 4 days; the record is read from a Homerider frame or a LoRa one
        alike, and published once per change.
        """
        when = dt.datetime.fromtimestamp(t0).astimezone()
        table = lora.month_table(record, when.date())
        old = self.state.get("monthly") or {}
        if {k: old.get(k) for k in table} == table:
            return
        log.info("monthly frame from the meter: %s, %s L over %s days",
                 table["month"], table["total_l"], len(table["daily_l"]))
        table["received"] = when.isoformat(timespec="seconds")
        self.out.pub(f"{self.out.base}/monthly", table)
        self.state["monthly"] = table
        self._save()
        self._push_stat_soon()                           # the table fills days no reading covers

    def _history(self, record, t0):
        """Publish the history frame of a module that sends no LoRa frame: the index at the last 17
        midnights, hence what was used on each of the 16 days before today (see homerider.read_history).

        The module repeats it every 4 days. It fills, in the statistics, the days no frame was received on.
        """
        when = dt.datetime.fromtimestamp(t0).astimezone()
        days = homerider.history_days(record, when)
        if not days:
            log.debug("history frame received just after midnight: its days cannot be told, not used")
            return
        dates = sorted(days)
        table = {"midnight_l": {d.isoformat(): days[d] for d in dates},
                 "daily_l": {a.isoformat(): days[b] - days[a] for a, b in zip(dates, dates[1:])}}
        old = self.state.get("history") or {}
        if {k: old.get(k) for k in table} == table:
            return
        log.info("history frame from the meter: %s L over the %s days before today",
                 days[dates[-1]] - days[dates[0]], len(dates) - 1)
        table["received"] = when.isoformat(timespec="seconds")
        self.out.pub(f"{self.out.base}/history", table)
        self.state["history"] = table
        self._save()
        self._push_stat_soon()                           # it fills days no reading covers

    def _homerider_reading(self, daily, t0, ref, has_lora):
        """Publish the figures decoded from the Homerider frame itself (see homerider.application).

        On a module that sends a LoRa frame, the Homerider frame carries the same record, absolute
        index included: a live cross-check of the LoRa reading, and the reading itself if the LoRa
        frame was never received. (Modules without LoRa carry another record: _family_b_reading.)
        """
        when = dt.datetime.fromtimestamp(t0).astimezone()
        midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
        index_l = daily["index_l"]
        lora_rd = self.state.get("reading") if has_lora else None
        # compared only with the LoRa reading of this very transmission (same midnight)
        if lora_rd and lora_rd.get("index_time") == midnight.isoformat(timespec="seconds") \
                and lora_rd["index_l"] != index_l:
            log.warning("Homerider-decoded index %s L does not match the LoRa index %s L "
                        "(the record layout may differ on this meter)", index_l, lora_rd["index_l"])
        hr = {"index_l": index_l, "index_time": midnight.isoformat(timespec="seconds"),
              "yesterday_l": daily["yesterday_l"],
              # the day before yesterday, from the 2-day total
              "day_before_l": daily["consumption_2d_l"] - daily["yesterday_l"],
              "consumption_2d_l": daily["consumption_2d_l"],
              "consumption_16d_l": daily["consumption_16d_l"],
              "received": when.isoformat(timespec="seconds")}
        if "temperature_dc" in daily:                # held by other blocks, which may not have survived
            hr["temperature_c"] = _celsius(daily["temperature_dc"])
        if "temperature_history_dc" in daily:
            hr["temperature_history_c"] = [round(t / 10, 1) for t in daily["temperature_history_dc"]]
        self.out.pub(f"{self.out.base}/homerider", hr)
        self.state["hr"] = hr                        # kept separate from the LoRa "reading" state
        self._save()
        # The LoRa frame of this transmission was missed (or the module never sent one): this frame
        # carries the same record, so it is the reading, for the sensors and the statistics alike.
        if not (lora_rd and lora_rd.get("index_time") == hr["index_time"]):
            log.info("no LoRa reading for %s: published from the Homerider frame (%s L)", hr["index_time"], index_l)
            self._publish_reading(dict(hr, counter=ref["h"]["counter"], level=ref["level"]))
            self._push_stat_soon()

    def _family_b_reading(self, rec, t0, ref, has_lora):
        """Publish the record of a module that sends no LoRa frame (see homerider.read_family_b).

        Its index is the one at the moment of transmission, so index_time is the reception time and
        not a midnight. The midnights are those of the module's own clock; they are dated here from
        the reception day.
        """
        when = dt.datetime.fromtimestamp(t0).astimezone()
        midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
        hr = {"index_l": rec["index_l"], "index_time": when.isoformat(timespec="seconds"),
              "index_midnight_l": rec["index_midnight_l"],
              "index_midnight_time": (midnight - dt.timedelta(days=1)).isoformat(timespec="seconds"),
              "day_before_l": rec["day_before_l"],
              "received": when.isoformat(timespec="seconds")}
        for key in ("today_l", "yesterday_l", "history_l"):      # days layout only
            if key in rec:
                hr[key] = rec[key]
        if "hourly_l" in rec:                                    # hourly layout only
            lag = self._profile_lag(rec, t0)
            if lag is not None:
                hr["hourly_l"] = rec["hourly_l"]
                hr["hourly_end"] = (when - dt.timedelta(hours=lag)).isoformat(timespec="seconds")
        self.out.pub(f"{self.out.base}/homerider", hr)
        self.state["hr"] = hr
        self._save()
        if not has_lora:                             # no LoRa frame: this is the reading
            self._publish_reading(dict(hr, counter=ref["h"]["counter"], level=ref["level"]))
            self._push_stat_soon()

    def _profile_lag(self, rec, t0):
        """Hours between the end of this record's hourly profile and its transmission, or None.

        Learnt over the transmissions and kept in the state (see homerider.track_profile_lag).
        """
        known = self.state.setdefault("profile", {"seen": [], "lag_h": None})
        before = known["lag_h"]
        lag = homerider.track_profile_lag(known, t0, rec["index_l"], rec["hourly_l"])
        if lag is not None and before is None:
            log.info("hourly profile: it ends %d h before the transmission on this module", lag)
        elif lag is None and before is not None:
            log.warning("hourly profile: a transmission contradicts the lag of %d h learnt so far, "
                        "forgotten until it is confirmed again", before)
        return lag

    def check(self, force=False):
        """Closes the current transmission after 20 s and updates the "module silent" alert."""
        now = self.now()
        if self.start is None:
            self.start = now
        if self.transmission and now - self.transmission["t0"] > 20:
            self._publish()
            return
        since = self.state.get("last") or self.start
        silent = "ON" if now - since > self.c["silence_h"] * 3600 else "OFF"
        if force or silent != self.silent:
            self.silent = silent
            self.out.pub(f"{self.out.base}/silent", silent)

    def republish(self):
        """On startup, publishes the last known state again (in case the broker lost retained messages)."""
        if self.state.get("published"):
            self.out.pub(f"{self.out.base}/state", self.state["published"])
        reading = self.state.get("reading_published") or self.state.get("reading")
        if reading:
            self.out.pub(f"{self.out.base}/reading", reading)
        if self.state.get("hr"):
            self.out.pub(f"{self.out.base}/homerider", self.state["hr"])
        if self.state.get("monthly"):
            self.out.pub(f"{self.out.base}/monthly", self.state["monthly"])
        if self.state.get("history"):
            self.out.pub(f"{self.out.base}/history", self.state["history"])


def new_pool(workers):
    if workers <= 0:
        return None
    return concurrent.futures.ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))


def main():
    logging.basicConfig(level="INFO", format=LOG_FORMAT)
    c = config()
    logging.getLogger().setLevel(c["log_level"])     # from the environment or, as an app, from the options
    log.info("cyble2mqtt %s: module %s, %.3f MHz, %.1f MS/s, gain %s", VERSION, c["meter"], c["freq"] / 1e6,
             c["rate"] / 1e6, c["gain"])
    if abs(c["rate"] / homerider.FS - round(c["rate"] / homerider.FS)) > 1e-6:
        sys.exit("RTL_RATE must be a multiple of 600 kHz (1.2 / 1.8 / 2.4 MS/s)")
    f0, f1 = c["freq"] - c["rate"] / 2, c["freq"] + c["rate"] / 2
    if not (f0 < 868.05e6 and f1 > 868.6e6):
        log.warning("the received band (%.2f-%.2f MHz) does not cover 868.05-868.60 MHz", f0 / 1e6, f1 / 1e6)
    pool = new_pool(c["workers"])                 # started before the threads
    output = Output(c)
    dec = Decoder(c, output, pool)
    dec.republish()
    stop = threading.Event()
    q_blocks = queue.Queue(maxsize=3000)        # ~40 s of headroom at 2.4 MS/s
    q_bursts = queue.Queue(maxsize=16)          # ~250 MB at most; further bursts are dropped (and logged)
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    threading.Thread(target=reader, args=(c, q_blocks, stop), daemon=True).start()
    threading.Thread(target=detector, args=(c, q_blocks, q_bursts), daemon=True).start()
    code = 0
    try:
        while True:
            try:
                s = q_bursts.get(timeout=1)
            except queue.Empty:
                if stop.is_set():
                    break
                dec.check()
                continue
            if s is None:
                if not c["input"]:
                    log.error("the RTL-SDR dongle stopped sending data")
                    code = 1
                break
            dec.burst(s)
            dec.check()
    except KeyboardInterrupt:
        pass
    if dec.transmission:
        dec._publish()
    output.close()
    if dec.pool:
        dec.pool.shutdown(cancel_futures=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
