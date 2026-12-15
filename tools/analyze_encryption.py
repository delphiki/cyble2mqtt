#!/usr/bin/env python3
"""Look for a way to read the index of a Homerider meter whose frame is not in clear.

Goal: help the community decode their own meter. Two cases exist.

  * Family A (like the author's meter): the index is IN CLEAR in a LoRa frame sent ~30 s before
    each Homerider frame. cyble2mqtt already reads it, nothing to search for.
  * Family B: no LoRa frame. The index is almost certainly in the "daily block" of the Homerider
    frame (bytes 170-201 of the payload), scrambled or encrypted. Without the key you cannot break
    real encryption; the only realistic path is a known-plaintext attack: gather, over several
    weeks, pairs of (daily frame, index published by the utility) and look for the transformation
    that links them.

This script does both: it describes what it observes, and when given the published indexes it runs
the known-plaintext battery of tests. It only needs Python 3; the `cryptography` library is used if
present, otherwise the AES tests are skipped.

Usage:
    python3 analyze_encryption.py frames.jsonl [readings.json]

  frames.jsonl   : produced by cyble2mqtt in /data (one JSON line per frame, "hex" field).
                   Falls back to the web interface's homerider_cache.jsonl.
  readings.json  : {"2026-11-27": 554447, ...} = index IN LITRES at midnight, read from your water
                   utility's website, for the captured days. This is the ground truth. The more
                   days, the better (aim for 2 to 4 weeks).

Nothing is sent anywhere; all computation is local.
"""
import collections
import datetime as dt
import json
import math
import sys

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False


# --- frame loading ----------------------------------------------------------------------------
def payload(raw):
    """Strips the 2 check bytes of each block (10 then 16): 234 payload bytes."""
    out, i, n = bytearray(), 0, 10
    while i < len(raw):
        out += raw[i:i + n]
        i += n + 2
        n = 16
    return bytes(out)


def load(path):
    """Returns a list of {date, time, meter, relayed, s(=234-byte payload), family}."""
    out, seen = [], set()
    for line in open(path):
        line = line.strip()
        if not line:
            continue
        o = json.loads(line)
        hexs = o.get("hex") or (o.get("hr") or {}).get("octets")
        if not hexs:
            continue
        raw = bytes.fromhex(hexs)
        s = raw if len(raw) == 234 else payload(raw)
        if len(s) < 234 or s[2:4] != b"\x53\x22":
            continue
        r = s[12:20]
        origin = bytes([r[0], r[3], r[2], r[5], r[4], r[7]]).hex()
        relayed = s[4:6] == b"\x18\xca"
        if not relayed and origin != s[4:10].hex():
            continue
        when = o.get("t") or o.get("time")
        t = dt.datetime.fromisoformat(when) if when else None
        key = (t, origin)
        if key in seen:
            continue
        seen.add(key)
        fam = ("A" if s[23] & 15 == 8 and s[24] == 0x33
               else "B" if s[23] & 15 == 6 and (s[24] & 0x7B) == 0x03 else "?")
        out.append({"t": t, "date": t.date() if t else None, "meter": origin,
                    "relayed": relayed, "s": s, "family": fam})
    return out


# --- helpers ----------------------------------------------------------------------------------
def entropy(data):
    c = collections.Counter(data)
    n = len(data)
    return -sum(v / n * math.log2(v / n) for v in c.values()) if n else 0.0


def bits_of(data):
    return [(b >> k) & 1 for b in data for k in range(7, -1, -1)]


def daily_block(s):
    """The daily part, frozen at midnight, that carries the reading for family B: bytes 170-201."""
    return s[170:202]


# --- report on a family-A frame (index already in clear via LoRa) -----------------------------
def report_family_a(frames):
    a = [x for x in frames if x["family"] == "A"]
    if not a:
        return
    meters = {x["meter"] for x in a}
    print(f"\n== Family A: {len(a)} frames, {len(meters)} meter(s)")
    print("   The index of these meters is IN CLEAR in their LoRa frame (sent ~30 s before).")
    print("   cyble2mqtt already reads it: no decryption needed.")


