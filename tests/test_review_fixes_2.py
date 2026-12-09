"""Regression tests for the second round of code-review fixes.

1. The release workflow published without running the tests.
2. recalibrate_cover failed for an area or device target.
3. Partial moves animated over the full-travel duration.
4. A missing or non-numeric position read as closed, or raised.
5. Reauth checked the new password against the default API URL.
6. Calibration timed to the poll that saw the door arrive, so it
   always ran long.
7. Repair cards were shared by every SmartSlydr account.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from homeassistant import config_entries
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    issue_registry as ir,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smartslydr import (
    ISSUE_POLLING_DISABLED,
    ISSUE_RATE_LIMITED,
    ISSUE_UPSTREAM_UNAVAILABLE,
    ISSUE_UPSTREAM_UNEXPECTED,
    _coerce_position,
)
from custom_components.smartslydr import cover as cover_mod
from custom_components.smartslydr.api_client import SmartSlydrApiError
from custom_components.smartslydr.const import (
    CALIBRATED_DURATION_OPTION_PREFIX,
    CONF_BASE_URL,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_BASE_URL,
    DEFAULT_MOVE_DURATION,
    DOMAIN,
)
from custom_components.smartslydr.cover import SmartSlydrCover
from custom_components.smartslydr.helpers import coerce_position
from custom_components.smartslydr.repairs import async_create_fix_flow

ROOT = Path(__file__).resolve().parent.parent
CUSTOM_URL = "https://custom.example/prod"


class _Backend:
    """Mutable stand-in for /devices, keyed by the client's username."""

    def __init__(self, position=100) -> None:
        self.position = position
        self.failing: set[str] = set()

    async def get_devices(self, client):
        if client._username in self.failing:
            raise SmartSlydrApiError("unexpected")
        return [
            {
                "device_list": [
                    {
                        "device_id": f"dev-{client._username}",
                        "devicename": "Patio Door",
                        "position": self.position,
                        "petpass": "0",
                        "status": "device is online",
                    }
                ]
            }
        ]


def _make_entry(hass, user="r2@example.com", options=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=user,
        unique_id=user,
        data={CONF_USERNAME: user, CONF_PASSWORD: "pw"},
        options=options or {},
        version=2,
    )
    entry.add_to_hass(hass)
    return entry


@asynccontextmanager
async def _patched(backend: _Backend, set_command=None):
    async def get_devices(self):
        return await backend.get_devices(self)

    with patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_devices",
        new=get_devices,
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.get_status",
        new=AsyncMock(return_value=[]),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.authenticate",
        new=AsyncMock(return_value=None),
    ), patch(
        "custom_components.smartslydr.SmartSlydrApiClient.set_command",
        new=set_command or AsyncMock(return_value=[]),
    ):
        yield


@asynccontextmanager
async def _setup(hass, backend, options=None, set_command=None):
    entry = _make_entry(hass, options=options)
    async with _patched(backend, set_command):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        try:
            yield entry
        finally:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


def _cover_id(hass, device_id="dev-r2@example.com") -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "cover", DOMAIN, f"{device_id}_cover"
    )
    assert entity_id is not None
    return entity_id


def _cover(hass) -> SmartSlydrCover:
    return hass.data["entity_components"]["cover"].get_entity(_cover_id(hass))


# ---------------------------------------------------------------------
# 1. Releases wait for the tests
# ---------------------------------------------------------------------


def _load(name: str) -> dict:
    data = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    # PyYAML reads the bare key `on` as the boolean True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def test_validate_workflow_is_reusable() -> None:
    assert "workflow_call" in _load("validate.yml")["on"]


def test_release_needs_validation() -> None:
    jobs = _load("release.yml")["jobs"]
    assert jobs["validate"]["uses"] == "./.github/workflows/validate.yml"
    assert jobs["release"]["needs"] == "validate"
    assert jobs["release"]["permissions"] == {"contents": "write"}


# ---------------------------------------------------------------------
# 2. recalibrate_cover with an area or device target
# ---------------------------------------------------------------------

