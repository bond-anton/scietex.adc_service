"""Tests for the per-device poll loop, readings encoding, and backoff."""

import asyncio
import logging
from collections.abc import Callable

import pytest
from conftest import FakeADC, FakeAdcChannel
from glide import RequestError
from glide_shared.protobuf.command_request_pb2 import RequestType

from scietex.adc_service.config import (
    AdcCalibrationSettings,
    AdcChannelSettings,
    AdcDeviceSettings,
    AdcServiceSettings,
)
from scietex.adc_service.devices import AdcDeviceRegistry, poll_plan
from scietex.adc_service.poller import (
    MAX_BACKOFF_MS,
    AdcPoller,
    backoff_ms,
    encode_value,
    readings_key,
)


class RecordingStreamClient:
    """Valkey client double that interprets the non-atomic publish batch.

    Glide batches are a list of ``(request_type, args)`` pairs; the double
    replays the xadd and expire commands in order so a test can assert on what
    the server would have stored, including the expiry deadline measured
    against the poller's own clock.
    """

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or (lambda: 0.0)
        self.entries: list[tuple[str, list[tuple[bytes, bytes]]]] = []
        self.xadd_args: list[list[object]] = []
        self.expirations: list[tuple[str, int]] = []
        self._expires_at: dict[str, float] = {}

    async def exec(self, batch, raise_on_error: bool = True):
        results: list[object] = []
        for request_type, args in batch.commands:
            if request_type == RequestType.XAdd:
                key = str(args[0])
                fields_args = args[args.index("*") + 1 :]
                fields = [(fields_args[index], fields_args[index + 1]) for index in range(0, len(fields_args), 2)]
                self.entries.append((key, fields))
                self.xadd_args.append(list(args))
                results.append(b"1-0")
            elif request_type == RequestType.Expire:
                key, seconds = str(args[0]), int(args[1])
                self.expirations.append((key, seconds))
                self._expires_at[key] = self._clock() + seconds
                results.append(1)
            else:
                raise AssertionError(f"unexpected pipeline command {request_type!r}")
        return results

    def reset(self) -> None:
        self.entries.clear()
        self.xadd_args.clear()
        self.expirations.clear()
        self._expires_at.clear()

    def keys(self) -> list[str]:
        return [key for key, _ in self.entries]

    def count(self, key: str) -> int:
        return sum(1 for entry_key in self.keys() if entry_key == key)

    def ttl(self, key: str) -> int:
        expires_at = self._expires_at.get(key)
        if expires_at is None:
            return -2
        return max(0, round(expires_at - self._clock()))


class FailingStreamClient:
    """Client double whose pipeline always fails, as a dead transport would."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def exec(self, batch, raise_on_error: bool = True):
        raise self.exc


class FailingChannel:
    """Channel double whose read always raises."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    @property
    def value(self) -> int:
        raise self.exc


class FakeClock:
    """Monotonic clock double advanced by the driven ``_sleep``."""

    def __init__(self) -> None:
        self.ms = 0

    def __call__(self) -> float:
        return self.ms / 1000.0

    def advance_ms(self, delay_s: float) -> None:
        self.ms += round(delay_s * 1000)


def _settings(*channels: AdcChannelSettings, **service) -> AdcServiceSettings:
    return AdcServiceSettings(
        devices={
            "adc0": AdcDeviceSettings(
                type="FAKE",
                channels=list(channels),
            )
        },
        **service,
    )


def _poller(
    settings: AdcServiceSettings,
    client: RecordingStreamClient,
    clock: FakeClock | None = None,
) -> tuple[AdcPoller, AdcDeviceRegistry]:
    registry = AdcDeviceRegistry(logging.getLogger("test.adc_service.poller"))
    registry.rebuild(settings)
    poller = AdcPoller(
        registry,
        logging.getLogger("test.adc_service.poller.loop"),
        service_name="AdcService",
        instance_id="inst-1",
        client_provider=lambda: client,
        clock=clock or FakeClock(),
    )
    poller.configure(settings)
    return poller, registry


def test_readings_key_is_the_frozen_contract() -> None:
    """The API builds this key from the same template; pin it literally."""
    key = readings_key("AdcService", "inst-1", "adc0", 0)
    assert key == "scietex:AdcService:inst-1:adc:adc0:0:readings"


def test_encode_value_keeps_none_distinguishable_from_zero() -> None:
    """``None`` is the empty field; a real zero round-trips through repr."""
    assert encode_value(None) == b""
    assert encode_value(0.0) == b"0.0"
    assert float(encode_value(1.65)) == 1.65


