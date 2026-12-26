<p align="center"><img src="ha-app/icon.png" alt="cyble2mqtt icon: a water drop carrying radio waves" width="128"></p>

# cyble2mqtt

Read your **Itron Cyble G3-ITR** water-meter radio module (Homerider / Birdz network, 868 MHz) with a
cheap RTL-SDR dongle, and publish your water index and daily consumption to **MQTT** — with automatic
**Home Assistant** discovery, ready for the Energy dashboard.

No cloud, no utility account, no key: the reading is picked straight off the air and matches the utility's
published figures **to the litre**.

> **Will it work with my meter?** Yes if your module also broadcasts its reading over LoRa (family A): that
> is fully supported and verified to the litre. Modules that only send the Homerider frame (family B) carry
> another record; its index and consumptions are decoded too, but that path is **experimental** — worked out
> from the frames alone, never checked against a utility's figures. See
> [Supported water meters](#supported-water-meters) and [Is my meter supported?](#is-my-meter-supported)

---

## Contents

- [How it works (in short)](#how-it-works-in-short)
- [Requirements](#requirements)
- [Installation](#installation)
- [What shows up in Home Assistant](#what-shows-up-in-home-assistant)
- [Correct dates in the Energy dashboard](#correct-dates-in-the-energy-dashboard-optional)
- [Supported water meters](#supported-water-meters)
- [Is my meter supported?](#is-my-meter-supported)
- [Configuration reference](#configuration-reference)
- [Small machines](#small-machines)
- [Running without Compose](#running-without-compose)
- [Building and testing](#building-and-testing)
- [Encrypted meters (family B)](#encrypted-meters-family-b)
- [Home Assistant add-on](#home-assistant-add-on)

---

## How it works (in short)

Your module transmits twice a day, twelve hours apart, at a time of its own (the author's: around 08:55
and 20:55). Each time, it sends:

- a **LoRa frame** (~24–47 s before the main one) that is **not encrypted** — it carries the **index at
  midnight** and **yesterday's consumption**, in litres. Only family-A modules send it; when it is there,
  it is the reading cyble2mqtt publishes.
- a **Homerider / wM-Bus frame** in a proprietary format. It is **not** encrypted either: on a family-A
  module it carries the very same record, interleaved bit by bit and protected by parity (see
  [Encrypted meters (family B)](#encrypted-meters-family-b)). cyble2mqtt decodes it on every transmission: it
  gives the signal, counter and radio path and cross-checks the LoRa reading. A module that sends no LoRa
  frame (family B) puts another record in it, with its own index — that is then the reading.

A nearby Homerider repeater relays the frame ~4 s later; cyble2mqtt combines both copies block by block, so a
block one copy lost to a bit error is taken from the other.

The position of every piece of data, frame by frame and family by family, is in [FRAMES.md](FRAMES.md).

A few times a month the module also sends a **monthly frame**, at a time of its own between the two daily
ones (on the author's module 07:15 in November, 11:12 in December): the consumption of each day of the previous month (see [What shows up in Home Assistant](#what-shows-up-in-home-assistant)).

---

## Requirements

- An **RTL-SDR dongle** (RTL2832U) plugged into the host, within radio range of the meter.
- A host with **Docker** and **Docker Compose** (a Raspberry Pi 4 is enough — see
  [Small machines](#small-machines)).
- An **MQTT broker** — typically the Mosquitto add-on behind your Home Assistant.

On the host, free the dongle from the kernel's DVB-T driver (once):

```sh
echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/blacklist-rtl.conf
sudo rmmod dvb_usb_rtl28xxu 2>/dev/null || true
```

The dongle can only be used by one program at a time — stop any other capture (rtl_433, etc.) first.
If the container restarts with `rtl_sdr stopped (exit code …)` in its log, the dongle was unplugged, lost power,
or was taken by another program: the message carries what `rtl_sdr` said before stopping.

---

## Installation

### 1. Find your module address

It's printed on the module's label, after the `5322` manufacturer code:

```
5322 12.34.56.78.9A.BC   ->   METER=1234 5678 9ABC
```

Nothing received? Run with `LOG_LEVEL=DEBUG` for a day (the `log_level` option of the Home Assistant
add-on). Every decoded frame is then logged with the address of the module it comes from, e.g.
`[1234 5678 9ABC] decoding 868.0900 MHz: 264 bytes, complete=True`, and a frame of another module is
followed by `frame from another module (…): ignored`: a mistyped address or a meter out of reach can be
told apart. `[unreadable header]` on a whole frame means it names no module — bit errors, or a module whose
header is laid out differently: the next line gives its bytes, worth reporting if it keeps happening at
your module's hours.

### 2. Configure

Copy the example and fill in your meter and broker:

```sh
cp .env.example .env
nano .env        # set METER, MQTT_HOST, MQTT_USER, MQTT_PASSWORD
```

`.env`:

```ini
METER=1234 5678 9ABC

MQTT_HOST=192.168.1.10
MQTT_PORT=1883
MQTT_USER=your_mqtt_user
MQTT_PASSWORD=your_mqtt_password

TZ=Europe/Paris
```

### 3. `docker-compose.yml`

A ready-to-use file ships with the project. It pulls the prebuilt image from Docker Hub — no build needed:

```yaml
services:
  cyble2mqtt:
    image: delphiki/cyble2mqtt:latest    # prebuilt, multi-arch (amd64 + arm64)
    container_name: cyble2mqtt
    restart: unless-stopped
    devices:
      - /dev/bus/usb:/dev/bus/usb        # the RTL-SDR dongle
    volumes:
      - ./data:/data                     # frames.jsonl + state.json
    environment:
      METER: "${METER:?set METER in .env}"
      MQTT_HOST: "${MQTT_HOST:?set MQTT_HOST in .env}"
      MQTT_PORT: "${MQTT_PORT:-1883}"
      MQTT_USER: "${MQTT_USER:-}"
      MQTT_PASSWORD: "${MQTT_PASSWORD:-}"
      MQTT_PREFIX: "${MQTT_PREFIX:-cyble2mqtt}"
      DISCOVERY_PREFIX: "${DISCOVERY_PREFIX:-homeassistant}"
      SAVE_IQ: "${SAVE_IQ:-0}"
      SAVE_ALL_IQ: "${SAVE_ALL_IQ:-0}"
      SAVE_ALL_IQ_MAX_MB: "${SAVE_ALL_IQ_MAX_MB:-500}"
      LOG_LEVEL: "${LOG_LEVEL:-INFO}"
      TZ: "${TZ:-Europe/Paris}"
      # Optional — correct dates in the Energy dashboard (see the section below)
      HA_URL: "${HA_URL:-}"
      HA_TOKEN: "${HA_TOKEN:-}"
      HA_UNIT: "${HA_UNIT:-L}"           # unit of that statistic: L or m³
      HA_SPREAD: "${HA_SPREAD:-0}"       # 1: spread a day's consumption over its 24 hours
      # Optional tuning: dongle gain and frequency correction, hours of silence before the alert
      RTL_GAIN: "${RTL_GAIN:-32.8}"
      RTL_PPM: "${RTL_PPM:-0}"
      SILENCE_MAX_H: "${SILENCE_MAX_H:-13}"
```

Every variable is described in the [Configuration reference](#configuration-reference); one that is not in
this file can be added under `environment:` the same way.

### 4. Start

```sh
docker compose up -d          # pulls the image and starts
docker compose logs -f        # watch it connect and capture
```

The device appears in Home Assistant right away (via MQTT discovery). Values stay *unknown* until the next
transmission (twice a day; ~08:55 and ~20:55 on the author's module), then fill in. That's it. To update later: `docker compose pull && docker compose up -d`.

> Prefer a one-off `docker run`? See [Running without Compose](#running-without-compose).
> Want to build the image yourself instead of pulling it? See [Building and testing](#building-and-testing).

---

## What shows up in Home Assistant

A **"Water meter"** device with:

| Entity | Content |
|---|---|
| **Index** | meter reading at midnight (family B: at the moment of transmission), in litres (`total_increasing`, usable in the Energy dashboard — but for consumption to land on the right day see [Correct dates in the Energy dashboard](#correct-dates-in-the-energy-dashboard-optional)) |
| **Consumption yesterday** | litres used the previous day (family B: only on the modules whose record holds it, see [Is my meter supported?](#is-my-meter-supported)) |
| **Consumption last month** | litres used over the previous calendar month, from the monthly frame; attributes: `month`, `daily_l` (litres of each day), `offset_l`, `received` |
| **Index date** | the midnight the index refers to (family B: the time of the transmission) |
| **Meter mode** | `LoRa (clear)` or `Homerider (decoded)` — how the reading is obtained (see below); `unknown` as long as no frame has told. Attributes: `family` (A/B), `has_lora` |
| **Last transmission** | time of the last transmission received (the module transmits every 12 h) |
| **Signal** | level of the direct frame, in dB above the noise floor |
| **Radio path** | `direct`, `relay` or `direct + relay` |
| **Transmission counter** | counter that goes up by 1 at each transmission (0–15) |
| **Frame type** | `daily`, `monthly`, `history`, `other`, `damaged`, `incomplete` (cut short) or `unknown` (received whole, but of a length that is not read: worth reporting); attributes: raw frames in hex and per-block CRC status |
| **Module silent** | a *problem* alert when nothing is received for `SILENCE_MAX_H` hours |
| **Temperature** | latest water temperature in °C; unknown after a day without any water used, when the module has no measurement (diagnostic) |
| **Consumption (last 2 days)** | litres used over the last two days (= index[J] − index[J−2]) (diagnostic) |
| **Consumption (last 16 days)** | litres used over the 16 days before the index date, a running total (diagnostic) |

These fields were once *hypotheses*; they are confirmed now that the Homerider frame is known to carry the
very same record as the LoRa frame. What used to be labelled *Night flow* turned out to be the **two-day
consumption** (yesterday plus the day before, verified to the litre, 19/19). The record also repeats the
temperature 2, 3 and 4 days later; that history is published as `temperature_history_c` in the reading
payload. What used to be **Daily event time** was a wrong guess as well: those two bytes are the **16-day
consumption** (the sum of the 16 daily consumptions, 24 days of 24), and the old entity is removed from Home
Assistant at start-up. (The first two entity ids keep the historical `guess_` prefix so Home Assistant
history is preserved across the rename.) One more diagnostic, **Index (Homerider)**, is decoded straight from the Homerider frame and
disabled by default — on a family-A meter it is a live cross-check of **Index** against LoRa; on a family-B
meter **Index** itself comes from it. The temperature, two-day and 16-day consumptions above exist
on family A only.

**The monthly frame.** On the 3rd of each month, then every 4 days, the module sends another frame: the
consumption of **each day of the previous month**. cyble2mqtt publishes it on `cyble2mqtt/<address>/monthly`
(`month`, `daily_l`, `total_l`) and as **Consumption last month**. It is the module's own record, so it also
fills the days the radio was not listening in the [Energy dashboard statistics](#correct-dates-in-the-energy-dashboard-optional).

---

## Correct dates in the Energy dashboard (optional)

By default the **Index** is a normal MQTT sensor. Home Assistant builds its statistics from the moment
a value is *recorded* — around 20:55, when the frame arrives — so the Energy dashboard piles a whole
day's water into the 20:00 bar of the reading day, shifted from the day it was actually used.

But the reading carries the index **at midnight**, so cyble2mqtt knows the real day. Set `HA_URL` and
`HA_TOKEN` (a long-lived access token: your HA profile → **Security** → *Long-lived access tokens*) and
each reading is also written straight into Home Assistant's statistics, timestamped at its midnight:

```ini
HA_URL=http://homeassistant.local:8123
HA_TOKEN=eyJhbGciOi...
```

A statistic `cyble2mqtt:<address>_water` appears; add it to the Energy dashboard (**Settings → Dashboards
→ Energy → Water consumption**) instead of the Index sensor. Consumption then lands on the right day.

On a family-A module these statistics are built from the readings at midnight, one row per day. On a
morning when the LoRa frame is missed, the Homerider frame — which carries
the same reading — supplies the day instead: the sensors are updated and the statistics sent all the same.

A **family-B** meter sends no reading at midnight, so its statistics are hourly instead, built from every
figure its frames give: the index at each transmission, the midnights the module refers to (each day's
total is therefore exact and on its own day) and, on the variant that has one, the
[hourly profile](#is-my-meter-supported) once its lag is known — the Energy dashboard then shows the real
hours. The module's hours are not the clock's (they start at the minute it transmits), so each is cut at
the clock hour as if the water had run evenly. Where there is no profile (the other variant, the first
day and a half, the half-day after the latest transmission on some modules), nothing says when the water
ran between two figures: it is all put where the stretch ends, or drawn evenly along it with `HA_SPREAD=1`.
Like the rest of the family-B decoding, this is experimental.

This is entirely opt-in: leave `HA_URL`/`HA_TOKEN` unset and nothing changes — no statistics are written,
no connection to Home Assistant is made, and the Index sensor keeps working exactly as before.

To replay your whole history at once (so past days move to their real dates), run the backfill inside the
container — it reads `frames.jsonl`:

```sh
docker compose exec cyble2mqtt python3 hastats.py --backfill
docker compose exec cyble2mqtt python3 hastats.py --backfill --dry-run   # preview, sends nothing
docker compose exec cyble2mqtt python3 hastats.py --backfill --reset     # wipe the statistic first, then re-import
```

The **monthly frame** extends that history: once one has been received, each day of the month it describes
is added too, counted back from the nearest reading — so the days before cyble2mqtt was installed, or a day
the radio missed, get their bar. Readings always win, and a monthly frame that disagrees with them is ignored.
On a family-B module the **history frame** does the same for the 16 days before the day it is received.

Rows are matched by timestamp, so the backfill and the twice-daily live push are both safe to repeat. Each
day's consumption is dated on the day it was actually used (the reading, taken at midnight, is the total at the
end of the previous day). The running total is anchored to 0 on the first reading, so the first day is just a
baseline (no bar) instead of showing the whole meter index as consumption. Use `--reset` to re-import cleanly,
e.g. after changing the unit.

By default a day's consumption shows as a single block at 00:00 in the hourly graph (there's no sub-daily
resolution). Set `HA_SPREAD=1` to spread it evenly across the 24 hours instead — purely cosmetic, daily and
monthly totals are identical. After enabling it, re-import with `--reset` to redraw past days:

```sh
docker compose exec cyble2mqtt python3 hastats.py --backfill --reset --spread
```

---

## Supported water meters

What matters is the **radio module** clipped on the meter, not the meter itself: any module that speaks
Homerider (wM-Bus mode R2 at 868 MHz, manufacturer code `5322` at the start of its address) is received.
Whether its figures are read depends on the record it sends.

| Radio module | Meter | What it sends | Index and consumption |
|---|---|---|---|
| Itron Cyble G3-ITR, family A | Itron | LoRa frame + long Homerider frame | **verified** to the litre against a utility's figures |
| Itron Cyble G3-ITR, family B | Itron | long Homerider frame only | **experimental** |
| Diehl Metering HRL-c-G3 868 MHz | Diehl / Sappel | short Homerider frame, no LoRa | **experimental** |

*Experimental* means the layout was worked out from the frames and not checked to the litre against a
utility's figures. What each reading rests on is in [FRAMES.md](FRAMES.md).

Yours is not in the list, or shows no index? The frame is still received whole if the module speaks
Homerider. Look at the **Frame type** sensor: its `record_type` attribute names the record, and when that
type is not read the program says so in the log and puts the record, ready to be read by a human, in the
`record` field of `cyble2mqtt/<address>/frame`. Open an issue with the reference printed on the module and
that message.

In Home Assistant the device is shown as an Itron Cyble G3-ITR until a record only another make sends has
been read; it is then renamed (Diehl Metering HRL-c-G3).

## Is my meter supported?

There are two families of modules:

- **Family A** — broadcasts the reading in clear over LoRa. **Fully supported**: you get Index and
  Consumption. The **Meter mode** sensor shows `LoRa (clear)`.
- **Family B** — never sends the LoRa frame. Its Homerider frame is interleaved the same way but holds
  **another record**: the index *at the moment of transmission* (not at midnight) and what was used since the
  last two midnights. cyble2mqtt publishes the **Index** from it and, on `cyble2mqtt/<address>/homerider`, the
  index at yesterday's midnight (`index_midnight_l`) and the consumption of the day before yesterday
  (`day_before_l`). **Consumption yesterday** is only there on one variant of the record (byte 57 = `ff`, which
  also gives `today_l` and three more days in `history_l`); on the other variant yesterday's figure is not in
  the frame and shows a day later as `day_before_l`. That other variant carries instead an
  **hourly profile**: `hourly_l`, the litres used in each of 24 consecutive hours, oldest first, the last one
  ending at `hourly_end`. The hours are those of the module's own schedule (a module that transmits at 11:29
  counts from :29 to :29) and each value is good to about 2 %. The 24 hours end 0, 1 or 11 hours before
  the transmission depending on the module, and nothing in the frame says which: cyble2mqtt works it out from
  three transmissions in a row (a day and a half, sometimes more when little water is used) and publishes no
  profile until then. This decoding is **experimental**: it rests on the
  internal consistency of 18 modules over five days, never on a utility's figures, and the litre is assumed.
  Every 4 days these modules also send a **history frame**: the index at the last 17 midnights. cyble2mqtt
  publishes it on `cyble2mqtt/<address>/history` (`midnight_l`, the index at each midnight, and `daily_l`,
  the litres used on each of the 16 days before the day it is received).
  The **Meter mode** sensor shows `Homerider (decoded)`.

So after the first transmission, just look at **Meter mode**. If it says `LoRa (clear)`, you're all set. If
it says `Homerider (decoded)`, see [Encrypted meters (family B)](#encrypted-meters-family-b).

---

## Configuration reference

### Common

| Variable | Default | Purpose |
|---|---|---|
| `METER` | *(required)* | module address from the label (e.g. `5322 12.34.56.78.9A.BC` → `1234 5678 9ABC`) |
| `MQTT_HOST` | | broker address; **without it, readings are only written to the log** |
| `MQTT_PORT` | `1883` | broker port |
| `MQTT_USER`, `MQTT_PASSWORD` | | broker credentials |
| `TZ` | `Europe/Paris` | time zone for logs and timestamps |

### Advanced

| Variable | Default | Purpose |
|---|---|---|
| `MQTT_PREFIX` | `cyble2mqtt` | topic root: `cyble2mqtt/<address>/reading`, `/homerider`, `/monthly`, `/history`, `/state` and `/frame` (both with `record_type`: `A` daily, `B` configuration, `C` monthly, `D` daily of a Diehl module; `/frame` holds the raw frames, plus `record`, the de-interleaved record in hex, when its type is not read), `/silent`, `/availability` |
| `DISCOVERY_PREFIX` | `homeassistant` | Home Assistant discovery prefix |
| `SILENCE_MAX_H` | `13` | hours of silence before the "Module silent" alert |
| `SAVE_IQ` | `0` | `1`: also keep the raw IQ of each frame from the module in `/data/iq/` (grows fast) |
| `SAVE_ALL_IQ` | `0` | `1`: keep the raw IQ of every burst handed to the decoders, decoded or not, in `/data/iq-all/`. For troubleshooting: these files let a burst that does not decode be examined afterwards |
| `SAVE_ALL_IQ_MAX_MB` | `500` | size limit of `/data/iq-all/`, in MB: past it, the oldest files are deleted. One second of signal takes 4.8 MB at 2.4 MS/s |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. `DEBUG` logs every burst and decoding attempt with the bytes read (those of the frame, or what each chip rate reads in a burst that is no frame), and the address of every module heard. None of it is published or stored |
| `DECODE_WORKERS` | `1` | decoding processes; `0` decodes in the main process (riskier on a slow CPU) |
| `THRESHOLD_DB` | `6` | burst-detection threshold above the noise floor |
| `RTL_FREQ`, `RTL_RATE` | `868.0e6`, `2.4e6` | tuning; the band must cover 868.05–868.60 MHz, rate a multiple of 600 kHz. The LoRa frame comes on one of eight channels from 867.1 to 868.5 MHz: below 2.4 MS/s the band no longer covers them all |
| `RTL_GAIN`, `RTL_PPM`, `RTL_DEVICE` | `32.8`, `0`, `0` | dongle gain, frequency correction, device index |
| `INPUT`, `INPUT_START` | | replay a `.cu8` file instead of the dongle (testing), with its start time (ISO 8601) |
| `DATA_DIR` | `/data` | where `frames.jsonl` and `state.json` are written (the image sets it; change the volume rather than this) |
| `HA_URL` | | Home Assistant base URL (e.g. `http://homeassistant.local:8123`); enables the statistics push with `HA_TOKEN` (see [Correct dates in the Energy dashboard](#correct-dates-in-the-energy-dashboard-optional)) |
| `HA_TOKEN` | | Home Assistant long-lived access token |
| `HA_UNIT` | `L` | unit of the pushed statistic (`L` or `m³`) |
| `HA_SPREAD` | `0` | `1`: spread a day's consumption evenly over its 24 hours (nicer hourly graph) instead of one block at 00:00; daily/monthly totals are unchanged |
| `HA_STATISTIC` | `cyble2mqtt:<address>_water` | override the statistic id |

In the `/data` volume: `frames.jsonl` (every Homerider frame and every LoRa reading or monthly frame from
your module, for analysis) and
`state.json` (last published state and reading).

---

## Small machines

Burst detection costs about 9 % of one core of an Intel i7-4770S (at 2.4 MS/s); expect 40–50 % on a
Raspberry Pi 4. Decoding runs in a separate process, so it never holds up detection: a LoRa frame takes ~8 s
on the i7 and roughly 30–50 s on a Pi 4 — that only delays publication by a few seconds, twice a day. If the
CPU still can't keep up, dropped samples and bursts are reported in the log rather than lost silently.
A Raspberry Pi 3 or older is likely too slow.

---

## Running without Compose

```sh
docker run -d --name cyble2mqtt --restart unless-stopped \
  --device /dev/bus/usb \
  -v /srv/cyble2mqtt:/data \
  -e METER="1234 5678 9ABC" \
  -e MQTT_HOST=192.168.1.10 -e MQTT_USER=... -e MQTT_PASSWORD=... \
  delphiki/cyble2mqtt:latest
```

---

## Building and testing

```sh
docker build -t cyble2mqtt .               # current architecture
docker build --target test .               # run the tests (synthetic frames, no dongle needed)
./build.sh                                  # tests + images for amd64 and arm64
./build.sh --push ghcr.io/you/cyble2mqtt   # one multi-architecture image in a registry
```

The tests generate **fictional** Homerider and LoRa frames from scratch, modulate them to IQ with noise,
frequency offset and clock drift, and check they decode exactly — including a full replay of the program.
No real meter data is used. Building for arm64 on an x86 machine needs QEMU; under emulation only the quick
tests run (`FULL_TESTS=0`), since LoRa demodulation is ~100× slower there. `FULL_ARM64=1 ./build.sh` runs
them all (hours).

Published images are built in CI by the **Release and publish** workflow (`.github/workflows/docker-publish.yml`).
Run it by hand from the repository's **Actions** tab (*Run workflow*). It picks the version bump **automatically**
from the commits since the last release (Conventional Commits: `feat!:`/`BREAKING CHANGE` → major, `feat:` →
minor, otherwise patch) — or you can force `patch`/`minor`/`major`. It then, in one go: runs the tests,
increments `VERSION` in `cyble2mqtt.py` and the version of the Home Assistant add-on, adds the release's
commits at the top of `ha-app/CHANGELOG.md` (what Home Assistant shows when it offers the update), commits and
tags the release (`vX.Y.Z`), builds and pushes the multi-arch image to Docker Hub as `:X.Y.Z` **and**
`:latest`, and creates the GitHub release with the same notes.

It needs two repository secrets, `DOCKER_USERNAME` and `DOCKER_TOKEN` (a Docker Hub access token). A
version already on Docker Hub is **never overwritten**. The commit is pushed to the default branch, so if that
branch requires pull requests or signed commits, allow the Actions bot to push to it (or relax the rule).

---

## Encrypted meters (family B)

"Encrypted meters" is a historical name: these modules (**Meter mode** `Homerider (decoded)`) never looked
encrypted at all — the Homerider frame, the only thing they put on the air, carries the reading bit-plane
interleaved, and cyble2mqtt now decodes it. `tools/check_decoding.py` is there for anyone who wants to
verify that on their own meter: it runs the same decoder over `frames.jsonl`, shows the index read for each
midnight and, given your utility's figures, says on how many days the two agree to the litre. It ships in
the image, runs locally and sends nothing:

```sh
docker compose exec cyble2mqtt python3 tools/check_decoding.py /data/frames.jsonl
docker compose exec cyble2mqtt python3 tools/check_decoding.py /data/frames.jsonl /data/readings.json
```

`readings.json` (put it in the `data` folder) maps dates to the index **in litres at midnight**, read from
your utility's website, e.g. `{"2026-11-27": 554447, ...}`. The more days, the stronger the check — and on a
family-B meter, which has never been compared with a utility, the result is worth reporting whatever it is.
(This tool replaces `analyze_encryption.py`, which searched for a cipher that turned out not to exist.)

### What a deep analysis of the author's own Homerider frames found

The author's meter is family A, so its reading is in the LoRa frame — but its Homerider frame was analysed in
full (Dec 2026, restricted to its own address) to see whether anything useful hides there. The results,
each reproducible from `frames.jsonl`:

- **It is not AES-encrypted.** `wmbusmeters --analyze` reads the transport header as `not-encrypted`, and the
  payload shows no per-message randomisation: the 08:55 and 20:55 frames of the same day share whole 16-byte
  blocks byte-for-byte and differ only at a few fixed byte positions — something no block cipher (ECB, CBC, or
  CTR with a per-message IV) can produce.
- **It is a proprietary format, not standard OMS.** The CI field is `0x53`, which no public tool decodes
  (`wmbusmeters` 3.1.1 ships 131 drivers, none for HRS/Homerider — "Auto driver: not found"). A standard
  encrypted telegram uses `0x7A`/`0x8A`; `0x53` is Birdz's own transport. (NB: the on-air frame is wM-Bus
  format A, with CRC bytes interleaved — strip them, or wmbusmeters reads a CRC byte as the CI field.)
- **It carries the same record as the LoRa frame — interleaved and error-protected.** Past the header, the
  twelve 16-byte blocks go by pairs, and each pair carries 16 application bytes as eight 16-bit words. A word
  is spread one *bit* per byte over the odd bytes of the pair, on one bit plane; the even bytes carry 16
  parity bits for it the same way. That is why every byte/word search had failed. De-interleaved
  (`homerider.application()`), a daily frame gives 96 bytes:

  | Application bytes | Content |
  |---|---|
  | 0–3 | `02 6e 01 12` (constant) |
  | 4–43 | zeros |
  | 44–94 | **bytes 14–64 of the LoRa frame of the same transmission, verbatim** |
  | 95 | `63` (constant) |

  (Byte 20 of the record is `04` on every daily record; byte 21 is a flag — `20` on some modules, `00` on
  others — not a constant.)

  So the 32-bit index, yesterday's consumption, the 2-day and 16-day consumptions and the temperatures
  are all there, and one parser (`lora.read_record()`) reads both frames. Checked on three weeks of the
  author's frames: the record equals the LoRa bytes on every transmission received both ways (26/26, 51 bytes
  each).
- **The parity is a real error-correcting code.** It is linear, 16 parity bits per 16-bit word, with minimum
  distance 8 and the weight distribution of the Reed–Muller code RM(2,5); it holds on every word of every
  frame captured (1776/1776, the rarer frame types included). cyble2mqtt uses it to *check* a block whose CRC
  bytes were cut off; it does not yet use it to *correct* errors.

- **A second record type lists each day of the previous month.** The low nibble of record byte 14 is the
  record type: `A` for the daily record, `C` for a monthly one (`lora.read_monthly_record()`), sent on the
  3rd and then every 4 days. On the author's module it was seen over Homerider (five transmissions in
  December 2026); whether a LoRa frame comes with it is not established — one carrying the record would be
  read the same way:

  | Record bytes | Content |
  |---|---|
  | 14 | counter (high nibble), record type `C` (low nibble) |
  | 15, low nibble | month number (1–12) |
  | 15 high nibble – 61 | 31 twelve-bit values, little-endian nibbles: one per day of the month, 0 for a day it does not have |
  | 62–64 | twice the offset (see below) |

  A day's consumption is its value **plus an offset**. Checked to the litre against the utility's figures on
  the two months captured: October with no offset (29/29 intervals, and the same monthly total), November
  with an offset of 105 L on each of its 30 days (30/30). The offset is the month's smallest daily consumption less one
  (0 when that day used nothing); see below.

So the Homerider payload is **not a cipher at all** — it is an interleaved, parity-protected copy of the
record, and its daily and monthly records are read.

- **Modules without LoRa carry another record.** Checked on the neighbouring modules heard during a
  temporary capture: same interleaving and parity (242/242 frames with every block CRC good, 27 modules),
  but the application bytes start with `08 00 .. .. .. 63 fd` (byte 0 and byte 5 take other values on a
  few modules, whose records read the same) and have no run of zeros. What is established
  (little-endian, litres; `homerider.read_family_b()` reads all of it but the clock of bytes 11–12 and the
  16-day figure of bytes 22–24):

  | Application bytes | Content |
  |---|---|
  | 3 | usually `00` on one variant of the record and `04` on the other, hence their names below; not always |
  | 57 | what tells the variants apart: `ff` on variant `04`, an hour's volume on variant `00` |
  | 7–10 | index at the moment of transmission |
  | 11–12 | variant `00`: the module's clock, time since midnight in units of 900/512 s (it runs 1 to 6 minutes late on the modules heard) |
  | 13–15 | used since the midnight that started yesterday |
  | 19–21 | used since the midnight before that |
  | 22–24 | used since the midnight 16 days back (6/6 against the history frame of two modules) |
  | 28–31 | variant `00`: used over a 24-hour window |
  | 34–57 | variant `00`: the 24 hourly volumes of that window (see [Is my meter supported?](#is-my-meter-supported)) |
  | 29–31 | variant `04`: used since this morning's midnight (12/12) |
  | 32–40 | variant `04`: the three days before those |

  The evidence is internal consistency: the two transmissions of a day give the same midnight index (41/41
  days), the midnight indexes of consecutive days differ by exactly bytes 19–21 minus bytes 13–15 (72/72),
  and each midnight index lies between the indexes transmitted either side of midnight (24/24). On variant
  `00` yesterday's whole consumption is nowhere in the frame (searched at every offset, 36 morning frames).
  Not understood: bytes 16–18 (probably the same count as bytes 13–15 over a day that turns at about 03:00
  instead of midnight), 25–27 and most of
  bytes 60–94. The full map is in [FRAMES.md](FRAMES.md). The other senders heard (address `18CA…`) are
  repeaters, not meters: their own frames are not read.
- **Some modules send a short frame.** 138 payload bytes instead of 234 (length byte `89`, 9 blocks instead
  of 15): the same daily or monthly record without the 44 application bytes that come before it. Bytes
  14–17 of the record sit in the header (payload bytes 23, 22, 25, 24) and bytes 18–64 follow in three
  pairs of blocks, coded like the six of the long frame (`homerider._record()`). Worked out from two
  frames another user posted, from one module: the parity holds on the four pairs that could be checked,
  the daily frame gives the `04 00` marker, the hour it was sent at and a plausible index, and the frame
  of mid-December gives type `C`, month 11 and daily volumes between 1 and 608. Up to 0.10.0 these frames
  were reported as `incomplete`, as if they had been cut short.
- **The monthly offset is the month's smallest daily consumption, less one.** Seen on the author's November
  and on two other family-A modules, whose table plus offset equals their own daily "yesterday" figure on
  each of the 5 days that could be compared, and whose smallest stored value is 1.

Still not understood: bytes 16, 18, 52, 54, 55 and 59–63 of the daily record (they vary from day to day
but match nothing known), what the position of the small volume in bytes 47–50 stands for, the content of
a third record type (`B`, seen once: it looks like configuration), and the polynomials of a few checksum
bytes (daily record byte 15, header bytes 22, 25 and 38–41). [FRAMES.md](FRAMES.md) lists every byte.

### What that means for a no-LoRa meter

On a family-B meter the Homerider frame is the only source, and cyble2mqtt reads it live: **Index** (as of
the transmission, so it moves twice a day), and on `cyble2mqtt/<address>/homerider` the midnight index and
the consumptions listed under [Is my meter supported?](#is-my-meter-supported). On family A the decode runs
too, as a live cross-check against the LoRa reading (it logs if they ever diverge). Two honest caveats:

- **Never checked against a utility.** These modules send no LoRa frame and their owners' figures are not
  known, so the layout rests on its internal consistency alone. If the figures look wrong on yours, compare
  **Index** with the meter's dial.
- **The midnights are the module's.** Its clock is not synchronised: on the modules whose clock could be
  read, it ran 1 to 6 minutes late.

(The separate UK HRS capture — wmbusmeters issue #2069, a *different* config with CI `0x8C` — *is* flagged
encrypted by wmbusmeters, so this decoder is for the `0x53` Homerider format, not necessarily that
one.)

This is community reverse-engineering, verified against ground truth — not a key, and no key needed.

---

## Home Assistant add-on

If you run Home Assistant OS/Supervised, you can install cyble2mqtt as an **add-on** instead of managing
Compose yourself — same program, configured from the UI, MQTT wired up automatically.

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fdelphiki%2Fcyble2mqtt)

1. Install the **Mosquitto broker** add-on if you don't have an MQTT broker yet.
2. Add this add-on repository: click the button above (it opens your Home Assistant with the URL
   pre-filled), or go to **Settings → Add-ons → Add-on store → ⋮ (top right) → Repositories** and add
   `https://github.com/delphiki/cyble2mqtt` by hand.
3. Install **cyble2mqtt** from the store. It pulls the prebuilt image (no build on the device).
4. In its **Configuration** tab, set `meter`, then **Start**. USB access, the broker, and the Energy-dashboard
   statistics are handled for you (`usb: true`, `services: mqtt:need`, `homeassistant_api: true`).

As an add-on, the Energy-dashboard statistics need **no token**: it writes to Home Assistant directly through
the Supervisor (the `HA_URL`/`HA_TOKEN` above are only for the standalone Docker/Compose setup). It's on by
default; set `ha_stats: false` to turn it off.

The add-on (`ha-app/`) reuses the published image `delphiki/cyble2mqtt:<version>`; its version is bumped
together with each release, so it always matches an image on Docker Hub. Its options are the environment
variables above in lower case (`log_level`, `rtl_gain`, `mqtt_prefix`…), less the ones that make no sense
there: `HA_URL`/`HA_TOKEN` and `TZ` (the Supervisor provides them), `DATA_DIR` and the test-only `INPUT`
(see `ha-app/DOCS.md`).
