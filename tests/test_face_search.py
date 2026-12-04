import base64
import json
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import face_search


class FakeFaissIndex:
    def __init__(self, _dimensions):
        self.vectors = None

    def add(self, vectors):
        self.vectors = vectors

    def search(self, query, count):
        distances = np.sum((self.vectors - query[0]) ** 2, axis=1)
        order = np.argsort(distances)[:count]
        return distances[order].reshape(1, -1), order.reshape(1, -1)


class FakeFaiss:
    IndexFlatL2 = FakeFaissIndex


class FaceSearchTests(unittest.TestCase):
    def test_decode_image_uses_opencv_and_rejects_untrusted_data_urls(self):
        image = np.zeros((24, 32, 3), dtype=np.uint8)
        encoded, buffer = face_search.cv2.imencode(".jpg", image)
        self.assertTrue(encoded)
        data_url = "data:image/jpeg;base64," + base64.b64encode(buffer).decode("ascii")

        decoded = face_search._decode_image(data_url)

        self.assertEqual(decoded.shape, (24, 32, 3))
        with self.assertRaisesRegex(ValueError, "PNG, JPEG, or WebP"):
            face_search._decode_image("data:image/svg+xml;base64,AAAA")

    def test_embedding_uses_yolo_crop_and_normalized_deepface_facenet512(self):
        class FakeTensor:
            def __init__(self, value):
                self.value = value

            def cpu(self):
                return self

            def numpy(self):
                return self.value

        boxes = SimpleNamespace(
            xyxy=FakeTensor(np.array([[2, 3, 12, 13]], dtype=np.float32)),
            conf=FakeTensor(np.array([0.9], dtype=np.float32)),
        )
        detector = mock.Mock()
        detector.predict.return_value = [SimpleNamespace(boxes=boxes)]
        deepface = mock.Mock()
        deepface.represent.return_value = [{"embedding": [3.0] + [0.0] * 511}]
        image = np.zeros((20, 30, 3), dtype=np.uint8)

        embedding, box = face_search._get_embedding(image, detector, deepface)

        self.assertEqual(box, (2, 3, 12, 13))
        self.assertEqual(embedding.shape, (512,))
        self.assertEqual(float(np.linalg.norm(embedding)), 1.0)
        kwargs = deepface.represent.call_args.kwargs
        self.assertEqual(kwargs["model_name"], "Facenet512")
        self.assertEqual(kwargs["detector_backend"], "skip")
        self.assertEqual(kwargs["enforce_detection"], False)
        self.assertEqual(kwargs["align"], False)
        self.assertEqual(kwargs["img_path"].shape, (10, 10, 3))

    def test_search_ranks_embeddings_and_applies_the_face_distance_threshold(self):
        gallery = [
            {"id": "C-1001", "name": "Nearest", "photo": "candidate-a", "dataset": "Citizen"},
            {"id": "C-1002", "name": "Farther", "photo": "candidate-b", "dataset": "Citizen"},
        ]
        embeddings = iter([
            (np.array([0.0, 0.0], dtype=np.float32), (1, 2, 21, 22)),
            (np.array([0.2, 0.0], dtype=np.float32), (1, 2, 21, 22)),
            (np.array([1.2, 0.0], dtype=np.float32), (1, 2, 21, 22)),
        ])
        with (
            mock.patch.object(face_search, "_get_models", return_value=(object(), object(), FakeFaiss)),
            mock.patch.object(face_search, "_decode_image", return_value=np.zeros((32, 32, 3))),
            mock.patch.object(face_search, "_get_embedding", side_effect=lambda *_args: next(embeddings)),
        ):
            result = face_search._search("query", 4, gallery)

        self.assertEqual(result["frameNumber"], 4)
        self.assertEqual(result["faceBox"], [1, 2, 20, 20])
        self.assertTrue(result["matchFound"])
        self.assertEqual(result["matches"][0]["id"], "C-1001")
        self.assertEqual(result["matches"][0]["similarity"], 98.0)
        self.assertTrue(result["matches"][0]["matchFound"])
        self.assertEqual(result["matches"][0]["photo"], "candidate-a")
        self.assertFalse(result["matches"][1]["matchFound"])

    def test_search_does_not_return_candidate_photo_at_or_below_display_threshold(self):
        gallery = [
            {"id": "C-1001", "name": "Nearest", "photo": "candidate-a", "dataset": "Citizen"},
        ]
        embeddings = iter([
            (np.array([0.0, 0.0], dtype=np.float32), (1, 2, 21, 22)),
            (np.array([np.sqrt(0.4), 0.0], dtype=np.float32), (1, 2, 21, 22)),
        ])
        with (
            mock.patch.object(face_search, "_get_models", return_value=(object(), object(), FakeFaiss)),
            mock.patch.object(face_search, "_decode_image", return_value=np.zeros((32, 32, 3))),
            mock.patch.object(face_search, "_get_embedding", side_effect=lambda *_args: next(embeddings)),
        ):
            result = face_search._search("query", 5, gallery)

        self.assertTrue(result["matches"][0]["matchFound"])
        self.assertLessEqual(result["matches"][0]["similarity"], face_search.FACE_PHOTO_SIMILARITY_THRESHOLD)
        self.assertNotIn("photo", result["matches"][0])

    def test_search_reports_no_detected_face_without_returning_candidates(self):
        with (
            mock.patch.object(face_search, "_get_models", return_value=(object(), object(), FakeFaiss)),
            mock.patch.object(face_search, "_decode_image", return_value=np.zeros((32, 32, 3))),
            mock.patch.object(face_search, "_get_embedding", return_value=None),
        ):
            result = face_search._search("query", 2, [])

        self.assertFalse(result["detected"])
        self.assertIsNone(result["faceBox"])
        self.assertEqual(result["matches"], [])
        self.assertIn("No face", result["reason"])

    def test_gallery_includes_workspace_citizens_and_verified_active_case_photos(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "face-search.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.execute("CREATE TABLE app_workspace (workspace_id TEXT, data_json TEXT)")
            connection.execute("CREATE TABLE missing_cases (public_ref TEXT, person_json TEXT, photos_json TEXT, verified INTEGER, status TEXT, updated_epoch REAL)")
            connection.execute(
                "INSERT INTO app_workspace VALUES ('shared', ?)",
                (json.dumps({"citizens": [{
                    "id": "C-2001", "name": "Synthetic Citizen",
                    "photo": "citizen-photo",
                }]}),),
            )
            connection.execute(
                "INSERT INTO missing_cases VALUES (?, ?, ?, 1, 'Active', 1)",
                ("CASE-1", json.dumps({"fullName": "Synthetic Case"}), json.dumps(["case-photo"])),
            )
            connection.execute(
                "INSERT INTO missing_cases VALUES (?, ?, ?, 1, 'Closed', 2)",
                ("CASE-2", json.dumps({"fullName": "Closed Case"}), json.dumps(["closed-photo"])),
            )
            connection.commit()
            connection.close()

            with mock.patch.object(face_search, "DB_PATH", db_path):
                gallery = face_search._load_gallery()

        self.assertEqual([item["name"] for item in gallery], ["Synthetic Citizen", "Synthetic Case"])
        self.assertEqual(gallery[1]["dataset"], "Case CASE-1")

    def test_post_rejects_an_unauthorized_session_before_searching(self):
        class FakeHandler:
            def __init__(self):
                self.status = None
                self.payload = None

            def _require_case_staff(self):
                self._json(403, {"error": "forbidden"})
                return None

            def _json(self, status, payload):
                self.status = status
                self.payload = payload

        handler = FakeHandler()
        with mock.patch.object(face_search, "capability", side_effect=AssertionError("must not check capability")):
            handled = face_search.handle_post(handler, "/api/face-search", {})

        self.assertTrue(handled)
        self.assertEqual(handler.status, 403)


if __name__ == "__main__":
    unittest.main()
