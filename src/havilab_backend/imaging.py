"""Layer packing and preview rendering for decoded (band, height, width) arrays."""

import io
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray
from PIL import Image

from .loaders import Dimensions

MAX_PYRAMID_LEVEL = 7
THUMBNAIL_MAX_DIM = 256


@dataclass(frozen=True, slots=True)
class BandPayload:
    dimensions: Dimensions
    layers: tuple[bytes, ...]

    @property
    def size(self) -> int:
        return sum(map(len, self.layers))


def pack_bands(values: NDArray[np.float32]) -> BandPayload:
    bands, height, width = values.shape
    layers = []
    for base in range(0, max(bands, 8), 4):
        pixels = np.zeros((height, width, 4), dtype=np.uint8)
        pixels[..., 3] = 255
        for channel, band in enumerate(values[base : base + 4]):
            pixels[..., channel] = channel_bytes(band)
        layers.append(pixels.tobytes())
    return BandPayload(Dimensions(width, height, bands), tuple(layers))


def channel_bytes(band: NDArray[np.float32]) -> NDArray[np.uint8]:
    scaled = np.clip(band, 0, 1) * np.float32(255)
    return np.nan_to_num(scaled, copy=False, nan=0).astype(np.uint8)


def pyramid_levels(width: int, height: int) -> list[dict[str, int]]:
    """Plan levels without reading pixels."""
    levels = []
    for level in range(MAX_PYRAMID_LEVEL + 1):
        divisor = 1 << level
        w, h = (width + divisor - 1) // divisor, (height + divisor - 1) // divisor
        levels.append({"level": level, "width": w, "height": h})
        if max(w, h) <= THUMBNAIL_MAX_DIM:
            break
    return levels


def pixel_coordinates(source: int, target: int) -> NDArray[np.float32]:
    return (np.arange(target, dtype=np.float32) + 0.5) * np.float32(
        source / target
    ) - 0.5


def resize_bilinear(
    band: NDArray[np.float32], width: int, height: int
) -> NDArray[np.float32]:
    """Center-aligned float32 interpolation, with edge clamping like Rust."""
    old_height, old_width = band.shape
    if (old_width, old_height) == (width, height):
        return band
    x = np.clip(pixel_coordinates(old_width, width), 0, old_width - 1)
    y = np.clip(pixel_coordinates(old_height, height), 0, old_height - 1)
    x0, y0 = x.astype(np.intp), y.astype(np.intp)
    x1, y1 = np.minimum(x0 + 1, old_width - 1), np.minimum(y0 + 1, old_height - 1)
    fx, fy = x - x0.astype(np.float32), y - y0.astype(np.float32)
    result = np.empty((height, width), dtype=np.float32)
    block = max(1, min(height, 262144 // width))
    for offset in range(0, height, block):
        rows = slice(offset, offset + block)
        top = band[y0[rows, None], x0] * (1 - fx) + band[y0[rows, None], x1] * fx
        bottom = band[y1[rows, None], x0] * (1 - fx) + band[y1[rows, None], x1] * fx
        result[rows] = top * (1 - fy[rows, None]) + bottom * fy[rows, None]
    return result


def thumbnail(values: NDArray[np.float32]) -> bytes:
    count, height, width = values.shape
    scale = min(1, THUMBNAIL_MAX_DIM / max(width, height))
    size = (max(1, int(width * scale + 0.5)), max(1, int(height * scale + 0.5)))
    rgb = []
    for band in values[:3] if count >= 3 else (values[0],) * 3:
        if size != (width, height):
            band = resize_bilinear(band, *size)
        rgb.append(Image.fromarray(channel_bytes(band)))
    return encode_png(Image.merge("RGB", rgb).convert("RGBA"))


def encode_png(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
