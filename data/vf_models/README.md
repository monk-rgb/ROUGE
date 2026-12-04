# Visual Forensics model assets

These files are the classic OpenCV Haar-cascade classifiers used by the Visual
Forensics face/eye detector in `vf_image.py`.

| File | Purpose | Size |
|---|---|---|
| `haarcascade_frontalface_default.xml` | Frontal-face detection | ~908 KB |
| `haarcascade_eye.xml` | Eye-region detection inside a face | ~333 KB |
| `haarcascade_profileface.xml` | Profile-face detection (optional) | ~809 KB |

## Provenance and licensing

- Source: the OpenCV project's `data/haarcascades` directory
  (`https://github.com/opencv/opencv/tree/4.x/data/haarcascades`).
- The OpenCV cascade data files are distributed under the Apache License 2.0
  (see the OpenCV repository `LICENSE` and `data/` notes). They are small,
  CPU-only, and require no GPU.

## Storage, hardware and performance

- Total on-disk footprint is under 2.5 MB.
- Detection runs on CPU with no additional runtime download.
- Typical cost is well under one second per image at moderate resolutions;
  `vf_image.detect_faces_and_eyes` downsamples large images before detection.

## What these models do and do not do

- They perform **shape detection only**. They do not recognise, verify, or
  identify people, and they must never be used as identity evidence.
- They are sensitive to head pose, occlusion, glasses, lighting and resolution.
  Non-frontal or low-resolution faces are frequently missed. A missed detection
  means "not detected by this model", not "no face present".
- If OpenCV (or its cascade API) is unavailable at runtime, the tool reports
  face/eye analysis as an **unsupported capability** rather than fabricating a
  result. See `data/vf_models/` detection helpers in `vf_image.py`.

## Face-search YOLO model

`yolov8n-face.pt` is the YOLOv8n face detector used by the separate Face Search
demo. It is the `yolov8n-face-lindevs.pt` asset from Lindevs YOLOv8-Face release
1.0.1, renamed to the application's default model path.

| SHA-256 | Source | License |
|---|---|---|
| `b038ca653b503453a94f6e12d76feca6840b2a97d7a1322b4498c5e922f29832` | [Lindevs YOLOv8-Face release 1.0.1](https://github.com/lindevs/yolov8-face/releases/tag/1.0.1) | [MIT](https://github.com/lindevs/yolov8-face/blob/master/LICENSE) |

The publisher reports training on WIDERFace; the dataset's terms are separate
from the model repository license. This model detects face regions only and is
not evidence of identity. The Face Search pipeline uses DeepFace for embeddings.

## Public YOLOv8 license-plate fallback

`yolov8n-license-plate-koushim.pt` is a generic, single-class YOLOv8n detector
used only when the Nigeria-specific plate detector and OCR do not produce an
exact read. It is not a replacement for the primary Nigeria-specific detector.

| SHA-256 | Source revision | Declared model license |
|---|---|---|
| `2d95861825bb4184404344c9cf809f40fd31dba785fe54e8ba5b9a3583789822` | [Koushim/yolov8-license-plate-detection, revision `9aaa5cd`](https://huggingface.co/Koushim/yolov8-license-plate-detection/tree/9aaa5cd490abe0c165882ba87f4f62658ab54d01) | MIT, as declared in the [model card](https://huggingface.co/Koushim/yolov8-license-plate-detection/blob/9aaa5cd490abe0c165882ba87f4f62658ab54d01/README.md) |

The model card describes YOLOv8n, one `license_plate` class, and 640×640
input resolution. It does not disclose the training dataset or report validation
metrics, and it does not establish Nigerian-plate performance. Treat fallback
detections as unverified, and validate on representative footage before use.
