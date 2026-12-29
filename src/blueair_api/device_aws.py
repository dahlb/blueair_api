"""AWS-backed Blueair device model, shared by the HTTP and MQTT clients."""

from dataclasses import dataclass, field
from json import dumps
from logging import getLogger
from time import monotonic
from typing import Any, NamedTuple

from . import intermediate_representation_aws as ir
from .callbacks import CallbacksMixin
from .http_aws_blueair import HttpAwsBlueair
from .sku_map import model_name_from_sku

_LOGGER = getLogger(__name__)

type AttributeType[T] = T | None

# Mapping from MQTT sensor slug (as sent on d/<id>/s/5s topic) to DeviceAws
# attribute name.  Values arrive as floats from SenML and are cast to int.
MQTT_SENSOR_FIELD_MAP: dict[str, str] = {
    "pm1": "pm1",
    "pm2_5": "pm2_5",
    "pm10": "pm10",
    "tVOC": "total_voc",
    "voc": "voc",
    "t": "temperature",
    "h": "humidity",
    "fsp0": "fan_speed_0",
    "rssi": "rssi",
}

# Mapping from shadow state field (as sent on $aws/things/<id>/shadow/...)
# to DeviceAws attribute name.
SHADOW_FIELD_MAP: dict[str, str] = {
    "standby": "standby",
    "nightmode": "night_mode",
    "germshield": "germ_shield",
    "brightness": "brightness",
    "nlbrightness": "mood_brightness",
    "childlock": "child_lock",
    "wlevel": "water_level",
    "fanspeed": "fan_speed",
    "automode": "fan_auto_mode",
    "filterusage": "filter_usage_percentage",
    "ywrmusage": "water_refresher_usage_percentage",
    "wickusage": "wick_usage_percentage",
    "wickdrys": "wick_dry_mode",
    "autorh": "auto_regulated_humidity",
    "wshortage": "water_shortage",
    "hummode": "humidifier_mode",
    "mode": "combo_mode",
    "mainmode": "main_mode",
    "heattemp": "heat_temp",
    "heatsubmode": "heat_sub_mode",
    "heatfs": "heat_fan_speed",
    "coolsubmode": "cool_sub_mode",
    "coolfs": "cool_fan_speed",
    "apsubmode": "ap_sub_mode",
    "humsubmode": "hum_sub_mode",
    "fsp0": "fan_speed_0",
    "tu": "temperature_unit",
    # Mini Restful sunrise / timer fields.
    "nlstepless": "night_light_brightness",
    "timstate": "timer_state",
    "timl": "timer_level",
    "timts": "timer_start_timestamp",
    "timdur": "timer_duration",
    "hourformat": "hour_format",
    # Firmware versions. REST delivers these as dotted strings; the MQTT
    # shadow path delivers them as packed 32-bit ints (decoded on apply,
    # see _decode_firmware_version).
    "cfv": "firmware",
    "mfv": "mcu_firmware",
    "ofv": "overall_firmware",
}

# Shadow fields that carry a firmware version, needing int->str decoding.
_FIRMWARE_SHADOW_FIELDS = frozenset({"cfv", "mfv", "ofv"})

# Seconds to ignore a stale MQTT echo of the previous value after a write.
# AWS IoT can push the previous reported value a few milliseconds after a
# write, before hardware confirmation arrives about 0.6-1.6 s later.
_PENDING_WRITE_TTL_SECONDS = 5.0

# Sentinel for a pending write that has not ignored any value yet. A real
# ignored payload can itself be None, False, or 0.
_NO_IGNORED = object()


class _PendingWrite(NamedTuple):
    """In-flight shadow write used to filter stale MQTT echoes.

    Attributes:
        expected: Wire value sent by the latest write for this field.
        previous: Wire value from before the first still-active write.
        expiry: Monotonic timestamp after which the guard no longer applies.
        replaced: True when a later write replaced a still-active entry.
        ignored: Last value ignored by the guard, or ``_NO_IGNORED``.
        token: Unique id for the write that currently owns this entry.
    """

    expected: Any
    previous: Any
    expiry: float
    replaced: bool
    ignored: Any
    token: int


def _decode_firmware_version(value: Any) -> Any:
    """Normalize a firmware version delivered by either transport.

    The REST path (configuration.di.cfv/mfv/ofv) delivers a dotted string
    like "1.0.4". The MQTT shadow path delivers the same version packed
    into a 32-bit big-endian integer (e.g. 16777473 == 0x01000101 ->
    "1.0.1.1"), one byte per component, most significant first.

    Strings pass through unchanged; a 32-bit int is unpacked into a dotted
    string; any other value (or an out-of-range int) is returned unchanged
    so a version is never dropped.
    """
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0xFFFFFFFF:
        return ".".join(str(b) for b in value.to_bytes(4, "big"))
    return value


