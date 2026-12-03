"""Private, revision-keyed image pyramid storage for the full profile."""

import hashlib
import logging
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path
from threading import Event, Lock

import numpy as np
from PIL import Image

from .images import ImageService, file_revision
from .imaging import encode_png, pack_bands, pyramid_levels, resize_bilinear
from .loaders import Dimensions

logger = logging.getLogger(__name__)
CACHE_NAME = "python-pyramids-v1"


class Pyramids:
    def __init__(self, root: Path, images: ImageService, workers: int) -> None:
        # This is a derived cache, not a project format. Don't overwrite any
        # cached layers left by Rust or an older Python cache layout.
        self.root = root.resolve() / CACHE_NAME
        self.images = images
        self.workers = workers
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._lock = Lock()

    def _directory(self, path: Path) -> Path:
        revision = repr(file_revision(path)).encode()
        return self.root / hashlib.sha256(revision).hexdigest()

    def describe(self, path: Path, dims: Dimensions) -> dict:
        cached = self._directory(path)
        with self._lock:
            if (cached / "thumbnail.png").is_file():
                status = "ready"
            elif cached.name in self._pending:
                status = "building"
            elif cached.name in self._failed:
                status = "failed"
            else:
                status = "pending"
        return {"status": status, "levels": pyramid_levels(dims.width, dims.height)}

    def preview(self, path: Path) -> bytes | None:
        try:
            return (self._directory(path) / "thumbnail.png").read_bytes()
        except FileNotFoundError:
            return None

    def pregenerate(self, stop: Event) -> None:
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            # Pool.map can queue an entire tree. Submit only a bounded batch.
            paths = self.images.catalog.paths()
            while not stop.is_set() and (batch := list(islice(paths, self.workers))):
                list(pool.map(self.ensure, batch))

    def ensure(self, path: Path) -> None:
        try:
            destination = self._directory(path)
        except OSError:
            return  # The image was removed after it was discovered.
        token = destination.name
        with self._lock:
            if token in self._pending or (destination / "thumbnail.png").is_file():
                return
            self._pending.add(token)
        try:
            self._build(path, destination)
        except (OSError, ValueError) as exc:
            logger.warning("Pyramid generation failed for %s: %s", path.name, exc)
            with self._lock:
                self._failed.add(token)
        else:
            with self._lock:
                self._failed.discard(token)
        finally:
            with self._lock:
                self._pending.remove(token)

    def _build(self, path: Path, destination: Path) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=self.root) as temporary:
            staged = Path(temporary)
            with self.images.decoded(path) as current:
                _, h, w = current.shape
                for layout in pyramid_levels(w, h):
                    width, height = layout["width"], layout["height"]
                    if current.shape[1:] != (height, width):
                        current = np.stack(
                            [resize_bilinear(band, width, height) for band in current]
                        )
                    payload = pack_bands(current)
                    level = staged / str(layout["level"])
                    level.mkdir()
                    for index, layer in enumerate(payload.layers):
                        (level / f"{index}.rgba").write_bytes(layer)
                png = encode_png(
                    Image.frombytes("RGBA", (width, height), payload.layers[0])
                )
                (staged / "thumbnail.png").write_bytes(png)
            if destination != self._directory(path):
                raise ValueError("Image changed while building the pyramid")
            try:
                os.rename(staged, destination)
            except OSError:
                if not (destination / "thumbnail.png").is_file():
                    raise
