"""Sensor platform."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_ENTITIES,
    DEFAULT_METRICS,
    DOMAIN,
    METRIC_ALIAS,
    METRIC_POE_POWER,
    METRIC_POE_STATUS,
    METRIC_PVID,
    METRIC_RX_RATE,
    METRIC_RX_TOTAL,
    METRIC_SPEED,
    METRIC_TX_RATE,
    METRIC_TX_TOTAL,
    POE_METRICS,
)
from .coordinator import NetvizConfigEntry, NetvizCoordinator
from .entity import NetvizEntity, NetvizPortEntity
from .snmp import name_radio_key
from .model import (
    faceplate_geometry,
    generated_geometry,
    is_template,
    template_geometry,
    with_radios,
)


_LOGGER = logging.getLogger(__name__)


def _radio_unique_id_moves(
    registry: er.EntityRegistry, coordinator: NetvizCoordinator
) -> dict[str, str]:
    """Old unique_id -> stable unique_id, for every radio the device reports now.

    The old key is the interface name 0.4.1 keyed by. The ifIndex key before
    that is deliberately not looked for: 0.4.1 already moved those onto names,
    and anything still keyed by ifIndex is an orphan - a re-provision hands old
    ifIndexes to different radios, so matching one would graft a dead entity's
    history onto an unrelated radio.

    The mapping can only be made from a live poll - nothing in the registry says
    which MAC address `cap5` had - so it runs at every setup rather than once on
    a version bump, and a radio that was off at upgrade time is moved the first
    time it is seen again. An orphan from an earlier re-provision has no current
    radio to map to and stays where it is, to be deleted by hand.
    """
    entry_id = coordinator.config_entry.entry_id
    moves: dict[str, str] = {}
    for ifindex, radio in coordinator.wireless.get("radios", {}).items():
        new_unique = f"{entry_id}_{radio['key']}"
        old_unique = f"{entry_id}_{name_radio_key(radio.get('name'), ifindex)}"
        if old_unique == new_unique or old_unique in moves:
            continue
        if registry.async_get_entity_id("sensor", DOMAIN, old_unique) is None:
            continue
        moves[old_unique] = new_unique
    return moves


async def _migrate_radio_unique_ids(
    hass: HomeAssistant, coordinator: NetvizCoordinator
) -> None:
    """Move radio sensors off their interface name onto their stable key.

    Rewrites the unique_id in place, so the entity_id, its history in the
    recorder, its area, its customised name and every dashboard or automation
    that names it all carry over. Done before the entities are added, so the
    platform finds the moved registry entry instead of creating a second one.
    """
    registry = er.async_get(hass)
    moves = _radio_unique_id_moves(registry, coordinator)
    if not moves:
        return
    title = coordinator.config_entry.title

    @callback
    def _move(entity: er.RegistryEntry) -> dict | None:
        if entity.domain != "sensor" or (new := moves.get(entity.unique_id)) is None:
            return None
        # A stable-keyed entity may already exist - from a downgrade and upgrade,
        # or two old keys that resolve to one radio. Two entities cannot share a
        # unique_id, so the old one is left alone rather than failing setup.
        if registry.async_get_entity_id("sensor", DOMAIN, new) is not None:
            _LOGGER.warning(
                "%s: %s not re-keyed to %s, an entity already has that key - "
                "the old one can be deleted",
                title,
                entity.entity_id,
                new,
            )
            return None
        _LOGGER.info(
            "%s: re-keying %s from %s to %s", title, entity.entity_id, entity.unique_id, new
        )
        return {"new_unique_id": new}

    await er.async_migrate_entries(hass, coordinator.config_entry.entry_id, _move)


def _undo_our_own_disable(
    hass: HomeAssistant, coordinator: NetvizCoordinator
) -> None:
    """Re-enable a radio sensor this integration itself disabled.

    Radio sensors shipped disabled by default in an earlier version, because back
    then the only device reporting any was a controller listing somebody else's
    radios. `entity_registry_enabled_default` applies once, when the entity is
    created, so changing that default left every already-created one hidden - on
    exactly the access points whose radios are the interesting half. The card then
    drew a block with no entity behind it and no reload could help, because HA
    never re-enables an entity on its own. The same applies to the controller's
    provisioned interfaces, which were disabled on the same reasoning and for the
    same span of versions.

    Only a disable recorded as the integration's own is cleared. One the user made
    is theirs, and stays. Done before the entities are added, so the platform sees
    the cleared flag and adds them in the same pass.
    """
    registry = er.async_get(hass)
    entry_id = coordinator.config_entry.entry_id
    for radio in coordinator.wireless.get("radios", {}).values():
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry_id}_{radio['key']}"
        )
        if entity_id is None:
            continue
        existing = registry.async_get(entity_id)
        if existing is None or existing.disabled_by is not er.RegistryEntryDisabler.INTEGRATION:
            continue
        _LOGGER.info(
            "%s: re-enabling %s, which an earlier version of netviz disabled",
            coordinator.config_entry.title,
            entity_id,
        )
        registry.async_update_entity(entity_id, disabled_by=None)


@dataclass(frozen=True, kw_only=True)
class NetvizSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict], object]


PORT_SENSORS: dict[str, NetvizSensorDescription] = {
    METRIC_SPEED: NetvizSensorDescription(
        key=METRIC_SPEED,
        translation_key="port_speed",
        native_unit_of_measurement="Mbit/s",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:speedometer",
        value_fn=lambda p: p.get("speed") if p.get("link") else 0,
    ),
    METRIC_RX_RATE: NetvizSensorDescription(
        key=METRIC_RX_RATE,
        translation_key="port_rx_rate",
        device_class=SensorDeviceClass.DATA_RATE,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda p: (
            round(p["rx_bps"] / 1_000_000, 3) if p.get("rx_bps") is not None else None
        ),
    ),
    METRIC_TX_RATE: NetvizSensorDescription(
        key=METRIC_TX_RATE,
        translation_key="port_tx_rate",
        device_class=SensorDeviceClass.DATA_RATE,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=lambda p: (
            round(p["tx_bps"] / 1_000_000, 3) if p.get("tx_bps") is not None else None
        ),
    ),
    METRIC_RX_TOTAL: NetvizSensorDescription(
        key=METRIC_RX_TOTAL,
        translation_key="port_rx_total",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.get("rx_bytes"),
    ),
    METRIC_TX_TOTAL: NetvizSensorDescription(
        key=METRIC_TX_TOTAL,
        translation_key="port_tx_total",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.get("tx_bytes"),
    ),
    METRIC_POE_POWER: NetvizSensorDescription(
        key=METRIC_POE_POWER,
        translation_key="port_poe_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda p: p.get("poe_power"),
    ),
    METRIC_POE_STATUS: NetvizSensorDescription(
        key=METRIC_POE_STATUS,
        translation_key="port_poe_status",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "disabled",
            "searching",
            "delivering",
            "fault",
            "test",
            "other_fault",
            "unknown",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.get("poe_status", "unknown"),
    ),
    METRIC_PVID: NetvizSensorDescription(
        key=METRIC_PVID,
        translation_key="port_pvid",
        icon="mdi:tag-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.get("pvid"),
    ),
    METRIC_ALIAS: NetvizSensorDescription(
        key=METRIC_ALIAS,
        translation_key="port_alias",
        icon="mdi:tag-text-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda p: p.get("alias") or None,
    ),
}

SYSTEM_SENSORS: tuple[NetvizSensorDescription, ...] = (
    NetvizSensorDescription(
        key="cpu",
        translation_key="cpu",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:cpu-32-bit",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.get("cpu"),
    ),
    NetvizSensorDescription(
        key="uptime",
        translation_key="uptime",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.get("uptime"),
    ),
    NetvizSensorDescription(
        key="poe_used",
        translation_key="poe_used",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.get("poe_used"),
    ),
    NetvizSensorDescription(
        key="poe_budget",
        translation_key="poe_budget",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.get("poe_budget"),
    ),
    NetvizSensorDescription(
        key="ports_up",
        translation_key="ports_up",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:lan-connect",
        value_fn=lambda s: s.get("ports_up"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NetvizConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    enabled = entry.options.get(CONF_ENTITIES, DEFAULT_METRICS)

    entities: list[SensorEntity] = [
        NetvizSystemSensor(coordinator, description) for description in SYSTEM_SENSORS
    ]
    entities.append(NetvizFaceplateSensor(coordinator))

    # Wireless only exists where a device reports any. Anything else returns an
    # empty aggregate and gets no entities rather than a row of zeroes.
    if wireless := coordinator.wireless:
        await _migrate_radio_unique_ids(hass, coordinator)
        _undo_our_own_disable(hass, coordinator)
        entities.append(
            NetvizSystemSensor(coordinator, WIRELESS_CLIENTS_SENSOR)
        )
        entities += [NetvizSsidSensor(coordinator, ssid) for ssid in wireless["ssids"]]
        entities += [
            NetvizRadioSensor(coordinator, ifindex, radio)
            for ifindex, radio in wireless["radios"].items()
        ]

    for port_def in coordinator.ports:
        for metric in enabled:
            description = PORT_SENSORS.get(metric)
            if description is None:
                continue
            if metric in POE_METRICS and not port_def.get("poe"):
                continue
            entities.append(NetvizPortSensor(coordinator, port_def, description))

    async_add_entities(entities)


WIRELESS_CLIENTS_SENSOR = NetvizSensorDescription(
    key="wireless_clients",
    translation_key="wireless_clients",
    state_class=SensorStateClass.MEASUREMENT,
    icon="mdi:wifi",
    value_fn=lambda s: s.get("wireless_clients"),
)


class NetvizSsidSensor(NetvizEntity, SensorEntity):
    """How many clients are on one SSID, across every managed access point."""

    _attr_translation_key = "ssid_clients"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:wifi"

    def __init__(self, coordinator: NetvizCoordinator, ssid: str) -> None:
        super().__init__(coordinator, f"wifi_ssid_{ssid}")
        self._ssid = ssid
        self._attr_translation_placeholders = {"ssid": ssid}

    @property
    def _bucket(self) -> dict:
        return self.coordinator.wireless.get("ssids", {}).get(self._ssid, {})

    @property
    def native_value(self):
        # An SSID that has gone quiet has no row at all, and zero is the honest
        # answer for it - unlike a radio that has genuinely disappeared.
        return self._bucket.get("clients", 0)

    @property
    def extra_state_attributes(self) -> dict:
        bucket = self._bucket
        return {
            "ssid": self._ssid,
            "signal_avg": bucket.get("signal_avg"),
            "signal_min": bucket.get("signal_min"),
            "signal_max": bucket.get("signal_max"),
        }


class NetvizRadioSensor(NetvizEntity, SensorEntity):
    """Clients on one radio of one access point, as the controller sees it."""

    _attr_translation_key = "radio_clients"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:access-point"

    def __init__(
        self, coordinator: NetvizCoordinator, ifindex: str, radio: dict
    ) -> None:
        # On by default, including the interfaces a controller provisions for the
        # access points it manages. Those were off at first, on the reasoning that
        # they are somebody else's radios - but a controller's wireless view is
        # the reason to point netviz at one at all, and having to enable
        # twenty-one entities by hand to get it is not a sensible default. It is
        # radios, not clients, so the count stays bounded by the estate.
        # Keyed by the radio's MAC address, not its interface name or ifIndex -
        # a CAPsMAN re-provision changes both. See assign_radio_keys.
        super().__init__(coordinator, radio["key"])
        self._key = radio["key"]
        self._ifindex = ifindex
        self._attr_translation_placeholders = {"radio": radio["name"]}

    @property
    def _bucket(self) -> dict:
        # Found by key, so a radio the controller re-provisioned under a new
        # ifIndex stays attached to this entity instead of going unavailable
        # until the next reload. The last known ifIndex is the cheap first try.
        radios = self.coordinator.wireless.get("radios", {})
        bucket = radios.get(self._ifindex)
        if bucket is not None and bucket.get("key") == self._key:
            return bucket
        for ifindex, bucket in radios.items():
            if bucket.get("key") == self._key:
                self._ifindex = ifindex
                return bucket
        return {}

    @property
    def native_value(self):
        # None where a controller manages the radio: its own tally counts the
        # local SSID nobody is using, and zero would be a false measurement.
        return self._bucket.get("clients")

    @property
    def extra_state_attributes(self) -> dict:
        bucket = self._bucket
        attrs = {
            # The card collects entities by `port` and `metric`, the same way it
            # does for sockets, so a radio has to speak that language too.
            "port": f"radio-{self._ifindex}",
            "metric": "radio",
            "interface": bucket.get("name"),
            "signal_avg": bucket.get("signal_avg"),
            "signal_min": bucket.get("signal_min"),
            "signal_max": bucket.get("signal_max"),
        }
        # Only a radio the device serves itself reports these
        for key in (
            "ssid",
            "noise_floor",
            "quality",
            "band",
            "frequency",
            # RouterOS states a channel as frequency/width/protocol(power); kept
            # whole, because the width and the protocol are worth having and are
            # not worth pretending to parse into separate claims.
            "channel",
            "up",
            "managed",
        ):
            if key in bucket:
                attrs[key] = bucket[key]
        return attrs


class NetvizPortSensor(NetvizPortEntity, SensorEntity):
    entity_description: NetvizSensorDescription

    def __init__(
        self,
        coordinator: NetvizCoordinator,
        port_def: dict,
        description: NetvizSensorDescription,
    ) -> None:
        super().__init__(coordinator, port_def, description.key)
        self.entity_description = description
        self._attr_translation_placeholders = {
            "port": str(port_def.get("label", port_def["id"]))
        }

    @property
    def native_value(self):
        return self.entity_description.value_fn(self.port)


class NetvizSystemSensor(NetvizEntity, SensorEntity):
    entity_description: NetvizSensorDescription

    def __init__(
        self, coordinator: NetvizCoordinator, description: NetvizSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self):
        return self.entity_description.value_fn(self.coordinator.system)

    @property
    def extra_state_attributes(self) -> dict | None:
        # The device total is the only honest wireless figure on a controller:
        # its own radios are provisioned and report nothing, while the clients
        # sit on interfaces that belong to other access points' faceplates. The
        # card looks entities up by port and metric, so it needs those here.
        if self.entity_description.key != "wireless_clients":
            return None
        return {"port": "system", "metric": "wireless_clients"}


class NetvizFaceplateSensor(NetvizEntity, SensorEntity):
    """Carries the faceplate geometry in its attributes, so the card needs to
    know nothing about files.

    The state itself is static, so the recorder stores it once rather than on
    every poll cycle.
    """

    _attr_translation_key = "faceplate"
    _attr_icon = "mdi:server-network"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True

    def __init__(self, coordinator: NetvizCoordinator) -> None:
        super().__init__(coordinator, "faceplate")
        geometry = None
        if is_template(coordinator.model):
            geometry = template_geometry(coordinator.model, coordinator.ports)
        elif coordinator.model.get("ports"):
            geometry = faceplate_geometry(coordinator.model)
        if geometry is not None:
            self._geometry = with_radios(geometry, coordinator.wireless.get("radios", {}))
        else:
            # No model file: lay the discovered ports out so the card has
            # something to draw. It is a drawing of a port list rather than of
            # a chassis, and it says so through the `generated` flag.
            self._geometry = with_radios(
                generated_geometry(
                    coordinator.ports, coordinator.config_entry.title
                ),
                coordinator.wireless.get("radios", {}),
            )

    @property
    def native_value(self) -> str:
        return str(self._geometry.get("model") or "unknown")

    @property
    def extra_state_attributes(self) -> dict:
        return self._geometry
