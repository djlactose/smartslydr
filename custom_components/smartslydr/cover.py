# config/custom_components/smartslydr/cover.py

import asyncio
import logging
import time

import aiohttp
from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api_client import SmartSlydrApiClient, SmartSlydrApiError
from .const import (
    CALIBRATED_DURATION_OPTION_PREFIX,
    DEFAULT_MOVE_DURATION,
    DOMAIN,
    MOVE_DURATION_OPTION_PREFIX,
)
from .helpers import (
    ISSUE_COMMAND_NOT_EXECUTED,
    async_setup_discovery,
    command_issue_id,
    coerce_position,
    command_error_message,
    device_is_offline,
    iter_devices,
)

_LOGGER = logging.getLogger(__name__)

COMMAND_POSITION = "position"
# Sentinel for the position command meaning "stop wherever you are" -
# 0..100 are real position percentages, 200 is documented as the stop op.
STOP_VALUE = 200

# Debounce window for set-position commands. Without this, an upstream bridge
# (e.g. Home Bridge mirroring HA state) can fan out a single user action into
# multiple rapid set_command calls that confuse the device.
SET_POSITION_DEBOUNCE_S = 2.0

# How often the local interpolation timer ticks while a move is in flight.
# Fast enough that Lovelace's cover-card animation is smooth; slow enough
# not to flood HA's event bus.
_TICK_INTERVAL = 0.5

# When the polled position drifts from the interpolated estimate by more
# than this many percentage points, we cancel the animation and snap to
# truth. Catches motor jams, manual overrides, and bad calibration.
_RECONCILE_DRIFT = 10

# No sliding door crosses its full travel this fast. An observed
# "traversal" shorter than this is the cloud echoing the commanded
# position, or a door that was already at the target, not a real
# measurement - a stored value of 0.29s was seen in the wild (issue
# #4) and made every move animate to its target in one second. Shorter
# samples are discarded, and a stored value below it is ignored.
MIN_CALIBRATED_DURATION_S = 3.0

# Issue #4 (Dec 2026): the cloud answered every command with HTTP 200
# "success" while the door never moved. Nothing in the reply tells the
# two apart, so after each move the cover asks /operation/get where the
# door is. The check waits until the fast-poll window is over and the
# door has had its full travel time plus a margin, so a slow door or a
# lagging cloud isn't counted as a miss.
COMMAND_CHECK_DELAY_S = 45.0
COMMAND_CHECK_MARGIN_S = 15.0
# A position within this many points of where the move started counts as
# "didn't move" (the cloud rounds, and a door can settle a point or two).
COMMAND_MOVED_TOLERANCE = 2
# Misses in a row before the Repairs card is raised. One miss only logs a
# warning: a single dropped command can be a blip, two in a row is a
# pattern the user should see without opening the log.
COMMAND_MISS_THRESHOLD = 2


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up SmartSlydr covers (doors/blinds) from config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    client: SmartSlydrApiClient = data["client"]
    coordinator = data["coordinator"]

    def _build(dev):
        if "position" in dev:
            yield (
                f"{dev['device_id']}_cover",
                lambda: SmartSlydrCover(dev, client, coordinator),
            )

    async_setup_discovery(entry, coordinator, async_add_entities, _build)


