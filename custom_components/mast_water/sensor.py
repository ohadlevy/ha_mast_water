"""Sensors for MAST water meter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import MastConfigEntry
from .const import CONF_CARD, DOMAIN
from .coordinator import MastCoordinator, MastData

# Deliberately no state_class: the long-term history comes from the external
# statistic (see README), and a state_class here would create a second,
# differently-timestamped series that double counts in the Energy dashboard.


@dataclass(frozen=True, kw_only=True)
class MastSensorDescription(SensorEntityDescription):
    value_fn: Callable[[MastData], float | date | datetime | None]


SENSORS: tuple[MastSensorDescription, ...] = (
    MastSensorDescription(
        key="meter_reading",
        translation_key="meter_reading",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        value_fn=lambda d: d.latest_reading,
    ),
    MastSensorDescription(
        key="daily_usage",
        translation_key="daily_usage",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        value_fn=lambda d: d.daily_usage,
    ),
    # Latest billed period (MAST's GetWaterCardConsumptions). The date is the closing
    # meter reading, i.e. where the next billing period starts.
    MastSensorDescription(
        key="billing_period_end",
        translation_key="billing_period_end",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda d: d.billing.end if d.billing else None,
    ),
    MastSensorDescription(
        key="billing_private_usage",
        translation_key="billing_private_usage",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        value_fn=lambda d: d.billing.private_usage if d.billing else None,
    ),
    MastSensorDescription(
        key="billing_shared_usage",
        translation_key="billing_shared_usage",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        value_fn=lambda d: d.billing.shared_usage if d.billing else None,
    ),
    MastSensorDescription(
        key="billing_total_price",
        translation_key="billing_total_price",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="ILS",
        suggested_display_precision=2,
        value_fn=lambda d: d.billing.total_price if d.billing else None,
    ),
    # Low-rate water left in the current billing period, while cost tracking is on.
    MastSensorDescription(
        key="allowance_left",
        translation_key="allowance_left",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        suggested_display_precision=3,
        value_fn=lambda d: d.allowance.left if d.allowance else None,
    ),
    MastSensorDescription(
        key="token_expiry",
        translation_key="token_expiry",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.token_expiry,
    ),
)


DAILY_SENSOR_KEYS = frozenset({"meter_reading", "daily_usage"})


async def async_setup_entry(
    hass: HomeAssistant, entry: MastConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        MastSensor(coordinator, entry.data[CONF_CARD], desc)
        for desc in SENSORS
        # Billing-only corporations have no daily readings to show.
        if not (coordinator.billing_only and desc.key in DAILY_SENSOR_KEYS)
        and (desc.key != "allowance_left" or coordinator.cost_enabled)
    )


class MastSensor(CoordinatorEntity[MastCoordinator], SensorEntity):
    """A MAST sensor."""

    _attr_has_entity_name = True
    # The history list is for charts and cards; no need to store it in the database.
    _unrecorded_attributes = frozenset({"history"})
    entity_description: MastSensorDescription

    def __init__(
        self,
        coordinator: MastCoordinator,
        card: str,
        description: MastSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{card}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, card)},
            name="MAST water meter",
            manufacturer="MAST",
        )

    @property
    def available(self) -> bool:
        """Keep the token sensor visible while polls fail: that is when it is needed."""
        if self.entity_description.key == "token_expiry":
            return self.coordinator.data is not None
        if self.entity_description.key.startswith("billing_"):
            data = self.coordinator.data
            return super().available and data is not None and data.billing is not None
        if self.entity_description.key == "allowance_left":
            data = self.coordinator.data
            return super().available and data is not None and data.allowance is not None
        return super().available

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Token sensor: issue time and renewals. Billing end: period details.

        Allowance left: the period it is counted in, its allowance and the usage.
        """
        key = self.entity_description.key
        data = self.coordinator.data
        if key == "allowance_left":
            allowance = data.allowance if data else None
            if allowance is None:
                return None
            return {
                "period_start": allowance.period_start.isoformat(),
                "period_end": allowance.period_end.isoformat(),
                "allowance": allowance.allowance,
                "used": allowance.used,
            }
        if key == "billing_period_end":
            period = data.billing if data else None
            if period is None:
                return None
            return {
                "year": period.year,
                "period": period.period,
                "days": period.days,
                "total_usage": period.total_usage,
                "water_price": period.water_price,
                "sewage_price": period.sewage_price,
                # Every billed period, oldest first, e.g. for a bar chart.
                "history": [
                    {
                        "end": p.end.isoformat(),
                        "days": p.days,
                        "private_usage": p.private_usage,
                        "shared_usage": p.shared_usage,
                        "total_price": p.total_price,
                    }
                    for p in data.billing_history
                ],
            }
        if key != "token_expiry":
            return None
        return {
            "issued": data.token_issued.isoformat() if data.token_issued else None,
            "renewals_since_start": data.renewals,
            "rejections_in_a_row": self.coordinator.auth_failures,
            "last_rejection": self.coordinator.last_auth_error,
        }

    @property
    def native_value(self) -> float | date | datetime | None:
        return self.entity_description.value_fn(self.coordinator.data)
