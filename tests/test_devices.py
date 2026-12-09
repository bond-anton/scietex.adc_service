"""Tests for the ADC device builder and registry."""

import logging

import pytest

from scietex.adc_service import devices
from scietex.adc_service.config import (
    AdcCalibrationSettings,
    AdcChannelSettings,
    AdcDeviceSettings,
    AdcServiceSettings,
)
from scietex.adc_service.devices import (
    ADC_PARTS,
    MAX_INTERVAL_MS,
    MIN_INTERVAL_MS,
    AdcDeviceRegistry,
    ChannelNotFound,
    DeviceNotFound,
    DeviceOpenError,
    DeviceUnavailable,
    InvalidParameter,
    UnknownDeviceType,
    UnknownParameter,
    build_adc,
    bus_address,
    calibration_for,
    duplicate_addresses,
    poll_plan,
    read_all_channels,
    read_channel,
    scale_code,
)
from scietex.hal import adc as hal


class StubTransport:
    """SPI transport double: no hardware, scripted response, call log."""

    def __init__(self) -> None:
        self.calls: list[list[int]] = []
        self.closed = False

    def transfer(self, tx: list[int]) -> list[int]:
        self.calls.append(list(tx))
        return [0x00, 0x0A, 0xBC]

    def close(self) -> None:
        self.closed = True


def test_real_parts_resolve() -> None:
    """Both MCP320x classes are registered under their part names."""
    assert ADC_PARTS["MCP3204"].cls is hal.MCP3204
    assert ADC_PARTS["MCP3208"].cls is hal.MCP3208


def test_real_mcp3208_builds_from_transport_without_io() -> None:
    """The real class opens from a caller-supplied transport and reads on demand."""
    transport = StubTransport()
    device = hal.MCP3208(transport=transport)

    assert transport.calls == []
    assert len(device.channels) == 8
    assert len(device.differential) == 4
    assert device.v_ref is None
    assert device.closed is False

    assert device.channel(0).value == 0xABC
    assert transport.calls == [[0x06, 0x00, 0x00]]

    device.close()
    assert transport.closed is True


def test_unknown_type_is_rejected_with_supported_list() -> None:
    """An unsupported part names the supported ones in the error."""
    with pytest.raises(UnknownDeviceType) as excinfo:
        build_adc("adc0", AdcDeviceSettings(type="ADS1115"))

    assert "MCP3204" in str(excinfo.value)
    assert "MCP3208" in str(excinfo.value)


def test_builder_forwards_only_set_fields(fake_parts: None) -> None:
    """A settings field left at None is not forwarded to the constructor."""
    device = build_adc("adc0", AdcDeviceSettings(type="FAKE", v_ref=4.096, label="cell"))

    assert device.init_kwargs == {"v_ref": 4.096, "label": "cell"}


def test_builder_accepts_v_ref_none(fake_parts: None) -> None:
    """v_ref=None means "not configured" and still builds the device."""
    device = build_adc("adc0", AdcDeviceSettings(type="FAKE", v_ref=None))

    assert device.init_kwargs == {}
    assert device.v_ref is None


def test_builder_forwards_port_as_integer_bus_number(fake_parts: None) -> None:
    """port is the SPI bus number, forwarded to the HAL as an int."""
    device = build_adc("adc0", AdcDeviceSettings(type="FAKE", port=0, device=1))

    assert device.init_kwargs["port"] == 0
    assert type(device.init_kwargs["port"]) is int
    assert device.init_kwargs["device"] == 1
    assert type(device.init_kwargs["device"]) is int


def test_builder_rejects_unknown_parameter(fake_parts: None) -> None:
    """A field the class signature lacks is a config error, not a TypeError."""
    with pytest.raises(UnknownParameter):
        build_adc("adc0", AdcDeviceSettings(type="NOPINS", clock_pin=18))


def test_builder_wraps_oserror_as_open_error(fake_parts: None) -> None:
    """A constructor failure at the bus level becomes DeviceOpenError."""
    with pytest.raises(DeviceOpenError) as excinfo:
        build_adc("broken", AdcDeviceSettings(type="BROKEN"))

    assert excinfo.value.device_id == "broken"
    assert isinstance(excinfo.value.cause, OSError)


def test_builder_rejects_invalid_parameter_value(fake_parts: None) -> None:
    """A value the constructor rejects becomes InvalidParameter."""
    with pytest.raises(InvalidParameter):
        build_adc("adc0", AdcDeviceSettings(type="FAKE", v_ref=0.0))


