"""Offline YuNet photo preparation CLI for the local launcher.

Importing this module does not load OpenCV, read the model, detect faces, or use
the network. Inference happens only when the CLI is invoked or process_photo()
is called explicitly.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any

from PIL import Image, ImageDraw, ImageOps

HERE = Path(__file__).resolve().parent
MODEL_PATH = HERE / "models" / "face_detection_yunet_2023mar.onnx"
VENDOR_PATH = HERE / "vendor"
MODEL_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
MODEL_BYTES = 232589
MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 25_000_000
MAX_INFERENCE_SIDE = 1280
DETECT_SCORE_THRESHOLD = 0.30
JPEG_QUALITY = 94


class PhotoToolError(Exception):
    def __init__(self, code: str, reason: str, **details: Any):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details


def _log(message: str) -> None:
    print(f"[photo_tool] {message}", file=sys.stderr, flush=True)


def _error(code: str, reason: str, **details: Any) -> dict:
    return {"ok": False, "error": code, "reason": reason, **details}


def _check_model() -> None:
    if not MODEL_PATH.is_file():
        raise PhotoToolError("model_missing", f"本地 YuNet 模型不存在：{MODEL_PATH}")
    size = MODEL_PATH.stat().st_size
    if size != MODEL_BYTES:
        raise PhotoToolError("model_invalid", f"YuNet 模型文件大小异常：{size} bytes")
    digest = hashlib.sha256(MODEL_PATH.read_bytes()).hexdigest()
    if digest != MODEL_SHA256:
        raise PhotoToolError("model_invalid", "YuNet 模型 SHA-256 校验失败")


def _load_cv2_numpy():
    def compatible(cv2, np):
        if not (hasattr(cv2, "FaceDetectorYN")
                and hasattr(cv2, "COLOR_RGB2BGR")
                and hasattr(cv2, "cvtColor")
                and hasattr(np, "asarray")
                and hasattr(np, "zeros")
                and hasattr(np, "uint8")):
            return False
        try:
            probe = np.zeros((1, 1, 3), dtype=np.uint8)
            return cv2.cvtColor(probe, cv2.COLOR_RGB2BGR) is not None
        except Exception:
            return False

    def from_vendor(module):
        location = getattr(module, "__file__", None)
        if not location:
            return False
        try:
            Path(location).resolve().relative_to(VENDOR_PATH.resolve())
            return True
        except (OSError, ValueError):
            return False

    def is_vendor_path(entry):
        try:
            return Path(entry or os.curdir).resolve() == VENDOR_PATH.resolve()
        except OSError:
            return False

    def discard_partial_imports():
        # A failed binary import can leave one package (or its submodules) in
        # sys.modules. Clear both trees before trying the bundled pair so we
        # never combine modules from two different Python/OpenCV installations.
        for name in tuple(sys.modules):
            if name == "cv2" or name.startswith("cv2.") or name == "numpy" or name.startswith("numpy."):
                sys.modules.pop(name, None)

    installed_path = list(sys.path)
    sys.path[:] = [entry for entry in sys.path if not is_vendor_path(entry)]
    try:
        if any(from_vendor(sys.modules[name]) for name in ("cv2", "numpy") if name in sys.modules):
            discard_partial_imports()
        try:
            import cv2
            import numpy as np
            if compatible(cv2, np):
                return cv2, np
            raise ImportError("installed OpenCV/NumPy pair failed the YuNet API/ABI check")
        except Exception as exc:
            installed_error = exc
            discard_partial_imports()
    finally:
        sys.path[:] = installed_path

    if str(VENDOR_PATH) not in sys.path:
        sys.path.insert(0, str(VENDOR_PATH))
    try:
        import cv2
        import numpy as np
        if not compatible(cv2, np):
            raise ImportError("bundled OpenCV/NumPy pair lacks the APIs required by YuNet")
    except Exception as exc:
        discard_partial_imports()
        raise PhotoToolError(
            "dependency_unavailable",
            f"无法加载兼容的 OpenCV 与 NumPy（已安装依赖：{installed_error}；launcher/vendor 回退：{exc}）",
        ) from exc
    return cv2, np


def _read_source(source: os.PathLike[str] | str) -> tuple[Path, bytes, Image.Image]:
    path = Path(source).expanduser()
    try:
        path = path.resolve(strict=True)
        if not path.is_file():
            raise PhotoToolError("source_invalid", "照片源必须是一个文件")
        size = path.stat().st_size
        if size <= 0:
            raise PhotoToolError("source_invalid", "照片文件为空")
        if size > MAX_SOURCE_BYTES:
            raise PhotoToolError(
                "source_too_large",
                f"照片文件超过 20 MB 上限（{size} bytes）",
                max_bytes=MAX_SOURCE_BYTES,
            )
        raw = path.read_bytes()
    except PhotoToolError:
        raise
    except OSError as exc:
        raise PhotoToolError("source_unreadable", f"无法读取照片：{exc}") from exc

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0:
                raise PhotoToolError("image_invalid", "照片尺寸无效")
            pixels = width * height
            if pixels > MAX_PIXELS:
                raise PhotoToolError(
                    "image_too_large",
                    f"照片超过 25 MP 像素上限（{width}×{height}）",
                    max_pixels=MAX_PIXELS,
                )
            opened.load()
            upright = ImageOps.exif_transpose(opened).convert("RGB")
    except PhotoToolError:
        raise
    except Exception as exc:
        raise PhotoToolError("image_invalid", f"照片解码失败：{exc}") from exc

    if upright.width * upright.height > MAX_PIXELS:
        raise PhotoToolError("image_too_large", "摆正后的照片超过 25 MP 像素上限")
    return path, raw, upright


def _detect_faces(image: Image.Image) -> list[dict]:
    _check_model()
    cv2, np = _load_cv2_numpy()
    width, height = image.size
    if width < 12 or height < 12:
        return []

    scale = min(1.0, MAX_INFERENCE_SIDE / float(max(width, height)))
    detect_w = max(12, int(round(width * scale)))
    detect_h = max(12, int(round(height * scale)))
    if (detect_w, detect_h) == image.size:
        detect_image = image
    else:
        detect_image = image.resize((detect_w, detect_h), Image.Resampling.LANCZOS)

    rgb = np.asarray(detect_image, dtype=np.uint8)
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    def _create_yunet():
        # 1. Prefer in-memory ONNX buffer (completely bypasses Windows C++ non-ASCII path bug!)
        try:
            return cv2.FaceDetectorYN.create(
                "onnx", MODEL_PATH.read_bytes(), b"", (detect_w, detect_h),
                DETECT_SCORE_THRESHOLD, 0.30, 5000,
            )
        except (cv2.error, TypeError):
            pass
        # 2. Fallback: pure-ASCII path via Windows 8.3 short path or temp copy
        model_str = str(MODEL_PATH)
        if not model_str.isascii():
            import ctypes, shutil, tempfile
            if os.name == "nt":
                buf = ctypes.create_unicode_buffer(32768)
                if ctypes.windll.kernel32.GetShortPathNameW(model_str, buf, len(buf)) > 0 and buf.value.isascii():
                    model_str = buf.value
            if not model_str.isascii():
                ascii_dir = Path(tempfile.gettempdir())
                if not str(ascii_dir).isascii() and os.name == "nt":
                    ascii_dir = Path(os.environ.get("SystemDrive", "C:") + "\\") / "Users" / "Public"
                with tempfile.TemporaryDirectory(prefix="yuntrail-yunet-", dir=ascii_dir) as folder:
                    dst = Path(folder) / "yunet.onnx"
                    shutil.copy2(MODEL_PATH, dst)
                    return cv2.FaceDetectorYN.create(
                        str(dst), "", (detect_w, detect_h), DETECT_SCORE_THRESHOLD, 0.30, 5000,
                    )
        return cv2.FaceDetectorYN.create(
            model_str, "", (detect_w, detect_h),
            DETECT_SCORE_THRESHOLD, 0.30, 5000,
        )

    try:
        detector = _create_yunet()
        _, rows = detector.detect(bgr)
    except Exception as exc:
        raise PhotoToolError("detection_failed", f"YuNet 推理失败：{exc}") from exc

    if rows is None:
        return []

    sx = width / float(detect_w)
    sy = height / float(detect_h)
    detections: list[dict] = []
    for row in rows:
        x, y, box_w, box_h = (float(v) for v in row[:4])
        # OpenCV YuNet exports points as right_eye, left_eye, nose_tip,
        # right_mouth, left_mouth. The local quality gate expects image-left
        # then image-right, so each pair is ordered by its x coordinate.
        eyes = [(float(row[4]) * sx, float(row[5]) * sy),
                (float(row[6]) * sx, float(row[7]) * sy)]
        nose = (float(row[8]) * sx, float(row[9]) * sy)
        mouth = [(float(row[10]) * sx, float(row[11]) * sy),
                 (float(row[12]) * sx, float(row[13]) * sy)]
        eyes.sort(key=lambda p: p[0])
        mouth.sort(key=lambda p: p[0])
        points = [
            eyes[0], eyes[1], nose, mouth[0], mouth[1],
        ]
        detections.append({
            "box": [x * sx, y * sy, (x + box_w) * sx, (y + box_h) * sy],
            "points": [[px, py] for px, py in points],
            "score": float(row[14]),
            "space": "image",
        })

    # Stable order so the user's selection index remains reproducible between
    # the selection preview and the explicit second CLI call.
    detections.sort(key=lambda d: (
        (d["box"][1] + d["box"][3]) / 2.0,
        d["box"][0],
        -d["score"],
    ))
    for index, detection in enumerate(detections):
        detection["index"] = index
    return detections


def _jpeg_bytes(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


def _data_url(data: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def _preview(
    image: Image.Image,
    detections: list[dict],
    max_side: int = 960,
) -> dict:
    scale = min(1.0, max_side / float(max(image.size)))
    preview_size = (
        max(1, int(round(image.width * scale))),
        max(1, int(round(image.height * scale))),
    )
    preview = image.resize(preview_size, Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(preview)
    sx = preview.width / float(image.width)
    sy = preview.height / float(image.height)
    for detection in detections:
        x1, y1, x2, y2 = detection["box"]
        rect = (round(x1 * sx), round(y1 * sy), round(x2 * sx), round(y2 * sy))
        color = (40, 210, 100)
        draw.rectangle(rect, outline=color, width=max(2, round(preview.width / 320)))
        label = f'{detection["index"] + 1}  {detection["score"]:.2f}'
        tx = max(0, rect[0])
        ty = max(0, rect[1] - 19)
        draw.rectangle((tx, ty, tx + max(54, len(label) * 7), ty + 18), fill=color)
        draw.text((tx + 3, ty + 2), label, fill=(0, 0, 0))
        for px, py in detection["points"]:
            radius = max(2, round(preview.width / 400))
            cx, cy = round(px * sx), round(py * sy)
            draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(255, 210, 0))
    return {
        "data_url": _data_url(_jpeg_bytes(preview, 88)),
        # width/height name the upright source coordinate space used by faces.
        "width": image.width,
        "height": image.height,
        "preview_width": preview.width,
        "preview_height": preview.height,
    }


def _crop_around_face(image: Image.Image, detection: dict, target_width_ratio: float) -> tuple[Image.Image, tuple[int, int]]:
    x1, y1, x2, y2 = detection["box"]
    box_w = max(1.0, x2 - x1)
    box_h = max(1.0, y2 - y1)
    crop_w = max(1, int(math.ceil(box_w / target_width_ratio)))
    crop_h = max(int(math.ceil(crop_w * 1.32)), int(math.ceil(box_h / 0.50)))
    center_x = (x1 + x2) / 2.0
    center_y = (y1 + y2) / 2.0
    left = int(math.floor(center_x - crop_w / 2.0))
    top = int(math.floor(center_y - crop_h / 2.0))

    if crop_w <= 0 or crop_h <= 0 or crop_w * crop_h > MAX_PIXELS:
        raise PhotoToolError("crop_invalid", "所选人脸的裁剪尺寸超出资源上限")
    canvas = Image.new("RGB", (crop_w, crop_h), (255, 255, 255))
    source_left = max(0, left)
    source_top = max(0, top)
    source_right = min(image.width, left + crop_w)
    source_bottom = min(image.height, top + crop_h)
    if source_right <= source_left or source_bottom <= source_top:
        raise PhotoToolError("crop_invalid", "所选人脸超出照片范围")
    region = image.crop((source_left, source_top, source_right, source_bottom))
    canvas.paste(region, (source_left - left, source_top - top))
    return canvas, (left, top)


def _iou(a: list[float], b: list[float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    union = area_a + area_b - intersection
    return intersection / union if union > 0 else 0.0


def _matches_selected(actual: dict, expected_box: list[float]) -> bool:
    actual_box = actual["box"]
    exp_w = max(1.0, expected_box[2] - expected_box[0])
    exp_h = max(1.0, expected_box[3] - expected_box[1])
    act_w = max(1.0, actual_box[2] - actual_box[0])
    act_h = max(1.0, actual_box[3] - actual_box[1])
    exp_cx = (expected_box[0] + expected_box[2]) / 2.0
    exp_cy = (expected_box[1] + expected_box[3]) / 2.0
    act_cx = (actual_box[0] + actual_box[2]) / 2.0
    act_cy = (actual_box[1] + actual_box[3]) / 2.0
    center_distance = math.hypot(act_cx - exp_cx, act_cy - exp_cy)
    return (
        center_distance <= 0.40 * max(exp_w, exp_h)
        and 0.45 <= act_w / exp_w <= 1.65
        and 0.45 <= act_h / exp_h <= 1.65
        and _iou(actual_box, expected_box) >= 0.12
    )


def _quality_check(image: Image.Image, detection: dict):
    try:
        root_dir = HERE.parent
        if str(root_dir) not in sys.path:
            sys.path.insert(0, str(root_dir))
        from core.face_guard import FaceDetection, quality_gate
    except Exception as exc:
        raise PhotoToolError(
            "compatibility_unavailable",
            f"无法加载本地质量门模块：{exc}",
        ) from exc

    det = FaceDetection(
        box=tuple(float(v) for v in detection["box"]),
        points=[tuple(float(v) for v in point) for point in detection["points"]],
        score=float(detection["score"]),
        space="image",
    )
    try:
        gate = quality_gate(image, det)
    except Exception as exc:
        raise PhotoToolError("quality_check_failed", f"质量门检查失败：{exc}") from exc
    details = {
        "passed": bool(gate.ok),
        "reason": str(gate.reason),
    }
    for name in ("width_ratio", "yaw", "pitch", "roll_deg"):
        value = getattr(gate, name, None)
        if value is not None and math.isfinite(float(value)):
            details[name] = float(value)
    return gate, details


def _safe_stem(path: Path) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", path.stem).strip(" .")
    stem = (stem or "photo")[:80]
    return stem


def _write_outputs(output_dir: Path, source: Path, photo: bytes, bundle: dict) -> tuple[Path, Path]:
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        if not output_dir.is_dir():
            raise PhotoToolError("output_invalid", "输出路径不是文件夹")
    except PhotoToolError:
        raise
    except OSError as exc:
        raise PhotoToolError("output_invalid", f"无法创建输出文件夹：{exc}") from exc

    stem = _safe_stem(source)
    bundle_bytes = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    for suffix in range(1, 10000):
        tail = "" if suffix == 1 else f"_{suffix}"
        photo_path = output_dir / f"{stem}_yunet_photo{tail}.jpg"
        detection_path = output_dir / f"{stem}_yunet_detection{tail}.json"
        if photo_path.exists() or detection_path.exists():
            continue
        created: list[Path] = []
        try:
            with photo_path.open("xb") as handle:
                created.append(photo_path)
                handle.write(photo)
                handle.flush()
                os.fsync(handle.fileno())
            with detection_path.open("xb") as handle:
                created.append(detection_path)
                handle.write(bundle_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            return photo_path.resolve(), detection_path.resolve()
        except FileExistsError:
            for path in created:
                try:
                    path.unlink()
                except OSError:
                    pass
            continue
        except OSError as exc:
            for path in created:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise PhotoToolError("output_write_failed", f"无法保存处理结果：{exc}") from exc
    raise PhotoToolError("output_name_exhausted", "无法为输出文件分配不冲突的名称")


def process_photo(source: os.PathLike[str] | str, output: os.PathLike[str] | str, face_index: int | None = None) -> dict:
    """Detect, crop, and validate one explicitly selected person in a local photo."""
    try:
        source_path, _raw_source, upright = _read_source(source)
        try:
            detections = _detect_faces(upright)
        except PhotoToolError:
            raise
        except Exception as exc:
            raise PhotoToolError("detection_failed", f"YuNet 推理失败：{exc}") from exc

        if not detections:
            return _error("no_face_detected", "照片中没有检测到人脸。")

        if face_index is None:
            if len(detections) > 1:
                return {
                    "ok": False,
                    "error": "needs_selection",
                    "needs_selection": True,
                    "faces": [
                        {key: value for key, value in item.items() if key != "space"}
                        for item in detections
                    ],
                    "source_preview": _preview(upright, detections),
                    "reason": "照片中检测到多张人脸，请明确选择要处理的人脸。",
                }
            face_index = 0
        if isinstance(face_index, bool) or not isinstance(face_index, int):
            return _error("face_index_invalid", "face_index 必须是非负整数")
        if face_index < 0 or face_index >= len(detections):
            return _error(
                "face_index_out_of_range",
                f"face_index {face_index} 超出范围（共 {len(detections)} 张人脸）",
                face_count=len(detections),
            )

        selected = detections[face_index]
        last_failure: tuple[str, dict] | None = None
        # Start with a well-framed portrait crop. If a second person remains in
        # view, tighter crops are tried while preserving the selected face.
        for target_ratio in (0.58, 0.54, 0.62, 0.64):
            crop, (left, top) = _crop_around_face(upright, selected, target_ratio)
            raw_photo = _jpeg_bytes(crop, JPEG_QUALITY)
            if len(raw_photo) > MAX_SOURCE_BYTES:
                for quality in (90, 85, 80, 75):
                    raw_photo = _jpeg_bytes(crop, quality)
                    if len(raw_photo) <= MAX_SOURCE_BYTES:
                        break
            if len(raw_photo) > MAX_SOURCE_BYTES:
                last_failure = ("output_too_large", {"reason": "处理后照片超过 20 MB 上限"})
                continue

            try:
                with Image.open(io.BytesIO(raw_photo)) as opened:
                    final_image = opened.convert("RGB")
                    final_image.load()
                final_detections = _detect_faces(final_image)
            except PhotoToolError:
                raise
            except Exception as exc:
                last_failure = ("detection_failed", {"reason": f"处理后照片检测失败：{exc}"})
                continue

            expected_box = [
                selected["box"][0] - left,
                selected["box"][1] - top,
                selected["box"][2] - left,
                selected["box"][3] - top,
            ]
            if len(final_detections) != 1:
                last_failure = (
                    "processed_face_count_invalid",
                    {
                        "reason": f"处理后的照片中检测到 {len(final_detections)} 张脸，要求恰好一张。",
                        "processed_face_count": len(final_detections),
                    },
                )
                continue
            final_detection = final_detections[0]
            if not _matches_selected(final_detection, expected_box):
                last_failure = (
                    "selected_face_mismatch",
                    {"reason": "处理后检测到的人脸无法与用户所选人脸的位置对应。"},
                )
                continue

            gate, quality = _quality_check(final_image, final_detection)
            if not gate.ok:
                last_failure = ("quality_gate_failed", {"reason": "照片未通过质量检查：" + quality["reason"], "quality": quality})
                continue

            source_sha256 = hashlib.sha256(raw_photo).hexdigest()
            detection_record = {
                "box": final_detection["box"],
                "points": final_detection["points"],
                "score": final_detection["score"],
                "space": "image",
                "source_sha256": source_sha256,
                "bind_apply": {"after_exif": True, "mirrored": False},
            }
            bundle = {
                "static": {
                    "box": detection_record["box"],
                    "points": detection_record["points"],
                    "score": detection_record["score"],
                    "space": "image",
                },
                "source_sha256": source_sha256,
                "bind_apply": {"after_exif": True, "mirrored": False},
            }
            photo_path, detection_path = _write_outputs(
                Path(output).expanduser().resolve(), source_path, raw_photo, bundle,
            )

            annotated = final_image.copy()
            draw = ImageDraw.Draw(annotated)
            x1, y1, x2, y2 = final_detection["box"]
            draw.rectangle(
                (round(x1), round(y1), round(x2), round(y2)),
                outline=(40, 210, 100),
                width=max(2, round(annotated.width / 240)),
            )
            for px, py in final_detection["points"]:
                radius = max(3, round(annotated.width / 180))
                cx, cy = round(px), round(py)
                draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=(255, 210, 0))

            _log(f"处理完成；输入检测到 {len(detections)} 张人脸，选中 index={face_index}，质量门通过。")
            return {
                "ok": True,
                "photo_path": str(photo_path),
                "detection_path": str(detection_path),
                "annotation_data_url": _data_url(_jpeg_bytes(annotated, 88)),
                "photo_data_url": _data_url(raw_photo),
                "detection": detection_record,
                "quality": {"passed": True, "reason": quality["reason"]},
                "original_size": {"width": upright.width, "height": upright.height},
                "output_size": {"width": final_image.width, "height": final_image.height},
                "face_count": len(detections),
                "selected_face": face_index,
            }

        if last_failure is None:
            last_failure = ("processing_failed", {"reason": "照片处理失败。"})
        code, details = last_failure
        return _error(
            code,
            details.pop("reason", "照片未通过处理检查。"),
            face_count=len(detections),
            selected_face=face_index,
            **details,
        )
    except PhotoToolError as exc:
        _log(f"{exc.code}: {exc.reason}")
        return _error(exc.code, exc.reason, **exc.details)
    except Exception as exc:
        _log(f"unexpected error: {type(exc).__name__}: {exc}")
        return _error("internal_error", f"照片处理失败：{exc}")


class _ParserError(Exception):
    pass


def main(argv: list[str] | None = None) -> int:
    # Keep the machine-readable protocol UTF-8 even when Windows uses a legacy console code page.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    import argparse

    class JsonArgumentParser(argparse.ArgumentParser):
        def error(self, message):
            raise _ParserError(message)

    parser = JsonArgumentParser(add_help=False)
    parser.add_argument("--source")
    parser.add_argument("--output")
    parser.add_argument("--face-index", type=int)
    parser.add_argument("--help", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.help:
            print(json.dumps({
                "ok": True,
                "help": "python photo_tool.py --source PATH --output DIRECTORY [--face-index N]",
            }, ensure_ascii=False))
            return 0
        if not args.source or not args.output:
            raise _ParserError("--source 与 --output 均为必填参数")
        result = process_photo(args.source, args.output, args.face_index)
    except _ParserError as exc:
        result = _error("arguments_invalid", str(exc))
    except Exception as exc:
        _log(f"CLI error: {type(exc).__name__}: {exc}")
        result = _error("internal_error", f"照片处理失败：{exc}")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())



