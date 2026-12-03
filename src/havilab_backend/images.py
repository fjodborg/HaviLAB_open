"""Image use cases shared by both server profiles."""

from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Lock
from typing import TypeVar, cast

import numpy as np
from numpy.typing import NDArray

from .catalog import Catalog
from .imaging import BandPayload, pack_bands, thumbnail
from .loaders import Dimensions, Loaders

Revision = tuple[Path, int, int, int, int, int]
_Result = TypeVar("_Result", BandPayload, bytes)


def file_revision(path: Path) -> Revision:
    stat = path.stat()
    return (
        path,
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


class ImageService:
    def __init__(
        self,
        catalog: Catalog,
        loaders: Loaders,
        *,
        cache_bytes: int,
        cache_entries: int = 4,
    ) -> None:
        self.catalog = catalog
        self.loaders = loaders
        self._admission = BoundedSemaphore(2)
        self._lock = Lock()
        self._flights: dict[tuple[str, Revision], Future[BandPayload | bytes]] = {}
        self._cache: OrderedDict[Revision, BandPayload] = OrderedDict()
        self._cached_bytes = 0
        self._max_cached_bytes = cache_bytes
        self._max_cached_entries = cache_entries

    @contextmanager
    def decoded(self, path: Path):
        with self._admission:
            yield self.loaders.for_path(path).load(path)

    def dimensions(self, path: Path) -> Dimensions:
        with self._admission:
            return self.loaders.for_path(path).dimensions(path)

    def bands(self, path: Path) -> BandPayload:
        return self._load(path, "bands", pack_bands)

    def preview(self, path: Path) -> bytes:
        return self._load(path, "thumbnail", thumbnail)

    def _load(
        self, path: Path, kind: str, build: Callable[[NDArray[np.float32]], _Result]
    ) -> _Result:
        revision = file_revision(path)
        key = kind, revision
        with self._lock:
            if kind == "bands" and revision in self._cache:
                self._cache.move_to_end(revision)
                return cast(_Result, self._cache[revision])
            flight = self._flights.get(key)
            leader = flight is None
            if flight is None:
                flight = self._flights[key] = Future()
        if not leader:
            return cast(_Result, flight.result())
        try:
            with self.decoded(path) as bands:
                value = build(bands)
                # An atomic replacement during decode must not populate the
                # cache under the previous revision.
                if (
                    isinstance(value, BandPayload)
                    and self._max_cached_entries > 0
                    and value.size <= self._max_cached_bytes
                    and file_revision(path) == revision
                ):
                    with self._lock:
                        self._remember(revision, value)
            flight.set_result(value)
            return value
        except BaseException as exc:
            flight.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._flights[key]

    def _remember(self, revision: Revision, value: BandPayload) -> None:
        while self._cache and (
            self._cached_bytes + value.size > self._max_cached_bytes
            or len(self._cache) >= self._max_cached_entries
        ):
            _, evicted = self._cache.popitem(last=False)
            self._cached_bytes -= evicted.size
        self._cache[revision] = value
        self._cached_bytes += value.size