_CAL_KEY = f"{CALIBRATED_DURATION_OPTION_PREFIX}dev-r2@example.com"


@pytest.mark.asyncio
async def test_recalibrate_by_area(hass: HomeAssistant) -> None:
    async with _setup(hass, _Backend(), options={_CAL_KEY: 12.0}) as entry:
        area = ar.async_get(hass).async_create("Patio")
        er.async_get(hass).async_update_entity(_cover_id(hass), area_id=area.id)
        await hass.services.async_call(
            DOMAIN, "recalibrate_cover", {"area_id": area.id}, blocking=True
        )
        await hass.async_block_till_done()
        assert _CAL_KEY not in entry.options


@pytest.mark.asyncio
async def test_recalibrate_by_device(hass: HomeAssistant) -> None:
    async with _setup(hass, _Backend(), options={_CAL_KEY: 12.0}) as entry:
        device_id = er.async_get(hass).async_get(_cover_id(hass)).device_id
        await hass.services.async_call(
            DOMAIN, "recalibrate_cover", {"device_id": device_id}, blocking=True
        )
        await hass.async_block_till_done()
        assert _CAL_KEY not in entry.options


@pytest.mark.asyncio
async def test_recalibrate_by_entity_still_works(hass: HomeAssistant) -> None:
    async with _setup(hass, _Backend(), options={_CAL_KEY: 12.0}) as entry:
        await hass.services.async_call(
            DOMAIN,
            "recalibrate_cover",
            {"entity_id": _cover_id(hass)},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert _CAL_KEY not in entry.options


# ---------------------------------------------------------------------
# 3. Partial moves animate over their share of the travel time
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_move_animates_over_its_share(hass: HomeAssistant) -> None:
    animate = AsyncMock()
    async with _setup(hass, _Backend(position=100)):
        with patch.object(SmartSlydrCover, "_animate_to", animate):
            await hass.services.async_call(
                "cover",
                "set_cover_position",
                {"entity_id": _cover_id(hass), "position": 80},
                blocking=True,
            )
            await hass.async_block_till_done()
    start, target, duration = animate.call_args.args
    assert (start, target) == (100, 80)
    assert duration == pytest.approx(DEFAULT_MOVE_DURATION * 0.2)


@pytest.mark.asyncio
async def test_full_move_animates_over_full_time(hass: HomeAssistant) -> None:
    animate = AsyncMock()
    async with _setup(hass, _Backend(position=100)):
        with patch.object(SmartSlydrCover, "_animate_to", animate):
            await hass.services.async_call(
                "cover", "close_cover", {"entity_id": _cover_id(hass)}, blocking=True
            )
            await hass.async_block_till_done()
    assert animate.call_args.args[2] == pytest.approx(DEFAULT_MOVE_DURATION)


# ---------------------------------------------------------------------
# 4. Missing or odd position values
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (50, 50),
        ("50", 50),
        (50.7, 50),
        (0, 0),
        (100, 100),
        (None, None),
        ("abc", None),
        (True, None),
        (150, None),
        (-1, None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_coerce_position(value, expected) -> None:
    assert coerce_position(value) == expected
    # The old import path still works.
    assert _coerce_position(value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("position", [None, "abc", 250])
async def test_unusable_position_shows_unknown(hass: HomeAssistant, position) -> None:
    async with _setup(hass, _Backend(position=position)):
        state = hass.states.get(_cover_id(hass))
        assert state.state == STATE_UNKNOWN
        assert "current_position" not in state.attributes


@pytest.mark.asyncio
async def test_command_with_unknown_position_is_sent(hass: HomeAssistant) -> None:
    set_command = AsyncMock(return_value=[])
    async with _setup(hass, _Backend(position=None), set_command=set_command):
        await hass.services.async_call(
            "cover", "open_cover", {"entity_id": _cover_id(hass)}, blocking=True
        )
        await hass.async_block_till_done()
        cover = _cover(hass)
        assert cover._move_task is None
        assert not cover.is_opening
    sent = set_command.call_args.args[0][0]["commands"][0]
    assert sent == {"key": "position", "value": 100}


# ---------------------------------------------------------------------
# 5. Reauth uses the entry's API URL
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reauth_checks_against_custom_url(hass: HomeAssistant) -> None:
    entry = _make_entry(hass, options={CONF_BASE_URL: CUSTOM_URL})
    client_cls = MagicMock()
    client_cls.return_value.authenticate = AsyncMock(return_value=None)
    async with _patched(_Backend()):
        with patch(
            "custom_components.smartslydr.config_flow.SmartSlydrApiClient",
            client_cls,
        ):
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={
                    "source": config_entries.SOURCE_REAUTH,
                    "entry_id": entry.entry_id,
                    "unique_id": entry.unique_id,
                },
                data=entry.data,
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_PASSWORD: "new"}
            )
            await hass.async_block_till_done()
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert client_cls.call_args.kwargs["base_url"] == CUSTOM_URL
    await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------
# 6. Calibration estimate
# ---------------------------------------------------------------------


def _cal(sample=None) -> dict:
    return {"start": 0, "target": 100, "t_start": 0.0, "last_sample": sample}


@pytest.mark.parametrize(
    ("sample", "now", "expected"),
    [
        # No poll between the command and arrival: all we know.
        (None, 20.0, 20.0),
        # Two thirds of the way at 10 s: about 15 s in all.
        ((10.0, 66), 20.0, 10.0 / 0.66),
        # Still at the start at 10 s, there at 20 s: the middle.
        ((10.0, 0), 20.0, 15.0),
        # Extrapolation past the arriving poll is capped by it.
        ((10.0, 20), 20.0, 20.0),
    ],
)
def test_estimate_traversal(sample, now, expected) -> None:
    assert SmartSlydrCover._estimate_traversal(_cal(sample), now) == pytest.approx(
        expected
    )


def test_estimate_traversal_closing() -> None:
    cal = {"start": 100, "target": 0, "t_start": 0.0, "last_sample": (8.0, 50)}
    assert SmartSlydrCover._estimate_traversal(cal, 20.0) == pytest.approx(16.0)


@pytest.mark.asyncio
async def test_calibration_uses_last_poll_before_arrival(hass: HomeAssistant) -> None:
    backend = _Backend(position=0)
    clock = [1000.0]
    with patch.object(
        cover_mod, "time", SimpleNamespace(monotonic=lambda: clock[0])
    ):
        async with _setup(hass, backend) as entry:
            coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
            cover = _cover(hass)
            cover._start_calibration_if_full_traversal(0, 100)
            assert cover._calibration_pending is not None

            clock[0] += 10
            backend.position = 50
            await coordinator.async_refresh()

            clock[0] += 10
            backend.position = 100
            await coordinator.async_refresh()
            await hass.async_block_till_done()

            # Halfway at 10 s means about 20 s for the whole travel.
            assert entry.options[_CAL_KEY] == pytest.approx(20.0)

            backend.position = 0
            await coordinator.async_refresh()
            cover._start_calibration_if_full_traversal(0, 100)
            clock[0] += 10
            backend.position = 75
            await coordinator.async_refresh()
            clock[0] += 10
            backend.position = 100
            await coordinator.async_refresh()
            await hass.async_block_till_done()
            # Three quarters at 10 s: about 13.3 s, where timing to the
            # arriving poll said 20 s.
            assert entry.options[_CAL_KEY] == pytest.approx(13.33, abs=0.01)


# ---------------------------------------------------------------------
# 7. Repair cards per account
# ---------------------------------------------------------------------


def _issue(hass, key, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


@pytest.mark.asyncio
async def test_one_account_poll_does_not_clear_another_card(
    hass: HomeAssistant,
) -> None:
    backend = _Backend()
    broken = _make_entry(hass, "broken@example.com")
    working = _make_entry(hass, "working@example.com")
    backend.failing.add("broken@example.com")
    async with _patched(backend):
        # Setting up the integration sets up both entries.
        await hass.config_entries.async_setup(broken.entry_id)
        await hass.async_block_till_done()
        assert _issue(hass, ISSUE_UPSTREAM_UNEXPECTED, broken) is not None
        assert working.state is config_entries.ConfigEntryState.LOADED

        coordinator = hass.data[DOMAIN][working.entry_id]["coordinator"]
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert _issue(hass, ISSUE_UPSTREAM_UNEXPECTED, broken) is not None
        assert _issue(hass, ISSUE_UPSTREAM_UNEXPECTED, working) is None
        issue = _issue(hass, ISSUE_UPSTREAM_UNEXPECTED, broken)
        assert issue.translation_placeholders == {"title": "broken@example.com"}
        await hass.config_entries.async_unload(working.entry_id)
        await hass.config_entries.async_unload(broken.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_fix_flow_only_resets_its_own_account(hass: HomeAssistant) -> None:
    first = _make_entry(hass, "a@example.com", options={CONF_BASE_URL: CUSTOM_URL})
    second = _make_entry(hass, "b@example.com", options={CONF_BASE_URL: CUSTOM_URL})
    flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_UPSTREAM_UNAVAILABLE}_{first.entry_id}",
        {"entry_id": first.entry_id},
    )
    flow.hass = hass
    result = await flow.async_step_init()
    assert result["step_id"] == "confirm_with_reset"
    await flow.async_step_confirm_with_reset({"reset_base_url": True})
    assert CONF_BASE_URL not in first.options
    assert second.options[CONF_BASE_URL] == CUSTOM_URL


@pytest.mark.asyncio
async def test_fix_flow_ignores_other_accounts_custom_url(
    hass: HomeAssistant,
) -> None:
    plain = _make_entry(hass, "a@example.com")
    _make_entry(hass, "b@example.com", options={CONF_BASE_URL: CUSTOM_URL})
    flow = await async_create_fix_flow(
        hass,
        f"{ISSUE_UPSTREAM_UNAVAILABLE}_{plain.entry_id}",
        {"entry_id": plain.entry_id},
    )
    flow.hass = hass
    result = await flow.async_step_init()
    assert result["step_id"] == "confirm"


@pytest.mark.asyncio
async def test_unload_and_remove_clear_the_accounts_cards(
    hass: HomeAssistant,
) -> None:
    backend = _Backend()
    keep = _make_entry(hass, "keep@example.com")
    async with _setup(hass, backend) as entry:
        for key in (ISSUE_RATE_LIMITED, ISSUE_POLLING_DISABLED, ISSUE_UPSTREAM_UNAVAILABLE):
            for owner in (entry, keep):
                ir.async_create_issue(
                    hass,
                    DOMAIN,
                    f"{key}_{owner.entry_id}",
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=key,
                )
    # Left the context: the entry was unloaded.
    for key in (ISSUE_RATE_LIMITED, ISSUE_POLLING_DISABLED, ISSUE_UPSTREAM_UNAVAILABLE):
        assert _issue(hass, key, entry) is None
        assert _issue(hass, key, keep) is not None

    await hass.config_entries.async_remove(keep.entry_id)
    await hass.async_block_till_done()
    for key in (ISSUE_RATE_LIMITED, ISSUE_POLLING_DISABLED, ISSUE_UPSTREAM_UNAVAILABLE):
        assert _issue(hass, key, keep) is None


def test_issue_titles_name_the_account() -> None:
    import json

    for name in ("strings.json", "translations/en.json"):
        issues = json.loads(
            (ROOT / "custom_components" / "smartslydr" / name).read_text()
        )["issues"]
        for key in (
            ISSUE_UPSTREAM_UNEXPECTED,
            ISSUE_UPSTREAM_UNAVAILABLE,
            ISSUE_RATE_LIMITED,
        ):
            assert "{title}" in issues[key]["title"]
