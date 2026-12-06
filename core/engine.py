"""Independent YunTrail workout execution engine and offline simulator."""
from __future__ import annotations

import argparse
import configparser
import copy
import hashlib
import json
import math
import os
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO

# Allow running both `python core/engine.py` and `python -m core.engine`.
_CORE_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _CORE_DIR.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from core import checkpoint, drift, face_guard, protocol, run_events
from core.face_guard import FaceRunStopError
from core.route_validation import DRY_ROUTE_REJECTED, DRY_ROUTE_UNCHECKED, validate_route_data
from core.transport_policy import InsecureTransportError, require_school_transport
from core.protocol import (
    BusinessException,
    DecodeException,
    DeviceProfile,
    FaceRequiredError,
    FakeTransport,
    HttpStatusException,
    RunNotPermittedError,
    SM2Box,
    SportsApiClient,
    gzip_payload,
    mask_secret,
    profile_from_conf,
    redact,
)

SPLIT_BODY_KEYS = (
    "StepNumber", "a", "b", "c", "cardPointList", "crsRunRecordId",
    "mileage", "orientationNum", "runSteps", "schoolId",
    "simulateNum", "speeds", "strides", "times", "userName",
)
POINT_ITEM_KEYS = (
    "isFence", "isMock", "point", "runMileage", "runStatus",
    "runStep", "runTime", "speed", "ts",
)


@dataclass
class RunSettings:
    school_host: str
    app_edition: str
    device_name: str
    sys_edition: str
    sys_version: str
    task_id: str
    split_count: int
    strides: float
    table_position_jitter_m: float
    table_duration_jitter_ratio: float
    table_cadence_jitter_spm: float
    legacy_uuid: bool
    profile: DeviceProfile
    raw_conf: configparser.ConfigParser

    @classmethod
    def from_file(cls, conf_path: Path) -> "RunSettings":
        if not conf_path.is_file():
            raise FileNotFoundError(f"配置文件不存在: {conf_path}")
        return cls.from_text(conf_path.read_text(encoding="utf-8-sig"))

    @classmethod
    def from_text(cls, text: str) -> "RunSettings":
        if not isinstance(text, str):
            raise TypeError("配置文本必须是字符串。")
        conf = configparser.ConfigParser(interpolation=None)
        try:
            conf.read_string(text.lstrip("\ufeff"))
        except configparser.Error:
            raise ValueError("配置文本无法解析。") from None
        sys_edition = conf.get("User", "sys_edition", fallback="")
        sys_version = conf.get("User", "sys_version", fallback="") or sys_edition
        legacy_uuid = conf.get("User", "legacy_uuid", fallback="").strip().lower() in (
            "1", "true", "yes", "y"
        )
        split_count = conf.getint("Run", "split_count", fallback=10)
        if split_count < 2:
            raise ValueError("split_count 必须大于等于 2")
        return cls(
            school_host=conf.get("Yun", "school_host", fallback=""),
            app_edition=conf.get("Yun", "app_edition", fallback=""),
            device_name=conf.get("User", "device_name", fallback=""),
            sys_edition=sys_edition,
            sys_version=sys_version,
            task_id=conf.get("Run", "task_id", fallback="").strip(),
            split_count=split_count,
            strides=conf.getfloat("Run", "strides", fallback=0.8),
            table_position_jitter_m=conf.getfloat("Run", "table_position_jitter_m", fallback=0.8),
            table_duration_jitter_ratio=conf.getfloat("Run", "table_duration_jitter_ratio", fallback=0.03),
            table_cadence_jitter_spm=conf.getfloat("Run", "table_cadence_jitter_spm", fallback=4.0),
            legacy_uuid=legacy_uuid,
            profile=profile_from_conf(conf),
            raw_conf=conf,
        )


def _normalize_point_item(point: dict, dropped_keys: set[str], emit: Callable[[str], None]) -> dict:
    for extra in point:
        if extra not in POINT_ITEM_KEYS and extra not in dropped_keys:
            dropped_keys.add(extra)
            emit(f"[轨迹规整] 已忽略非协议点字段（仅提示一次）: {extra!r}")

    def parse_num(val: Any, cast: type, field_name: str) -> int | float:
        try:
            num = float(val)
        except (TypeError, ValueError) as exc:
            raise face_guard.FaceInputError(f"轨迹点字段 {field_name} 非数值（{val!r}）") from exc
        if not math.isfinite(num):
            raise face_guard.FaceInputError(f"轨迹点字段 {field_name} 非有限数（{val!r}）")
        return int(num) if cast is int else num

    speed_raw = point.get("speed", "0.0")
    speed = speed_raw if isinstance(speed_raw, str) else format(float(speed_raw), ".2f")
    return {
        "isFence": str(point.get("isFence", "Y")),
        "isMock": bool(point.get("isMock", False)),
        "point": str(point.get("point", "")),
        "runMileage": parse_num(point.get("runMileage", 0), float, "runMileage"),
        "runStatus": str(point.get("runStatus", "1")),
        "runStep": parse_num(point.get("runStep", 0), int, "runStep"),
        "runTime": parse_num(point.get("runTime", 0), int, "runTime"),
        "speed": speed,
        "ts": str(point.get("ts", "")),
    }


