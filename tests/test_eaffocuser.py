"""Unit tests for the non-hardware logic in EAFFocuser: constructor defaults, the
_run_blocking timeout wrapper, and the steps<->mm conversion in set_focus.

The native EAF SDK (self._eaf) is mocked out.
"""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pyobs.utils.exceptions as exc
import pytest
from pyobs.interfaces import IFocuser
from pyobs.utils.enums import MotionStatus

from pyobs_zwoeaf import EAFFocuser


def test_constructor_threads_kwargs_cooperatively() -> None:
    """Locks in the cooperative-super()-chain conversion: EAFFocuser(Module, MotionStatusMixin,
    ...) used to call Module.__init__() then a separate, redundant MotionStatusMixin.__init__(self)
    with no kwargs. Bases were already correctly ordered (MotionStatusMixin right after Module),
    so Module's own cooperative chain already reached MotionStatusMixin on the *first* call --
    this held true even pre-fix, confirmed by constructing with these same kwargs against both
    versions (via git stash). The redundant second call was genuinely a no-op here, not a latent
    crash; this test locks in the cleaned-up single-call behavior."""
    focuser = EAFFocuser(
        device_number=0,
        comm={"class": "pyobs.comm.dummy.DummyComm"},
        motion_status_interfaces=["IFocuser"],
    )
    assert focuser.motion_status() == MotionStatus.UNKNOWN


def test_constructor_defaults() -> None:
    focuser = EAFFocuser()
    assert focuser._device_number == 0
    assert focuser._max_steps == 60000
    assert focuser._backlash == 0
    assert focuser._direction is True
    assert focuser._sound is True
    assert focuser._eaf is None
    assert focuser._focus_offset == 0.0
    assert focuser._focus_setpoint == 0.0


@pytest.mark.asyncio
async def test_run_blocking_runs_func_and_returns_true() -> None:
    ran: list[bool] = []

    def fast() -> None:
        ran.append(True)

    assert await EAFFocuser._run_blocking(fast) is True
    assert ran == [True]


@pytest.mark.asyncio
async def test_run_blocking_times_out() -> None:
    done = threading.Event()

    def slow() -> None:
        done.wait()

    assert await EAFFocuser._run_blocking(slow, timeout=0.01) is False
    done.set()
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_set_focus_requires_connection() -> None:
    focuser = EAFFocuser()
    with pytest.raises(ValueError):
        await focuser.set_focus(0.5)


@pytest.mark.asyncio
async def test_set_focus_computes_steps() -> None:
    focuser = EAFFocuser()
    focuser._eaf = MagicMock()
    focuser._eaf.move = MagicMock(return_value=True)
    focuser._eaf.isMoving = MagicMock(return_value=False)

    async def fake_run_blocking(func, timeout: float = 5.0) -> bool:
        func()
        return True

    focuser._run_blocking = fake_run_blocking  # type: ignore[method-assign]

    await focuser.set_focus(0.5)

    focuser._eaf.move.assert_called_once_with(round(0.5 / focuser._step_to_mm))
    assert focuser._focus_setpoint == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("focus", [1.9, 52.5, -1.0])
async def test_set_focus_outside_range_is_rejected(focus: float) -> None:
    focuser = EAFFocuser(min_focus=2.0, max_focus=52.4)
    focuser._eaf = MagicMock()

    with pytest.raises(exc.InvalidArgumentError):
        await focuser.set_focus(focus)

    focuser._eaf.move.assert_not_called()


@pytest.mark.asyncio
async def test_set_focus_range_includes_offset() -> None:
    focuser = EAFFocuser(min_focus=2.0, max_focus=52.4)
    focuser._eaf = MagicMock()
    focuser._focus_offset = 1.0

    with pytest.raises(exc.InvalidArgumentError):
        await focuser.set_focus(51.5)

    focuser._eaf.move.assert_not_called()


