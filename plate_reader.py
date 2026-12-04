

from __future__ import annotations

import base64
import difflib
import email.policy
import email.parser
import importlib.util
import json
import math
import multiprocessing
import os
import re
import tempfile
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
import urllib.parse

from early_warning_service import audit_event

try:
    import cv2
except ImportError:  # pragma: no cover - capability is reported to the user
    cv2 = None

MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_VIDEO_SECONDS = 2 * 60 * 60
MAX_ANALYZED_FRAMES = 20_000
MAX_FRAME_PIXELS = 16_000_000
MAX_RESULTS = 5
JOB_TTL_SECONDS = 60 * 60
YOLO_IMAGE_SIZE = 960
YOLO_CONFIDENCE = 0.15
ALLOWED_EXTENSIONS = {
    ".264", ".avi", ".dav", ".h264", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".webm",
}
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.RLock()
_WORKERS = ThreadPoolExecutor(max_workers=1, thread_name_prefix="plate-search")
MODEL_PATH = Path(__file__).resolve().parent / "plate_segment_nigeria.pt"
PUBLIC_MODEL_PATH = Path(__file__).resolve().parent / "data" / "vf_models" / "yolov8n-license-plate-koushim.pt"
CAMERA_CONFIG_PATH = Path(__file__).resolve().parent / "cameras.json"
_YOLO_MODEL: Any = None
_PUBLIC_YOLO_MODEL: Any = None
_OCR_ENGINE: Any = None
_MODELS_LOCK = threading.Lock()
_OCR_LETTER_CONFUSIONS = str.maketrans({
    "0": "O",
    "1": "I",
    "2": "Z",
    "3": "E",
    "4": "A",
    "5": "S",
    "6": "G",
    "7": "T",
    "8": "B",
})
_OCR_DIGIT_CONFUSIONS = str.maketrans({
    "O": "0",
    "I": "1",
    "Z": "2",
    "E": "3",
    "A": "4",
    "S": "5",
    "G": "6",
    "T": "7",
    "B": "8",
})


def normalize_plate(value: str) -> str:
    """Remove separators commonly used in plate numbers."""
    normalized = str(value).upper()
    for separator in (" ", "-", ".", "_", "\n", "\r"):
        normalized = normalized.replace(separator, "")
    return re.sub(r"[^A-Z0-9]", "", normalized)


def _normalize_plate_read(value: str, target: str) -> str:
    """Correct OCR confusions in the expected letter and numeric plate sections."""
    candidate = list(normalize_plate(value))
    for index in range(min(3, len(candidate), len(target))):
        if target[index].isalpha():
            candidate[index] = candidate[index].translate(_OCR_LETTER_CONFUSIONS)
    for index in range(3, min(6, len(candidate), len(target))):
        if target[index].isdigit():
            candidate[index] = candidate[index].translate(_OCR_DIGIT_CONFUSIONS)
    for index in range(6, min(8, len(candidate), len(target))):
        if target[index].isalpha():
            candidate[index] = candidate[index].translate(_OCR_LETTER_CONFUSIONS)
    return "".join(candidate)


def _capability() -> tuple[bool, str]:
    if cv2 is None:
        return False, "OpenCV is missing; it is required to decode uploaded video."
    if not MODEL_PATH.is_file():
        return False, f"YOLOv8 plate model is missing: {MODEL_PATH.name}."
    if not PUBLIC_MODEL_PATH.is_file():
        return False, f"Public YOLOv8 plate fallback is missing: {PUBLIC_MODEL_PATH.name}."
    if importlib.util.find_spec("ultralytics") is None:
        return False, "Ultralytics is missing. Install the number plate reader dependencies."
    if importlib.util.find_spec("paddleocr") is None or importlib.util.find_spec("paddle") is None:
        return False, "PaddleOCR or PaddlePaddle is missing. Install the number plate reader dependencies."
    return True, ""