# --- family-B analysis ------------------------------------------------------------------------
def structure_family_b(frames):
    b = [x for x in frames if x["family"] == "B"]
    if not b:
        print("\n== Family B: no frames. (Nothing to decrypt.)")
        return []
    per_meter = collections.defaultdict(dict)
    for x in b:
        per_meter[x["meter"]].setdefault(x["date"], daily_block(x["s"]))
    blocks = [blk for days in per_meter.values() for blk in days.values()]
    uniq = {bytes(blk) for blk in blocks}
    ent = sum(entropy(blk) for blk in uniq) / len(uniq)
    print(f"\n== Family B: {len(b)} frames, {len(per_meter)} meter(s), "
          f"{len(uniq)} distinct daily blocks")
    print(f"   Daily block (bytes 170-201): entropy {ent:.2f} bits/byte "
          f"({'close to 8 = strong encryption' if ent > 7 else 'low = structured data, not noise'}).")
    # fixed part / changing part, per meter
    fixed, changing = [], []
    for days in per_meter.values():
        if len(days) < 2:
            continue
        vals = [int.from_bytes(days[d], "big") for d in sorted(days)]
        orx = 0
        for u, v in zip(vals, vals[1:]):
            orx |= u ^ v
        used = 0
        for v in vals:
            used |= v
        changing.append(bin(orx).count("1"))
        fixed.append(bin(used & ~orx).count("1"))
    if changing:
        print(f"   Per meter: ~{round(sum(fixed) / len(fixed))} fixed bits (module constants) "
              f"and ~{round(sum(changing) / len(changing))} bits that change every day.")
        # entropy of the changing bits only: close to 8 = encrypted, low = simple code
        var_bits = []
        orx = 0
        for days in per_meter.values():
            if len(days) < 2:
                continue
            vals = [int.from_bytes(days[d], "big") for d in sorted(days)]
            for u, v in zip(vals, vals[1:]):
                orx |= u ^ v
        positions = [k for k in range(256) if orx >> k & 1]
        if positions:
            packed = bytearray()
            for blk in uniq:
                v = int.from_bytes(blk, "big")
                bitstr = [(v >> k) & 1 for k in positions]
                for i in range(0, len(bitstr) - 7, 8):
                    packed.append(sum(bitstr[i + j] << (7 - j) for j in range(8)))
            e = entropy(packed)
            print(f"   Changing bits only: entropy {e:.2f} bits/byte "
                  f"({'close to 8 = the payload is genuinely encrypted' if e > 7 else 'structured = simple encoding, not encryption'}).")
    _weakness_checks(per_meter)
    return per_meter


