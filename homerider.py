"""Homerider frame decoding (Birdz / Itron Cyble G3-ITR): wM-Bus EN 13757-4, manufacturer code HRS.

Meters: mode R2, 4.8 kchips/s Manchester (2.4 kbit/s) around 868.09 MHz, 263-byte raw frames.
Repeaters: same format at 19.2 kchips/s around 868.43-868.56 MHz; they copy the relayed meter's header.
"""
import datetime as dt
import math

import numpy as np

import lora

FS = 600e3                      # working sample rate after the first decimation
SYNC_WMBUS = "000111011010010110"
_TPL = "10" * 16 + SYNC_WMBUS   # end of preamble + sync word, as transmitted
REPEATER = bytes.fromhex("18ca")


def _lowpass(cutoff_hz, ntaps=129):
    n = np.arange(ntaps) - (ntaps - 1) / 2
    h = np.sinc(2 * cutoff_hz / FS * n) * np.hamming(ntaps)
    return (h / h.sum()).astype(np.float32)


def _soft(y, chips_s):
    """y: IQ at 600 kS/s centred on the signal. Matched filter, preamble+sync alignment, Manchester."""
    k, cut = (3, 34e3) if chips_s == 19200 else (12, 8.5e3)
    y = np.convolve(y, _lowpass(cut, 129), "same")[::k]
    fs = FS / k
    T = fs / chips_s
    n_env = int(20 * T)
    env = np.convolve(np.abs(y), np.ones(n_env) / n_env, "same")
    on = np.flatnonzero(env > 0.5 * np.percentile(env, 99.5))
    if len(on) < 100 * T:
        return None
    fm = np.angle(y[1:] * np.conj(y[:-1]))[on[0]:on[-1]]
    lo, hi = np.percentile(fm, [10, 90])
    if hi - lo <= 0:
        return None
    fm = (fm - (lo + hi) / 2) / ((hi - lo) / 2)
    w = np.array([1.0 if _TPL[int(n / T)] == "1" else -1.0 for n in range(int(len(_TPL) * T))])
    lim = int(len(fm) * 0.7)
    if lim < 1:
        return None
    c = np.correlate(fm[:lim + len(w)], w, "valid")
    p = int(np.argmax(c))
    if c[p] < 0.5 * len(w):
        return None
    t = p + len(_TPL) * T
    return _track(fm, t, T)


def _track(fm, t, T):
    """Soft chip values, with the chip clock re-aligned on every transition (avoids chip slips)."""
    out, pos, prev = [], t, 0.0
    n = len(fm)
    while pos + T < n:
        v = float(fm[int(pos + 0.25 * T):int(pos + 0.75 * T)].mean())
        if prev and (v > 0) != (prev > 0):           # transition expected at pos
            lo = max(int(pos - 0.5 * T), 0)
            seg = fm[lo:int(pos + 0.5 * T)]
            zc = np.flatnonzero(np.diff(np.sign(seg)) != 0)
            if len(zc):
                z = lo + zc[np.argmin(np.abs(lo + zc + 0.5 - pos))] + 0.5
                pos += 0.25 * (z - pos)
                v = float(fm[int(pos + 0.25 * T):int(pos + 0.75 * T)].mean())
        out.append(v)
        prev = v
        pos += T
    return np.array(out, dtype=np.float32)


def crc16(data):
    """wM-Bus CRC-16 (polynomial 0x3D65, init 0); Homerider frames store it little-endian, not complemented."""
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x3D65) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def block_ok(data, check):
    return len(check) == 2 and crc16(data).to_bytes(2, "little") == bytes(check)


def _bits(chips, i, nbits):
    """Manchester: bit = 1 when the second chip is higher. Returns (bytes, confidence per bit)."""
    c = chips[i:i + 2 * nbits]
    if len(c) < 2 * nbits:
        return None, None
    d = c[1::2] - c[0::2]
    bits = (d > 0).astype(np.uint8)
    return np.packbits(bits).tobytes(), np.abs(d)


