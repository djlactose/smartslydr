# config/custom_components/smartslydr/__init__.py

import asyncio
import inspect
import logging
import time
from datetime import timedelta

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import (
    config_validation as cv,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.service import async_extract_entity_ids
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api_client import (
    SmartSlydrApiClient,
    SmartSlydrApiError,
    SmartSlydrAuthError,
    SmartSlydrRateLimitError,
)
from .const import (
    CALIBRATED_DURATION_OPTION_PREFIX,
    CONF_BASE_URL,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_BASE_URL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MIN_SCAN_INTERVAL,
    PLATFORMS,
    SERVICE_RECALIBRATE_COVER,
)
from .helpers import (
    TOGGLE_FLAGS,
    SmartSlydrCoordinatorData,
    coerce_flag_bool,
    coerce_position,
    delete_command_issues,
    device_is_offline,
    iter_devices_in_rooms,
)

_LOGGER = logging.getLogger(__name__)

ISSUE_UPSTREAM_UNEXPECTED = "upstream_unexpected_response"
ISSUE_UPSTREAM_UNAVAILABLE = "upstream_unavailable"
ISSUE_RATE_LIMITED = "rate_limited"
# Per-entry (the issue id carries the entry id): raised while HA's
# "Enable polling for changes" system option is off for the entry.
ISSUE_POLLING_DISABLED = "polling_disabled"

# Cleared by any successful /devices poll. ISSUE_RATE_LIMITED is
# deliberately NOT in here: /devices and /operation/get are throttled
# independently, so a working /devices poll says nothing about whether
# we're still being rate-limited - and clearing the card on that basis is
# exactly how a four-hour throttle stayed invisible.
_TRANSIENT_ISSUES = (ISSUE_UPSTREAM_UNEXPECTED, ISSUE_UPSTREAM_UNAVAILABLE)

# How many consecutive rate-limited polls before we raise the repair
# card. A single 429 is a blip worth riding out silently; a run of them
# is a configuration problem the user has to act on. Five polls is
# ~2.5 minutes at the minimum scan interval.
RATE_LIMIT_STRIKES = 5

# Once the card is up, re-log at this interval (in polls) so a long
# throttle leaves a trail without the 1176-identical-warnings problem
# that made the original report so hard to read.
RATE_LIMIT_LOG_EVERY = 50


def _issue_id(key: str, entry: ConfigEntry) -> str:
    """Repair issue id for one config entry.

    Issue ids used to be global, so with two SmartSlydr accounts one
    account's successful poll deleted the other account's card, and the
    fix flow refreshed (or reset the URL of) every account at once.
    """
    return f"{key}_{entry.entry_id}"


def _create_issue(hass: HomeAssistant, entry: ConfigEntry, key: str) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(key, entry),
        # Fixable so the card has a "Submit" button that runs a retry
        # via repairs.py instead of only the dismiss-forever "Ignore"
        # button. Submit doesn't mark the issue dismissed-by-version,
        # so the card reappears if the underlying problem recurs.
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=key,
        translation_placeholders={"title": entry.title},
        data={"entry_id": entry.entry_id},
    )


def _clear_transient_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for key in _TRANSIENT_ISSUES:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(key, entry))


_ENTRY_ISSUES = (*_TRANSIENT_ISSUES, ISSUE_RATE_LIMITED, ISSUE_POLLING_DISABLED)


def _delete_entry_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for key in _ENTRY_ISSUES:
        ir.async_delete_issue(hass, DOMAIN, _issue_id(key, entry))
    delete_command_issues(hass, entry.entry_id)


def _delete_legacy_issues(hass: HomeAssistant) -> None:
    """Drop cards left under the old global (account-less) issue ids."""
    for key in (*_TRANSIENT_ISSUES, ISSUE_RATE_LIMITED):
        ir.async_delete_issue(hass, DOMAIN, key)


# Adaptive polling: when a user issues a command, we want to see real
# state quickly (so optimistic writes get reconciled). Drop the poll
# interval to FAST_POLL_INTERVAL_S for FAST_POLL_DURATION_S, then revert.
#
# 5s/30s was the original (12 requests in 30s, since each poll hits
# /devices and /operation/get). That tripped 429s on the upstream AWS
# API Gateway when several covers were polled concurrently. 10s/30s
# gives the local interpolation enough reconciliation samples while
# halving the request rate during the fast window.
FAST_POLL_INTERVAL_S = 10
FAST_POLL_DURATION_S = 30