def build_split_payload(
    record_id: Any,
    user_name: Any,
    school_id: Any,
    points: List[dict],
    strides_cfg: float,
    dropped_keys: set[str],
    emit: Callable[[str], None],
) -> dict:
    """Construct a consistent batch upload payload for /run/splitPointCheating."""
    pts = [_normalize_point_item(p, dropped_keys, emit) for p in points]
    mileage = pts[-1]["runMileage"] - pts[0]["runMileage"]
    times = pts[-1]["runTime"] - pts[0]["runTime"]
    if mileage < 0:
        raise face_guard.FaceInputError(
            f"批内累计里程非单调递增（{pts[-1]['runMileage']} < {pts[0]['runMileage']}）"
        )
    if times < 0:
        raise face_guard.FaceInputError(
            f"批内累计时间非单调递增（{pts[-1]['runTime']} < {pts[0]['runTime']}）"
        )

    stride_m = float(strides_cfg or 0)
    if any(p["runStep"] != 0 for p in pts):
        step_number = pts[-1]["runStep"] - pts[0]["runStep"]
        if step_number < 0:
            raise face_guard.FaceInputError("批内累计步数回退，拒绝上传")
    elif stride_m > 0:
        for pt in pts:
            pt["runStep"] = math.floor(pt["runMileage"] / stride_m + 0.5)
        step_number = pts[-1]["runStep"] - pts[0]["runStep"]
    else:
        raise face_guard.FaceInputError("轨迹缺少步数且未配置有效步幅 strides，无法计算步数")

    minutes = times / 60.0
    speeds = minutes / (mileage / 1000.0) if (times > 0 and mileage > 10.0) else 0.0
    run_steps = step_number / minutes if minutes != 0 else 0.0
    strides_val = (mileage / step_number) if step_number != 0 else 0.0

    body = {
        "StepNumber": step_number,
        "a": 0,
        "b": None,
        "c": None,
        "cardPointList": pts,
        "crsRunRecordId": str(record_id),
        "mileage": mileage,
        "orientationNum": 0,
        "runSteps": run_steps,
        "schoolId": str(school_id),
        "simulateNum": 0,
        "speeds": speeds,
        "strides": strides_val,
        "times": times,
        "userName": str(user_name),
    }
    assert tuple(body) == SPLIT_BODY_KEYS
    return body


def _normalize_manage_list(manage_list: Optional[List[dict]]) -> List[dict]:
    items = []
    for entry in manage_list or []:
        items.append({
            "point": str(entry.get("point", "")),
            "marked": str(entry.get("marked", "")),
            "index": int(float(entry.get("index", 0))),
        })
    return items


def build_finish_payload(
    *,
    settings: RunSettings,
    record_mileage_km: float,
    recode_cadence: float,
    recode_pace: float,
    recode_dislikes: int,
    manage_list: Optional[List[dict]],
    ra_run_area: Any,
    ra_id: Any,
    ra_type: Any,
    record_id: Any,
    duration_s: float,
    record_start_time: Any,
) -> dict:
    """Build the ordered finish / isStandard request payload."""
    body: Dict[str, Any] = {}
    ml = _normalize_manage_list(manage_list)
    if ml:
        body["manageList"] = ml
    sys_ver = str(settings.sys_version or settings.sys_edition or "")
    sys_edition_str = sys_ver if (not sys_ver or sys_ver.startswith("Android_")) else "Android_" + sys_ver
    body["recordMileage"] = format(float(record_mileage_km), ".2f")
    body["recodeCadence"] = str(int(float(recode_cadence)))
    body["recodePace"] = format(float(recode_pace), ".2f")
    body["deviceName"] = str(settings.device_name or "")
    body["sysEdition"] = sys_edition_str
    body["appEdition"] = str(settings.app_edition or "")
    body["raIsStartPoint"] = "Y"
    body["raIsEndPoint"] = "Y"
    body["raRunArea"] = str(ra_run_area)
    body["recodeDislikes"] = str(int(float(recode_dislikes)))
    body["raId"] = str(ra_id)
    body["raType"] = str(ra_type)
    body["id"] = str(record_id)
    body["duration"] = str(int(round(float(duration_s))))
    body["recordStartTime"] = str(record_start_time)
    body["remake"] = "0|{}"
    return body


