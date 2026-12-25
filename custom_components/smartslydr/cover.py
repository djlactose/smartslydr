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
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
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
    ISSUE_POSITION_STUCK,
    async_setup_discovery,
    command_issue_id,
    coerce_position,
    command_error_message,
    device_is_offline,
    iter_devices,
    stuck_issue_id,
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
# "success" while the door never moved. LycheeThings support (Dec 17,
# 2026) confirmed that "success" only means their cloud accepted the
# command, not that the door got it, and gave three rules for API
# clients, which the cover follows:
#
# 1. About 10 s after each command, read /operation/get and treat the
#    reported position as the real confirmation. If it hasn't changed,
#    retry.
# 2. Retry only once the door has stopped, with one command whose value
#    differs from the door's current position (a door already at 25
#    ignores another 25), then check again before sending anything else.
# 3. Leave at least 10 s between commands, and send nothing while the
#    door is moving.
COMMAND_VERIFY_DELAY_S = 10.0
COMMAND_SPACING_S = 10.0
# Retries after the first command when the door hasn't moved, so a
# command goes out at most 1 + COMMAND_MAX_RETRIES times.
COMMAND_MAX_RETRIES = 2
# How long past its full travel time a moving door is followed before
# it is taken as stopped (also caps how long a new command waits for
# the door to stop).
COMMAND_SETTLE_MARGIN_S = 15.0
# A position within this many points of where the move started counts as
# "didn't move" (the cloud rounds, and a door can settle a point or two).
COMMAND_MOVED_TOLERANCE = 2
# Commands in a row that still hadn't moved the door after every retry,
# before the Repairs card is raised. One only logs a warning: a single
# lost command can be a Wi-Fi blip, two in a row is a pattern the user
# should see without opening the log.
COMMAND_MISS_THRESHOLD = 2
# The cloud ignores a command that matches the position it has on record,
# even when that record is wrong. In issue #4 a door stood open while the
# cloud kept reporting 0: opens worked, every close was dropped, and all of
# them answered "success". Such a close can't be told from a close sent to
# a door that really is closed, so it is only checked when an earlier
# command to another position never changed the reported one. That earlier
# command must be at least this old when the check concludes, so a cloud
# that is merely slow to report a move isn't called stuck.
POSITION_STUCK_MIN_AGE_S = 30.0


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
        # Command pacing and confirmation (see COMMAND_VERIFY_DELAY_S).
        # _command_seq numbers each command so a newer one supersedes a
        # command or retry still waiting for its turn. _door_idle is
        # cleared when a position command goes out and set again once a
        # status read shows the door has stopped (or nothing more can be
        # learned). _verify_task follows the last command.
        self._command_seq = 0
        self._last_command_at: float | None = None
        self._door_idle = asyncio.Event()
        self._door_idle.set()
        self._verify_task: asyncio.Task | None = None
        # Commands in a row the cloud accepted without the door moving,
        # even after retries.
        self._command_misses = 0
        # (reported position, loop time) of the last command sent to a
        # different position than the cloud reported, kept until the
        # reported position changes. See POSITION_STUCK_MIN_AGE_S.
        self._unreported_move: tuple[int, float] | None = None
        self._stuck_task: asyncio.Task | None = None
        # The position the stuck-position card was raised for, if it is up.
        self._stuck_position: int | None = None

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
        if polled is not None:
            self._note_reported_position(polled)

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
        # It also skips the command spacing: a stop is meant for a moving
        # door. It supersedes any command still waiting for its turn.
        self._command_seq += 1
        self._cancel_move_task()
        self._cancel_verify()
        self._drop_interrupted_move()
        self._calibration_pending = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self.async_write_ha_state()
        try:
            self._last_command_at = self.hass.loop.time()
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

        # Wait until the door has stopped and COMMAND_SPACING_S has
        # passed since the last command. A newer command arriving
        # meanwhile wins, and this one is dropped.
        self._command_seq += 1
        seq = self._command_seq
        if not await self._wait_for_turn(seq):
            _LOGGER.debug(
                "Position %d for %s replaced by a newer command before it was sent",
                pos,
                self._device_id,
            )
            return
        # The previous command's follow-up is over (the door stopped, or
        # we stopped waiting for it); this command starts its own.
        self._cancel_verify()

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

        reported = self._polled_position()

        try:
            await self._send_position(pos)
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

        if reported is not None and abs(pos - reported) > COMMAND_MOVED_TOLERANCE:
            self._unreported_move = (reported, self.hass.loop.time())

        self._start_animation(start, pos)
        self._start_verify(seq, start, pos)
        self.coordinator.trigger_fast_poll()

    def _start_animation(self, start: int, target: int) -> None:
        # The calibrated duration is for the full 0-100 travel; a partial
        # move covers only its share. Animating every move over the full
        # time made a 20% move crawl for five times as long as the door
        # took, then jump when the next poll landed.
        duration = self._move_duration_seconds() * abs(target - start) / 100
        self._move_origin = (start, self.hass.loop.time())
        self._move_task = self.hass.async_create_task(
            self._animate_to(start, target, duration)
        )

    async def _send_without_animation(self, pos: int) -> None:
        self._calibration_pending = None
        self._clear_optimistic_state()
        self.async_write_ha_state()
        try:
            await self._send_position(pos)
        except HomeAssistantError:
            self._last_set_position_at = 0.0
            self._last_set_position_target = None
            raise
        # With no starting position there is nothing to check against,
        # so only the spacing rule applies to the next command.
        self._door_idle.set()
        self.coordinator.trigger_fast_poll()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any in-flight animation before HA tears the entity down."""
        self._cancel_move_task()
        self._cancel_verify()
        if self._move_task is not None:
            try:
                await self._move_task
            except (asyncio.CancelledError, Exception):
                pass
        await super().async_will_remove_from_hass()

    # -----------------------------------------------------------------
    # Command pacing and confirmation (issue #4, LycheeThings' advice).
    # See COMMAND_VERIFY_DELAY_S for the rules this follows.
    # -----------------------------------------------------------------

    def _settle_timeout(self) -> float:
        """Longest a command waits for the door to stop before going anyway."""
        return (
            COMMAND_VERIFY_DELAY_S
            + self._move_duration_seconds()
            + COMMAND_SETTLE_MARGIN_S
        )

    async def _wait_for_turn(self, seq: int) -> bool:
        """Wait until this door may take a new position command.

        That is once the door has stopped and COMMAND_SPACING_S has
        passed since the last command. Returns False when a newer
        command (or a stop) arrived meanwhile and this one should be
        dropped; only the latest goes out.
        """
        if not self._door_idle.is_set():
            try:
                await asyncio.wait_for(
                    self._door_idle.wait(), timeout=self._settle_timeout()
                )
            except asyncio.TimeoutError:
                _LOGGER.debug(
                    "%s did not report stopping in time; sending the next "
                    "command anyway",
                    self._device_id,
                )
        if seq != self._command_seq:
            return False
        if self._last_command_at is not None:
            wait = COMMAND_SPACING_S - (
                self.hass.loop.time() - self._last_command_at
            )
            if wait > 0:
                _LOGGER.debug(
                    "Waiting %.1fs before the next command to %s",
                    wait,
                    self._device_id,
                )
                await asyncio.sleep(wait)
        return seq == self._command_seq

    async def _send_position(self, value: int) -> None:
        """Send one position command and mark the door as moving."""
        self._last_command_at = self.hass.loop.time()
        await self._send_command([{"key": COMMAND_POSITION, "value": value}])
        self._door_idle.clear()

    def _cancel_verify(self) -> None:
        if self._verify_task is not None and not self._verify_task.done():
            self._verify_task.cancel()
        self._verify_task = None
        if self._stuck_task is not None and not self._stuck_task.done():
            self._stuck_task.cancel()
        self._stuck_task = None
        self._door_idle.set()

    def _start_verify(self, seq: int, start: int, target: int) -> None:
        self._cancel_verify()
        if abs(target - start) <= COMMAND_MOVED_TOLERANCE:
            # Too small a move to tell from rounding, so it isn't
            # checked. The spacing rule still holds for the next one.
            # The reported position itself may be wrong, though.
            self._start_stuck_check(target)
            return
        self._door_idle.clear()
        self._verify_task = self.hass.async_create_background_task(
            self._async_verify_command(seq, start, target),
            f"smartslydr verify {self._device_id}",
        )

    async def _read_live_position(self) -> int | None:
        """Read the door's position from /operation/get.

        This is the live reading LycheeThings calls the real
        confirmation; the /devices copy has been seen lagging the door
        by minutes. None when the read fails or carries no position.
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
                "Could not read the position of %s after its command: %s",
                self._device_id,
                err,
            )
            return None
        position = None
        for st in statuses or []:
            if not isinstance(st, dict) or st.get("device_id") != self._device_id:
                continue
            if str(st.get("status", "success")).strip().lower() != "success":
                continue
            position = coerce_position(st.get(COMMAND_POSITION))
        return position

    def _record_live_position(self, position: int) -> None:
        """Keep a status reading so the card follows the real door.

        Stored with the coordinator's live readings, so it holds until
        /devices reports something newer, exactly like a reading taken
        by a fast poll.
        """
        self._note_reported_position(position)
        live = getattr(self.coordinator.data, "live_positions", None)
        if live is None:
            return
        live[self._device_id] = (
            position,
            coerce_position(self._device_data().get("position")),
            time.monotonic(),
        )

    def _show_real_position(self) -> None:
        """Stop the animation and show where the door really is."""
        self._cancel_move_task()
        self._calibration_pending = None
        self._clear_optimistic_state()
        self.async_write_ha_state()

    async def _async_verify_command(
        self, seq: int, start: int, target: int
    ) -> None:
        """Confirm that a command moved the door, and retry if it didn't.

        About COMMAND_VERIFY_DELAY_S after the command, read the live
        position. If the door has left `start`, follow it until it stops
        and show where it ended up. If it is still at `start`, it isn't
        moving, so send the command again (the target differs from where
        the door is) up to COMMAND_MAX_RETRIES times, checking after
        each. A read that fails or has no position ends the follow-up
        without concluding anything. A newer command or a stop cancels
        it, or makes it skip its retries.
        """
        retries = 0
        try:
            while True:
                await asyncio.sleep(COMMAND_VERIFY_DELAY_S)
                position = await self._read_live_position()
                if position is None:
                    return
                self._record_live_position(position)

                if abs(position - start) > COMMAND_MOVED_TOLERANCE:
                    await self._async_follow_until_stopped(position, target)
                    self._note_command_executed(retries)
                    return

                # The door is still where it started, so it isn't moving.
                self._door_idle.set()
                self._show_real_position()
                if seq != self._command_seq:
                    return  # a newer command takes over
                if retries >= COMMAND_MAX_RETRIES:
                    self._note_command_missed(target, position, retries)
                    return
                retries += 1
                _LOGGER.warning(
                    "SmartSlydr accepted the command to move %s (%s) to %d%%, "
                    "but the door still reports %d%%; sending it again "
                    "(retry %d of %d)",
                    self._device_name,
                    self._device_id,
                    target,
                    position,
                    retries,
                    COMMAND_MAX_RETRIES,
                )
                if not await self._wait_for_turn(seq):
                    return
                self._optimistic_position = position
                self._attr_is_opening = target > position
                self._attr_is_closing = target < position
                self.async_write_ha_state()
                try:
                    await self._send_position(target)
                except HomeAssistantError:
                    # Already logged by _send_command; show the real
                    # position and leave it to the user.
                    self._show_real_position()
                    return
                start = position
                self._start_animation(position, target)
                self.coordinator.trigger_fast_poll()
        finally:
            # When cancelled from outside, _cancel_verify has already
            # done this, and a newer task may own the state by now.
            if self._verify_task is asyncio.current_task():
                self._verify_task = None
                self._door_idle.set()

    async def _async_follow_until_stopped(self, position: int, target: int) -> None:
        """Read the door until it reaches `target` or stops, then show it."""
        deadline = (
            self.hass.loop.time()
            + self._move_duration_seconds()
            + COMMAND_SETTLE_MARGIN_S
        )
        last = position
        while (
            abs(last - target) > COMMAND_MOVED_TOLERANCE
            and self.hass.loop.time() < deadline
        ):
            await asyncio.sleep(COMMAND_VERIFY_DELAY_S)
            reading = await self._read_live_position()
            if reading is None:
                break
            self._record_live_position(reading)
            if reading == last:
                break  # it has stopped short of the target
            last = reading
        self._door_idle.set()
        self._show_real_position()

    def _note_command_executed(self, retries: int) -> None:
        if retries:
            _LOGGER.info(
                "%s moved after %d retr%s",
                self._device_name,
                retries,
                "y" if retries == 1 else "ies",
            )
        elif self._command_misses:
            _LOGGER.info(
                "%s moved after a Home Assistant command again", self._device_name
            )
        self._command_misses = 0
        entry = self.coordinator.config_entry
        if entry is not None:
            ir.async_delete_issue(
                self.hass, DOMAIN, command_issue_id(entry.entry_id, self._device_id)
            )

    def _note_command_missed(self, target: int, position: int, retries: int) -> None:
        self._command_misses += 1
        _LOGGER.warning(
            "SmartSlydr accepted the command to move %s (%s) to %d%%, but the "
            "door has not moved: it still reports %d%% after %d retr%s "
            "(%d command(s) in a row). The integration sent the command and "
            "the SmartSlydr cloud answered success, so this is most likely a "
            "problem between the SmartSlydr cloud and the door, such as its "
            "Wi-Fi connection. Check that the LycheeThings app can still move it",
            self._device_name,
            self._device_id,
            target,
            position,
            retries,
            "y" if retries == 1 else "ies",
            self._command_misses,
        )
        entry = self.coordinator.config_entry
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

    # -----------------------------------------------------------------
    # Stuck reported position (issue #4). See POSITION_STUCK_MIN_AGE_S.
    # -----------------------------------------------------------------

    def _drop_interrupted_move(self) -> None:
        """Forget a move that a stop may have cut short.

        A door stopped right after it started can rightly still report
        its old position, so that move is no sign of a stuck one.
        """
        if (
            self._unreported_move is not None
            and self.hass.loop.time() - self._unreported_move[1]
            < self._move_duration_seconds()
        ):
            self._unreported_move = None

    def _start_stuck_check(self, target: int) -> None:
        """Check a command to where the cloud says the door already is.

        Only when an earlier command to another position never changed the
        reported one; otherwise the door is most likely just there.
        """
        if self._unreported_move is None:
            return
        reported, moved_at = self._unreported_move
        if abs(target - reported) > COMMAND_MOVED_TOLERANCE:
            return
        self._stuck_task = self.hass.async_create_background_task(
            self._async_check_stuck(target, reported, moved_at),
            f"smartslydr stuck check {self._device_id}",
        )

    async def _async_check_stuck(
        self, target: int, reported: int, moved_at: float
    ) -> None:
        """Warn if the cloud still reports the position it had all along.

        A read that fails or has no position concludes nothing. A newer
        command or a stop cancels the check.
        """
        age = self.hass.loop.time() - moved_at
        await asyncio.sleep(
            max(COMMAND_VERIFY_DELAY_S, POSITION_STUCK_MIN_AGE_S - age)
        )
        position = await self._read_live_position()
        if position is None:
            return
        self._record_live_position(position)
        self._show_real_position()
        # Recording clears _unreported_move when the position has changed,
        # and a poll may have done so while this was waiting.
        if self._unreported_move is not None:
            self._note_position_stuck(target, reported)

    def _note_position_stuck(self, target: int, reported: int) -> None:
        if self._stuck_position is not None:
            return  # the card is already up
        self._stuck_position = reported
        _LOGGER.warning(
            "The reported position of %s (%s) looks stuck at %d%%: it did not "
            "change after an earlier command to another position. The "
            "SmartSlydr cloud ignores a command that matches the position it "
            "reports, so the command to %d%% may not have moved the door. "
            "Unplug the SmartSlydr power adapter for 10 seconds and plug it "
            "back in",
            self._device_name,
            self._device_id,
            reported,
            target,
        )
        entry = self.coordinator.config_entry
        if entry is not None:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                stuck_issue_id(entry.entry_id, self._device_id),
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_POSITION_STUCK,
                translation_placeholders={
                    "door": self._device_name,
                    "title": entry.title,
                    "position": str(reported),
                },
            )

    def _note_reported_position(self, position: int) -> None:
        """Clear the stuck-position state once the cloud reports a change."""
        if (
            self._unreported_move is not None
            and abs(position - self._unreported_move[0]) > COMMAND_MOVED_TOLERANCE
        ):
            self._unreported_move = None
        if (
            self._stuck_position is not None
            and abs(position - self._stuck_position) > COMMAND_MOVED_TOLERANCE
        ):
            self._stuck_position = None
            _LOGGER.info("%s reports a new position again", self._device_name)
            entry = self.coordinator.config_entry
            if entry is not None:
                ir.async_delete_issue(
                    self.hass, DOMAIN, stuck_issue_id(entry.entry_id, self._device_id)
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