# onebutton / voicecontrol support probing. The v0.5 spec shows both in
# /devices, but a real account with a door button got no OneButton
# switch, so the live /devices evidently doesn't always carry them. The
# spec also documents both as /operation/get commands, so for a device
# whose /devices entry lacks one we ask /operation/get directly. A
# device that answers is treated as supporting the flag and fetched
# every poll from then on (the same request budget as before v0.5,
# when petpass always came from /operation/get). A device that doesn't
# answer is re-probed every PROBE_INTERVAL_S, so a firmware update that
# adds support is picked up without a reload but an unsupported device
# costs one extra command entry every few hours, not every poll.
PROBED_FLAGS = ("onebutton", "voicecontrol")
PROBE_INTERVAL_S = 6 * 60 * 60
# After a failed probe request (throttle, network), retry sooner than
# PROBE_INTERVAL_S but not on every poll.
PROBE_RETRY_S = 10 * 60

# Live position reads (issue #4). The position in /devices is the
# cloud's stored copy, and a report showed it lagging the real door by
# minutes - in the same window the cloud kept saying "closed" to the
# LycheeThings app too. The v0.5 spec also documents "position" as an
# /operation/get command that answers with a per-device status, so for
# the FAST_POLL_DURATION_S after a command (the window where the user
# is watching the door move) each poll asks for it there and the cover
# prefers that answer over /devices.
#
# It is deliberately limited to the fast-poll window: an idle poll on
# v0.5 data costs one request, and spending a second one on every poll
# would double the account's request rate for every user. A fast-poll
# window adds at most FAST_POLL_DURATION_S / FAST_POLL_INTERVAL_S + 1
# /operation/get calls per command, the same budget every poll had
# before v0.5.
LIVE_POSITION_COMMAND = "position"
# A live reading is carried past the fast-poll window only while
# /devices still reports what it did when the reading was taken, and
# never longer than this. The cap keeps a reading taken mid-move (a
# door slower than the fast-poll window) from outliving its use when
# /devices never changes.
LIVE_POSITION_MAX_AGE_S = 15 * 60

# Re-reading a door that comes back online (issue #4). LycheeThings traced
# one report to a door that kept dropping off the network, which left the
# cloud's saved position out of step with the door. When /devices shows a
# door back after being offline or missing, the position read before the
# drop is discarded, /operation/get is asked for a new one, and a
# fast-poll window follows, since the door may take a few seconds to
# report in.
#
# This only re-reads what the cloud has. The v0.5 API has no call that
# makes a door report its real position; per LycheeThings only restarting
# the door does. And it only fires if /devices says "offline", which it
# did not for the reported door while the LycheeThings app did.
#
# A flapping door would otherwise keep the account in fast polling and
# into the rate limit, so a window starts at most once per this interval.
RECONNECT_FAST_POLL_COOLDOWN_S = 5 * 60