def select_task_from_home(home_obj: dict, task_id: str) -> dict:
    rows = (home_obj.get("data") or {}).get("cralist") or []
    if not rows:
        raise BusinessException(home_obj.get("code"), "暂无可用的跑步任务，请在工作台重新读取任务。", home_obj)
    requested = str(task_id or "").strip()
    if not requested:
        raise ValueError("未指定明确的跑步任务 ID。")
    for row in rows:
        if str(row.get("id")) == requested:
            return row
    raise ValueError("所选跑步任务当前不可用，请在工作台重新读取并选择任务。")


class WorkoutSession:
    """Manages one complete workout run lifecycle (preflight -> start -> split -> finish)."""

    def __init__(
        self,
        settings: RunSettings,
        client: SportsApiClient,
        *,
        task_id: str,
        face_runner: Optional[face_guard.FaceRunner] = None,
        checkpoint_source: str = checkpoint.HOME_ENDPOINT,
        expected_fingerprint: Optional[str] = None,
        emit: Callable[[str], None] = print,
        emit_event: Callable[[dict], None] = run_events.emit_event,
    ):
        self.settings = settings
        self.client = client
        self.checkpoint_source = checkpoint_source
        self.expected_fingerprint = expected_fingerprint.strip() if expected_fingerprint else None
        self.face_runner = face_runner
        self.emit = emit
        self.emit_event = emit_event
        self._offline_fixture_mode = (
            checkpoint_source == "offline_fixture"
            and isinstance(getattr(client, "transport", None), FakeTransport)
        )
        if checkpoint_source == "offline_fixture" and not self._offline_fixture_mode:
            raise checkpoint.CheckpointValidationError("离线检查仅允许配合本地模拟传输执行。")

        self.task_id = str(task_id or "").strip()
        self.checkpoint_task: Optional[dict] = None
        self._route_check: Optional[dict] = None
        self._final_result: Optional[str] = None
        if self._offline_fixture_mode:
            home_obj = self.client.post_json("/run/getHomeRunInfo", "", raise_on_business_code=True)
            self._load_task_row(select_task_from_home(home_obj, task_id))

        self._route_data: Optional[dict] = None
        self._started = False
        self._start_attempted = False
        self.crs_run_record_id: Any = None
        self.record_start_time: Any = None
        self.user_name: Any = None
        self.face_time: Optional[int] = None
        self.random_list: Optional[list] = None
        self._face_trigger: Optional[face_guard.WindowTrigger] = None
        self._face_block: Optional[str] = None
        self._max_mileage_m = 0
        self._last_confirmed_mileage_m: Optional[int] = None
        self._pending_tail_points: List[dict] = []
        self._dropped_point_keys: set[str] = set()

    def validate_route(self, route_obj: dict, *, offline_checkpoint_task: Optional[dict] = None) -> dict:
        validate_route_data(route_obj, split_count=self.settings.split_count, strides=self.settings.strides)
        self._route_data = copy.deepcopy(route_obj)
        if self._offline_fixture_mode:
            task = offline_checkpoint_task
            if task is None:
                return {"ok": None, "reason": "没有缓存的任务规则。"}
            if not task.get("rule_known") or not task.get("distance_range_known"):
                return {"ok": None, "reason": "当前任务的打卡规则或里程范围不完整。"}
            return checkpoint.validate_route(task, self._route_data)
        if self.checkpoint_task is None:
            return {"ok": None, "reason": "启动前将按最新任务规则复核。"}
        check = checkpoint.validate_route(self.checkpoint_task, self._route_data)
        if not check["ok"]:
            raise checkpoint.CheckpointValidationError("踩点预检未通过：" + str(check["reason"]))
        self.emit(
            f"[踩点预检] 通过：已覆盖 {check['observed_count']} 个打卡点，"
            f"命中半径 < {self.checkpoint_task['radius_m']} m。"
        )
        return check

    def _load_task_row(self, task_row: dict, normalized_task: Optional[dict] = None) -> None:
        self.task_id = str(task_row.get("id"))
        self.checkpoint_task = normalized_task or checkpoint.normalize_task(
            task_row, source=self.checkpoint_source
        )
        face_flag = str(task_row.get("runFaceStatus") or "").strip().upper()
        self.run_face_status = "Y" if face_flag == "Y" else "N"
        if self.run_face_status == "Y" and self.face_runner is None:
            raise FaceRequiredError(
                "当前跑步任务要求人脸核验（runFaceStatus=Y），但尚未准备人脸照片。"
                "请先在「人脸照片」页面处理并开启人脸核验。"
            )
        self.ra_type = task_row["raType"]
        self.ra_id = task_row["id"]
        self.school_id = task_row["schoolId"]
        self.ra_run_area = task_row["raRunArea"]

    def _phase(self, phase: str) -> None:
        self.emit_event(run_events.phase_event(phase))

    def _result(self, result: str) -> None:
        if self._final_result is None:
            self._final_result = result
            self.emit_event(run_events.result_event(result))

    def _prestart_checkpoint_gate(self) -> None:
        if self._route_data is None:
            raise checkpoint.CheckpointValidationError("启动前未加载路线数据。")
        if self._offline_fixture_mode:
            return

        try:
            home_obj = self.client.post_json("/run/getHomeRunInfo", "", raise_on_business_code=True)
        except Exception:
            raise checkpoint.CheckpointFetchError("无法读取当前跑步任务，跑步未启动。") from None
        if not isinstance(home_obj, dict) or str(home_obj.get("code")) != "200":
            raise checkpoint.CheckpointFetchError("无法读取当前跑步任务，跑步未启动。")
        fresh = checkpoint.select_task_row(home_obj, self.task_id, source=self.checkpoint_source)
        if not fresh.get("rule_known"):
            raise checkpoint.CheckpointValidationError(
                "启动前无法验证任务踩点规则：" + str(fresh.get("reason") or "规则未知")
            )
        task_row = select_task_from_home(home_obj, self.task_id)
        self._load_task_row(task_row, normalized_task=fresh)
        if self.expected_fingerprint and fresh.get("fingerprint") != self.expected_fingerprint:
            raise checkpoint.CheckpointValidationError(
                "任务规则与工作台预检指纹不一致，请重新更新打卡点并核对预览。"
            )
        check = checkpoint.validate_route(fresh, self._route_data)
        if not check["ok"]:
            raise checkpoint.CheckpointValidationError("启动前最终踩点复核未通过：" + str(check["reason"]))
        self.checkpoint_task = fresh
        self._route_check = check
        self.emit(
            f"[踩点预检] 通过：已覆盖 {check['observed_count']} 个打卡点，"
            f"命中半径 < {fresh['radius_m']} m。"
        )

    def start(self) -> None:
        if self._started or self._start_attempted:
            raise checkpoint.CheckpointValidationError("本次跑步已发起过开始请求，禁止重复创建记录。")
        self._prestart_checkpoint_gate()
        self._start_attempted = True
        self._phase("starting")
        payload = {
            "raRunArea": str(self.ra_run_area),
            "raType": str(self.ra_type),
            "raId": str(self.ra_id),
        }
        try:
            resp = self.client.post_json("/run/start", json.dumps(payload), raise_on_business_code=True)
        except BusinessException:
            self._result("rejected")
            raise
        except (HttpStatusException, DecodeException):
            self._result("unknown")
            raise
        self._started = True
        data = resp.get("data") or {}
        self.crs_run_record_id = data.get("id")
        self.record_start_time = data.get("recordStartTime")
        self.user_name = data.get("studentId")

        if str(data.get("canSport") or "").strip().upper() == "N":
            self._result("rejected")
            raise RunNotPermittedError(
                "服务端拒绝开始本次跑步（canSport=N）：" + str(data.get("warnContent", "")),
                record_id=self.crs_run_record_id,
                raw=data,
            )

        ft_raw = data.get("faceTime")
        try:
            self.face_time = int(ft_raw) if ft_raw not in (None, "") else None
        except (TypeError, ValueError):
            self.face_time = None
        if self.face_time is not None and self.face_time < face_guard.FACE_TIME_FLOOR_S:
            self.face_time = face_guard.FACE_TIME_FLOOR_S
        self.random_list = data.get("randomList")

        if self.run_face_status == "Y":
            if not self.random_list:
                raise FaceRequiredError("服务端要求人脸核验，但未下发触发距离列表。")
            if self.face_time is None:
                raise FaceRequiredError("服务端要求人脸核验，但未下发有效的窗口时长。")
            self._face_trigger = face_guard.WindowTrigger(
                face_guard.windows_from_random_list(self.crs_run_record_id, self.random_list)
            )
            self.emit(f"[任务开始] 已创建跑步记录（待触发人脸窗口 {len(self._face_trigger.windows)} 个）。")
        else:
            self.emit("[任务开始] 已创建跑步记录（当前任务无需人脸核验）。")

    def _face_guard(self, stage: str) -> None:
        if self._face_block:
            raise FaceRunStopError(f"无法继续『{stage}』：{self._face_block}")

    def _on_point_mileage(self, meters: float) -> None:
        self._max_mileage_m = max(self._max_mileage_m, int(meters))
        if self._face_block or self._face_trigger is None:
            return
        window = self._face_trigger.on_distance(meters / 1000.0)
        if window is None:
            return
        if self.face_runner is None:
            raise FaceRequiredError(f"触发人脸窗口 {window.id_str}，但未配置有效照片源。")
        window.voice_second = self.client.now()
        self.emit(f"[人脸核验] 到达触发里程 {meters / 1000.0:.3f} km，正在提交窗口 {window.id_str}...")
        outcome = self.face_runner.run_window(
            window,
            self.client,
            self.crs_run_record_id,
            session_terminated=lambda: bool(self._face_block),
            clock=self.client.mono,
            window_seconds=float(self.face_time or face_guard.FACE_TIME_FLOOR_S)
            + face_guard.WINDOW_LEAD_SECONDS,
        )
        self._face_trigger.in_flight = False
        if outcome.state == "success":
            self.emit("[人脸核验] 核验通过，继续执行路线。")
        elif outcome.state == "compare_failed":
            raise FaceRunStopError(
                f"人脸比对未通过（{outcome.msg or outcome.detail}）；已保留现场并中止自动提交。"
            )
        elif outcome.state == "expired":
            self._face_block = f"{outcome.msg or outcome.detail}（窗口超时，已阻断后续上传）"
            self.emit("[人脸停止] " + self._face_block)
        elif outcome.state == "session_terminated":
            self._face_block = "人脸核验会话已终止"
            self.emit("[人脸停止] " + self._face_block)
        else:
            raise FaceRunStopError(
                f"人脸上传未确认成功（{outcome.msg or outcome.detail}），请先核查服务端记录。"
            )

    def _verify_face_windows_complete(self) -> None:
        if self._face_trigger is None:
            return
        bad = self._face_trigger.incomplete_within(self._max_mileage_m)
        if bad:
            desc = "; ".join(
                f"{w.id_str}({w.window_m}m: show={w.is_show}, up={w.upload_success!r}, cmp={w.compare_success!r})"
                for w in bad
            )
            raise FaceRunStopError(
                f"经过里程 {self._max_mileage_m / 1000:.3f} km 内存在未完成人脸窗口（{desc}），拒绝发送 finish。"
            )

    def send_split_batch(self, points: List[dict]) -> None:
        self._face_guard("分段轨迹上传")
        body = build_split_payload(
            self.crs_run_record_id,
            self.user_name,
            self.school_id,
            points,
            self.settings.strides,
            self._dropped_point_keys,
            self.emit,
        )
        try:
            obj = self.client.post_json(
                "/run/splitPointCheating",
                raw_bytes=gzip_payload(json.dumps(body).encode("utf-8")),
                raise_on_business_code=True,
            )
        except BusinessException:
            self._result("rejected")
            raise
        except (HttpStatusException, DecodeException):
            self._result("unknown")
            raise
        self.emit("  [分段响应] " + json.dumps({"code": obj.get("code"), "msg": obj.get("msg")}, ensure_ascii=False))

    def _report_progress(
        self, uploaded: int, total: int, wait_s: float, *, phase: str = "uploading"
    ) -> None:
        point = self._route_data['data']['pointsList'][uploaded - 1]
        km_now = float(point['runMileage']) / 1000.0
        percent = uploaded * 100.0 / total
        self.emit(f"[进度] {uploaded}/{total} 点 ({percent:.1f}%) · {km_now:.2f} km · 等待 {wait_s:.2f} 秒")
        self.emit_event(run_events.progress_event(
            phase, uploaded, total, km_now, float(point["runTime"])
        ))

    def execute_route(self, route_obj: dict, *, offline_checkpoint_task: Optional[dict] = None) -> dict:
        self._phase("preflight")
        check = self.validate_route(route_obj, offline_checkpoint_task=offline_checkpoint_task)
        if not self._started:
            self.start()
            if self._route_check is not None:
                check = self._route_check
        self._phase("uploading")

        points_list = self._route_data["data"]["pointsList"]
        total_points = len(points_list)
        total_duration = float(self._route_data["data"]["duration"])
        split_size = self.settings.split_count
        batch: List[dict] = []
        uploaded = 0

        for idx, pt in enumerate(points_list, 1):
            point_copy = dict(pt)
            point_copy.update({
                "runStatus": "1",
                "speed": pt.get("speed", "0.0"),
                "isFence": "Y",
                "isMock": False,
                "runMileage": pt["runMileage"],
                "runTime": pt["runTime"],
                "ts": str(self.client.now()),
            })
            batch.append(point_copy)
            if len(batch) == split_size:
                self._face_guard("轨迹分段上传")
                self.send_split_batch(batch)
                uploaded += len(batch)
                self._last_confirmed_mileage_m = int(float(batch[-1]["runMileage"]))
                sleep_s = total_duration / total_points * split_size
                self._report_progress(uploaded, total_points, sleep_s)
                for item in batch:
                    self._on_point_mileage(float(item["runMileage"]))
                self.client.sleep(sleep_s)
                batch = []

        if batch:
            self._pending_tail_points = batch
            for item in batch:
                self._on_point_mileage(float(item["runMileage"]))
            self.emit(f"[尾段] 已暂存剩余 {len(batch)} 个轨迹点，将在达标检查后提交。")
        elif uploaded == total_points:
            self._phase("trajectory_uploaded")
        return check

    def _check_is_standard(self, finish_body: dict) -> dict:
        try:
            obj = self.client.post_json(
                "/run/isStandard",
                json.dumps(finish_body),
                raise_on_business_code=True,
            )
        except (HttpStatusException, DecodeException, BusinessException) as exc:
            self.emit(f"[达标检查] 状态检查未通过（{type(exc).__name__}），已中止尾段与结束提交。")
            if isinstance(exc, BusinessException):
                self._result("rejected")
            else:
                self._result("unknown")
            raise
        data = obj.get("data")
        if not isinstance(data, dict):
            self._result("unknown")
            raise DecodeException("/run/isStandard 缺少 data 对象，已中止结束提交")
        self.emit(
            f"[达标检查] isStandard={data.get('isStandard')!r} "
            f"isCheat={data.get('isCheat')!r} msg={data.get('msg')!r}"
        )
        if data.get("isCheat") == "Y":
            self._result("rejected")
            raise FaceRunStopError("服务端返回 isCheat=Y，已停止自动提交，不发送尾段和 finish。")
        if data.get("isStandard") != "Y":
            self._result("rejected")
            raise FaceRunStopError(
                f"服务端返回 isStandard={data.get('isStandard')!r}（未达标），已停止自动结束提交。"
            )
        return data

    def finish(self) -> None:
        self._face_guard("结束跑步")
        self._verify_face_windows_complete()
        data_section = self._route_data["data"]
        finish_body = build_finish_payload(
            settings=self.settings,
            record_mileage_km=data_section["recordMileage"],
            recode_cadence=data_section["recodeCadence"],
            recode_pace=data_section["recodePace"],
            recode_dislikes=data_section.get("recodeDislikes", 0),
            manage_list=data_section.get("manageList"),
            ra_run_area=self.ra_run_area,
            ra_id=self.ra_id,
            ra_type=self.ra_type,
            record_id=self.crs_run_record_id,
            duration_s=data_section["duration"],
            record_start_time=self.record_start_time,
        )
        self._phase("checking_finish")
        self._check_is_standard(finish_body)
        if self._pending_tail_points:
            self.emit(f"[结束链] 正在上传尾段 {len(self._pending_tail_points)} 个轨迹点...")
            self._face_guard("尾段轨迹上传")
            self.send_split_batch(self._pending_tail_points)
            self._last_confirmed_mileage_m = int(float(self._pending_tail_points[-1]["runMileage"]))
            self._pending_tail_points = []
            point_count = len(data_section['pointsList'])
            self._report_progress(point_count, point_count, 0, phase="trajectory_uploaded")
            self._phase("trajectory_uploaded")
        self._phase("finishing")
        self.emit("[结束链] 正在提交 finish 结束信号...")
        try:
            resp = self.client.post_json("/run/finish", json.dumps(finish_body), raise_on_business_code=True)
        except BusinessException:
            self._result("rejected")
            raise
        except (HttpStatusException, DecodeException):
            self._result("unknown")
            raise
        self.emit("  [结束响应] " + json.dumps(redact(resp), ensure_ascii=False))
        self.emit("[完成] 本次跑步结束请求已由服务端受理。")
        self._result("accepted")


