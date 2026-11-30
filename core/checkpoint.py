"""Checkpoint rule normalization and pre-run route validation."""
from __future__ import annotations

import configparser
from datetime import datetime, timezone
import hashlib
import json
import math
from typing import Any

from core.protocol import SportsApiClient, profile_from_conf

HOME_ENDPOINT = "/run/getHomeRunInfo data.cralist"
RULE_CONTRACT_REF = "running-task-contract-v3.6.7"


class CheckpointFetchError(ValueError):
    """Raised when the current running task rules cannot be retrieved."""


class CheckpointValidationError(ValueError):
    """Raised when the route fails mandatory checkpoint or mileage rules."""


def _utc_timestamp(value: str | None = None) -> str:
    if value:
        return str(value)
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _exact_int(value: Any) -> int | None:
    num = _finite_number(value)
    if num is None or int(num) != num:
        return None
    return int(num)


def _parse_checkpoint_coords(value: Any) -> list[list[float]] | None:
    if not isinstance(value, str) or not value.strip():
        return None
    points: list[list[float]] = []
    for raw_pair in value.split("|"):
        parts = raw_pair.split(",")
        if len(parts) != 2:
            return None
        lon, lat = (_finite_number(p.strip()) for p in parts)
        if lon is None or lat is None or not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
            return None
        points.append([lon, lat])
    return points or None


def _yes_flag(value: Any) -> bool:
    return str(value or "").strip().upper() == "Y"


