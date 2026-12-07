"""Face detection (YuNet) and deep neural face recognition (SFace) using OpenCV."""
import base64
import json
import os
import threading
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np

_BASE_DIR = os.path.abspath(os.path.dirname(__file__))
_YUNET_PATH = os.path.join(_BASE_DIR, "cv_models", "face_detection_yunet_2023mar.onnx")
_SFACE_PATH = os.path.join(_BASE_DIR, "cv_models", "face_recognition_sface_2021dec.onnx")

_ENGINE_LOCK = threading.Lock()
_DETECTOR = cv2.FaceDetectorYN.create(_YUNET_PATH, "", (320, 320), 0.50, 0.30, 5000)
_RECOGNIZER = cv2.FaceRecognizerSF.create(_SFACE_PATH, "")


@dataclass
class DetectedFace:
    """Detected face bounding box, 128-D SFace embeddings, quality score, and thumbnail."""

    box: Tuple[int, int, int, int]  # (x, y, w, h) in original image coords
    embedding: np.ndarray  # 128-D L2-normalized SFace vector
    alt_embedding: np.ndarray  # Horizontally flipped probe embedding for mirrored uploads
    quality_score: float
    thumbnail_jpeg: bytes


def decode_image_bytes(raw_bytes: bytes) -> Optional[np.ndarray]:
    """Decode raw image bytes (PNG/JPEG/WebP) into an OpenCV BGR image."""
    if not raw_bytes:
        return None
    arr = np.frombuffer(raw_bytes, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def decode_base64_image(data_url_or_b64: str) -> Optional[np.ndarray]:
    """Decode a base64 string or data URL into an OpenCV BGR image."""
    if not data_url_or_b64:
        return None
    payload = data_url_or_b64
    if "," in payload and payload.strip().startswith("data:"):
        payload = payload.split(",", 1)[1]
    try:
        raw = base64.b64decode(payload)
    except Exception:
        return None
    return decode_image_bytes(raw)


def _normalize_vec(vec: np.ndarray) -> np.ndarray:
    arr = vec.astype(np.float32).ravel()
    norm = float(np.linalg.norm(arr))
    return arr / norm if norm > 1e-6 else arr


def _resize_for_detection(image_bgr: np.ndarray, max_dim: int = 960) -> Tuple[np.ndarray, float]:
    """Downscale huge images for fast accurate YuNet detection; return (scaled_img, scale_factor)."""
    h, w = image_bgr.shape[:2]
    largest = max(h, w)
    if largest <= max_dim:
        return image_bgr, 1.0
    scale = max_dim / float(largest)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    resized = cv2.resize(image_bgr, (new_w, new_h), interpolation=cv2.INTER_AREA)
    return resized, scale


def _detect_yunet_rows(scaled_bgr: np.ndarray) -> np.ndarray:
    """Run YuNet detector under lock; returns Nx15 float array (empty if none)."""
    h, w = scaled_bgr.shape[:2]
    with _ENGINE_LOCK:
        _DETECTOR.setInputSize((w, h))
        _DETECTOR.setScoreThreshold(0.55)
        _, faces = _DETECTOR.detect(scaled_bgr)
        if faces is None or len(faces) == 0:
            _DETECTOR.setScoreThreshold(0.42)
            _, faces = _DETECTOR.detect(scaled_bgr)
    if faces is None or len(faces) == 0:
        return np.empty((0, 15), dtype=np.float32)
    # Sort largest bounding box first
    order = np.argsort(-(faces[:, 2] * faces[:, 3]))
    return faces[order]


def detect_faces(image_bgr: np.ndarray) -> List[Tuple[int, int, int, int]]:
    """Detect faces in a BGR image and return [(x, y, w, h), ...] sorted largest first."""
    if image_bgr is None or image_bgr.size == 0:
        return []
    scaled, scale = _resize_for_detection(image_bgr)
    rows = _detect_yunet_rows(scaled)
    boxes = []
    for row in rows:
        x, y, w, h = [int(round(v / scale)) for v in row[:4]]
        boxes.append((max(0, x), max(0, y), max(1, w), max(1, h)))
    return boxes


def analyze_all_faces(image_bgr: np.ndarray) -> List[DetectedFace]:
    """Detect all faces with 5 landmarks and extract 128-D SFace embeddings."""
    if image_bgr is None or image_bgr.size == 0:
        return []

    img_h, img_w = image_bgr.shape[:2]
    scaled, scale = _resize_for_detection(image_bgr)
    rows = _detect_yunet_rows(scaled)
    if len(rows) == 0:
        return []

    results: List[DetectedFace] = []
    for row in rows:
        with _ENGINE_LOCK:
            aligned = _RECOGNIZER.alignCrop(scaled, row)
            feat = _RECOGNIZER.feature(aligned)
            flipped_aligned = cv2.flip(aligned, 1)
            alt_feat = _RECOGNIZER.feature(flipped_aligned)

        embedding = _normalize_vec(feat)
        alt_embedding = _normalize_vec(alt_feat)

        x = max(0, int(round(row[0] / scale)))
        y = max(0, int(round(row[1] / scale)))
        w = max(1, int(round(row[2] / scale)))
        h = max(1, int(round(row[3] / scale)))

        # Quality metric combines detector score, sharpness, and face size
        det_score = float(row[14]) if len(row) > 14 else 0.8
        gray_aligned = cv2.cvtColor(aligned, cv2.COLOR_BGR2GRAY)
        lap_var = float(cv2.Laplacian(gray_aligned, cv2.CV_64F).var())
        sharpness = min(1.0, lap_var / 180.0)
        size_factor = min(1.0, min(w, h) / 120.0)
        quality = round(0.45 * det_score + 0.35 * sharpness + 0.20 * size_factor, 3)

        # Save padded crop thumbnail for encrypted admin preview
        pad_x = int(w * 0.20)
        pad_y = int(h * 0.20)
        x1 = max(0, x - pad_x)
        y1 = max(0, y - pad_y)
        x2 = min(img_w, x + w + pad_x)
        y2 = min(img_h, y + h + pad_y)
        crop = image_bgr[y1:y2, x1:x2]
        if crop.size == 0:
            crop = aligned
        thumb = cv2.resize(crop, (180, 180), interpolation=cv2.INTER_AREA)
        ok, encoded_thumb = cv2.imencode(".jpg", thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        thumb_bytes = encoded_thumb.tobytes() if ok else b""

        results.append(
            DetectedFace(
                box=(x, y, w, h),
                embedding=embedding,
                alt_embedding=alt_embedding,
                quality_score=quality,
                thumbnail_jpeg=thumb_bytes,
            )
        )
    return results


def serialize_embedding(embedding: np.ndarray) -> bytes:
    """Serialize float32 embedding to JSON bytes before encryption."""
    return json.dumps([round(float(v), 6) for v in embedding.tolist()]).encode("utf-8")


def deserialize_embedding(raw_bytes: bytes) -> np.ndarray:
    """Deserialize decrypted embedding bytes back into a float32 unit vector."""
    arr = np.array(json.loads(raw_bytes.decode("utf-8")), dtype=np.float32)
    return _normalize_vec(arr)


def cosine_similarity(vec_a: np.ndarray, vec_b: np.ndarray) -> float:
    """Compute cosine similarity between two unit-normalized vectors."""
    if vec_a.shape != vec_b.shape:
        return 0.0
    return float(np.dot(vec_a, vec_b))


def match_face_against_registry(
    probe: np.ndarray,
    registry_entries: Sequence[Tuple[int, np.ndarray]],
    threshold: float = 0.50,
    alt_probe: Optional[np.ndarray] = None,
) -> Tuple[Optional[int], float]:
    """
    Compare probe embedding against (student_db_id, stored_embedding) entries.
    Returns (best_student_db_id, best_similarity) if similarity >= threshold and unambiguous,
    else (None, best_similarity).
    """
    if not registry_entries:
        return None, 0.0

    best_by_student = {}
    for student_db_id, stored_vec in registry_entries:
        if stored_vec.shape != probe.shape:
            continue
        sim = cosine_similarity(probe, stored_vec)
        if alt_probe is not None and alt_probe.shape == stored_vec.shape:
            sim = max(sim, cosine_similarity(alt_probe, stored_vec))
        prev = best_by_student.get(student_db_id, -1.0)
        if sim > prev:
            best_by_student[student_db_id] = sim

    if not best_by_student:
        return None, 0.0

    ranked = sorted(best_by_student.items(), key=lambda kv: kv[1], reverse=True)
    best_student_id, best_score = ranked[0]
    if best_score < threshold:
        return None, best_score

    # Reject ambiguous near-ties between two different students above threshold
    if len(ranked) >= 2:
        second_score = ranked[1][1]
        if second_score >= threshold and (best_score - second_score) < 0.05:
            return None, best_score

    return best_student_id, best_score
