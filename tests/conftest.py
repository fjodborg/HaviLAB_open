"""Run the same contract suite against the reference or replacement over TCP."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def pytest_addoption(parser):
    parser.addoption("--backend", choices=("rust", "python"), default="python")
    parser.addoption(
        "--rust-bin-dir",
        type=Path,
        default=REPO_ROOT / "legacy_hvat_backend" / "target" / "debug",
    )


@dataclass(frozen=True)
class Server:
    client: httpx.Client
    data: Path
    profile: str


@pytest.fixture(params=("simple", "full"))
def server(request, tmp_path):
    with start_server(request, tmp_path, request.param) as instance:
        yield instance


@pytest.fixture(params=("simple", "full"))
def restartable_server(request, tmp_path):
    return lambda: start_server(request, tmp_path, request.param)


@pytest.fixture
def sam_server(request, tmp_path):
    model_dir = os.getenv("HAVILAB_TEST_SAM_MODELS")
    if not model_dir:
        pytest.skip("set HAVILAB_TEST_SAM_MODELS to the SAM2 Tiny ONNX model directory")
    path = Path(model_dir).resolve()
    for filename in ("sam2_hiera_tiny.encoder.onnx", "sam2_hiera_tiny.decoder.onnx"):
        if not (path / filename).is_file():
            pytest.fail(f"SAM test model is missing: {path / filename}")
    # Rust needs explicit SAM flags; Python exercises the default profile and provider.
    sam_args = (
        ["--sam-enabled", "--sam-provider", "cpu"]
        if request.config.getoption("--backend") == "rust"
        else ["--sam-offline"]
    )
    with start_server(
        request,
        tmp_path,
        "full",
        [*sam_args, "--sam-model-dir", str(path)],
        use_python_defaults=True,
    ) as instance:
        yield instance


@contextmanager
def start_server(
    request, tmp_path, profile, extra_args=(), *, use_python_defaults=False
):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    if request.config.getoption("--backend") == "rust":
        binary = request.config.getoption("--rust-bin-dir").resolve() / (
            "simple" if profile == "simple" else "hvat-backend"
        )
        if not binary.is_file():
            pytest.fail(
                f"Missing Rust reference binary at {binary}.\n"
                "Build with: cargo build --locked "
                "--manifest-path legacy_hvat_backend/Cargo.toml "
                "--bin simple --bin hvat-backend"
            )
        command = [str(binary)]
    else:
        command = [sys.executable, "-m", "havilab_backend"]
        if not use_python_defaults:
            command.extend(("--profile", profile, "--no-sam"))
    command += [
        "--data-dir",
        str(data),
        "--cache-dir",
        str(tmp_path / "cache"),
        "--port",
        str(port),
        "--name",
        "HTTP fixture",
    ]
    command.extend(extra_args)

    env = {
        key: value for key, value in os.environ.items() if not key.startswith("HVAT_")
    }
    log_path = tmp_path / "server.log"
    with (
        log_path.open("wb") as log,
        subprocess.Popen(
            command, cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT
        ) as process,
        httpx.Client(
            base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False
        ) as client,
    ):
        try:
            deadline = time.monotonic() + (45 if extra_args else 10)
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    response = client.get("/api/info", timeout=0.5)
                    if (
                        response.status_code == 200
                        and response.json()["name"] == "HTTP fixture"
                    ):
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail(f"{command[0]} did not start:\n{log_path.read_text()}")
            yield Server(client, data, profile)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