# Label map for the `apsubmode` shadow field on Signature-series air
# purifiers (Blueair Blue Signature SP4i and related models with
# type_name='blue40', hw='l_blue40'). These devices do NOT expose the
# legacy `automode` / `nightmode` shadow fields; all preset switching
# is performed via `apsubmode`.
#
# Filed as ha_blueair#348 by @Pazuzu6666 (sanitized SP4i debug log) and
# ha_blueair#261 by @madkatz01 / @disruptivepatternmaterial / @Pazuzu5688
# (multiple Signature owners; same observed mapping).
#
# Phase 3 of dahlb/ha_blueair#334 (tracked as ha_blueair#353) will
# consume this dict as the `value_labels` of a future
# FieldProfile("apsubmode") and add `apsubmode` to the FieldProfile
# deny-list so the schema-driven `select` does not duplicate the
# fan-platform preset list.
#
# IMPORTANT: `apsubmode` is a POLYVALENT shadow slug — the same wire
# field carries different value namespaces on different device
# families. This dict is INTENTIONALLY Signature-only.
#
#   * Signature (blue40, hw='l_blue40'): values 1/2/3/4 mean
#     manual_fan/auto/night/eco. The device has no other preset
#     mechanism — `apsubmode` is the sole control.
#
#   * T10i (cmb3in1): values 1/2 only, and only meaningful while
#     `mainmode==0` (HVAC FAN_ONLY). In HEAT mode `heatsubmode`
#     supersedes; in COOL mode `coolsubmode` supersedes. T10i is
#     surfaced via the HA climate platform, not the fan platform.
#
#   * pet_air_pro / 2-in-1 / older AWS purifiers: declare `apsubmode`
#     in their schema but `ha_blueair` does not consume it — preset
#     modes come from `automode` / `nightmode`. Value semantics TBD.
#
# The three families are kept disjoint by a capability gate in
# ha_blueair's BlueairAwsFan:
#   `ap_sub_mode != NotImplemented
#    AND fan_auto_mode == NotImplemented
#    AND night_mode == NotImplemented`
# Only Signature devices pass that gate, so only Signature devices
# consume AP_SUB_MODE_LABELS. T10i / pet_air_pro / 2-in-1 declare
# `automode` and so are excluded.
#
# Consumers MUST NOT treat AP_SUB_MODE_LABELS as a global decoder
# for `apsubmode`: T10i values 1/2 belong to its climate-mode namespace.
#
# SP4i firmware 1.1.0 uses 1 for manual mode in the Blueair app and
# reports apsubmode=1 on readback. Using 0 can leave the physical fan
# unchanged despite a successful API response; it also prevents the
# consumer from recognizing the reported manual preset.
AP_SUB_MODE_LABELS: dict[int, str] = {
    1: "manual_fan",
    2: "auto",
    3: "night",
    4: "eco",
}


