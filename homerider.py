"""Homerider frame decoding (Birdz / Itron Cyble G3-ITR): wM-Bus EN 13757-4, manufacturer code HRS.

Meters: mode R2, 4.8 kchips/s Manchester (2.4 kbit/s) around 868.09 MHz, 263-byte raw frames.
Repeaters: same format at 19.2 kchips/s around 868.43-868.56 MHz; they copy the relayed meter's header.
"""
import numpy as np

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
            continue
        by, status = _frame(chips)
        if len(by) >= 34 and by[2:4] == b"\x53\x22":
            n = raw_length(by[0])
            return by[:n], chips_s // 2, len(by) >= n - 2, status
    return None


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
    relayed = sender[:2] == REPEATER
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

    Repeaters copy the whole frame; they only change bytes 4-9 (their address), 20-21 and 36-37.
    """
    if len(s) < 234:
        return "incomplete"
    q = [int(c, 16) for c in s[170:194].hex()]
    return "daily" if sum(v <= 3 for v in q) >= 0.9 * len(q) else "other"


def family(s):
    """Meter family from the daily-block markers, or None if unrecognised.

    'A' modules broadcast the reading in clear in a LoRa frame; 'B' modules do not. Told apart by
    the low nibble of byte 23 and byte 24.
    """
    if len(s) < 25:
        return None
    nibble, b24 = s[23] & 0x0f, s[24]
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


# --- Proprietary daily-record decoding --------------------------------------------------------
# The Homerider daily record is NOT standard wM-Bus and NOT encrypted (wmbusmeters reports the TPL
# header as `not-encrypted`): it is a proprietary *bit-plane interleaving*. Each measurement is
# stored one bit per byte, at a FIXED bit position, spread across two 8-byte runs of odd offsets;
# several fields share the same bytes on different bit planes. This was reverse-engineered on the
# author's family-A meter and verified against the clear LoRa reading — index, consumption,
# temperature and the night figures all reconstruct exactly on every jointly-captured reading
# (17/17 over a ~3-week window). The container is
# believed to be fleet-wide (same format across meters, only the values differ); confirm on others.
#
#   run 1: bit k -> byte 153-2k (k=0..7)        run 2: bit k -> byte 169-2k (k=0..7, i.e. 169..155)
#     bit 0 of each byte : daily-event time, seconds after midnight          (run1=low8, run2=+6)
#     bit 1 of each byte : 2-day consumption (= index[J]-index[J-2]), litres (run1=low8, run2=+3)
#     bit 3 (run 2)      : yesterday's consumption, litres  (+ bits 8/9 at byte 144/142, bit 2)
#     bit 5 of each byte : water index at midnight, litres  (run1=low8, run2=high8 -> low 16 bits)
#   temperature (0.1 degC): bit 5 of bytes 185..175, low 6 bits | 0x40

def _run1(s, plane):
    return sum(((s[153 - 2 * k] >> plane) & 1) << k for k in range(8))


def _run2(s, plane, nbits):
    return sum(((s[169 - 2 * k] >> plane) & 1) << k for k in range(nbits))


def decode_daily(s):
    """Decode the proprietary daily record from a Homerider payload (234 bytes, from payload()).

    Returns a dict, or None if the frame is too short. Keys:
      index16        : LOW 16 BITS of the midnight water index, in litres. It wraps every 65536 L
                       (~4 months at typical use); anchor it with a known reading — or, on a
                       family-A meter, with the LoRa frame — to recover the absolute index.
      yesterday_l    : consumption of the previous day, in litres.
      temperature_dc : temperature in 0.1 degC (valid ~6.4-12.8 degC; higher bits not yet located).
      consumption_2d_l : consumption over the last two days (= index[J]-index[J-2], = yesterday +
                       the day before), in litres. Matches the LoRa frame's own value on every
                       jointly-captured reading (17/17).
      night_time_s   : a daily-event time, in seconds after midnight (~02:xx; exact meaning unconfirmed).

    Reverse-engineered and verified on the author's family-A meter; EXPERIMENTAL on other meters.
    This is a bit-plane encoding, not a cipher: no key is involved.
    """
    if len(s) < 186:
        return None
    return {
        "index16": _run1(s, 5) | (_run2(s, 5, 8) << 8),
        "yesterday_l": _run2(s, 3, 8) | (((s[144] >> 2) & 1) << 8) | (((s[142] >> 2) & 1) << 9),
        "temperature_dc": sum(((s[185 - 2 * k] >> 5) & 1) << k for k in range(6)) | 0x40,
        "consumption_2d_l": _run1(s, 1) | (_run2(s, 1, 3) << 8),
        "night_time_s": _run1(s, 0) | (_run2(s, 0, 6) << 8),
    }


# bytes each piece of information needs, to decide field by field what survived the combining
_FAMILY_BYTES = (23, 24)
_DAILY_BYTES = (139, 185)   # the bit-plane runs and the temperature bytes


def decode_from_copies(copies):
    """Merge the copies of one transmission and decode whatever the block CRCs vouch for.

    copies: an iterable of (payload, block_status) for the direct frame and/or its relayed copy.
    Returns None if there is no copy, otherwise a dict:
        payload, status : the block-combined frame (see merge)
        frame_type      : from the merged frame, or 'damaged' while a block is still wrong
        family          : 'A'/'B' if the family markers survived, else None
        daily           : decode_daily() if the daily-record blocks survived, else None
    The daily record decodes as soon as its own blocks are intact, even if an unrelated block is not.
    """
    merged = merge(copies)
    if merged is None:
        return None
    p, s = merged
    return {
        "payload": p,
        "status": s,
        "frame_type": frame_type(p) if s.count("x") == 0 else "damaged",
        "family": family(p) if blocks_ok(s, *_FAMILY_BYTES) else None,
        "daily": decode_daily(p) if blocks_ok(s, *_DAILY_BYTES) else None,
    }