class SmartSlydrCover(CoordinatorEntity, CoverEntity):
    """Representation of a SmartSlydr cover (e.g. door or shade)."""

    # SmartSlydr is a sliding door with a 0..100 position. CoverDeviceClass
    # .DOOR uses a binary swing-door icon that doesn't reflect the lateral
    # motion or percentage position; CURTAIN matches the actual UX better
    # (lateral, position-aware, animates with the slider).
    _attr_device_class = CoverDeviceClass.CURTAIN
    _attr_has_entity_name = True
    _attr_name = None  # primary entity inherits the device name
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, device, client, coordinator):
        super().__init__(coordinator)
        self._device_id = device["device_id"]
        self._device_name = device.get("devicename", self._device_id)
        self._client = client
        self._last_set_position_at: float = 0.0
        self._last_set_position_target: int | None = None
        self._move_task: asyncio.Task | None = None
        # Locally-held position that overrides the polled value while a
        # command is in flight (optimistic write, then interpolation).
        #
        # This deliberately does NOT reuse _attr_current_cover_position.
        # CoverEntity is built with HA's CachedProperties metaclass, which
        # turns every _attr_* name into a property descriptor backed by a
        # private "__attr_*" slot. Assigning self._attr_current_cover_position
        # therefore never lands in self.__dict__ under that name, so the
        # old `"_attr_current_cover_position" in self.__dict__` guard was
        # always False and `self.__dict__.pop(...)` always a no-op - the
        # optimistic position and the whole animation never reached the UI.
        self._optimistic_position: int | None = None
        # Tracks an in-flight calibration attempt. Populated only on
        # full-range moves (0->100 or 100->0); cleared on success,
        # interruption, or timeout.
        self._calibration_pending: dict | None = None
        # Start position and loop time of the move being animated, so a
        # poll that still shows the door at its start (it hasn't begun
        # moving yet, or the cloud hasn't caught up) doesn't snap the
        # card back. See _handle_coordinator_update.
        self._move_origin: tuple[int, float] | None = None
        # Pending "did the door actually move?" check, and how many
        # commands in a row the cloud accepted without the door moving.
        self._command_check_cancel = None
        self._command_misses = 0

        # Suffix the unique_id so it doesn't collide with the device-
        # registry identifier and leaves room for future per-device
        # entities (e.g. a future tilt accessory). Pre-v2 covers used
        # the bare device_id; async_migrate_entry rewrites them.
        self._attr_unique_id = f"{self._device_id}_cover"

    def _device_data(self) -> dict:
        for dev in iter_devices(self.coordinator.data):
            if dev.get("device_id") == self._device_id:
                return dev
        return {}

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": self._device_name,
            "manufacturer": "SmartSlydr",
        }

    @property
    def available(self) -> bool:
        # Unavailable once the door drops out of /devices (removed from
        # the account), or while /devices says it is offline, instead of
        # showing its last position as if it were current.
        dev = self._device_data()
        return (
            super().available
            and "position" in dev
            and not device_is_offline(dev)
        )

    @property
    def current_cover_position(self) -> int | None:
        # The optimistic override takes precedence while a command is in
        # flight (optimistic write or live interpolation); fall through
        # to the last polled value otherwise.
        if self._optimistic_position is not None:
            return self._optimistic_position
        return self._polled_position()

    @property
    def is_closed(self) -> bool | None:
        position = self.current_cover_position
        if position is None:
            return None
        return position == 0

    def _polled_position(self) -> int | None:
        """Return the position from the last coordinator poll, ignoring overrides.

        A live reading from /operation/get (taken after a command) wins
        over the stored /devices value; the coordinator drops it once
        /devices moves on. See LIVE_POSITION_COMMAND in __init__.py.

        None when the cloud sent no usable position (missing, null, out
        of range or not a number). That shows as an unknown state rather
        than a door reported closed, and a non-numeric value no longer
        raises out of every state write.
        """
        data = self.coordinator.data
        live = getattr(data, "live_positions", {}) if data is not None else {}
        reading = live.get(self._device_id)
        if reading is not None:
            live_pos = coerce_position(reading[0])
            if live_pos is not None:
                return live_pos
        return coerce_position(self._device_data().get("position"))

    def _move_duration_seconds(self) -> float:
        """Resolve the move duration: manual override > calibrated > default."""
        entry = self.coordinator.config_entry
        options = entry.options if entry is not None else {}
        override = options.get(f"{MOVE_DURATION_OPTION_PREFIX}{self._device_id}")
        if override:
            try:
                return max(1.0, float(override))
            except (TypeError, ValueError):
                pass
        calibrated = options.get(
            f"{CALIBRATED_DURATION_OPTION_PREFIX}{self._device_id}"
        )
        if calibrated:
            try:
                value = float(calibrated)
            except (TypeError, ValueError):
                value = 0.0
            # A sub-floor value is a bad sample stored by an older
            # version; fall back to the default rather than trust it.
            if value >= MIN_CALIBRATED_DURATION_S:
                return value
        return DEFAULT_MOVE_DURATION

    def _clear_optimistic_state(self) -> None:
        """Drop optimistic overrides so the coordinator value takes over.

        is_opening/is_closing are assigned False rather than deleted:
        _attr_is_opening and _attr_is_closing are CachedProperties
        descriptors, so there is no instance-dict entry to remove, and
        the assignment is what actually invalidates HA's cached value.
        """
        self._optimistic_position = None
        self._attr_is_opening = False
        self._attr_is_closing = False

    def _cancel_move_task(self) -> None:
        if self._move_task and not self._move_task.done():
            self._move_task.cancel()

    async def _animate_to(
        self, start: int, target: int, duration: float
    ) -> None:
        """Locally interpolate position over `duration` seconds.

        Lovelace's cover card animates smoothly when current_cover_position
        ticks across intermediate values. Real state lands on the next
        coordinator poll (fast-poll mode for ~30s after the command); if
        it diverges, _handle_coordinator_update cancels this task.
        """
        loop_time = self.hass.loop.time
        t0 = loop_time()
        try:
            while True:
                elapsed = loop_time() - t0
                if elapsed >= duration:
                    break
                progress = elapsed / duration
                current = round(start + (target - start) * progress)
                self._optimistic_position = current
                self.async_write_ha_state()
                await asyncio.sleep(_TICK_INTERVAL)
            # Normal completion - snap to target and stop signaling motion.
            self._optimistic_position = target
            self._attr_is_opening = False
            self._attr_is_closing = False
            self.async_write_ha_state()
        except asyncio.CancelledError:
            # Stop, superseding command, or entity teardown. Leave the
            # last interpolated value in place; the next poll reconciles.
            self._attr_is_opening = False
            self._attr_is_closing = False
            self.async_write_ha_state()
            raise

    def _start_calibration_if_full_traversal(
        self, start: int, target: int
    ) -> None:
        """Begin tracking a calibration attempt for a 0->100 / 100->0 move."""
        if (start, target) not in ((0, 100), (100, 0)):
            self._calibration_pending = None
            return
        # Only time a move whose starting point the last poll actually
        # confirmed. `start` is what the card shows, which can be an
        # optimistic or stale value; if the door was really somewhere
        # else (or already at the target), the "traversal" we'd time
        # isn't one.
        polled = self._polled_position()
        if polled is None or abs(polled - start) > 2:
            self._calibration_pending = None
            return
        duration = self._move_duration_seconds()
        self._calibration_pending = {
            "start": start,
            "target": target,
            "t_start": time.monotonic(),
            "expires_at": time.monotonic() + duration * 3.0,
            # (monotonic time, position) of the last poll that showed
            # the door short of its target.
            "last_sample": None,
        }

    def _check_calibration(self) -> None:
        """Settle a pending calibration if the polled position has reached the target."""
        cal = self._calibration_pending
        if not cal:
            return
        now = time.monotonic()
        if now > cal["expires_at"]:
            # Move took >3x the expected duration - likely jammed or never
            # reached target. Discard the sample.
            _LOGGER.debug(
                "Calibration aborted for %s: target %d not reached within %.1fs",
                self._device_id,
                cal["target"],
                cal["expires_at"] - cal["t_start"],
            )
            self._calibration_pending = None
            return
        polled = self._polled_position()
        if polled is None:
            return
        if abs(polled - cal["target"]) > 2:
            cal["last_sample"] = (now, polled)
            return
        observed = self._estimate_traversal(cal, now)
        self._calibration_pending = None
        if observed < MIN_CALIBRATED_DURATION_S:
            _LOGGER.debug(
                "Calibration sample for %s discarded: %.2fs is too short "
                "to be a real traversal",
                self._device_id,
                observed,
            )
            return
        self._persist_calibration(observed)

    @staticmethod
    def _estimate_traversal(cal: dict, now: float) -> float:
        """Estimate how long the door took from the command to its target.

        The door got there some time after the last poll that saw it
        short of the target, not at the poll that first saw it arrive.
        Timing to the arriving poll always overshot, by up to a whole
        poll interval, so every calibration made moves animate slower
        than the door. Polls only come every 10 s or so, which is a big
        share of a door's travel time.

        - Last poll caught the door mid-move: extrapolate from its
          progress then, held between that poll and this one.
        - Last poll still saw it at the start: it arrived somewhere
          between that poll and this one; take the middle.
        - No poll in between: all we know is this one.
        """
        elapsed = now - cal["t_start"]
        sample = cal.get("last_sample")
        if not sample:
            return elapsed
        t_prev, pos_prev = sample
        elapsed_prev = t_prev - cal["t_start"]
        span = abs(cal["target"] - cal["start"]) or 100
        progress = abs(pos_prev - cal["start"]) / span
        if progress <= 0.02:
            return (elapsed_prev + elapsed) / 2
        if progress >= 1:
            return elapsed
        estimate = elapsed_prev / progress
        return min(max(estimate, elapsed_prev), elapsed)

    def _persist_calibration(self, duration: float) -> None:
        entry = self.coordinator.config_entry
        if entry is None:
            return
        key = f"{CALIBRATED_DURATION_OPTION_PREFIX}{self._device_id}"
        new_options = {**entry.options, key: round(duration, 2)}
        self.hass.config_entries.async_update_entry(entry, options=new_options)
        _LOGGER.info(
            "Calibrated move duration for %s: %.2fs",
            self._device_id,
            duration,
        )

    def _handle_coordinator_update(self) -> None:
        # Settle calibration first - uses the last-polled position.
        self._check_calibration()

        polled = self._polled_position()

        if self._move_task and not self._move_task.done():
            # Animation is running. Reconcile if it has drifted from
            # truth; otherwise let it keep ticking. A poll with no usable
            # position says nothing either way, so it leaves it running.
            estimated = (
                self._optimistic_position
                if self._optimistic_position is not None
                else polled
            )
            if (
                polled is not None
                and estimated is not None
                and abs(polled - estimated) > _RECONCILE_DRIFT
            ) and not (
                self._still_at_origin(polled)
            ):
                _LOGGER.debug(
                    "Cover %s interpolation drift %d -> %d, snapping",
                    self._device_id,
                    estimated,
                    polled,
                )
                self._cancel_move_task()
                # Dropping the override *is* the snap to polled truth, and
                # it keeps later polls authoritative instead of pinning to
                # this one.
                self._optimistic_position = None
        else:
            # No animation - drop optimistic overrides; coordinator wins.
            self._clear_optimistic_state()

        super()._handle_coordinator_update()

    def _still_at_origin(self, polled: int) -> bool:
        """True if a poll shows the door still at the start of the current move.

        Right after a command the first poll usually lands before the
        door has started (or before the cloud has heard it has), so it
        reports the old position. Snapping to that made the card flip
        open -> closed -> open within seconds (issue #4). Tolerated for
        one move duration; after that a door still at its start really
        didn't move, and the snap happens. When the animation finishes
        on its own, the next poll settles the truth either way.
        """
        if self._move_origin is None:
            return False
        origin, started_at = self._move_origin
        if abs(polled - origin) > 2:
            return False
        return self.hass.loop.time() - started_at < self._move_duration_seconds()

    async def async_open_cover(self, **kwargs) -> None:
        await self.async_set_cover_position(position=100)

    async def async_close_cover(self, **kwargs) -> None:
        await self.async_set_cover_position(position=0)

    async def async_stop_cover(self, **kwargs) -> None:
        # Stop intentionally bypasses SET_POSITION_DEBOUNCE_S - the
        # debounce was added to suppress duplicate set-position fan-out
        # from upstream bridges, not to swallow user-initiated stops.
        self._cancel_move_task()
        self._cancel_command_check()
        self._calibration_pending = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self.async_write_ha_state()
        try:
            await self._send_command(
                [{"key": COMMAND_POSITION, "value": STOP_VALUE}]
            )
        except HomeAssistantError:
            # The door is still moving - we cancelled the local animation
            # but the stop never landed. Drop the optimistic override so
            # the next poll's real position wins immediately.
            self._clear_optimistic_state()
            self.async_write_ha_state()
            raise
        self.coordinator.trigger_fast_poll()

    async def async_set_cover_position(self, **kwargs) -> None:
        pos = kwargs.get("position")
        if pos is None:
            return
        now = time.monotonic()
        if (
            pos == self._last_set_position_target
            and now - self._last_set_position_at < SET_POSITION_DEBOUNCE_S
        ):
            # Debounce hit: a repeat of the command just sent (a bridge
            # fanning one action out). Silently drop it. Only the same
            # target counts - dropping any command in the window used to
            # swallow a Close sent right after an Open, leaving the door
            # opening with no error shown.
            return
        self._last_set_position_at = now
        self._last_set_position_target = pos

        # Cancel any in-flight animation - the new command supersedes it.
        self._cancel_move_task()

        # Optimistic write so Lovelace responds immediately. _animate_to
        # then ticks the position toward `pos`; real state lands on the
        # next (fast-poll) coordinator refresh.
        start = self.current_cover_position
        if start is None:
            # No known position to animate from (the cloud sent none).
            # Send the command and let the next poll report where the
            # door ended up.
            await self._send_without_animation(pos)
            return
        self._optimistic_position = start  # baseline
        self._attr_is_opening = pos > start
        self._attr_is_closing = pos < start
        self.async_write_ha_state()

        # Track calibration if this is a full-range move.
        self._start_calibration_if_full_traversal(start, pos)

        try:
            await self._send_command(
                [{"key": COMMAND_POSITION, "value": pos}]
            )
        except HomeAssistantError:
            # The command never reached the device. Drop the optimistic
            # write immediately instead of leaving the card claiming
            # "Opening" until the next poll happens to clear it - when
            # the cause is an API throttle that poll may itself be
            # rejected, stretching a lie across several scan intervals.
            # Forget the debounce too, so an immediate retry goes out.
            self._last_set_position_at = 0.0
            self._last_set_position_target = None
            self._calibration_pending = None
            self._clear_optimistic_state()
            self.async_write_ha_state()
            raise

        # The calibrated duration is for the full 0-100 travel; a partial
        # move covers only its share. Animating every move over the full
        # time made a 20% move crawl for five times as long as the door
        # took, then jump when the next poll landed.
        duration = self._move_duration_seconds() * abs(pos - start) / 100
        self._move_origin = (start, self.hass.loop.time())
        self._move_task = self.hass.async_create_task(
            self._animate_to(start, pos, duration)
        )
        self._schedule_command_check(start, pos)
        self.coordinator.trigger_fast_poll()

    async def _send_without_animation(self, pos: int) -> None:
        self._calibration_pending = None
        self._clear_optimistic_state()
        self.async_write_ha_state()
        try:
            await self._send_command(
                [{"key": COMMAND_POSITION, "value": pos}]
            )
        except HomeAssistantError:
            self._last_set_position_at = 0.0
            self._last_set_position_target = None
            raise
        self.coordinator.trigger_fast_poll()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any in-flight animation before HA tears the entity down."""
        self._cancel_move_task()
        self._cancel_command_check()
        if self._move_task is not None:
            try:
                await self._move_task
            except (asyncio.CancelledError, Exception):
                pass
        await super().async_will_remove_from_hass()

    def _cancel_command_check(self) -> None:
        if self._command_check_cancel is not None:
            self._command_check_cancel()
            self._command_check_cancel = None

    def _schedule_command_check(self, start: int, target: int) -> None:
        """Check later that the door really left `start` (issue #4).

        A newer command or a stop replaces the pending check, so only
        the last command of a burst is judged.
        """
        self._cancel_command_check()
        if abs(target - start) <= COMMAND_MOVED_TOLERANCE:
            return
        delay = max(
            COMMAND_CHECK_DELAY_S,
            self._move_duration_seconds() * abs(target - start) / 100
            + COMMAND_CHECK_MARGIN_S,
        )

        @callback
        def _run(_now) -> None:
            self._command_check_cancel = None
            self.hass.async_create_task(
                self._async_check_command_executed(start, target, delay)
            )

        self._command_check_cancel = async_call_later(self.hass, delay, _run)

    async def _async_check_command_executed(
        self, start: int, target: int, waited: float
    ) -> None:
        """Warn when the cloud said "success" but the door never moved.

        Reads the live position from /operation/get rather than the
        /devices copy, which issue #4 showed lagging the real door by
        minutes. If that read fails or has no position, nothing is
        concluded either way.
        """
        try:
            statuses = await self._client.get_status(
                [{"device_id": self._device_id, "command": COMMAND_POSITION}]
            )
        except (
            SmartSlydrApiError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
            OSError,
        ) as err:
            _LOGGER.debug(
                "Could not check whether %s moved after its command: %s",
                self._device_id,
                err,
            )
            return
        position = None
        for st in statuses or []:
            if not isinstance(st, dict) or st.get("device_id") != self._device_id:
                continue
            if str(st.get("status", "success")).strip().lower() != "success":
                continue
            position = coerce_position(st.get(COMMAND_POSITION))
        if position is None:
            return

        entry = self.coordinator.config_entry
        if abs(position - start) > COMMAND_MOVED_TOLERANCE:
            if self._command_misses:
                _LOGGER.info(
                    "%s moved after a Home Assistant command again", self._device_name
                )
            self._command_misses = 0
            if entry is not None:
                ir.async_delete_issue(
                    self.hass, DOMAIN, command_issue_id(entry.entry_id, self._device_id)
                )
            return

        self._command_misses += 1
        _LOGGER.warning(
            "SmartSlydr accepted the command to move %s (%s) to %d%%, but the "
            "door has not moved: it still reports %d%% after %.0f seconds "
            "(%d command(s) in a row). The integration sent the command and "
            "the SmartSlydr cloud answered success, so this is most likely a "
            "problem between the SmartSlydr cloud and the door. Check that "
            "the LycheeThings app can still move it",
            self._device_name,
            self._device_id,
            target,
            position,
            waited,
            self._command_misses,
        )
        # Show where the door really is, not where it was told to go.
        self._cancel_move_task()
        self._calibration_pending = None
        self._clear_optimistic_state()
        self.async_write_ha_state()
        if self._command_misses >= COMMAND_MISS_THRESHOLD and entry is not None:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                command_issue_id(entry.entry_id, self._device_id),
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_COMMAND_NOT_EXECUTED,
                translation_placeholders={
                    "door": self._device_name,
                    "title": entry.title,
                },
            )

    async def _send_command(self, commands: list[dict]) -> None:
        """Send a set_command for this device, surfacing failures to HA.

        The catch covers transport errors as well as SmartSlydrApiError.
        It used to catch only the latter, which meant an HTTP-level
        rejection - a 429 from the upstream throttle being the case that
        bit a user in the wild - raised a raw aiohttp.ClientResponseError
        straight out of the service call, with no rollback of the
        optimistic state the caller had already written.
        """
        try:
            await self._client.set_command(
                [{"device_id": self._device_id, "commands": commands}]
            )
        except (
            SmartSlydrApiError,
            aiohttp.ClientError,
            asyncio.TimeoutError,
            OSError,
        ) as err:
            _LOGGER.warning(
                "SmartSlydr set_command failed for %s (%s): %s",
                self._device_id,
                type(err).__name__,
                err,
            )
            raise HomeAssistantError(command_error_message(err)) from err