def _compute_rule_fingerprint(task: dict[str, Any]) -> str:
    payload = {
        key: task.get(key)
        for key in (
            "task_id", "task_type", "points", "radius_m", "radius_known",
            "rule_known", "required_count", "count_rule", "coverage_policy",
            "local_required_count", "order_rule", "start_point_required",
            "end_point_required", "min_km", "max_km",
        )
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _with_fingerprint(task: dict[str, Any]) -> dict[str, Any]:
    task["fingerprint"] = _compute_rule_fingerprint(task)
    return task


def unavailable_task(
    task_id: Any,
    reason: str,
    *,
    source: str = HOME_ENDPOINT,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    """Return an explicit unavailable task descriptor."""
    task = {
        "task_id": str(task_id).strip() if task_id is not None else "",
        "task_type": None,
        "points": [],
        "candidate_count": 0,
        "radius_m": None,
        "radius_known": False,
        "rule_known": False,
        "status": "unavailable",
        "reason": reason,
        "source": {"endpoint": source, "contract": RULE_CONTRACT_REF},
        "min_km": None,
        "max_km": None,
        "distance_range_known": False,
        "required_count": None,
        "count_rule": "unknown",
        "coverage_policy": "unknown",
        "local_required_count": None,
        "order_rule": "unknown",
        "start_point_required": None,
        "end_point_required": None,
        "fetched_at": _utc_timestamp(fetched_at),
    }
    return _with_fingerprint(task)


def normalize_task(
    row: dict[str, Any],
    fetched_at: str | None = None,
    source: str = HOME_ENDPOINT,
) -> dict[str, Any]:
    """Normalize a single task item from cralist into a deterministic rule record."""
    if not isinstance(row, dict):
        return unavailable_task("", "当前跑步任务格式无效。", source=source, fetched_at=fetched_at)

    task_id_raw = row.get("id")
    task_id = "" if task_id_raw is None else str(task_id_raw).strip()
    points = _parse_checkpoint_coords(row.get("points"))
    radius_raw = _finite_number(row.get("cardRange"))
    radius_m = radius_raw if radius_raw is not None and radius_raw > 0 else None
    min_km = _finite_number(row.get("raSingleMileageMin"))
    max_km = _finite_number(row.get("raSingleMileageMax"))
    task_type = str(row.get("raType") or "").strip().upper()
    dislikes = _exact_int(row.get("raDislikes"))
    ra_min_dislikes = _exact_int(row.get("raMinDislikes"))
    order_flag = _yes_flag(row.get("raIsOrderSign"))
    start_required = _yes_flag(row.get("raIsStartPoint"))
    end_required = _yes_flag(row.get("raIsEndPoint"))

    reasons: list[str] = []
    if not task_id:
        reasons.append("服务器任务缺少 id。")
    if points is None:
        reasons.append("服务器任务没有可解析的 points 坐标。")
        points = []
    if radius_m is None:
        reasons.append("服务器任务没有有效的 cardRange 半径；不使用猜测值。")

    distance_range_known = min_km is not None and max_km is not None and min_km <= max_km
    required_count: int | None = None
    count_rule = "unknown"
    coverage_policy = "unknown"
    local_required_count: int | None = None
    order_rule = "unknown"

    if task_type == "T1" and points:
        required_count = len(points)
        count_rule = "all_task_points"
        coverage_policy = "all_candidates"
        local_required_count = len(points)
        order_rule = "ordered" if order_flag else "unordered"
    elif task_type == "T3" and points:
        coverage_policy = "all_candidates"
        local_required_count = len(points)
        order_rule = "unordered"
        if dislikes is None or dislikes < 0:
            reasons.append("T3 缺少有效的 raDislikes；官方踩点数量未知。")
        else:
            selected_count = dislikes if dislikes > 0 else 1
            required_count = min(len(points), selected_count)
            count_rule = "random_unique_subset_from_raDislikes"
    elif task_type == "T0":
        if ra_min_dislikes is not None:
            reasons.append("T0 的 raMinDislikes 是智能标记计数，不是可验证的地理踩点数。")
        else:
            reasons.append("T0 踩点计数语义无法从当前任务字段验证。")
    elif task_type == "T4" and points:
        reasons.append("T4 的随机踩点顺序无法在启动前确定。")
    else:
        reasons.append("当前 raType 的踩点数量或顺序规则尚未验证。")

    if not points:
        reasons.append("当前任务没有踩点候选。")

    if not task_id:
        status = "unavailable"
    elif source == "offline_fixture" and not reasons:
        status = "fixture"
    else:
        status = "ready" if not reasons else "unknown"

    task = {
        "task_id": task_id,
        "task_type": task_type or None,
        "points": points,
        "candidate_count": len(points),
        "radius_m": radius_m,
        "radius_known": radius_m is not None,
        "rule_known": not reasons,
        "distance_range_known": distance_range_known,
        "is_live": source != "offline_fixture",
        "status": status,
        "reason": "踩点规则已识别。" if not reasons else " ".join(dict.fromkeys(reasons)),
        "source": {
            "endpoint": source,
            "fields": [
                "id", "raType", "points", "cardRange", "raDislikes",
                "raMinDislikes", "raIsOrderSign", "raIsStartPoint",
                "raIsEndPoint", "raSingleMileageMin", "raSingleMileageMax",
            ],
            "contract": RULE_CONTRACT_REF,
        },
        "min_km": min_km,
        "max_km": max_km,
        "required_count": required_count,
        "count_rule": count_rule,
        "coverage_policy": coverage_policy,
        "local_required_count": local_required_count,
        "order_rule": order_rule,
        "start_point_required": start_required,
        "end_point_required": end_required,
        "fetched_at": _utc_timestamp(fetched_at),
    }
    return _with_fingerprint(task)


def select_task_row(
    result: Any,
    task_id: Any,
    fetched_at: str | None = None,
    source: str = HOME_ENDPOINT,
) -> dict[str, Any]:
    requested = "" if task_id is None else str(task_id).strip()
    if not requested:
        return unavailable_task("", "未选定明确的跑步任务 ID。", source=source, fetched_at=fetched_at)
    if not isinstance(result, dict):
        return unavailable_task(requested, "当前任务响应格式无效。", source=source, fetched_at=fetched_at)
    data = result.get("data")
    rows = data.get("cralist") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return unavailable_task(requested, "当前任务响应缺少 cralist。", source=source, fetched_at=fetched_at)
    for row in rows:
        if isinstance(row, dict) and row.get("id") is not None and str(row.get("id")).strip() == requested:
            return normalize_task(row, fetched_at=fetched_at, source=source)
    return unavailable_task(requested, "所选跑步任务已不可用，未改用其他任务。", source=source, fetched_at=fetched_at)


def fetch_task(
    client: Any,
    task_id: Any,
    fetched_at: str | None = None,
    source: str = HOME_ENDPOINT,
) -> dict[str, Any]:
    """Fetch and normalize the specified task via an API client."""
    if not str(task_id or "").strip():
        return unavailable_task(task_id, "未选定明确的跑步任务 ID。", source=source, fetched_at=fetched_at)
    try:
        result = client.post_json("/run/getHomeRunInfo", "", raise_on_business_code=True)
    except Exception:
        raise CheckpointFetchError("无法读取当前跑步任务，跑步未启动。") from None
    if not isinstance(result, dict) or str(result.get("code")) != "200":
        raise CheckpointFetchError("无法读取当前跑步任务，跑步未启动。")
    return select_task_row(result, task_id, fetched_at=fetched_at, source=source)


def fetch_current_task(config_text: str, task_id: Any, transport: Any = None) -> dict[str, Any]:
    """Build a protocol client from INI text and fetch the selected task."""
    if not str(task_id or "").strip():
        return unavailable_task(task_id, "未选定明确的跑步任务 ID。")
    try:
        conf = configparser.ConfigParser(interpolation=None)
        conf.read_string(config_text)
        client = SportsApiClient(
            profile_from_conf(conf),
            base_url=conf.get("Yun", "school_host"),
            transport=transport,
            timeout=(5, 18),
        )
    except Exception:
        raise CheckpointFetchError("当前账号配置无法读取；跑步未启动。") from None
    return fetch_task(client, task_id)


def _spherical_distance_m(first: list[float], second: list[float]) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (first[0], first[1], second[0], second[1]))
    h = math.sin((lat2 - lat1) / 2.0) ** 2
    h += math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2.0) ** 2
    return 12_742_000.0 * math.asin(min(1.0, math.sqrt(h)))


