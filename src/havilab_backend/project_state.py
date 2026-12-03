"""Read and atomically replace the same native project bundle used by Rust."""

import json
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

MAX_PROJECT_STATE_BYTES = 64 * 1024**2
STATE_FILENAME = "project_annotations.hvatbundle.json"


class ProjectError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


class ProjectState:
    def __init__(self, root: Path) -> None:
        self.path = root / ".hvat" / STATE_FILENAME

    def _check_location(self) -> None:
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise ProjectError(400, "Project state cannot use a symbolic link")

    def read(self) -> bytes:
        self._check_location()
        try:
            return self.path.read_bytes()
        except FileNotFoundError as exc:
            raise ProjectError(404, "No saved project state") from exc
        except OSError as exc:
            raise ProjectError(500, "Could not read saved project state") from exc

    def stage(self) -> BinaryIO:
        self._check_location()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return tempfile.NamedTemporaryFile(
            mode="w+b",
            prefix=f".{STATE_FILENAME}.",
            suffix=".tmp",
            dir=self.path.parent,
            delete=False,
        )

    def commit(self, stage: BinaryIO) -> None:
        stage.flush()
        stage.seek(0)
        if not validate_bundle(stage):
            raise ProjectError(400, "Invalid native project bundle payload")
        os.fsync(stage.fileno())
        stage.close()
        self._check_location()
        os.replace(stage.name, self.path)


def _reject_constant(raw: str):
    raise ValueError(f"Invalid JSON constant: {raw}")


def validate_bundle(stage: BinaryIO) -> bool:
    try:
        bundle = json.loads(
            stage.read().decode("utf-8"), parse_constant=_reject_constant
        )
        files = bundle.get("files") if isinstance(bundle, dict) else None
        return bool(isinstance(files, list) and files) and all(
            isinstance(file, dict)
            and isinstance(file.get("path"), str)
            and (file.get("mime_type") is None or isinstance(file["mime_type"], str))
            and isinstance(file.get("bytes"), list)
            and all(type(byte) is int and 0 <= byte <= 255 for byte in file["bytes"])
            for file in files
        )
    except (ValueError, RecursionError):
        return False