@pytest.mark.parametrize(
    ("interval_ms", "failures", "expected"),
    [
        (1000, 0, 1000),
        (1000, 1, 2000),
        (1000, 2, 4000),
        (1000, 6, MAX_BACKOFF_MS),
        (1000, 20, MAX_BACKOFF_MS),
    ],
)
def test_backoff_is_exponential_and_capped(interval_ms: int, failures: int, expected: int) -> None:
    assert backoff_ms(interval_ms, failures) == expected


@pytest.mark.asyncio
async def test_one_task_per_device_not_per_channel(fake_parts) -> None:
    """SPI is not concurrency-safe: a device is sampled by exactly one task."""
    settings = _settings(AdcChannelSettings(channel=0), AdcChannelSettings(channel=1))
    poller, _ = _poller(settings, RecordingStreamClient())

    await poller.start()

    assert list(poller.tasks) == ["adc0"]
    assert poller.tasks["adc0"].get_name() == "adc-poll-adc0"
    await poller.stop()
    assert poller.tasks == {}


@pytest.mark.asyncio
async def test_per_channel_cadence_publishes_to_each_stream(fake_parts) -> None:
    """A 100 ms and a 300 ms channel publish at their own cadence."""
    settings = _settings(
        AdcChannelSettings(channel=0, poll_interval_ms=100),
        AdcChannelSettings(channel=1, poll_interval_ms=300),
    )
    client = RecordingStreamClient()
    poller, registry = _poller(settings, client)
    registry.get("adc0").channels[0].code = 11
    registry.get("adc0").channels[1].code = 22
    clock = poller._clock
    sleeps: list[float] = []

    async def driven_sleep(delay: float) -> None:
        sleeps.append(delay)
        clock.advance_ms(delay)
        if clock.ms > 900:
            raise asyncio.CancelledError

    poller._sleep = driven_sleep

    await poller.start()
    await asyncio.gather(*poller.tasks.values(), return_exceptions=True)
    await poller.stop()

    assert client.count("scietex:AdcService:inst-1:adc:adc0:0:readings") == 10
    assert client.count("scietex:AdcService:inst-1:adc:adc0:1:readings") == 4
    assert sleeps == pytest.approx([0.1] * 10)
    key, fields = client.entries[0]
    assert key == "scietex:AdcService:inst-1:adc:adc0:0:readings"
    assert fields[1] == (b"value", b"11.0")
    assert fields[2] == (b"voltage", b"")
    assert client.xadd_args[0][1:5] == ["MAXLEN", "~", "10000", "*"]


@pytest.mark.asyncio
async def test_failed_read_backs_off_and_publishes_nothing(fake_parts) -> None:
    """A failing channel is retried exponentially and never published."""
    settings = _settings(AdcChannelSettings(channel=0), failure_threshold=3)
    client = RecordingStreamClient()
    poller, registry = _poller(settings, client)
    registry.get("adc0").channels = (FailingChannel(OSError("bus error")),)
    clock = poller._clock
    sleeps: list[float] = []

    async def driven_sleep(delay: float) -> None:
        sleeps.append(delay)
        clock.advance_ms(delay)
        if len(sleeps) == 3:
            raise asyncio.CancelledError

    poller._sleep = driven_sleep

    await poller.start()
    await asyncio.gather(*poller.tasks.values(), return_exceptions=True)
    await poller.stop()

    assert client.entries == []
    assert sleeps == [2.0, 4.0, 8.0]
    state = poller.states["adc0"]
    assert state.state == "error"
    assert state.consecutive_failures == 3
    assert state.last_error == "bus error"
    assert state.channels[0].value is None


@pytest.mark.asyncio
async def test_success_after_failure_publishes_and_resets(fake_parts) -> None:
    """A recovered bus read resets the counter and resumes the stream."""
    settings = _settings(AdcChannelSettings(channel=0), failure_threshold=2)
    client = RecordingStreamClient()
    poller, registry = _poller(settings, client)
    channel = FakeAdcChannel(0, code=5, v_ref=3.3)
    registry.get("adc0").channels = (channel,)
    await poller.start()
    try:
        bad = FailingChannel(OSError("gone"))
        registry.get("adc0").channels = (bad,)
        await poller._read_and_publish("adc0", 0)
        await poller._read_and_publish("adc0", 0)
        assert poller.states["adc0"].state == "error"

        registry.get("adc0").channels = (FakeAdcChannel(0, code=512, v_ref=3.3),)
        assert await poller._read_and_publish("adc0", 0) is True
    finally:
        await poller.stop()

    assert poller.states["adc0"].state == "ok"
    assert poller.states["adc0"].consecutive_failures == 0
    assert poller.states["adc0"].channels[0].value == 512.0
    assert client.count("scietex:AdcService:inst-1:adc:adc0:0:readings") == 1