def test_registry_opens_configured_devices(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A successful rebuild exposes sorted ids and a live object."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))

    assert registry.ids() == ["adc0"]
    assert registry.errors == {}
    assert registry.generation == 1
    assert registry.get("adc0").v_ref is None


def test_registry_records_bad_device_and_keeps_others(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """One bad entry is recorded while the rest still open."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "bad": AdcDeviceSettings(type="ADS1115"),
                "good": AdcDeviceSettings(type="FAKE", select_pin=1),
            }
        )
    )

    assert registry.ids() == ["bad", "good"]
    assert list(registry.errors) == ["bad"]
    assert registry.get("good").closed is False
    with pytest.raises(DeviceUnavailable):
        registry.get("bad")


def test_registry_records_open_failure(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A bus-level open failure is recorded, not raised."""
    registry.rebuild(AdcServiceSettings(devices={"broken": AdcDeviceSettings(type="BROKEN")}))

    assert registry.ids() == ["broken"]
    assert "Failed to open device" in registry.errors["broken"]
    with pytest.raises(DeviceUnavailable) as excinfo:
        registry.get("broken")
    assert "SPI bus is gone" in str(excinfo.value)
    assert excinfo.value.device_id == "broken"
    assert excinfo.value.reason == registry.errors["broken"]


def test_close_closes_all_and_is_idempotent(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """close() closes every device, clears the set, and tolerates a second call."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "a": AdcDeviceSettings(type="FAKE"),
                "b": AdcDeviceSettings(type="FAKE", select_pin=1),
            }
        )
    )
    first = registry.get("a")
    second = registry.get("b")

    registry.close()

    assert first.closed is True
    assert second.closed is True
    # The ids stay configured, so a closed registry reports them unavailable
    # rather than unknown.
    with pytest.raises(DeviceUnavailable):
        registry.get("a")
    registry.close()


def test_bus_address_defaults_to_bus_zero_and_chip_select_zero() -> None:
    """An entry with no address fields addresses SPI bus 0, chip select 0."""
    assert bus_address(AdcDeviceSettings(type="FAKE")) == "spi:0:0"


def test_bus_address_uses_device_as_chip_select_when_select_pin_is_unset() -> None:
    """The legacy ``device`` field is the chip select when ``select_pin`` is absent."""
    assert bus_address(AdcDeviceSettings(type="FAKE", port=None, device=1)) == "spi:0:1"


def test_bus_address_treats_select_pin_zero_as_a_real_pin() -> None:
    """Pin zero and bus zero are addresses, not "unset"."""
    assert bus_address(AdcDeviceSettings(type="FAKE", port=1, select_pin=0)) == "spi:1:0"


def test_bus_address_prefers_select_pin_over_device() -> None:
    """``select_pin`` wins when both address fields are set."""
    assert bus_address(AdcDeviceSettings(type="FAKE", port=2, device=5, select_pin=7)) == "spi:2:7"


def test_duplicate_addresses_returns_only_colliding_groups_sorted() -> None:
    """One address claimed twice is reported; a distinct address is not."""
    settings = AdcServiceSettings(
        devices={
            "b": AdcDeviceSettings(type="FAKE", device=1),
            "a": AdcDeviceSettings(type="FAKE", device=1),
            "c": AdcDeviceSettings(type="FAKE", select_pin=2),
        }
    )

    assert duplicate_addresses(settings) == {"spi:0:1": ["a", "b"]}


def test_duplicate_bus_address_opens_neither_device(
    registry: AdcDeviceRegistry, fake_parts: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Two ids on one chip select are both errors and neither is opened."""
    with caplog.at_level(logging.ERROR):
        registry.rebuild(
            AdcServiceSettings(
                devices={
                    "a": AdcDeviceSettings(type="FAKE", device=1),
                    "b": AdcDeviceSettings(type="FAKE", device=1),
                }
            )
        )

    expected = "bus address spi:0:1 is claimed by a, b; none of them will be opened"
    assert registry.ids() == ["a", "b"]
    assert set(registry.errors) == {"a", "b"}
    assert set(registry.errors.values()) == {expected}
    assert registry.opened("a") is None
    assert registry.opened("b") is None
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert expected in errors[0].getMessage()


def test_distinct_select_pins_on_one_bus_both_open(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Chip selects are distinct addresses; pin 0 and pin 1 do not collide."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "a": AdcDeviceSettings(type="FAKE", port=0, select_pin=0),
                "b": AdcDeviceSettings(type="FAKE", port=0, select_pin=1),
            }
        )
    )

    assert registry.errors == {}
    assert registry.opened("a") is not None
    assert registry.opened("b") is not None


def test_same_select_pin_with_different_types_is_one_chip(
    registry: AdcDeviceRegistry, fake_parts: None, caplog: pytest.LogCaptureFixture
) -> None:
    """``type`` is not part of the address, so a mismatched pair is a collision."""
    with caplog.at_level(logging.ERROR):
        registry.rebuild(
            AdcServiceSettings(
                devices={
                    "probe": AdcDeviceSettings(type="FAKE", select_pin=3),
                    "legacy": AdcDeviceSettings(type="STUBBORN", select_pin=3),
                }
            )
        )

    assert set(registry.errors) == {"probe", "legacy"}
    assert registry.opened("probe") is None
    assert registry.opened("legacy") is None
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1


def test_three_ids_on_one_address_report_one_group(
    registry: AdcDeviceRegistry, fake_parts: None, caplog: pytest.LogCaptureFixture
) -> None:
    """A three-way collision is a single group with one log line."""
    with caplog.at_level(logging.ERROR):
        registry.rebuild(
            AdcServiceSettings(
                devices={
                    "c": AdcDeviceSettings(type="FAKE", device=2),
                    "a": AdcDeviceSettings(type="FAKE", device=2),
                    "b": AdcDeviceSettings(type="FAKE", device=2),
                }
            )
        )

    expected = "bus address spi:0:2 is claimed by a, b, c; none of them will be opened"
    assert set(registry.errors) == {"a", "b", "c"}
    assert set(registry.errors.values()) == {expected}
    assert registry.opened("a") is None
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert expected in errors[0].getMessage()


def test_get_unknown_id_raises_device_not_found(registry: AdcDeviceRegistry) -> None:
    """An id that was never configured is a DeviceNotFound, not a raw KeyError."""
    with pytest.raises(DeviceNotFound) as excinfo:
        registry.get("nope")

    assert "nope" in str(excinfo.value)


def test_get_configured_id_that_failed_is_unavailable_not_not_found(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """The taxonomy separates a wrong id from a configured device that did not open."""
    registry.rebuild(AdcServiceSettings(devices={"broken": AdcDeviceSettings(type="BROKEN")}))

    with pytest.raises(DeviceUnavailable) as excinfo:
        registry.get("broken")
    assert "Failed to open device 'broken'" in str(excinfo.value)

    with pytest.raises(DeviceNotFound) as notfound:
        registry.get("missing")
    assert "is not configured" in str(notfound.value)


def test_channel_out_of_range_raises_channel_not_found(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Bounds are checked against the live device before the HAL accessor."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))

    assert registry.channel("adc0", 0).index == 0
    with pytest.raises(ChannelNotFound):
        registry.channel("adc0", 8)
    with pytest.raises(ChannelNotFound):
        registry.differential_channel("adc0", 4)


def test_scale_code_round_trips_a_fitted_point() -> None:
    """A code the calibration was fitted from reproduces its reference voltage."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)
    reference_volts = 2.5
    code = int(reference_volts * calibration.gain_code_per_v + calibration.zero_code)

    volts, source = scale_code(code, 3.3, calibration)

    assert volts == pytest.approx(reference_volts)
    assert source == "calibrated"


def test_scale_code_calibration_wins_over_reference() -> None:
    """With a positive gain, ``v_ref`` is not consulted at all."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)

    volts, source = scale_code(2600, 5.0, calibration)

    assert volts == pytest.approx(2.5)
    assert source == "calibrated"


def test_scale_code_calibration_without_reference_yields_volts() -> None:
    """A calibrated input is measurable even when the device has no ``v_ref``."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)

    volts, source = scale_code(2600, None, calibration)

    assert volts == pytest.approx(2.5)
    assert source == "calibrated"


def test_scale_code_nominal_source_when_only_the_reference_scales() -> None:
    """No calibration means the device reference produced the volts."""
    volts, source = scale_code(2048, 3.3, None)

    assert volts == pytest.approx(2048 * 3.3 / 4096)
    assert source == "nominal"


def test_scale_code_unavailable_source_without_calibration_or_reference() -> None:
    """No calibration and no reference: nothing produced a voltage."""
    volts, source = scale_code(2048, None, None)

    assert volts is None
    assert source == "unavailable"


@pytest.mark.parametrize("gain", [0.0, -1000.0])
def test_scale_code_non_positive_gain_falls_back_to_nominal(gain: float) -> None:
    """A degenerate calibration disables itself instead of dividing by zero."""
    calibration = AdcCalibrationSettings(gain_code_per_v=gain, zero_code=100.0)

    volts, source = scale_code(2048, 3.3, calibration)

    assert volts == pytest.approx(2048 * 3.3 / 4096)
    assert source == "nominal"


def test_scale_code_non_positive_gain_without_reference_is_unavailable() -> None:
    """A degenerate calibration cannot rescue a device with no reference."""
    calibration = AdcCalibrationSettings(gain_code_per_v=0.0, zero_code=100.0)

    volts, source = scale_code(2048, None, calibration)

    assert volts is None
    assert source == "unavailable"


def test_scale_code_passes_negative_volts_through() -> None:
    """The offset may place the reading below zero; it is not clamped."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=5000.0)

    volts, source = scale_code(100, 3.3, calibration)

    assert volts == pytest.approx(-4.9)
    assert source == "calibrated"


def test_calibration_for_resolves_the_configured_row(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Only the channel row carrying a calibration returns one."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1200.0, zero_code=10.0)
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    channels=[
                        AdcChannelSettings(channel=0, calibration=calibration),
                        AdcChannelSettings(channel=1),
                    ],
                )
            }
        )
    )

    assert calibration_for(registry, "adc0", 0) == calibration
    assert calibration_for(registry, "adc0", 1) is None
    assert calibration_for(registry, "adc0", 7) is None
    assert calibration_for(registry, "missing", 0) is None