def build_offline_responder(home_fixture: dict) -> Callable[[str, dict], dict]:
    hdata = home_fixture.get("data") or {}
    face_status = ""
    try:
        face_status = str(hdata["cralist"][0].get("runFaceStatus", "")).strip().upper()
    except (KeyError, IndexError, TypeError):
        pass
    face_windows = list(hdata.get("dry_face_windows") or []) if face_status == "Y" else []
    compare_status = str(hdata.get("dry_face_compare_status", "Y"))

    def responder(router: str, _envelope: dict) -> dict:
        if router.endswith("/run/getHomeRunInfo"):
            return home_fixture
        if router.endswith("/run/start"):
            return {
                "code": 200,
                "msg": "offline-check",
                "data": {
                    "recordStartTime": "2000-01-01 00:00:00",
                    "id": 900001,
                    "studentId": "OFFLINE_TEST",
                    "faceTime": 20 if face_windows else 0,
                    "randomList": list(face_windows),
                    "canSport": "Y",
                },
            }
        if router.endswith("/run/appFace/runFaceInfoComparison"):
            return {"code": 200, "msg": "offline-check", "data": {"status": compare_status, "msg": "ok"}}
        if router.endswith("/run/isStandard"):
            return {
                "code": 200,
                "msg": "offline-check",
                "data": {"isStandard": "Y", "isCheat": "N", "msg": "ok", "url": None, "list": []},
            }
        return {"code": 200, "msg": "offline-check", "data": None}

    return responder


