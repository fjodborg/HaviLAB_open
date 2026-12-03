"""Streaming multipart admission and atomic, no-clobber file publication."""

import os
import tempfile
from collections.abc import AsyncIterable
from itertools import count
from pathlib import Path
from typing import BinaryIO

from fastapi.concurrency import run_in_threadpool
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect

from .catalog import Catalog
from .project_state import ProjectError

MAX_FILE_BYTES = 512 * 1024**2
MAX_TOTAL_BYTES = 2 * 1024**3
MAX_OVERHEAD_BYTES = 1024**2
MAX_TARGET_BYTES = 64 * 1024
MAX_FILES = 2000
FEED_BYTES = 64 * 1024


def _segments(raw: str, *, allow_empty: bool = False) -> list[str]:
    normalized = raw.strip().replace("\\", "/")
    if normalized.startswith("/"):
        raise ProjectError(400, "Absolute upload paths are not allowed")
    segments = [part.strip() for part in normalized.split("/")]
    segments = [part for part in segments if part not in ("", ".")]
    if not segments and not allow_empty:
        raise ProjectError(400, "Upload path is empty")
    if any(part == ".." or ":" in part or "\0" in part for part in segments):
        raise ProjectError(400, "Upload path contains a forbidden path segment")
    if os.name == "nt" and any(Path(part).is_reserved() for part in segments):
        raise ProjectError(400, "Upload path contains a reserved file name")
    return segments


def _verify_destination(root: Path, destination: Path) -> None:
    current = root
    for part in destination.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ProjectError(400, "Upload path traverses a symbolic link")
    if not destination.parent.resolve().is_relative_to(root):
        raise ProjectError(400, "Upload path escapes the project directory")


