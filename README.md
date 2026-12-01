# cyble2mqtt

Listens to an **Itron Cyble G3-ITR** radio module (Homerider / Birdz network, 868 MHz) with an RTL-SDR dongle
and publishes its transmissions to MQTT, with Home Assistant discovery.

Only frames from the configured module are published and stored; other meters nearby are ignored.

Each 16-byte block carries a CRC-16 (wM-Bus polynomial 0x3D65, init 0, stored little-endian): the decoder
re-aligns and, when needed, repairs every block with it. The meter's frame is relayed ~4 s later by a
Homerider repeater with the same content (only bytes 4-9, 20-21 and 36-37 change), so the best copy is used.

The Homerider content itself is encrypted, but ~24-40 s before each transmission the module also sends a
LoRa frame (SF12, 125 kHz, sync word 0x12; seen on 867.7 MHz, all EU868 channels are tried) that is not: it carries the meter reading at midnight
and the consumption of the previous day, in litres (see `lora.py`). Those values match the utility's
published readings to the litre. They are updated once a day and sent twice (around 08:55 and 20:55).
The frame also carries three fields decoded only as hypotheses (temperature, a night-flow figure and the
time of a nightly measurement); they are published as diagnostic sensors, disabled by default, to be
confirmed over time.

## What shows up in Home Assistant

A "Water meter" device with:

| Entity | Content |
|---|---|
| Last transmission | time of the last transmission received (the module transmits every 12 h) |
| Signal | level of the direct frame, in dB above the noise floor |
| Transmission counter | nibble that goes up by 1 at each transmission (0-15) |
| Radio path | `direct`, `relay` or `direct + relay` |
| Frame type | `daily`, `other` or `damaged`; attributes: raw frames in hex and per-block CRC status |
| Meter mode | `Clear (LoRa)` or `Encrypted` — whether the reading is broadcast in clear; attributes: `family` (A/B) and `has_lora`. A "family B" module keeps its reading encrypted, so no Index is available |
| Module silent | problem when no transmission for `SILENCE_MAX_H` hours |
| Index | meter reading at midnight, in litres (`total_increasing`, usable in the Energy dashboard) |
| Consumption yesterday | litres used the previous day |
| Index date | midnight the index refers to |
| Temperature (hypothesis) | likely water/ambient temperature in °C — **unconfirmed**, off by default |
| Night flow (hypothesis) | a daily night-time flow figure (possible leak indicator) — **unconfirmed**, off by default |
| Night measurement time (hypothesis) | time of that night measurement (~02:40) — **unconfirmed**, off by default |

## Running with Docker

```sh
docker build -t cyble2mqtt:0.1.0 .
docker run -d --name cyble2mqtt --restart unless-stopped \
  --device /dev/bus/usb \
  -v /srv/cyble2mqtt:/data \
  -e METER="1234 5678 9ABC" \
  -e MQTT_HOST=192.168.1.x -e MQTT_USER=... -e MQTT_PASSWORD=... \
  cyble2mqtt:0.1.0
```

The dongle can only be used by one program at a time: stop any other capture first.
On the host, the `dvb_usb_rtl28xxu` kernel module must be blacklisted.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `METER` | (required) | module address, printed on the label (e.g. `5322 12.34.56.78.9A.BC` → `1234 5678 9ABC`) |
| `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASSWORD` | `1883` | broker; without `MQTT_HOST`, messages are only written to the log |
| `MQTT_PREFIX` | `cyble2mqtt` | topics `cyble2mqtt/<address>/reading`, `/state`, `/frame`, `/silent`, `/availability` |
| `DISCOVERY_PREFIX` | `homeassistant` | Home Assistant discovery prefix |
| `RTL_FREQ`, `RTL_RATE` | `868.0e6`, `2.4e6` | the band must cover 868.05-868.60 MHz; rate must be a multiple of 600 kHz |
| `RTL_GAIN`, `RTL_PPM`, `RTL_DEVICE` | `32.8`, `0`, `0` | dongle settings |
| `THRESHOLD_DB` | `6` | burst detection threshold above the noise floor |
| `SILENCE_MAX_H` | `13` | delay before the "Module silent" alert |
| `SAVE_IQ` | `0` | `1`: also keep the raw IQ of each frame from the module in `/data/iq/` |
| `INPUT`, `INPUT_START` | | replay a `.cu8` file instead of the dongle (tests), with its start time (ISO 8601) |
| `LOG_LEVEL` | `INFO` | `DEBUG` logs every burst and decoding attempt |
| `DECODE_WORKERS` | `1` | decoding processes; `0` decodes in the main process (more risk of losing samples on a slow CPU) |
| `TZ` | `Europe/Paris` | time zone for logs and timestamps |

