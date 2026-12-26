"""Fictional radio frames for the tests: built from scratch, modulated to IQ like an RTL-SDR would receive them.

Nothing here comes from a real meter: the address, readings and payload bytes are made up.
"""
import math
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import homerider  # noqa: E402
import lora  # noqa: E402

RATE = 2.4e6
CENTRE = 868.0e6
METER = bytes.fromhex("123456789abc")          # fictional module address
REPEATER = bytes.fromhex("18ca01020304")       # fictional repeater address
INDEX_L = 123456                               # fictional reading at midnight
YESTERDAY_L = 321                              # fictional consumption of the previous day
CONSUMPTION_2D = 0x1A5                          # fictional 2-day consumption (yesterday + the day before)
CONSUMPTION_16D = 7613                         # fictional consumption of the 16 previous days
TEMP_DC = 103                                  # fictional latest temperature (0.1 degC)
TEMP_HISTORY_DC = (108, 100, 97)               # fictional older temperatures: 2, 3 and 4 days back


# --- Homerider (wM-Bus mode R2) ------------------------------------------------------------------
def application_record(counter=5, lora_frame=None, **reading):
    """The 96 application bytes of a frame: a 4-byte lead-in, 40 zeros, then the very bytes 14..64
    of the LoRa frame of the same transmission (a daily one unless given), then a trailer byte."""
    frame = lora_frame or lora_payload(counter=counter, **reading)
    return b"\x02\x6e\x01\x12" + bytes(40) + frame[14:65] + b"\x63"