def _extract_route_samples(
    route: Any,
) -> tuple[list[list[float]], float | None, bool, list[float] | None]:
    declared_km: float | None = None
    has_declared_mileage = False
    point_mileages: list[float] | None = None
    raw_points = route
    if isinstance(route, dict):
        data = route.get("data") if isinstance(route.get("data"), dict) else route
        raw_points = data.get("pointsList")
        if "recordMileage" in data:
            has_declared_mileage = True
            declared_km = _finite_number(data.get("recordMileage"))
    if not isinstance(raw_points, list):
        raise ValueError("路线缺少最终 pointsList 采样点。")

    coords: list[list[float]] = []
    mileages_seen = False
    mileages_complete = True
    parsed_mileages: list[float] = []

    for item in raw_points:
        coord_raw = item
        if isinstance(item, dict):
            if "runMileage" in item:
                mileages_seen = True
                m = _finite_number(item.get("runMileage"))
                if m is None or m < 0:
                    raise ValueError("路线含有无效的逐点累计里程。")
                parsed_mileages.append(m)
            else:
                mileages_complete = False
            coord_raw = item.get("point")
        elif mileages_seen:
            mileages_complete = False

        if isinstance(coord_raw, str):
            parts = coord_raw.split(",")
            if len(parts) != 2:
                raise ValueError("路线含有无法解析的采样坐标。")
            lon, lat = (_finite_number(p.strip()) for p in parts)
        elif isinstance(coord_raw, (list, tuple)) and len(coord_raw) == 2:
            lon, lat = _finite_number(coord_raw[0]), _finite_number(coord_raw[1])
        else:
            raise ValueError("路线含有无法解析的采样坐标。")

        if lon is None or lat is None or not -180.0 <= lon <= 180.0 or not -90.0 <= lat <= 90.0:
            raise ValueError("路线含有无效的采样坐标。")
        coords.append([lon, lat])

    if len(coords) < 2:
        raise ValueError("路线至少需要两个最终采样点。")
    if mileages_seen and (not mileages_complete or len(parsed_mileages) != len(coords)):
        raise ValueError("路线逐点累计里程字段不完整。")
    if mileages_seen:
        point_mileages = parsed_mileages
    return coords, declared_km, has_declared_mileage, point_mileages


