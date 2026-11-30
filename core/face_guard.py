"""Local photo face-verification pipeline, framing quality gate, and retry state machine."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.protocol import (
    BusinessException,
    DecodeException,
    HttpStatusException,
    ProtocolError,
    SportsApiClient,
)

COMPARE_ENDPOINT = "/run/appFace/runFaceInfoComparison"
MAX_COMPARE_WIDTH = 720
MAX_COMPARE_BYTES = 153_600
QUALITY_LADDER: Tuple[int, ...] = tuple(range(80, 19, -5))
MIN_DETECTION_SCORE = 0.6
FACE_TIME_FLOOR_S = 10
WINDOW_LEAD_SECONDS = 4
VOICE_LEAD_SECONDS = 4.0
MIN_REQUEST_BUDGET_S = 0.05


class FaceInputError(ProtocolError):
    """Raised when a face image or its detection metadata fails preflight."""


class FaceCompressError(FaceInputError):
    """Raised when JPEG compression cannot meet the upload size limit."""


class FaceRunStopError(ProtocolError):
    """Raised when a face verification window fails or expires."""


def _safe_ratio(numerator: float, denominator: float) -> float:
    """Compute division with IEEE NaN/Inf semantics matching mobile client checks."""
    if denominator == 0.0:
        if numerator == 0.0:
            return math.nan
        return math.copysign(math.inf, numerator)
    return numerator / denominator


@dataclass
class FaceDetection:
    """Five-point face detection box in image coordinates."""

    box: Tuple[float, float, float, float]
    points: List[Tuple[float, float]]
    score: float = 1.0
    space: str = "image"

    def __post_init__(self) -> None:
        if len(self.points) != 5:
            raise FaceInputError(f"检测地标必须为 5 个点，实际为 {len(self.points)}")


@dataclass
class GateResult:
    ok: bool
    reason: str = ""
    yaw: float = math.nan
    pitch: float = math.nan
    roll_deg: float = math.nan
    width_ratio: float = math.nan


def check_framing(
    rect: Tuple[float, float, float, float],
    points: Sequence[Tuple[float, float]],
    preview_w: int,
    preview_h: int,
) -> GateResult:
    """Evaluate bounding box placement, size ratio, yaw, pitch, and roll."""
    def fail(msg: str, **metrics: float) -> GateResult:
        return GateResult(False, msg, **metrics)

    if points is None or len(points) != 5:
        return GateResult(False, "无检测结果或关键点数量不是 5 个")
    if preview_w <= 0 or preview_h <= 0:
        raise FaceInputError("预览尺寸非法")

    x1, y1, x2, y2 = rect
    (p0x, p0y), (p1x, p1y), (p2x, p2y), (p3x, p3y), (p4x, p4y) = points
    box_w = x2 - x1
    width_ratio = box_w / float(preview_w)
    yaw = abs(_safe_ratio(p2x - (p0x + p1x) / 2.0, p1x - p0x))
    eye_mid_y = (p0y + p1y) / 2.0
    pitch = _safe_ratio(p2y - eye_mid_y, ((p3y + p4y) / 2.0) - eye_mid_y)
    roll = abs(math.degrees(math.atan2(p1y - p0y, p1x - p0x)))

    if not (x1 >= 0.0 and x2 <= preview_w and y1 >= 0.0 and y2 <= preview_h):
        return fail("请将正脸调整到识别框内", width_ratio=width_ratio, yaw=yaw, pitch=pitch, roll_deg=roll)
    if box_w < 0.4 * preview_w:
        return fail("人脸在画面中过小，请调近裁剪距离", width_ratio=width_ratio, yaw=yaw, pitch=pitch, roll_deg=roll)
    if box_w > 0.65 * preview_w:
        return fail("人脸在画面中过大，请适当留白", width_ratio=width_ratio, yaw=yaw, pitch=pitch, roll_deg=roll)
    if (
        y1 < 0.2 * preview_h
        or y2 > 0.8 * preview_h
        or x1 < 0.1 * preview_w
        or x2 > 0.9 * preview_w
        or yaw > 0.15
        or pitch < 0.3
        or pitch > 0.8
        or roll > 15.0
    ):
        return fail("请将正脸调整到识别框内", width_ratio=width_ratio, yaw=yaw, pitch=pitch, roll_deg=roll)

    return GateResult(True, "准备就绪", width_ratio=width_ratio, yaw=yaw, pitch=pitch, roll_deg=roll)


def quality_gate(
    image: Any,
    det: FaceDetection,
    preview_size: Optional[Tuple[int, int]] = None,
) -> GateResult:
    """Check framing rules and minimum detection confidence score."""
    img_w, img_h = image.width, image.height
    pw, ph = preview_size or (img_w, img_h)
    sx, sy = float(pw) / float(img_w), float(ph) / float(img_h)
    bx1, by1, bx2, by2 = det.box
    rect = (bx1 * sx, by1 * sy, bx2 * sx, by2 * sy)
    pts = [(x * sx, y * sy) for x, y in det.points]
    res = check_framing(rect, pts, pw, ph)
    if not res.ok:
        return res
    if not (det.score >= MIN_DETECTION_SCORE):
        return GateResult(False, f"检测置信度 {det.score:.2f} 低于要求 {MIN_DETECTION_SCORE}")
    return res


def exif_rotation(data: bytes) -> int:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            tag = img.getexif().get(274, 1)
    except Exception:
        return 0
    return {3: 180, 6: 90, 8: 270}.get(tag, 0)


def apply_rotation(img: Any, deg: int) -> Any:
    from PIL import Image

    if deg == 0:
        return img
    return img.transpose({
        90: Image.Transpose.ROTATE_270,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }[deg])


def mirror_image(img: Any) -> Any:
    from PIL import ImageOps

    return ImageOps.mirror(img)


def save_jpeg(img: Any, quality: int) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


@dataclass
class FaceImageOutput:
    data: bytes
    steps: List[str] = field(default_factory=list)

    @property
    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")


def _compress_ladder(img: Any, limit: int, steps: List[str]) -> bytes:
    for q in QUALITY_LADDER:
        encoded = save_jpeg(img, q)
        if len(encoded) <= limit:
            steps.append(f"ladder q={q} -> {len(encoded)}B")
            return encoded
        steps.append(f"ladder q={q} -> {len(encoded)}B (>{limit})")
    raise FaceCompressError(f"压缩质量阶梯 {QUALITY_LADDER[0]}..{QUALITY_LADDER[-1]} 均超过 {limit}B")


def process_face_image(
    data: bytes,
    mirror_input: bool = False,
    apply_exif: bool = True,
) -> FaceImageOutput:
    """Normalize EXIF orientation, resize width<=720, and compress under 153600B."""
    from PIL import Image

    steps: List[str] = []
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:
        raise FaceInputError(f"照片解码失败: {exc}") from exc

    if apply_exif:
        deg = exif_rotation(data)
        if deg:
            img = apply_rotation(img, deg)
            steps.append(f"exif_rotate={deg}")
    if mirror_input:
        img = mirror_image(img)
        steps.append("mirrored=True")

    out = save_jpeg(img, 100)
    steps.append(f"jpeg q=100 -> {len(out)}B")

    w, h = img.size
    cur = img.convert("RGB")
    if w > MAX_COMPARE_WIDTH:
        new_h = max(1, math.floor(h * (MAX_COMPARE_WIDTH / float(w)) + 0.5))
        cur = cur.resize((MAX_COMPARE_WIDTH, new_h))
        out = save_jpeg(cur, 90)
        steps.append(f"resize {MAX_COMPARE_WIDTH}x{new_h} q=90 -> {len(out)}B")

    if len(out) > MAX_COMPARE_BYTES:
        out = _compress_ladder(cur, MAX_COMPARE_BYTES, steps)
    return FaceImageOutput(out, steps)


@dataclass
class FaceOutcome:
    state: str
    code: Optional[Any] = None
    msg: str = ""
    detail: str = ""
    attempts: int = 0


def compare_once(client: SportsApiClient, record_id: Any, face_data: bytes) -> FaceOutcome:
    """Send a single face comparison request without retrying."""
    body = json.dumps({
        "faceBaseData": base64.b64encode(face_data).decode("ascii"),
        "recordId": str(record_id),
    }, ensure_ascii=False)
    try:
        obj = client.post_json(COMPARE_ENDPOINT, body)
    except (HttpStatusException, DecodeException, BusinessException, ProtocolError) as exc:
        return FaceOutcome("transport_failed", detail=f"{type(exc).__name__}: {exc}")

    code = obj.get("code")
    if code != 200:
        return FaceOutcome("transport_failed", code=code, msg=str(obj.get("msg", "")), detail="外层 code!=200")
    data = obj.get("data")
    if not isinstance(data, dict):
        return FaceOutcome("transport_failed", code=code, detail="响应缺少 data 对象")
    status = data.get("status")
    msg = str(data.get("msg", ""))
    if status == "Y":
        return FaceOutcome("success", code=code, msg=msg)
    return FaceOutcome("compare_failed", code=code, msg=msg, detail=f"data.status={status!r}")


@dataclass
class VerifierConfig:
    immediate_retries: int = 3
    immediate_delay: float = 1.0
    pending_seconds: int = 30
    resend_every: int = 3
    attempt_fn: Optional[Callable[[bytes], FaceOutcome]] = None


class FaceVerifier:
    """Bounded retry state machine for a single face verification window."""

    def __init__(
        self,
        client: SportsApiClient,
        record_id: Any,
        cfg: Optional[VerifierConfig] = None,
        sleep: Optional[Callable[[float], None]] = None,
        session_terminated: Optional[Callable[[], bool]] = None,
        log: Optional[Callable[[str], None]] = None,
        clock: Optional[Callable[[], float]] = None,
        deadline: Optional[float] = None,
    ):
        self.client = client
        self.record_id = record_id
        self.cfg = cfg or VerifierConfig()
        self._sleep = sleep or time.sleep
        self._terminated = session_terminated or (lambda: False)
        self._log = log or (lambda _s: None)
        self._vnow = 0.0
        self._clock = clock
        self._deadline = deadline

    def _now(self) -> float:
        if self._clock is None:
            return self._vnow
        return max(self._clock(), self._vnow)

    def _remaining(self) -> Optional[float]:
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - self._now())

    def _expired(self) -> bool:
        return self._deadline is not None and self._now() >= self._deadline

    def _pause(self, seconds: float) -> None:
        if seconds > 0:
            self._vnow += seconds
            self._sleep(seconds)

    @staticmethod
    def _expired_outcome() -> FaceOutcome:
        return FaceOutcome("expired", msg="人脸窗口超时（单调时钟预算耗尽）")

    def _attempt(self, face_data: bytes, phase_deadline: Optional[float] = None) -> FaceOutcome:
        if self._terminated():
            return FaceOutcome("session_terminated")
        if self._expired():
            return self._expired_outcome()
        rem = self._remaining()
        if phase_deadline is not None:
            phase_rem = max(0.0, phase_deadline - self._now())
            rem = phase_rem if rem is None else min(rem, phase_rem)
        restore = None
        if rem is not None:
            if rem < MIN_REQUEST_BUDGET_S:
                return self._expired_outcome()
            if self.client is not None and isinstance(getattr(self.client, "timeout", None), tuple):
                orig = self.client.timeout
                capped = (min(float(orig[0]), rem), min(float(orig[1]), rem))
                if capped != tuple(orig):
                    restore = orig
                    self.client.timeout = capped
        try:
            if self.cfg.attempt_fn is not None:
                return self.cfg.attempt_fn(face_data)
            return compare_once(self.client, self.record_id, face_data)
        finally:
            if restore is not None:
                self.client.timeout = restore

    def _apply(self, out: FaceOutcome) -> FaceOutcome:
        if out.state == "session_terminated":
            return out
        if self._terminated():
            return FaceOutcome("session_terminated")
        if out.state == "success" and self._expired():
            return self._expired_outcome()
        return out

    def run(self, face_data: bytes) -> FaceOutcome:
        attempts = 0

        def wrap(out: FaceOutcome) -> FaceOutcome:
            nonlocal attempts
            attempts += 1
            out.attempts = attempts
            return self._apply(out)

        outcome = wrap(self._attempt(face_data))
        if outcome.state in ("success", "compare_failed", "session_terminated", "expired"):
            return outcome

        for _ in range(1, self.cfg.immediate_retries + 1):
            if self._expired():
                return self._expired_outcome()
            rem = self._remaining()
            delay = self.cfg.immediate_delay if rem is None else min(self.cfg.immediate_delay, rem)
            self._pause(delay)
            outcome = wrap(self._attempt(face_data))
            if outcome.state != "transport_failed":
                return outcome

        start = self._now()
        end = start + self.cfg.pending_seconds
        if self._deadline is not None:
            end = min(end, self._deadline)
        next_fire = start + self.cfg.resend_every
        while True:
            now = self._now()
            if now >= end:
                break
            wait = min(max(0.0, next_fire - now), max(0.0, end - now))
            self._pause(wait)
            if self._expired() or self._now() >= end:
                break
            outcome = wrap(self._attempt(face_data, phase_deadline=end))
            if outcome.state == "success" and self._now() >= end:
                return self._expired_outcome()
            if outcome.state != "transport_failed":
                return outcome
            next_fire += self.cfg.resend_every

        if self._expired():
            return self._expired_outcome()
        return FaceOutcome("transport_failed", msg="识别超时(3004)", detail="等待态耗尽", attempts=attempts)


@dataclass
class FaceWindow:
    id_str: str
    window_m: float
    is_show: bool = False
    distance: Optional[float] = None
    voice_second: Optional[float] = None
    upload_success: str = ""
    compare_success: str = ""
    reason: str = ""


def windows_from_random_list(record_id: Any, random_list: Sequence[float]) -> List[FaceWindow]:
    return [FaceWindow(id_str=f"{record_id}{idx}", window_m=float(km) * 1000.0) for idx, km in enumerate(random_list)]


class WindowTrigger:
    """Monotonic distance-crossing tracker for face verification windows."""

    def __init__(self, windows: List[FaceWindow]):
        self.windows = windows
        self.prev_m: Optional[int] = None
        self.in_flight = False
        self.current: Optional[FaceWindow] = None

    def on_distance(self, km: float) -> Optional[FaceWindow]:
        if km < 0:
            raise FaceInputError(f"距离事件非法（负里程）: {km}")
        cur_m = int(km * 1000.0)
        if self.prev_m is not None and cur_m < self.prev_m:
            return None
        base = 0 if self.prev_m is None else self.prev_m
        if self.in_flight:
            self.prev_m = cur_m
            return None
        triggered = None
        for win in self.windows:
            wm = int(win.window_m)
            if not win.is_show and wm > base and wm <= cur_m:
                win.is_show = True
                win.distance = km
                self.current = win
                triggered = win
                break
        self.prev_m = cur_m
        if triggered is not None:
            self.in_flight = True
        return triggered

    def incomplete_within(self, max_m: int) -> List[FaceWindow]:
        return [
            win
            for win in self.windows
            if int(win.window_m) <= int(max_m) and (not win.is_show or win.compare_success != "Y")
        ]


class PhotoSource:
    """Single upright/mirrored photo loader."""

    def __init__(self, path: str, mirror: bool = False):
        self.path = path
        self.mirror = mirror

    def load(self) -> Tuple[Any, dict]:
        from PIL import Image

        with open(self.path, "rb") as handle:
            raw = handle.read()
        try:
            img = Image.open(io.BytesIO(raw))
            img.load()
        except Exception as exc:
            raise FaceInputError(f"照片损坏或格式不支持: {self.path}: {exc}") from exc
        deg = exif_rotation(raw)
        img = apply_rotation(img, deg)
        if self.mirror:
            img = mirror_image(img)
        meta = {
            "source": "photo",
            "path": self.path,
            "exif_rotation": deg,
            "mirrored": self.mirror,
            "size": [img.width, img.height],
        }
        return img, meta


class FaceRunner:
    """Executes pre-validated photo face verification during a run window."""

    def __init__(
        self,
        source: PhotoSource,
        detection: FaceDetection,
        preview_size: Optional[Tuple[int, int]] = None,
        sleep: Optional[Callable[[float], None]] = None,
        voice_lead: float = VOICE_LEAD_SECONDS,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.source = source
        self.detection = detection
        self.preview_size = preview_size
        self._sleep = sleep or time.sleep
        self.voice_lead = voice_lead
        self._log = log or (lambda _s: None)
        self.prepared: Optional[Tuple[Any, dict, FaceImageOutput]] = None

    def build_face_image(self, image: Any, meta: dict) -> FaceImageOutput:
        if self.detection is None:
            raise FaceInputError("缺少人脸检测标注数据。")
        img_bytes = save_jpeg(image, 95)
        gate = quality_gate(image, self.detection, self.preview_size)
        if not gate.ok:
            raise FaceInputError(f"取景质量门未通过: {gate.reason}")
        out = process_face_image(img_bytes, mirror_input=False, apply_exif=False)
        out.steps.insert(0, f"source={meta.get('source')} gate=pitch={gate.pitch:.3f} yaw={gate.yaw:.3f} roll={gate.roll_deg:.2f}")
        return out

    def run_window(
        self,
        window: FaceWindow,
        client: SportsApiClient,
        record_id: Any,
        session_terminated: Optional[Callable[[], bool]] = None,
        verifier_cfg: Optional[VerifierConfig] = None,
        clock: Optional[Callable[[], float]] = None,
        window_seconds: Optional[float] = None,
    ) -> FaceOutcome:
        clock = clock or time.monotonic
        deadline = None if window_seconds is None else clock() + float(window_seconds)

        def expired() -> bool:
            return deadline is not None and clock() >= deadline

        def mark_expired(stage: str) -> FaceOutcome:
            out = FaceOutcome("expired", msg=f"窗口 {window.id_str} {stage}已超时")
            window.upload_success = window.upload_success or "N"
            window.compare_success = ""
            window.reason = out.msg
            return out

        lead = self.voice_lead
        if deadline is not None:
            lead = min(lead, max(0.0, deadline - clock()))
        if lead > 0:
            self._sleep(lead)
        if expired():
            return mark_expired("语音引导阶段")

        if self.prepared is not None:
            _image, _meta, face = self.prepared
        else:
            image, meta = self.source.load()
            if expired():
                return mark_expired("照片加载阶段")
            try:
                face = self.build_face_image(image, meta)
            except FaceInputError as exc:
                if expired():
                    return mark_expired("图像预处理阶段")
                window.upload_success = ""
                window.compare_success = "N"
                window.reason = str(exc)
                return FaceOutcome("compare_failed", msg=str(exc))

        if expired():
            return mark_expired("图像准备阶段")

        verifier = FaceVerifier(
            client,
            record_id,
            cfg=verifier_cfg,
            sleep=self._sleep,
            session_terminated=session_terminated,
            log=self._log,
            clock=clock,
            deadline=deadline,
        )
        outcome = verifier.run(face.data)
        if outcome.state == "success":
            window.upload_success, window.compare_success = "Y", "Y"
        elif outcome.state == "compare_failed":
            window.upload_success, window.compare_success = "Y", "N"
        elif outcome.state == "expired":
            window.upload_success = window.upload_success or "N"
            window.compare_success = ""
        else:
            window.upload_success, window.compare_success = "N", ""
        window.reason = outcome.msg or outcome.detail
        return outcome


@dataclass
class DetectionBundle:
    static: Optional[FaceDetection] = None
    source_sha256: Optional[str] = None
    source_path: Optional[str] = None
    bind_apply: Optional[dict] = None


def _detection_from_dict(raw: dict) -> FaceDetection:
    return FaceDetection(
        box=tuple(float(v) for v in raw["box"]),
        points=[(float(p[0]), float(p[1])) for p in raw["points"]],
        score=float(raw.get("score", 1.0)),
        space=str(raw.get("space", "image")),
    )


def load_detection_bundle(path: str) -> DetectionBundle:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    static_raw = data.get("static")
    if static_raw is None and "box" in data:
        static_raw = data
    static = _detection_from_dict(static_raw) if static_raw else None
    return DetectionBundle(
        static=static,
        source_sha256=data.get("source_sha256"),
        source_path=data.get("source_path"),
        bind_apply=data.get("bind_apply"),
    )


def verify_photo_binding(bundle: DetectionBundle, raw: bytes, path: str) -> None:
    if bundle.static is None:
        raise FaceInputError("照片标注缺少 static 检测字段")
    if not bundle.source_sha256:
        raise FaceInputError("照片标注缺少 source_sha256 内容哈希绑定")
    actual = hashlib.sha256(raw).hexdigest()
    if actual != bundle.source_sha256:
        raise FaceInputError(
            f"照片标注与当前照片内容不匹配（{actual[:12]} != {bundle.source_sha256[:12]}）"
        )
    if bundle.source_path and os.path.abspath(bundle.source_path) != os.path.abspath(path):
        raise FaceInputError(
            f"照片标注 source_path 与当前输入不一致: {bundle.source_path} != {path}"
        )


def build_photo_face_runner(
    face_photo: Optional[str],
    face_detection: Optional[str],
    *,
    face_mirror: bool = False,
    sleep: Optional[Callable[[float], None]] = None,
) -> Optional[FaceRunner]:
    """Validate photo + detection metadata upfront and prepare cached upload JPEG."""
    if not face_photo:
        if face_mirror:
            raise ValueError("--face-mirror 需要配合 --face-photo 使用")
        return None
    if not face_detection:
        raise FaceInputError("开启人脸核验时必须提供人脸识别标注文件（--face-detection）")
    if not os.path.isfile(face_photo):
        raise FaceInputError(f"人脸照片文件不存在: {face_photo}")
    if not os.path.isfile(face_detection):
        raise FaceInputError(f"人脸识别文件不存在: {face_detection}")

    bundle = load_detection_bundle(face_detection)
    with open(face_photo, "rb") as handle:
        raw = handle.read()
    verify_photo_binding(bundle, raw, face_photo)

    ba = bundle.bind_apply or {}
    if "after_exif" not in ba or "mirrored" not in ba:
        raise FaceInputError("人脸识别文件缺少 bind_apply 坐标约定")
    if bool(ba.get("after_exif")) is not True:
        raise FaceInputError("人脸识别文件 bind_apply.after_exif 必须为 true")
    if bool(ba.get("mirrored")) is not bool(face_mirror):
        raise FaceInputError("人脸识别文件的镜像标记与当前设置不一致")

    source = PhotoSource(face_photo, mirror=bool(face_mirror))
    runner = FaceRunner(source, detection=bundle.static, sleep=sleep or time.sleep)
    img, meta = source.load()
    prepared_jpeg = runner.build_face_image(img, meta)
    runner.prepared = (img, meta, prepared_jpeg)
    return runner
