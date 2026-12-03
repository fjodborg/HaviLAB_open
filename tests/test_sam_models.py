import hashlib
import io
from urllib.error import URLError

import pytest

from havilab_backend.sam_models import (
    Artifact,
    SamStartupError,
    _download,
    download_missing,
)


class ModelSource:
    payload = b"model-bytes"

    def open(self, url, timeout):
        assert url.startswith("https://huggingface.co/")
        assert timeout > 0
        return io.BytesIO(self.payload)


def test_publishes_only_verified_model(tmp_path):
    source = ModelSource()
    path = tmp_path / "encoder.onnx"
    good = Artifact(len(source.payload), hashlib.sha256(source.payload).hexdigest())
    for bad in (Artifact(2, good.sha256), Artifact(good.size, "0" * 64)):
        with pytest.raises(ValueError):
            _download(path, bad, source)
        assert not list(tmp_path.iterdir())
    _download(path, good, source)
    assert path.read_bytes() == source.payload
    assert list(tmp_path.iterdir()) == [path]


def test_open_failure_cleans_the_stage(tmp_path):
    class Offline:
        def open(self, url, timeout):
            raise URLError("fixture offline")

    with pytest.raises(URLError):
        _download(tmp_path / "model.onnx", Artifact(3, "0" * 64), Offline())
    assert not list(tmp_path.iterdir())


def test_dangling_model_symlink_is_reported_before_downloading(tmp_path):
    path = tmp_path / "sam2_hiera_tiny.encoder.onnx"
    path.symlink_to(tmp_path / "missing.onnx")
    with pytest.raises(SamStartupError, match="Check the symlink target"):
        download_missing(tmp_path, "tiny")
    assert path.is_symlink()