def _repair(by, conf, n_data):
    """Tries to fix 1 or 2 wrong bits, among the least confident ones, so that the block CRC matches."""
    weak = [int(k) for k in np.argsort(conf)[:12]]
    blk = bytearray(by)

    def flip(k):
        blk[k // 8] ^= 0x80 >> (k % 8)

    for a in weak:
        flip(a)
        if block_ok(blk[:n_data], blk[n_data:]):
            return bytes(blk)
        for b in weak[:8]:
            if b <= a:
                continue
            flip(b)
            if block_ok(blk[:n_data], blk[n_data:]):
                return bytes(blk)
            flip(b)
        flip(a)
    return None


def _frame(chips):
    """Reads the frame block by block; each block is re-aligned (±2 chips) and repaired using its CRC.

    Returns (raw_bytes, status) where status has one character per block:
    'v' valid, 'r' repaired, 'x' wrong CRC, '?' check bytes missing (end of the capture).
    """
    first, _ = _bits(chips, 0, 8)
    if first is None:
        return b"", ""
    n_total = raw_length(first[0])
    raw, status, pos, n_data = bytearray(), "", 0, 10
    while len(raw) < n_total:
        n_blk = min(n_data + 2, n_total - len(raw))
        best = None
        for off in (0, -1, 1, -2, 2):
            if pos + off < 0:
                continue
            by, conf = _bits(chips, pos + off, n_blk * 8)
            if by is None:
                continue
            if n_blk < n_data + 2:
                best = best or (by, "?", off)
                break
            if block_ok(by[:n_data], by[n_data:]):
                best = (by, "v", off)
                break
            if best is None:
                best = (by, "x", off, conf)
        if best is None:                             # end of the capture
            by, _ = _bits(chips, pos, (len(chips) - pos) // 16 * 8)
            if by:
                raw += by[:n_total - len(raw)]
                status += "?"
            break
        if best[1] == "x":
            fixed = _repair(best[0], best[3], n_data)
            if fixed:
                best = (fixed, "r", best[2])
        raw += best[0]
        status += best[1]
        pos += best[2] + 16 * n_blk
        n_data = 16
    return bytes(raw), status


def raw_length(l_field):
    """Raw byte count of a format A frame: L+1 data bytes + 2 check bytes per block."""
    return l_field + 1 + 2 * ((l_field - 9 + 15) // 16 + 1)


def decode(iq_u8, offset_hz, rate):
    """iq_u8: .cu8 samples (interleaved I, Q). offset_hz: signal frequency - centre frequency.

    Returns (raw_bytes, bit_rate, complete, block_status), or None if this is not a Homerider frame.
    complete: all data bytes are there (the last block's check bytes are often cut off in direct frames).
    block_status: see _frame ('v' valid, 'r' repaired, 'x' wrong CRC, '?' unverifiable).
    """
    for chips_s, by, status in _attempts(iq_u8, offset_hz, rate):
        if len(by) >= 34 and by[2:4] == b"\x53\x22":
            n = raw_length(by[0])
            return by[:n], chips_s // 2, len(by) >= n - 2, status
    return None


def demodulated(iq_u8, offset_hz, rate):
    """What each chip rate reads in a burst, whether or not it is a Homerider frame: to report a
    burst that decode() refuses. Returns [(chips_s, bytes)], bytes being None without synchronisation."""
    return [(chips_s, by) for chips_s, by, _ in _attempts(iq_u8, offset_hz, rate, every=True)]


def _attempts(iq_u8, offset_hz, rate, every=False):
    """Yields (chips_s, raw_bytes, block_status) for each chip rate that synchronises; with every,
    also (chips_s, None, "") for one that does not."""
    raw = iq_u8.astype(np.float32) - 127.5
    x = raw[0::2] + 1j * raw[1::2]
    x = x * np.exp(-2j * np.pi * offset_hz / rate * np.arange(len(x), dtype=np.float32))
    r = int(round(rate / FS))
    m = len(x) // r * r
    y = x[:m].reshape(-1, r).mean(axis=1)
    duration = len(x) / rate
    for chips_s in ((4800, 19200) if duration > 1.2 else (19200, 4800)):
        chips = _soft(y, chips_s)
        if chips is None:
            if every:
                yield chips_s, None, ""
            continue
        yield (chips_s, *_frame(chips))


def payload(raw):
    """Strips the 2 check bytes of each block (10 bytes, then 16): 234 data bytes."""
    out, i, n = bytearray(), 0, 10
    while i < len(raw):
        out += raw[i:i + n]
        i += n + 2
        n = 16
    return bytes(out)


def read_header(raw):
    """Frame header: transmitter, meter concerned, relayed or not, transmission counter."""
    s = payload(raw)
    if len(s) < 42:
        return None
    sender = s[4:10]
    r = s[12:20]                                   # original meter address, reordered
    origin = bytes([r[0], r[3], r[2], r[5], r[4], r[7]])
    # a repeater: the usual address series or, for another series, the "relayed" bit of byte 21
    relayed = sender[:2] == REPEATER or (bool(s[21] & 1) and origin != sender)
    if not relayed and origin != sender:
        return None                                # inconsistent header (bit errors)
    return {
        "meter": origin.hex(),
        "relayed": relayed,
        "repeater": sender.hex() if relayed else None,
        "counter": s[23] >> 4,                     # high nibble: +1 at each transmission (every 12 h)
        "payload": s,
    }


def frame_type(s):
    """'daily' for the usual form (daily block of 0-3 codes), otherwise 'other'.

    'incomplete' for a frame cut short, 'unknown' for a whole frame of a length that is not read.

    Repeaters copy the whole frame; they only change bytes 4-9 (their address), 20-21 and 36-37.
    """
    if is_short(s):
        return "daily" if s[23] & 0x0F in (lora.DAILY, lora.DIEHL_DAILY) else "other"
    if read_history(s):
        return "history"
    if len(s) < 234:
        # the length byte tells a frame cut short from a whole one of a length never worked out
        return "unknown" if s and len(s) == s[0] + 1 else "incomplete"
    q = [int(c, 16) for c in s[170:194].hex()]
    return "daily" if sum(v <= 3 for v in q) >= 0.9 * len(q) else "other"


def family(s):
    """Meter family from the daily-block markers, or None if unrecognised.

    'A' modules broadcast the reading in clear in a LoRa frame; 'B' modules do not. Told apart by
    the low nibble of byte 23 and byte 24.
    """
    if len(s) < 25 or is_short(s):                 # a short frame has no family markers
        return None
    nibble, b24 = s[23] & 0x0f, s[24]
    if is_history(s):                              # only the modules without LoRa were heard sending it
        return "B" if (nibble, b24) == (5, 0x63) else None
    if nibble == 8 and b24 == 0x33:
        return "A"
    if nibble == 6 and b24 in (0x03, 0x07, 0x83, 0x87):
        return "B"
    return None


# --- combining the copies of one transmission --------------------------------------------------
# A meter's transmission reaches us up to twice: the direct frame and, ~4 s later, a verbatim copy
# relayed by a repeater. They are block-for-block identical except for the header (blocks 0-2, which
# carry the repeater's own address: bytes 4-9, 20-21, 36-37). So a block lost to a bit error in one
# copy can be taken from the other, and a reading can be recovered that neither copy alone yields.
# Weak signal costs whole blocks ('x' wrong CRC, '?' cut off), not just single bits the CRC repairs.

SHARED_BLOCK = 3   # blocks 0-2 are the header and differ between a direct frame and its relay


def _block_index(byte):
    """Index of the block holding this payload byte (block 0 is 10 bytes, the rest 16)."""
    return 0 if byte < 10 else 1 + (byte - 10) // 16


def _block_bounds(bi):
    """[start, end) of block bi in the payload (check bytes already stripped)."""
    return (0, 10) if bi == 0 else (10 + 16 * (bi - 1), 10 + 16 * bi)


def blocks_ok(status, first_byte, last_byte):
    """True if every block spanning payload bytes first_byte..last_byte is valid or repaired.

    Lets a field be trusted on its own blocks even when an unrelated block of the frame is wrong.
    """
    for bi in range(_block_index(first_byte), _block_index(last_byte) + 1):
        if bi >= len(status) or status[bi] not in "vr":
            return False
    return True


def merge(copies):
    """Combine the copies of one transmission into a single (payload, status).

    copies: an iterable of (payload, block_status) for the direct frame and/or its relayed copy.
    Each block from SHARED_BLOCK on is taken from a copy where it is valid ('v') or repaired ('r');
    the header blocks, which legitimately differ between the two copies, are kept from the longest
    copy. Returns the merged (payload, status), or None if there is no copy.
    """
    copies = [(bytes(p), s) for p, s in copies if p is not None]
    if not copies:
        return None
    base_p, base_s = max(copies, key=lambda c: len(c[1]))   # the copy with the most blocks
    out, status = bytearray(base_p), list(base_s)
    for bi in range(SHARED_BLOCK, len(status)):
        if status[bi] in "vr":
            continue
        a, b = _block_bounds(bi)
        for p, s in copies:
            if bi < len(s) and s[bi] in "vr" and len(p) >= b:
                out[a:b], status[bi] = p[a:b], s[bi]
                break
    return bytes(out), "".join(status)


# --- The application record ---------------------------------------------------------------------
# Past the header (blocks 0-2), the Homerider payload is NOT standard wM-Bus and NOT encrypted
# (wmbusmeters reports the TPL header as `not-encrypted`). Blocks 3-14 are an interleaved,
# error-protected copy of 96 application bytes:
#
#   - the 12 blocks go by pairs; a pair carries 16 application bytes as eight 16-bit words;
#   - each word is spread one bit per byte over the ODD bytes of the pair, on one bit plane:
#     bit k of the word sits in the k-th odd byte counted back from the end of the first block
#     (k = 0..7), then of the second block (k = 8..15). Plane 0 holds the last word of the pair;
#   - the EVEN bytes hold, the same way, 16 parity bits for that word (see parity()).
#
# So one corrupted byte only costs one bit to each of 8 codewords, which the parity can absorb.
# The 96 bytes of a daily frame are `02 6e 01 12`, 40 zeros, then bytes 14..64 of the LoRa frame of
# the same transmission, verbatim, then `63`. The reading is therefore complete in this frame too
# (32-bit index included), and lora.read_record() parses both.
#
# Worked out on the author's family-A meter, over three weeks: the parity holds on every word of
# every frame (1776/1776, rarer frame types included) and the record equals the LoRa bytes on every
# transmission received both ways (26/26). The interleaving and the parity are the same on the
# modules that send no LoRa frame (family B), but their 96 bytes hold another record: read_family_b().

APPLICATION_START = 42   # first payload byte of block 3
RECORD_OFFSET = 30       # application byte = LoRa byte + 30 (LoRa 14..64 -> application 44..94)

# Parity bits of each data bit of a word: a linear [32,16] code of minimum distance 8, with the
# weight distribution of the Reed-Muller code RM(2,5). Fitted on real frames (rank 16, no conflict).
_PARITY = (0xd512, 0xa925, 0x514b, 0xa196, 0x1e32, 0x3c64, 0x78c8, 0xaf8f,
           0x5f1f, 0xbd3e, 0x797d, 0xf1fa, 0xbeea, 0x23ca, 0x1a8b, 0x6b09)


def parity(word):
    """The 16 parity bits sent alongside a 16-bit data word."""
    out = 0
    for i, mask in enumerate(_PARITY):
        if (word >> i) & 1:
            out ^= mask
    return out


def _words(s, pair, even):
    """The eight 16-bit words of a pair of blocks, by bit plane: data (odd bytes) or parity (even)."""
    last = APPLICATION_START + 32 * pair + (14 if even else 15)
    return [sum(((s[last - 2 * k] >> plane) & 1) << k for k in range(8))
            | sum(((s[last + 16 - 2 * k] >> plane) & 1) << (8 + k) for k in range(8))
            for plane in range(8)]


def parity_ok(s, pair):
    """True if the eight words of this pair of blocks (0-5) all agree with their parity bits."""
    if len(s) < APPLICATION_START + 32 * (pair + 1):
        return False
    return all(parity(d) == p for d, p in zip(_words(s, pair, False), _words(s, pair, True)))


def application(s):
    """The 96 application bytes of a Homerider payload (234 bytes, from payload()), or None if cut short."""
    if len(s) < APPLICATION_START + 192:
        return None
    return b"".join(_pair_bytes(s, pair) for pair in range(6))


# --- The short frame ----------------------------------------------------------------------------
# Some modules send 138 payload bytes instead of 234 (length byte 0x89 instead of 0xe9, 9 blocks
# instead of 15): the same record without the 44 application bytes that come before it. Bytes 14..17
# of the record sit in the header, at bytes 23, 22, 25, 24 (so the low nibble of byte 23 is the
# record type, where the long frame has its family marker), and bytes 18..65 follow in three pairs
# of blocks, interleaved and protected exactly like the six of the long frame.
#
# Seen on one module, from two frames another user posted: the parity holds on the four pairs that
# could be checked, a daily frame gives the `04 00` marker and a plausible index, a frame received
# in December gives type C, month 11 and plausible daily volumes.
SHORT_LENGTH = APPLICATION_START + 96


def is_short(s):
    """True for the 138-byte form of the frame, received whole."""
    return len(s) == SHORT_LENGTH and s[0] == SHORT_LENGTH - 1


def _pair_bytes(s, pair):
    """The 16 application bytes carried by one pair of blocks."""
    out = bytearray(16)
    for plane, word in enumerate(_words(s, pair, False)):
        out[14 - 2 * plane] = word & 0xFF
        out[15 - 2 * plane] = word >> 8
    return bytes(out)


def _record(s):
    """The record of a payload, indexed like the LoRa frame (bytes 14..64 are filled), or None."""
    if is_short(s):
        return bytes(14) + bytes([s[23], s[22], s[25], s[24]]) + b"".join(_pair_bytes(s, k) for k in range(3))
    app = application(s)
    if app is None or _is_family_b(app):
        return None
    return bytes(14) + app[RECORD_OFFSET + 14:RECORD_OFFSET + 65]


def decode_daily(s):
    """The daily record of a Homerider payload: the fields of lora.read_record(), or None.

    None if the frame is cut short or carries another record type. No key is involved: this is an
    interleaving, not a cipher.
    """
    p = _record(s)
    if not p:
        return None
    # type D was only ever seen in a short frame: it is not looked for in a long one
    return lora.read_record(p) or (lora.read_diehl_record(p) if is_short(s) else None)


def record_type(s):
    """The type of the record a payload carries, as a letter ('A' daily, 'B' configuration,
    'C' monthly, 'D' daily of a Diehl module...), or None on a family-B frame, which has no such type."""
    p = _record(s)
    return f"{p[14] & 0x0F:X}" if p else None


_FAMILY_B_KINDS = (0x63, 0x65, 0x66)   # application byte 5 of the records seen; what it tells is not known


def _is_family_b(app):
    """True for the record of a module that sends no LoRa frame: `fd` in byte 6 after a known byte 5.

    Byte 0 is not looked at: `08` on most modules, `0c` or `00` on a few whose records read the same.
    """
    return app[6] == 0xFD and app[5] in _FAMILY_B_KINDS


def read_family_b(app):
    """The record of a module that sends no LoRa frame, from its 96 application bytes, or None.

    It is not the record of the LoRa modules. The index is the one at the moment of transmission,
    not at midnight, and the module counts what was used since the last two midnights of its own
    clock (little-endian, litres):
        7-10   index
        13-15  used since the midnight that started yesterday  -> index_midnight_l = index - this
        19-21  used since the midnight before that             -> day_before_l = this - the former
    The rest comes in two layouts, told apart by byte 57. `ff` there (no hour can be coded so: it
    would be more than the whole window) marks the days layout:
        29-31  used since this morning's midnight              -> yesterday_l = bytes 13-15 - this
        32-40  the three days before those (history_l)
    Otherwise the whole of yesterday is not in the frame: it shows a day later, as day_before_l. The
    record holds instead what was used over 24 hours, and how it splits between them:
        28-31  used over a 24 h window                         -> window_l
        34-57  one byte per hour of that window, oldest first  -> hourly_l (see hourly_profile)
    The window does not end at the transmission on every module: see profile_lag().
    Byte 3 (variant) is 4 on most records of the days layout and 0 on most of the other, but not on
    all (5 of 171 frames, on 5 modules): it is reported, not relied upon.

    Worked out from the internal consistency of 18 modules over five days (the two transmissions of
    a day share one midnight reference, 41/41; the references of consecutive days differ by
    day_before_l, 72/72). Never checked against a utility's figures: these modules publish none.
    """
    if app is None or len(app) < 96 or not _is_family_b(app):
        return None
    index_l = int.from_bytes(app[7:11], "little")
    since_1d = int.from_bytes(app[13:16], "little")
    since_2d = int.from_bytes(app[19:22], "little")
    if since_2d < since_1d or since_2d > index_l:
        return None
    rec = {"variant": app[3], "index_l": index_l, "since_midnight_1d_l": since_1d,
           "since_midnight_2d_l": since_2d, "index_midnight_l": index_l - since_1d,
           "day_before_l": since_2d - since_1d}
    if app[57] == 0xFF:
        today = int.from_bytes(app[29:32], "little")
        if today > since_1d:
            return None
        rec.update(today_l=today, yesterday_l=since_1d - today,
                   history_l=[int.from_bytes(app[i:i + 3], "little") for i in (32, 35, 38)])
    else:
        rec["window_l"] = int.from_bytes(app[28:32], "little")
        hourly = hourly_profile(rec["window_l"], app[34:58])
        if hourly:
            rec["hourly_l"] = hourly
    return rec


# --- The history frame ---------------------------------------------------------------------------
# A module that sends no LoRa frame also sends, every 4 days, 202 payload bytes (length byte 0xc9,
# 13 blocks): 80 application bytes in five pairs of blocks, interleaved and protected like the six
# of the reading frame. They hold the module's clock and the index at 17 midnights in a row:
#     0      fd
#     1-4    the module's clock, in seconds since 2012-01-01 (it follows the reception time to a
#            couple of minutes on the modules heard)
#     6-9    index at this morning's midnight
#     10-73  the indexes at the 16 midnights before, 4 bytes each, oldest first
#     79     53
# Checked on 25 frames from 19 modules: the indexes never go back, two frames of one module 4 days
# apart agree on every midnight they share (52/52), and each midnight is the one the reading
# frames of that module give (120/120).
HISTORY_LENGTH = APPLICATION_START + 160
HISTORY_DAYS = 16


def is_history(s):
    """True for the 202-byte form of the frame, received whole."""
    return len(s) == HISTORY_LENGTH and s[0] == HISTORY_LENGTH - 1


def read_history(s):
    """The history record of a payload, or None: {"clock_s", "midnights_l": 17 indexes, oldest first}."""
    if not is_history(s):
        return None
    app = b"".join(_pair_bytes(s, pair) for pair in range(5))
    if app[0] != 0xFD or app[79] != 0x53:
        return None
    before = [int.from_bytes(app[10 + 4 * i:14 + 4 * i], "little") for i in range(HISTORY_DAYS)]
    midnights = before + [int.from_bytes(app[6:10], "little")]
    if any(b < a for a, b in zip(midnights, midnights[1:])):
        return None                                # an index does not go back: this is something else
    return {"clock_s": int.from_bytes(app[1:5], "little"), "midnights_l": midnights}


def history_days(rec, when):
    """{date: index at the midnight that starts it} for a history record received at `when`, or None.

    The midnights are those of the module's own clock, which runs a few minutes late: a frame
    received just after midnight may still count from the day before, so it is left undated.
    """
    if when.hour == 0 and when.minute < 15:
        return None
    last = when.date()
    return {last - dt.timedelta(days=HISTORY_DAYS - k): v for k, v in enumerate(rec["midnights_l"])}


def hourly_profile(window_l, codes):
    """The litres used in each of the 24 hours of a family-B window, oldest first, or None.

    A byte is the hour's share of the window total on a log scale, share = exp((byte - 254) / 25.5),
    so about 4 % per step; 0 is an hour without water. None if the shares do not add up to the
    whole (they do within 3 % on 108 of the 110 frames this was worked out on).
    """
    shares = [math.exp((b - 254) / 25.5) if b else 0.0 for b in codes]
    if window_l and abs(sum(shares) - 1) > 0.1 or not window_l and any(shares):
        return None
    return [round(window_l * x, 1) for x in shares]


PROFILE_LAGS = (0, 1, 11)   # hours between the end of the 24 h window and the transmission


def profile_lag(used_l, hourly_l):
    """How long before its transmission a family-B profile ends, in hours, or None if it cannot be told.

    Nothing in the frame says it and it differs from one module to the next (0, 1 or 11 h on the ten
    modules it could be measured on), but it does not change on a module. Three transmissions 12 h
    apart give it: used_l, what the index gained between the first two, is the sum of the 12 hours
    of the third one's profile that cover that half-day. None unless exactly one lag fits.
    """
    tolerance = max(2.0, 0.03 * used_l)
    fits = [lag for lag in PROFILE_LAGS if abs(sum(hourly_l[lag:lag + 12]) - used_l) <= tolerance]
    return fits[0] if len(fits) == 1 else None


def decode_monthly(s):
    """The monthly record of a Homerider payload: the fields of lora.read_monthly_record(), or None."""
    p = _record(s)
    return lora.read_monthly_record(p) if p else None


# which pair of blocks (0-5) each piece of the daily record comes from: LoRa bytes 18-33, 34-49, 50-65
_READING_PAIR, _HISTORY_PAIR, _LATEST_PAIR, _COUNTER_PAIR = 3, 4, 5, 2
_FAMILY_BYTES = (23, 24)
_SHORT_HEAD = (22, 25)   # short frame: bytes 14..17 of the record, in the header


def _pair_ok(p, status, pair):
    """A pair of blocks can be trusted if its block CRCs are good or, failing that, its parity holds.

    The parity matters for the last block of a direct frame, whose check bytes are often cut off.
    """
    first = APPLICATION_START + 32 * pair
    return len(p) >= first + 32 and (blocks_ok(status, first, first + 31) or parity_ok(p, pair))


def _part_ok(p, status, pair):
    """Same question for the part of the record that pair (2-5) of a long frame carries.

    A short frame holds pairs 3-5 as its own pairs 0-2 and what it keeps of pair 2 in its header.
    """
    if not is_short(p):
        return len(p) >= APPLICATION_START + 192 and _pair_ok(p, status, pair)
    return blocks_ok(status, *_SHORT_HEAD) if pair == _COUNTER_PAIR else _pair_ok(p, status, pair - 3)


def decode_from_copies(copies):
    """Merge the copies of one transmission and decode whatever can be vouched for.

    copies: an iterable of (payload, block_status) for the direct frame and/or its relayed copy.
    Returns None if there is no copy, otherwise a dict:
        payload, status : the block-combined frame (see merge)
        frame_type      : 'daily', 'monthly' or 'other', or 'damaged' while a block is still wrong
        family          : 'A'/'B' if the family markers survived, else None
        daily           : decode_daily() if the blocks holding the reading survived, else None;
                          the fields held by other blocks are left out if those did not survive
        monthly         : decode_monthly() if all the blocks of the record survived, else None
        record_type     : record_type() if the block holding it survived, else None
        record          : bytes 14..64 of the record if all its blocks survived, else None
        family_b        : read_family_b() if the first three pairs of blocks survived, else None;
                          its hourly profile is left out if the fourth pair did not survive
        history         : read_history() if its five pairs of blocks survived, else None
        short           : True for the 138-byte form of the frame (see is_short)
    The reading decodes as soon as its own blocks are intact, even if an unrelated block is not.
    """
    merged = merge(copies)
    if merged is None:
        return None
    p, s = merged
    short = is_short(p)
    # the record type of a short frame is in its header: no reading without that block
    typed = not short or _part_ok(p, s, _COUNTER_PAIR)
    daily = decode_daily(p) if typed and _part_ok(p, s, _READING_PAIR) else None
    if daily:
        for key, pair in (("counter", _COUNTER_PAIR), ("temperature_history_dc", _HISTORY_PAIR),
                          ("temperature_dc", _LATEST_PAIR)):
            if not _part_ok(p, s, pair):
                daily.pop(key, None)                 # a record of type D holds no temperature
    # the monthly record fills LoRa bytes 14-64: every pair of blocks from the counter's to the last
    whole = all(_part_ok(p, s, pair) for pair in range(_COUNTER_PAIR, 6))
    monthly = decode_monthly(p) if whole else None
    # the family-B record sits in application bytes 0-40: the first three pairs of blocks
    head = not short and len(p) >= APPLICATION_START + 192 and all(_pair_ok(p, s, pair) for pair in range(3))
    family_b = read_family_b(application(p)) if head else None
    # ... except the hourly profile, which runs on to byte 57: its last ten hours are in the fourth pair
    if family_b and "hourly_l" in family_b and not _pair_ok(p, s, 3):
        del family_b["hourly_l"]
    history = read_history(p) if is_history(p) and all(_pair_ok(p, s, pair) for pair in range(5)) else None
    if s.count("x"):
        ftype = "damaged"
    else:
        ftype = "monthly" if monthly else frame_type(p)
    if ftype == "daily" and short and not daily and typed and _part_ok(p, s, _READING_PAIR):
        ftype = "other"                              # the type of a daily record, but not its content
    # the type sits with the transmission counter; the whole record is only handed over if every
    # block of it survived, for a type that is not read to be reported as it is
    rtype = record_type(p) if _part_ok(p, s, _COUNTER_PAIR) and (short or len(p) >= APPLICATION_START + 192) else None
    return {
        "payload": p,
        "status": s,
        "frame_type": ftype,
        # a record that is read proves the family, whatever the header marker says
        "family": (family(p) if blocks_ok(s, *_FAMILY_BYTES) else None) or ("B" if family_b else None),
        "daily": daily,
        "monthly": monthly,
        "family_b": family_b,
        "history": history,
        "short": short,
        "record_type": rtype,
        "record": _record(p)[14:65] if rtype and whole else None,
    }


def track_profile_lag(known, t, index_l, hourly_l):
    """Feed one transmission (time in seconds, index, profile) to the lag being learnt; returns the lag.

    known is {"seen": [], "lag_h": None} to start with, and is updated in place. The lag is set by
    the first three transmissions 12 h apart that single one out (see profile_lag) and kept from then
    on, since most days cannot tell the lags apart; it is dropped if a later day says otherwise.
    """
    seen = known["seen"]
    if len(seen) == 2 and half_day(seen[0][0], seen[1][0]) and half_day(seen[1][0], t):
        lag = profile_lag(seen[1][1] - seen[0][1], hourly_l)
        if lag is not None:
            known["lag_h"] = lag if known["lag_h"] in (None, lag) else None
    known["seen"] = (seen + [[t, index_l]])[-2:]
    return known["lag_h"]


def half_day(t1, t2):
    """True if two transmission times (seconds) are the 12 h apart of two in a row."""
    return abs(t2 - t1 - 12 * 3600) <= 900