def _check_manage_list(
    route: Any,
    checkpoints: list[list[float]],
    point_results: list[dict[str, Any]],
) -> str | None:
    if not isinstance(route, dict):
        return None
    data = route.get("data") if isinstance(route.get("data"), dict) else route
    if not isinstance(data, dict) or "manageList" not in data or data.get("manageList") is None:
        return None
    manage_list = data.get("manageList")
    if not isinstance(manage_list, list):
        return "路线 manageList 格式无效，无法验证已标记的官方踩点。"
    for idx, item in enumerate(manage_list):
        if not isinstance(item, dict):
            return f"路线 manageList 第 {idx + 1} 项格式无效，无法验证已标记的官方踩点。"
        if str(item.get("marked") or "").strip().upper() != "Y":
            continue
        parsed = _parse_checkpoint_coords(item.get("point"))
        if parsed is None or len(parsed) != 1:
            return f"路线 manageList 第 {idx + 1} 个标记点坐标无效。"
        errors = [
            max(abs(parsed[0][0] - cp[0]), abs(parsed[0][1] - cp[1]))
            for cp in checkpoints
        ]
        cp_idx = min(range(len(errors)), key=errors.__getitem__)
        if errors[cp_idx] > 1e-7:
            return f"路线 manageList 第 {idx + 1} 个 marked=Y 坐标无法映射到当前服务器官方踩点。"
        if not point_results[cp_idx]["ok"]:
            return f"路线 manageList 第 {idx + 1} 个 marked=Y 官方踩点未被最终采样路线覆盖。"
    return None


