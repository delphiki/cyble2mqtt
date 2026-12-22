"""LoRa frame sent by a Cyble G3-ITR module ~24-47 s before each Homerider transmission.

Radio: LoRa SF12, 125 kHz, sync word 0x12 (private network, not LoRaWAN), explicit header,
coding rate 4/5, payload CRC, low data rate optimisation. Seen on 867.7 MHz mostly, also on 867.3 and 867.1: every EU868 LoRa
channel (867.1-868.5 MHz) is tried, the one where the preamble stands out is decoded.
Payload: 65 bytes, not encrypted. Fields checked against the utility's published readings:
  1-2   manufacturer 53 22 (HRS)
  3-8   module address
  14    high nibble: transmission counter
  22-25 meter reading at midnight, litres, little-endian
  26    hour of the transmission (8 or 20)
  27-29 consumption of the previous day, litres, little-endian
"""
import calendar
import struct

import numpy as np

BW = 125e3
SF = 12
N = 2 ** SF
OS = 2
FS2 = BW * OS
NS = N * OS
_t = np.arange(NS) / FS2
UP = np.exp(1j * np.pi * BW * (_t ** 2 / (N / BW) - _t))
DOWN = np.conj(UP)
CHANNELS = [867.1e6, 867.3e6, 867.5e6, 867.7e6, 867.9e6, 868.1e6, 868.3e6, 868.5e6]
MIN_SCORE = 30           # dechirped peak / mean on the preamble; noise and FSK stay below ~10


def _whitening():
    s, out = 0xFF, []
    for _ in range(256):
        out.append(s)
        s = ((s << 1) | (((s >> 7) ^ (s >> 5) ^ (s >> 4) ^ (s >> 3)) & 1)) & 0xFF
    return out


WHITE = _whitening()


def _channel(X, fr, f_off, rate):
    """From the spectrum X of the burst: channel at f_off brought to 0 Hz, resampled to 2 x BW."""
    sel = np.abs(fr - f_off) < FS2 / 2
    if not sel.any():
        return None
    M = int(round(len(X) * FS2 / rate))
    Y = np.zeros(M, complex)
    Y[np.round((fr[sel] - f_off) / rate * len(X)).astype(int) % M] = X[sel]
    return np.fft.ifft(Y)