In `/data`: `frames.jsonl` (every Homerider and LoRa frame from the module, for analysis) and `state.json` (last published state and reading).

## Building and testing

```sh
docker build -t cyble2mqtt .            # current architecture
docker build --target test .            # runs the tests (fictional frames, no dongle needed)
./build.sh                              # tests + images for amd64 and arm64
./build.sh --push ghcr.io/you/cyble2mqtt   # one multi-architecture image in a registry
```

The tests (`tests/`) generate fictional Homerider and LoRa frames from scratch, modulate them to IQ with
noise, frequency offset and clock drift, and check that they are decoded exactly, including a whole
replay of the program. No real meter data is used. On an x86 machine, building for arm64 needs QEMU
emulation (see `build.sh`); under emulation only the quick tests run (`FULL_TESTS=0`), since LoRa
demodulation is ~100 times slower there. `FULL_ARM64=1 ./build.sh` runs them all (hours).

## Small machines

Burst detection costs about 9 % of one core of an Intel i7-4770S (2.4 MS/s); expect 40-50 % on a
Raspberry Pi 4. Decoding runs in a separate process so it never holds up the detector: a LoRa frame takes
~8 s on the i7 and probably 30-50 s on a Pi 4, which only delays its publication. If the CPU still cannot
keep up, dropped samples and bursts are reported in the log instead of being lost silently.
A Raspberry Pi 3 or older is likely too slow.

## Decoding a meter that sends no LoRa frame

Some modules (here called "family B") do not send the clear LoRa frame; their reading sits, encrypted,
inside the Homerider frame. `outils/analyse_chiffrement.py` helps the community work on those:

```sh
python3 outils/analyse_chiffrement.py /data/frames.jsonl           # describe what the frames contain
python3 outils/analyse_chiffrement.py /data/frames.jsonl releves.json   # + known-plaintext attack
```

`releves.json` is `{"2026-11-27": 554447, ...}`: the index **in litres at midnight**, read from your water
utility's website, for the captured days. The more days (aim for 2-4 weeks), the stronger the analysis.
The tool runs locally, sends nothing, and on the author's own captures concludes that family-B readings are
genuinely encrypted (AES-128, per-meter key): without the key they cannot be read. It is a starting point for
anyone who wants to go further, not a crack.

Two things learned while investigating, both important before anyone spends effort here:

- **The key exists and the water utility holds it.** The Eau du Grand Lyon / Birdz contract states that each
  module has its own wM-Bus encryption and authentication keys, and that a copy is given to the utility. In
  France the utility is now a public body, so a customer can ask for their own meter's key (GDPR right of
  access / CADA). That is the realistic way to get a key — not brute force.
- **A key alone is not enough for these frames.** The Homerider frame is *not* standard OMS wM-Bus: its CI
  field is `0x53` (a standard encrypted telegram uses `0x7A`/`0x8A`), so the transport layer and the way the
  key is applied are proprietary. Standard tools such as wmbusmeters report "driver: unknown" on it (see
  wmbusmeters issue #2069) and cannot use the key directly. Decoding a family-B meter would need both the key
  **and** Birdz's proprietary layer (from documentation or firmware). This image therefore does **not** ship a
  wM-Bus key option: on these frames it would not work and would only give false hope.

## Home Assistant app

`ha-app/config.yaml` is a skeleton: the same code reads `/data/options.json` and gets the broker
credentials from the Supervisor on its own (`services: mqtt:need`). Not tested yet.
