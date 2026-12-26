# Frame reference

What an Itron Cyble G3-ITR module (Homerider / Birdz, 868 MHz) puts on the air, family by family and frame
by frame, with the position of each piece of data. The [README](README.md) explains how to use cyble2mqtt;
this page is the map of the bytes.

None of this comes from a manufacturer's document: it was worked out from captured frames. Each field
therefore carries a level of confidence:

| Mark | Meaning |
|---|---|
| **verified** | checked against the utility's published figures, to the litre |
| **consistent** | never compared with an outside figure, but holds against the other fields and frames every time it could be tested |
| **likely** | fits what was seen, on too few cases to be sure |
| **unknown** | varies, means nothing known |

The last column of the tables says whether cyble2mqtt reads the field (`read`) or leaves it alone (`–`).
All multi-byte numbers are little-endian; volumes are in litres.

- [The two families](#the-two-families)
- [The two radio frames](#the-two-radio-frames)
- [Family A](#family-a)
  - [Daily record (type A)](#daily-record-type-a)
  - [Monthly record (type C)](#monthly-record-type-c)
  - [Configuration record (type B)](#configuration-record-type-b)
- [Family B](#family-b)
  - [Reading record](#reading-record)
  - [History frame](#history-frame)
  - [Status frame](#status-frame)
- [Repeaters](#repeaters)

---

## The two families

| | Family A | Family B |
|---|---|---|
| LoRa frame | yes, ~24–47 s before each Homerider frame | never |
| Homerider frame | yes | yes |
| Transmissions | twice a day, 12 h apart (the author's: 08:55 and 20:55), plus the monthly and configuration frames at other times | twice a day, 12 h apart, at a minute of its own |
| The reading is | the index **at midnight**, the same in both transmissions of a day | the index **at the moment of transmission** |
| Yesterday's consumption | yes | variant `04` only; a day late on variant `00` |
| Hourly detail | no | variant `00`: 24 hourly volumes |
| Older days | the previous month, day by day (monthly record) | the last 16 midnights (history frame, every 4 days) |
| How to tell | header byte 23 low nibble `8`, byte 24 `33` | header byte 23 low nibble `6`, byte 24 `03`, `07`, `83` or `87` (`67` once: a record that reads tells the family too) |

A module that sends the **short** Homerider frame (see below) carries the family-A records and has no
family marker.

## The two radio frames

### LoRa frame (family A only)

LoRa SF12, 125 kHz, sync word `0x12`, coding rate 4/5, explicit header, payload CRC. The module
changes channel: of 33 frames of the author's module in December, 27 came on 867.7 MHz, 4 on 867.3 and 2
on 867.1. The LoRa frame is not always received: 8 daily transmissions of 42 came without it, and so did
every monthly and configuration frame of that month (6 of 6), though November's monthly frame had one.
65 bytes, not encrypted.

| Bytes | Content | Confidence | |
|---|---|---|---|
| 0 | `0e` | constant | read |
| 1–2 | manufacturer `53 22` (HRS) | verified | read |
| 3–8 | module address | verified | read |
| 9–13 | constant on the author's module | unknown | – |
| 14–64 | the **record** (daily, monthly or configuration) | see [Family A](#family-a) | read |

### Homerider frame (both families)

wM-Bus mode R2 (EN 13757-4, frame format A), 4.8 kchips/s Manchester around 868.09 MHz. On the air every
block is followed by two CRC bytes (CRC-16, polynomial `0x3D65`, stored little-endian and not
complemented): a first block of 10 bytes, then blocks of 16. The positions below are those of the
**payload**, CRC bytes removed (`homerider.payload()`).

The first byte gives the length (payload length minus one), and so the form of the frame:

| Length byte | Payload | Blocks | Application bytes | Carries |
|---|---|---|---|---|
| `e9` | 234 | 15 | 96 | every record of family A; the reading record of family B |
| `89` | 138 | 9 | 48 | **short frame**: a family-A record, or a [record of type D](#daily-record-of-a-diehl-module-type-d), without what precedes it |
| `c9` | 202 | 13 | 80 | family B [history frame](#history-frame) |
| anything else | | | | not read: reported as `unknown` |

**Header** (payload bytes 0–41, in clear):

| Bytes | Content | Confidence | |
|---|---|---|---|
| 0 | length | verified | read |
| 1 | `44` (wM-Bus C field) | constant | – |
| 2–3 | manufacturer `53 22` (HRS) | verified | read |
| 4–9 | address of the **sender**: the module or, on a relayed copy, the repeater (`18 ca …`; `18 c9 …` seen once) | verified | read |
| 10 | `53` (CI field: a proprietary transport, no public tool decodes it) | constant | – |
| 11 | `a0` | constant | – |
| 12–19 | address of the **meter concerned**, reordered: bytes 12, 15, 14, 17, 16, 19 | verified | read |
| 20–21 | `00 88` direct, `00 89` relayed (bit 0 of byte 21 = relayed); `00 09` on the one copy relayed by an `18 c9` repeater | consistent | read |
| 22 | checksum (polynomial not identified) | unknown | – |
| 23, high nibble | transmission counter, +1 at each transmission | verified | read |
| 23, low nibble | family marker (`8` = A, `6` = B); on a short frame, the record type | consistent | read |
| 24 | family marker (see [The two families](#the-two-families)) | consistent | read |
| 25 | checksum | unknown | – |
| 26–35 | constant on a given module | unknown | – |
| 36–37 | differ between the direct frame and its relayed copy | unknown | – |
| 38–41 | checksum | unknown | – |

**Application bytes.** Past the header the payload is neither standard wM-Bus nor encrypted. The blocks go
by pairs; a pair carries 16 application bytes as eight 16-bit words:

- a word is spread one bit per byte over the **odd** bytes of the pair, on one bit plane: bit *k* of the
  word sits in the *k*-th odd byte counted back from the end of the first block (*k* = 0–7), then of the
  second (*k* = 8–15). Plane 0 holds the last word of the pair;
- the **even** bytes hold, the same way, 16 parity bits for that word: a linear code of minimum distance 8
  with the weight distribution of the Reed–Muller code RM(2,5).

`homerider.application()` undoes this. Verified: the parity holds on every word of every frame of the
author's module (1776 of 1776), and the application bytes equal the LoRa record on every transmission
received both ways (26 of 26).

**Short frame.** Bytes 14–17 of the record sit in the header, at payload bytes 23, 22, 25, 24; bytes 18–64
follow in three pairs of blocks. Likely: worked out from two frames of one module; the parity also holds
on the three pairs of a frame of a second module, of another make (Diehl, record type D).

---

## Family A

The 96 application bytes of the long Homerider frame are:

| Application bytes | Content |
|---|---|
| 0–3 | `02 6e 01 12` |
| 4–43 | zeros |
| 44–94 | bytes 14–64 of the record |
| 95 | `63` |

So the LoRa frame and the Homerider frame carry the **same record**. The positions below are those of the
LoRa frame (record byte *n* = application byte *n* + 30). The low nibble of byte 14 is the record type.

| Type | Record | Sent |
|---|---|---|
| `A` | daily | twice a day, 12 h apart (the author's module: 08:55 and 20:55) |
| `C` | monthly | on the 3rd of the month, then every 4 days: a transmission of its own, on top of the two daily ones, at a time that changes with the month (07:15 in November, 11:12 in December) |
| `B` | configuration | rarely, a transmission of its own too (seen once in three weeks, at 07:00) |

Seen on the author's module over December: the monthly frame on the 3rd, 7th, 11th, 15th and 19th, each
of those days keeping its two daily transmissions.

### Daily record (type A)

Frozen at midnight: the two transmissions of a day carry the same values, except bit 4 of byte 63
(5 days of 21).

| Bytes | Content | Confidence | |
|---|---|---|---|
| 14, high nibble | transmission counter | verified | read |
| 14, low nibble | record type `A` | verified | read |
| 15 | checksum (polynomial not identified) | unknown | – |
| 16 | `81`, `83`, `87` or `03` depending on the module; bit 1 comes and goes | unknown, a flag | – |
| 17 | `08` | constant | – |
| 18 | `00`, sometimes `20` | unknown, a flag | – |
| 19 | `00` | constant | – |
| 20 | `04` | constant | read (as a marker) |
| 21 | `20` on some modules, `00` on others | unknown | read (as a marker) |
| 22–25 | **index at midnight** | verified | read: Index |
| 26 | hour of the transmission (8 or 20) | verified | read |
| 27–29 | **consumption of the previous day** | verified | read: Consumption yesterday |
| 30–31 | consumption of the last two days | verified | read |
| 32–33 | consumption of the last 16 days, a running total | verified (the sum of the 16 daily consumptions, 24 days of 24 on the author's module) | read: Consumption (last 16 days) |
| 34–37 | zeros | | – |
| 38, 39, 40 | byte 56 as it was 2, 3 and 4 days earlier | consistent (22 of 22, 21 of 21, 20 of 20) | read |
| 41–46 | zeros | | – |
| 47–50 | mostly zeros; a byte that is not zero is a small **volume**, coded like the hours of family B against the consumption of the previous day (`litres = yesterday × exp((byte − 254) / 25.5)`). The fourth byte is `01` on a day without any water used. Bytes 53–56 of family B, variant `04`, are the same field | consistent (a whole number of litres 12 times of 12, on 5 modules); what the position stands for is unknown (a slot of the night?) | – |
| 51 | `ff`, or a number that grows by one a day | likely: days since an event | – |
| 52 | 41–212 on the author's module | unknown | – |
| 53 | `00` | | – |
| 54 | high nibble 0–3 | unknown | – |
| 55 | 2–13 | unknown | – |
| 56 | temperature, in 0.1 °C; `213` on a day without any water used: no measurement (so is byte 55 that day, and byte 52 is `0`). With water used, `213` is read as 21.3 °C | likely (plausible values, never compared with a thermometer); the `213` seen on one such day | read: Temperature |
| 57–58 | zeros | | – |
| 59–62 | eight nibbles that move together | unknown | – |
| 63 | `a3` or `b3`; bit 4 is the only one that may differ between the morning and the evening of a day | unknown | – |
| 64 | `fe` | constant | – |

There is no hourly profile in this record.

### Monthly record (type C)

The consumption of each day of the previous month.

| Bytes | Content | Confidence | |
|---|---|---|---|
| 14, high nibble | transmission counter | verified | read |
| 14, low nibble | record type `C` | verified | read |
| 15, low nibble | month (1–12) | verified | read |
| 15 high nibble – 61 | 31 twelve-bit values, packed as little-endian nibbles: one per day, 0 for a day the month does not have | verified | read |
| 62–64 | twice the offset | verified | read |

A day's consumption is its value **plus the offset**; the offset is the month's smallest daily consumption
less one (0 if a day used nothing). Verified on two months of the author's meter (59 of 59 days).

### Configuration record (type B)

Seen once on the author's module and once on another. It holds no volume; the sequence `02 6e 01` of the
application header appears in it. Not read.

### Daily record of a Diehl module (type D)

Sent in a **short** frame by a Diehl Metering HRL-c-G3 868 MHz module (on a Diehl/Sappel meter), which
sends no LoRa frame. Its header has byte 18 = `30` and byte 24 = `03`, as on family-B modules (family A
has `40` and `33`), so the header does not tell this make apart: the record type does. Positions are those of the LoRa frame, as for the other records.

| Bytes | Content | Confidence | |
|---|---|---|---|
| 14, high nibble | transmission counter | consistent | read |
| 14, low nibble | record type `D` | consistent | read |
| 18 | `08` | – | – |
| 23–26 | **index at midnight**, litres | consistent | read: Index |
| 27–28 | yesterday's consumption | hypothesis | read |
| 29–30 | consumption of the last two days | hypothesis | read |
| 31–32 | consumption of the last 16 days | hypothesis | read |
| 33–64 | not worked out | – | – |

One frame of one module. The layout is that of the type-A record with the index one byte further and
yesterday's consumption on two bytes, and the three consumptions grow with the period.

The **index** and the litre are consistent with the utility's export: the index read at midnight on the
22nd is 703 L above the utility's figure for the 18th, where the frame gives 217 and 304 L for the two
days before. No day could be checked to the litre, "at midnight" is assumed, and the three consumptions
remain a **hypothesis**: no second frame showed the index moving by yesterday's consumption, and the
16-day total was not compared with the export. A record whose consumptions do not grow with the period is
refused.

---

## Family B

No LoRa frame. The 96 application bytes of the long Homerider frame start with `08 .. .. vv .. 63 fd`
(on a few modules byte 0 or byte 5 differs, see the table below), and come in two **variants**, named here `00` and `04` after the value byte 3 (`vv`) has on most frames
of each. Byte 3 is not what tells them apart, though: byte 57 is, `ff` on variant `04` and an hour's volume
on variant `00`, where `ff` cannot occur (it would be more than the whole window). On 171 frames, byte 3
disagrees with byte 57 on 5, from 5 modules: 3 frames with byte 3 = `00` hold the days of variant `04`
(plausible volumes where the hourly reading gives one hour above the whole day), 2 with byte 3 = `04` hold
24 hourly volumes that add up to their window. What byte 3 is on those is not known.

Everything here is **consistent** at best: these modules publish nothing in clear and their owners' bills
are not known, so nothing could be compared with a utility's figure, and the litre is assumed.

Four frames from three modules have another byte 0 or byte 5 (`0c .. 65 fd`, `0c .. 66 fd`, `00 .. 63 fd`).
They read like the others: on the module heard twice, the midnight references of two days in a row differ
by exactly the "day before" figure and both hourly profiles add up to their window within 0.4 %; on the
`00 .. 63 fd` module the midnight reference is the one its history frame gives; the third was heard once
and only passes the reader's own checks. All three use far more water than a household (1.7 to 9 m³ a day,
indexes of 970 to 38 000 m³), so byte 5 may tell a meter size.

| Frame | Length byte | Sent |
|---|---|---|
| reading | `e9` | twice a day |
| history | `c9` | every 4 days |
| status | `e9` | rarely |

### Reading record

Positions are those of the application bytes.

| Bytes | Variant | Content | Confidence | |
|---|---|---|---|---|
| 0 | both | `08` on 267 of 271 frames; `0c` on 3 frames (2 modules), `00` on 1. Unknown, not looked at | unknown | – |
| 3 | both | usually follows the variant, see above | consistent | reported |
| 5 | both | `63` on 268 of 271 frames; `65` on 2 frames of one module, `66` on 1 frame of another. Unknown; the record reads the same (see above), but whether these modules also count in litres could not be checked | unknown | accepted: `63`, `65`, `66` |
| 6 | both | `fd` (271 of 271): with byte 5, what tells this record from the one of family A | consistent | read |
| 7–10 | both | **index at the moment of transmission** | consistent | read: Index |
| 11–12 | `00` | the module's clock: time since midnight, in units of 900/512 s (it runs 1 to 6 minutes late) | consistent | – |
| 13–15 | both | used since the midnight that started yesterday | consistent | read |
| 16–18 | both | the count of bytes 13–15 over a day that turns at about 03:00 instead of midnight: used since that hour yesterday or, in a frame sent before that hour, the day before (between 02:49 and 03:40 on variant `00`, between 04:13 and 04:51 on variant `04`) | likely (never above bytes 19–21, 147 of 147; above bytes 13–15 on the 30 frames sent before that hour) | – |
| 19–21 | both | used since the midnight before that | consistent | read |
| 22–24 | both | used since the midnight 16 days back | consistent (against the history frame, 6 of 6) | – |
| 25–27 | both | decreases slowly | unknown | – |
| 28 | `04` | two values per module | unknown | – |
| 29–31 | `04` | used since this morning's midnight | consistent | read |
| 32–40 | `04` | the consumption of the three days before the day before yesterday | consistent | read |
| 44–46 | `04` | byte 72 as it was 2, 3 and 4 days earlier | likely | – |
| 57 | `04` | `ff`: what marks this variant | consistent (171 frames) | read |
| 28–31 | `00` | **used over a 24-hour window** | consistent | read |
| 32–33 | `00` | zeros | | – |
| 34–57 | `00` | **24 hourly volumes** of that window, oldest first | consistent | read |
| 58–59 | `00` | zeros | | – |
| 60–62 | both | a counter that grows with consumption (one unit per 34–62 L) | unknown | – |
| 63–65 | both | a counter that grows with consumption, up to about 9.6 a day | unknown | – |
| 67–69 | both | constant on a given module | unknown | – |
| 70, 71, 73 | both | unrelated to consumption; on a day without any water used bytes 70 and 71 are `213` and byte 73 is `0` | unknown | – |
| 72 | both | temperature, in 0.1 °C; `213` on a day without any water used | likely; the `213` seen on one such day | – |
| 80, 81 | both | byte 80 never above byte 81 | unknown, a minimum and a maximum | – |
| 82–90 | both | 18 digits (0–6), reset on the 1st of the month | unknown | – |
| 91–93 | both | a counter that decreases, reset on the 1st of the month | unknown | – |
| 94 | both | shared by groups of modules | unknown | – |
| 95 | both | `63` | constant | – |

What cyble2mqtt derives from it:

- index at yesterday's midnight = bytes 7–10 − bytes 13–15;
- consumption of the day before yesterday = bytes 19–21 − bytes 13–15;
- variant `04`: yesterday's consumption = bytes 13–15 − bytes 29–31.

On variant `00` yesterday's whole consumption is nowhere in the frame; it shows a day later, as the day
before yesterday.

**The hourly volumes (variant `00`).** A byte is the hour's share of the window total (bytes 28–31) on a
log scale, about 4 % per step; `00` is an hour without water:

```
litres = total × exp((byte − 254) / 25.5)
```

- The 24 shares add up to the whole (within 3 % on 108 frames of 110).
- The hours are those of the module's own schedule: a module that transmits at 11:29 counts from :29 to :29.
- The window ends **0, 1 or 11 hours before the transmission**, depending on the module (three, one and
  six of the ten modules it could be measured on). Nothing in the frame says which, and why is not known.
  It is a constant of the module, and three transmissions in a row give it: what the index gained between
  the first two is the sum of 12 bytes of the third one's profile — bytes 34–45 (0 h), 35–46 (1 h) or
  45–56 (11 h). See `homerider.profile_lag()`.

### History frame

80 application bytes (length byte `c9`), in five pairs of blocks interleaved and protected like the six of
the reading frame. Header byte 23 has low nibble `5`, byte 24 is `63`. Sent every 4 days at a time of the
module's own, by modules of both variants (33 frames from 25 modules; the four modules heard twice were
heard 4 days apart to the minute). Read by `homerider.read_history()`: frame type `history`.

| Application bytes | Content | Confidence | Evidence |
|---|---|---|---|
| 0 | `fd` | constant | 25 of 25 |
| 1–4 | the module's clock: seconds since 2012-01-01 00:00 UTC | consistent | within 4 minutes of the reception time on 24 of 25 frames (median 24 s), 76 minutes off on the other |
| 5 | `10`, `11`, `16` or `23` | unknown | – |
| 6–9 | index at this morning's midnight | checked | see below |
| 10–73 | sixteen indexes at the midnights before, 4 bytes each, oldest (16 days back) first | checked | see below |
| 74 | `00`, `01` or `08` | unknown | – |
| 75–78 | `00 00 00 00` | constant | 25 of 25 |
| 79 | `53` | constant | 25 of 25 |

Checked on the 25 frames received with every parity check right (19 modules): the seventeen indexes never go
back; two frames of one module 4 days apart give the same index for every midnight they share (52 of 52);
and each midnight is the one the reading frames of the same module give (`index_midnight_l`, 120 of 120).
The midnights are those of the module's clock: a frame received in the first quarter of an hour of a day is
not dated.

### Status frame

Same length as the reading frame; its application bytes start with fifteen constant bytes
(`21 92 84 71 96 60 2f 2d 51 32 6e 63 11 c5 01`). Seen three times. Not read.

---

## Repeaters

A repeater (address `18 ca …`) sends, about 4 s after a module, a copy of its frame at 19.2 kchips/s
around 868.43–868.56 MHz. The copy is identical block for block except in the header: bytes 4–9 (the
repeater's own address), 20–21 and 36–37. cyble2mqtt combines the two copies block by block.

One copy came from a repeater of another series: address `18 c9 …` and byte 21 = `09` instead of `89`, on
a frame whose six pairs of blocks pass the parity check (the block holding the address was repaired, the one
holding byte 21 was received whole). cyble2mqtt therefore takes a frame as relayed when the sender is an
`18 ca` address or when bit 0 of byte 21 is set and the sender is not the meter concerned.

Repeaters also send frames of their own; they are not meters and those frames are not read.
