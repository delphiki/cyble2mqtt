# cyble2mqtt

Reads your **Itron Cyble G3-ITR** water-meter module (Homerider / Birdz, 868 MHz) with an RTL-SDR dongle
and publishes the index and daily consumption to MQTT, with Home Assistant discovery.

This add-on runs the same program as the Docker image; it pulls the prebuilt multi-arch image from Docker
Hub and gets the MQTT broker from the Supervisor automatically (install the **Mosquitto broker** add-on
first). Full documentation: <https://github.com/delphiki/cyble2mqtt>.

## Setup

1. Plug the RTL-SDR dongle into the host and start the add-on once so it claims the USB device.
2. In **Configuration**, set `meter` to your module address (printed on the label after the `5322`
   manufacturer code, e.g. `5322 12.34.56.78.9A.BC` → `12.34.56.78.9A.BC`).
3. Start the add-on. A **Water meter** device appears in Home Assistant; values fill in at the next
   transmission (twice a day, at a time of the module's own).

## Options

| Option | Purpose |
|---|---|
| `meter` | **Required.** Module address from the label. |
| `rtl_gain`, `rtl_ppm`, `rtl_device` | Dongle gain, frequency correction, device index. |
| `rtl_freq`, `rtl_rate` | Tuning, in Hz and samples per second (default `868.0e6`, `2.4e6`). The band must cover 868.05–868.60 MHz and the rate be a multiple of 600 kHz. |
| `threshold_db` | Burst-detection threshold above the noise floor (default 6). |
| `silence_max_h` | Hours of silence before the "Module silent" alert (default 13). |
| `decode_workers` | Decoding processes (default 1; `0` decodes in the main process). |
| `save_iq` | Keep the raw IQ of every frame in `/data/iq/` (grows fast). |
| `save_all_iq`, `save_all_iq_max_mb` | Troubleshooting: keep the raw IQ of every burst handed to the decoders, decoded or not, in `/data/iq-all/`. Past the limit (default 500 MB) the oldest files are deleted. |
| `log_level` | `INFO` by default. `DEBUG` also logs every burst, every decoding attempt with the bytes read, and the address of the other modules heard (never published or stored): useful when nothing is received, to tell a mistyped address from a meter out of range. |
| `mqtt_host`, `mqtt_port`, `mqtt_user`, `mqtt_password` | Override the broker; left empty, the Supervisor's broker is used. |
| `mqtt_prefix`, `discovery_prefix` | Topic root (default `cyble2mqtt`) and Home Assistant discovery prefix (default `homeassistant`). |
| `ha_stats` | Write the index to long-term statistics for the Energy dashboard, dated on the real day. **On by default and needs no token** — the add-on talks to Home Assistant through the Supervisor. Set to `false` to disable. |
| `ha_unit` | Unit of that statistic (`L` or `m³`). |
| `ha_spread` | Spread a day's consumption evenly over its 24 hours instead of one block at 00:00. |
| `ha_statistic` | Override the statistic id (default `cyble2mqtt:<address>_water`). |

Modules that send no LoRa frame (**Meter mode** `Homerider (decoded)`) are read from the Homerider frame:
**Index** is then the reading at the moment of transmission, and **Consumption yesterday** only exists on
some of them. That decoding is experimental (see the project README).

A few times a month the module also sends the consumption of each day of the previous month: it shows up as
**Consumption last month** and fills the days the radio missed in that statistic.

The statistic appears as `cyble2mqtt:<address>_water`; add it in **Settings → Dashboards → Energy → Water
consumption**. See the project README for how it works and how to backfill history.
