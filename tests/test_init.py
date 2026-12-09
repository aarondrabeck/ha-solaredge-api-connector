"""Integration tests: setup, sensors, credit accounting and statistics."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.solaredge_v2.const import DOMAIN
from custom_components.solaredge_v2.coordinator import SolarEdgeCoordinator

from .conftest import SITE_URL, load_json

NOW = "2026-10-12T17:00:00+00:00"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


@pytest.mark.freeze_time(NOW)
@pytest.mark.usefixtures("setup_credentials")
async def test_setup_and_sensors(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """First refresh fills every sensor and accounts for the initial backfill."""
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED

    assert float(_state(hass, "sensor.home_solar_power")) == pytest.approx(5.2)
    assert float(_state(hass, "sensor.home_home_power")) == pytest.approx(1.8)
    # Exporting: HA polarity is positive = import.
    assert float(_state(hass, "sensor.home_grid_power")) == pytest.approx(-1.2005)
    assert _state(hass, "sensor.home_grid_status") == "exporting"
    # Charging: positive = discharge.
    assert float(_state(hass, "sensor.home_battery_power")) == pytest.approx(-2.0)
    assert _state(hass, "sensor.home_battery_status") == "charging"
    # The API reports state of energy as a 0-1 fraction (1.0 = full).
    assert float(_state(hass, "sensor.home_battery_state_of_charge")) == pytest.approx(100)
    assert float(_state(hass, "sensor.home_battery_usable_capacity")) == pytest.approx(4.85)
    # Per-battery entities live on the battery's own device.
    assert float(_state(hass, "sensor.battery_1_state_of_charge")) == pytest.approx(100)
    assert float(_state(hass, "sensor.battery_1_power")) == pytest.approx(-2.0)
    assert float(_state(hass, "sensor.battery_1_remaining_energy")) == pytest.approx(4.85)
    assert float(_state(hass, "sensor.home_grid_import_energy")) == pytest.approx(4489.617)
    assert float(_state(hass, "sensor.home_solar_energy")) == pytest.approx(6203.3)
    assert float(_state(hass, "sensor.home_battery_charge_energy")) == pytest.approx(3000000)

    # site + devices + 2 telemetry + 3 windows for each of the 2 counters
    assert _state(hass, "sensor.home_api_credits_used") == "10"
    assert int(_state(hass, "sensor.home_api_credits_projected")) <= 1800

    # A tick before anything is due must not spend credits.
    calls = mock_api.call_count
    freezer.tick(timedelta(minutes=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert mock_api.call_count == calls
    assert _state(hass, "sensor.home_api_credits_used") == "10"

    # The complete 15:00 UTC hour was imported as an external statistic.
    await async_wait_recording_done(hass)
    stats = await hass.async_add_executor_job(
        get_last_statistics, hass, 1, f"{DOMAIN}:3581845_grid_import", True, {"sum"}
    )
    row = stats[f"{DOMAIN}:3581845_grid_import"][0]
    assert row["sum"] == pytest.approx(4489.6)


@pytest.mark.freeze_time(NOW)
@pytest.mark.usefixtures("setup_credentials")
async def test_credit_exhaustion_raises_issue(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A credit-limit 429 pauses polling and creates a repair issue."""
    aioclient_mock.get(SITE_URL, json=load_json("site.json"))
    aioclient_mock.get(f"{SITE_URL}/devices", json=load_json("devices.json"))
    aioclient_mock.get(
        f"{SITE_URL}/meters/telemetry",
        status=429,
        text='{"detail": "Monthly credit limit reached."}',
        headers={"x-ratelimit-remaining-minute": "5"},
    )
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"credits_exhausted_{config_entry.entry_id}")
    assert issue is not None
    assert config_entry.runtime_data.ledger.exhausted


