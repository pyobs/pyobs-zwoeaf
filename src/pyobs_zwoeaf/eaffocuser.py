import asyncio
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import pyobs.utils.exceptions as exc
from pyobs.interfaces import (
    FitsHeaderEntry,
    IFitsHeaderBefore,
    IFocuser,
    IReady,
    ITemperatures,
)
from pyobs.interfaces.IFocuser import FocuserState
from pyobs.interfaces.IReady import ReadyState
from pyobs.interfaces.ITemperatures import SensorReading, TemperaturesState
from pyobs.mixins import FocuserHeaderMixin, MotionStatusMixin
from pyobs.modules import Module
from pyobs.utils.enums import MotionStatus

log = logging.getLogger(__name__)

# the ZWO EAF SDK's calls are blocking and are made directly on the event loop thread (see
# _run_blocking). If the focuser has gone unresponsive, they can hang indefinitely, so they're
# bounded with a timeout rather than let a single dead connection freeze the whole module.
_SDK_CALL_TIMEOUT = 5.0

# how often the position is published while the focuser is moving, in seconds
_POSITION_PUBLISH_INTERVAL = 0.5

# set_focus()'s move-and-wait-until-done sequence legitimately takes longer than the other SDK
# calls above, so it gets its own, more generous timeout.
_MOVE_TIMEOUT = 60.0