def _load_route_from_args(
    args: argparse.Namespace,
    launcher_settings: Optional[dict],
    settings: RunSettings,
    emit: Callable[[str], None],
) -> dict:
    prepared = (launcher_settings or {}).get("prepared_route")
    if prepared:
        route_path = Path(prepared["path"])
        raw = route_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != prepared["sha256"]:
            raise ValueError("执行快照与工作台预览不一致，已停止执行。")
        emit(f"[本次路线] 使用工作台预览快照 {prepared['id']}（不再重复漂移）。")
        return json.loads(raw.decode("utf-8-sig"))

    if args.route_file:
        route_path = Path(args.route_file).expanduser().resolve()
        if not route_path.is_file():
            raise FileNotFoundError(f"指定的路线文件不存在: {route_path}")
        route_obj = json.loads(route_path.read_text(encoding="utf-8-sig"))
    elif args.task_path:
        folder = Path(args.task_path).expanduser().resolve()
        files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".json")
        if not files:
            raise ValueError(f"路线目录下没有 JSON 文件: {folder}")
        chosen = random.choice(files)
        emit(f"[本次路线] 已从目录选取：{chosen.name}")
        route_obj = json.loads(chosen.read_text(encoding="utf-8-sig"))
    else:
        raise ValueError("请从工作台生成预览后运行，或通过 --route-file / --task-path 指定路线。")

    if args.drift:
        route_obj = drift.add_drift(
            route_obj,
            max_offset_m=settings.table_position_jitter_m,
            duration_jitter_ratio=settings.table_duration_jitter_ratio,
            cadence_jitter_spm=settings.table_cadence_jitter_spm,
        )
        info = route_obj["data"].get("_randomization", {})
        emit(
            f"[随机微调] 最大偏移≤{info.get('actualMaxOffsetM', 0):.2f}m，"
            f"时长系数={info.get('durationFactor', 1):.4f}，步频={info.get('cadence', 0)}"
        )
    return route_obj


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="YunTrail 独立后端执行引擎")
    parser.add_argument("-f", "--config_path", default=None, help="config.ini 路径")
    parser.add_argument("--config-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--settings", default=None, help="工作台生成的运行快照 settings.json 路径")
    parser.add_argument("--route-file", default=None, help="直接指定路线 JSON 文件路径")
    parser.add_argument("-t", "--task_path", default=None, help="个人路线目录路径")
    parser.add_argument("-d", "--drift", action="store_true", help="对未预处理路线施加平滑微调")
    parser.add_argument("--dry-run", "--dry_run", dest="dry_run", action="store_true", help="离线模拟检查")
    parser.add_argument("--dry-home", dest="dry_home", default=None, help="离线检查任务响应 fixture 路径")
    parser.add_argument("--dry-task-id", dest="dry_task_id", default="900001", help="离线检查任务 ID")
    parser.add_argument("--checkpoint-fingerprint", dest="checkpoint_fingerprint", default=None, help="任务规则指纹")
    parser.add_argument("--face-photo", dest="face_photo", default=None, help="人脸照片路径")
    parser.add_argument("--face-detection", dest="face_detection", default=None, help="人脸标注 JSON 路径")
    parser.add_argument("--face-mirror", dest="face_mirror", action="store_true", help="照片是否已水平镜像")
    return parser.parse_args(argv)