def _weakness_checks(per_meter):
    """Classic encryption weaknesses, without any ground truth. Finding one = hope."""
    import itertools
    hd = lambda a, b: bin(int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).count("1")
    blocks = [bytes(blk) for days in per_meter.values() for blk in days.values()]
    if len(blocks) < 4:
        return
    print("   Weakness tests (no key):")
    # 1) ECB: identical 8-byte blocks or sub-blocks (reveals repeated plaintext)
    dup = len(blocks) - len(set(blocks))
    sub = collections.Counter(bytes(b[i:i + 8]) for b in blocks for i in range(0, len(b) - 7, 8))
    ecb = sum(1 for k, v in sub.items() if v > 1 and any(k))
    print(f"     ECB: {dup} identical block(s), {ecb} repeated 8-byte sub-block(s) "
          f"-> {'LEAD (repeated plaintext visible)' if dup or ecb else 'nothing (no ECB mode)'}")
    # 2) two-time-pad: keystream reused between meters on the same day
    susp = 0
    pairs = 0
    ms = {m: days for m, days in per_meter.items() if len(days) >= 2}
    for a, b in itertools.combinations(ms, 2):
        common = sorted(set(ms[a]) & set(ms[b]))
        if len(common) < 2:
            continue
        pairs += 1
        xors = [bytes(x ^ y for x, y in zip(ms[a][d], ms[b][d])) for d in common]
        if min(hd(xors[0], xors[k]) for k in range(1, len(xors))) < 20:
            susp += 1
    if pairs:
        print(f"     Shared keystream: {susp}/{pairs} suspicious meter pairs "
              f"-> {'LEAD (breakable two-time-pad)' if susp else 'nothing (per-meter keystream)'}")
    # 3) avalanche: weight of the day-to-day XOR (0 = fixed keystream, half the bits = block cipher)
    wts = [hd(ms[m][u], ms[m][v]) for m in ms for u, v in zip(sorted(ms[m]), sorted(ms[m])[1:])]
    if wts:
        med = sorted(wts)[len(wts) // 2]
        print(f"     Day-to-day avalanche: {med} bits change -> "
              f"{'fixed keystream, LEAD' if med < 8 else 'avalanche = real block cipher'}")


# --- known-plaintext attack (if we have the published indexes) --------------------------------
def known_plaintext(per_meter, readings):
    """readings: {date -> index in litres}. Looks for a relation between block and index."""
    print("\n== Known-plaintext attack (published indexes provided)")
    pairs = []
    for meter, days in per_meter.items():
        for d, blk in days.items():
            if d in readings:
                pairs.append((meter, d, blk, readings[d]))
    print(f"   {len(pairs)} usable (frame, published index) pair(s).")
    if len(pairs) < 3:
        print("   Too few to conclude: keep capturing and reading the index every day.")
        return
    found = False
    days_per_meter = max((len(d) for d in per_meter.values()), default=0)
    if days_per_meter < 8:
        print(f"   WARNING: at best {days_per_meter} days for one meter. Below ~10 days,")
        print("   a correlation can appear by pure chance. Treat the LEADS below as unconfirmed")
        print("   until they hold over more days.")

    # 1) index (or a simple function of it) present as-is at some byte position
    print("   [1] Searching for the index in clear (all offsets, LE/BE, 2-4 bytes, L/daL/dL)...")
    for width in (2, 3, 4):
        for order in ("little", "big"):
            for unit, lab in ((1, "L"), (10, "daL"), (0.1, "dL")):
                ok = []
                for meter, d, blk, idx in pairs:
                    target = round(idx / unit)
                    hit = any(int.from_bytes(blk[i:i + width], order) == target
                              for i in range(len(blk) - width + 1))
                    ok.append(hit)
                if sum(ok) >= max(3, 0.8 * len(ok)):
                    print(f"       LEAD: index in {lab}, {width} bytes {order}-endian "
                          f"({sum(ok)}/{len(ok)} frames).")
                    found = True

    # 2) field whose day-to-day change tracks CONSUMPTION (= index delta).
    #    Consumption is not monotonic: a field that follows it by chance is far less likely than a
    #    simply increasing one. We only accept a position consistent across SEVERAL meters, to rule
    #    out coincidences.
    print("   [2] Field whose daily change tracks consumption (across >=2 meters)...")
    votes = collections.Counter()
    eligible = 0
    for meter, days in per_meter.items():
        ds = sorted(d for d in days if d in readings)
        if len(ds) < 6:
            continue
        cons = [readings[ds[i + 1]] - readings[ds[i]] for i in range(len(ds) - 1)]
        if len(set(cons)) < 3:
            continue
        eligible += 1
        for width, order in ((2, "little"), (2, "big"), (1, "x")):
            for pos in range(32 - width + 1):
                vals = [int.from_bytes(days[d][pos:pos + width], "little" if order == "little" else "big")
                        for d in ds]
                dv = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
                if _spearman(_ranks(dv), _ranks(cons)) >= 0.9:
                    votes[(170 + pos, width, order)] += 1
    for (pos, width, order), n in votes.most_common():
        if n >= max(2, 0.5 * eligible):
            print(f"       LEAD: byte {pos} ({width} B {order}) tracks consumption on {n}/{eligible} meters.")
            found = True
    if eligible and not found:
        print(f"       Nothing consistent across {eligible} usable meter(s).")

    # 3) XOR keystream: if cipher = plaintext XOR K(date), do two meters on the same day share a
    #    constant difference? (test for a common per-date keystream)
    print("   [3] Common per-date keystream (two meters, same day)...")
    by_date = collections.defaultdict(list)
    for meter, d, blk, idx in pairs:
        by_date[d].append((meter, blk, idx))
    shared = 0
    for d, lst in by_date.items():
        if len(lst) >= 2:
            shared += 1
    if shared:
        print(f"       {shared} day(s) with >=2 meters: a common XOR keystream would make the "
              "block difference independent of the date. (Manual follow-up needed.)")
    else:
        print("       Not yet 2 meters on the same day; a wider capture is needed.")

    # 4) Diehl/PRIOS scheme: keyless 32-bit LFSR, broken by wmbusmeters (see file header).
    #    It is THE most common keyless wM-Bus scrambling; worth trying first.
    print("   [4] Diehl/PRIOS scrambling (32-bit LFSR, known default keys)...")
    # a real Diehl scheme makes the 0x4B marker appear on ALMOST ALL frames for a single
    # key+seed combination; a lone success is a coincidence (1 chance in 256).
    combo = collections.Counter()
    for meter, d, blk, idx in pairs:
        for ci, out in enumerate(_diehl_lfsr_block(blk)):
            if out and out[0] == 0x4B:
                combo[ci] += 1
    best = max(combo.values()) if combo else 0
    if best >= max(4, 0.8 * len(pairs)):
        print(f"       STRONG LEAD: PRIOS marker 0x4B on {best}/{len(pairs)} frames -> Diehl scheme, "
              "use wmbusmeters (izar driver).")
        found = True
    else:
        print(f"       PRIOS marker on at best {best}/{len(pairs)} frames (chance): "
              "this is not Diehl/PRIOS scrambling.")

    # 5) AES with candidate keys: does the output become structured?
    if HAS_CRYPTO:
        print("   [5] AES decryption with candidate keys (output entropy)...")
        base = entropy(b"".join(blk for _, _, blk, _ in pairs))
        best = _aes_trials(pairs)
        print(f"       Raw block entropy {base:.2f}. Best candidate key: "
              f"{best[1]:.2f} bits/byte ({best[0]}).")
        if best[1] < base - 0.5:
            print("       -> more structured output: LEAD worth pursuing with this key.")
        else:
            print("       -> no candidate key structures the output (plain AES ruled out).")
    else:
        print("   [5] AES skipped (pip install cryptography to enable it).")

    if not found:
        print("\n   Verdict: none of the keyless attacks work. The reading is encrypted.")
        print("   Remaining paths, outside this script:")
        print("     - ask your utility (Birdz / your local authority) for YOUR meter's wM-Bus key;")
        print("       it only unlocks your own meter, but it is the surest path;")
        print("     - wmbusmeters (github.com/wmbusmeters/wmbusmeters): if a HomeRider driver ever")
        print("       appears, it will go there; see issue #2069 to coordinate with others;")
        print("     - pool (frame, published index) pairs from several meters on the same network:")
        print("       the container (block format) is common to the whole fleet, only the payload")
        print("       is encrypted; with enough data one can at least identify the algorithm, if")
        print("       not the key.")


# --- Diehl/PRIOS scrambling (32-bit LFSR, wmbusmeters implementation, GPL-3.0) -----------------
# Reproduces src/manufacturer_specificities.cc from wmbusmeters (Jacek Tomasiak, Vincent Privat).
# Original reverse-engineering method: Erwan Martin, https://zewaren.net/wmbus-izar-meter.html
_PRIOS_KEYS = (0xDFD109E8, 0xB71F0AE8)   # convertKey of the two default PRIOS keys


def _diehl_lfsr(raw, key, seeds):
    key &= 0xFFFFFFFF
    for off in seeds:
        if off + 4 <= len(raw):
            key = (key ^ int.from_bytes(raw[off:off + 4], "big")) & 0xFFFFFFFF
    size = len(raw) - 15
    if size <= 0:
        return b""
    out = bytearray(size)
    for i in range(size):
        for _ in range(8):
            bit = ((key >> 1) & 1) ^ ((key >> 2) & 1) ^ ((key >> 11) & 1) ^ ((key >> 31) & 1)
            key = ((key << 1) | bit) & 0xFFFFFFFF
        out[i] = raw[i + 15] ^ (key & 0xFF)
    return bytes(out)


def _diehl_lfsr_block(blk):
    """Tries the Diehl LFSR on a block, with both default keys and several plausible seeds."""
    for key in _PRIOS_KEYS:
        for seeds in ([2, 6, 10], [], [0, 4, 8]):
            yield _diehl_lfsr(blk, key, seeds)


def _ranks(v):
    order = sorted(range(len(v)), key=lambda i: v[i])
    r = [0] * len(v)
    for j, i in enumerate(order):
        r[i] = j
    return r


def _spearman(a, b):
    n = len(a)
    ma, mb = sum(a) / n, sum(b) / n
    sa = sum((x - ma) ** 2 for x in a) ** 0.5
    sb = sum((y - mb) ** 2 for y in b) ** 0.5
    return abs(sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)) if sa and sb else 0.0