def _load_configured_cameras() -> list[dict[str, str]]:
    try:
        payload = json.loads(CAMERA_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("The administrator camera configuration could not be read.") from exc
    if not isinstance(payload, list):
        raise ValueError("The administrator camera configuration must be a JSON list.")

    cameras: list[dict[str, str]] = []
    camera_ids: set[str] = set()
    for index, item in enumerate(payload, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Camera entry {index} must be an object.")
        camera_id = item.get("id")
        name = item.get("name")
        rtsp_url = item.get("rtsp_url")
        if (
            not isinstance(camera_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", camera_id)
        ):
            raise ValueError(f"Camera entry {index} has an invalid id.")
        if camera_id in camera_ids:
            raise ValueError(f"Camera entry {index} has a duplicate id.")
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            raise ValueError(f"Camera entry {index} has an invalid name.")
        if not isinstance(rtsp_url, str) or not rtsp_url or len(rtsp_url) > 2048:
            raise ValueError(f"Camera entry {index} has an invalid RTSP URL.")
        try:
            parsed_url = urllib.parse.urlsplit(rtsp_url)
            valid_rtsp_url = (
                parsed_url.scheme in {"rtsp", "rtsps"}
                and bool(parsed_url.hostname)
                and not parsed_url.fragment
            )
        except ValueError:
            valid_rtsp_url = False
        if not valid_rtsp_url:
            raise ValueError(f"Camera entry {index} has an invalid RTSP URL.")
        camera_ids.add(camera_id)
        cameras.append({
            "id": camera_id,
            "name": name.strip(),
            "rtsp_url": rtsp_url,
        })
    return cameras


def connect_rtsp(rtsp_url: str) -> bool:
    if cv2 is None:
        raise RuntimeError("OpenCV is unavailable; camera connections cannot be tested.")
    capture = cv2.VideoCapture(rtsp_url)
    try:
        return bool(capture.isOpened())
    finally:
        capture.release()


def _get_models() -> tuple[Any, Any]:
    global _YOLO_MODEL, _PUBLIC_YOLO_MODEL, _OCR_ENGINE
    with _MODELS_LOCK:
        if _YOLO_MODEL is None or _PUBLIC_YOLO_MODEL is None or _OCR_ENGINE is None:
            from ultralytics import YOLO

            _YOLO_MODEL = YOLO(str(MODEL_PATH))
            _PUBLIC_YOLO_MODEL = YOLO(str(PUBLIC_MODEL_PATH))
            _OCR_ENGINE = _PaddleOCRWorker()
    return [_YOLO_MODEL, _PUBLIC_YOLO_MODEL], _OCR_ENGINE


def _ocr_lines(result: Any) -> list[tuple[str, float]]:
    """Extract recognized text and confidence from PaddleOCR 2.x output."""
    lines: list[tuple[str, float]] = []
    if not result:
        return lines
    if all(
        isinstance(line, (list, tuple))
        and len(line) == 2
        and isinstance(line[0], str)
        for line in result
    ):
        for text, confidence in result:
            try:
                lines.append((text.strip(), float(confidence)))
            except (TypeError, ValueError):
                continue
        return lines
    for page in result:
        if not page:
            continue
        for line in page:
            if not isinstance(line, (list, tuple)) or len(line) < 2:
                continue
            recognition = line[1]
            if not isinstance(recognition, (list, tuple)) or not recognition:
                continue
            text = str(recognition[0] or "").strip()
            try:
                confidence = float(recognition[1]) if len(recognition) > 1 else 0.0
            except (TypeError, ValueError):
                confidence = 0.0
            if text:
                lines.append((text, confidence))
    return lines


def _paddle_ocr_worker(connection: Any) -> None:
    try:
        opencv = cv2
        if opencv is None:
            raise RuntimeError("OpenCV is unavailable in the PaddleOCR worker.")
        from ultralytics import YOLO
        _ = YOLO
        os.environ["PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"] = "python"
        from paddleocr import PaddleOCR

        engine = PaddleOCR(use_angle_cls=False, lang="en", show_log=False)
        connection.send(("ready", ""))
    except Exception as exc:
        connection.send(("error", f"{type(exc).__name__}: {exc}"))
        connection.close()
        return

    while True:
        try:
            image_bytes = connection.recv()
        except EOFError:
            break
        if image_bytes is None:
            break
        try:
            import numpy as np

            image = opencv.imdecode(
                np.frombuffer(image_bytes, dtype=np.uint8), opencv.IMREAD_COLOR
            )
            if image is None:
                raise ValueError("Could not decode the plate crop for OCR.")
            connection.send(("result", _ocr_lines(engine.ocr(image, cls=False))))
        except Exception as exc:
            connection.send(("error", f"{type(exc).__name__}: {exc}"))
    connection.close()


class _PaddleOCRWorker:
    def __init__(self) -> None:
        context = multiprocessing.get_context("spawn")
        self._connection, child_connection = context.Pipe()
        self._process = context.Process(
            target=_paddle_ocr_worker, args=(child_connection,), daemon=True
        )
        self._process.start()
        child_connection.close()
        if not self._connection.poll(180):
            self._connection.close()
            if self._process.is_alive():
                self._process.terminate()
                self._process.join(timeout=5)
            raise TimeoutError("PaddleOCR did not finish starting within 180 seconds.")
        status, message = self._connection.recv()
        if status != "ready":
            self._connection.close()
            self._process.join(timeout=5)
            raise RuntimeError(f"PaddleOCR worker failed to initialize: {message}")
        self._lock = threading.Lock()

    def ocr(self, image: Any, cls: bool = False) -> list[tuple[str, float]]:
        _ = cls
        opencv = cv2
        if opencv is None:
            raise RuntimeError("OpenCV is required to send a plate crop to OCR.")
        encoded_ok, encoded = opencv.imencode(
            ".jpg", image, [int(opencv.IMWRITE_JPEG_QUALITY), 95]
        )
        if not encoded_ok:
            raise RuntimeError("Could not encode the plate crop for OCR.")
        with self._lock:
            if not self._process.is_alive():
                raise RuntimeError("The PaddleOCR worker process is not running.")
            self._connection.send(encoded.tobytes())
            if not self._connection.poll(120):
                self._process.terminate()
                self._process.join(timeout=5)
                raise TimeoutError("PaddleOCR did not return a result within 120 seconds.")
            status, result = self._connection.recv()
            if status != "result":
                raise RuntimeError(f"PaddleOCR failed to process a plate crop: {result}")
            return result


def _is_similar_plate(target: str, candidate: str) -> bool:
    if not 3 <= len(candidate) <= 12 or abs(len(target) - len(candidate)) > 2:
        return False
    return difflib.SequenceMatcher(None, target, candidate).ratio() >= 0.75


def _enhance_plate_crop(plate_crop: Any) -> Any:
    """Upscale a plate crop and locally improve luminance contrast for OCR."""
    height, width = plate_crop.shape[:2]
    enlarged = cv2.resize(
        plate_crop, (width * 2, height * 2), interpolation=cv2.INTER_CUBIC
    )
    lab = cv2.cvtColor(enlarged, cv2.COLOR_BGR2LAB)
    lightness, green_red, blue_yellow = cv2.split(lab)
    lightness = cv2.createCLAHE(
        clipLimit=2.0, tileGridSize=(8, 8)
    ).apply(lightness)
    enhanced_lab = cv2.merge((lightness, green_red, blue_yellow))
    return cv2.cvtColor(enhanced_lab, cv2.COLOR_LAB2BGR)


def _threshold_plate_crop(plate_crop: Any) -> Any:
    """Create a high-contrast fallback for small, low-confidence plate text."""
    enlarged = _enhance_plate_crop(plate_crop)
    grayscale = cv2.cvtColor(enlarged, cv2.COLOR_BGR2GRAY)
    _, binary = cv2.threshold(
        grayscale, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU
    )
    if float(binary.mean()) < 127:
        binary = cv2.bitwise_not(binary)
    return cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)


def _analyze_frame(
    frame: Any, target: str
) -> tuple[list[dict[str, Any]], int, int]:
    models, ocr = _get_models()
    if not isinstance(models, (list, tuple)):
        models = [models]
    candidates: dict[str, dict[str, Any]] = {}
    yolo_detections = 0
    ocr_read_detections = 0
    for model in models:
        predictions = model.predict(
            source=frame,
            imgsz=YOLO_IMAGE_SIZE,
            conf=YOLO_CONFIDENCE,
            iou=0.5,
            max_det=50,
            verbose=False,
        )
        if not predictions or predictions[0].boxes is None:
            continue

        for x1, y1, x2, y2 in predictions[0].boxes.xyxy.tolist():
            left, top = max(0, int(x1)), max(0, int(y1))
            right, bottom = min(frame.shape[1], int(x2)), min(frame.shape[0], int(y2))
            if right <= left or bottom <= top:
                continue
            yolo_detections += 1
            plate_crop = frame[top:bottom, left:right]
            best_ocr_confidence = 0.0
            ocr_read_detected = False
            for attempt in range(3):
                if attempt == 1:
                    ocr_crop = _enhance_plate_crop(plate_crop)
                elif attempt == 2:
                    if best_ocr_confidence >= 0.85:
                        break
                    ocr_crop = _threshold_plate_crop(plate_crop)
                else:
                    ocr_crop = plate_crop
                ocr_lines = _ocr_lines(ocr.ocr(ocr_crop, cls=False))
                ocr_read_detected = ocr_read_detected or bool(ocr_lines)
                best_ocr_confidence = max(
                    [best_ocr_confidence, *(confidence for _, confidence in ocr_lines)]
                )
                recognized = list(ocr_lines)
                if len(ocr_lines) > 1:
                    recognized.append((
                        " ".join(text for text, _ in ocr_lines),
                        min(confidence for _, confidence in ocr_lines),
                    ))
                for text, confidence in recognized:
                    normalized = _normalize_plate_read(text, target)
                    exact = normalized == target
                    if not exact and not _is_similar_plate(target, normalized):
                        continue
                    candidate = {
                        "detectedPlate": text.strip(),
                        "normalizedPlate": normalized,
                        "exact": exact,
                        "ocrConfidence": round(max(0.0, min(1.0, confidence)) * 100, 1),
                        "similarity": difflib.SequenceMatcher(None, target, normalized).ratio(),
                    }
                    previous = candidates.get(normalized)
                    if previous is None or (candidate["exact"], candidate["similarity"], candidate["ocrConfidence"]) > (
                        previous["exact"], previous["similarity"], previous["ocrConfidence"]
                    ):
                        candidates[normalized] = candidate
                    if exact:
                        break
                if any(candidate["exact"] for candidate in candidates.values()):
                    break
            if ocr_read_detected:
                ocr_read_detections += 1
            if any(candidate["exact"] for candidate in candidates.values()):
                break
        if any(candidate["exact"] for candidate in candidates.values()):
            break
    ordered = sorted(candidates.values(), key=lambda item: (
        item["exact"], item["similarity"], item["ocrConfidence"]
    ), reverse=True)
    if any(candidate["exact"] for candidate in ordered):
        return [candidate for candidate in ordered if candidate["exact"]][:1], yolo_detections, ocr_read_detections
    return ordered[:1], yolo_detections, ocr_read_detections


def _frame_matches(frame: Any, target: str) -> list[dict[str, Any]]:
    return _analyze_frame(frame, target)[0]


def _job_snapshot(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job["id"],
        "status": job["status"],
        "progress": job["progress"],
        "processedFrames": job["processedFrames"],
        "totalFrames": job["totalFrames"],
        "yoloDetections": job["yoloDetections"],
        "ocrReadDetections": job["ocrReadDetections"],
        "plate": job["plate"],
        "location": job["location"],
        "matches": job["matches"] if job["status"] == "complete" else [],
        "error": job["error"],
    }


def _combined_sample_count(frame_count: int, first_step: int, retry_step: int) -> int:
    overlap_step = math.lcm(first_step, retry_step)
    return (
        math.ceil(frame_count / first_step)
        + math.ceil(frame_count / retry_step)
        - math.ceil(frame_count / overlap_step)
    )


def _scan_video(job_id: str, video_path: str) -> None:
    capture = None
    try:
        capture = cv2.VideoCapture(video_path)
        if not capture.isOpened():
            raise ValueError("The uploaded file could not be opened as a supported video.")
        fps = float(capture.get(cv2.CAP_PROP_FPS))
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if not math.isfinite(fps) or fps <= 0 or frame_count <= 0:
            raise ValueError("The video does not report a usable frame rate or frame count.")
        if width <= 0 or height <= 0 or width * height > MAX_FRAME_PIXELS:
            raise ValueError("Video frames must be no larger than 16 megapixels.")
        duration = frame_count / fps
        if duration > MAX_VIDEO_SECONDS:
            raise ValueError("Videos longer than two hours are not supported.")
        job = _JOBS[job_id]
        retry_higher_rate = job.get("retryHigherRate", False)
        frame_step = max(
            1,
            math.ceil(fps),
            math.ceil(frame_count / (MAX_ANALYZED_FRAMES // 2))
            if retry_higher_rate else math.ceil(frame_count / MAX_ANALYZED_FRAMES),
        )
        retry_step = max(1, math.ceil(fps / 2), math.ceil(frame_count / MAX_ANALYZED_FRAMES))
        total_samples = (
            _combined_sample_count(frame_count, frame_step, retry_step)
            if retry_higher_rate else math.ceil(frame_count / frame_step)
        )
        while retry_higher_rate and total_samples > MAX_ANALYZED_FRAMES:
            retry_step += 1
            total_samples = _combined_sample_count(frame_count, frame_step, retry_step)
        target = job["normalizedPlate"]
        processed = 0
        yolo_detections = 0
        ocr_read_detections = 0
        next_allowed_exact = -1.0
        next_allowed_similar = -1.0
        exact_matches: list[dict[str, Any]] = []
        similar_matches: list[dict[str, Any]] = []
        with _JOBS_LOCK:
            _JOBS[job_id]["totalFrames"] = total_samples
            _JOBS[job_id]["status"] = "scanning"

        def scan_samples(sample_step: int, skip_step: int | None = None) -> int:
            nonlocal processed, yolo_detections, ocr_read_detections
            nonlocal next_allowed_exact, next_allowed_similar
            index = 0
            while True:
                ok, frame = capture.read()
                if not ok:
                    break
                stop_after_exact = False
                if index % sample_step == 0 and (skip_step is None or index % skip_step != 0):
                    timestamp = index / fps
                    candidates, frame_detections, frame_ocr_reads = _analyze_frame(frame, target)
                    stop_after_exact = bool(candidates and candidates[0]["exact"])
                    yolo_detections += frame_detections
                    ocr_read_detections += frame_ocr_reads
                    processed += 1
                    if candidates:
                        candidate = candidates[0]
                        next_allowed = next_allowed_exact if candidate["exact"] else next_allowed_similar
                        if timestamp >= next_allowed:
                            height, width = frame.shape[:2]
                            output_scale = min(1.0, 960 / max(width, height))
                            preview = frame
                            if output_scale < 1:
                                preview = cv2.resize(frame, (round(width * output_scale), round(height * output_scale)),
                                                     interpolation=cv2.INTER_AREA)
                            encoded_ok, encoded = cv2.imencode(
                                ".jpg", preview, [int(cv2.IMWRITE_JPEG_QUALITY), 82]
                            )
                            match = {
                                "timestampSeconds": round(timestamp, 2),
                                "timestamp": time.strftime("%H:%M:%S", time.gmtime(timestamp)),
                                "detectedPlate": candidate["detectedPlate"],
                                "normalizedPlate": candidate["normalizedPlate"],
                                "exact": candidate["exact"],
                                "similarity": round(candidate["similarity"], 3),
                                "ocrConfidence": candidate["ocrConfidence"],
                                "frameJpeg": base64.b64encode(encoded.tobytes()).decode("ascii") if encoded_ok else "",
                            }
                            result_group = exact_matches if candidate["exact"] else similar_matches
                            if len(result_group) < MAX_RESULTS:
                                result_group.append(match)
                            if candidate["exact"]:
                                next_allowed_exact = timestamp + 3
                            else:
                                next_allowed_similar = timestamp + 3
                    with _JOBS_LOCK:
                        job = _JOBS[job_id]
                        job["processedFrames"] = processed
                        job["yoloDetections"] = yolo_detections
                        job["ocrReadDetections"] = ocr_read_detections
                        job["progress"] = min(99, round(processed * 100 / total_samples))
                        job["matches"] = (exact_matches or similar_matches).copy()
                if stop_after_exact:
                    index += 1
                    break
                index += 1
            return index

        frame_total = scan_samples(frame_step)
        if frame_total == 0:
            raise ValueError("The video contains no readable frames.")
        if retry_higher_rate and not exact_matches:
            capture.release()
            capture = cv2.VideoCapture(video_path)
            if not capture.isOpened():
                raise ValueError("The video could not be reopened for the higher-rate retry.")
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "retrying"
            scan_samples(retry_step, frame_step)
        if exact_matches:
            total_samples = processed
        with _JOBS_LOCK:
            job = _JOBS[job_id]
            job["status"] = "complete"
            job["progress"] = 100
            job["processedFrames"] = processed
            job["totalFrames"] = total_samples
            job["yoloDetections"] = yolo_detections
            job["ocrReadDetections"] = ocr_read_detections
            job["matches"] = exact_matches or similar_matches
            job["completedAt"] = time.time()
        audit_event(job["owner"], "NUMBER PLATE VIDEO SEARCH COMPLETED",
                    "Completed an authorized video OCR search", "—",
                    {"jobId": job_id, "matchCount": len(job["matches"]),
                     "exactMatchCount": len(exact_matches),
                     "yoloDetectionCount": yolo_detections,
                     "ocrReadDetectionCount": ocr_read_detections})
    except Exception as exc:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job:
                job["status"] = "failed"
                job["error"] = str(exc)
                job["completedAt"] = time.time()
        if not isinstance(exc, ValueError):
            traceback.print_exc()
    finally:
        if capture is not None:
            capture.release()
        try:
            os.remove(video_path)
        except FileNotFoundError:
            pass
        except OSError:
            traceback.print_exc()
        expiry = threading.Timer(JOB_TTL_SECONDS, _expire_job, args=(job_id,))
        expiry.daemon = True
        expiry.start()


def _cleanup_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    with _JOBS_LOCK:
        expired = [
            job_id for job_id, job in _JOBS.items()
            if job["status"] in {"complete", "failed"} and job["completedAt"] < cutoff
        ]
        for job_id in expired:
            _JOBS.pop(job_id, None)


def _expire_job(job_id: str) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job and job["status"] in {"complete", "failed"}:
            _JOBS.pop(job_id, None)


def _reject(handler: Any, status: int, message: str) -> None:
    handler._json(status, {"error": message})


class _MultipartStream:
    def __init__(self, handler: Any, content_length: int) -> None:
        self.handler = handler
        self.remaining = content_length
        self.buffer = bytearray()

    def _fill(self, minimum: int) -> None:
        while len(self.buffer) < minimum and self.remaining:
            chunk = self.handler.rfile.read(min(64 * 1024, self.remaining))
            if not chunk:
                raise ValueError("Upload ended before the multipart request was complete.")
            self.remaining -= len(chunk)
            self.buffer.extend(chunk)

    def _until(self, delimiter: bytes, max_bytes: int) -> bytes:
        while True:
            index = self.buffer.find(delimiter)
            if index >= 0:
                if index > max_bytes:
                    raise ValueError("Multipart headers exceed the allowed size.")
                result = bytes(self.buffer[:index])
                del self.buffer[:index + len(delimiter)]
                return result
            if len(self.buffer) > max_bytes or not self.remaining:
                raise ValueError("Multipart headers are invalid or exceed the allowed size.")
            self._fill(len(self.buffer) + 1)

    def _stream_part(self, marker: bytes, consume: Any) -> bool:
        while True:
            index = self.buffer.find(marker)
            if index >= 0:
                if index:
                    consume(bytes(self.buffer[:index]))
                del self.buffer[:index + len(marker)]
                self._fill(2)
                suffix = bytes(self.buffer[:2])
                del self.buffer[:2]
                if suffix == b"\r\n":
                    return False
                if suffix != b"--":
                    raise ValueError("Multipart boundary is malformed.")
                if bytes(self.buffer).strip(b"\r\n"):
                    raise ValueError("Unexpected content after the multipart closing boundary.")
                self.buffer.clear()
                while self.remaining:
                    chunk = self.handler.rfile.read(min(64 * 1024, self.remaining))
                    if not chunk:
                        raise ValueError("Upload ended before the multipart request was complete.")
                    self.remaining -= len(chunk)
                    if chunk.strip(b"\r\n"):
                        raise ValueError("Unexpected content after the multipart closing boundary.")
                return True

            safe_length = len(self.buffer) - len(marker) + 1
            if safe_length > 0:
                consume(bytes(self.buffer[:safe_length]))
                del self.buffer[:safe_length]
            if not self.remaining:
                raise ValueError("Multipart closing boundary was not found.")
            self._fill(len(self.buffer) + 1)


def _parse_video_multipart(
    handler: Any, content_length: int, boundary: str
) -> tuple[dict[str, str], str | None, str, str, int]:
    reader = _MultipartStream(handler, content_length)
    boundary_bytes = boundary.encode("latin-1")
    if not boundary_bytes or len(boundary_bytes) > 200:
        raise ValueError("Multipart boundary is invalid.")
    if reader._until(b"\r\n", 4096) != b"--" + boundary_bytes:
        raise ValueError("Multipart opening boundary is invalid.")

    fields: dict[str, str] = {}
    video_path: str | None = None
    filename = ""
    extension = ""
    video_size = 0
    parser = email.parser.BytesHeaderParser(policy=email.policy.default)
    final_boundary = False
    try:
        while not final_boundary:
            header_bytes = reader._until(b"\r\n\r\n", 16 * 1024)
            part_headers = parser.parsebytes(header_bytes + b"\r\n")
            name = part_headers.get_param("name", header="Content-Disposition")
            part_filename = part_headers.get_filename()
            if not isinstance(name, str):
                raise ValueError("An uploaded form field has no name.")

            file_handle = None
            field_bytes = bytearray()
            if part_filename is not None:
                if name != "video" or video_path is not None:
                    raise ValueError("Upload exactly one video file.")
                extension = Path(part_filename).suffix.casefold()
                if extension not in ALLOWED_EXTENSIONS:
                    raise ValueError("Choose MP4, MOV, AVI, MKV, MPEG, WebM, or Hikvision DAV/H.264 footage.")
                filename = Path(part_filename).name[:255]
                file_handle = tempfile.NamedTemporaryFile(
                    prefix="rouge-plate-", suffix=extension, delete=False
                )
                video_path = file_handle.name

            def consume(chunk: bytes) -> None:
                nonlocal video_size
                if file_handle is not None:
                    video_size += len(chunk)
                    if video_size > MAX_UPLOAD_BYTES:
                        raise ValueError("Video upload must be no larger than 200 MB.")
                    file_handle.write(chunk)
                elif name in {"plate", "location", "retryHigherRate"}:
                    if len(field_bytes) + len(chunk) > 4096:
                        raise ValueError(f"The {name} field is too long.")
                    field_bytes.extend(chunk)

            try:
                final_boundary = reader._stream_part(b"\r\n--" + boundary_bytes, consume)
            finally:
                if file_handle is not None:
                    file_handle.close()
            if name in {"plate", "location", "retryHigherRate"}:
                if name in fields:
                    raise ValueError(f"Provide the {name} field only once.")
                fields[name] = field_bytes.decode("utf-8", "replace").strip()
    except Exception:
        if video_path:
            try:
                os.remove(video_path)
            except FileNotFoundError:
                pass
        raise
    return fields, video_path, filename, extension, video_size


def handle_get(handler: Any, path: str) -> bool:
    if path != "/api/camera/list" and not path.startswith("/api/plate-search/"):
        return False
    if handler._require_case_staff() is None:
        return True
    if path == "/api/camera/list":
        try:
            cameras = _load_configured_cameras()
        except ValueError as exc:
            _reject(handler, 500, str(exc))
            return True
        handler._json(200, {
            "cameras": [{"id": camera["id"], "name": camera["name"]} for camera in cameras]
        })
        return True
    if path == "/api/plate-search/capability":
        available, message = _capability()
        handler._json(200, {"available": available, "message": message})
        return True
    if path.startswith("/api/plate-search/jobs/"):
        job_id = path.removeprefix("/api/plate-search/jobs/")
        session_official = handler._session_official()
        if not session_official:
            _reject(handler, 401, "A valid officer session is required to view this search.")
            return True
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if not job:
                _reject(handler, 404, "Search job not found or expired.")
                return True
            if job["owner"] != session_official[0]:
                _reject(handler, 403, "This search job belongs to another officer.")
                return True
            snapshot = _job_snapshot(job)
        handler._json(200, {"job": snapshot})
        return True
    _reject(handler, 404, "Unknown number plate search route.")
    return True


def handle_post(handler: Any, path: str) -> bool:
    if path == "/api/camera/connect":
        if handler._require_case_staff() is None:
            return True
        if cv2 is None:
            _reject(handler, 503, "OpenCV is unavailable; camera connections cannot be tested.")
            return True
        try:
            payload = handler._body()
        except (ValueError, json.JSONDecodeError) as exc:
            _reject(handler, 400, f"Invalid request body: {exc}")
            return True
        camera_id = payload.get("camera_id")
        if not isinstance(camera_id, str) or not camera_id:
            _reject(handler, 400, "Select a configured camera.")
            return True
        try:
            cameras = _load_configured_cameras()
        except ValueError as exc:
            _reject(handler, 500, str(exc))
            return True
        camera = next((item for item in cameras if item["id"] == camera_id), None)
        if camera is None:
            _reject(handler, 404, "That camera is not in the administrator-configured list.")
            return True

        try:
            connected = connect_rtsp(camera["rtsp_url"])
        except Exception as exc:
            print(f"[plate-reader] Camera connection test failed: {type(exc).__name__}")
            handler._json(200, {"status": "failed", "error": "Could not open stream."})
            return True
        if connected:
            handler._json(200, {"status": "connected"})
        else:
            handler._json(200, {"status": "failed", "error": "Could not open stream."})
        return True

    if path != "/api/plate-search":
        return False
    if handler._require_case_staff() is None:
        return True
    available, message = _capability()
    if not available:
        _reject(handler, 503, message)
        return True

    content_type = email.message.Message()
    content_type["Content-Type"] = handler.headers.get("Content-Type", "")
    boundary = content_type.get_param("boundary", header="Content-Type")
    if content_type.get_content_type() != "multipart/form-data" or not boundary:
        _reject(handler, 400, "Upload must use multipart/form-data.")
        return True
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        _reject(handler, 400, "Upload has an invalid Content-Length.")
        return True
    if length <= 0 or length > MAX_UPLOAD_BYTES + 1024 * 32:
        _reject(handler, 413, "Video upload must be no larger than 200 MB.")
        return True

    try:
        fields, video_path, filename, extension, video_size = _parse_video_multipart(
            handler, length, boundary
        )
    except ValueError as exc:
        status = 413 if "200 MB" in str(exc) else 400
        _reject(handler, status, str(exc))
        return True
    except OSError as exc:
        traceback.print_exc()
        _reject(handler, 500, f"Could not store the uploaded video temporarily: {exc}")
        return True

    def reject_upload(status: int, message: str) -> bool:
        if video_path:
            try:
                os.remove(video_path)
            except FileNotFoundError:
                pass
        _reject(handler, status, message)
        return True

    plate = fields.get("plate", "")
    location = fields.get("location", "")
    retry_higher_rate_value = fields.get("retryHigherRate", "")
    if retry_higher_rate_value not in {"", "true"}:
        return reject_upload(400, "The higher-rate retry option is invalid.")
    retry_higher_rate = retry_higher_rate_value == "true"
    normalized_plate = normalize_plate(plate)
    if not 3 <= len(normalized_plate) <= 12 or not re.fullmatch(r"[A-Za-z0-9 -]+", plate):
        return reject_upload(400, "Enter a plate number containing 3 to 12 letters or digits.")
    if not location or len(location) > 160:
        return reject_upload(400, "Enter the footage location (up to 160 characters).")
    if not video_path or video_size <= 0:
        return reject_upload(400, "Choose a non-empty video file to search.")

    _cleanup_jobs()
    with _JOBS_LOCK:
        active_jobs = sum(job["status"] in {"queued", "scanning", "retrying"} for job in _JOBS.values())
        if active_jobs >= 3:
            return reject_upload(429, "The video-search queue is full. Wait for a current search to finish.")
        job_id = f"PL-{uuid.uuid4().hex[:12].upper()}"
        who = handler._session_official()[0]
        now = time.time()
        _JOBS[job_id] = {
            "id": job_id, "owner": who, "plate": plate.strip(), "normalizedPlate": normalized_plate,
            "location": location, "status": "queued", "progress": 0, "processedFrames": 0,
            "totalFrames": 0, "yoloDetections": 0, "ocrReadDetections": 0,
            "matches": [], "error": "",
            "retryHigherRate": retry_higher_rate,
            "createdAt": now,
            "completedAt": 0,
        }

    try:
        audit_event(who, "NUMBER PLATE VIDEO SEARCH SUBMITTED",
                    "Submitted an authorized video OCR search", "—",
                    {"jobId": job_id, "videoBytes": video_size, "videoExtension": extension})
        _WORKERS.submit(_scan_video, job_id, video_path)
    except Exception as exc:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        try:
            os.remove(video_path)
        except FileNotFoundError:
            pass
        traceback.print_exc()
        _reject(handler, 500, f"Could not queue the video search: {exc}")
        return True
    handler._json(202, {"job": {"id": job_id, "status": "queued"}})
    return True