def interleave(app):
    """Inverse of homerider.application: 96 application bytes -> the 192 coded bytes (blocks 3-14).

    Each pair of blocks carries 16 application bytes as eight 16-bit words, one word per bit plane:
    the word on the odd bytes, its 16 parity bits (homerider.parity) on the even bytes.
    A short frame has 48 application bytes (3 pairs of blocks) instead of 96.
    """
    s = bytearray(2 * len(app))
    for i in range(len(app) // 16):
        for plane in range(8):
            word = app[16 * i + 14 - 2 * plane] | app[16 * i + 15 - 2 * plane] << 8
            par = homerider.parity(word)
            for k in range(8):
                s[32 * i + 15 - 2 * k] |= ((word >> k) & 1) << plane
                s[32 * i + 31 - 2 * k] |= ((word >> (8 + k)) & 1) << plane
                s[32 * i + 14 - 2 * k] |= ((par >> k) & 1) << plane
                s[32 * i + 30 - 2 * k] |= ((par >> (8 + k)) & 1) << plane
    return bytes(s)


HOURLY_L = (0, 0, 0, 0, 0, 12, 40, 25, 8, 0, 0, 30, 18, 0, 0, 5, 0, 22, 45, 60, 20, 10, 5, 0)   # fictional


def profile_codes(hourly_l):
    """One byte per hour, as the modules store them: the share of the 24 h total on a log scale."""
    total = sum(hourly_l)
    return bytes(round(254 + 25.5 * math.log(v / total)) if v else 0 for v in hourly_l)


def family_b_application(variant=0, index_l=2563848, since_1d_l=499, since_2d_l=785, today_l=229,
                         history_l=(207, 185, 501), hourly_l=HOURLY_L, days=None):
    """The 96 application bytes of a module that sends no LoRa frame: the index when it transmits and
    what was used since the last two midnights. Then one of two layouts, told apart by byte 57: the
    days one (`ff` there: used since this morning's midnight and on the three days before those) or
    the hourly one (a 24 h total and its 24 hourly shares). Byte 3 (`variant`) usually goes with the
    layout, 4 with the days one, but not always: days= sets the layout apart from it."""
    days = variant == 4 if days is None else days
    app = bytearray(96)
    app[0:7] = bytes([0x08, 0, 0, variant, 0x20, 0x63, 0xfd])
    app[7:11] = index_l.to_bytes(4, "little")
    app[13:16] = since_1d_l.to_bytes(3, "little")
    app[16:19] = since_1d_l.to_bytes(3, "little")
    app[19:22] = since_2d_l.to_bytes(3, "little")
    if days:
        app[28] = 14
        app[57] = 0xff
        app[29:32] = today_l.to_bytes(3, "little")
        for i, v in enumerate(history_l):
            app[32 + 3 * i:35 + 3 * i] = v.to_bytes(3, "little")
    else:
        app[28:32] = sum(hourly_l).to_bytes(4, "little")
        app[34:58] = profile_codes(hourly_l)
    app[95] = 0x63
    return bytes(app)


HISTORY_EPOCH = 1325376000    # 2012-01-01T00:00:00Z: the module counts its seconds from there


def history_application(midnights_l, clock_s=472_000_000):
    """The 80 application bytes of the history frame of a module that sends no LoRa frame: its clock,
    the index at this morning's midnight, then the indexes at the 16 midnights before, oldest first.
    midnights_l holds the 17 indexes, oldest first."""
    app = bytearray(80)
    app[0] = 0xfd
    app[1:5] = clock_s.to_bytes(4, "little")
    app[5] = 0x11
    app[6:10] = midnights_l[-1].to_bytes(4, "little")
    for i, v in enumerate(midnights_l[:-1]):
        app[10 + 4 * i:14 + 4 * i] = v.to_bytes(4, "little")
    app[74:80] = bytes([1, 0, 0, 0, 0, 0x53])
    return bytes(app)


def homerider_payload(counter=5, relayed=False, sender=None, lora_frame=None, application=None, short=False,
                      history=None, **reading):
    """234-byte payload: a plausible header, then the coded application record (daily unless given).
    With application= (see family_b_application) the header carries the family-B markers.
    With history= (see history_application), the 202-byte history frame of such a module.
    With short=True, the 138-byte form some modules send: bytes 14..17 of the record in the header
    (bytes 22..25, swapped two by two) and only bytes 18..64 and the trailer coded after it."""
    rng = np.random.default_rng(counter)
    s = bytearray(rng.integers(0, 256, 42, dtype=np.uint8).tobytes())
    a = METER
    s[0:4] = bytes([0xE9, 0x44, 0x53, 0x22])
    s[4:10] = sender or (REPEATER if relayed else METER)
    s[10:12] = b"\x53\xa0"
    s[12:20] = bytes([a[0], 0x22, a[2], a[1], a[4], a[3], 0x40, a[5]])   # address copy, reordered
    s[20] = 0x00
    s[21] = 0x89 if relayed else 0x88
    s[23] = (counter << 4) | (0x06 if application else 0x08)
    s[24] = 0x03 if application else 0x33
    s[26:28] = b"\xd5\xab"
    if history:                                    # see history_application: 202 bytes, five pairs of blocks
        s[0], s[23], s[24] = 0xC9, (counter << 4) | 0x05, 0x63
        return bytes(s) + interleave(history)
    if short:
        frame = lora_frame or lora_payload(counter=counter, **reading)
        s[0] = 0x89
        s[22:26] = bytes([frame[15], frame[14], frame[17], frame[16]])
        return bytes(s) + interleave(frame[18:65] + b"\x63")
    return bytes(s) + interleave(application or application_record(counter, lora_frame, **reading))


def homerider_raw(payload):
    """Adds the little-endian CRC-16 after each block (10 bytes, then 16)."""
    out, i, n = bytearray(), 0, 10
    while i < len(payload):
        blk = payload[i:i + n]
        out += blk + homerider.crc16(blk).to_bytes(2, "little")
        i += n
        n = 16
    return bytes(out)


def fsk_iq(raw, chips_s, offset_hz, deviation, weak_bit=None, clock_ppm=0.0, snr_db=25.0, seed=1, preamble_s=0.02):
    """Manchester FSK (bit 1 = chips 01), preamble + wM-Bus sync, as .cu8 samples.

    weak_bit: index of a bit sent wrong with a very small deviation (only the CRC can fix it).
    """
    bits = "".join(f"{b:08b}" for b in raw)
    chips = "10" * max(20, int(preamble_s * chips_s / 2)) + homerider.SYNC_WMBUS + "".join("01" if b == "1" else "10" for b in bits)
    level = np.array([1.0 if c == "1" else -1.0 for c in chips])
    if weak_bit is not None:
        k = len(chips) - 2 * len(bits) + 2 * weak_bit
        level[k:k + 2] = -0.08 * level[k:k + 2]
    spc = RATE / (chips_s * (1 + clock_ppm * 1e-6))
    n = int(len(chips) * spc)
    idx = np.minimum((np.arange(n) / spc).astype(int), len(chips) - 1)
    freq = offset_hz + deviation * level[idx]
    pad = int(0.15 * RATE)
    sig = np.concatenate([np.zeros(pad), np.exp(1j * 2 * np.pi * np.cumsum(freq) / RATE), np.zeros(pad)])
    return _to_cu8(sig, snr_db, seed)


# --- LoRa ------------------------------------------------------------------------------------------
def lora_payload(index_l=INDEX_L, yesterday_l=YESTERDAY_L, hour=8, counter=5, meter=METER):
    p = bytearray(65)
    p[0:3] = b"\x0e\x53\x22"
    p[3:9] = meter
    p[11:14] = b"\x03\x33\x67"
    p[14] = (counter << 4) | 0x0A
    p[20:22] = b"\x04\x20"
    p[22:26] = index_l.to_bytes(4, "little")
    p[26] = hour
    p[27:30] = yesterday_l.to_bytes(3, "little")
    p[30:32] = CONSUMPTION_2D.to_bytes(2, "little")
    p[32:34] = CONSUMPTION_16D.to_bytes(2, "little")
    p[38:41] = bytes(TEMP_HISTORY_DC)              # the older temperatures
    p[56] = TEMP_DC                                # the latest one
    return bytes(p)


MONTH_DAILY_L = [216 + 37 * d % 900 for d in range(30)]   # fictional daily consumptions of a 30-day month


def diehl_record(index_l=1405145, yesterday_l=217, consumption_2d_l=521, consumption_16d_l=7673, counter=15,
                 record_type=0x0D):
    """A record of type D, as a Diehl HRL-c-G3 module sends it in a short frame, laid out like a LoRa
    frame (only bytes 14..64 matter): the index at midnight and three running consumptions."""
    p = bytearray(65)
    p[14] = (counter << 4) | record_type
    p[18] = 0x08
    p[23:27] = index_l.to_bytes(4, "little")
    p[27:29] = yesterday_l.to_bytes(2, "little")
    p[29:31] = consumption_2d_l.to_bytes(2, "little")
    p[31:33] = consumption_16d_l.to_bytes(2, "little")
    return bytes(p)


def lora_monthly_payload(month=11, daily_l=None, offset_l=105, counter=8, meter=METER):
    """The monthly frame: month number, then 31 twelve-bit values (litres of each day, minus an
    offset; 0 for a day the month does not have), then the offset, doubled."""
    daily_l = MONTH_DAILY_L if daily_l is None else daily_l
    values = [v - offset_l for v in daily_l] + [0] * (31 - len(daily_l))
    nibbles = [month]
    for v in values:
        nibbles += [v & 15, (v >> 4) & 15, v >> 8]
    p = bytearray(65)
    p[0:3] = b"\x0e\x53\x22"
    p[3:9] = meter
    p[11:14] = b"\x03\x33\x67"
    p[14] = (counter << 4) | 0x0C
    for i in range(47):
        p[15 + i] = nibbles[2 * i] | nibbles[2 * i + 1] << 4
    p[62:65] = (2 * offset_l).to_bytes(3, "little")
    return bytes(p)


def _gray_decode(g):
    v = 0
    while g:
        v ^= g
        g >>= 1
    return v


def _interleave(codewords, sf_app, cw_len):
    """Inverse of lora._deinterleave: sf_app codewords of cw_len bits -> cw_len symbols of sf_app bits."""
    de = [lora._bits(c, cw_len) for c in codewords]
    return [lora._int([de[(i - j - 1) % sf_app][i] for j in range(sf_app)]) for i in range(cw_len)]


def _header_checksum(n):
    bit = lambda v, i: (v >> i) & 1  # noqa: E731
    a, b, c = n
    c4 = bit(a, 3) ^ bit(a, 2) ^ bit(a, 1) ^ bit(a, 0)
    c3 = bit(a, 3) ^ bit(b, 3) ^ bit(b, 2) ^ bit(b, 1) ^ bit(c, 0)
    c2 = bit(a, 2) ^ bit(b, 3) ^ bit(b, 0) ^ bit(c, 3) ^ bit(c, 1)
    c1 = bit(a, 1) ^ bit(b, 2) ^ bit(b, 0) ^ bit(c, 2) ^ bit(c, 1) ^ bit(c, 0)
    c0 = bit(a, 0) ^ bit(b, 1) ^ bit(c, 3) ^ bit(c, 2) ^ bit(c, 1) ^ bit(c, 0)
    return (c4 << 4) | (c3 << 3) | (c2 << 2) | (c1 << 1) | c0


def lora_symbols(payload, cr=1):
    """Payload -> LoRa SF12 data symbols (explicit header, CRC, low data rate optimisation)."""
    L = len(payload)
    crc = lora._crc16(payload[:-2]) ^ payload[-1] ^ (payload[-2] << 8)
    by = [b ^ lora.WHITE[k] for k, b in enumerate(payload)] + [crc & 0xFF, crc >> 8]
    nib = [x for b in by for x in (b & 0x0F, b >> 4)]
    hdr = [L >> 4, L & 0x0F, (cr << 1) | 1]
    chk = _header_checksum(hdr)
    hdr += [chk >> 4, chk & 0x0F]
    sf_app, cwl = lora.SF - 2, cr + 4
    first = hdr + nib[:sf_app - 5]
    rest = nib[sf_app - 5:]
    rest += [0] * (-len(rest) % sf_app)
    g = _interleave([lora._enc(n, 8) for n in first], sf_app, 8)
    for i in range(0, len(rest), sf_app):
        g += _interleave([lora._enc(n, cwl) for n in rest[i:i + sf_app]], sf_app, cwl)
    return [4 * _gray_decode(x) + 1 for x in g]


def lora_iq(payload, channel=867.7e6, cfo_hz=1300.0, snr_db=20.0, seed=2):
    """Preamble (22 up-chirps), sync word 0x12 (symbols 8, 16), 2.25 down-chirps, data; as .cu8 samples."""
    N, BW = lora.N, lora.BW
    T = N / BW
    ns = int(round(T * RATE))
    t = np.arange(ns) / RATE

    def chirp(s, up=True):
        f = ((s * BW / N + BW * t / T) % BW) - BW / 2
        return f if up else -f

    parts = [chirp(0) for _ in range(22)] + [chirp(8), chirp(16)]     # long preamble, as observed
    parts += [chirp(0, up=False)] * 2 + [chirp(0, up=False)[:ns // 4]]
    parts += [chirp(s) for s in lora_symbols(payload)]
    freq = np.concatenate(parts) + (channel - CENTRE) + cfo_hz
    pad = int(0.2 * RATE) + 777                       # odd padding: timing not aligned on anything
    sig = np.concatenate([np.zeros(pad), np.exp(1j * 2 * np.pi * np.cumsum(freq) / RATE), np.zeros(pad)])
    return _to_cu8(sig, snr_db, seed)


def _to_cu8(sig, snr_db, seed):
    rng = np.random.default_rng(seed)
    amp = 40.0
    noise = amp / (10 ** (snr_db / 20)) / np.sqrt(2)
    x = amp * sig + noise * (rng.standard_normal(len(sig)) + 1j * rng.standard_normal(len(sig)))
    out = np.empty(2 * len(x), np.float32)
    out[0::2], out[1::2] = x.real, x.imag
    return np.clip(np.round(out + 127.5), 0, 255).astype(np.uint8)


def noise_cu8(seconds, seed=3, sigma=2.0):
    rng = np.random.default_rng(seed)
    return np.clip(np.round(127.5 + sigma * rng.standard_normal(int(2 * seconds * RATE))), 0, 255).astype(np.uint8)
