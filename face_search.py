"""Synthetic-dataset face search using YOLO, DeepFace, and FAISS."""

from __future__ import annotations

import base64
import binascii
import importlib.util
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from early_warning_service import DB_PATH, audit_event

try:
    import cv2
except ImportError:  # pragma: no cover - capability is reported to the user
    cv2 = None

try:
    import numpy as np
except ImportError:  # pragma: no cover - capability is reported to the user
    np = None

ROOT = Path(__file__).resolve().parent
_MODEL_SETTING = Path(os.environ.get(
    "ROUGE_FACE_YOLO_MODEL", str(ROOT / "data" / "vf_models" / "yolov8n-face.pt")
)).expanduser()
MODEL_PATH = _MODEL_SETTING if _MODEL_SETTING.is_absolute() else ROOT / _MODEL_SETTING
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_GALLERY_RECORDS = 500
MAX_RESULTS = 5
FACE_CONFIDENCE = 0.25
FACE_MODEL_NAME = "Facenet512"
FACE_MATCH_DISTANCE = 1.04
FACE_PHOTO_SIMILARITY_THRESHOLD = 80.0
_YOLO_MODEL: Any = None
_DEEPFACE: Any = None
_FAISS: Any = None
_MODELS_LOCK = threading.Lock()
_SEARCH_LOCK = threading.Lock()
_DATA_URL = re.compile(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})\Z")


class FaceSearchSetupError(RuntimeError):
    """A required face-search runtime component could not be initialized."""


def capability() -> tuple[bool, str]:
    if cv2 is None or np is None:
        return False, "OpenCV and NumPy are required for face search."
    missing = [
        package for package in ("ultralytics", "deepface", "faiss")
        if importlib.util.find_spec(package) is None
    ]
    if missing:
        return False, f"Missing face-search package(s): {', '.join(missing)}."
    if not MODEL_PATH.is_file():
        return False, (
            f"YOLO face weights are missing: {MODEL_PATH}. "
            "Set ROUGE_FACE_YOLO_MODEL to a compatible face-detection model."
        )
    return True, ""


def _require_cv2() -> Any:
    if cv2 is None:
        raise FaceSearchSetupError("OpenCV is required for face search.")
    return cv2


def _require_numpy() -> Any:
    if np is None:
        raise FaceSearchSetupError("NumPy is required for face search.")
    return np


def _get_models() -> tuple[Any, Any, Any]:
    global _YOLO_MODEL, _DEEPFACE, _FAISS
    with _MODELS_LOCK:
        if _YOLO_MODEL is None or _DEEPFACE is None or _FAISS is None:
            try:
                from ultralytics import YOLO
                from deepface import DeepFace
                import faiss
                _YOLO_MODEL = YOLO(str(MODEL_PATH))
            except (ImportError, OSError, RuntimeError) as exc:
                raise FaceSearchSetupError(f"Could not initialize the face-search models: {exc}") from exc
            _DEEPFACE = DeepFace
            _FAISS = faiss
    return _YOLO_MODEL, _DEEPFACE, _FAISS


