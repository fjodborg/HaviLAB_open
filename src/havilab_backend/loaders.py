"""Image decoder interfaces; no HTTP or application state."""

import ast
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

import numpy as np
import png
from numpy.typing import NDArray
from PIL import Image

MAX_NPY_HEADER_BYTES = 64 * 1024
NPY_BLOCK_ELEMENTS = 1024**2
PILLOW_FORMATS = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".gif": "GIF",
    ".webp": "WEBP",
    ".bmp": "BMP",
    ".tiff": "TIFF",
    ".tif": "TIFF",
}
NPY_TYPES = frozenset({"f4", "f8", "u1", "u2", "u4", "i1", "i2", "i4"})


class InvalidImage(ValueError):
    pass


class StandardImageDecodeError(InvalidImage):
    """Rust reports standard raster decoder failures separately from invalid NPY."""


@dataclass(frozen=True, slots=True)
class Dimensions:
    width: int
    height: int
    bands: int


class ImageLoader(Protocol):
    extensions: frozenset[str]

    def dimensions(self, path: Path) -> Dimensions: ...

    def load(self, path: Path) -> NDArray[np.float32]:
        """Return normalized float32 bands with axes (band, height, width)."""
        ...


class Loaders:
    def __init__(self, loaders: Iterable[ImageLoader]) -> None:
        self._by_extension: dict[str, ImageLoader] = {}
        for loader in loaders:
            for extension in loader.extensions:
                if extension in self._by_extension:
                    raise ValueError(
                        f"More than one decoder registered for {extension}"
                    )
                self._by_extension[extension] = loader

    def supports(self, path: Path) -> bool:
        return path.suffix.lower() in self._by_extension

    def for_path(self, path: Path) -> ImageLoader:
        return self._by_extension[path.suffix.lower()]