def _score(y):
    """How much the channel looks like a LoRa SF12 preamble: best dechirped peak / mean over the burst."""
    best = 0.0
    for k in range(0, len(y) // NS - 1, 2):
        g = _fold(np.abs(np.fft.fft(y[k * NS:(k + 1) * NS] * DOWN)))
        best = max(best, float(g.max() / g.mean()))
    return best


def _fold(F):
    return F[:len(F) // 2] + F[len(F) // 2:]


def _bin(seg, ref, pad=1):
    return np.argmax(_fold(np.abs(np.fft.fft(seg * ref, NS * pad)))) / pad


def demodulate(y):
    """Preamble (up-chirps) and 2.25 down-chirps give the frequency and timing offsets; then data symbols."""
    nwin = len(y) // NS
    if nwin < 20:
        return None

    def down_power(o, k):
        return np.abs(np.fft.fft(y[o + k * NS:o + (k + 1) * NS] * UP)).max()

    o = max(range(0, NS, 64), key=lambda o: max(down_power(o, k) for k in range(nwin - 1)))
    dn = [down_power(o, k) for k in range(nwin - 1)]
    k_dn = int(np.argmax(dn))
    if k_dn < 8:
        return None
    up_bin = np.mean([_bin(y[o + k * NS:o + (k + 1) * NS], DOWN, 16) for k in range(max(k_dn - 12, 1), k_dn - 4)])
    dn_bin = _bin(y[o + k_dn * NS:o + (k_dn + 1) * NS], UP, 16)
    cfo = ((up_bin + dn_bin) / 2) % N
    sto = ((dn_bin - up_bin) / 2 + N / 2) % N - N / 2
    z = y * np.exp(-2j * np.pi * cfo * BW / N / FS2 * np.arange(len(y)))
    g0 = o + int(round(sto * OS))
    dn = [np.abs(np.fft.fft(z[g0 + k * NS:g0 + (k + 1) * NS] * UP)).max()
          if 0 <= g0 + k * NS and g0 + (k + 1) * NS <= len(z) else 0 for k in range(nwin)]
    k_sfd = next(k for k in range(nwin) if dn[k] > 0.5 * max(dn))
    d0 = g0 + k_sfd * NS + int(2.25 * NS)
    syms = []
    while d0 + (len(syms) + 1) * NS <= len(z):
        s = d0 + len(syms) * NS
        syms.append(int(np.argmax(_fold(np.abs(np.fft.fft(z[s:s + NS] * DOWN))))))
    return syms


def _bits(v, n):
    return [(v >> (n - 1 - i)) & 1 for i in range(n)]


def _int(b):
    v = 0
    for x in b:
        v = (v << 1) | x
    return v


def _deinterleave(block, sf_app, cw_len):
    inter = [_bits(v, sf_app) for v in block]
    de = [[0] * cw_len for _ in range(sf_app)]
    for i in range(cw_len):
        for j in range(sf_app):
            de[(i - j - 1) % sf_app][i] = inter[i][j]
    return [_int(r) for r in de]


def _enc(n, cw_len):
    d = _bits(n, 4)
    if cw_len == 5:
        return _int([d[3], d[2], d[1], d[0], d[0] ^ d[1] ^ d[2] ^ d[3]])
    full = [d[3], d[2], d[1], d[0], d[3] ^ d[2] ^ d[1], d[2] ^ d[1] ^ d[0], d[3] ^ d[2] ^ d[0], d[3] ^ d[1] ^ d[0]]
    return _int(full[:cw_len])


def _hamming(cw, cw_len):
    return min(range(16), key=lambda n: bin(_enc(n, cw_len) ^ cw).count("1"))


def _crc16(data):
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def decode_symbols(syms):
    """Symbols -> (payload, crc_ok). With low data rate optimisation every symbol carries SF-2 bits."""
    v = [int(round((s - 1) / 4)) % (N // 4) for s in syms]
    g = [x ^ (x >> 1) for x in v]
    if len(g) < 8:
        return None
    nib = [_hamming(c, 8) for c in _deinterleave(g[:8], SF - 2, 8)]
    length, cr, has_crc = (nib[0] << 4) | nib[1], nib[2] >> 1, nib[2] & 1
    if not 1 <= cr <= 4:
        return None
    nibs, i, cwl = nib[5:], 8, cr + 4
    while i + cwl <= len(g):
        nibs += [_hamming(c, cwl) for c in _deinterleave(g[i:i + cwl], SF - 2, cwl)]
        i += cwl
    by = [(nibs[2 * k + 1] << 4) | nibs[2 * k] for k in range(len(nibs) // 2)]
    if length < 3 or len(by) < length + 2 * has_crc:
        return None
    pay = bytes(b ^ WHITE[k] for k, b in enumerate(by[:length]))
    ok = None
    if has_crc:
        ok = (by[length] | (by[length + 1] << 8)) == (_crc16(pay[:-2]) ^ pay[-1] ^ (pay[-2] << 8))
    return pay, ok


def decode(iq_u8, centre_hz, rate):
    """iq_u8: .cu8 samples of a burst, centre_hz: tuning frequency of the dongle.

    Returns (payload, crc_ok, channel_hz) or None.
    """
    raw = iq_u8.astype(np.float32) - 127.5
    x = raw[0::2] + 1j * raw[1::2]
    X = np.fft.fft(x)
    fr = np.fft.fftfreq(len(x), 1 / rate)
    best = None
    for ch in CHANNELS:
        y = _channel(X, fr, ch - centre_hz, rate)
        if y is None:
            continue                                 # channel outside the received band
        sc = _score(y)
        if best is None or sc > best[0]:
            best = (sc, ch, y)
    if best is None or best[0] < MIN_SCORE:
        return None
    syms = demodulate(best[2])
    res = decode_symbols(syms) if syms else None
    return (res[0], res[1], best[1]) if res else None


DAILY, MONTHLY = 0x0A, 0x0C     # record type, low nibble of byte 14
CONFIGURATION = 0x0B            # seen, holds no volume: not read
DIEHL_DAILY = 0x0D              # the daily record of a Diehl HRL-c-G3 module (see read_diehl_record)


NO_TEMPERATURE = 213            # stored instead of a temperature on a day without any water used


def read_record(p):
    """Fields of the daily application record, or None if this is another record type.

    p is indexed like the LoRa frame. Only bytes 14..64 are read: the Homerider frame carries those
    very bytes (see homerider.application), so both frames go through this one parser.

    consumption_2d_l is the two-day consumption (= index[J]-index[J-2]), verified to the litre.
    consumption_16d_l is what was used over the 16 days before that midnight, a running total: it
    equals the sum of the 16 daily consumptions on every day checked (24/24 on the author's meter).
    temperature_dc (byte 56) is the latest temperature, in 0.1 degC; bytes 38, 39 and 40 repeat it
    2, 3 and 4 days later (temperature_history_dc), so they lag two days behind byte 56. A day
    on which no water was used has no measurement: byte 56 is then 213, read as None. With water
    used, 213 is 21.3 degC. The history is left as sent: nothing tells an older 213 from 21.3 degC.
    """
    # Byte 20 is 04 on every daily record seen; byte 21 is a flag (00 on some modules, 20 on others),
    # not a constant. Another record type may hold these values by chance, hence the type check.
    if p[14] & 0x0F != DAILY or p[20] != 0x04 or p[21] & ~0x20:
        return None
    yesterday_l = int.from_bytes(p[27:30], "little")
    return {
        "counter": p[14] >> 4,
        "index_l": struct.unpack("<I", p[22:26])[0],
        "hour": p[26],
        "yesterday_l": yesterday_l,
        "consumption_2d_l": int.from_bytes(p[30:32], "little"),   # yesterday + the day before
        "consumption_16d_l": int.from_bytes(p[32:34], "little"),  # the 16 days before this midnight
        "temperature_dc": None if p[56] == NO_TEMPERATURE and not yesterday_l else p[56],
        "temperature_history_dc": [p[38], p[39], p[40]],
    }


def read_diehl_record(p):
    """Fields of the record of type D, or None if this is another record type.

    Sent in a short Homerider frame by a Diehl Metering HRL-c-G3 module (on a Diehl/Sappel meter),
    which sends no LoRa frame. p is indexed like the LoRa frame. The layout follows the daily record
    of type A, with the index one byte further and yesterday's consumption on two bytes.

    EXPERIMENTAL: worked out from a single frame of one module. The index agrees with the utility's
    export (703 L above its figure of three to four days before, for 217 and 304 L on the last two
    days); no day was checked to the litre and the consumptions rest on the layout alone. Bytes
    33-64 are not read. As nothing else vouches for the layout, a record
    whose consumptions do not grow with the period is refused.
    """
    if p[14] & 0x0F != DIEHL_DAILY:
        return None
    yesterday_l, two_days_l, sixteen_days_l = (int.from_bytes(p[i:i + 2], "little") for i in (27, 29, 31))
    if not yesterday_l <= two_days_l <= sixteen_days_l:
        return None
    return {
        "counter": p[14] >> 4,
        "index_l": struct.unpack("<I", p[23:27])[0],
        "yesterday_l": yesterday_l,
        "consumption_2d_l": two_days_l,
        "consumption_16d_l": sixteen_days_l,
    }


def read_monthly_record(p):
    """Fields of the monthly application record, or None if this is another record type.

    The module sends it on the 3rd of each month, then every 4 days: the consumption of each day
    of the previous month. p is indexed like the LoRa frame (bytes 14..64 are read).

    values holds 31 twelve-bit numbers, one per day, packed as little-endian nibbles right after the
    month number (low nibble of byte 15). A day's consumption in litres is its value plus offset_l;
    a day the month does not have is 0. Checked to the litre on two months of the author's meter.
    The offset is the month's smallest daily consumption less one (0 when that day used nothing), so
    the smallest stored value is 1; bytes 62-64 hold twice that figure. Seen on three modules.
    """
    if p[14] & 0x0F != MONTHLY or not 1 <= p[15] & 0x0F <= 12:
        return None
    nibbles = [n for b in p[15:62] for n in (b & 0x0F, b >> 4)][1:]
    return {
        "counter": p[14] >> 4,
        "month": p[15] & 0x0F,
        "offset_l": int.from_bytes(p[62:65], "little") >> 1,
        "values": [nibbles[i] | nibbles[i + 1] << 4 | nibbles[i + 2] << 8 for i in range(0, 93, 3)],
    }


def month_table(record, received):
    """The consumption of each day of the month a monthly record describes.

    received is the date the frame was heard: it gives the year, which the frame does not carry.
    """
    year = received.year - (record["month"] > received.month)
    days = calendar.monthrange(year, record["month"])[1]
    daily = [v + record["offset_l"] for v in record["values"][:days]]
    return {"month": f"{year}-{record['month']:02d}", "daily_l": daily, "total_l": sum(daily),
            "offset_l": record["offset_l"]}


def _is_module_frame(p):
    return len(p) == 65 and p[1:3] == b"\x53\x22" and p[0] == 0x0E


def read_monthly(p):
    """Monthly consumption fields of a Homerider LoRa payload, or None if it is not that frame type."""
    record = read_monthly_record(p) if _is_module_frame(p) else None
    return record and {"meter": p[3:9].hex(), **record}


def read_reading(p):
    """Meter reading fields of a Homerider LoRa payload, or None if it is not that frame type."""
    if not _is_module_frame(p):
        return None
    record = read_record(p)
    return record and {"meter": p[3:9].hex(), **record}