@pytest.mark.asyncio
async def test_set_focus_offset() -> None:
    focuser = EAFFocuser()
    focuser._focus_setpoint = 1.0
    focuser.set_focus = AsyncMock()  # type: ignore[method-assign]

    await focuser.set_focus_offset(0.25)

    assert focuser._focus_offset == 0.25
    focuser.set_focus.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_fits_header_names_are_configurable() -> None:
    focuser = EAFFocuser(
        focus_header="CAMFOC",
        focus_offset_header="CAMFOCOF",
        temperature_header="CAMFTEMP",
        backlash_header="CAMFBLSH",
        backlash=60,
    )
    focuser._temperature = 18.5

    hdr = await focuser.get_fits_header_before()

    assert hdr["CAMFTEMP"].value == 18.5
    assert hdr["CAMFBLSH"].value == 60
    assert "FOC-TEMP" not in hdr and "FOC-BLSH" not in hdr


@pytest.mark.asyncio
async def test_fits_header_default_names() -> None:
    focuser = EAFFocuser(backlash=60)
    focuser._temperature = 18.5

    hdr = await focuser.get_fits_header_before()

    assert hdr["FOC-TEMP"].value == 18.5
    assert hdr["FOC-BLSH"].value == 60


def test_focus_header_names_reach_the_mixin() -> None:
    """Needs a pyobs-core whose FocuserHeaderMixin takes focus_header/focus_offset_header."""
    focuser = EAFFocuser(focus_header="CAMFOC", focus_offset_header="CAMFOCOF")

    assert focuser._focus_header == "CAMFOC"
    assert focuser._focus_offset_header == "CAMFOCOF"


def test_default_range_follows_focus_zero() -> None:
    focuser = EAFFocuser(max_steps=13300, focus_zero_mm=4.0)

    assert focuser._min_focus == -4.0
    assert focuser._max_focus == pytest.approx(13300 * 0.004 - 4.0)


@pytest.mark.asyncio
async def test_set_focus_with_focus_zero_maps_scale_to_steps() -> None:
    focuser = EAFFocuser(focus_zero_mm=4.0)
    focuser._eaf = MagicMock()
    focuser._eaf.move = MagicMock(return_value=True)
    focuser._eaf.isMoving = MagicMock(return_value=False)

    async def fake_run_blocking(func, timeout: float = 5.0) -> bool:
        func()
        return True

    focuser._run_blocking = fake_run_blocking  # type: ignore[method-assign]

    await focuser.set_focus(20.0)

    focuser._eaf.move.assert_called_once_with(6000)
    assert focuser._focus_setpoint == 20.0


@pytest.mark.asyncio
async def test_set_focus_range_is_in_scale_mm() -> None:
    focuser = EAFFocuser(focus_zero_mm=4.0, min_focus=-2.0, max_focus=48.4)
    focuser._eaf = MagicMock()

    for focus in (-2.1, 48.5):
        with pytest.raises(exc.InvalidArgumentError):
            await focuser.set_focus(focus)

    focuser._eaf.move.assert_not_called()


@pytest.mark.asyncio
async def test_set_focus_publishes_positions_while_moving(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("pyobs_zwoeaf.eaffocuser._POSITION_PUBLISH_INTERVAL", 0.05)
    focuser = EAFFocuser(focus_zero_mm=4.0)
    focuser._eaf = MagicMock()
    focuser._eaf.move = MagicMock(return_value=True)
    focuser._eaf.isMoving = MagicMock(side_effect=[True] * 6 + [False])
    steps = iter(range(1000, 7000, 1000))
    focuser._eaf.getPosition = MagicMock(side_effect=lambda: next(steps))

    with patch.object(focuser.comm, "set_state", new=AsyncMock()) as set_state:
        await focuser.set_focus(20.0)

    focus_values = [call.args[1].focus for call in set_state.call_args_list if call.args[0] is IFocuser]
    # at least one intermediate value, strictly between start and target, and the final target last
    assert len(focus_values) >= 2
    assert any(0.0 < v < 20.0 for v in focus_values[:-1])
    assert focus_values[-1] == 20.0