@pytest.mark.usefixtures("setup_credentials")
async def test_auth_error_starts_reauth(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A rejected token puts the entry into reauth."""
    aioclient_mock.get(SITE_URL, status=401, text='{"message": "Unauthorized"}')
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


@pytest.mark.freeze_time(NOW)
@pytest.mark.usefixtures("setup_credentials")
async def test_restart_reuses_cached_state(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """Reloading restores from storage without spending credits."""
    await _setup(hass, config_entry)
    calls = mock_api.call_count
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert mock_api.call_count == calls
    assert float(_state(hass, "sensor.home_solar_power")) == pytest.approx(5.2)


@pytest.mark.freeze_time(NOW)
@pytest.mark.usefixtures("setup_credentials")
async def test_only_site_and_battery_devices(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """Inverters and meters don't become empty devices; stale ones are removed."""
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={(DOMAIN, "7E1234AB-CD")}
    )
    await _setup(hass, config_entry)
    identifiers = {
        next(iter(device.identifiers))[1]
        for device in dr.async_entries_for_config_entry(registry, config_entry.entry_id)
    }
    assert identifiers == {"3581845", "BATT-001"}
    battery = next(
        d
        for d in dr.async_entries_for_config_entry(registry, config_entry.entry_id)
        if (DOMAIN, "BATT-001") in d.identifiers
    )
    assert battery.model == "Home Battery 10kWh"
    assert battery.via_device_id is not None


@pytest.mark.parametrize("recover_gap", [False, True])
async def test_hourly_solar_from_inverters(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    recover_gap: bool,
) -> None:
    """A single poll recovers solar hours even if the grid cursor has advanced."""
    coordinator = SolarEdgeCoordinator(hass, config_entry, AsyncMock(return_value="token"))
    now = datetime.fromisoformat(NOW)
    coordinator.counter_cursor = now - timedelta(hours=2)
    if recover_gap:
        coordinator.counter_cursor = now - timedelta(minutes=15)
        coordinator.counter_state["solar"] = {"last_hour": (now - timedelta(hours=4)).isoformat()}
    meters = load_json("meters_lifetime.json")
    meters["meters"] = meters["meters"][:1]
    aioclient_mock.get(f"{SITE_URL}/meters/lifetime-energy", json=meters)
    aioclient_mock.get(
        f"{SITE_URL}/inverters/lifetime-energy",
        params={"from": "2026-10-12T14:00:00Z", "to": "2026-10-12T17:00:00Z"},
        json={
            "inverters": [
                {
                    "serialNumber": serial,
                    "unit": "KWH",
                    "lifetimeEnergy": [
                        {"timestamp": (now - timedelta(hours=hours)).isoformat(), "value": base + i}
                        for i, hours in enumerate([3, 2, 1])
                    ],
                }
                for serial, base in (("A", 10), ("B", 20))
            ]
        },
    )
    await coordinator._async_fetch_energy(now)
    assert coordinator.values["solar_energy"] == 34_000
    assert coordinator.values["grid_import_energy"] == 4_489_617
    assert coordinator.energy_calls == coordinator.ledger.used == 2

    await async_wait_recording_done(hass)
    stat_id = f"{DOMAIN}:3581845_solar"
    stats = await hass.async_add_executor_job(get_last_statistics, hass, 2, stat_id, True, {"sum"})
    assert {row["start"]: row["sum"] for row in stats[stat_id]} == {
        (now - timedelta(hours=3)).timestamp(): 30,
        (now - timedelta(hours=2)).timestamp(): 32,
    }


@pytest.mark.parametrize(
    ("status", "inverters"),
    [
        (200, []),
        (
            200,
            [
                {"serialNumber": "A", "lifetimeEnergy": [{"timestamp": NOW, "value": 15}]},
                {"serialNumber": "B", "lifetimeEnergy": []},
            ],
        ),
        (403, []),
        (404, []),
    ],
)
async def test_inverter_site_fallback(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    inverters: list[dict],
) -> None:
    """Empty or incomplete totals can recover; denied endpoints cost only one probe."""
    coordinator = SolarEdgeCoordinator(hass, config_entry, AsyncMock(return_value="token"))
    now = datetime.fromisoformat(NOW)
    coordinator.counter_cursor = now - timedelta(hours=2)
    coordinator.capabilities["meters"] = False
    aioclient_mock.get(
        f"{SITE_URL}/inverters/lifetime-energy", status=status, json={"inverters": inverters}
    )
    aioclient_mock.get(f"{SITE_URL}/lifetime-energy", json={"energy": 42, "unit": "KWH"})
    await coordinator._async_fetch_energy(now)
    assert coordinator.values["solar_energy"] == 42_000
    assert "solar" not in coordinator.counter_state
    assert coordinator.ledger.used == 2
    expected_calls = 2 if status == 200 else 1
    assert coordinator.energy_calls == expected_calls
    await coordinator._async_fetch_energy(now + timedelta(hours=3))
    assert coordinator.ledger.used == 2 + expected_calls
