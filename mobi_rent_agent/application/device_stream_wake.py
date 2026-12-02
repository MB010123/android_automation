"""Fast ADB wake plus GADS-stream repair for live-stream first frame.

Does not run screen prepare or lockdown. Stale ``adb forward`` entries leave
GADS AndroidStreamProxy dialing [::1]:PORT with connection refused, so the
hub returns HTTP 200 with an empty MJPEG body and the UI shows
"The live picture stopped."
"""
from __future__ import annotations

import logging
import subprocess
from typing import Any

from application.farm_task_types import FarmTaskRequest, FarmTaskResult
from infrastructure.adb_companion import AdbCommandError, AdbCommandRunner

logger = logging.getLogger("farm_agent.device_stream_wake")

DEVICE_STREAM_WAKE_TASK = "device_stream_wake"
WAKE_ADB_TIMEOUT_SECONDS = 5.0
STREAM_WAKE_JOB_TIMEOUT_SECONDS = 20.0
KEYCODE_WAKEUP = "224"
GADS_SETTINGS_PACKAGE = "com.gads.settings"
GADS_STREAM_COMPONENT = "com.gads.settings/.MjpegScreenCapture"


def _run_adb(
    *,
    adb_path: str,
    serial: str,
    args: list[str],
    command_runner: AdbCommandRunner | None,
) -> None:
    if command_runner is not None:
        try:
            command_runner.run(serial, args, timeout_seconds=WAKE_ADB_TIMEOUT_SECONDS)
        except TypeError:
            command_runner.run(serial, args)
        return
    completed = subprocess.run(
        [adb_path, "-s", serial, *args],
        capture_output=True,
        text=True,
        timeout=WAKE_ADB_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        raise AdbCommandError(completed.stderr.strip() or "adb_failed")


def _try_adb(
    *,
    adb_path: str,
    serial: str,
    args: list[str],
    command_runner: AdbCommandRunner | None,
) -> bool:
    try:
        _run_adb(
            adb_path=adb_path,
            serial=serial,
            args=args,
            command_runner=command_runner,
        )
        return True
    except (AdbCommandError, OSError, subprocess.TimeoutExpired):
        return False


def run_device_stream_wake(
    *,
    adb_path: str,
    slot_map: dict[int, str],
    request: FarmTaskRequest,
    command_runner: AdbCommandRunner | None = None,
) -> FarmTaskResult:
    serial = str(slot_map.get(int(request.farm_slot_id)) or "").strip()
    if not serial:
        return FarmTaskResult(ok=False, http_status=404, error="slot_not_found")
    common = {
        "adb_path": adb_path,
        "serial": serial,
        "command_runner": command_runner,
    }
    forwards_cleared = _try_adb(args=["forward", "--remove-all"], **common)
    _try_adb(args=["reverse", "--remove-all"], **common)
    stream_stopped = _try_adb(
        args=["shell", "am", "force-stop", GADS_SETTINGS_PACKAGE],
        **common,
    )
    stream_started = _try_adb(
        args=["shell", "am", "start", "-n", GADS_STREAM_COMPONENT],
        **common,
    )
    try:
        _run_adb(
            adb_path=adb_path,
            serial=serial,
            args=["shell", "input", "keyevent", KEYCODE_WAKEUP],
            command_runner=command_runner,
        )
    except (AdbCommandError, OSError, subprocess.TimeoutExpired) as exc:
        logger.info(
            "device_stream_wake_failed slot=%s err=%s",
            request.farm_slot_id,
            exc.__class__.__name__,
        )
        return FarmTaskResult(ok=False, http_status=422, error="wake_failed")
    logger.info(
        "device_stream_wake_ok slot=%s forwards_cleared=%s stream_restarted=%s",
        request.farm_slot_id,
        forwards_cleared,
        stream_stopped and stream_started,
    )
    return FarmTaskResult(
        ok=True,
        http_status=200,
        details={
            "woke": True,
            "keyevent": int(KEYCODE_WAKEUP),
            "forwards_cleared": forwards_cleared,
            "stream_restarted": bool(stream_stopped and stream_started),
        },
    )


def request_device_stream_wake(farm_client: Any, slot_id: int) -> None:
    """Best-effort VPS → Farm KEYCODE_WAKEUP + GADS-stream repair. Never raises."""
    if farm_client is None:
        return
    try:
        farm_client.run_task(
            task_type=DEVICE_STREAM_WAKE_TASK,
            farm_slot_id=int(slot_id),
            payload={},
            job_id=f"stream-wake-{int(slot_id)}",
            timeout_seconds=STREAM_WAKE_JOB_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.warning("device_stream_wake_request_failed slot=%s", slot_id)
