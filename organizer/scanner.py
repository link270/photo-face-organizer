"""Read photos and run the face models locally with OpenCV."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.request import Request, urlopen

import cv2
import numpy as np
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

if TYPE_CHECKING:
    from .catalog import Catalog


register_heif_opener(thumbnails=False)

_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif"}
_MAX_IMAGE_EDGE = 1600
_DOWNLOAD_CHUNK = 1024 * 1024
_ZOO_URL = (
    "https://media.githubusercontent.com/media/opencv/opencv_zoo/"
    "48b10fa505aeb51fbd127fc60a5c660040e823b7/models/"
)


@dataclass(frozen=True)
class _Model:
    filename: str
    directory: str
    size: int
    sha256: str


# The sizes and digests are the Git LFS pointers from the pinned Zoo revision.
_YUNET = _Model(
    "face_detection_yunet_2023mar.onnx",
    "face_detection_yunet",
    232589,
    "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
)
_SFACE = _Model(
    "face_recognition_sface_2021dec.onnx",
    "face_recognition_sface",
    38696353,
    "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
)


@dataclass
class ScanResult:
    scanned: int = 0
    unchanged: int = 0
    faces: int = 0
    errors: list[str] = field(default_factory=list)
    missing_reconciled: bool = False


def _verified_model(path: Path, model: _Model) -> bytes:
    with path.open("rb") as source:
        data = source.read(model.size + 1)
    if len(data) != model.size or hashlib.sha256(data).hexdigest() != model.sha256:
        raise ValueError(f"{model.filename} failed its size or SHA-256 check.")
    return data


def _download_model(model_dir: Path, model: _Model) -> None:
    target = model_dir / model.filename
    try:
        _verified_model(target, model)
        return
    except (FileNotFoundError, ValueError):
        pass

    request = Request(
        f"{_ZOO_URL}{model.directory}/{model.filename}",
        headers={"User-Agent": "PhotoFaceOrganizer"},
    )
    temporary_path = None
    try:
        with urlopen(request, timeout=45) as response:
            with tempfile.NamedTemporaryFile(dir=model_dir, suffix=".part", delete=False) as output:
                temporary_path = Path(output.name)
                total = 0
                digest = hashlib.sha256()
                while chunk := response.read(_DOWNLOAD_CHUNK):
                    total += len(chunk)
                    if total > model.size:
                        raise ValueError(f"Unexpected download size for {model.filename}.")
                    digest.update(chunk)
                    output.write(chunk)
                if total != model.size or digest.hexdigest() != model.sha256:
                    raise ValueError(f"Download of {model.filename} failed verification.")
        temporary_path.replace(target)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def install_models(model_dir: Path) -> None:
    """Download and verify the pinned models on explicit setup."""
    model_dir.mkdir(parents=True, exist_ok=True)
    for model in (_YUNET, _SFACE):
        _download_model(model_dir, model)


class _FaceModels:
    def __init__(self, model_dir: Path):
        try:
            detector_data = _verified_model(model_dir / _YUNET.filename, _YUNET)
            recognizer_data = _verified_model(model_dir / _SFACE.filename, _SFACE)
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Run python -m organizer setup before scanning ({error}).") from error

        # Passing buffers lets Python handle Unicode model paths on Windows.
        backend = cv2.dnn.DNN_BACKEND_OPENCV
        target = cv2.dnn.DNN_TARGET_CPU
        self.detector = cv2.FaceDetectorYN.create(
            "onnx", np.frombuffer(detector_data, np.uint8), (), (320, 320), 0.9, 0.3, 5000,
            backend, target,
        )
        self.recognizer = cv2.FaceRecognizerSF.create(
            "onnx", np.frombuffer(recognizer_data, np.uint8), (), backend, target,
        )

    def detect(
        self, image: np.ndarray
    ) -> list[tuple[np.ndarray, bytes, tuple[float, float, float, float]]]:
        height, width = image.shape[:2]
        self.detector.setInputSize((width, height))
        _, faces = self.detector.detect(image)
        if faces is None:
            return []

        detections = []
        for face in faces:
            if not np.isfinite(face).all():
                raise ValueError("The detection model returned an invalid face box.")
            x, y, box_width, box_height = map(float, face[:4])
            left, top = max(0.0, x), max(0.0, y)
            right, bottom = min(width, x + box_width), min(height, y + box_height)
            if left >= right or top >= bottom:
                continue
            box = (left / width, top / height, (right - left) / width, (bottom - top) / height)

            crop = self.recognizer.alignCrop(image, face)
            embedding = self.recognizer.feature(crop).reshape(-1)
            norm = float(np.linalg.norm(embedding))
            if embedding.size != 128 or not np.isfinite(norm) or norm <= 0:
                raise ValueError("The recognition model returned an invalid face vector.")
            encoded, jpeg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
            if not encoded:
                raise ValueError("Could not encode the face thumbnail.")
            detections.append((embedding / norm, jpeg.tobytes(), box))
        return detections


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_photo(path: Path, expected: os.stat_result) -> np.ndarray:
    if path.resolve(strict=True) != path:
        raise OSError("The photo path changed to a link during the scan.")
    with path.open("rb") as source:
        if _signature(os.fstat(source.fileno())) != _signature(expected):
            raise OSError("The photo changed during the scan.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as original:
                original.thumbnail((_MAX_IMAGE_EDGE, _MAX_IMAGE_EDGE), Image.Resampling.LANCZOS)
                ImageOps.exif_transpose(original, in_place=True)
                with original.convert("RGB") as rgb:
                    return cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)


def _photos(
    root: Path, on_error: Callable[[str], None]
) -> Iterator[tuple[Path, os.stat_result]]:
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            if _is_link(directory.lstat()) or directory.resolve(strict=True) != directory:
                raise OSError("The directory changed to a link during the scan.")
            with os.scandir(directory) as entries:
                children = sorted((directory / entry.name for entry in entries), key=lambda p: p.name)
        except OSError as error:
            on_error(f"Could not list {directory.relative_to(root).as_posix()} ({error}).")
            continue

        for child in children:
            try:
                info = child.lstat()
            except OSError as error:
                on_error(f"Could not inspect {child.relative_to(root).as_posix()} ({error}).")
                continue
            if _is_link(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(child)
            elif stat.S_ISREG(info.st_mode) and child.suffix.lower() in _PHOTO_EXTENSIONS:
                yield child, info


def scan(
    catalog: Catalog,
    root: Path,
    model_dir: Path,
    progress: Callable[[str], None] | None = None,
) -> ScanResult:
    """Read new or changed photos and reconcile missing files after a complete walk."""
    root = root.resolve(strict=True)
    root_info = root.lstat()
    if not stat.S_ISDIR(root_info.st_mode):
        raise NotADirectoryError(root)
    models = _FaceModels(model_dir)
    catalog.bind_root(root)

    result = ScanResult()
    seen: set[str] = set()
    complete_walk = True

    def report(message: str) -> None:
        if progress is not None:
            progress(message)

    def traversal_error(message: str) -> None:
        nonlocal complete_walk
        complete_walk = False
        result.errors.append(message)
        report(message)

    report("Scanning the photo library locally.")
    for path, info in _photos(root, traversal_error):
        relpath = path.relative_to(root).as_posix()
        seen.add(relpath)
        if catalog.unchanged(relpath, info.st_size, info.st_mtime_ns):
            result.unchanged += 1
            continue
        try:
            detections = models.detect(_read_photo(path, info))
            if path.resolve(strict=True) != path or _signature(path.lstat()) != _signature(info):
                raise OSError("The photo changed during the scan.")
        except (
            OSError, ValueError, SyntaxError, cv2.error,
            Image.DecompressionBombError, Image.DecompressionBombWarning,
        ) as error:
            message = f"Could not scan {relpath} ({error}). Any previous catalog entries were kept."
            result.errors.append(message)
            report(message)
            continue

        catalog.save_photo(relpath, info.st_size, info.st_mtime_ns, detections)
        result.scanned += 1
        result.faces += len(detections)
        if result.scanned == 1 or result.scanned % 25 == 0:
            report(f"Indexed {result.scanned} photos and detected {result.faces} faces.")

    try:
        current = root.lstat()
        if _is_link(current) or (current.st_dev, current.st_ino) != (root_info.st_dev, root_info.st_ino):
            raise OSError("The photo library changed during the scan.")
    except OSError as error:
        traversal_error(str(error))

    if complete_walk:
        catalog.finish_scan(seen)
        result.missing_reconciled = True
    else:
        report("The directory listing was incomplete. Missing photos were kept in the catalog.")
    return result
