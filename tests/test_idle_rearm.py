"""CC2 FW02 replay with the production watcher, SQLite and mock peripherals."""

import pytest

from sentinel.printer.client import _parse_status
from sentinel.watcher.state import WatcherState
from tests.test_watcher import _make_watcher, cleanup_resources  # noqa: F401


def sample(state, machine=1, sub=0, elapsed=1686, remaining=0):
    return _parse_status(
        {
            "method": 1002,
            "result": {
                "print_status": {
                    "state": state,
                    "enable": True,
                    "print_duration": elapsed,
                    "remaining_time_sec": remaining,
                    "current_layer": 120,
                    "filename": "same.gcode",
                },
                "machine_status": {"status": machine, "sub_status": sub, "progress": 99},
                "extruder": {},
                "heater_bed": {},
                "external_device": {},
            },
        }
    )


@pytest.mark.parametrize(
    "end,sub",
    [
        ("printing", 2077),
        ("completed", 0),
        ("complete", 0),
        ("cancelled", 0),
        ("canceled", 0),
        ("stopped", 0),
        ("error", 0),
        ("idle", 0),
        ("", 0),
    ],
)
async def test_stop_idle_then_same_file_restart(end, sub):
    watcher, printer, _, ml, db = await _make_watcher()
    await db.set_setting("detection_enabled", "true")

    async def tick(status, state, calls):
        printer.status.return_value = status
        await watcher.tick()
        assert watcher.state == state
        assert ml.detect.await_count == calls

    await tick(sample("printing", 2, 2075), WatcherState.ARMED, 1)
    await tick(sample(end, 1, sub), WatcherState.IDLE, 1)
    for _ in range(3):
        await tick(sample("", remaining=5), WatcherState.IDLE, 1)
    await tick(sample("printing", 2, 2075, 1), WatcherState.WARMUP, 1)
    await tick(sample("printing", 2, 2075, 299), WatcherState.WARMUP, 1)
    await tick(sample("printing", 2, 2075, 300), WatcherState.ARMED, 2)
    await tick(sample("paused", 2), WatcherState.PAUSED, 2)
    printer.pause.assert_not_awaited()
    printer.stop.assert_not_awaited()


def test_blank_state_uses_machine_status():
    assert not sample("", 1).printing
    assert sample("", 2, 2075).printing
    assert not sample("", None).printing
    assert sample("printing", 1, 2075).printing