class SmartSlydrCoordinator(DataUpdateCoordinator):
    """Coordinator that supports a temporary fast-poll window."""

    def __init__(self, hass: HomeAssistant, *, default_interval: timedelta, **kwargs):
        super().__init__(hass, **kwargs)
        self._default_interval = default_interval
        self._restore_handle = None
        # Consecutive polls rejected with HTTP 429, from either endpoint.
        # Drives the rate-limit repair card and its log throttling.
        self.rate_limit_strikes = 0
        # Consecutive non-429 /operation/get failures (the flag-state
        # fallback for devices whose /devices entry lacks them). Tracked separately
        # only so the warning that used to fire on every poll can be
        # throttled the same way.
        self.petpass_failures = 0
        # (device_id, flag) pairs that /devices omits but /operation/get
        # answers - fetched every poll. See PROBED_FLAGS.
        self.opget_flags: set[tuple[str, str]] = set()
        # (device_id, flag) -> monotonic time of the next support probe.
        self.next_probe: dict[tuple[str, str], float] = {}
        # True for FAST_POLL_DURATION_S after a command. While it is set,
        # each poll also asks /operation/get for the live door position
        # (see LIVE_POSITION_COMMAND).
        self.fast_poll_active = False
        # Doors last seen offline in /devices, or gone from it.
        self.offline_devices: set[str] = set()
        # Monotonic time before which a reconnect starts no fast polling.
        self.next_reconnect_fast_poll = 0.0

    def note_connectivity(self, devices: list[dict]) -> set[str]:
        """Track which doors are offline; return those that just came back."""
        present = {dev["device_id"] for dev in devices}
        if self.data is not None:
            self.offline_devices |= {
                dev["device_id"]
                for dev in iter_devices_in_rooms(self.data.rooms)
                if dev.get("device_id") and dev["device_id"] not in present
            }
        offline = {dev["device_id"] for dev in devices if device_is_offline(dev)}
        back = (self.offline_devices & present) - offline
        self.offline_devices = (self.offline_devices - back) | offline
        return back

    @callback
    def trigger_fast_poll(self) -> None:
        """Drop to fast polling for FAST_POLL_DURATION_S, then restore.

        Idempotent: a second call inside the window cancels and reschedules
        the restore (the window slides) rather than nesting timers.
        """
        self.start_fast_poll_window()
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def start_fast_poll_window(self) -> None:
        """Start (or extend) the fast-poll window without polling right now.

        Called on its own from inside a poll, whose end schedules the next
        one at the new interval.
        """
        self.update_interval = timedelta(seconds=FAST_POLL_INTERVAL_S)
        self.fast_poll_active = True
        if self._restore_handle is not None:
            self._restore_handle()
        self._restore_handle = async_call_later(
            self.hass, FAST_POLL_DURATION_S, self._restore_default_interval
        )

    @callback
    def _restore_default_interval(self, _now) -> None:
        self._restore_handle = None
        self.fast_poll_active = False
        self.update_interval = self._default_interval


