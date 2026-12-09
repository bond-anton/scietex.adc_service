"""``adc:read`` and ``adc:read_all`` data-plane tasks: sample converter inputs.

Both handlers read the live device at request time; nothing is cached, so a
result is the bus state at the moment the task ran. Scaling happens in
`devices.read_channel` / `devices.read_all_channels`: a configured calibration
is applied per channel, otherwise the raw code is scaled by the device
reference. ``code``/``codes`` therefore stay raw in every response.

``adc:read`` can average several conversions of one input inside a single task.
A caller that needs a low-noise value (a calibration sweep) would otherwise pay
a full cross-service round trip per sample, each of which waits on the worker's
blocking task fetch.
"""

import statistics
from typing import ClassVar, cast

import msgspec

from scietex.service.task_handler import (
    TaskCapabilities,
    TaskData,
    TaskHandler,
    TaskHandlerContext,
    TaskResult,
)

from ..devices import AdcDeviceRegistry, Source, read_all_channels, read_channel
from ._request import decode_request, error_result, ok_result

#: Task name for a single-channel read.
ADC_READ_TASK_NAME = "adc:read"

#: Task name for a full single-ended sweep.
ADC_READ_ALL_TASK_NAME = "adc:read_all"

#: Upper bound on the per-call averaging count. One conversion is a blocking
#: bus transaction, so an unbounded count would hold the device lock for an
#: arbitrarily long time; a calibration point needs a handful of samples.
MAX_SAMPLES: int = 256


class AdcReadRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Request payload for ``adc:read``.

    Args:
        device_id: Device to read.
        channel: Single-ended input index, or differential pair index when
            ``differential`` is set.
        differential: Read a pseudo-differential pair instead of a
            single-ended input.
        samples: Number of conversions to average into one result.
    """

    device_id: str
    channel: int = 0
    differential: bool = False
    samples: int = 1


class AdcReadResponse(msgspec.Struct, frozen=True):
    """Result payload of an ``adc:read`` task.

    Args:
        device_id: Device the reading came from.
        channel: Index that was read.
        differential: Whether ``channel`` names a differential pair.
        code: Raw 12-bit code, rounded mean across the averaged reads.
        voltage: Code scaled by the channel calibration, or by the device
            reference when uncalibrated; ``None`` when neither yields a value.
        source: Which line produced ``voltage``: a channel calibration, the
            nominal reference scaling, or ``"unavailable"`` exactly when
            ``voltage`` is ``None``.
    """

    device_id: str
    channel: int
    differential: bool
    code: int
    voltage: float | None
    source: Source


class AdcReadAllRequest(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Request payload for ``adc:read_all``.

    Args:
        device_id: Device to sweep.
    """

    device_id: str


class AdcReadAllResponse(msgspec.Struct, frozen=True):
    """Result payload of an ``adc:read_all`` task.

    Args:
        device_id: Device the sweep came from.
        codes: Raw codes in single-ended channel order.
        voltages: ``codes`` scaled per channel by calibration or the one
            reference-voltage read; ``None`` where neither yields a value.
        sources: Which line produced each entry of ``voltages``, index-aligned
            with ``codes``.
    """

    device_id: str
    codes: list[int]
    voltages: list[float | None]
    sources: list[Source]


class AdcReadHandler(TaskHandler):
    """Handle ``adc:read`` on the data lane."""

    control: ClassVar[bool] = False

    def __init__(self, name: str, context: TaskHandlerContext, *, devices: AdcDeviceRegistry) -> None:
        """Initialize the handler.

        Args:
            name: Human-readable name for this handler instance.
            context: Narrow context provided by the owning processor.
            devices: Shared registry injected by the worker, so the handler
                sees live rebuilds instead of a startup snapshot.
        """
        super().__init__(name, context)
        self._devices = devices

    @property
    def supported_tasks(self) -> list[str]:
        """Task types this handler serves."""
        return [ADC_READ_TASK_NAME]

    async def handle(self, task_data: TaskData, *, capabilities: TaskCapabilities) -> TaskResult:
        """Read one input or differential pair, averaging ``samples`` conversions."""
        try:
            request = decode_request(task_data, AdcReadRequest)
            if not 1 <= request.samples <= MAX_SAMPLES:
                raise msgspec.ValidationError(f"samples must be between 1 and {MAX_SAMPLES}, got {request.samples}")
            readings = [
                await read_channel(
                    self._devices,
                    request.device_id,
                    request.channel,
                    differential=request.differential,
                )
                for _ in range(request.samples)
            ]
        except Exception as exc:
            return error_result(exc)
        first = readings[0]
        volts = [reading.voltage for reading in readings]
        # A device without a configured reference reports no voltage on
        # every read; averaging the rest would hide that the point has
        # no calibrated meaning at all.
        voltage = None if any(value is None for value in volts) else statistics.fmean(cast("list[float]", volts))
        return ok_result(
            AdcReadResponse(
                device_id=first.device_id,
                channel=first.channel,
                differential=first.differential,
                code=round(statistics.mean(reading.code for reading in readings)),
                voltage=voltage,
                # Calibration cannot change between the reads of one task, so
                # the first sample names the source; a hole in any sample still
                # makes the aggregate unmeasurable, and the source follows it.
                source=first.source if voltage is not None else "unavailable",
            )
        )


class AdcReadAllHandler(TaskHandler):
    """Handle ``adc:read_all`` on the data lane."""

    control: ClassVar[bool] = False

    def __init__(self, name: str, context: TaskHandlerContext, *, devices: AdcDeviceRegistry) -> None:
        """Initialize the handler.

        Args:
            name: Human-readable name for this handler instance.
            context: Narrow context provided by the owning processor.
            devices: Shared registry injected by the worker, so the handler
                sees live rebuilds instead of a startup snapshot.
        """
        super().__init__(name, context)
        self._devices = devices

    @property
    def supported_tasks(self) -> list[str]:
        """Task types this handler serves."""
        return [ADC_READ_ALL_TASK_NAME]

    async def handle(self, task_data: TaskData, *, capabilities: TaskCapabilities) -> TaskResult:
        """Sweep every single-ended input in one device-level read.

        `ADC.read_all()` is called exactly once: the sweep is the device's
        operation, and re-reading per channel would sample the bus twice for
        no reason.
        """
        try:
            request = decode_request(task_data, AdcReadAllRequest)
            codes, volts, sources = await read_all_channels(self._devices, request.device_id)
        except Exception as exc:
            return error_result(exc)
        return ok_result(
            AdcReadAllResponse(
                device_id=request.device_id,
                codes=codes,
                voltages=volts,
                sources=sources,
            )
        )