class PillowLoader:
    extensions = frozenset(PILLOW_FORMATS)

    def dimensions(self, path: Path) -> Dimensions:
        with self._open(path) as image:
            return Dimensions(image.width, image.height, 3)

    def load(self, path: Path) -> NDArray[np.float32]:
        try:
            with self._open(path) as image:
                if (
                    image.format == "PNG"
                    and image.mode in ("RGB", "RGBA")
                    and _png_has_16_bit_samples(path)
                ):
                    rgb = _read_png16(path, image.width, image.height)
                elif image.mode.startswith("I;16") or (
                    image.format == "PNG" and image.mode == "I"
                ):
                    # Match Rust's rounded u16 → u8 grayscale conversion.
                    gray = np.asarray(image, dtype=np.uint32)
                    rgb = np.broadcast_to(
                        ((gray + 128) // 257)[..., None], (*gray.shape, 3)
                    )
                else:
                    rgb = np.asarray(image.convert("RGB"))
                return rgb.transpose(2, 0, 1).astype(np.float32) / np.float32(255)
        except (OSError, ValueError, png.Error) as exc:
            if isinstance(exc, StandardImageDecodeError):
                raise
            raise StandardImageDecodeError(
                f"Cannot decode {path.name} as a standard image"
            ) from exc

    @staticmethod
    def _open(path: Path) -> Image.Image:
        try:
            image = Image.open(path, formats=[PILLOW_FORMATS[path.suffix.lower()]])
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise StandardImageDecodeError(
                f"Cannot open {path.name} as a standard image"
            ) from exc
        if (
            Image.MAX_IMAGE_PIXELS
            and image.width * image.height > Image.MAX_IMAGE_PIXELS
        ):
            image.close()
            raise StandardImageDecodeError(
                f"{path.name} exceeds the supported image pixel limit"
            )
        return image


def _png_has_16_bit_samples(path: Path) -> bool:
    with path.open("rb") as source:
        header = source.read(25)
    return len(header) == 25 and header[24] == 16


def _read_png16(path: Path, width: int, height: int) -> NDArray[np.uint8]:
    # Pillow's RGB mode takes the high byte of each 16-bit PNG sample.
    # Rust rounds the original 16-bit values instead. Preserve those
    # samples until conversion, using only one decoded row at a time.
    rgb = np.empty((height, width, 3), dtype=np.uint8)
    with path.open("rb") as source:
        w, h, rows, info = png.Reader(file=source).asDirect()
        if (w, h) != (width, height) or info["bitdepth"] != 16:
            raise StandardImageDecodeError("PNG changed during decode")
        for index, row in enumerate(rows):
            samples = np.asarray(row, dtype=np.uint32).reshape(width, -1)
            colors = samples[:, :1] if info["greyscale"] else samples[:, :3]
            rgb[index] = (colors + 128) // 257
    return rgb


class NpyLoader:
    extensions = frozenset({".npy"})

    def dimensions(self, path: Path) -> Dimensions:
        with path.open("rb") as source:
            (bands, height, width), _, _ = _npy_layout(source)
        return Dimensions(width, height, bands)

    def load(self, path: Path) -> NDArray[np.float32]:
        with path.open("rb") as source:
            shape, dtype, fortran_order = _npy_layout(source)
            count = math.prod(shape)
            start = source.tell()
            if os.fstat(source.fileno()).st_size - start != count * dtype.itemsize:
                raise InvalidImage("Unexpected data after NPY payload")
            # Read in on-disk order twice rather than keeping both the whole
            # encoded cube and the normalized cube alive. A bounded read also
            # fails normally on truncation instead of risking a memory-map fault.
            bound = np.finfo(np.float64).max
            lo, hi = float(bound), -float(bound)
            for _, values in _npy_blocks(source, dtype, count):
                lo = float(np.fmin.reduce(values, dtype=np.float64, initial=lo))
                hi = float(np.fmax.reduce(values, dtype=np.float64, initial=hi))
            source.seek(start)

            # Rust ignores NaN when finding the extrema, multiplies by the
            # reciprocal in f64, then rounds to f32 before packing.
            span = hi - lo
            scale = 1.0 / span if span > 0 else 1.0
            normalized = np.empty(count, dtype=np.float32)
            with np.errstate(over="ignore", invalid="ignore"):
                for offset, values in _npy_blocks(source, dtype, count):
                    scratch = np.subtract(values, lo, dtype=np.float64)
                    scratch *= scale
                    normalized[offset : offset + values.size] = np.clip(
                        scratch, 0.0, 1.0, out=scratch
                    )
        return normalized.reshape(shape, order="F" if fortran_order else "C")


def _npy_blocks(source: BinaryIO, dtype: np.dtype, count: int):
    for offset in range(0, count, NPY_BLOCK_ELEMENTS):
        size = min(NPY_BLOCK_ELEMENTS, count - offset)
        values = np.fromfile(source, dtype=dtype, count=size)
        if values.size != size:
            raise InvalidImage("NPY payload is truncated")
        yield offset, values


def _npy_layout(source: BinaryIO) -> tuple[tuple[int, int, int], np.dtype, bool]:
    if source.read(6) != b"\x93NUMPY":
        raise InvalidImage("Not a valid NPY file")
    version = source.read(2)
    if version not in (b"\x01\x00", b"\x02\x00", b"\x03\x00"):
        raise InvalidImage("Unsupported NPY header version")
    length = 2 if version[0] == 1 else 4
    length_bytes = source.read(length)
    size = int.from_bytes(length_bytes, "little")
    if len(length_bytes) != length or not 0 < size <= MAX_NPY_HEADER_BYTES:
        raise InvalidImage("Invalid NPY header size (maximum 64 KiB)")
    header = source.read(size)
    if len(header) != size:
        raise InvalidImage("NPY header is truncated")
    try:
        fields = ast.literal_eval(
            header.decode("utf-8" if version[0] == 3 else "latin1").strip()
        )
        if not isinstance(fields, dict) or fields.keys() != {
            "descr",
            "shape",
            "fortran_order",
        }:
            raise ValueError
        shape, descr, fortran_order = (
            fields["shape"],
            fields["descr"],
            fields["fortran_order"],
        )
        if (
            not isinstance(descr, str)
            or descr[:1] not in "<>|"
            or descr[1:] not in NPY_TYPES
        ):
            raise ValueError
        dtype = np.dtype(descr)
    except (SyntaxError, TypeError, ValueError, RecursionError) as exc:
        raise InvalidImage("Invalid NPY header or unsupported dtype") from exc
    if (
        not isinstance(shape, tuple)
        or len(shape) != 3
        or any(type(dim) is not int or not 0 < dim <= 2**32 - 1 for dim in shape)
        or not isinstance(fortran_order, bool)
    ):
        raise InvalidImage("Expected an NPY array with non-zero (bands, height, width)")
    required = math.prod(shape) * dtype.itemsize
    if required > os.fstat(source.fileno()).st_size - source.tell():
        raise InvalidImage("NPY payload is truncated")
    return shape, dtype, fortran_order