def _resolve_scan_interval(entry: ConfigEntry) -> int:
    """Return the entry's scan interval, clamped to MIN_SCAN_INTERVAL."""
    configured = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    try:
        seconds = int(configured)
    except (TypeError, ValueError):
        _LOGGER.warning(
            "Ignoring non-numeric scan_interval %r; using %ds",
            configured,
            DEFAULT_SCAN_INTERVAL,
        )
        return DEFAULT_SCAN_INTERVAL
    if seconds < MIN_SCAN_INTERVAL:
        _LOGGER.warning(
            "Configured scan interval of %ds is below the %ds minimum and "
            "would get this account rate-limited by the SmartSlydr API "
            "(which would also start rejecting open/close commands). "
            "Polling at %ds instead - update the value in the "
            "integration's options to silence this warning",
            seconds,
            MIN_SCAN_INTERVAL,
            MIN_SCAN_INTERVAL,
        )
        return MIN_SCAN_INTERVAL
    return seconds


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    username = entry.data[CONF_USERNAME]
    password = entry.data[CONF_PASSWORD]

    session = async_get_clientsession(hass)
    base_url = entry.options.get(CONF_BASE_URL, DEFAULT_BASE_URL)
    client = SmartSlydrApiClient(username, password, session, base_url=base_url)

    hass.data.setdefault(DOMAIN, {})
    _delete_legacy_issues(hass)

    # Clamp rather than trust the stored value. The options flow used to
    # accept a 10s minimum, so entries configured under the old schema
    # still carry sub-floor values and would otherwise keep polling at a
    # rate that gets the account throttled. Re-validating here also
    # covers options edited directly in core.config_entries.
    scan_interval = _resolve_scan_interval(entry)

    @callback
    def _note_rate_limit(err: Exception) -> None:
        """Record a throttled poll, escalating once it stops being a blip.

        Logging is throttled deliberately. The previous code logged one
        warning per failed poll, which on a real report meant 1176
        identical lines in four hours - enough noise to bury the two
        lines that actually explained the outage.
        """
        coordinator.rate_limit_strikes += 1
        strikes = coordinator.rate_limit_strikes
        if strikes < RATE_LIMIT_STRIKES:
            _LOGGER.debug("SmartSlydr rate-limited (strike %d): %s", strikes, err)
            return
        if strikes == RATE_LIMIT_STRIKES:
            _LOGGER.warning(
                "SmartSlydr has rate-limited this account on %d consecutive "
                "polls (scan interval %ds). Open/close commands share the "
                "same quota and are likely being rejected too. Raise the "
                "scan interval in the integration's options: %s",
                strikes,
                scan_interval,
                err,
            )
            _create_issue(hass, entry, ISSUE_RATE_LIMITED)
            return
        if strikes % RATE_LIMIT_LOG_EVERY == 0:
            _LOGGER.warning(
                "SmartSlydr is still rate-limiting this account "
                "(%d consecutive polls): %s",
                strikes,
                err,
            )

    @callback
    def _clear_rate_limit() -> None:
        if coordinator.rate_limit_strikes:
            if coordinator.rate_limit_strikes >= RATE_LIMIT_STRIKES:
                _LOGGER.info(
                    "SmartSlydr rate limit cleared after %d throttled polls",
                    coordinator.rate_limit_strikes,
                )
            coordinator.rate_limit_strikes = 0
        ir.async_delete_issue(hass, DOMAIN, _issue_id(ISSUE_RATE_LIMITED, entry))

    @callback
    def _note_petpass_failure(err: Exception) -> None:
        """Log a non-throttle /operation/get failure, with the same throttling."""
        coordinator.petpass_failures += 1
        failures = coordinator.petpass_failures
        if failures == 1 or failures % RATE_LIMIT_LOG_EVERY == 0:
            _LOGGER.warning(
                "Failed to fetch petpass states on %d consecutive poll(s) "
                "(keeping last known): %s",
                failures,
                err,
            )
        else:
            _LOGGER.debug("Failed to fetch petpass states (attempt %d): %s", failures, err)

    async def _async_update_data():
        try:
            rooms = await client.get_devices()
        except SmartSlydrAuthError as err:
            # Triggers HA's reauth flow (a "Repair credentials" card on
            # the integration page). User re-enters the password without
            # losing entity history.
            raise ConfigEntryAuthFailed(str(err)) from err
        except SmartSlydrRateLimitError as err:
            # Caught ahead of SmartSlydrApiError (its parent) so the user
            # gets the rate-limit card, which tells them to raise the
            # scan interval, rather than one blaming the backend.
            _note_rate_limit(err)
            raise UpdateFailed(str(err)) from err
        except SmartSlydrApiError as err:
            # SmartSlydrApiError messages are sanitized at construction
            # (no upstream payload echo), safe to surface. Also signal a
            # repair issue so the user sees a clear "this is server-side"
            # explanation on the integration page.
            _create_issue(hass, entry, ISSUE_UPSTREAM_UNEXPECTED)
            raise UpdateFailed(str(err)) from err
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            # aiohttp.ClientError is the parent of ClientResponseError,
            # ClientConnectorError, and aiohttp.InvalidURL. OSError covers
            # raw socket/DNS errors that aren't always wrapped. Any of
            # these warrants a repair card with the URL-reset fix flow.
            _create_issue(hass, entry, ISSUE_UPSTREAM_UNAVAILABLE)
            _LOGGER.warning(
                "SmartSlydr backend unreachable (%s): %s",
                type(err).__name__,
                err,
            )
            raise UpdateFailed("Error fetching devices") from err
        except Exception as err:
            # Truly unexpected (likely a Python-side bug). Still surface a
            # repair card so the user has access to the URL-reset fix
            # flow if that turns out to be the underlying cause; the full
            # traceback hits the log so the bug stays diagnosable.
            _create_issue(hass, entry, ISSUE_UPSTREAM_UNAVAILABLE)
            _LOGGER.exception("Unexpected error fetching devices")
            raise UpdateFailed("Error fetching devices") from err

        # Successful poll - clear any stale repair cards.
        _clear_transient_issues(hass, entry)

        devices = [
            dev for dev in iter_devices_in_rooms(rooms) if dev.get("device_id")
        ]

        # API v0.5 reports petpass, onebutton and voicecontrol as "0"/"1"
        # directly in /devices, so in the normal case the flag states come
        # for free with the poll we already made. Older backends sent
        # /devices.petpass as a list of allowed-pet slots (configuration,
        # not state), so for any device whose /devices entry has no
        # parseable petpass we still ask /operation/get. onebutton and
        # voicecontrol fall back the same way when /devices carries the key
        # in a shape we can't read; when /devices omits them entirely they
        # are probed via /operation/get instead (see PROBED_FLAGS).
        #
        # On a transient failure (429, network blip), retain the previous
        # poll's states - clearing them would flip every switch to OFF in
        # the UI for one cycle, which is a worse lie than showing slightly
        # stale data.
        prev = coordinator.data
        prev_states = {
            flag: (prev.flag_states(flag) if prev is not None else {})
            for flag in TOGGLE_FLAGS
        }
        states: dict[str, dict[str, bool]] = {flag: {} for flag in TOGGLE_FLAGS}
        fallback: list[dict] = []
        probes: list[tuple[str, str]] = []
        now = time.monotonic()
        for dev in devices:
            did = dev["device_id"]
            for flag in TOGGLE_FLAGS:
                if flag not in dev and flag != "petpass":
                    key = (did, flag)
                    if key in coordinator.opget_flags:
                        fallback.append({"device_id": did, "command": flag})
                        if did in prev_states[flag]:
                            states[flag][did] = prev_states[flag][did]
                    elif now >= coordinator.next_probe.get(key, 0.0):
                        fallback.append({"device_id": did, "command": flag})
                        probes.append(key)
                    continue
                parsed = coerce_flag_bool(dev.get(flag))
                if parsed is not None:
                    states[flag][did] = parsed
                    continue
                fallback.append({"device_id": did, "command": flag})
                # Keep last known until /operation/get answers.
                if did in prev_states[flag]:
                    states[flag][did] = prev_states[flag][did]

        # Live positions: carry over the previous reading while /devices
        # still reports the value it reported when that reading was
        # taken - i.e. while /devices hasn't caught up with or moved
        # past it. Once /devices changes, it is newer than our reading
        # and wins again. A door that just came back online starts over:
        # whatever was read before it dropped off says nothing now.
        reconnected = coordinator.note_connectivity(devices)
        for dev in devices:
            if dev["device_id"] in reconnected:
                _LOGGER.info(
                    "%s is back online; reading its position again",
                    dev.get("devicename", dev["device_id"]),
                )
        prev_live = prev.live_positions if prev is not None else {}
        live_positions: dict[str, tuple[int, int | None, float]] = {}
        position_cmds: list[dict] = []
        for dev in devices:
            if "position" not in dev:
                continue
            did = dev["device_id"]
            devices_pos = _coerce_position(dev.get("position"))
            prev_reading = prev_live.get(did)
            if (
                prev_reading is not None
                and did not in reconnected
                and prev_reading[1] == devices_pos
                and now - prev_reading[2] < LIVE_POSITION_MAX_AGE_S
            ):
                live_positions[did] = prev_reading
            if coordinator.fast_poll_active or did in reconnected:
                position_cmds.append(
                    {"device_id": did, "command": LIVE_POSITION_COMMAND}
                )

        rate_limited = False
        if fallback or position_cmds:
            fallback_count = len(fallback)
            fallback.extend(position_cmds)
            try:
                statuses = await client.get_status(fallback)
            except SmartSlydrRateLimitError as err:
                # Keep the last-known states (see above), but unlike any
                # other failure here this one has to escalate: being
                # throttled on /operation/get means writes to /operation
                # are being rejected too, so the user's open/close
                # commands are silently failing while the integration
                # otherwise looks perfectly healthy.
                _note_rate_limit(err)
                rate_limited = True
                for key in probes:
                    coordinator.next_probe[key] = now + PROBE_RETRY_S
            except Exception as err:
                _note_petpass_failure(err)
                for key in probes:
                    coordinator.next_probe[key] = now + PROBE_RETRY_S
            else:
                coordinator.petpass_failures = 0
                # Success: drop the carried-over values for everything we
                # asked about, so a value the backend no longer reports
                # doesn't linger.
                for cmd in fallback[:fallback_count]:
                    states[cmd["command"]].pop(cmd["device_id"], None)
                asked_position = {cmd["device_id"] for cmd in position_cmds}
                for st in statuses or []:
                    if not isinstance(st, dict):
                        continue
                    did = st.get("device_id")
                    if did is None:
                        continue
                    if did in asked_position and LIVE_POSITION_COMMAND in st:
                        live = _coerce_position(st.get(LIVE_POSITION_COMMAND))
                        status = str(st.get("status", "success")).strip().lower()
                        if live is not None and status == "success":
                            devices_pos = next(
                                (
                                    _coerce_position(d.get("position"))
                                    for d in devices
                                    if d["device_id"] == did
                                ),
                                None,
                            )
                            if devices_pos is not None and live != devices_pos:
                                _LOGGER.debug(
                                    "Live position for %s is %d; /devices says %d",
                                    did,
                                    live,
                                    devices_pos,
                                )
                            live_positions[did] = (live, devices_pos, now)
                    for flag in TOGGLE_FLAGS:
                        if flag not in st:
                            continue
                        raw = st.get(flag)
                        parsed = coerce_flag_bool(raw)
                        if parsed is None:
                            # Unrecognized shape - log at warning and
                            # keep the previous value if any.
                            _LOGGER.warning(
                                "Unrecognized %s value for %s: %r (type %s)",
                                flag,
                                did,
                                raw,
                                type(raw).__name__,
                            )
                            if did in prev_states[flag]:
                                states[flag][did] = prev_states[flag][did]
                            continue
                        states[flag][did] = parsed

                # Record which probed flags the backend actually answered,
                # and drop any previously-supported one that has stopped
                # answering so its switch goes unavailable rather than
                # freezing on a stale value.
                for cmd in fallback[:fallback_count]:
                    did, flag = cmd["device_id"], cmd["command"]
                    key = (did, flag)
                    if key not in coordinator.opget_flags and key not in probes:
                        # An ordinary fallback (petpass, or a field /devices
                        # carries in an unreadable shape) - not a probe.
                        continue
                    if did in states[flag]:
                        if key not in coordinator.opget_flags:
                            _LOGGER.info(
                                "%s is not in /devices for %s, but "
                                "/operation/get answers it; reading it from there",
                                flag,
                                did,
                            )
                        coordinator.opget_flags.add(key)
                        coordinator.next_probe.pop(key, None)
                    else:
                        coordinator.opget_flags.discard(key)
                        coordinator.next_probe[key] = now + PROBE_INTERVAL_S

        # This poll got through without a throttle rejection, so retire
        # the strike count and the card. Done at the end of the poll
        # rather than off the back of a successful /devices call: the two
        # endpoints are throttled independently, and clearing on /devices
        # alone is what let a sustained /operation/get throttle keep
        # presenting as a healthy integration.
        if not rate_limited:
            _clear_rate_limit()
            if (
                reconnected
                and not coordinator.fast_poll_active
                and now >= coordinator.next_reconnect_fast_poll
            ):
                coordinator.next_reconnect_fast_poll = (
                    now + RECONNECT_FAST_POLL_COOLDOWN_S
                )
                coordinator.start_fast_poll_window()

        return SmartSlydrCoordinatorData(
            rooms=rooms,
            petpass_states=states["petpass"],
            onebutton_states=states["onebutton"],
            voicecontrol_states=states["voicecontrol"],
            live_positions=live_positions,
        )

    default_interval = timedelta(seconds=scan_interval)
    coordinator = SmartSlydrCoordinator(
        hass,
        logger=_LOGGER,
        name=DOMAIN,
        update_method=_async_update_data,
        update_interval=default_interval,
        config_entry=entry,
        default_interval=default_interval,
    )

    # Raises ConfigEntryNotReady on failure so HA retries with backoff
    # instead of marking the entry permanently failed.
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "reload_snapshot": _reload_snapshot(entry),
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _async_check_polling_disabled(hass, entry)

    # Reload when the user saves the options form so changes to
    # base_url, scan_interval, etc. take effect immediately. async_on_unload
    # ensures the listener is removed during reload so we don't accumulate
    # one per setup cycle.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _async_register_services(hass)

    return True


