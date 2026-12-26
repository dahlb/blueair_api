"""Tests for the DeviceAws pending-write stale shadow echo guard."""

import asyncio
from unittest import mock

import pytest

from blueair_api.device_aws import DeviceAws
from blueair_api.errors import ServerError
from tests.test_device_aws import DeviceAwsTestBase, _aws_setters, _make_aws_device, query_dict


class _Clock:
    """Deterministic stand-in for ``time.monotonic``."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class PendingWriteGuardTest(DeviceAwsTestBase):
    """Stale MQTT shadow echoes after a successful DeviceAws write."""

    async def test_matching_echo_clears_pending_entry_immediately(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        await self.device.set_night_mode(True)

        assert self.device._pending_writes["nightmode"].expected is True

        self.device.apply_state_change({"nightmode": True})

        assert "nightmode" not in self.device._pending_writes
        assert self.device.night_mode is True

        # After confirmation, a later hardware change applies normally.
        self.device.apply_state_change({"nightmode": False})
        assert self.device.night_mode is False

    async def test_contradicting_echo_within_window_is_ignored(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        self.device.brightness = 10
        await self.device.set_night_mode(True)

        self.device.apply_state_change({"nightmode": False, "brightness": 40})

        assert self.device.night_mode is True
        assert self.device.brightness == 40
        assert "nightmode" in self.device._pending_writes

    async def test_expired_pending_entry_is_dropped_and_value_applies(self) -> None:
        clock = _Clock()
        with mock.patch("blueair_api.device_aws.monotonic", clock):
            await self.device.refresh()
            self.device.night_mode = False
            await self.device.set_night_mode(True)
            assert "nightmode" in self.device._pending_writes

            clock.now += 5.0
            self.device.apply_state_change({"nightmode": False})

        assert self.device._pending_writes == {}
        assert self.device.night_mode is False

    async def test_failed_set_device_info_does_not_record_pending_write(self) -> None:
        self.api.set_device_info.side_effect = ServerError("unavailable")
        self.device.night_mode = False

        with pytest.raises(ServerError):
            await self.device.set_night_mode(True)

        assert self.device._pending_writes == {}
        assert self.device.night_mode is False

    async def test_humidifier_fan_speed_compares_wire_values(self) -> None:
        query_dict(self.device_info_helper.info, "configuration.di")["hw"] = "hum2_l"
        await self.device.refresh()
        self.device.fan_speed = 1
        await self.device.set_fan_speed(2)

        assert self.device._pending_writes["fanspeed"].expected == 37
        assert self.device._pending_writes["fanspeed"].previous == 11
        assert self.device.fan_speed == 2

        # Stale wire value 11 must not remap the optimistic step back to 1.
        self.device.apply_state_change({"fanspeed": 11})
        assert self.device.fan_speed == 2
        assert "fanspeed" in self.device._pending_writes

        # Matching wire confirmation clears the entry and remaps 37 -> 2.
        self.device.apply_state_change({"fanspeed": 37})
        assert "fanspeed" not in self.device._pending_writes
        assert self.device.fan_speed == 2

    async def test_refresh_always_wins_over_active_pending_write(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        await self.device.set_night_mode(True)
        assert self.device.night_mode is True
        assert "nightmode" in self.device._pending_writes

        # Hardware never applied the command; REST still reports the old value.
        for state in self.device_info_helper.info["states"]:
            if state["n"] == "nightmode":
                state["vb"] = False
                break

        await self.device.refresh()

        assert self.device.night_mode is False
        assert self.device._pending_writes == {}

        # Subsequent MQTT updates apply immediately because refresh cleared
        # the pending write, so a failed command does not stay stuck.
        self.device.apply_state_change({"nightmode": True})
        assert self.device.night_mode is True

    async def test_direct_construction_initializes_pending_writes_slot(self) -> None:
        device = DeviceAws(
            self.api,
            name_api="fake-name-api",
            uuid="fake-uuid",
            name="fake-name",
            mac="fake-mac",
            type_name="fake-type-name",
        )
        assert "_pending_writes" in DeviceAws.__slots__
        assert device._pending_writes == {}
        with pytest.raises(AttributeError):
            device.not_a_declared_slot = True  # type: ignore[attr-defined]

    async def test_create_device_initializes_pending_writes(self) -> None:
        device = await DeviceAws.create_device(
            self.api,
            uuid="fake-uuid",
            name="fake-name-api",
            mac="fake-mac",
            type_name="fake-type-name",
            refresh=False,
        )
        assert device._pending_writes == {}

    async def test_apply_state_change_does_not_publish_when_all_fields_are_stale(
        self,
    ) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        callback = mock.Mock()
        self.device.register_callback(callback)
        await self.device.set_night_mode(True)
        callback.assert_called_once_with()
        callback.reset_mock()

        # apply_state_change never publishes; consumers publish after it.
        # A fully stale echo must leave attributes unchanged and must not
        # invent a publish from DeviceAws itself.
        self.device.apply_state_change({"nightmode": False})

        assert self.device.night_mode is True
        callback.assert_not_called()

    async def test_stale_echo_then_matching_confirmation(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        await self.device.set_night_mode(True)

        self.device.apply_state_change({"nightmode": False})
        assert self.device.night_mode is True

        self.device.apply_state_change({"nightmode": True})
        assert "nightmode" not in self.device._pending_writes
        assert self.device.night_mode is True

    async def test_snapped_fan_speed_applies_immediately(self) -> None:
        await self.device.refresh()
        self.device.fan_speed = 51
        await self.device.set_fan_speed(50)

        self.device.apply_state_change({"fanspeed": 37})

        assert self.device.fan_speed == 37
        assert "fanspeed" not in self.device._pending_writes

    async def test_snap_back_to_previous_speed_is_ignored_until_expiry(self) -> None:
        clock = _Clock()
        with mock.patch("blueair_api.device_aws.monotonic", clock):
            await self.device.refresh()
            self.device.fan_speed = 51
            await self.device.set_fan_speed(50)

            self.device.apply_state_change({"fanspeed": 51})
            assert self.device.fan_speed == 50
            assert self.device._pending_writes["fanspeed"].ignored == 51

            clock.now += 5.0
            self.device.apply_state_change({"fanspeed": 51})

        assert self.device.fan_speed == 51
        assert self.device._pending_writes == {}

    async def test_different_non_old_value_applies_inside_window(self) -> None:
        await self.device.refresh()
        self.device.fan_speed = 51
        await self.device.set_fan_speed(50)

        self.device.apply_state_change({"fanspeed": 64})

        assert self.device.fan_speed == 64
        assert "fanspeed" not in self.device._pending_writes

    async def test_double_toggle_does_not_flicker(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        await self.device.set_night_mode(True)
        await self.device.set_night_mode(False)

        assert self.device._pending_writes["nightmode"].replaced is True
        seen: list[bool | None] = [self.device.night_mode]

        for value in (False, True, False):
            self.device.apply_state_change({"nightmode": value})
            seen.append(self.device.night_mode)

        assert seen == [False, False, False, False]
        assert self.device.night_mode is False
        assert "nightmode" in self.device._pending_writes

    async def test_confirmation_before_set_device_info_returns_clears_guard(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False

        async def confirm_during_write(*_args: object, **_kwargs: object) -> bool:
            self.device.apply_state_change({"nightmode": True})
            return True

        self.api.set_device_info.side_effect = confirm_during_write
        await self.device.set_night_mode(True)

        assert "nightmode" not in self.device._pending_writes
        self.device.apply_state_change({"nightmode": False})
        assert self.device.night_mode is False

    async def test_failed_write_does_not_remove_newer_pending_entry(self) -> None:
        await self.device.refresh()
        self.device.night_mode = False
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        calls = {"n": 0}

        async def gated_write(*_args: object, **_kwargs: object) -> bool:
            calls["n"] += 1
            if calls["n"] == 1:
                first_started.set()
                await release_first.wait()
                raise ServerError("unavailable")
            return True

        self.api.set_device_info.side_effect = gated_write
        first = asyncio.create_task(self.device.set_night_mode(True))
        await first_started.wait()
        await self.device.set_night_mode(False)
        release_first.set()

        with pytest.raises(ServerError):
            await first

        pending = self.device._pending_writes["nightmode"]
        assert pending.expected is False
        assert pending.replaced is True
        assert self.device.night_mode is False

    async def test_stale_humsubmode_echo_is_ignored(self) -> None:
        await self.device.refresh()
        self.device.hum_sub_mode = 1
        await self.device.set_hum_sub_mode(2)

        assert self.device._pending_writes["humsubmode"].expected == 2
        assert self.device._pending_writes["humsubmode"].previous == 1

        self.device.apply_state_change({"humsubmode": 1})
        assert self.device.hum_sub_mode == 2
        assert "humsubmode" in self.device._pending_writes

        self.device.apply_state_change({"humsubmode": 2})
        assert self.device.hum_sub_mode == 2
        assert "humsubmode" not in self.device._pending_writes

    async def test_stale_fsp0_sensor_reading_is_ignored(self) -> None:
        await self.device.refresh()
        self.device.fan_speed_0 = 51
        await self.device.set_fan_speed_0(50)

        self.device.apply_sensor_data({"fsp0": 51.0, "pm2_5": 3.0})

        assert self.device.fan_speed_0 == 50
        assert self.device.pm2_5 == 3
        assert "fsp0" in self.device._pending_writes

        self.device.apply_sensor_data({"fsp0": 50.0})
        assert self.device.fan_speed_0 == 50
        assert "fsp0" not in self.device._pending_writes


@pytest.mark.parametrize("setter", _aws_setters())
async def test_successful_aws_setters_record_a_pending_write(setter: str) -> None:
    api = mock.AsyncMock()
    api.set_device_info.return_value = True
    device = _make_aws_device(api)

    await getattr(device, setter)(1)

    assert device._pending_writes
    api.set_device_info.assert_awaited_once()
    shadow_field = api.set_device_info.await_args.args[1]
    wire_value = api.set_device_info.await_args.args[3]
    assert device._pending_writes[shadow_field].expected == wire_value


@pytest.mark.parametrize("setter", _aws_setters())
async def test_failed_aws_setters_do_not_record_a_pending_write(setter: str) -> None:
    api = mock.AsyncMock()
    api.set_device_info.side_effect = ServerError("unavailable")
    device = _make_aws_device(api)

    with pytest.raises(ServerError):
        await getattr(device, setter)(1)

    assert device._pending_writes == {}


async def test_humidifier_setter_records_wire_fan_speed_not_scaled_step() -> None:
    api = mock.AsyncMock()
    device = _make_aws_device(api)
    device.hw = "hum2_l"
    device.fan_speed = 1

    await device.set_fan_speed(2)

    api.set_device_info.assert_awaited_once_with("fake-uuid", "fanspeed", "v", 37)
    assert device._pending_writes["fanspeed"].expected == 37
    assert device._pending_writes["fanspeed"].previous == 11
    assert device.fan_speed == 2


@pytest.mark.parametrize(("step", "wire"), [(1, 11), (3, 64)])
async def test_humidifier_setter_maps_remaining_wire_steps(step: int, wire: int) -> None:
    api = mock.AsyncMock()
    device = _make_aws_device(api)
    device.hw = "hum2_l"

    await device.set_fan_speed(step)

    api.set_device_info.assert_awaited_once_with("fake-uuid", "fanspeed", "v", wire)
    assert device._pending_writes["fanspeed"].expected == wire
    assert device.fan_speed == step


@pytest.mark.parametrize(("previous_step", "previous_wire"), [(2, 37), (3, 64)])
async def test_humidifier_previous_wire_value_uses_remaining_steps(
    previous_step: int, previous_wire: int
) -> None:
    api = mock.AsyncMock()
    device = _make_aws_device(api)
    device.hw = "hum2_l"
    device.fan_speed = previous_step

    await device.set_fan_speed(1)

    assert device._pending_writes["fanspeed"].previous == previous_wire
    assert device._pending_writes["fanspeed"].expected == 11


def test_pending_writes_are_independent_per_instance() -> None:
    api = mock.MagicMock()
    first = DeviceAws(api, uuid="u1", name_api="n1", mac="m1", type_name="t1")
    second = DeviceAws(api, uuid="u2", name_api="n2", mac="m2", type_name="t2")
    first._record_pending_write("nightmode", True)
    assert second._pending_writes == {}
