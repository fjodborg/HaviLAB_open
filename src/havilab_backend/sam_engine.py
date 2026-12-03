"""SAM2 tensor adapter. Models remain external to the backend package."""

import logging
from pathlib import Path
from threading import Lock

import numpy as np
from numpy.typing import NDArray
from PIL import Image

from .imaging import pixel_coordinates, resize_bilinear
from .sam_models import VARIANTS, SamStartupError, download_missing, model_paths

logger = logging.getLogger(__name__)
INPUT_SIZE = 1024
PROVIDERS = {
    "cuda": "CUDAExecutionProvider",
    "webgpu": "WebGpuExecutionProvider",
    "rocm": "ROCMExecutionProvider",
    "directml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "cpu": "CPUExecutionProvider",
}
TENSORS = ("image_embed", "high_res_feats_0", "high_res_feats_1")
Point = tuple[float, float, int]
Box = tuple[float, float, float, float]
Embedding = dict[str, NDArray[np.float32]]


class Sam2Engine:
    id = "sam-base"

    def __init__(
        self,
        model_dir: Path,
        variant: str,
        requested: str,
        *,
        fetch_missing: bool = False,
    ) -> None:
        try:
            import onnxruntime as ort
            from scipy.ndimage import label
        except ImportError as exc:
            raise SamStartupError(
                "SAM dependencies are missing. Install havilab-backend[sam] or [sam-cuda]."
            ) from exc
        available = {p.lower(): p for p in ort.get_available_providers()}
        choice = requested
        if requested == "auto":
            choice = next(
                (key for key, value in PROVIDERS.items() if value.lower() in available),
                "cpu",
            )
        provider = available.get(PROVIDERS[choice].lower())
        if provider is None:
            raise SamStartupError(
                f"SAM provider '{choice}' is unavailable. Available: {', '.join(available.values())}."
            )
        if fetch_missing:
            download_missing(model_dir, variant)
        files = model_paths(model_dir, variant)
        for path in files:
            if not path.is_file():
                raise SamStartupError(
                    f"SAM2 model not found: {path}. Set --sam-model-dir to the ONNX files."
                )
        cpu = PROVIDERS["cpu"]
        encoder_providers = [provider, cpu] if choice != "cpu" else [cpu]
        decoder_providers = [cpu] if choice == "webgpu" else encoder_providers
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        try:
            self.encoder = ort.InferenceSession(
                str(files[0]), options, providers=encoder_providers
            )
            self.decoder = ort.InferenceSession(
                str(files[1]), options, providers=decoder_providers
            )
            if (
                provider not in self.encoder.get_providers()
                or decoder_providers[0] not in self.decoder.get_providers()
            ):
                raise RuntimeError("ONNX Runtime fell back to a different provider")
            self.encoder.disable_fallback()
            self.decoder.disable_fallback()
        except Exception as exc:
            if requested == "auto" and choice != "cpu":
                logger.warning(
                    "SAM provider %s failed to initialize; falling back to CPU: %s",
                    choice,
                    exc,
                )
                self.__init__(model_dir, variant, "cpu")
                return
            raise SamStartupError(
                f"Could not load SAM2 with provider '{choice}': {exc}"
            ) from exc
        self.name = f"Segment Anything ({VARIANTS[variant]})"
        self.provider = choice
        self._label = label
        self._encoder_lock = Lock()
        self._decoder_lock = Lock()
        logger.info(
            "SAM2 %s initialized with %s (decoder %s)",
            variant,
            provider,
            decoder_providers[0],
        )

    def encode(self, rgb: NDArray[np.uint8]) -> Embedding:
        resized = Image.fromarray(rgb).resize(
            (INPUT_SIZE, INPUT_SIZE), Image.Resampling.LANCZOS
        )
        values = (np.asarray(resized, dtype=np.float32) / np.float32(255)).transpose(
            2, 0, 1
        )[None]
        with self._encoder_lock:
            output = self.encoder.run(
                list(TENSORS), {"image": np.ascontiguousarray(values)}
            )
        return dict(zip(TENSORS, output, strict=True))

    def decode(
        self,
        embedding: Embedding,
        dimensions: tuple[int, int],
        points: list[Point],
        box: Box | None,
    ) -> dict:
        w, h = dimensions
        prompts = (
            points
            if box is None
            else [*points, (box[0], box[1], 2), (box[2], box[3], 3)]
        )
        coords = np.asarray([(x, y) for x, y, _ in prompts], dtype=np.float32)
        coords *= np.asarray([INPUT_SIZE / w, INPUT_SIZE / h], dtype=np.float32)
        inputs = {
            **embedding,
            "point_coords": coords[None],
            "point_labels": np.asarray(
                [[label for _, _, label in prompts]], dtype=np.float32
            ),
            "mask_input": np.zeros((1, 1, 256, 256), dtype=np.float32),
            "has_mask_input": np.zeros((1,), dtype=np.float32),
        }
        with self._decoder_lock:
            masks, scores = self.decoder.run(["masks", "iou_predictions"], inputs)
        if masks.ndim != 4 or masks.shape[0] != 1 or masks.shape[1] != scores.size:
            raise RuntimeError("Unexpected SAM2 mask output shape")
        if not np.isfinite(scores).all():
            raise RuntimeError("SAM2 returned non-finite confidence scores")
        return {
            "masks": [self._polygon(mask, w, h) for mask in masks[0]],
            "scores": scores.reshape(-1).tolist(),
        }

    def _polygon(
        self, mask: NDArray[np.float32], width: int, height: int
    ) -> list[float]:
        work_w, work_h = min(width, INPUT_SIZE), min(height, INPUT_SIZE)
        scaled = resize_bilinear(mask, 4 * mask.shape[1], 4 * mask.shape[0])
        x = np.clip(
            np.floor(pixel_coordinates(scaled.shape[1], work_w) + 0.5).astype(np.intp),
            0,
            scaled.shape[1] - 1,
        )
        y = np.clip(
            np.floor(pixel_coordinates(scaled.shape[0], work_h) + 0.5).astype(np.intp),
            0,
            scaled.shape[0] - 1,
        )
        labels, count = self._label(scaled[y[:, None], x] > 0)
        if count == 0:
            return []
        sizes = np.bincount(labels.ravel())[1:]
        largest = np.flatnonzero(sizes == sizes.max())[-1] + 1
        contour = trace_contour(labels == largest)
        if len(contour) > 500:
            contour = simplify(contour)
        if len(contour) > 1000:
            contour = contour[:: len(contour) // 500]
        contour *= np.asarray([width / work_w, height / work_h], dtype=np.float32)
        return contour.ravel().tolist()


def trace_contour(mask: NDArray[np.bool_]) -> NDArray[np.float32]:
    h, w = mask.shape
    first = int(np.argmax(mask))
    start = (first % w, first // w)
    current, direction = start, 4
    offsets = ((-1, 0), (-1, -1), (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1))
    contour: list[tuple[int, int]] = []
    for _ in range(w * h + 1):
        contour.append(current)
        for i in range(8):
            neighbor = (direction + i) % 8
            dx, dy = offsets[neighbor]
            x, y = current[0] + dx, current[1] + dy
            if 0 <= x < w and 0 <= y < h and mask[y, x]:
                direction, current = (neighbor + 5) % 8, (x, y)
                break
        else:
            break
        if current == start:
            break
    return np.asarray(contour, dtype=np.float32)


def simplify(points: NDArray[np.float32]) -> NDArray[np.float32]:
    keep = {0, len(points) - 1}
    pending = [(0, len(points) - 1)]
    while pending:
        start, end = pending.pop()
        if end - start < 2:
            continue
        offset = points[start + 1 : end] - points[start]
        dx, dy = points[end] - points[start]
        length = np.hypot(dx, dy)
        distances = (
            np.abs(dx * offset[:, 1] - dy * offset[:, 0]) / length
            if length
            else np.hypot(offset[:, 0], offset[:, 1])
        )
        index = int(np.argmax(distances))
        if distances[index] > 1.5:
            middle = start + index + 1
            keep.add(middle)
            pending.extend(((start, middle), (middle, end)))
    return points[sorted(keep)]
