#!/usr/bin/env python3
"""Check what cyble2mqtt decodes from your own frames, and compare it with your utility's figures.

Nothing in the Homerider or LoRa frames is encrypted (see the README): this tool runs the very
decoder cyble2mqtt uses over a frames.jsonl and shows, day by day, the index it reads. Given the
indexes your water utility publishes, it also says on how many days the two agree to the litre:
that is the check the decoding of the author's meter rests on, and the one missing for the modules
that send no LoRa frame (family B).

Usage:
    python3 tools/check_decoding.py frames.jsonl [readings.json]

  frames.jsonl   : written by cyble2mqtt in its data directory (one JSON line per frame).
  readings.json  : {"2026-11-27": 554447, ...}, the index IN LITRES at midnight (the start of that
                   day), read from your utility's website. The more days, the stronger the check.

Which midnight a frame speaks of:
  * family A (LoRa, or the same record in the Homerider frame): the midnight of the day it is sent;
  * family B: the index when it transmits, less what was used since the midnight that started
    yesterday; on the variant that has it, less what was used since this morning's midnight too.

Nothing is sent anywhere; all computation is local.
"""
import collections
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import homerider  # noqa: E402
import lora  # noqa: E402


def read_frames(path):
    """One (time, kind, content) per line of frames.jsonl that could be parsed.

    kind is 'lora reading', 'lora monthly', 'lora other', or the Homerider frame type ('daily',
    'monthly', 'other', 'damaged', 'incomplete', 'unknown'); content is what decode gave for it.
    """
    out = []
    with open(path) as f:
        for line in f:
            try:
                row = json.loads(line)
                when = dt.datetime.fromisoformat(row["t"])
                frame = bytes.fromhex(row["hex"])
            except (ValueError, KeyError, TypeError):
                continue
            if row.get("path") == "lora":
                reading, monthly = lora.read_reading(frame), lora.read_monthly(frame)
                kind = "lora reading" if reading else "lora monthly" if monthly else "lora other"
                out.append((when, kind, {"daily": reading, "monthly": monthly, "family_b": None, "family": None}))
                continue
            info = homerider.decode_from_copies([(homerider.payload(frame), row.get("blocks") or "")])
            if info:
                out.append((when, info["frame_type"], info))
    return out


def report(path, readings=None, out=sys.stdout):
    """Prints the day-by-day report and returns its figures.

    readings: {date: index in litres at that midnight}, or None. Returns a dict: family ('A', 'B' or
    None), kinds (frames of each kind), days ({date: index decoded for that midnight}), disagree
    ([(date, LoRa index, Homerider index)]), and against the readings: checked, exact, mismatches
    ([(date, decoded, published)]).
    """
    frames = read_frames(path)
    kinds = collections.Counter(kind for _, kind, _ in frames)
    from_lora, from_homerider, from_b, months = {}, {}, {}, {}
    families = collections.Counter()
    for when, kind, info in frames:
        day = when.date()
        if kind == "lora reading":
            from_lora[day] = info["daily"]["index_l"]
            families["A"] += 1
        elif info["daily"]:
            from_homerider[day] = info["daily"]["index_l"]
        if info["family"]:
            families[info["family"]] += 1
        rec = info["family_b"]
        # like the statistics: just after midnight the module's clock may still be on the day before
        if rec and when.hour * 60 + when.minute >= 15:
            families["B"] += 1
            from_b[day - dt.timedelta(days=1)] = rec["index_midnight_l"]
            if "today_l" in rec:
                from_b[day] = rec["index_l"] - rec["today_l"]
        if info["monthly"]:
            table = lora.month_table(info["monthly"], day)
            months[table["month"]] = table
    family = families.most_common(1)[0][0] if families else None
    days = {**from_b, **from_homerider, **from_lora}             # the LoRa reading wins where both exist
    disagree = [(d, from_lora[d], from_homerider[d]) for d in sorted(from_lora)
                if d in from_homerider and from_homerider[d] != from_lora[d]]

    def say(*a):
        print(*a, file=out)

    say(f"{len(frames)} frames: " + (", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "none"))
    say({"A": "Family A: the reading is the index at the midnight of the day it is sent.",
         "B": "Family B: no reading at midnight; the midnights below are worked out from the index at each "
              "transmission.", None: "No reading could be decoded."}[family])
    readings = readings or {}
    mismatches, checked = [], 0
    if days:
        say(f"\n{'midnight of':<12} {'LoRa':>10} {'Homerider':>10} {'published':>10}")
    for d in sorted(days):
        hr = from_homerider.get(d, from_b.get(d))
        published = readings.get(d)
        note = ""
        if published is not None:
            checked += 1
            if published != days[d]:
                mismatches.append((d, days[d], published))
                note = f"  differs by {days[d] - published:+d} L"
        if d in from_lora and d in from_homerider and from_lora[d] != from_homerider[d]:
            note += "  LoRa and Homerider differ"
        cell = lambda v: "-" if v is None else str(v)            # noqa: E731
        say(f"{d.isoformat():<12} {cell(from_lora.get(d)):>10} {cell(hr):>10} {cell(published):>10}{note}")
    for month in sorted(months):
        say(f"\nmonthly frame {month}: {months[month]['total_l']} L over {len(months[month]['daily_l'])} days")
    if from_lora and from_homerider:
        both = sum(1 for d in from_lora if d in from_homerider)
        say(f"\nLoRa and Homerider give the same index on {both - len(disagree)}/{both} days heard both ways.")
    exact = checked - len(mismatches)
    if readings:
        say(f"\nPublished readings: {exact}/{checked} days exact to the litre"
            + ("." if checked else " (no day in common with the frames)."))
        if family == "B" and checked:
            say("Family B has never been checked against a utility: please report this result, whatever it is.")
    return {"family": family, "kinds": kinds, "days": days, "disagree": disagree,
            "checked": checked, "exact": exact, "mismatches": mismatches}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    readings = None
    if len(sys.argv) > 2:
        readings = {}
        with open(sys.argv[2]) as f:
            published = json.load(f)
        for k, v in published.items():
            try:
                readings[dt.date.fromisoformat(k)] = int(v)
            except (ValueError, TypeError):
                pass
    report(sys.argv[1], readings)


if __name__ == "__main__":
    main()
