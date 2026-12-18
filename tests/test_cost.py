"""Tiered water cost: billing periods, pricing, options and the cost statistic."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.mast_water.const import (
    CONF_BILLING_ONLY,
    CONF_CARD,
    CONF_COMPANY_ID,
    CONF_HIGH_RATE,
    CONF_LOW_RATE,
    CONF_RESIDENTS,
    CONF_TOKEN,
    DEFAULT_HIGH_RATE,
    DEFAULT_LOW_RATE,
    DOMAIN,
    RATES_URL,
)
from custom_components.mast_water.coordinator import _cost_metadata
from custom_components.mast_water.helpers import (
    BillingPeriod,
    CostAnchor,
    CostPeriod,
    Reading,
    Tariff,
    build_cost_rows,
    cost_anchor_from_dict,
    cost_anchor_to_dict,
    cost_period,
    current_allowance,
)

from .test_integration import (
    API,
    CARD,
    STATS,
    fake_get_readings,
    mk_token,
    readings,
    setup_entry,
)

COST_ID = f"{DOMAIN}:cost_{CARD}"
TARIFF = {CONF_RESIDENTS: 1, CONF_LOW_RATE: 10.0, CONF_HIGH_RATE: 20.0}


def bill(end: date, days: int | None = 61) -> BillingPeriod:
    return BillingPeriod(end, None, None, days, None, None, None, None, None, None)


# ------------------------------------------------------------------ billing periods


def test_period_from_bill():
    bills = [bill(date(2026, 8, 18))]
    assert cost_period(date(2026, 8, 18), bills) == CostPeriod(
        date(2026, 6, 18), date(2026, 8, 18), 2
    )
    assert cost_period(date(2026, 6, 19), bills).end == date(2026, 8, 18)


def test_period_after_last_bill_repeats_its_length():
    bills = [bill(date(2026, 8, 18))]
    assert cost_period(date(2026, 8, 19), bills) == CostPeriod(
        date(2026, 8, 18), date(2026, 10, 18), 2
    )
    assert cost_period(date(2026, 10, 18), bills).end == date(2026, 10, 18)
    assert cost_period(date(2026, 10, 19), bills).end == date(2026, 12, 18)


def test_period_length_from_previous_bill_when_days_missing():
    bills = [bill(date(2026, 6, 18), None), bill(date(2026, 8, 18), None)]
    period = cost_period(date(2026, 7, 1), bills)
    assert period == CostPeriod(date(2026, 6, 18), date(2026, 8, 18), 2)
    # The first bill has no length at all: calendar months.
    assert cost_period(date(2026, 6, 1), bills) == CostPeriod(
        date(2026, 5, 31), date(2026, 6, 30), 1
    )


def test_period_without_bills_is_the_calendar_month():
    assert cost_period(date(2026, 2, 10), []) == CostPeriod(
        date(2026, 1, 31), date(2026, 2, 28), 1
    )
    assert cost_period(date(2026, 12, 31), []) == CostPeriod(
        date(2026, 11, 30), date(2026, 12, 31), 1
    )
    # Before the first bill's period: calendar months too.
    assert cost_period(date(2026, 1, 5), [bill(date(2026, 8, 18))]).months == 1


def test_monthly_bills():
    assert cost_period(date(2026, 3, 1), [bill(date(2026, 3, 10), 30)]).months == 1


# ------------------------------------------------------------------ pricing


def _days(values: list[float], first: date = date(2026, 8, 17)) -> list[Reading]:
    return [Reading(first + timedelta(days=i), v) for i, v in enumerate(values)]


def test_allowance_per_resident_with_a_minimum_per_home():
    assert Tariff(4, 1.0, 2.0).allowance(1) == pytest.approx(14.0)
    assert Tariff(3, 1.0, 2.0).allowance(2) == pytest.approx(21.0)
    # Every home gets at least 7 m3 a month, so one or two residents get the same.
    assert Tariff(2, 1.0, 2.0).allowance(1) == pytest.approx(7.0)
    assert Tariff(1, 1.0, 2.0).allowance(1) == pytest.approx(7.0)
    assert Tariff(1, 1.0, 2.0).allowance(2) == pytest.approx(14.0)


def test_cost_splits_usage_at_the_allowance():
    tariff = Tariff(1, 10.0, 20.0)  # the 7 m3 monthly minimum: 14 m3 per two months
    # Period closes 08-18; the next one starts on 08-19 with nothing used yet.
    data = _days([100.0, 101.0, 105.0, 117.0, 121.0])
    rows, anchor = build_cost_rows(data, UTC, tariff, [bill(date(2026, 8, 18))], None)
    assert [r.total for r in rows] == pytest.approx(
        [
            0.0,  # zero point
            10.0,  # 08-18: 1 m3, old period
            50.0,  # 08-19: 4 m3, new period (4 of 14 used)
            50.0 + 10 * 10 + 2 * 20,  # 08-20: 12 m3, 10 low then 2 high
            190.0 + 4 * 20,  # 08-21: allowance used up
        ]
    )
    # Per rate: 1 + 4 + 10 m3 low, 2 + 4 m3 high.
    assert [r.low_usage for r in rows] == pytest.approx([0, 1, 5, 15, 15])
    assert [r.high_usage for r in rows] == pytest.approx([0, 0, 0, 2, 6])
    assert [r.low_cost for r in rows] == pytest.approx([0, 10, 50, 150, 150])
    assert [r.high_cost for r in rows] == pytest.approx([0, 0, 0, 40, 120])
    assert all(r.total == pytest.approx(r.low_cost + r.high_cost) for r in rows)
    assert anchor == CostAnchor(
        date(2026, 8, 21),
        121.0,
        270.0,
        date(2026, 10, 18),
        20.0,
        15.0,
        6.0,
        150.0,
        120.0,
    )


def test_cost_continues_from_anchor_and_ignores_decreases():
    tariff = Tariff(4, 1.0, 3.0)  # 14 m3 a month, 28 m3 per two-month period
    anchor = CostAnchor(date(2026, 9, 1), 500.0, 42.0, date(2026, 10, 18), 27.0)
    data = [
        Reading(date(2026, 8, 31), 499.0),  # before the anchor: skipped
        Reading(date(2026, 9, 1), 500.0),
        Reading(date(2026, 9, 2), 502.0),  # 1 low + 1 high
        Reading(date(2026, 9, 3), 10.0),  # meter replaced: adds nothing
    ]
    rows, anchor = build_cost_rows(data, UTC, tariff, [bill(date(2026, 8, 18))], anchor)
    assert [r.total for r in rows] == pytest.approx([46.0, 46.0])
    assert rows[-1].low_usage == pytest.approx(1.0)
    assert rows[-1].high_usage == pytest.approx(1.0)
    assert rows[0].start == datetime(2026, 9, 2, tzinfo=UTC)
    assert anchor.reading == 10.0
    assert anchor.period_usage == pytest.approx(29.0)


def test_rate_changes_apply_forward():
    anchor = CostAnchor(date(2026, 9, 1), 500.0, 42.0, date(2026, 10, 18), 0.0)
    rows, _ = build_cost_rows(
        [Reading(date(2026, 9, 2), 501.0)],
        UTC,
        Tariff(1, 9.0, 18.0),
        [bill(date(2026, 8, 18))],
        anchor,
    )
    assert rows[0].total == pytest.approx(51.0)
    assert rows[0].low_cost == pytest.approx(9.0)


def test_allowance_left_in_the_current_period():
    tariff = Tariff(4, 1.0, 3.0)  # 28 m3 per two-month period
    bills = [bill(date(2026, 8, 18))]
    anchor = CostAnchor(date(2026, 9, 1), 500.0, 42.0, date(2026, 10, 18), 10.5)
    allowance = current_allowance(anchor, tariff, bills, date(2026, 9, 2))
    assert allowance.period_start == date(2026, 8, 19)
    assert allowance.period_end == date(2026, 10, 18)
    assert allowance.allowance == pytest.approx(28.0)
    assert allowance.used == pytest.approx(10.5)
    assert allowance.left == pytest.approx(17.5)
    # A new period has started since the latest reading: nothing used yet.
    allowance = current_allowance(anchor, tariff, bills, date(2026, 10, 19))
    assert allowance.period_start == date(2026, 10, 19)
    assert allowance.used == 0.0
    assert allowance.left == pytest.approx(28.0)
    # Over the allowance: none left, never negative.
    over = CostAnchor(date(2026, 9, 1), 500.0, 42.0, date(2026, 10, 18), 30.0)
    assert current_allowance(over, tariff, bills, date(2026, 9, 2)).left == 0.0


def test_cost_anchor_round_trip():
    anchor = CostAnchor(
        date(2026, 9, 1), 500.5, 42.25, date(2026, 10, 18), 3.0, 4.0, 1.0, 40.0, 2.25
    )
    assert cost_anchor_from_dict(cost_anchor_to_dict(anchor)) == anchor
    # Saved before the per-rate statistics: priced again from scratch.
    old = cost_anchor_to_dict(anchor)
    for key in ("low_usage", "high_usage", "low_cost", "high_cost"):
        del old[key]
    assert cost_anchor_from_dict(old) is None
    assert cost_anchor_from_dict(None) is None
    assert cost_anchor_from_dict({"day": "2026-09-01"}) is None


# ------------------------------------------------------------------ integration


def make_entry(options: dict | None = None, **data) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=CARD,
        data={
            CONF_CARD: CARD,
            CONF_TOKEN: mk_token(48),
            CONF_COMPANY_ID: "110",
            **data,
        },
        options=options or {},
    )


def billing_patch():
    """A monthly bill closing on the fourth reading day; later days fall in the next
    period."""
    end = readings()[3].day
    return patch(f"{API}.async_get_billing_periods", return_value=[bill(end, 30)])


# Deltas from tests.test_integration.readings(): days 1-3 are 3.336 m3 in the billed
# period, days 4-11 are 8.528 m3 in the next one (7 low, 1.528 high: one resident
# gets the 7 m3 monthly minimum).
EXPECTED_COST = 3.336 * 10 + 7 * 10 + 1.528 * 20


def _cost_calls(stats, stat_id: str = COST_ID) -> list:
    return [c for c in stats.call_args_list if c.args[1]["statistic_id"] == stat_id]


def _allowance_entity(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{CARD}_allowance_left"
    )


async def test_no_cost_statistic_without_residents(hass: HomeAssistant, hass_storage):
    entry = make_entry()
    with patch(f"{API}.async_get_readings", fake_get_readings), patch(STATS) as stats:
        await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert not _cost_calls(stats)
    assert _allowance_entity(hass) is None


async def test_cost_statistic_imported_with_tariff(hass: HomeAssistant, hass_storage):
    entry = make_entry(TARIFF)
    with (
        patch(f"{API}.async_get_readings", fake_get_readings),
        billing_patch(),
        patch(STATS) as stats,
    ):
        await setup_entry(hass, entry)

    (call,) = _cost_calls(stats)
    _, metadata, rows = call.args
    assert metadata["source"] == DOMAIN
    assert metadata["has_sum"] is True
    assert metadata["unit_of_measurement"] == "ILS"
    assert metadata["name"] == "MAST water cost"
    assert len(rows) == 12
    assert rows[0]["sum"] == 0.0
    assert rows[-1]["sum"] == pytest.approx(EXPECTED_COST)

    # The same usage and cost, split by rate, as four more statistics.
    expected = {
        f"{DOMAIN}:meter_low_{CARD}": ("m³", 3.336 + 7),
        f"{DOMAIN}:meter_high_{CARD}": ("m³", 1.528),
        f"{DOMAIN}:cost_low_{CARD}": ("ILS", (3.336 + 7) * 10),
        f"{DOMAIN}:cost_high_{CARD}": ("ILS", 1.528 * 20),
    }
    for stat_id, (unit, total) in expected.items():
        (call,) = _cost_calls(stats, stat_id)
        _, metadata, tier_rows = call.args
        assert metadata["unit_of_measurement"] == unit
        assert metadata["has_sum"] is True
        assert len(tier_rows) == 12
        assert tier_rows[0]["sum"] == 0.0
        assert tier_rows[-1]["sum"] == pytest.approx(total)

    # The current period started after the bill: 8.528 m3 used of the 7 m3 allowance.
    state = hass.states.get(_allowance_entity(hass))
    assert float(state.state) == 0.0
    assert state.attributes["allowance"] == pytest.approx(7.0)
    assert state.attributes["used"] == pytest.approx(8.528)
    assert (
        state.attributes["period_start"]
        == (readings()[3].day + timedelta(days=1)).isoformat()
    )

    stored = hass_storage[f"{DOMAIN}.{CARD}"]["data"]
    assert stored["cost"]["day"] == readings()[-1].day.isoformat()
    assert stored["day"] == readings()[-1].day.isoformat()  # meter anchor kept

    # The next poll has nothing new: no more cost rows.
    with (
        patch(f"{API}.async_get_readings", fake_get_readings),
        billing_patch(),
        patch(STATS) as stats,
    ):
        await entry.runtime_data.async_refresh()
    assert not _cost_calls(stats)


async def test_enabling_cost_prices_the_imported_history(
    hass: HomeAssistant, hass_storage
):
    """Turning cost tracking on later prices the meter history from the recorder."""
    entry = make_entry()
    with patch(f"{API}.async_get_readings", fake_get_readings), billing_patch():
        await setup_entry(hass, entry)
        await async_wait_recording_done(hass)

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        assert result["description_placeholders"] == {"rates_url": RATES_URL}
        defaults = {key.schema: key.default() for key in result["data_schema"].schema}
        assert defaults == {
            CONF_RESIDENTS: 0,
            CONF_LOW_RATE: DEFAULT_LOW_RATE,
            CONF_HIGH_RATE: DEFAULT_HIGH_RATE,
        }
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**TARIFF, CONF_RESIDENTS: 1.0}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()  # the options change reloads the entry
        await async_wait_recording_done(hass)

    assert entry.options == TARIFF
    assert entry.state is ConfigEntryState.LOADED
    start = datetime.combine(readings()[0].day, datetime.min.time(), dt_util.UTC)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start - timedelta(days=2),
        None,
        {COST_ID},
        "hour",
        None,
        {"sum"},
    )
    rows = found[COST_ID]
    assert len(rows) == 12
    assert rows[-1]["sum"] == pytest.approx(EXPECTED_COST)


async def test_disabling_cost_forgets_the_anchor(hass: HomeAssistant, hass_storage):
    entry = make_entry(TARIFF)
    with (
        patch(f"{API}.async_get_readings", fake_get_readings),
        billing_patch(),
        patch(STATS),
    ):
        await setup_entry(hass, entry)
        assert "cost" in hass_storage[f"{DOMAIN}.{CARD}"]["data"]
        hass.config_entries.async_update_entry(
            entry, options={**TARIFF, CONF_RESIDENTS: 0}
        )
        await hass.async_block_till_done()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert "cost" not in hass_storage[f"{DOMAIN}.{CARD}"]["data"]


async def _cost_rows(hass: HomeAssistant) -> list:
    start = datetime.combine(readings()[0].day, datetime.min.time(), dt_util.UTC)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start - timedelta(days=30),
        None,
        {COST_ID},
        "hour",
        None,
        {"sum"},
    )
    return found.get(COST_ID, [])


async def test_reenabling_cost_clears_the_old_statistic(
    hass: HomeAssistant, hass_storage
):
    """Turning cost off and on reprices from zero, so stale older rows must go."""
    entry = make_entry(TARIFF)
    with patch(f"{API}.async_get_readings", fake_get_readings), billing_patch():
        await setup_entry(hass, entry)
        await async_wait_recording_done(hass)
        # A row older than the meter history, as on an install older than the
        # repriced window: its total is higher than anything repriced from zero.
        old_start = datetime.combine(
            readings()[0].day - timedelta(days=10), datetime.min.time(), dt_util.UTC
        )
        async_add_external_statistics(
            hass,
            _cost_metadata(CARD),
            [StatisticData(start=old_start, state=999.0, sum=999.0)],
        )
        await async_wait_recording_done(hass)
        assert len(await _cost_rows(hass)) == 13

        for options in ({**TARIFF, CONF_RESIDENTS: 0}, TARIFF):
            hass.config_entries.async_update_entry(entry, options=options)
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            await async_wait_recording_done(hass)

    rows = await _cost_rows(hass)
    assert len(rows) == 12
    assert (
        rows[0]["start"]
        == datetime.combine(
            readings()[0].day, datetime.min.time(), dt_util.DEFAULT_TIME_ZONE
        ).timestamp()
    )
    assert rows[-1]["sum"] == pytest.approx(EXPECTED_COST)


async def test_cost_failure_does_not_break_the_meter(hass: HomeAssistant, hass_storage):
    entry = make_entry(TARIFF)
    with (
        patch(f"{API}.async_get_readings", fake_get_readings),
        patch(
            "custom_components.mast_water.coordinator.build_cost_rows",
            side_effect=RuntimeError("boom"),
        ),
        patch(STATS) as stats,
    ):
        await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    stats.assert_called_once()  # the meter statistic only


async def test_options_abort_for_billing_only(hass: HomeAssistant):
    entry = make_entry(**{CONF_BILLING_ONLY: True})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_daily_readings"
