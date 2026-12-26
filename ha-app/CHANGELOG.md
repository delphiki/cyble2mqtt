## 0.17.0

- read the history frame of family-B modules

## 0.16.1

- read a copy relayed by a repeater of another address series
- tell the two family-B record layouts apart by byte 57, not byte 3

## 0.16.0

- keep the IQ of every burst (SAVE_ALL_IQ) and log the demodulated bytes
- keep the list of supported meters generic

## 0.15.0

- the index of record type D agrees with the utility's export
- read the daily record of a Diehl module and name the record types that are not read

## 0.14.0

- name the module on every decoded frame in the debug log
- bring the README in line with the code
- replace the cipher-hunting tool with a decoding check
- log level and the missing settings as Home Assistant app options
- leave the hourly profile out when its last blocks are damaged

## 0.13.0

- log the address of ignored modules at debug level

## 0.12.1

- log why rtl_sdr stopped
- six corrections found by re-testing every claim against the frames
- 213 is no temperature only on a day without water
- bytes 32-33 are the 16-day consumption, not a time of the night
- the monthly frame is a transmission of its own
- frame reference, family by family and byte by byte

## 0.12.0

- Home Assistant statistics for family-B modules, hourly
- read the hourly profile of family-B modules (variant 0)

## 0.11.0

- tell a whole frame of an unknown length from one cut short
- read the short Homerider frame some modules send

## 0.10.0

- publish the reading from the Homerider frame when LoRa is missed
- keep the statistics going on a day without its LoRa frame

## 0.9.0

- read the record of the modules that send no LoRa frame
- bring the README in line with what is released
- show the icon at the top of the README

## 0.8.1

- give the Home Assistant app an icon and a logo

## 0.8.0

- show the changelog in the Home Assistant app update dialog
- fill the Home Assistant statistics from the monthly frame
- decode the monthly frame, each day of the previous month

## 0.7.0

- read the whole Homerider record, absolute index included
- decode the 2-day consumption and the temperature history

## 0.6.0

- combine the direct and relayed frame copies to recover weak readings

## 0.5.1

- correct the Homerider sensors after the decode breakthrough

## 0.5.0

- decode the Homerider daily record and read family-B meters

## 0.4.0

- add My Home Assistant one-click button to install the add-on repository
- generate release notes from commits, grouped by type
- create a GitHub release with auto-generated notes
- add a table of contents to the README
- HA add-on writes statistics via the Supervisor, no token
- installable Home Assistant add-on
- install from the Docker Hub image instead of building

## 0.3.1

- anchor HA stats sum to zero on the first reading
- log the number of pushed statistics rows, not readings

## 0.3.0

- optional HA_SPREAD to spread daily consumption over 24 hours

## 0.2.1

- date each day's consumption on the right day in HA stats

## 0.2.0

- use DOCKER_USERNAME/DOCKER_TOKEN secrets
- derive the version bump from the commits
- single manual release workflow (bump, build, push)
- tag-driven versioning with overwrite guard
- manual workflow to publish the Docker image
- ship hastats.py in the Docker image
- sync README with the HA statistics option
- correct Energy-dashboard dates with HA statistics
- optional dated-index push to Home Assistant statistics
- Home Assistant statistics module (dated index push)
- rewrite README with install and configuration guide
- i18n: rename tools dir and translate encryption analysis tool to English
- meter mode sensor (family A/B detection)
- project README
- Home Assistant add-on skeleton
- family-B encryption analysis tool
- multi-arch Docker image and compose setup
- synthetic Homerider and LoRa frame suite
- MQTT bridge with Home Assistant discovery
- LoRa frame decoder (reading broadcast in clear)
- Homerider wM-Bus R2 frame decoder

