"""Small, privacy-safe machine events for the launcher to read from stdout."""
from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO


MARKER_ENV = "YUNTRAIL_EVENT_MARKER"
PHASES = frozenset({
    "preflight", "starting", "uploading", "checking_finish",
    "trajectory_uploaded", "finishing",
})
RESULTS = frozenset({"accepted", "rejected", "unknown"})


def phase_event(phase: str) -> dict[str, str]:
    if phase not in PHASES:
        raise ValueError("未知运行阶段。")
    return {"type": "phase", "phase": phase}


def progress_event(
    phase: str,
    confirmed_uploaded_points: int,
    point_count: int,
    distance_km: float,
    route_time_s: float,
) -> dict[str, Any]:
    if phase not in {"uploading", "trajectory_uploaded"}:
        raise ValueError("进度事件阶段无效。")
    return {
        "type": "progress",
        "phase": phase,
        "confirmed_uploaded_points": confirmed_uploaded_points,
        "point_count": point_count,
        "distance_km": distance_km,
        "route_time_s": route_time_s,
    }


def result_event(result: str) -> dict[str, str]:
    if result not in RESULTS:
        raise ValueError("未知运行结果。")
    return {"type": "result", "result": result}


def format_event(event: dict[str, Any], marker: str) -> str:
    if not marker:
        raise ValueError("机器事件 marker 不能为空。")
    return marker + json.dumps(
        event, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def emit_event(
    event: dict[str, Any], stream: TextIO | None = None, *, marker: str | None = None
) -> None:
    event_marker = marker if marker is not None else os.environ.get(MARKER_ENV, "")
    if event_marker:
        print(format_event(event, event_marker), file=stream or sys.stdout, flush=True)