@pytest.mark.asyncio
async def test_publishes_calibrated_voltage_with_raw_value(fake_parts) -> None:
    """The stream's ``value`` stays the raw code; ``voltage`` is calibrated."""
    calibration = AdcCalibrationSettings(gain_code_per_v=1000.0, zero_code=100.0)
    settings = AdcServiceSettings(
        devices={
            "adc0": AdcDeviceSettings(
                type="FAKE",
                v_ref=3.3,
                channels=[AdcChannelSettings(channel=0, calibration=calibration)],
            )
        }
    )
    client = RecordingStreamClient()
    poller, registry = _poller(settings, client)
    await poller.start()
    await poller.stop()
    registry.get("adc0").channels[0].code = 2100

    assert await poller._read_and_publish("adc0", 0) is True

    _, fields = client.entries[-1]
    published = dict(fields)
    assert published[b"value"] == b"2100.0"
    assert float(published[b"voltage"]) == pytest.approx(2.0)
    assert poller.states["adc0"].channels[0].value == 2100.0
    assert poller.states["adc0"].channels[0].voltage == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_publish_sets_a_ttl_and_refreshes_it_on_every_write(fake_parts) -> None:
    """The expiry bounds the key's age; a live stream's countdown keeps resetting."""
    clock = FakeClock()
    client = RecordingStreamClient(clock)
    settings = _settings(AdcChannelSettings(channel=0), stream_ttl_s=3600)
    poller, registry = _poller(settings, client, clock)
    await poller.start()
    await poller.stop()
    client.reset()
    registry.get("adc0").channels[0].code = 7
    key = "scietex:AdcService:inst-1:adc:adc0:0:readings"

    assert await poller._read_and_publish("adc0", 0) is True
    assert 0 < client.ttl(key) <= 3600

    # No write for 1000 s leaves the same key closer to expiry...
    clock.advance_ms(1000)
    assert 0 < client.ttl(key) < 3600

    # ...and the next append resets the full lifetime.
    assert await poller._read_and_publish("adc0", 0) is True
    assert client.ttl(key) == 3600
    assert client.expirations == [(key, 3600), (key, 3600)]


@pytest.mark.asyncio
async def test_publish_still_trims_to_stream_maxlen(fake_parts) -> None:
    """The length bound rides along unchanged next to the new expiry."""
    client = RecordingStreamClient()
    settings = _settings(AdcChannelSettings(channel=0), stream_maxlen=500)
    poller, _ = _poller(settings, client)
    await poller.start()
    await poller.stop()
    client.reset()

    assert await poller._read_and_publish("adc0", 0) is True

    assert client.xadd_args[0][1:5] == ["MAXLEN", "~", "500", "*"]


@pytest.mark.asyncio
async def test_failed_publish_is_reported_and_not_a_read_failure(fake_parts) -> None:
    """A dead pipeline stays a transport warning: the loop keeps polling."""
    settings = _settings(AdcChannelSettings(channel=0))
    registry = AdcDeviceRegistry(logging.getLogger("test.adc_service.poller"))
    registry.rebuild(settings)
    reported: list[BaseException] = []
    poller = AdcPoller(
        registry,
        logging.getLogger("test.adc_service.poller.publish"),
        service_name="AdcService",
        instance_id="inst-1",
        client_provider=lambda: FailingStreamClient(RequestError("pipeline refused")),
        report_failure=reported.append,
    )
    poller.configure(settings)
    await poller.start()
    await poller.stop()
    reported.clear()
    registry.get("adc0").channels[0].code = 3

    assert await poller._read_and_publish("adc0", 0) is True

    assert len(reported) == 1
    assert isinstance(reported[0], RequestError)
    assert poller.states["adc0"].state == "ok"


@pytest.mark.asyncio
async def test_no_task_for_poll_false_device(fake_parts) -> None:
    """A device excluded from the plan keeps a stopped telemetry entry."""
    settings = AdcServiceSettings(devices={"adc0": AdcDeviceSettings(type="FAKE", poll=False)})
    poller, _ = _poller(settings, RecordingStreamClient())

    await poller.start()

    assert poller.tasks == {}
    assert poller.states["adc0"].state == "stopped"
    await poller.stop()


def test_plan_has_no_entry_without_channel_rows(fake_parts) -> None:
    """A device with no configured rows yields no plan, so the loop stays silent."""
    settings = _settings()
    registry = AdcDeviceRegistry(logging.getLogger("test.adc_service.poller.plan"))
    registry.rebuild(settings)

    assert poll_plan(registry) == {}


def test_registry_generates_fake_geometry() -> None:
    """The fixture device has the MCP3208 surface the plan expands over."""
    assert len(FakeADC().channels) == 8