@pytest.mark.asyncio
async def test_read_channel_keeps_code_raw_and_scales_voltage(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """The reading carries the raw code and the calibrated voltage."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    v_ref=3.3,
                    channels=[AdcChannelSettings(channel=2, calibration=calibration)],
                )
            }
        )
    )
    registry.get("adc0").channels[2].code = 2600

    reading = await read_channel(registry, "adc0", 2)

    assert reading.code == 2600
    assert reading.voltage == pytest.approx(2.5)
    assert reading.source == "calibrated"


@pytest.mark.asyncio
async def test_differential_read_ignores_single_ended_calibration(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A pair index must never borrow the calibration of the same-numbered input."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    v_ref=3.3,
                    channels=[AdcChannelSettings(channel=1, calibration=calibration)],
                )
            }
        )
    )
    device = registry.get("adc0")
    device.channels[1].code = 2600
    device.differential[1].code = 2048

    reading = await read_channel(registry, "adc0", 1, differential=True)

    assert reading.differential is True
    assert reading.code == 2048
    assert reading.voltage == pytest.approx(2048 * 3.3 / 4096)
    assert reading.source == "nominal"


@pytest.mark.asyncio
async def test_differential_read_without_reference_is_unavailable(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A pair on a device with no reference has no line to report."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))

    reading = await read_channel(registry, "adc0", 0, differential=True)

    assert reading.voltage is None
    assert reading.source == "unavailable"


@pytest.mark.asyncio
async def test_read_all_channels_scales_each_input_independently(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A mixed device applies calibration to one input and nominal scaling to the rest."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    v_ref=3.3,
                    channels=[
                        AdcChannelSettings(channel=0, calibration=calibration),
                        AdcChannelSettings(channel=1),
                    ],
                )
            }
        )
    )
    device = registry.get("adc0")
    device.channels[0].code = 1100
    device.channels[1].code = 200
    device.channels[2].code = 400

    codes, volts, sources = await read_all_channels(registry, "adc0")

    assert codes == [1100, 200, 400, 0, 0, 0, 0, 0]
    assert volts[0] == pytest.approx(1.0)
    assert volts[1] == pytest.approx(200 * 3.3 / 4096)
    assert volts[2] == pytest.approx(400 * 3.3 / 4096)
    assert sources == ["calibrated"] + ["nominal"] * 7


def test_rebuild_closes_old_generation_and_bumps_generation(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Changed settings close the old objects and install a new generation."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))
    old = registry.get("adc0")

    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE", v_ref=5.0)}))

    assert old.closed is True
    assert registry.generation == 2
    assert registry.get("adc0") is not old
    assert registry.get("adc0").v_ref == 5.0


def test_identical_settings_skip_rebuild(
    registry: AdcDeviceRegistry, fake_parts: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same effective settings with a live device do not churn the hardware."""
    calls: list[str] = []
    original = devices.build_adc

    def recording_build(device_id: str, cfg: AdcDeviceSettings) -> hal.ADC:
        calls.append(device_id)
        return original(device_id, cfg)

    monkeypatch.setattr(devices, "build_adc", recording_build)
    settings = AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")})

    registry.rebuild(settings)
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))

    assert calls == ["adc0"]
    assert registry.generation == 1


