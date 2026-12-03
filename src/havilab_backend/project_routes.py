import re
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from anyio import Lock
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect

from . import archives
from .catalog import Catalog
from .config import Config
from .project_state import MAX_PROJECT_STATE_BYTES, ProjectError, ProjectState
from .uploads import upload


class ArchiveResponse(StreamingResponse):
    def __init__(self, archive: BinaryIO, filename: str) -> None:
        self.archive = archive
        quoted = quote(filename)
        disposition = (
            f'attachment; filename="{filename}"'
            if quoted == filename or filename.isascii()
            else f"attachment; filename*=utf-8''{quoted}"
        )
        super().__init__(
            iter(lambda: archive.read(128 * 1024), b""),
            media_type="application/zip",
            headers={"Content-Disposition": disposition},
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.archive.close()


def _parse_u64(value: str, field: str) -> int:
    if not re.fullmatch(r"\+?[0-9]{1,20}", value) or int(value) >= 2**64:
        raise ProjectError(400, f"Invalid {field}; expected a non-negative integer")
    return int(value)


def _query(request: Request, name: str) -> str | None:
    values = request.query_params.getlist(name)
    if len(values) > 1:
        raise ProjectError(400, f"Only one {name} is allowed")
    return values[0] if values else None


def project_routes(config: Config, catalog: Catalog) -> APIRouter:
    router = APIRouter()
    store = ProjectState(catalog.root)
    save_lock = Lock()

    @router.api_route("/project-state", methods=["GET", "HEAD"])
    def load_project():
        return Response(store.read(), media_type="application/json")

    @router.put("/project-state")
    @router.put("/project-state/stream")
    async def save_project(request: Request):
        # FIFO ordering across both endpoints. A broken body never advances
        # the saved revision, and no request can overtake an earlier save.
        async with save_lock:
            stage = None
            total = 0
            try:
                stage = store.stage()
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > MAX_PROJECT_STATE_BYTES:
                        raise ProjectError(
                            413, "Project state payload exceeds limit of 64 MiB"
                        )
                    if chunk:
                        await run_in_threadpool(stage.write, chunk)
                if total == 0:
                    raise ProjectError(400, "Request body is empty")
                await run_in_threadpool(store.commit, stage)
            except ClientDisconnect as exc:
                raise ProjectError(400, "Project state upload was interrupted") from exc
            except OSError as exc:
                raise ProjectError(
                    500, "Could not save project state; check the project directory"
                ) from exc
            finally:
                if stage is not None:
                    stage.close()
                    Path(stage.name).unlink(missing_ok=True)
        return Response(status_code=204)

    @router.post("/images/upload", status_code=201)
    async def upload_images(request: Request):
        files = await upload(
            catalog, request.headers.get("content-type", ""), request.stream()
        )
        return JSONResponse({"uploaded": len(files), "files": files}, status_code=201)

    @router.api_route("/images/download", methods=["GET", "HEAD"])
    def download_images(request: Request):
        entries = archives.snapshot(catalog)
        if request.method == "HEAD":
            return Response(media_type="application/zip")
        part = archives.Part(
            f"{archives.archive_base(config.project_name)}_images.zip", entries
        )
        return _archive_response(part)

    if config.profile == "full":

        def current_plan(request: Request) -> archives.DownloadPlan:
            value = _query(request, "part_size_mb")
            mb = (
                256
                if value is None
                else min(1024, max(16, _parse_u64(value, "part_size_mb")))
            )
            return archives.plan(
                archives.snapshot(catalog), config.project_name, mb * archives.MIB
            )

        @router.api_route("/images/download/plan", methods=["GET", "HEAD"])
        def download_plan(request: Request):
            _query(request, "plan_id")
            return current_plan(request).document()

        @router.api_route("/images/download/part/{part_index}", methods=["GET", "HEAD"])
        def download_part(request: Request, part_index: str):
            index = _parse_u64(part_index, "download part index")
            expected = _query(request, "plan_id")
            plan = current_plan(request)
            if expected is not None and expected != plan.id:
                raise ProjectError(
                    409, "Download plan changed; refresh the download plan"
                )
            if index >= len(plan.parts):
                raise ProjectError(
                    404,
                    f"Invalid download part index {index} (available parts: {len(plan.parts)})",
                )
            if request.method == "HEAD":
                return Response(media_type="application/zip")
            return _archive_response(plan.parts[index])

    return router


def _archive_response(part: archives.Part) -> Response:
    try:
        return ArchiveResponse(archives.build(part), part.filename)
    except OSError as exc:
        raise ProjectError(
            500,
            "Could not build the image archive; check files and temporary disk space",
        ) from exc