def validate_route(task: dict[str, Any], route_json_or_coords: Any) -> dict[str, Any]:
    """Validate final route coordinates, mileage, and checkpoint hits against task rules."""
    result: dict[str, Any] = {
        "ok": False,
        "reason": "踩点规则尚未验证，拒绝启动。",
        "task_id": task.get("task_id") if isinstance(task, dict) else None,
        "fingerprint": task.get("fingerprint") if isinstance(task, dict) else None,
        "rule_known": bool(task.get("rule_known")) if isinstance(task, dict) else False,
        "radius_known": bool(task.get("radius_known")) if isinstance(task, dict) else False,
        "required_count": task.get("required_count") if isinstance(task, dict) else None,
        "local_required_count": task.get("local_required_count") if isinstance(task, dict) else None,
        "coverage_policy": task.get("coverage_policy") if isinstance(task, dict) else "unknown",
        "observed_count": 0,
        "route_point_count": 0,
        "geometry_km": None,
        "declared_km": None,
        "mileage_tolerance_km": None,
        "start_point_ok": None,
        "end_point_ok": None,
        "order_ok": None,
        "point_results": [],
    }
    if not isinstance(task, dict) or not task.get("rule_known"):
        if isinstance(task, dict):
            result["reason"] = str(task.get("reason") or result["reason"])
        return result

    try:
        route_points, declared_km, has_declared_mileage, point_mileages = _extract_route_samples(route_json_or_coords)
    except ValueError as exc:
        result["reason"] = str(exc)
        return result

    result["route_point_count"] = len(route_points)
    cumulative_m = [0.0]
    for prev, cur in zip(route_points, route_points[1:]):
        cumulative_m.append(cumulative_m[-1] + _spherical_distance_m(prev, cur))

    geometry_km = cumulative_m[-1] / 1000.0
    result["geometry_km"] = round(geometry_km, 6)
    if geometry_km <= 0.0:
        result["reason"] = "路线几何里程为零，无法验证任务里程范围。"
        return result

    min_km, max_km = task.get("min_km"), task.get("max_km")
    if (
        not task.get("distance_range_known")
        or isinstance(min_km, bool)
        or not isinstance(min_km, (int, float))
        or isinstance(max_km, bool)
        or not isinstance(max_km, (int, float))
        or not math.isfinite(min_km)
        or not math.isfinite(max_km)
        or min_km > max_km
    ):
        result["reason"] = "当前服务器任务缺少有效的单次里程范围，无法验证最终路线里程。"
        return result

    if not has_declared_mileage or declared_km is None or declared_km <= 0:
        result["reason"] = "路线缺少有效的 recordMileage，无法确认实际提交里程。"
        return result
    result["declared_km"] = round(declared_km, 6)

    tolerance_km = max(0.005, geometry_km * 0.01)
    result["mileage_tolerance_km"] = round(tolerance_km, 6)
    if abs(declared_km - geometry_km) > tolerance_km:
        result["reason"] = "路线声明里程与最终采样点几何里程不一致。"
        return result

    if point_mileages is not None:
        if any(a > b for a, b in zip(point_mileages, point_mileages[1:])):
            result["reason"] = "路线逐点累计里程不是单调递增的。"
            return result
        if any(
            abs(m / 1000.0 - dist_m / 1000.0) > max(0.005, dist_m / 100_000.0)
            for m, dist_m in zip(point_mileages, cumulative_m)
        ):
            result["reason"] = "路线逐点累计里程与最终采样点几何里程不一致。"
            return result

    if not min_km <= geometry_km <= max_km:
        result["reason"] = "最终采样点几何里程不在当前服务器任务范围内。"
        return result
    if not min_km <= declared_km <= max_km:
        result["reason"] = "路线声明里程不在当前服务器任务范围内。"
        return result

    checkpoints = task.get("points")
    radius_m = task.get("radius_m")
    if (
        not isinstance(checkpoints, list)
        or not checkpoints
        or isinstance(radius_m, bool)
        or not isinstance(radius_m, (int, float))
        or radius_m <= 0
    ):
        result["reason"] = "服务器踩点坐标或 cardRange 半径无效；不使用猜测值。"
        return result

    point_results: list[dict[str, Any]] = []
    hit_indices: list[list[int]] = []
    for idx, cp in enumerate(checkpoints):
        distances = [_spherical_distance_m(sample, cp) for sample in route_points]
        nearest_idx = min(range(len(distances)), key=distances.__getitem__)
        hits = [s_idx for s_idx, dist in enumerate(distances) if dist < radius_m]
        hit_indices.append(hits)
        point_results.append({
            "index": idx,
            "nearest_index": nearest_idx,
            "distance_m": round(distances[nearest_idx], 3),
            "ok": bool(hits),
            "rule": "distance_m < radius_m",
        })

    observed = sum(1 for item in point_results if item["ok"])
    result["point_results"] = point_results
    result["observed_count"] = observed

    manage_err = _check_manage_list(route_json_or_coords, checkpoints, point_results)
    if manage_err:
        result["reason"] = manage_err
        return result

    result["start_point_ok"] = bool(point_results[0]["ok"])
    result["end_point_ok"] = bool(point_results[-1]["ok"])
    if task.get("start_point_required") and not result["start_point_ok"]:
        result["reason"] = "服务器要求覆盖首个起点踩点，但最终采样点未覆盖该点。"
        return result
    if task.get("end_point_required") and not result["end_point_ok"]:
        result["reason"] = "服务器要求覆盖末个终点踩点，但最终采样点未覆盖该点。"
        return result

    target_count = task.get("local_required_count")
    if isinstance(target_count, bool) or not isinstance(target_count, int) or target_count < 1:
        result["reason"] = "本地踩点覆盖数量未知，拒绝启动。"
        return result
    if observed < target_count:
        result["reason"] = f"路线只覆盖 {observed}/{target_count} 个需检查的官方踩点。"
        return result

    order_rule = task.get("order_rule")
    if order_rule == "ordered":
        previous = -1
        for hits in hit_indices:
            hit = next((cand for cand in hits if cand >= previous), None)
            if hit is None:
                result["order_ok"] = False
                result["reason"] = "最终采样点未按服务器要求的踩点顺序覆盖全部 checkpoints。"
                return result
            previous = hit
        result["order_ok"] = True
    elif order_rule == "unordered":
        result["order_ok"] = True
    else:
        result["reason"] = "踩点顺序规则未知，拒绝启动。"
        return result

    result["ok"] = True
    result["reason"] = "最终采样点满足已验证的里程范围、踩点半径、数量和顺序规则。"
    return result


def require_valid_route(task: dict[str, Any], route_json_or_coords: Any) -> dict[str, Any]:
    """Validate route and raise CheckpointValidationError on failure."""
    check = validate_route(task, route_json_or_coords)
    if not check["ok"]:
        raise CheckpointValidationError("踩点预检未通过：" + check["reason"])
    return check
