"""Exercise the installed entry point, not just the ASGI application."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def entry_point(monkeypatch):
    for key in os.environ:
        if key.startswith("HVAT_"):
            monkeypatch.delenv(key)
    executable = Path(sys.executable).with_name(
        "havilab-backend.exe" if os.name == "nt" else "havilab-backend"
    )
    assert executable.is_file(), "Install the project before running its CLI tests"
    return executable


@pytest.fixture
def cli(tmp_path, entry_point):
    def run(*args):
        return subprocess.run(
            [entry_point, *args],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    return run


def test_cli_help_and_version(cli):
    help_result = cli("--help")
    assert help_result.returncode == 0, help_result.stderr
    for flag in ("--profile", "--data-dir", "--cache-dir", "--host", "--port"):
        assert flag in help_result.stdout
    assert "--no-sam" in help_result.stdout
    version_result = cli("--version")
    assert version_result.returncode == 0, version_result.stderr
    assert version_result.stdout.strip() == "0.1.0"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--profile", "other"), "invalid choice"),
        (("--port", "65536"), "--port must be between 0 and 65535"),
        (("--max-cache-mb", "-1"), "--max-cache-mb cannot be negative"),
    ],
)
def test_cli_rejects_bad_arguments(cli, args, message):
    result = cli(*args)
    assert result.returncode == 2
    assert message in result.stderr


def test_cli_rejects_file_as_data_directory(cli, tmp_path):
    data = tmp_path / "not-a-directory"
    data.touch()
    result = cli("--data-dir", str(data))
    assert result.returncode == 2
    assert "--data-dir must be a directory" in result.stderr


@pytest.mark.parametrize(
    ("flags", "host", "download_mode"),
    [
        (("--no-sam", "--host", "0.0.0.0"), "0.0.0.0", "chunked"),
        (("--profile", "simple"), "127.0.0.1", "single_zip"),
    ],
    ids=("default-full-without-sam", "simple-on-loopback"),
)
def test_cli_binds_with_sam_disabled(
    entry_point, tmp_path, monkeypatch, flags, host, download_mode
):
    if "--no-sam" in flags:
        monkeypatch.setenv("HVAT_SAM_ENABLED", "true")
    log = tmp_path / "server.log"
    with (
        log.open("w") as output,
        subprocess.Popen(
            [entry_point, "--port", "0", *flags],
            cwd=tmp_path,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as server,
    ):
        try:
            deadline = time.monotonic() + 10
            while server.poll() is None and time.monotonic() < deadline:
                if match := re.search(
                    rf"Uvicorn running on http://{re.escape(host)}:(\d+)",
                    log.read_text(),
                ):
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"Server did not bind to {host}:\n{log.read_text()}")
            response = httpx.get(
                f"http://127.0.0.1:{match[1]}/api/info", trust_env=False
            )
            assert response.status_code == 200
            caps = httpx.get(
                f"http://127.0.0.1:{match[1]}/api/capabilities", trust_env=False
            ).json()
            assert caps["features"]["sam"] is False
            assert caps["download_mode"] == download_mode
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
