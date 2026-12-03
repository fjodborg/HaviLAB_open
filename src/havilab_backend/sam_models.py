"""Provision the upstream SAM2 ONNX models without bundling model weights."""

import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

logger = logging.getLogger(__name__)
VARIANTS = {"tiny": "Tiny", "small": "Small", "base_plus": "Base+", "large": "Large"}
UPSTREAM = "https://huggingface.co/vietanhdev/segment-anything-2-onnx-models"
REVISION = "071f58077599431edd0e5d2ac52ecca4c78f1cab"


class SamStartupError(Exception):
    pass


@dataclass(frozen=True)
class Artifact:
    size: int
    sha256: str


# The sizes and SHA-256 values are Git LFS object metadata from REVISION.
_ARTIFACTS = {
    "tiny": (
        Artifact(
            134261315,
            "4cc015ee18520e93f8c7ddfeaca7436039daaaaf19721b4b96a8810a805e82f7",
        ),
        Artifact(
            20640886, "f5a4bd656c143899fb7f52d64ed81e6f6aeb37d477a0b6da50146ac7cf2187bf"
        ),
    ),
    "small": (
        Artifact(
            162703493,
            "f6a7c74dee5b2e71cce3f0475b778f0f28fa3e6c3646c79027302123d2197f40",
        ),
        Artifact(
            20640886, "e07f799d2afe8640ef21f47096ad154d9289bb53041191499ebbea8933ef047b"
        ),
    ),
    "base_plus": (
        Artifact(
            339781223,
            "53b79cec15f2078b3c7410f00f00950a09ef02007dccf238859fec156e42cc8d",
        ),
        Artifact(
            20640886, "666f00ce2664de31211a71068b6b74c3fc5aeee089ebeb2fc9c37834b9ce03b4"
        ),
    ),
    "large": (
        Artifact(
            889361980,
            "cb252d7b59fdeb2567f7134ed9f23d712e4f24584628913bbcb0ea72ba72b617",
        ),
        Artifact(
            20640910, "2b5a3d40a017e61d2cb4fac7147ebf899d24b082753fb5049be3810d2318ca07"
        ),
    ),
}


class HTTPSRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise URLError("Model download redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def model_paths(directory: Path, variant: str) -> tuple[Path, Path]:
    base = f"sam2_hiera_{variant}"
    return directory / f"{base}.encoder.onnx", directory / f"{base}.decoder.onnx"


def download_missing(directory: Path, variant: str) -> None:
    for path, spec in zip(
        model_paths(directory, variant), _ARTIFACTS[variant], strict=True
    ):
        if path.is_file():
            continue
        if path.is_symlink() or path.exists():
            raise SamStartupError(
                f"SAM2 model path is not a usable file: {path}. "
                "Check the symlink target or use --sam-model-dir with a different directory."
            )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            logger.info(
                "Downloading %s (%d bytes) from Hugging Face", path.name, spec.size
            )
            _download(path, spec, build_opener(HTTPSRedirects()))
        except (OSError, ValueError) as exc:
            raise SamStartupError(
                f"Could not download {path.name}. Check network access and the model directory, "
                "or put the ONNX files there and rerun with --sam-offline."
            ) from exc


def _download(path: Path, spec: Artifact, opener) -> None:
    temporary = None
    total = 0
    digest = hashlib.sha256()
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".model-", dir=path.parent, delete=False
        ) as stage:
            temporary = Path(stage.name)
            with opener.open(
                f"{UPSTREAM}/resolve/{REVISION}/{path.name}", timeout=30
            ) as source:
                while chunk := source.read(1024**2):
                    total += len(chunk)
                    if total > spec.size:
                        raise ValueError("Model exceeds the pinned size")
                    digest.update(chunk)
                    stage.write(chunk)
            if total != spec.size or digest.hexdigest() != spec.sha256:
                raise ValueError(
                    "Downloaded model does not match its pinned size and checksum"
                )
        try:
            os.link(temporary, path)
        except FileExistsError:
            if not path.is_file():
                raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