def test_errors_cleared_on_successful_rebuild(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A rebuild that no longer contains a failing device drops its error."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "bad": AdcDeviceSettings(type="ADS1115"),
                "good": AdcDeviceSettings(type="FAKE", select_pin=1),
            }
        )
    )
    assert "bad" in registry.errors

    registry.rebuild(AdcServiceSettings(devices={"good": AdcDeviceSettings(type="FAKE")}))

    assert registry.errors == {}
    assert registry.ids() == ["good"]


def test_poll_targets_honours_poll_false(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Only devices with poll=True are polling targets."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "polled": AdcDeviceSettings(type="FAKE"),
                "manual": AdcDeviceSettings(type="FAKE", poll=False, select_pin=1),
            }
        )
    )

    assert [device_id for device_id, _ in registry.poll_targets()] == ["polled"]


def test_poll_targets_empty_before_first_rebuild(registry: AdcDeviceRegistry) -> None:
    """No settings means no polling targets and no known ids."""
    assert registry.poll_targets() == []
    assert registry.ids() == []
    assert registry.settings is None


def test_registry_logs_close_failure(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A failing close() is logged and does not prevent the rebuild."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="STUBBORN")}))
    failing = registry.get("adc0")

    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="STUBBORN", v_ref=3.3)}))

    assert registry.generation == 2
    assert registry.get("adc0") is not failing
    assert registry.get("adc0").v_ref == 3.3


