from contextlib import nullcontext
from dataclasses import asdict

from fastapi import APIRouter
from fastapi.responses import (
    FileResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from . import __version__
from .config import Config
from .images import ImageService
from .imaging import MAX_PYRAMID_LEVEL
from .loaders import InvalidImage
from .metrics import Metrics
from .pyramids import Pyramids
from .sam_service import MAX_CONCURRENT_INFERENCES, SegmentationService
from .uploads import MAX_FILE_BYTES

BAND_HEADERS = (
    "X-Hvat-Width",
    "X-Hvat-Height",
    "X-Hvat-Num-Bands",
    "X-Hvat-Num-Layers",
    "X-Hvat-Payload",
    "X-Hvat-Layout",
    "X-Hvat-Payload-Version",
)


def image_routes(
    config: Config,
    images: ImageService,
    pyramids: Pyramids | None,
    metrics: Metrics | None,
    sam: SegmentationService | None,
) -> APIRouter:
    router = APIRouter()
    catalog = images.catalog
    full = config.profile == "full"

    @router.api_route("/info", methods=["GET", "HEAD"])
    def info():
        return {
            "name": config.project_name,
            "image_count": sum(1 for _ in catalog.paths()),
            "version": __version__,
        }

    @router.api_route("/capabilities", methods=["GET", "HEAD"])
    def capabilities():
        return {
            "protocol_version": 2,
            "server": {"name": "havilab-python", "version": __version__},
            "limits": {
                "max_image_size": MAX_FILE_BYTES,
                "max_pyramid_levels": MAX_PYRAMID_LEVEL,
                "max_concurrent_inferences": MAX_CONCURRENT_INFERENCES if full else 0,
            },
            "features": {
                "project_state": True,
                "downloads": True,
                "thumbnails": True,
                "inference": sam is not None,
                "sam": sam is not None,
                "managed_upload_keep_both": True,
            },
            "download_mode": "chunked" if full else "single_zip",
            "models": [sam.capability()] if sam is not None else [],
        }

    @router.api_route("/images", methods=["GET", "HEAD"])
    def list_images():
        return [asdict(entry) for entry in catalog.entries()]

    @router.api_route("/images/{image_id}/bands", methods=["GET", "HEAD"])
    def bands(image_id: str):
        with metrics.measure("image_bands") if metrics is not None else nullcontext():
            payload = images.bands(catalog.resolve(image_id))
        dims = payload.dimensions
        values = (
            str(dims.width),
            str(dims.height),
            str(dims.bands),
            str(len(payload.layers)),
            "rgba_layers_u8",
            "layer-major",
            "1",
        )
        return StreamingResponse(
            iter(payload.layers),
            headers=dict(zip(BAND_HEADERS, values, strict=True)),
            media_type="application/octet-stream",
        )

    @router.api_route("/images/{image_id}/meta", methods=["GET", "HEAD"])
    def metadata(image_id: str):
        path = catalog.resolve(image_id)
        dims = images.dimensions(path)
        result = {
            "id": image_id,
            "name": path.name,
            "format": path.suffix[1:].upper(),
            "width": dims.width,
            "height": dims.height,
            "bands": dims.bands,
        }
        if pyramids is not None:
            result["pyramid"] = pyramids.describe(path, dims)
        return result

    @router.api_route("/images/{image_id}/thumbnail", methods=["GET", "HEAD"])
    def preview(image_id: str):
        path = catalog.resolve(image_id)
        try:
            cached = pyramids.preview(path) if pyramids is not None else None
            png = cached if cached is not None else images.preview(path)
        except InvalidImage as exc:
            return PlainTextResponse(f"Thumbnail failed: {exc}", status_code=404)
        return Response(
            png,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.api_route("/images/{image_id}/raw", methods=["GET", "HEAD"])
    def raw(image_id: str):
        path = catalog.resolve(image_id)
        filename = path.name.replace('"', "_")
        return FileResponse(
            path, filename=filename, media_type="application/octet-stream"
        )

    if metrics is not None:
        router.add_api_route("/metrics", metrics.snapshot, methods=["GET", "HEAD"])

    return router