def _settings_from_stdin(stream: TextIO) -> RunSettings:
    line = stream.readline()
    if not line:
        raise ValueError("stdin 中缺少配置文本行。")
    try:
        text = json.loads(line)
    except json.JSONDecodeError:
        raise ValueError("stdin 首行不是有效的 JSON 配置文本。") from None
    if not isinstance(text, str):
        raise ValueError("stdin 首行必须是 JSON 字符串。")
    return RunSettings.from_text(text)


def run_cli(argv: Optional[List[str]] = None, emit: Callable[[str], None] = print) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    args = parse_args(argv)
    launcher_settings = None
    if args.settings:
        launcher_settings = json.loads(Path(args.settings).read_text(encoding="utf-8"))

    if args.config_stdin and args.config_path:
        raise ValueError("--config-stdin 与 --config_path 不能同时指定。")
    if args.config_stdin:
        settings = _settings_from_stdin(sys.stdin)
    else:
        conf_path = Path(args.config_path).expanduser().resolve() if args.config_path else (_CORE_DIR / "config.ini")
        settings = RunSettings.from_file(conf_path)
    route_obj = _load_route_from_args(args, launcher_settings, settings, emit)

    if args.dry_run:
        if not args.dry_home:
            raise FileNotFoundError("离线检查需要指定 --dry-home fixture 文件。")
        home_path = Path(args.dry_home).expanduser().resolve()
        fixture = json.loads(home_path.read_text(encoding="utf-8-sig"))
        prof = settings.profile
        fake = FakeTransport(
            build_offline_responder(fixture),
            sm2box=SM2Box(prof.public_key, prof.private_key),
            fixed_pair=((prof.cipherkey_encrypted, prof.cipherkey) if prof.cipherkey_encrypted else None),
            fallback_key_b64=prof.cipherkey or None,
        )
        client = SportsApiClient(
            prof,
            base_url=settings.school_host,
            transport=fake,
            rng=random.Random(20260911),
            sleep=lambda _s: None,
        )
        try:
            face_runner = face_guard.build_photo_face_runner(
                args.face_photo,
                args.face_detection,
                face_mirror=args.face_mirror,
                sleep=lambda _s: None,
            )
            session = WorkoutSession(
                settings,
                client,
                task_id=args.dry_task_id,
                face_runner=face_runner,
                checkpoint_source="offline_fixture",
                expected_fingerprint=args.checkpoint_fingerprint,
                emit=emit,
            )
            check_task = (session.checkpoint_task if launcher_settings is None else
                          launcher_settings.get("dry_checkpoint_task"))
            route_check = session.execute_route(route_obj, offline_checkpoint_task=check_task)
            session.finish()
        except (FaceRequiredError, face_guard.FaceInputError) as exc:
            emit("[dry-run 停止门] " + str(exc))
            return 2

        routers = [call["router"] for call in fake.calls]
        verified = sum(1 for call in fake.calls if call.get("envelope_verified"))
        undecodable = sum(1 for call in fake.calls if "_undecodable" in (call.get("business") or {}))
        result = "离线流程失败" if undecodable else "离线流程完成"
        emit(f"\n[{result}] 共构造 {len(routers)} 次模拟请求（未发生任何网络通信）。")
        emit("[请求链路] " + " -> ".join(routers))
        emit(f"[信封校验] 直接解密验证 {verified}/{len(routers)}；业务体异常 {undecodable} 个。")
        if undecodable:
            return 1
        if route_check["ok"] is None:
            emit(f"[路线规则未核对] {route_check['reason']}")
            return DRY_ROUTE_UNCHECKED
        rule_origin = "离线样例规则" if launcher_settings is None else "本地缓存规则"
        if not route_check["ok"]:
            emit(f"[路线规则未通过] 按{rule_origin}核对。{route_check['reason']}")
            return DRY_ROUTE_REJECTED
        emit(f"[路线规则通过] 按{rule_origin}核对。{route_check['reason']}")
        return 0

    if not settings.profile.token:
        raise ValueError("config.ini 中缺少 token，请先在工作台「账号与学校」保存账号资料。")
    task_id = str((launcher_settings or {}).get("selected_task_id") or settings.task_id).strip()
    if not task_id:
        raise ValueError("尚未选定跑步任务 ID，请先在工作台选择任务。")
    try:
        require_school_transport(settings.school_host, allow_http=True)
    except InsecureTransportError as exc:
        emit("[失败] " + str(exc))
        return 1

    emit(f"[账号摘要] Token={mask_secret(settings.profile.token)} · Device={settings.profile.device_id} · Model={settings.profile.device_name}")
    client = SportsApiClient(
        settings.profile,
        base_url=settings.school_host,
        legacy_uuid=settings.legacy_uuid,
    )
    session: Optional[WorkoutSession] = None
    try:
        face_runner = face_guard.build_photo_face_runner(
            args.face_photo,
            args.face_detection,
            face_mirror=args.face_mirror,
        )
        session = WorkoutSession(
            settings,
            client,
            task_id=task_id,
            face_runner=face_runner,
            checkpoint_source=checkpoint.HOME_ENDPOINT,
            expected_fingerprint=args.checkpoint_fingerprint,
            emit=emit,
        )
        session.execute_route(route_obj)
        session.finish()
        return 0
    except RunNotPermittedError as exc:
        rid = f"（recordId={exc.record_id}）" if exc.record_id else ""
        emit(f"[业务拒绝] {exc}{rid}")
        return 1
    except (FaceRunStopError, face_guard.FaceInputError) as exc:
        emit("[人脸停止] " + str(exc))
        return 1
    except FaceRequiredError as exc:
        emit("[停止] " + str(exc))
        return 1
    except (checkpoint.CheckpointFetchError, checkpoint.CheckpointValidationError) as exc:
        emit("[踩点预检拒绝] " + str(exc))
        return 2
    except BusinessException as exc:
        rid = getattr(session, "crs_run_record_id", None)
        pos = getattr(session, "_last_confirmed_mileage_m", None)
        pos_s = f"最后确认里程≈{pos / 1000:.3f}km" if isinstance(pos, int) else "尚无已确认批次"
        emit(f"[业务拒绝] {exc}")
        emit(f"[业务拒绝] 已中止后续上传与 finish。recordId={rid!r}，{pos_s}。")
        return 1
    except (HttpStatusException, DecodeException) as exc:
        rid = getattr(session, "crs_run_record_id", None)
        pos = getattr(session, "_last_confirmed_mileage_m", None)
        pos_s = f"最后确认里程≈{pos / 1000:.3f}km" if isinstance(pos, int) else "尚无已确认批次"
        emit(f"[失败] {exc}")
        emit(f"[失败] 网络结果未知，已停止自动重发。recordId={rid!r}，{pos_s}。")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_cli())