def _decode_image(data_url: Any) -> Any:
    image_cv2 = _require_cv2()
    image_numpy = _require_numpy()
    if not isinstance(data_url, str):
        raise ValueError("An image data URL is required.")
    match = _DATA_URL.fullmatch(data_url)
    if not match:
        raise ValueError("Use a PNG, JPEG, or WebP image.")
    try:
        image_bytes = base64.b64decode(match.group(2), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("The image data is invalid.") from exc
    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("Images must be no larger than 5 MB.")
    image = image_cv2.imdecode(
        image_numpy.frombuffer(image_bytes, dtype=image_numpy.uint8),
        image_cv2.IMREAD_COLOR,
    )
    if image is None:
        raise ValueError("The selected file is not a readable image.")
    height, width = image.shape[:2]
    if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
        raise ValueError("Images must not exceed 16 megapixels.")
    return image


def _largest_face_box(model: Any, image: Any) -> tuple[int, int, int, int] | None:
    predictions = model.predict(source=image, verbose=False)
    boxes: list[tuple[int, int, int, int, int]] = []
    for prediction in predictions:
        if prediction.boxes is None:
            continue
        coordinates = prediction.boxes.xyxy.cpu().numpy()
        confidences = prediction.boxes.conf.cpu().numpy()
        height, width = image.shape[:2]
        for coordinates_row, confidence in zip(coordinates, confidences):
            if float(confidence) < FACE_CONFIDENCE:
                continue
            left, top, right, bottom = map(int, coordinates_row[:4])
            left, right = max(0, left), min(width, right)
            top, bottom = max(0, top), min(height, bottom)
            if right > left and bottom > top:
                boxes.append((left, top, right, bottom, (right - left) * (bottom - top)))
    if not boxes:
        return None
    left, top, right, bottom = max(boxes, key=lambda box: box[4])[:4]
    return left, top, right, bottom


def _get_embedding(image: Any, model: Any, deepface: Any) -> tuple[Any, tuple[int, int, int, int]] | None:
    image_numpy = _require_numpy()
    box = _largest_face_box(model, image)
    if box is None:
        return None
    left, top, right, bottom = box
    face_crop = image[top:bottom, left:right]
    try:
        representations = deepface.represent(
            img_path=face_crop,
            model_name=FACE_MODEL_NAME,
            detector_backend="skip",
            enforce_detection=False,
            align=False,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise FaceSearchSetupError(f"DeepFace could not create an embedding: {exc}") from exc
    if not representations:
        return None
    embedding = image_numpy.asarray(representations[0]["embedding"], dtype=image_numpy.float32)
    if embedding.ndim != 1 or embedding.size != 512:
        raise FaceSearchSetupError(
            f"DeepFace model {FACE_MODEL_NAME} returned an unexpected embedding shape."
        )
    norm = float(image_numpy.linalg.norm(embedding))
    if not image_numpy.isfinite(norm) or norm == 0:
        raise FaceSearchSetupError("DeepFace returned an invalid face embedding.")
    return image_numpy.ascontiguousarray(embedding / norm, dtype=image_numpy.float32), box


def _load_gallery() -> list[dict[str, str]]:
    connection = sqlite3.connect(DB_PATH, timeout=5)
    try:
        row = connection.execute(
            "SELECT data_json FROM app_workspace WHERE workspace_id='shared'"
        ).fetchone()
        cases = connection.execute(
            """SELECT public_ref, person_json, photos_json FROM missing_cases
               WHERE verified=1 AND status='Active' ORDER BY updated_epoch DESC LIMIT 500"""
        ).fetchall()
    finally:
        connection.close()
    workspace = json.loads(row[0]) if row else {"citizens": []}
    citizens = workspace.get("citizens", [])
    if not isinstance(citizens, list):
        raise ValueError("The saved synthetic citizen gallery is invalid.")
    gallery = [
        {"id": person["id"], "name": person["name"], "photo": person["photo"], "dataset": "Citizen"}
        for person in citizens
        if isinstance(person, dict)
        and isinstance(person.get("id"), str)
        and isinstance(person.get("name"), str)
        and isinstance(person.get("photo"), str)
        and person["photo"]
    ]
    for reference, person_json, photos_json in cases:
        person = json.loads(person_json)
        name = person.get("fullName", "")
        if not isinstance(name, str) or not name:
            continue
        photos = json.loads(photos_json)
        if not isinstance(photos, list):
            raise ValueError(f"Verified case {reference} has an invalid photo list.")
        for photo_index, photo in enumerate(photos, 1):
            if isinstance(photo, str) and photo:
                gallery.append({
                    "id": f"{reference}-{photo_index}",
                    "name": name,
                    "photo": photo,
                    "dataset": f"Case {reference}",
                })
    if len(gallery) > MAX_GALLERY_RECORDS:
        raise ValueError(f"The synthetic gallery exceeds the {MAX_GALLERY_RECORDS}-photo search limit.")
    return gallery


def _search(image_data: str, frame_number: int, gallery: list[dict[str, str]]) -> dict[str, Any]:
    image_numpy = _require_numpy()
    model, deepface, faiss = _get_models()
    query_image = _decode_image(image_data)
    query_result = _get_embedding(query_image, model, deepface)
    if query_result is None:
        return {
            "frameNumber": frame_number, "detected": False, "faceBox": None,
            "matches": [], "matchFound": False,
            "reason": "No face could be detected and encoded in this image.",
            "matchThreshold": FACE_MATCH_DISTANCE,
        }
    query_embedding, query_box = query_result

    reference_embeddings: list[Any] = []
    reference_records: list[dict[str, str]] = []
    for person in gallery:
        reference_image = _decode_image(person["photo"])
        reference_result = _get_embedding(reference_image, model, deepface)
        if reference_result is None:
            continue
        reference_embeddings.append(reference_result[0])
        reference_records.append(person)

    if not reference_embeddings:
        return {
            "frameNumber": frame_number, "detected": True,
            "faceBox": [query_box[0], query_box[1], query_box[2] - query_box[0], query_box[3] - query_box[1]],
            "matches": [], "matchFound": False,
            "reason": "No encodable photos are available in the synthetic search gallery.",
            "matchThreshold": FACE_MATCH_DISTANCE,
        }

    vectors = image_numpy.ascontiguousarray(reference_embeddings, dtype=image_numpy.float32)
    index = faiss.IndexFlatL2(vectors.shape[1])
    index.add(vectors)
    distances_squared, indices = index.search(
        image_numpy.ascontiguousarray(query_embedding.reshape(1, -1), dtype=image_numpy.float32),
        min(MAX_RESULTS, len(reference_records)),
    )
    matches = []
    for squared_distance, candidate_index in zip(distances_squared[0], indices[0]):
        if candidate_index < 0:
            continue
        distance = float(max(0.0, squared_distance) ** 0.5)
        person = reference_records[int(candidate_index)]
        matches.append({
            "id": person["id"],
            "name": person["name"],
            "dataset": person["dataset"],
            "distance": round(distance, 4),
            "similarity": round(max(0.0, min(1.0, 1.0 - distance * distance / 2.0)) * 100, 1),
            "matchFound": distance <= FACE_MATCH_DISTANCE,
        })
    if (
        matches
        and matches[0]["matchFound"]
        and matches[0]["similarity"] > FACE_PHOTO_SIMILARITY_THRESHOLD
    ):
        matches[0]["photo"] = reference_records[int(indices[0][0])]["photo"]
    return {
        "frameNumber": frame_number,
        "detected": True,
        "faceBox": [query_box[0], query_box[1], query_box[2] - query_box[0], query_box[3] - query_box[1]],
        "matches": matches,
        "matchFound": bool(matches and matches[0]["matchFound"]),
        "reason": "",
        "matchThreshold": FACE_MATCH_DISTANCE,
    }


def handle_get(handler: Any, path: str) -> bool:
    if path != "/api/face-search/capability":
        return False
    if not handler._require_case_staff():
        return True
    available, message = capability()
    handler._json(200, {"available": available, "message": message})
    return True


def handle_post(handler: Any, path: str, payload: dict[str, Any]) -> bool:
    if path != "/api/face-search":
        return False
    if not handler._require_case_staff():
        return True
    available, message = capability()
    if not available:
        handler._json(503, {"error": message})
        return True
    frame_number = payload.get("frameNumber")
    if not isinstance(frame_number, int) or isinstance(frame_number, bool) or frame_number < 1:
        handler._json(400, {"error": "A positive camera or upload frame number is required."})
        return True
    image_data = payload.get("image")
    if not isinstance(image_data, str):
        handler._json(400, {"error": "An image data URL is required."})
        return True
    try:
        with _SEARCH_LOCK:
            result = _search(image_data, frame_number, _load_gallery())
    except ValueError as exc:
        handler._json(400, {"error": str(exc)})
        return True
    except FaceSearchSetupError as exc:
        handler._json(503, {"error": str(exc)})
        return True
    except sqlite3.Error as exc:
        handler._json(503, {"error": f"Could not load the saved synthetic gallery: {exc}"})
        return True
    except RuntimeError as exc:
        handler._json(503, {"error": f"Face-search inference failed: {exc}"})
        return True
    audit_event(
        handler._who(), "SYNTHETIC FACE SEARCH",
        "Searched synthetic citizen and verified case photos using a captured or uploaded image",
        handler.headers.get("X-ROUGE-Case-Ref", "—"),
        {"frameNumber": frame_number, "candidateCount": len(result["matches"]),
         "matchFound": result.get("matchFound", False)},
    )
    handler._json(200, result)
    return True