class UploadSession:
    def __init__(self, catalog: Catalog, boundary: bytes):
        self.catalog = catalog
        self.files: list[str] = []
        self.target: list[str] | None = None
        self.file_count = 0
        self.file_bytes = 0
        self.total_bytes = 0
        self.raw_bytes = 0
        self.payload_bytes = 0
        self.header_bytes = 0
        self.headers: dict[bytes, bytes] = {}
        self.header_name = bytearray()
        self.header_value = bytearray()
        self.target_buffer: bytearray | None = None
        self.destination: Path | None = None
        self.stage: BinaryIO | None = None
        self.ended = False
        self.parser = MultipartParser(
            boundary,
            {
                "on_part_begin": self._begin_part,
                "on_header_field": self._read_header_name,
                "on_header_value": self._read_header_value,
                "on_header_end": self._end_header,
                "on_headers_finished": self._open_part,
                "on_part_data": self._write_part,
                "on_part_end": self._finish_part,
                "on_end": self._finish_request,
            },
        )

    def _begin_part(self) -> None:
        self.headers.clear()
        self.header_name.clear()
        self.header_value.clear()
        self.file_bytes = 0

    def _read_header(
        self, buffer: bytearray, source: bytes, start: int, end: int
    ) -> None:
        self.header_bytes += end - start
        if self.header_bytes > MAX_OVERHEAD_BYTES:
            raise ProjectError(413, "Multipart body overhead exceeds 1 MiB")
        buffer.extend(source[start:end])

    def _read_header_name(self, source: bytes, start: int, end: int) -> None:
        self._read_header(self.header_name, source, start, end)

    def _read_header_value(self, source: bytes, start: int, end: int) -> None:
        self._read_header(self.header_value, source, start, end)

    def _end_header(self) -> None:
        self.headers[bytes(self.header_name).lower()] = bytes(self.header_value)
        self.header_name.clear()
        self.header_value.clear()

    def _open_part(self) -> None:
        disposition, params = parse_options_header(
            self.headers.get(b"content-disposition")
        )
        if disposition != b"form-data":
            return
        name = params.get(b"name")
        if name == b"target_root":
            if self.target is not None:
                raise ProjectError(400, "Only one 'target_root' field is allowed")
            if self.file_count:
                raise ProjectError(400, "'target_root' must appear before file fields")
            self.target_buffer = bytearray()
        elif name == b"files":
            self.file_count += 1
            if self.file_count > MAX_FILES:
                raise ProjectError(413, f"Upload exceeds maximum of {MAX_FILES} files")
            filename = params.get(b"filename")
            if filename is None:
                raise ProjectError(400, "Each uploaded file must include a filename")
            parts = (self.target or []) + _segments(filename.decode())
            self.destination = self.catalog.root.joinpath(*parts)
            if not self.catalog.contains_data(self.destination):
                raise ProjectError(400, "Upload path is reserved for the server cache")
            if not self.catalog.supports(self.destination):
                raise ProjectError(400, f"Unsupported file type: {'/'.join(parts)}")
            _verify_destination(self.catalog.root, self.destination)
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            _verify_destination(self.catalog.root, self.destination)
            # The multipart session owns the stage across parser callbacks.
            self.stage = tempfile.NamedTemporaryFile(  # noqa: SIM115
                mode="wb",
                prefix=".hvat-upload-",
                suffix=".tmp",
                dir=self.destination.parent,
                delete=False,
            )
        elif name is not None:
            raise ProjectError(
                400, "Unexpected multipart field; use 'target_root' or 'files'"
            )

    def _write_part(self, source: bytes, start: int, end: int) -> None:
        length = end - start
        self.payload_bytes += length
        if self.target_buffer is not None:
            if len(self.target_buffer) + length > MAX_TARGET_BYTES:
                raise ProjectError(
                    413,
                    f"'target_root' exceeds the maximum of {MAX_TARGET_BYTES} bytes",
                )
            self.target_buffer.extend(source[start:end])
        elif self.stage is not None:
            self.file_bytes += length
            self.total_bytes += length
            if self.file_bytes > MAX_FILE_BYTES:
                raise ProjectError(
                    413, f"Upload exceeds per-file limit ({MAX_FILE_BYTES} bytes)"
                )
            if self.total_bytes > MAX_TOTAL_BYTES:
                raise ProjectError(
                    413, f"Upload exceeds total limit ({MAX_TOTAL_BYTES} bytes)"
                )
            self.stage.write(source[start:end])

    def _finish_part(self) -> None:
        if self.target_buffer is not None:
            self.target = _segments(self.target_buffer.decode(), allow_empty=True)
            self.target_buffer = None
        if self.stage is None or self.destination is None:
            return
        if not self.file_bytes:
            raise ProjectError(400, "Uploaded file is empty")
        self.stage.close()
        _verify_destination(self.catalog.root, self.destination)
        for version in count(1):
            candidate = self.destination
            if version > 1:
                candidate = candidate.with_name(
                    f"{candidate.stem}_v{version}{candidate.suffix}"
                )
            try:
                os.link(self.stage.name, candidate, follow_symlinks=False)
            except FileExistsError:
                continue
            except OSError as exc:
                raise ProjectError(
                    500, "No-clobber upload publication failed; check hard-link support"
                ) from exc
            self.files.append(candidate.relative_to(self.catalog.root).as_posix())
            self.close()
            self.destination = None
            break

    def _finish_request(self) -> None:
        self.ended = True

    def feed(self, chunk: bytes) -> None:
        for offset in range(0, len(chunk), FEED_BYTES):
            frame = chunk[offset : offset + FEED_BYTES]
            if not self.ended:
                self.parser.write(frame)
            self.raw_bytes += len(frame)
            # The multipart parser may retain a possible delimiter prefix
            # between writes. Count it on the next frame, or at end of body.
            pending = 0 if self.ended else len(self.parser.boundary) + 8
            if self.raw_bytes - self.payload_bytes > MAX_OVERHEAD_BYTES + pending:
                raise ProjectError(413, "Multipart body overhead exceeds 1 MiB")

    def close(self) -> None:
        if self.stage is not None:
            self.stage.close()
            Path(self.stage.name).unlink(missing_ok=True)
            self.stage = None


async def upload(
    catalog: Catalog,
    content_type: str,
    body: AsyncIterable[bytes],
) -> list[str]:
    mime, options = parse_options_header(content_type)
    boundary = options.get(b"boundary", b"")
    if mime != b"multipart/form-data" or not boundary or len(boundary) > 70:
        raise ProjectError(400, "Expected a valid multipart/form-data boundary")
    session = UploadSession(catalog, boundary)
    try:
        async for chunk in body:
            await run_in_threadpool(session.feed, chunk)
        if session.raw_bytes - session.payload_bytes > MAX_OVERHEAD_BYTES:
            raise ProjectError(413, "Multipart body overhead exceeds 1 MiB")
        if not session.ended:
            raise ProjectError(400, "Multipart body ended before the final boundary")
        if not session.files:
            raise ProjectError(400, "No files were uploaded")
        return session.files
    except (
        ProjectError,
        MultipartParseError,
        UnicodeError,
        OSError,
        ClientDisconnect,
    ) as exc:
        if isinstance(exc, ProjectError):
            status, message = exc.status, str(exc)
        elif isinstance(exc, OSError):
            status, message = 500, "Could not stage or publish uploaded file"
        else:
            status, message = 400, "Invalid or interrupted multipart upload"
        if session.files:
            message = f"PARTIAL_UPLOAD: {len(session.files)} file(s) were kept; remaining upload failed: {message}"
        raise ProjectError(status, message) from exc
    finally:
        session.close()
