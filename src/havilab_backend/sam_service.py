"""Model-independent SAM request preparation, caching and admission."""

from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from .images import ImageService, Revision, file_revision
from .imaging import channel_bytes
from .sam_engine import Box, Embedding, Point

MAX_CONCURRENT_INFERENCES = 2
Bands = tuple[int, int, int]
CacheKey = tuple[Revision, Bands]


class SegmentationEngine(Protocol):
    id: str
    name: str

    def encode(self, rgb: NDArray[np.uint8]) -> Embedding: ...

    def decode(
        self,
        embedding: Embedding,
        dimensions: tuple[int, int],
        points: list[Point],
        box: Box | None,
    ) -> dict: ...


@dataclass(frozen=True)
class Prepared:
    embedding: Embedding
    dimensions: tuple[int, int]


class SegmentationService:
    def __init__(
        self, images: ImageService, engine: SegmentationEngine, cache_size: int
    ) -> None:
        self.images = images
        self.engine = engine
        self.cache_size = cache_size
        self._cache: OrderedDict[CacheKey, Prepared] = OrderedDict()
        self._flights: dict[CacheKey, Future[Prepared]] = {}
        self._lock = Lock()
        self._prepare = BoundedSemaphore(MAX_CONCURRENT_INFERENCES)
        self._infer = BoundedSemaphore(MAX_CONCURRENT_INFERENCES)

    def warm(self, image_id: str, bands: Bands) -> None:
        self._prepared(image_id, bands)

    def infer(
        self, image_id: str, bands: Bands, points: list[Point], box: Box | None
    ) -> dict:
        prepared = self._prepared(image_id, bands)
        with self._infer:
            return self.engine.decode(
                prepared.embedding, prepared.dimensions, points, box
            )

    def _prepared(self, image_id: str, bands: Bands) -> Prepared:
        path = self.images.catalog.resolve(image_id)
        for _ in range(3):
            revision = file_revision(path)
            dims = self.images.dimensions(path)
            if file_revision(path) != revision:
                continue
            resolved = tuple(min(band, dims.bands - 1) for band in bands)
            key = revision, resolved
            try:
                return self._for_revision(key)
            except ChangedImage:
                continue
        raise RuntimeError("Image changed repeatedly while preparing inference")

    def _for_revision(self, key: CacheKey) -> Prepared:
        revision, resolved = key
        path = revision[0]
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            flight = self._flights.get(key)
            leader = flight is None
            if flight is None:
                flight = self._flights[key] = Future()
        if not leader:
            return flight.result()
        try:
            with self._prepare:
                with self.images.decoded(path) as values:
                    if file_revision(path) != revision:
                        raise ChangedImage
                    _, height, width = values.shape
                    rgb = np.empty((height, width, 3), dtype=np.uint8)
                    for channel, band in enumerate(resolved):
                        rgb[..., channel] = channel_bytes(values[band])
                del values
                prepared = Prepared(self.engine.encode(rgb), (width, height))
            if file_revision(path) != revision:
                raise ChangedImage
            with self._lock:
                if self.cache_size:
                    self._cache[key] = prepared
                    while len(self._cache) > self.cache_size:
                        self._cache.popitem(last=False)
            flight.set_result(prepared)
            return prepared
        except BaseException as exc:
            flight.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._flights[key]

    def capability(self) -> dict:
        return {
            "id": self.engine.id,
            "name": self.engine.name,
            "type": "segmentation",
            "description": "Interactive segmentation with point/box prompts",
            "inputs": [
                {
                    "name": "points",
                    "type": "point_list",
                    "required": False,
                    "description": "Click points with foreground/background labels",
                },
                {
                    "name": "box",
                    "type": "bbox",
                    "required": False,
                    "description": "Bounding box prompt",
                },
            ],
            "outputs": [
                {
                    "name": "masks",
                    "type": "polygon_list",
                    "description": "Segmentation masks as polygons",
                },
                {
                    "name": "scores",
                    "type": "float_list",
                    "description": "Confidence scores for each mask",
                },
            ],
            "options": {},
            "requires_embedding": True,
            "embedding_time_ms": 1000,
        }


class ChangedImage(Exception):
    pass