@callback
def _async_check_polling_disabled(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Warn when HA's "Enable polling for changes" is off for this entry.

    With that system option off, DataUpdateCoordinator never schedules a
    poll, so the door's state only changes when a command (or a reload,
    or homeassistant.update_entity) happens to trigger a refresh. A door
    opened or closed any other way - its remote, PetPass, OneButton, the
    LycheeThings app - then shows the wrong state indefinitely. That is
    what produced the 10-15 minute "stuck" readings in issue #4, where
    the reporter believed the scan interval was still in effect.

    HA reloads the entry when the option changes, so this runs again
    and clears the card once polling is back on.
    """
    issue_id = _issue_id(ISSUE_POLLING_DISABLED, entry)
    if not entry.pref_disable_polling:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    _LOGGER.warning(
        "Polling is turned off for the SmartSlydr entry '%s' (System options "
        "> Enable polling for changes), so door state only updates after a "
        "command or a reload. A door moved by its remote, PetPass, OneButton "
        "or the LycheeThings app will keep showing its old state",
        entry.title,
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_POLLING_DISABLED,
        translation_placeholders={"title": entry.title},
    )


def _reload_snapshot(entry: ConfigEntry) -> tuple:
    """The parts of an entry whose change needs a reload.

    Auto-calibrated move durations are written into the options by the
    cover itself and read back live on every command, so they don't
    need one. Reloading on them made every calibration take every
    entity of the entry unavailable for a moment (issue #4).
    """
    options = {
        k: v
        for k, v in entry.options.items()
        if not k.startswith(CALIBRATED_DURATION_OPTION_PREFIX)
    }
    return (dict(entry.data), options)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry so the running client picks up new options."""
    bucket = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if bucket is not None and bucket.get("reload_snapshot") == _reload_snapshot(entry):
        _LOGGER.debug(
            "Only calibration data changed for %s; not reloading", entry.entry_id
        )
        return
    await hass.config_entries.async_reload(entry.entry_id)


# Kept under its old name for callers and tests that import it from here.
_coerce_position = coerce_position


_RECALIBRATE_SCHEMA = cv.make_entity_service_schema({})

# Newer Home Assistant releases drop the hass argument from this helper;
# pass it only where the installed version still takes it.
_EXTRACT_TAKES_HASS = "hass" in inspect.signature(async_extract_entity_ids).parameters


async def _extract_entity_ids(hass: HomeAssistant, call: ServiceCall) -> set[str]:
    if _EXTRACT_TAKES_HASS:
        return await async_extract_entity_ids(hass, call)
    return await async_extract_entity_ids(call)


def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration-level services. Idempotent across entries."""
    if hass.services.has_service(DOMAIN, SERVICE_RECALIBRATE_COVER):
        return

    async def _handle_recalibrate(call: ServiceCall) -> None:
        ent_reg = er.async_get(hass)
        # Resolves entity, device, area, floor and label targets alike.
        # Reading call.data["entity_id"] directly made the service fail
        # (or do nothing) when the UI's target picker sent an area or
        # device instead of entities.
        for entity_id in sorted(await _extract_entity_ids(hass, call)):
            entity = ent_reg.async_get(entity_id)
            if entity is None or entity.domain != "cover":
                continue
            # An area or label target also sweeps in other integrations'
            # covers; leave those alone.
            if entity.platform != DOMAIN:
                continue
            if not entity.unique_id.endswith("_cover"):
                continue
            device_id = entity.unique_id[: -len("_cover")]
            target_entry = hass.config_entries.async_get_entry(entity.config_entry_id)
            if target_entry is None:
                continue
            key = f"{CALIBRATED_DURATION_OPTION_PREFIX}{device_id}"
            if key not in target_entry.options:
                continue
            new_options = {k: v for k, v in target_entry.options.items() if k != key}
            hass.config_entries.async_update_entry(target_entry, options=new_options)
            _LOGGER.info(
                "Cleared calibrated move duration for %s (%s)",
                entity_id,
                device_id,
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_RECALIBRATE_COVER,
        _handle_recalibrate,
        schema=_RECALIBRATE_SCHEMA,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # The cards describe a live poll loop that no longer exists; a
        # reload re-raises whichever still apply on its first refresh.
        _delete_entry_issues(hass, entry)
        bucket = hass.data[DOMAIN].pop(entry.entry_id, None)
        coordinator = bucket.get("coordinator") if bucket else None
        # Cancel any in-flight fast-poll restore so we don't leak the timer.
        if isinstance(coordinator, SmartSlydrCoordinator) and coordinator._restore_handle:
            coordinator._restore_handle()
            coordinator._restore_handle = None
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the entry's repair cards when the account is deleted."""
    _delete_entry_issues(hass, entry)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry to the current schema version."""
    _LOGGER.debug("Migrating SmartSlydr entry %s from v%s", entry.entry_id, entry.version)

    if entry.version == 1:
        # v1 -> v2: cover entity unique_id was the bare device_id, which
        # collides with the device-registry identifier and leaves no room
        # for future per-device entities. Rewrite to <device_id>_cover.
        ent_reg = er.async_get(hass)
        for entity in list(ent_reg.entities.values()):
            if (
                entity.config_entry_id == entry.entry_id
                and entity.domain == "cover"
                and not entity.unique_id.endswith("_cover")
            ):
                new_unique_id = f"{entity.unique_id}_cover"
                _LOGGER.info(
                    "Migrating cover %s unique_id %s -> %s",
                    entity.entity_id,
                    entity.unique_id,
                    new_unique_id,
                )
                ent_reg.async_update_entity(
                    entity.entity_id, new_unique_id=new_unique_id
                )
        hass.config_entries.async_update_entry(entry, version=2)

    return True