@dataclass(slots=True)
class DeviceAws(CallbacksMixin):
    """A single Blueair device reachable through the AWS HTTP and MQTT clients."""

    @classmethod
    async def create_device(
        cls,
        api: HttpAwsBlueair,
        uuid: str,
        name: str,
        mac: str,
        type_name: str,
        refresh: bool = False,
    ) -> DeviceAws:
        """Build a ``DeviceAws``, optionally refreshing its state immediately."""
        _LOGGER.debug("UUID:%s", uuid)
        device_aws = DeviceAws(
            api=api,
            uuid=uuid,
            name_api=name,
            mac=mac,
            type_name=type_name,
        )
        if refresh:
            await device_aws.refresh()
        _LOGGER.debug("create_device blueair device_aws: %s", device_aws)
        return device_aws

    api: HttpAwsBlueair = field(repr=False)
    raw_info: dict[str, Any] = field(repr=False, init=False)
    raw_sensors: list[dict[str, Any]] | None = field(repr=False, init=False)

    # Identity from the registered-devices list; ``create_device`` always sets
    # these. Keyword-only so they can be required without reordering fields.
    uuid: str = field(kw_only=True)
    name_api: str = field(kw_only=True)
    mac: str = field(kw_only=True)
    type_name: str = field(kw_only=True)
    # Display name from the device's own configuration; set by ``refresh``.
    name: str | None = None

    # Attributes are defined below.
    # We mandate that unittests shall test all fields of AttributeType.
    sku: AttributeType[str] = None
    firmware: AttributeType[str] = None
    mcu_firmware: AttributeType[str] = None
    overall_firmware: AttributeType[str] = None
    serial_number: AttributeType[str] = None

    brightness: AttributeType[int] = None
    mood_brightness: AttributeType[int] = None
    child_lock: AttributeType[bool] = None
    fan_speed: AttributeType[int] = None
    fan_auto_mode: AttributeType[bool] = None
    standby: AttributeType[bool] = None
    night_mode: AttributeType[bool] = None
    germ_shield: AttributeType[bool] = None

    pm1: AttributeType[int] = None
    pm2_5: AttributeType[int] = None
    pm10: AttributeType[int] = None
    total_voc: AttributeType[int] = None
    voc: AttributeType[int] = None
    temperature: AttributeType[int] = None
    humidity: AttributeType[int] = None
    filter_usage_percentage: AttributeType[int] = None
    wifi_working: AttributeType[bool] = None

    sensor_data_timestamp: float | None = None

    wick_usage_percentage: AttributeType[int] = None
    water_refresher_usage_percentage: AttributeType[int] = None
    wick_dry_mode: AttributeType[bool] = None
    water_shortage: AttributeType[bool] = None
    water_level: AttributeType[int] = None
    auto_regulated_humidity: AttributeType[int] = None

    # Combo (2-in-1 purify + humidify) controls. Present on DeviceCombo2in1
    # devices (hw='s_cmb2in1', e.g. the DH3i). `humidifier_mode` is the
    # independent humidification on/off (shadow + writable `hummode`),
    # separate from `standby` (whole-device power) so the purifier can keep
    # running while humidification is toggled off. `combo_mode` is the
    # device's preset/mode selector (shadow + writable `mode`); per the
    # firmware's Mode enum: 1=fan/manual, 2=auto, 3=night, 4=eco, 5=skin.
    humidifier_mode: AttributeType[bool] = None
    combo_mode: AttributeType[int] = None

    main_mode: AttributeType[int] = None  # api value 0 purify only, 1 heat on, 2 cool on
    heat_sub_mode: AttributeType[int] = None  # api value 1 heat on, 2 heat on with fan auto
    heat_fan_speed: AttributeType[int] = None  # api value 11/37/64/91
    heat_temp: AttributeType[int] = None  # api value is celsius * 10
    cool_sub_mode: AttributeType[int] = None  # api value 1 cool on, 2 cool on with fan auto
    cool_fan_speed: AttributeType[int] = None  # api value 11/37/64/91
    ap_sub_mode: AttributeType[int] = None  # api value 1 manual speed, 2 auto fan speed
    hum_sub_mode: AttributeType[int] = None  # api value 1 fan, 2 auto, 3 night, 5 skin
    fan_speed_0: AttributeType[int] = None  # api value 11/37/64/91
    temperature_unit: AttributeType[int] = None  # api value of 1 is celsius
    hw: AttributeType[str] = None  # hardware identifier from configuration.di.hw

    # MQTT-only first-class sensor (signal strength, dBm).
    rssi: AttributeType[int] = None

    # Mini Restful sunrise / timer fields (also present on humidifiers
    # like H35i for the sleep timer).
    night_light_brightness: AttributeType[int] = None  # nlstepless, 0-100
    timer_state: AttributeType[int] = None  # timstate, 0=off 1=running
    timer_level: AttributeType[int] = None  # timl
    timer_start_timestamp: AttributeType[int] = None  # timts, unix epoch
    timer_duration: AttributeType[int] = None  # timdur, seconds
    hour_format: AttributeType[bool] = None  # hourformat, False=12h True=24h

    mqtt_sensor_slugs: list[str] = field(default_factory=list, repr=False, init=False)
    extra_sensors: dict[str, Any] = field(default_factory=dict, repr=False, init=False)
    # Raw shadow field -> pending write. Recorded before set_device_info()
    # so an echo that arrives while the HTTP call is in flight is covered.
    _pending_writes: dict[str, _PendingWrite] = field(default_factory=dict, repr=False, init=False)
    _pending_write_seq: int = field(default=0, repr=False, init=False)

    async def refresh(self) -> None:
        """Fetch the device's current info and sensor state from the API."""
        _LOGGER.debug("refreshing blueair device aws: %s", self)
        self.raw_info = await self.api.device_info(self.name_api, self.uuid)
        self.raw_sensors = await self.api.device_sensors(self.name_api, self.uuid)
        _LOGGER.debug(dumps(self.raw_info, indent=2))
        if self.raw_sensors is not None:
            _LOGGER.debug(dumps(self.raw_sensors, indent=2))

        def info_safe_get(path: str) -> Any:
            # directly reads for the schema. If the schema field is
            # undefined, it is NotImplemented, not merely unavailable.
            value = ir.query_json(self.raw_info, path)
            if value is None:
                return NotImplemented
            return value

        self.name = info_safe_get("configuration.di.name")
        self.firmware = info_safe_get("configuration.di.cfv")
        self.mcu_firmware = info_safe_get("configuration.di.mfv")
        self.overall_firmware = info_safe_get("configuration.di.ofv")
        self.serial_number = info_safe_get("configuration.di.ds")
        self.sku = info_safe_get("configuration.di.sku")
        self.hw = info_safe_get("configuration.di.hw")

        raw_ds = ir.query_json(self.raw_info, "configuration.ds")
        if not isinstance(raw_ds, dict):
            raise TypeError("expected configuration.ds to be a mapping")
        ds = ir.parse_json(ir.Sensor, raw_ds)

        raw_dc = ir.query_json(self.raw_info, "configuration.dc")
        if not isinstance(raw_dc, dict):
            raise TypeError("expected configuration.dc to be a mapping")
        dc = ir.parse_json(ir.Control, raw_dc)

        # Store the list of MQTT sensor slugs from the 5-second polling
        # topic.  Defensive against malformed schemas: rt5s missing,
        # rt5s.sn null, or wrong types all degrade to an empty list so
        # apply_sensor_data and is_implemented checks stay correct.
        rt5s_raw = raw_ds.get("rt5s") if isinstance(raw_ds, dict) else None
        sn = rt5s_raw.get("sn") if isinstance(rt5s_raw, dict) else None
        self.mqtt_sensor_slugs = [str(s) for s in sn] if isinstance(sn, list) else []
        # Log once per refresh so the expected MQTT slug set is visible
        # in user-supplied debug logs.
        _LOGGER.debug(
            "Device %s declares MQTT 5s sensor slugs: %s", self.uuid, self.mqtt_sensor_slugs
        )

        # Auto-populate dc from state keys the device reports but aren't
        # declared in the dc schema.  Some devices (e.g. H38i, H76i,
        # Mini Restful) have an incomplete dc yet still publish the
        # corresponding states.  This generic fixup replaces per-model
        # hard-coded patches and ensures future devices work without
        # code changes.
        for state in self.raw_info.get("states", []):
            key = state.get("n")
            if key and key not in dc and key != "online":
                dc[key] = ir.Control(extra_fields={}, n=key, v=NotImplemented)

        sensor_data = ir.SensorHistory(self.raw_sensors).to_latest()
        self.sensor_data_timestamp = sensor_data.timestamp or None

        def sensor_data_safe_get(key: str) -> Any:
            return sensor_data.values.get(key) if key in ds else NotImplemented

        self.pm1 = sensor_data_safe_get("pm1")
        self.pm2_5 = sensor_data_safe_get("pm2_5")
        self.pm10 = sensor_data_safe_get("pm10")
        self.total_voc = sensor_data_safe_get("tVOC")
        self.voc = sensor_data_safe_get("voc")
        self.temperature = sensor_data_safe_get("t")
        self.humidity = sensor_data_safe_get("h")
        self.fan_speed_0 = sensor_data_safe_get("fsp0")
        self.rssi = sensor_data_safe_get("rssi")

        states = ir.SensorPack(self.raw_info["states"]).to_latest_value()

        def states_safe_get(key: str) -> Any:
            return states.get(key) if key in dc else NotImplemented

        # "online" is not defined in the schema (dc).
        # The Blueair cloud API frequently reports online=False even when
        # the device is fully operational and reporting live sensor data
        # (see https://github.com/dahlb/ha_blueair/issues/287).
        #
        # We faithfully report the API value (defaulting to True when
        # absent), but consumers should NOT gate entity availability on
        # this field. It is informational only.
        online_state = states.get("online")
        self.wifi_working = True if online_state is None else bool(online_state)

        self.standby = states_safe_get("standby")
        self.night_mode = states_safe_get("nightmode")
        self.germ_shield = states_safe_get("germshield")
        self.brightness = states_safe_get("brightness")
        self.mood_brightness = self._public_mood_brightness(states_safe_get("nlbrightness"))
        self.child_lock = states_safe_get("childlock")
        self.water_level = states_safe_get("wlevel")
        self.fan_speed = states_safe_get("fanspeed")
        if self._is_humidifier:
            if self.fan_speed == 11:
                self.fan_speed = 1
            elif self.fan_speed == 37:
                self.fan_speed = 2
            elif self.fan_speed == 64:
                self.fan_speed = 3
        self.fan_auto_mode = states_safe_get("automode")
        self.filter_usage_percentage = states_safe_get("filterusage")
        self.water_refresher_usage_percentage = states_safe_get("ywrmusage")

        self.wick_usage_percentage = states_safe_get("wickusage")
        self.wick_dry_mode = states_safe_get("wickdrys")
        self.auto_regulated_humidity = states_safe_get("autorh")
        self.water_shortage = states_safe_get("wshortage")

        self.humidifier_mode = states_safe_get("hummode")
        self.combo_mode = states_safe_get("mode")

        self.main_mode = states_safe_get("mainmode")
        self.heat_temp = states_safe_get("heattemp")
        self.heat_sub_mode = states_safe_get("heatsubmode")
        self.heat_fan_speed = states_safe_get("heatfs")
        self.cool_sub_mode = states_safe_get("coolsubmode")
        self.cool_fan_speed = states_safe_get("coolfs")
        self.ap_sub_mode = states_safe_get("apsubmode")
        self.hum_sub_mode = states_safe_get("humsubmode")
        if states_safe_get("fsp0") is NotImplemented:
            self.fan_speed_0 = sensor_data_safe_get("fsp0")
        else:
            self.fan_speed_0 = states_safe_get("fsp0")
        self.temperature_unit = states_safe_get("tu")

        # Mini Restful sunrise / timer fields.
        self.night_light_brightness = states_safe_get("nlstepless")
        self.timer_state = states_safe_get("timstate")
        self.timer_level = states_safe_get("timl")
        self.timer_start_timestamp = states_safe_get("timts")
        self.timer_duration = states_safe_get("timdur")
        self.hour_format = states_safe_get("hourformat")

        # refresh() is the source of truth and always wins over an in-flight
        # write, including after a command that the hardware never applied.
        self._pending_writes.clear()
        self.publish_updates()
        _LOGGER.debug("refreshed blueair device aws: %s", self)

    def apply_sensor_data(self, sensors: dict[str, float]) -> None:
        """Apply MQTT sensor data to device attributes.

        Maps MQTT sensor slugs to DeviceAws attribute names using
        MQTT_SENSOR_FIELD_MAP. Unknown fields are stored in extra_sensors
        (logged once per slug at debug level so unmapped fields can be
        diagnosed from logs).

        Per-slug failures are caught and logged so a single bad value
        does not drop the rest of the batch.

        ``fsp0`` uses the same pending-write guard as shadow updates so a
        5-second sensor reading cannot revert ``set_fan_speed_0()``.
        """
        for slug, value in sensors.items():
            attr = MQTT_SENSOR_FIELD_MAP.get(slug)
            if attr is None:
                if slug not in self.extra_sensors:
                    _LOGGER.debug(
                        "MQTT sensor %r not in MQTT_SENSOR_FIELD_MAP; "
                        "storing in extra_sensors (value=%r)",
                        slug,
                        value,
                    )
                self.extra_sensors[slug] = value
                continue
            try:
                sensor_value = int(value)
                if slug == "fsp0" and self._ignore_stale_shadow_echo("fsp0", sensor_value):
                    continue
                setattr(self, attr, sensor_value)
            except TypeError, ValueError:
                _LOGGER.warning(
                    "MQTT sensor %r (-> %s) has unexpected value %r; skipping this update",
                    slug,
                    attr,
                    value,
                )
            except AttributeError:
                # slots=True: attr in map but not declared on dataclass.
                _LOGGER.error(
                    "MQTT_SENSOR_FIELD_MAP maps %r to %r but DeviceAws "
                    "has no such attribute; this is a library bug",
                    slug,
                    attr,
                )

    def apply_state_change(self, state: dict[str, Any]) -> None:
        """Apply MQTT shadow state update to device attributes.

        Maps shadow field names to DeviceAws attribute names using
        SHADOW_FIELD_MAP. Applies humidifier fan speed remapping.

        After a write, only a shadow value equal to the previous wire
        value is ignored. Any other value that differs from the write is
        applied immediately. An ignored value is kept and applied the next
        time that field is seen after the guard expires. ``refresh()``
        always wins and clears pending writes.

        Unmapped fields and per-field failures are logged so behavior
        can be diagnosed from logs alone.
        """
        ignored_fanspeed = False
        ignored_nlbrightness = False
        for shadow_field, value in state.items():
            attr = SHADOW_FIELD_MAP.get(shadow_field)
            if attr is None:
                _LOGGER.debug(
                    "Shadow field %r not in SHADOW_FIELD_MAP; ignoring (value=%r)",
                    shadow_field,
                    value,
                )
                continue
            if not hasattr(self, attr):
                # slots=True: attr in map but not declared on dataclass.
                _LOGGER.error(
                    "SHADOW_FIELD_MAP maps %r to %r but DeviceAws has "
                    "no such attribute; this is a library bug",
                    shadow_field,
                    attr,
                )
                continue
            if self._ignore_stale_shadow_echo(shadow_field, value):
                if shadow_field == "fanspeed":
                    ignored_fanspeed = True
                if shadow_field == "nlbrightness":
                    ignored_nlbrightness = True
                continue
            if shadow_field in _FIRMWARE_SHADOW_FIELDS:
                value = _decode_firmware_version(value)
            try:
                setattr(self, attr, value)
            except AttributeError:
                _LOGGER.error(
                    "Failed to set DeviceAws.%s = %r from shadow field %r",
                    attr,
                    value,
                    shadow_field,
                )

        # Apply humidifier fan speed remapping (same as refresh).
        # Only remap if the loop above actually set fan_speed to a known
        # raw value; guard against non-int payloads landing on the attr.
        # Skip remapping when the fanspeed echo was ignored as stale so the
        # optimistic scaled value is left alone.
        if "fanspeed" in state and not ignored_fanspeed and self._is_humidifier:
            if self.fan_speed == 11:
                self.fan_speed = 1
            elif self.fan_speed == 37:
                self.fan_speed = 2
            elif self.fan_speed == 64:
                self.fan_speed = 3

        # Report 3-step mood lights on the same 0-100 scale as other models
        # so level 1 (Warm) stays on for consumers.
        if "nlbrightness" in state and not ignored_nlbrightness:
            self.mood_brightness = self._public_mood_brightness(self.mood_brightness)

    def _previous_wire_value(self, shadow_field: str) -> Any:
        """Return the last applied wire value for a writable shadow field.

        Humidifier ``fanspeed`` is stored as a 1/2/3 step, so this converts
        that step back to the 11/37/64 wire value used by the guard.

        Args:
            shadow_field: Raw shadow field name, e.g. ``"fanspeed"``.

        Returns:
            Any: The current wire value for ``shadow_field``.
        """
        attr = SHADOW_FIELD_MAP[shadow_field]
        value = getattr(self, attr)
        if shadow_field == "fanspeed" and self._is_humidifier:
            if value == 1:
                return 11
            if value == 2:
                return 37
            if value == 3:
                return 64
        if shadow_field == "nlbrightness":
            return self._wire_mood_brightness(value)
        return value

    def _apply_pending_value(self, shadow_field: str, wire_value: Any) -> None:
        """Write a stored pending-guard value onto the matching attribute.

        Args:
            shadow_field: Raw shadow field name.
            wire_value: Wire value to store on the device attribute.
        """
        attr = SHADOW_FIELD_MAP[shadow_field]
        if shadow_field == "nlbrightness":
            wire_value = self._public_mood_brightness(wire_value)
        setattr(self, attr, wire_value)

    def _ignore_stale_shadow_echo(self, shadow_field: str, wire_value: Any) -> bool:
        """Return True when a shadow or sensor value is a stale echo.

        Only the previous wire value is ignored, unless a later write
        replaced a still-active entry. In that replaced state every
        non-matching value is ignored until expiry, and a match is applied
        without clearing the entry. When an expired entry is seen, any
        stored ignored value is applied first, then the incoming value is
        allowed through. The library does not schedule timers, so expiry
        is handled the next time the field is updated.

        Args:
            shadow_field: Raw shadow field name, e.g. ``"nightmode"``.
            wire_value: Value as delivered on the wire, before remapping.

        Returns:
            bool: True when the value should be ignored for this field.
        """
        pending = self._pending_writes.get(shadow_field)
        if pending is None:
            return False
        if monotonic() >= pending.expiry:
            if pending.ignored is not _NO_IGNORED:
                self._apply_pending_value(shadow_field, pending.ignored)
            del self._pending_writes[shadow_field]
            return False
        if wire_value == pending.expected:
            if not pending.replaced:
                del self._pending_writes[shadow_field]
            return False
        if pending.replaced or wire_value == pending.previous:
            self._pending_writes[shadow_field] = pending._replace(ignored=wire_value)
            _LOGGER.debug(
                "Ignoring stale shadow echo for %r (got %r, previous %r, expected %r)",
                shadow_field,
                wire_value,
                pending.previous,
                pending.expected,
            )
            return True
        del self._pending_writes[shadow_field]
        return False

    def _record_pending_write(self, shadow_field: str, wire_value: Any) -> int:
        """Remember a write so stale shadow echoes can be ignored.

        If a still-active entry already exists for the field, the original
        ``previous`` value is kept and ``replaced`` is set.

        Args:
            shadow_field: Raw shadow field name that was written.
            wire_value: Value sent on the wire, not a remapped local step.

        Returns:
            int: Token that identifies this write.
        """
        self._pending_write_seq += 1
        token = self._pending_write_seq
        previous = self._previous_wire_value(shadow_field)
        replaced = False
        existing = self._pending_writes.get(shadow_field)
        if existing is not None and monotonic() < existing.expiry:
            previous = existing.previous
            replaced = True
        self._pending_writes[shadow_field] = _PendingWrite(
            expected=wire_value,
            previous=previous,
            expiry=monotonic() + _PENDING_WRITE_TTL_SECONDS,
            replaced=replaced,
            ignored=_NO_IGNORED,
            token=token,
        )
        return token

    def _discard_pending_write(self, shadow_field: str, token: int) -> None:
        """Remove a pending write only when ``token`` still owns the entry.

        Args:
            shadow_field: Raw shadow field name.
            token: Token returned when this write was recorded.
        """
        pending = self._pending_writes.get(shadow_field)
        if pending is not None and pending.token == token:
            del self._pending_writes[shadow_field]

    async def _write_shadow_field(self, shadow_field: str, verb: str, wire_value: Any) -> None:
        """Write one shadow field and record the pending wire value first.

        The pending entry is stored before ``set_device_info()`` so an echo
        that arrives while the HTTP call is in flight is covered. If the
        call fails, the entry is removed only when this write still owns it.

        Args:
            shadow_field: Raw shadow field name to write.
            verb: SenML value key, ``"v"`` or ``"vb"``.
            wire_value: Value to send on the wire.
        """
        token = self._record_pending_write(shadow_field, wire_value)
        try:
            await self.api.set_device_info(self.uuid, shadow_field, verb, wire_value)
        except BaseException:
            self._discard_pending_write(shadow_field, token)
            raise

    async def set_brightness(self, value: int) -> None:
        """Set the LED brightness and push the change to the API."""
        await self._write_shadow_field("brightness", "v", value)
        self.brightness = value
        self.publish_updates()

    async def set_mood_brightness(self, value: int) -> None:
        """Set the mood-light brightness and push the change to the API.

        ``value`` is on the public 0-100 scale. Three-step hardware receives
        the matching wire step 0-3.

        Args:
            value: Requested mood-light brightness, 0-100.
        """
        wire_value = self._wire_mood_brightness(value)
        await self._write_shadow_field("nlbrightness", "v", wire_value)
        self.mood_brightness = self._public_mood_brightness(wire_value)
        self.publish_updates()

    @property
    def _is_humidifier(self) -> bool:
        """True for humidifier-class devices that use 3-speed fan mapping."""
        hw = self.hw if isinstance(self.hw, str) else ""
        return hw.startswith("hum")

    @property
    def mood_brightness_max(self) -> int:
        """Max mood-light brightness the hardware supports.

        The H76i (hw='hum2_l') and 2-in-1 Pro (hw starting with
        'cmb2in1_ii') have a 3-step mood light; all other models use a
        0-100 percentage scale. ``mood_brightness`` itself is always
        reported on a 0-100 scale.
        """
        hw = self.hw if isinstance(self.hw, str) else ""
        if hw == "hum2_l" or hw.startswith("cmb2in1_ii"):
            return 3
        return 100

    def _public_mood_brightness(self, value: Any) -> Any:
        """Return ``mood_brightness`` on the public 0-100 scale.

        Three-step hardware reports 0-3. Map those steps to 0/33/67/100 so
        Warm (level 1) stays a non-zero reading. Other models already use
        0-100 and pass through unchanged. ``None`` and ``NotImplemented``
        pass through.

        Args:
            value: Wire or stored mood-light value.

        Returns:
            Any: Public 0-100 brightness, or the original sentinel.
        """
        if value is None or value is NotImplemented:
            return value
        if self.mood_brightness_max != 3:
            return value
        try:
            step = int(value)
        except TypeError, ValueError:
            return value
        if step <= 0:
            return 0
        if step <= 3:
            return {1: 33, 2: 67, 3: 100}[step]
        # Already converted to the public percent scale.
        return min(step, 100)

    def _wire_mood_brightness(self, value: Any) -> Any:
        """Return the mood-light value to send on the wire.

        Three-step hardware accepts 0-3. Convert a public 0-100 value to
        the nearest step, keeping any non-zero request on. Other models
        already use 0-100 and pass through unchanged.

        Args:
            value: Public mood-light brightness.

        Returns:
            Any: Wire value for ``nlbrightness``.
        """
        if value is None or value is NotImplemented:
            return value
        if self.mood_brightness_max != 3:
            return value
        try:
            brightness = int(value)
        except TypeError, ValueError:
            return value
        if brightness <= 0:
            return 0
        if brightness <= 3:
            # A 1-3% request is still on; use the lowest hardware step.
            return 1
        return min(3, max(1, round(brightness / 100 * 3)))

    @property
    def fan_speed_count(self) -> int:
        """Number of discrete fan speeds the device's manual control supports."""
        hw = self.hw if isinstance(self.hw, str) else ""
        if self._is_humidifier:
            return 3
        # The 2-in-1 Purify + Humidify combos belong to the same 4-gear
        # fan-speed family as the nb_/high purifiers: manual speed runs on
        # a 0-91 scale (gears 0, 11, 37, 64, 91; the device snaps a written
        # value to its nearest gear). Capping at 91 lets the top gear map
        # to 100% in the UI instead of being scaled against 100.
        #   - s_cmb2in1  : DH3i (field-confirmed from a live fan trace)
        #   - cmb2in1_ii : 2-in-1 Pro (same fan capability class as the DH3i)
        if hw.startswith(("nb_", "high", "s_cmb2in1", "cmb2in1_ii")) or hw == "l_blue40":
            return 91
        if hw.startswith("cmb3in1"):
            return 4
        return 100

    async def set_fan_speed(self, value: int) -> None:
        """Set the fan speed, remapping for humidifiers, and push the change."""
        wire_value = value
        if self._is_humidifier:
            if value == 1:
                wire_value = 11
            elif value == 2:
                wire_value = 37
            elif value == 3:
                wire_value = 64
        await self._write_shadow_field("fanspeed", "v", wire_value)
        self.fan_speed = value
        self.publish_updates()

    async def set_standby(self, value: bool) -> None:
        """Set standby (whole-device power) and push the change to the API."""
        await self._write_shadow_field("standby", "vb", value)
        self.standby = value
        self.publish_updates()

    async def set_fan_auto_mode(self, fan_auto_mode: bool) -> None:
        """Enable or disable fan auto mode and push the change to the API."""
        await self._write_shadow_field("automode", "vb", fan_auto_mode)
        self.fan_auto_mode = fan_auto_mode
        self.publish_updates()

    async def set_auto_regulated_humidity(self, value: int) -> None:
        """Set the auto-regulated humidity target and push the change to the API."""
        await self._write_shadow_field("autorh", "v", value)
        self.auto_regulated_humidity = value
        self.publish_updates()

    async def set_humidifier_mode(self, value: bool) -> None:
        """Enable or disable humidification and push the change to the API."""
        await self._write_shadow_field("hummode", "vb", value)
        self.humidifier_mode = value
        self.publish_updates()

    async def set_combo_mode(self, value: int) -> None:
        """Set the combo device's preset/mode and push the change to the API."""
        await self._write_shadow_field("mode", "v", value)
        self.combo_mode = value
        self.publish_updates()

    async def set_child_lock(self, child_lock: bool) -> None:
        """Enable or disable the child lock and push the change to the API."""
        await self._write_shadow_field("childlock", "vb", child_lock)
        self.child_lock = child_lock
        self.publish_updates()

    async def set_night_mode(self, night_mode: bool) -> None:
        """Enable or disable night mode and push the change to the API."""
        await self._write_shadow_field("nightmode", "vb", night_mode)
        self.night_mode = night_mode
        self.publish_updates()

    async def set_wick_dry_mode(self, value: bool) -> None:
        """Enable or disable wick dry mode and push the change to the API."""
        await self._write_shadow_field("wickdrys", "vb", value)
        self.wick_dry_mode = value
        self.publish_updates()

    async def set_germ_shield(self, value: bool) -> None:
        """Enable or disable germ shield and push the change to the API."""
        await self._write_shadow_field("germshield", "vb", value)
        self.germ_shield = value
        self.publish_updates()

    async def set_main_mode(self, value: int) -> None:
        """Set the main mode (purify/heat/cool) and push the change to the API."""
        await self._write_shadow_field("mainmode", "v", value)
        self.main_mode = value
        self.publish_updates()

    async def set_heat_temp(self, value: int) -> None:
        """Set the heat target temperature and push the change to the API."""
        await self._write_shadow_field("heattemp", "v", value)
        self.heat_temp = value
        self.publish_updates()

    async def set_heat_sub_mode(self, value: int) -> None:
        """Set the heat sub-mode and push the change to the API."""
        await self._write_shadow_field("heatsubmode", "v", value)
        self.heat_sub_mode = value
        self.publish_updates()

    async def set_heat_fan_speed(self, value: int) -> None:
        """Set the heat fan speed and push the change to the API."""
        await self._write_shadow_field("heatfs", "v", value)
        self.heat_fan_speed = value
        self.publish_updates()

    async def set_cool_sub_mode(self, value: int) -> None:
        """Set the cool sub-mode and push the change to the API."""
        await self._write_shadow_field("coolsubmode", "v", value)
        self.cool_sub_mode = value
        self.publish_updates()

    async def set_cool_fan_speed(self, value: int) -> None:
        """Set the cool fan speed and push the change to the API."""
        await self._write_shadow_field("coolfs", "v", value)
        self.cool_fan_speed = value
        self.publish_updates()

    async def set_ap_sub_mode(self, value: int) -> None:
        """Set the Signature-series preset mode and push the change to the API."""
        await self._write_shadow_field("apsubmode", "v", value)
        self.ap_sub_mode = value
        self.publish_updates()

    async def set_hum_sub_mode(self, value: int) -> None:
        """Set the humidifier sub-mode and push the change to the API."""
        await self._write_shadow_field("humsubmode", "v", value)
        self.hum_sub_mode = value
        self.publish_updates()

    async def set_fan_speed_0(self, value: int) -> None:
        """Set the raw gear-scale fan speed and push the change to the API."""
        await self._write_shadow_field("fsp0", "v", value)
        self.fan_speed_0 = value
        self.publish_updates()

    async def set_night_light_brightness(self, value: int) -> None:
        """Set the sunrise / night light stepless brightness (0-100)."""
        await self._write_shadow_field("nlstepless", "v", value)
        self.night_light_brightness = value
        self.publish_updates()

    async def set_timer_duration(self, value: int) -> None:
        """Set the sleep / off timer duration in seconds."""
        await self._write_shadow_field("timdur", "v", value)
        self.timer_duration = value
        self.publish_updates()

    async def set_hour_format(self, value: bool) -> None:
        """Set the clock display: False = 12-hour, True = 24-hour."""
        await self._write_shadow_field("hourformat", "vb", value)
        self.hour_format = value
        self.publish_updates()

    @property
    def model_name(self) -> str:
        """Human-readable product name derived from SKU lookup."""
        return model_name_from_sku(self.sku)