def _aes_trials(pairs):
    base_blocks = [bytes(blk) for _, _, blk, _ in pairs][:40]
    best = ("none", 9.0)
    for meter, d, blk, idx in pairs[:1]:
        a = bytes.fromhex(meter)
    for name, key in {
        "zero key": bytes(16),
        "address x2": None,                # depends on the meter, handled below
        "0x22 x16": bytes([0x22] * 16),
    }.items():
        outs = []
        for (meter, d, blk, idx) in pairs[:40]:
            k = key if key else (bytes.fromhex(meter) + bytes.fromhex(meter))[:16]
            data = bytes(blk[:32])
            try:
                c = Cipher(algorithms.AES(k), modes.ECB()).decryptor()
                outs.append(c.update(data) + c.finalize())
            except Exception:
                pass
        if outs:
            e = entropy(b"".join(outs))
            if e < best[1]:
                best = (name, e)
    return best


# --- bit-plane attack (the one that actually works on Homerider) ------------------------------
def bitplane_attack(frames, readings):
    """Look for the index stored *bit-sliced*: one bit per byte at a FIXED bit plane, spread over
    the frame. This is how the author's Homerider daily record is really encoded -- not a cipher,
    a bit interleaving -- which is why the byte/word searches above find nothing. Using the
    published index as known plaintext, we match each index bit to a (byte, bit) of the frame that
    agrees on every captured day, then verify the reconstruction.
    """
    print("\n== Bit-plane attack (index stored one bit per byte?)")
    per = collections.defaultdict(dict)
    for x in frames:
        if x["date"] in readings:
            per[x["meter"]].setdefault(x["date"], x["s"])
    any_meter = False
    for meter, days in per.items():
        ds = sorted(days)
        if len(ds) < 10:
            print(f"   meter {meter}: {len(ds)} day(s) with a published index; need ~10+ to be sure.")
            continue
        any_meter = True
        idx = [readings[d] for d in ds]
        s = [days[d] for d in ds]
        n = len(ds)
        layout = {}
        for i in range(24):
            tgt = [(v >> i) & 1 for v in idx]
            if not 2 <= sum(tgt) <= n - 2:          # constant bit: cannot be located from this data
                continue
            for byte in range(len(s[0])):
                hit = None
                for pos in range(8):
                    ag = sum(((s[d][byte] >> pos) & 1) == tgt[d] for d in range(n))
                    if ag == n or ag == 0:
                        hit = (byte, pos, ag == n)
                        break
                if hit:
                    layout[i] = hit
                    break
        if len(layout) < 8:
            print(f"   meter {meter}: only {len(layout)} index bit(s) line up -> no bit-plane layout.")
            continue
        print(f"   meter {meter}: LEAD -- {len(layout)} low index bits are bit-sliced in the frame:")
        for i in sorted(layout):
            b, p, same = layout[i]
            print(f"       index bit {i:2d} = byte {b}.bit {p}{'' if same else '  (inverted)'}")
        mask = 0
        for i in layout:
            mask |= 1 << i
        good = 0
        for d in range(n):
            v = 0
            for i, (b, p, same) in layout.items():
                bit = (s[d][b] >> p) & 1
                v |= (bit if same else bit ^ 1) << i
            good += (idx[d] & mask) == v
        print(f"       reconstruction of those bits: {good}/{n} days exact -> "
              f"{'CONFIRMED: bit-plane encoding, NOT encryption. Read the index directly.' if good == n else 'partial, keep capturing.'}")
    if not any_meter:
        print("   Not enough days yet; capture ~2+ weeks with the published index each day.")


# --- main -------------------------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    frames = load(sys.argv[1])
    if not frames:
        sys.exit("No valid Homerider frame in " + sys.argv[1])
    print(f"{len(frames)} frames loaded "
          f"({sum(x['family'] == 'A' for x in frames)} family A, "
          f"{sum(x['family'] == 'B' for x in frames)} family B, "
          f"{sum(x['family'] == '?' for x in frames)} undetermined).")
    report_family_a(frames)
    per_meter = structure_family_b(frames)
    readings = {}
    if len(sys.argv) > 2:
        raw = json.load(open(sys.argv[2]))
        for k, v in raw.items():
            try:
                readings[dt.date.fromisoformat(k)] = int(v)
            except (ValueError, TypeError):
                pass
    if readings:
        if per_meter:
            known_plaintext(per_meter, readings)
        bitplane_attack(frames, readings)        # the attack that actually breaks Homerider
    elif per_meter:
        print("\n   Provide the published indexes (readings.json) to run the known-plaintext attack.")


if __name__ == "__main__":
    main()
