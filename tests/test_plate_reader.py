from __future__ import annotations

import io
import email.message
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

import plate_reader


class PlateReaderTests(unittest.TestCase):
    def test_camera_config_loads_admin_entries_with_rtsp_urls(self) -> None:
        cameras = [
            {"id": "gate-1", "name": "Gate 1", "rtsp_url": "rtsp://user:secret@192.0.2.10/stream"}
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "cameras.json"
            config_path.write_text(json.dumps(cameras), encoding="utf-8")
            with mock.patch.object(plate_reader, "CAMERA_CONFIG_PATH", config_path):
                loaded = plate_reader._load_configured_cameras()

        self.assertEqual(loaded, cameras)

    def test_camera_config_rejects_non_rtsp_urls(self) -> None:
        cameras = [{"id": "gate-1", "name": "Gate 1", "rtsp_url": "http://192.0.2.10/stream"}]
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = Path(temporary_directory) / "cameras.json"
            config_path.write_text(json.dumps(cameras), encoding="utf-8")
            with mock.patch.object(plate_reader, "CAMERA_CONFIG_PATH", config_path):
                with self.assertRaisesRegex(ValueError, "invalid RTSP URL"):
                    plate_reader._load_configured_cameras()

    def test_configured_camera_list_does_not_expose_rtsp_urls(self) -> None:
        camera_config = [
            {"id": "gate-1", "name": "Gate 1 - Entry", "rtsp_url": "rtsp://admin:secret@192.0.2.10/stream"}
        ]
        with (
            mock.patch.object(plate_reader, "_load_configured_cameras", return_value=camera_config),
        ):
            class FakeHandler:
                response: tuple[int, dict] | None = None

                def _require_case_staff(self) -> str:
                    return "Police officer"

                def _json(self, status: int, payload: dict) -> None:
                    self.response = (status, payload)

            handler = FakeHandler()
            self.assertTrue(plate_reader.handle_get(handler, "/api/camera/list"))

        self.assertEqual(handler.response, (200, {"cameras": [{"id": "gate-1", "name": "Gate 1 - Entry"}]}))

    def test_camera_connection_uses_only_configured_id_and_releases_capture(self) -> None:
        capture = mock.Mock()
        capture.isOpened.return_value = True
        cameras = [{"id": "gate-1", "name": "Gate 1", "rtsp_url": "rtsp://user:secret@192.0.2.10/stream"}]

        class FakeHandler:
            def _require_case_staff(self) -> str:
                return "Police officer"

            def _body(self) -> dict:
                return {"camera_id": "gate-1"}

            def _json(self, status: int, payload: dict) -> None:
                self.response = (status, payload)

        handler = FakeHandler()
        with (
            mock.patch.object(plate_reader, "_load_configured_cameras", return_value=cameras),
            mock.patch.object(plate_reader.cv2, "VideoCapture", return_value=capture) as video_capture,
        ):
            self.assertTrue(plate_reader.handle_post(handler, "/api/camera/connect"))

        video_capture.assert_called_once_with(cameras[0]["rtsp_url"])
        capture.release.assert_called_once_with()
        self.assertEqual(handler.response, (200, {"status": "connected"}))

    def test_failed_camera_connection_returns_plain_error_and_releases_capture(self) -> None:
        capture = mock.Mock()
        capture.isOpened.return_value = False
        cameras = [{"id": "gate-1", "name": "Gate 1", "rtsp_url": "rtsp://192.0.2.10/stream"}]

        class FakeHandler:
            def _require_case_staff(self) -> str:
                return "Police officer"

            def _body(self) -> dict:
                return {"camera_id": "gate-1"}

            def _json(self, status: int, payload: dict) -> None:
                self.response = (status, payload)

        handler = FakeHandler()
        with (
            mock.patch.object(plate_reader, "_load_configured_cameras", return_value=cameras),
            mock.patch.object(plate_reader.cv2, "VideoCapture", return_value=capture),
        ):
            self.assertTrue(plate_reader.handle_post(handler, "/api/camera/connect"))

        capture.release.assert_called_once_with()
        self.assertEqual(
            handler.response,
            (200, {"status": "failed", "error": "Could not open stream."}),
        )

    def test_unconfigured_camera_id_is_rejected_without_opening_stream(self) -> None:
        class FakeHandler:
            def _require_case_staff(self) -> str:
                return "Police officer"

            def _body(self) -> dict:
                return {"camera_id": "unlisted"}

            def _json(self, status: int, payload: dict) -> None:
                self.response = (status, payload)

        handler = FakeHandler()
        with (
            mock.patch.object(plate_reader, "_load_configured_cameras", return_value=[]),
            mock.patch.object(plate_reader.cv2, "VideoCapture") as video_capture,
        ):
            self.assertTrue(plate_reader.handle_post(handler, "/api/camera/connect"))

        video_capture.assert_not_called()
        self.assertEqual(handler.response[0], 404)

    def test_normalize_plate_removes_spaces_and_separators(self) -> None:
        self.assertEqual(plate_reader.normalize_plate("abC-123.xy\n"), "ABC123XY")
        self.assertEqual(plate_reader.normalize_plate("VK 69 KXU"), "VK69KXU")

    def test_plate_read_corrects_confusables_in_expected_letter_and_digit_positions(self) -> None:
        self.assertEqual(plate_reader._normalize_plate_read("5I2-8G0", "SIZ8G0"), "SIZ8G0")
        self.assertEqual(plate_reader._normalize_plate_read("347-123-45", "EAT12345"), "EAT12345")
        self.assertEqual(plate_reader._normalize_plate_read("ABCI23DE", "ABC123DE"), "ABC123DE")
        self.assertEqual(plate_reader._normalize_plate_read("ABC IZE XY", "ABC123XY"), "ABC123XY")
        self.assertEqual(plate_reader._normalize_plate_read("ABC IZE 8Y", "ABC123BY"), "ABC123BY")
        self.assertEqual(plate_reader._normalize_plate_read("W88 ZXH", "WBBZXH"), "WBBZXH")
        self.assertEqual(plate_reader._normalize_plate_read("VK 69 KXU", "VK69KXU"), "VK69KXU")
        self.assertEqual(plate_reader.normalize_plate("ABC-518"), "ABC518")

    def test_hikvision_recording_extensions_are_accepted(self) -> None:
        self.assertTrue({".dav", ".264", ".h264"}.issubset(plate_reader.ALLOWED_EXTENSIONS))

    def test_model_loader_uses_primary_and_public_weights_and_starts_ocr_worker(self) -> None:
        yolo_model, public_model, ocr_worker = object(), object(), object()
        yolo_factory = mock.Mock(side_effect=[yolo_model, public_model])
        modules = {
            "ultralytics": types.SimpleNamespace(YOLO=yolo_factory),
        }
        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(plate_reader, "_YOLO_MODEL", None),
            mock.patch.object(plate_reader, "_PUBLIC_YOLO_MODEL", None),
            mock.patch.object(plate_reader, "_OCR_ENGINE", None),
            mock.patch.object(
                plate_reader, "_PaddleOCRWorker", return_value=ocr_worker
            ) as worker_factory,
        ):
            loaded_models, loaded_ocr = plate_reader._get_models()

        self.assertEqual(loaded_models, [yolo_model, public_model])
        self.assertIs(loaded_ocr, ocr_worker)
        worker_factory.assert_called_once_with()
        yolo_factory.assert_has_calls([
            mock.call(str(plate_reader.MODEL_PATH)),
            mock.call(str(plate_reader.PUBLIC_MODEL_PATH)),
        ])

    def test_ocr_lines_accepts_worker_serialized_results(self) -> None:
        self.assertEqual(
            plate_reader._ocr_lines([("ABC 123 XY", 0.97)]),
            [("ABC 123 XY", 0.97)],
        )

    def test_frame_matching_localizes_with_yolo_and_reads_the_plate_crop(self) -> None:
        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[10, 20, 110, 60]]
        prediction = mock.Mock(boxes=boxes)
        detector = mock.Mock()
        detector.predict.return_value = [prediction]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [100, 0], [100, 40], [0, 40]], ("abc-123 xy", 0.923)
        ]]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(frame, "ABC123XY")

        self.assertEqual(matches[0]["detectedPlate"], "abc-123 xy")
        self.assertEqual(matches[0]["normalizedPlate"], "ABC123XY")
        self.assertTrue(matches[0]["exact"])
        self.assertEqual(matches[0]["ocrConfidence"], 92.3)
        detector.predict.assert_called_once_with(
            source=frame, imgsz=960, conf=0.15, iou=0.5, max_det=50, verbose=False
        )
        crop = recognizer.ocr.call_args.args[0]
        self.assertEqual(crop.shape, (40, 100, 3))
        np.testing.assert_array_equal(crop, frame[20:60, 10:110])

    def test_frame_matching_corrects_confusable_digits_in_letter_prefix(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("5I2 8G0", 0.91)
        ]]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(
                np.zeros((10, 20, 3), dtype=np.uint8), "SIZ8G0"
            )

        self.assertEqual(matches[0]["normalizedPlate"], "SIZ8G0")
        self.assertTrue(matches[0]["exact"])

    def test_frame_matching_reads_w88_zxh_as_requested_wbb_zxh(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("W88-ZXH", 0.854)
        ]]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(
                np.zeros((10, 20, 3), dtype=np.uint8), "WBBZXH"
            )

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["detectedPlate"], "W88-ZXH")
        self.assertEqual(matches[0]["normalizedPlate"], "WBBZXH")
        self.assertTrue(matches[0]["exact"])

    def test_frame_matching_retries_with_upscaled_contrast_enhanced_crop(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.side_effect = [
            [],
            [[[
                [[0, 0], [40, 0], [40, 20], [0, 20]], ("ABC123", 0.89)
            ]]],
        ]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(
                np.zeros((10, 20, 3), dtype=np.uint8), "ABC123"
            )

        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0]["exact"])
        self.assertEqual(recognizer.ocr.call_count, 2)
        enhanced_crop = recognizer.ocr.call_args_list[1].args[0]
        self.assertEqual(enhanced_crop.shape, (20, 40, 3))

    def test_frame_matching_uses_threshold_fallback_for_low_confidence_reads(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        low_confidence_read = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("ABC12B", 0.4)
        ]]]
        exact_read = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("ABC123", 0.92)
        ]]]
        recognizer.ocr.side_effect = [low_confidence_read, low_confidence_read, exact_read]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(
                np.zeros((10, 20, 3), dtype=np.uint8), "ABC123"
            )

        self.assertTrue(matches[0]["exact"])
        self.assertEqual(recognizer.ocr.call_count, 3)
        threshold_crop = recognizer.ocr.call_args_list[2].args[0]
        self.assertEqual(threshold_crop.shape, (20, 40, 3))

    def test_frame_matching_uses_public_detector_when_primary_finds_no_plate(self) -> None:
        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        primary = mock.Mock()
        primary.predict.return_value = [mock.Mock(boxes=None)]
        fallback_boxes = mock.Mock()
        fallback_boxes.xyxy.tolist.return_value = [[10, 20, 110, 60]]
        fallback = mock.Mock()
        fallback.predict.return_value = [mock.Mock(boxes=fallback_boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [100, 0], [100, 40], [0, 40]], ("ABC123", 0.9)
        ]]]

        with mock.patch.object(
            plate_reader, "_get_models", return_value=([primary, fallback], recognizer)
        ):
            matches = plate_reader._frame_matches(frame, "ABC123")

        self.assertEqual(len(matches), 1)
        self.assertTrue(matches[0]["exact"])
        primary.predict.assert_called_once()
        fallback.predict.assert_called_once()

    def test_frame_matching_ignores_nonmatching_paddleocr_text(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("XYZ 999", 0.99)
        ]]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(np.zeros((10, 20, 3), dtype=np.uint8), "ABC123")

        self.assertEqual(matches, [])

    def test_frame_matching_returns_similar_plate_text_and_confidence(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("ABC 128", 0.87)
        ]]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(np.zeros((10, 20, 3), dtype=np.uint8), "ABC123")

        self.assertEqual(matches[0]["detectedPlate"], "ABC 128")
        self.assertFalse(matches[0]["exact"])
        self.assertEqual(matches[0]["ocrConfidence"], 87.0)

    def test_frame_matching_joins_text_wrapped_across_ocr_lines(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 60, 30]]
        detector = mock.Mock()
        detector.predict.return_value = [mock.Mock(boxes=boxes)]
        recognizer = mock.Mock()
        recognizer.ocr.return_value = [[
            [[[0, 0], [30, 0], [30, 10], [0, 10]], ("VK69", 0.94)],
            [[[0, 12], [30, 12], [30, 22], [0, 22]], ("KXU", 0.91)],
        ]]

        with mock.patch.object(plate_reader, "_get_models", return_value=(detector, recognizer)):
            matches = plate_reader._frame_matches(np.zeros((30, 60, 3), dtype=np.uint8), "VK69KXU")

        self.assertEqual(matches[0]["detectedPlate"], "VK69 KXU")
        self.assertEqual(matches[0]["normalizedPlate"], "VK69KXU")
        self.assertTrue(matches[0]["exact"])
        self.assertEqual(matches[0]["ocrConfidence"], 91.0)

    def test_frame_analysis_separates_yolo_detections_from_ocr_reads(self) -> None:
        boxes = mock.Mock()
        boxes.xyxy.tolist.return_value = [[0, 0, 20, 10], [20, 0, 40, 10]]
        primary = mock.Mock()
        primary.predict.return_value = [mock.Mock(boxes=boxes)]
        fallback = mock.Mock()
        fallback.predict.return_value = [mock.Mock(boxes=None)]
        recognizer = mock.Mock()
        ocr_read = [[[
            [[0, 0], [20, 0], [20, 10], [0, 10]], ("XYZ 999", 0.70)
        ]]]
        recognizer.ocr.side_effect = [[], [], [], ocr_read, ocr_read, ocr_read]

        with mock.patch.object(
            plate_reader, "_get_models", return_value=([primary, fallback], recognizer)
        ):
            matches, yolo_detections, ocr_read_detections = plate_reader._analyze_frame(
                np.zeros((10, 40, 3), dtype=np.uint8), "ABC123"
            )

        self.assertEqual(matches, [])
        self.assertEqual(yolo_detections, 2)
        self.assertEqual(ocr_read_detections, 1)

    def test_video_scan_updates_progress_and_returns_timestamped_frame(self) -> None:
        class FakeCapture:
            def __init__(self, _path: str) -> None:
                self.frames = [np.zeros((20, 40, 3), dtype=np.uint8) for _ in range(32)]

            def isOpened(self) -> bool:
                return True

            def get(self, prop: int) -> float:
                values = {
                    plate_reader.cv2.CAP_PROP_FPS: 8,
                    plate_reader.cv2.CAP_PROP_FRAME_COUNT: 32,
                    plate_reader.cv2.CAP_PROP_FRAME_WIDTH: 40,
                    plate_reader.cv2.CAP_PROP_FRAME_HEIGHT: 20,
                }
                return values[prop]

            def read(self) -> tuple[bool, np.ndarray | None]:
                if not self.frames:
                    return False, None
                return True, self.frames.pop(0)

            def release(self) -> None:
                return None

        with tempfile.NamedTemporaryFile(delete=False) as video:
            video_path = video.name
        plate_reader._JOBS["PL-UNIT"] = {
            "id": "PL-UNIT", "owner": "unit", "plate": "ABC123", "normalizedPlate": "ABC123",
            "location": "Test location", "status": "queued", "progress": 0,
            "processedFrames": 0, "totalFrames": 0, "yoloDetections": 0,
            "ocrReadDetections": 0, "matches": [], "error": "",
            "createdAt": 0, "completedAt": 0,
        }
        try:
            with (
                mock.patch.object(plate_reader.cv2, "VideoCapture", FakeCapture),
                mock.patch.object(
                    plate_reader,
                    "_analyze_frame",
                    side_effect=[
                        ([{"detectedPlate":"ABC12B", "normalizedPlate":"ABC12B",
                           "exact":False, "similarity":0.833, "ocrConfidence":88.2}], 1, 1),
                        ([{"detectedPlate":"ABC123", "normalizedPlate":"ABC123",
                           "exact":True, "similarity":1.0, "ocrConfidence":91.0}], 1, 1),
                        ([], 0, 0), ([], 0, 0),
                    ],
                ),
                mock.patch.object(plate_reader, "audit_event"),
            ):
                plate_reader._scan_video("PL-UNIT", video_path)
            result = plate_reader._JOBS["PL-UNIT"]
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["progress"], 100)
            self.assertEqual(result["processedFrames"], 2)
            self.assertEqual(result["totalFrames"], 2)
            self.assertEqual(len(result["matches"]), 1)
            self.assertEqual(result["matches"][0]["timestamp"], "00:00:01")
            self.assertEqual(result["matches"][0]["detectedPlate"], "ABC123")
            self.assertTrue(result["matches"][0]["exact"])
            self.assertTrue(result["matches"][0]["frameJpeg"])
            self.assertEqual(result["yoloDetections"], 2)
            self.assertEqual(result["ocrReadDetections"], 2)
            self.assertFalse(Path(video_path).exists())
        finally:
            plate_reader._JOBS.pop("PL-UNIT", None)
            if Path(video_path).exists():
                Path(video_path).unlink()

    def test_video_scan_retries_unsampled_frames_at_higher_rate_when_enabled(self) -> None:
        class FakeCapture:
            def __init__(self, _path: str) -> None:
                self.frames = [np.zeros((20, 40, 3), dtype=np.uint8) for _ in range(16)]

            def isOpened(self) -> bool:
                return True

            def get(self, prop: int) -> float:
                values = {
                    plate_reader.cv2.CAP_PROP_FPS: 8,
                    plate_reader.cv2.CAP_PROP_FRAME_COUNT: 16,
                    plate_reader.cv2.CAP_PROP_FRAME_WIDTH: 40,
                    plate_reader.cv2.CAP_PROP_FRAME_HEIGHT: 20,
                }
                return values[prop]

            def read(self) -> tuple[bool, np.ndarray | None]:
                if not self.frames:
                    return False, None
                return True, self.frames.pop(0)

            def release(self) -> None:
                return None

        with tempfile.NamedTemporaryFile(delete=False) as video:
            video_path = video.name
        plate_reader._JOBS["PL-RETRY"] = {
            "id": "PL-RETRY", "owner": "unit", "plate": "ABC123", "normalizedPlate": "ABC123",
            "location": "Test location", "status": "queued", "progress": 0,
            "processedFrames": 0, "totalFrames": 0, "yoloDetections": 0,
            "ocrReadDetections": 0, "matches": [], "error": "",
            "retryHigherRate": True, "createdAt": 0, "completedAt": 0,
        }
        exact_read = {
            "detectedPlate": "ABC123", "normalizedPlate": "ABC123", "exact": True,
            "similarity": 1.0, "ocrConfidence": 91.0,
        }
        try:
            with (
                mock.patch.object(plate_reader.cv2, "VideoCapture", side_effect=FakeCapture) as video_capture,
                mock.patch.object(
                    plate_reader, "_analyze_frame",
                    side_effect=[([], 0, 0), ([], 0, 0), ([], 0, 0), ([exact_read], 1, 1)],
                ),
                mock.patch.object(plate_reader, "audit_event"),
            ):
                plate_reader._scan_video("PL-RETRY", video_path)
            result = plate_reader._JOBS["PL-RETRY"]
            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["processedFrames"], 4)
            self.assertEqual(result["totalFrames"], 4)
            self.assertEqual(result["matches"][0]["timestampSeconds"], 1.5)
            self.assertTrue(result["matches"][0]["exact"])
            self.assertEqual(result["yoloDetections"], 1)
            self.assertEqual(result["ocrReadDetections"], 1)
            self.assertEqual(video_capture.call_count, 2)
            self.assertFalse(Path(video_path).exists())
        finally:
            plate_reader._JOBS.pop("PL-RETRY", None)
            if Path(video_path).exists():
                Path(video_path).unlink()

    def test_video_scan_returns_similar_read_with_frame_when_exact_is_absent(self) -> None:
        class FakeCapture:
            def __init__(self, _path: str) -> None:
                self.frames = [np.zeros((20, 40, 3), dtype=np.uint8) for _ in range(8)]

            def isOpened(self) -> bool:
                return True

            def get(self, prop: int) -> float:
                values = {
                    plate_reader.cv2.CAP_PROP_FPS: 2,
                    plate_reader.cv2.CAP_PROP_FRAME_COUNT: 8,
                    plate_reader.cv2.CAP_PROP_FRAME_WIDTH: 40,
                    plate_reader.cv2.CAP_PROP_FRAME_HEIGHT: 20,
                }
                return values[prop]

            def read(self) -> tuple[bool, np.ndarray | None]:
                if not self.frames:
                    return False, None
                return True, self.frames.pop(0)

            def release(self) -> None:
                return None

        with tempfile.NamedTemporaryFile(delete=False) as video:
            video_path = video.name
        plate_reader._JOBS["PL-SIMILAR"] = {
            "id":"PL-SIMILAR", "owner":"unit", "plate":"ABC123", "normalizedPlate":"ABC123",
            "location":"Test location", "status":"queued", "progress":0,
            "processedFrames":0, "totalFrames":0, "yoloDetections":0,
            "ocrReadDetections":0, "matches":[], "error":"",
            "createdAt":0, "completedAt":0,
        }
        similar_read = {
            "detectedPlate":"ABC 128", "normalizedPlate":"ABC128", "exact":False,
            "similarity":0.833, "ocrConfidence":87.0,
        }
        try:
            with (
                mock.patch.object(plate_reader.cv2, "VideoCapture", FakeCapture),
                mock.patch.object(
                    plate_reader, "_analyze_frame",
                    side_effect=[([similar_read], 1, 1), ([], 0, 0), ([], 0, 0), ([], 0, 0)],
                ),
                mock.patch.object(plate_reader, "audit_event"),
            ):
                plate_reader._scan_video("PL-SIMILAR", video_path)
            result = plate_reader._JOBS["PL-SIMILAR"]
            self.assertEqual(result["status"], "complete")
            self.assertEqual(len(result["matches"]), 1)
            self.assertEqual(result["matches"][0]["detectedPlate"], "ABC 128")
            self.assertFalse(result["matches"][0]["exact"])
            self.assertTrue(result["matches"][0]["frameJpeg"])
            self.assertEqual(result["yoloDetections"], 1)
            self.assertEqual(result["ocrReadDetections"], 1)
        finally:
            plate_reader._JOBS.pop("PL-SIMILAR", None)
            if Path(video_path).exists():
                Path(video_path).unlink()

    def test_video_scan_reports_yolo_and_ocr_counts_when_no_plate_text_matches(self) -> None:
        class FakeCapture:
            def __init__(self, _path: str) -> None:
                self.frames = [np.zeros((20, 40, 3), dtype=np.uint8) for _ in range(4)]

            def isOpened(self) -> bool:
                return True

            def get(self, prop: int) -> float:
                values = {
                    plate_reader.cv2.CAP_PROP_FPS: 1,
                    plate_reader.cv2.CAP_PROP_FRAME_COUNT: 4,
                    plate_reader.cv2.CAP_PROP_FRAME_WIDTH: 40,
                    plate_reader.cv2.CAP_PROP_FRAME_HEIGHT: 20,
                }
                return values[prop]

            def read(self) -> tuple[bool, np.ndarray | None]:
                if not self.frames:
                    return False, None
                return True, self.frames.pop(0)

            def release(self) -> None:
                return None

        with tempfile.NamedTemporaryFile(delete=False) as video:
            video_path = video.name
        plate_reader._JOBS["PL-NO-MATCH"] = {
            "id": "PL-NO-MATCH", "owner": "unit", "plate": "ABC123",
            "normalizedPlate": "ABC123", "location": "Test location",
            "status": "queued", "progress": 0, "processedFrames": 0,
            "totalFrames": 0, "yoloDetections": 0, "ocrReadDetections": 0,
            "matches": [], "error": "", "createdAt": 0, "completedAt": 0,
        }
        try:
            with (
                mock.patch.object(plate_reader.cv2, "VideoCapture", FakeCapture),
                mock.patch.object(
                    plate_reader, "_analyze_frame",
                    side_effect=[([], 2, 0), ([], 1, 1), ([], 0, 0), ([], 1, 1)],
                ),
                mock.patch.object(plate_reader, "audit_event"),
            ):
                plate_reader._scan_video("PL-NO-MATCH", video_path)
            snapshot = plate_reader._job_snapshot(plate_reader._JOBS["PL-NO-MATCH"])
            self.assertEqual(snapshot["status"], "complete")
            self.assertEqual(snapshot["matches"], [])
            self.assertEqual(snapshot["yoloDetections"], 4)
            self.assertEqual(snapshot["ocrReadDetections"], 2)
        finally:
            plate_reader._JOBS.pop("PL-NO-MATCH", None)
            if Path(video_path).exists():
                Path(video_path).unlink()

    def test_authenticated_multipart_upload_queues_a_search(self) -> None:
        boundary = "plate-test-boundary"
        parts = [
            ("video", "clip.mp4", b"video-bytes"),
            ("plate", None, b"ABC-123"),
            ("location", None, b"Main entrance"),
            ("retryHigherRate", None, b"true"),
        ]
        body = bytearray()
        for name, filename, data in parts:
            disposition = f'form-data; name="{name}"'
            if filename:
                disposition += f'; filename="{filename}"'
            body.extend(f"--{boundary}\r\nContent-Disposition: {disposition}\r\n".encode())
            if filename:
                body.extend(b"Content-Type: video/mp4\r\n")
            body.extend(b"\r\n" + data + b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        class FakeHandler:
            def __init__(self) -> None:
                self.headers = email.message.Message()
                self.headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
                self.headers["Content-Length"] = str(len(body))
                self.rfile = io.BytesIO(body)
                self.response: tuple[int, dict] | None = None

            def _require_case_staff(self) -> str:
                return "Police officer"

            def _session_official(self) -> tuple[str, str]:
                return "plate-test-officer", "Police officer"

            def _json(self, status: int, payload: dict) -> None:
                self.response = (status, payload)

        handler = FakeHandler()
        with (
            mock.patch.object(plate_reader, "_capability", return_value=(True, "")),
            mock.patch.object(plate_reader._WORKERS, "submit") as submit,
            mock.patch.object(plate_reader, "audit_event"),
        ):
            self.assertTrue(plate_reader.handle_post(handler, "/api/plate-search"))
        self.assertEqual(handler.response[0], 202)
        job_id = handler.response[1]["job"]["id"]
        queued_job = plate_reader._JOBS.pop(job_id)
        self.assertEqual(queued_job["plate"], "ABC-123")
        self.assertEqual(queued_job["location"], "Main entrance")
        self.assertTrue(queued_job["retryHigherRate"])
        video_path = submit.call_args.args[2]
        self.assertTrue(Path(video_path).is_file())
        Path(video_path).unlink()

    def test_search_job_is_private_to_its_submitting_officer(self) -> None:
        class FakeHandler:
            response: tuple[int, dict] | None = None

            def _require_case_staff(self) -> str:
                return "Police officer"

            def _session_official(self) -> tuple[str, str]:
                return "another-officer", "Police officer"

            def _json(self, status: int, payload: dict) -> None:
                self.response = (status, payload)

        plate_reader._JOBS["PL-PRIVATE"] = {
            "id": "PL-PRIVATE", "owner": "original-officer", "plate": "ABC123",
            "normalizedPlate": "ABC123", "location": "Test", "status": "complete",
            "progress": 100, "processedFrames": 2, "totalFrames": 2,
            "yoloDetections": 0, "ocrReadDetections": 0, "matches": [],
            "error": "", "createdAt": 1, "completedAt": 1,
        }
        try:
            handler = FakeHandler()
            self.assertTrue(plate_reader.handle_get(handler, "/api/plate-search/jobs/PL-PRIVATE"))
            self.assertEqual(handler.response[0], 403)
        finally:
            plate_reader._JOBS.pop("PL-PRIVATE", None)


if __name__ == "__main__":
    unittest.main()
