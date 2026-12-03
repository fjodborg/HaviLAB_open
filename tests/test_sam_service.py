from concurrent.futures import ThreadPoolExecutor
from threading import Event

import numpy as np
from PIL import Image

from havilab_backend.catalog import Catalog
from havilab_backend.images import ImageService
from havilab_backend.loaders import Loaders, PillowLoader
from havilab_backend.sam_service import SegmentationService


class ControlledEngine:
    id = "test-model"
    name = "Mock"

    def __init__(self):
        self.started = Event()
        self.release = Event()
        self.encoded = []

    def encode(self, rgb):
        self.encoded.append(tuple(rgb[0, 0]))
        self.started.set()
        assert self.release.wait(5), "Test did not release the encoder"
        return {"rgb": rgb}

    def decode(self, embedding, dimensions, points, box):
        return {"masks": [[0.0, 0.0, 1.0, 0.0, 1.0, 1.0]], "scores": [0.95]}


def test_same_revision_warm_and_infer_share_embedding_and_replace_invalidates(tmp_path):
    original = tmp_path / "example.png"
    Image.new("RGB", (2, 2), "red").save(original)
    loaders = Loaders((PillowLoader(),))
    images = ImageService(Catalog(tmp_path, loaders.supports), loaders, cache_bytes=0)
    engine = ControlledEngine()
    service = SegmentationService(images, engine, cache_size=2)
    image_id = "id:" + original.name.encode().hex()
    with ThreadPoolExecutor(max_workers=3) as threads:
        try:
            warm = threads.submit(service.warm, image_id, (0, 1, 2))
            assert engine.started.wait(5)
            # These band indices resolve to the same channels as warm.
            infer = threads.submit(
                service.infer, image_id, (0, 1, 100), [(0.0, 0.0, 1)], None
            )
        finally:
            engine.release.set()
        warm.result(timeout=5)
        assert infer.result(timeout=5)["scores"] == [0.95]
    assert engine.encoded == [(255, 0, 0)]
    replacement = tmp_path / "replacement.png"
    Image.new("RGB", (2, 2), "blue").save(replacement)
    replacement.replace(original)
    service.warm(image_id, (0, 1, 2))
    assert engine.encoded == [(255, 0, 0), (0, 0, 255)]
    assert np.isfinite(np.asarray(engine.encoded)).all()