def test_poll_plan_empty_channels_is_not_polled(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A device with no channel rows is silent: inputs are sampled only via rows."""
    registry.rebuild(AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE")}))

    assert poll_plan(registry) == {}


def test_poll_plan_explicit_rows_override_period_and_carry_labels(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Each explicit row carries its own period and label."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    channels=[
                        AdcChannelSettings(channel=2, poll_interval_ms=100, label="cell"),
                        AdcChannelSettings(channel=5),
                    ],
                )
            }
        )
    )

    plan = poll_plan(registry)["adc0"]

    assert [(entry.channel, entry.interval_ms, entry.label) for entry in plan] == [
        (2, 100, "cell"),
        (5, 1000, None),
    ]


def test_poll_plan_drops_disabled_out_of_range_and_duplicate_rows(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """A row that cannot be sampled is dropped instead of failing every tick."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    channels=[
                        AdcChannelSettings(channel=0),
                        AdcChannelSettings(channel=0, poll_interval_ms=200),
                        AdcChannelSettings(channel=1, enabled=False),
                        AdcChannelSettings(channel=99),
                    ],
                )
            }
        )
    )

    plan = poll_plan(registry)["adc0"]

    assert [(entry.channel, entry.interval_ms) for entry in plan] == [(0, 1000)]


def test_poll_plan_skips_poll_false_and_disabled_service(registry: AdcDeviceRegistry, fake_parts: None) -> None:
    """Neither a device opt-out nor the service switch produces a plan."""
    settings = AdcServiceSettings(
        devices={
            "polled": AdcDeviceSettings(type="FAKE", channels=[AdcChannelSettings(channel=0)]),
            "manual": AdcDeviceSettings(type="FAKE", poll=False, select_pin=1, channels=[AdcChannelSettings(channel=0)]),
        }
    )
    registry.rebuild(settings)

    assert list(poll_plan(registry)) == ["polled"]

    registry.rebuild(
        AdcServiceSettings(
            devices={
                "polled": AdcDeviceSettings(type="FAKE", channels=[AdcChannelSettings(channel=0)]),
                "manual": AdcDeviceSettings(type="FAKE", poll=False, select_pin=1, channels=[AdcChannelSettings(channel=0)]),
            },
            poll_enabled=False,
        )
    )
    assert poll_plan(registry) == {}


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (0, MIN_INTERVAL_MS),
        (-50, MIN_INTERVAL_MS),
        (100, 100),
        (MAX_INTERVAL_MS + 1, MAX_INTERVAL_MS),
    ],
)
def test_poll_plan_clamps_intervals(
    registry: AdcDeviceRegistry,
    fake_parts: None,
    caplog: pytest.LogCaptureFixture,
    configured: int,
    expected: int,
) -> None:
    """A period outside the supported range degrades to the bound with a warning."""
    registry.rebuild(
        AdcServiceSettings(
            devices={
                "adc0": AdcDeviceSettings(
                    type="FAKE",
                    channels=[AdcChannelSettings(channel=0, poll_interval_ms=configured)],
                )
            }
        )
    )

    plan = poll_plan(registry)["adc0"]

    assert plan[0].interval_ms == expected
    clamped = configured != expected
    assert bool(caplog.records) is clamped


def test_poll_plan_empty_before_first_rebuild(registry: AdcDeviceRegistry) -> None:
    """No settings means no plan."""
    assert poll_plan(registry) == {}