class EAFFocuser(
    FocuserHeaderMixin,
    Module,
    MotionStatusMixin,
    IFocuser,
    ITemperatures,
    IFitsHeaderBefore,
):
    """A pyobs module for the ZWO EAF electronic auto focuser.

    Args:
        step_to_mm: Travel of the driven part per motor step in mm, used to convert between the
            focus in mm and motor steps. Depends on the mechanics the EAF drives, so it has to be
            measured for each setup (default: 0.004, i.e. 2500 steps per cm).
        focus_zero_mm: Focus in mm at step 0, i.e. the focus scale is shifted so that focus =
            steps * step_to_mm - focus_zero_mm. Use it to make the module's mm match a scale on the
            focuser whose origin is not the retracted stop (default: 0).
        min_focus: Lowest focus position in mm (including offset) that set_focus accepts. Keep it
            a bit away from the mechanical stop (default: the focus at step 0).
        max_focus: Highest focus position in mm (including offset) that set_focus accepts. Keep it
            a bit away from the mechanical stop (default: the focus at max_steps).
        temperature_header: FITS keyword for the focuser temperature (default: FOC-TEMP).
        backlash_header: FITS keyword for the backlash compensation (default: FOC-BLSH).
        focus_header: FITS keyword for the focus value, see FocuserHeaderMixin (default: FOCUS).
        focus_offset_header: FITS keyword for the focus offset, see FocuserHeaderMixin (default:
            FOCOFF).

    The FITS keywords can be renamed so that a camera-side EAF does not overwrite the keywords of
    the telescope focus in the same image.
    """

    __module__ = "pyobs_zwoeaf"

    def __init__(
        self,
        device_number: int = 0,
        max_steps: int = 60000,
        backlash: int = 0,
        direction: bool = True,
        sound: bool = True,
        step_to_mm: float = 0.004,
        focus_zero_mm: float = 0.0,
        min_focus: float | None = None,
        max_focus: float | None = None,
        temperature_header: str = "FOC-TEMP",
        backlash_header: str = "FOC-BLSH",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)

        self._device_number = device_number
        self._max_steps = max_steps
        self._backlash = backlash
        self._direction = direction
        self._sound = sound
        self._step_to_mm = step_to_mm
        self._focus_zero_mm = focus_zero_mm
        self._min_focus = -focus_zero_mm if min_focus is None else min_focus
        self._max_focus = max_steps * step_to_mm - focus_zero_mm if max_focus is None else max_focus
        self._temperature_header = temperature_header
        self._backlash_header = backlash_header
        self._eaf: Any | None = None
        self._focus_setpoint = 0.0
        self._focus_offset = 0.0
        self._temperature: float | None = None

        self.add_background_task(self._poll_temperature)

    @staticmethod
    async def _run_blocking(
        func: Callable[[], None], timeout: float = _SDK_CALL_TIMEOUT
    ) -> bool:
        """Run a blocking EAF SDK call in a daemon thread, so a hung call can't freeze the module.

        A plain executor isn't used here, since its worker threads are non-daemon and Python joins
        them on interpreter shutdown -- a hung call would then just move the freeze to process exit.

        Returns:
            True if func completed within timeout, False if it's still running in the background.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()

        def _wrapper() -> None:
            try:
                func()
            finally:
                loop.call_soon_threadsafe(future.set_result, None)

        threading.Thread(target=_wrapper, daemon=True).start()
        try:
            await asyncio.wait_for(future, timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def open(self) -> None:
        """Open module."""
        await Module.open(self)

        from .EAF_focuser import EAF  # type: ignore[import-untyped]

        self._eaf = EAF()
        eaf = self._eaf

        result: list[tuple[bool, float, float]] = []

        def _connect() -> None:
            if not eaf.connect(self._device_number):
                result.append((False, 0.0, 0.0))
                return
            eaf.setMaximalStep(self._max_steps)
            eaf.setBacklash(self._backlash)
            eaf.setDirection(self._direction)
            eaf.setSound(self._sound)
            result.append((True, eaf.getTemperature(), eaf.getPosition()))

        if not await self._run_blocking(_connect):
            raise TimeoutError(
                f"Timed out connecting to EAF focuser after {_SDK_CALL_TIMEOUT}s."
            )
        connected, temperature, position = result[0]
        if not connected:
            raise ValueError(
                "EAF focuser failed to connect. Is the device connected via USB? Correct device_number?"
            )

        log.info("Connected to EAF focuser, temperature: %.2f°C", temperature)

        await MotionStatusMixin.open(self)
        await self._change_motion_status(MotionStatus.IDLE)

        self._focus_setpoint = position * self._step_to_mm - self._focus_zero_mm
        await self.comm.set_state(
            IFocuser,
            FocuserState(focus=self._focus_setpoint, focus_offset=self._focus_offset),
        )
        await self.comm.set_state(IReady, ReadyState(ready=True))

    async def close(self) -> None:
        """Close module."""
        if self._eaf is not None:
            eaf = self._eaf
            self._eaf = None
            if not await self._run_blocking(eaf.disconnect):
                log.error(
                    "Timed out disconnecting EAF focuser after %.1fs.",
                    _SDK_CALL_TIMEOUT,
                )
        await Module.close(self)

    async def init(self, **kwargs: Any) -> None:
        pass

    async def park(self, **kwargs: Any) -> None:
        """Park focuser at position zero."""
        await self.stop_motion()
        await self.set_focus(0.0)

    async def stop_motion(self, device: str | None = None, **kwargs: Any) -> None:
        """Stop focuser motion."""
        if self._eaf is not None:
            if not await self._run_blocking(self._eaf.stop):
                log.error(
                    "Timed out stopping EAF focuser motion after %.1fs.",
                    _SDK_CALL_TIMEOUT,
                )
        await self._change_motion_status(MotionStatus.IDLE)

    async def set_focus(self, focus: float, **kwargs: Any) -> None:
        """Move focuser to given position.

        Args:
            focus: New focus position in mm.

        Raises:
            InvalidArgumentError: If the position is outside of the allowed focus range.
            MoveError: If focuser cannot be moved.
        """
        if self._eaf is None:
            raise ValueError("Not connected.")
        eaf = self._eaf

        total_mm = focus + self._focus_offset
        if not self._min_focus <= total_mm <= self._max_focus:
            raise exc.InvalidArgumentError(
                f"Focus {total_mm:.4f} mm (incl. offset) is outside of the allowed range "
                f"{self._min_focus:.4f} to {self._max_focus:.4f} mm."
            )
        step = round((total_mm + self._focus_zero_mm) / self._step_to_mm)
        log.info(
            "Moving EAF to %.4f mm (offset %.4f mm, step %d)...",
            focus,
            self._focus_offset,
            step,
        )

        await self._change_motion_status(MotionStatus.SLEWING)

        result: list[bool] = []
        position: list[int] = []  # latest step reading, written by the worker thread

        def _move() -> None:
            if not eaf.move(step):
                result.append(False)
                return
            # run the whole "move, then poll until done" sequence as a single blocking call, so
            # only one thread gets spawned per move rather than one per 0.5s poll (see _run_blocking).
            # All SDK calls stay in this thread, the event loop only reads the last position.
            while eaf.isMoving():
                position[:] = [eaf.getPosition()]
                time.sleep(0.1)
            result.append(True)

        # publish the position while moving, so clients can follow the move
        move_task = asyncio.ensure_future(self._run_blocking(_move, timeout=_MOVE_TIMEOUT))
        last_published: int | None = None
        while not move_task.done():
            await asyncio.wait({move_task}, timeout=_POSITION_PUBLISH_INTERVAL)
            if not move_task.done() and position and position[0] != last_published:
                last_published = position[0]
                await self._publish_position(last_published)

        if not move_task.result():
            await self._change_motion_status(MotionStatus.ERROR)
            raise exc.MoveError(f"Timed out moving EAF motor after {_MOVE_TIMEOUT}s.")
        if not result[0]:
            await self._change_motion_status(MotionStatus.ERROR)
            raise exc.MoveError("Could not move EAF motor.")

        self._focus_setpoint = focus
        await self._change_motion_status(MotionStatus.POSITIONED)
        await self.comm.set_state(
            IFocuser,
            FocuserState(focus=self._focus_setpoint, focus_offset=self._focus_offset),
        )

    async def _publish_position(self, steps: int) -> None:
        """Publish the focus for the given motor position, while the focuser is still moving."""
        focus = steps * self._step_to_mm - self._focus_zero_mm - self._focus_offset
        await self.comm.set_state(IFocuser, FocuserState(focus=focus, focus_offset=self._focus_offset))

    async def set_focus_offset(self, offset: float, **kwargs: Any) -> None:
        """Set focus offset and re-apply.

        Args:
            offset: New focus offset in mm.

        Raises:
            MoveError: If focuser cannot be moved.
        """
        log.info("Setting focus offset to %.4f mm.", offset)
        self._focus_offset = offset
        await self.set_focus(self._focus_setpoint)

    async def _poll_temperature(self) -> None:
        """Background task: periodically reads EAF temperature."""
        while True:
            try:
                if self._eaf is not None:
                    eaf = self._eaf
                    result: list[float] = []

                    def _get_temp() -> None:
                        result.append(eaf.getTemperature())

                    if await self._run_blocking(_get_temp):
                        self._temperature = result[0]
                        await self.comm.set_state(
                            ITemperatures,
                            TemperaturesState(
                                readings=[SensorReading(name="EAF", value=result[0])]
                            ),
                        )
            except Exception:
                pass
            await asyncio.sleep(10)

    async def get_fits_header_before(
        self, namespaces: list[str] | None = None, **kwargs: Any
    ) -> dict[str, FitsHeaderEntry]:
        """Returns FITS header for the current status of this module."""
        hdr = await super().get_fits_header_before(namespaces, **kwargs)

        hdr[self._temperature_header] = FitsHeaderEntry(self._temperature, "Focuser temperature [C]")
        hdr[self._backlash_header] = FitsHeaderEntry(self._backlash, "Focuser backlash compensation [steps]")

        return hdr


__all__ = ["EAFFocuser"]
