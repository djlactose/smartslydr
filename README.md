# Lychee Things (SmartSlydr) — Home Assistant Integration

[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://hacs.xyz)
[![GitHub Release](https://img.shields.io/github/v/release/djlactose/smartslydr?display_name=tag&sort=semver)](https://github.com/djlactose/smartslydr/releases/latest)
[![Pre-release](https://img.shields.io/github/v/release/djlactose/smartslydr?include_prereleases&label=pre-release)](https://github.com/djlactose/smartslydr/releases)
[![Downloads](https://img.shields.io/github/downloads/djlactose/smartslydr/total.svg)](https://github.com/djlactose/smartslydr/releases)
[![Validate](https://github.com/djlactose/smartslydr/actions/workflows/validate.yml/badge.svg)](https://github.com/djlactose/smartslydr/actions/workflows/validate.yml)
[![License MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/djlactose/smartslydr.svg)](https://github.com/djlactose/smartslydr/stargazers)

Custom integration that brings **SmartSlydr** devices (sold under the
**LycheeThings** brand) into Home Assistant via the official
[SmartSlydr REST API v0.5](SmartSlydr_REST_API_0_5.pdf).

The integration name in Home Assistant and HACS is **Lychee Things**;
internally the domain is `smartslydr`.

## Features

- **Cover** entity per device — open / close / stop / set position (0–100).
- **Sensors** per device:
  - Temperature (°C native; HA can convert to °F via the entity's UI settings).
  - Humidity (%).
  - WLAN signal (dBm).
  - Sound level (dB).
  - WLAN MAC.
  - Device status (string, e.g. `device is online`).
  - Last operated by — which source last moved the door (app, PetPass / Hub /
    OneButton slot, or RelayTag via Hub).
- **Petpass switch** per device — toggle the door's pet-pass mode on/off.
- **OneButton** and **Voice control** switches per device (configuration
  entities) — enable/disable those device features.
- All entities for one physical SmartSlydr unit are grouped under a single
  device in the Home Assistant device registry.
- Single **DataUpdateCoordinator** drives polling: one `/devices` request per
  scan interval, regardless of entity count (plus a batched `/operation/get`
  only for devices whose `/devices` entry doesn't carry their on/off flags,
  and, for the 30 seconds after a command, for the door's live position,
  which is preferred over the cloud's stored copy in `/devices`).
- If Home Assistant's **Enable polling for changes** system option is off for
  the entry, nothing polls on a schedule and the door's state only updates
  after a command; a repair notice says so.
- A command the cloud answers with anything other than `"status": "success"`
  is reported as a failed service call instead of a silent success.
- Every open, close or position command is confirmed, following
  LycheeThings' guidance: the cloud's `"success"` only means it accepted the
  command, not that the door moved. About 10 seconds after each command the
  integration reads the door's live position. If the door hasn't moved, it
  sends the command again (up to two retries, each checked the same way); if
  it still hasn't moved, it logs a warning, and two such commands in a row
  raise a repair notice. Commands to one door are spaced at least 10 seconds
  apart and wait until the door has stopped; when several arrive while it is
  waiting, only the newest is sent. A stop is always sent at once.
- The cloud ignores a command that matches the position it reports, even when
  that position is wrong. If a command to another position never changed the
  reported one, and a command to the reported position follows, a repair notice
  says the position looks stuck and suggests a power cycle. It clears once the
  reported position changes.
- Authentication, token refresh (with safety margin), and re-auth on refresh
  failure are handled automatically.

## Requirements

- Home Assistant **2025.5.0** or later (declared in `hacs.json`).
- A SmartSlydr account with at least one device already onboarded and
  calibrated through the LycheeThings mobile app.

## Installation

### A) HACS (recommended)

This integration is available in the **default HACS catalog** — no custom
repository setup required.

1. In Home Assistant: **HACS → Integrations**.
2. Search **Lychee Things** and click the result.
3. Click **Download** and confirm.
4. Restart Home Assistant.

If for some reason it isn't visible (e.g. HACS catalog hasn't refreshed
yet, or you're on an older HACS version), fall back to adding it as a
custom repository:

1. **HACS → Integrations → ⋮ (top-right) → Custom repositories**.
2. URL `https://github.com/djlactose/smartslydr`, category **Integration**.
3. Search and install as above.

#### Beta channel

Pre-release builds are published from the `develop` branch as
`vX.Y.Z-beta.N` GitHub releases. To opt in:

- HACS → the Lychee Things integration → ⋮ → **Redownload**.
- In the version selector, enable **Show beta versions** and pick the latest
  `-beta.N` build.

Stable builds come from the `main` branch as `vX.Y.Z` releases. HACS hides
betas from users who haven't opted in.

### B) Manual

1. Download or clone this repo.
2. Copy `custom_components/smartslydr/` into your Home Assistant
   `config/custom_components/` directory (folder name must stay lowercase).
3. Restart Home Assistant.

(No `aiohttp` or other extra Python packages need to be installed —
`aiohttp` ships with Home Assistant core.)

## Configuration

[![Add to your Home Assistant.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=smartslydr)

The button above starts the config flow on your instance. Or do it manually:

1. **Settings → Devices & Services → Add Integration**.
2. Search **Lychee Things** and enter your SmartSlydr **username** (email)
   and **password**.
3. (Optional) Adjust the **Scan Interval** under
   **Settings → Devices & Services → Lychee Things → Configure**. Default is
   300 seconds, minimum 30. Lower values poll the cloud API more often. The
   SmartSlydr API publishes no rate limit, but AWS API Gateway enforces an
   undocumented per-account throttle — see
   [Rate limiting](#the-door-stops-responding-to-openclose-but-everything-looks-online)
   below for why going low is riskier than it looks.

A given email can only be added once — the config flow rejects duplicate
entries.

## Entities & Devices

For each SmartSlydr device the integration creates one entry in the device
registry, plus the entities below (only if the corresponding field appears
in the `/devices` response).

Entities are discovered on every poll, not just at startup: a door added in
the LycheeThings app, or a field a device starts reporting after a firmware
update, gets its entities on the next poll with no restart or reload. If a
device disappears from `/devices`, or stops reporting a field, the affected
entities become **unavailable** instead of showing their last value. They
are not deleted automatically; remove them from the device page if the
change is permanent. While `/devices` reports a door's `status` as offline,
its cover and switches are unavailable too; the Status sensor stays up so
you can see why. When the door comes back, the integration discards the
position it had and reads it again, then polls quickly for 30 seconds (at most
once every 5 minutes). This only re-reads what the SmartSlydr cloud has: if the
cloud's own position is wrong, power cycling the door is what corrects it.

| Entity                       | Source field    | Notes                                   |
|------------------------------|-----------------|-----------------------------------------|
| Cover (`cover.*`)            | `position`      | 0 = closed, 100 = open, 200 = stop cmd. |
| Temperature (`sensor.*`)     | `temperature`   | °C; HA converts to °F per user pref.    |
| Humidity (`sensor.*`)        | `humidity`      | %                                       |
| WLAN signal (`sensor.*`)     | `wlansignal`    | dBm                                     |
| Sound (`sensor.*`)           | `sound`         | dB                                      |
| WLAN MAC (`sensor.*`)        | `wlanmac`       | string                                  |
| Status (`sensor.*`)          | `status`        | e.g. `device is online`                 |
| Last operated by (`sensor.*`)| `operatedby`    | decoded source; raw code in `code` attr |
| Petpass switch (`switch.*`)  | `petpass`       | see note below                          |
| OneButton (`switch.*`)       | `onebutton`     | config entity; see note below           |
| Voice control (`switch.*`)   | `voicecontrol`  | config entity; see note below           |

The Petpass switch is always created. OneButton and Voice control are created
when `/devices` reports those fields, or, if it doesn't, when the device
answers them via `/operation/get`. The integration asks once at startup and
again every 6 hours, so a device that doesn't support a flag costs almost
nothing. A device that does is read from `/operation/get` on every poll.
Voice control and OneButton appear under the device's **Configuration**
section, not under Controls. All three read their on/off state
from the `"0"`/`"1"` value in `/devices` (API v0.5) and are toggled via
`/operation` with value `0` or `1`. If a device's `/devices` entry doesn't
carry a readable value (older backends sent `petpass` as a list of allowed-pet
slots), the state is fetched from `/operation/get` instead, and the Petpass
switch exposes that slot list as an `allowed_pets` attribute.

#### Last operated by

The `operatedby` code is read as three digits (`"20"` → `"020"`):

| Code                                   | Sensor state                         |
|----------------------------------------|--------------------------------------|
| `020`                                  | `Application`                        |
| `00N`, N = 1–6                         | `PetPass / Hub / OneButton slot N`   |
| `H0N`, H = 1–9, N = 1–6                | `RelayTag H via Hub N`               |
| anything else                          | `Unknown (<code>)`                   |

### Stop command

`cover.stop_cover` sends the documented stop value (`position = 200`) per the
API spec.

### Cover animation and calibration

The cover entity animates smoothly while a move is in flight. Because the
SmartSlydr REST API doesn't push the door's physical position as it
moves, the integration interpolates locally based on a per-device
*move duration* — how long a full open or close takes — and reconciles
against the polled position every few seconds (drift > 10 % triggers a
snap to the polled value).

- **Auto-calibration**: the first full open or close (0 → 100 or 100 → 0)
  measures how long the door took and stores it as the calibrated
  duration. Because polls only come every few seconds, the time is
  estimated from the last poll that caught the door on its way, not
  taken from the poll that first saw it arrive. Subsequent moves
  animate at that rate, and a partial move animates over its share of
  the full time (a 20 % move over a fifth of it).
- **Until calibration completes**, animation uses a 10-second default.
  A measured or stored duration under 3 seconds is treated as a bad
  sample and ignored, and calibration only times a move whose starting
  position the last poll confirmed. Storing a calibration does not reload
  the integration.
- **Recalibration**: call the `smartslydr.recalibrate_cover` service from
  Developer Tools → Actions (or wire it to a button) to clear the
  calibrated value. Target the cover entities, or a device or area that
  holds them. The next full traversal recalibrates.
- **Manual override**: an advanced user can put
  `move_duration_<device_id>: <seconds>` directly into the entry's
  options (via HA's `core.config_entries` storage); the override beats
  calibration and the default. There is no UI for this today.

## Debug logging and diagnostics

For per-request request/response bodies, click **Enable debug logging**
on the integration's settings page (**Settings → Devices & Services →
Lychee Things**). Bearer tokens (`access_token`, `refresh_token`) are
redacted before they reach the log. Click **Disable debug logging**
when you're done — HA writes the captured output to a download file
and reverts the log level.

For a one-shot point-in-time snapshot without enabling debug logging at
all, use the **Download diagnostics** button on the same page. It
returns a JSON file with the current coordinator data and entry
options; account email, password, tokens, and MAC addresses are
redacted.

Each door's device page (**Download diagnostics**) also offers a
per-device file with just that door's raw `/devices` entry and its
petpass / OneButton / Voice control states. If an entity you expect is
missing, check whether its field (e.g. `onebutton`) appears there.

Diagnostics downloads often don't save anything in the mobile Companion
app. As an alternative that works on a phone, the **Status** sensor's
`reported_fields` attribute lists the field names (no values) that
`/devices` returns for that door: open the Status sensor, then
**⚙ → Attributes**.

> Older versions of this integration used a manually-created
> `input_boolean.smartslydr_debug_mode` helper to gate debug logs. That
> helper is no longer used and can be deleted.

## Troubleshooting

### `Unexpected /devices response: { 'errorType': 'TypeError', ... }`

This is the **upstream Lambda backend** crashing — not the integration. The
integration surfaces a "SmartSlydr backend returned an unexpected response"
repair card in **Settings → System → Repairs** when this happens, and
auto-clears it once the API recovers. Check whether the LycheeThings mobile
app can still see your devices; if it can, the public REST API has regressed
and is worth reporting to SmartSlydr support. No manual action is needed on
the HA side — the next successful poll restores normal operation.

### The door stops responding to open/close but everything looks online

Symptom: the integration and its entities show as available, sensors keep
updating, the door works from the physical remote and the LycheeThings app —
but `cover.open_cover` / `cover.close_cover` from Home Assistant do nothing.

Check **Settings → System → Logs** for:

```text
Failed to fetch petpass states on N consecutive poll(s) ... 429
SmartSlydr has rate-limited this account on 5 consecutive polls
```

AWS API Gateway enforces an undocumented per-account request throttle in
front of the SmartSlydr backend, and **reads and writes share the same
quota**. Once polling exhausts it, `/operation/get` (the petpass state read)
*and* `/operation` (your open/close commands) both start returning HTTP 429.
Because `/devices` is throttled separately and usually keeps working, the
integration goes on reporting healthy while every command is being rejected.

A sustained throttle is almost always a scan interval set too low. On
backends that report the petpass/OneButton/Voice control flags in `/devices`
(API v0.5) each poll costs one request; otherwise it costs two (`/devices` +
`/operation/get`). Either way, 10 seconds is roughly 24× the request rate of the
300-second default and reliably trips the limit.

**Fix:** raise the **Scan Interval** under **Configure** (300 is the default,
30 the enforced minimum), then wait a few minutes for the limit to reset.
Values below 30 seconds stored by older versions of this integration are
clamped at startup, with a warning in the log.

The integration raises a **"SmartSlydr is rate-limiting this account"** repair
card after five consecutive throttled polls and clears it once a poll gets
through.

### `auth_failed` when adding the integration

Your username (account email) or password is wrong. Reset via the
LycheeThings mobile app and try again.

### `cannot_connect` when adding the integration

The integration couldn't reach
`https://34yl6ald82.execute-api.us-east-2.amazonaws.com/prod` — typically a
network or DNS issue on the HA host, or AWS service disruption. Retry; HA
will not auto-retry the config flow itself, but it will auto-retry an
already-set-up entry on the next scan interval.

### Entities go stale

Polling errors after first setup are surfaced via the standard HA "device
unavailable" UI. The coordinator keeps retrying with backoff — there's no
need to reload manually unless the issue persists for several intervals.

### A new device added to the account doesn't appear

Entities are created at integration setup. After adding a device in the
LycheeThings mobile app, **reload the integration**:
**Settings → Devices & Services → Lychee Things → ⋮ → Reload**.

## Known limitations

### Door-button accessories are not separate devices

The LycheeThings mobile app exposes a "door button" (OneButton) accessory.
REST API v0.5 adds a per-door `onebutton` flag, which the integration
exposes as the **OneButton** switch to enable or disable the feature, and
a press shows up in the **Last operated by** sensor as a OneButton slot.
The accessory itself is still not returned by `GET /devices`, so it does
not appear as its own device in Home Assistant.

### Petpass allowed-pet list

The petpass switch toggles the door's pet-pass mode on/off. REST API v0.5
reports `petpass` as a plain on/off value and no longer includes the
allowed-pet slot list, so the `allowed_pets` attribute only appears on
backends that still send it. **Editing that list is not supported** — the
public API only documents the `petpass` on/off command via `/operation`,
and speculative-command probing showed the upstream silently no-ops
unrecognized commands. Edit slots in the LycheeThings mobile app.

## Reporting bugs

Open an issue at
[github.com/djlactose/smartslydr/issues](https://github.com/djlactose/smartslydr/issues).
Please include:

- The integration version (HACS shows it; or read `manifest.json`).
- HA version (**Settings → About**).
- Relevant lines from `home-assistant.log`, ideally with debug logging
  enabled (see above).

## Development

A `Dockerfile` and `.devcontainer/devcontainer.json` are included to spin
up a local HA instance with this integration mounted at
`/config/custom_components/smartslydr/`. From the repo root:

```bash
docker build -t smartslydr-ha .
docker run --rm -p 8123:8123 -v $PWD/custom_components/smartslydr:/config/custom_components/smartslydr smartslydr-ha
```

Then visit <http://localhost:8123>.

CI (`.github/workflows/validate.yml`) runs HACS validation and `hassfest`
on every push and PR, plus weekly. Releases are automated by
`.github/workflows/release.yml`:

- Push to `main` → tag `vX.Y.Z` (using `manifest.json` version) → stable
  GitHub release.
- Push to `develop` → tag `vX.Y.Z-beta.N` (auto-incrementing) → pre-release.
  A push that doesn't change `custom_components/smartslydr` publishes nothing.

Every release needs written notes: replace the text in
`release-notes/beta.md` or `release-notes/stable.md` first. Without new notes
the release stops before anything is published. See
[`release-notes/README.md`](release-notes/README.md).

To cut a stable release, bump `version` in
`custom_components/smartslydr/manifest.json`, write
`release-notes/stable.md` and merge to `main`.

## Support the project

If this integration is useful to you and you'd like to say thanks, you can
buy me a coffee:

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-djlactose-yellow?logo=buy-me-a-coffee&logoColor=black)](https://www.buymeacoffee.com/djlactose)

Sponsorship is appreciated but never required — bug reports, fixes, and
documentation improvements are equally welcome via the
[issue tracker](https://github.com/djlactose/smartslydr/issues).

## License

MIT — see [`LICENSE`](LICENSE).
