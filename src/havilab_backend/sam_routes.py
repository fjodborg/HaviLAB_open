"""SAM wire schema and route error mapping."""

import json
import logging
import math

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .catalog import ImageNotFound
from .metrics import Metrics
from .sam_engine import Box, Point
from .sam_service import Bands, SegmentationService

MAX_BODY = 2 * 1024**2
logger = logging.getLogger(__name__)


class SamRequestError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


async def _request_json(request: Request) -> dict:
    content_type = request.headers.get("content-type", "").partition(";")[0].lower()
    if content_type != "application/json" and not content_type.endswith("+json"):
        raise SamRequestError(
            415, "invalid_inputs", "Expected an application/json request"
        )
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise SamRequestError(413, "invalid_inputs", "SAM request exceeds 2 MiB")
        body.extend(chunk)
    try:
        document = json.loads(body)
        if not isinstance(document, dict):
            raise TypeError("Expected a JSON object")
        return document
    except (TypeError, ValueError, RecursionError) as exc:
        raise SamRequestError(
            400, "invalid_inputs", "Invalid SAM request JSON"
        ) from exc


def _bands(data: dict) -> Bands:
    bands = data.get("bands", {})
    if not isinstance(bands, dict):
        raise TypeError("bands must be an object")
    r, g, b = (bands.get(name, index) for index, name in enumerate("rgb"))
    if any(type(band) is not int or not 0 <= band < 2**32 for band in (r, g, b)):
        raise ValueError("Band indices must be non-negative integers")
    return r, g, b


def _number(value) -> float:
    if (
        type(value) not in (float, int)
        or abs(value) > 3.402823466e38
        or not math.isfinite(value)
    ):
        raise ValueError("Coordinates must be finite numbers")
    return float(value)


def _prompts(inputs) -> tuple[list[Point], Box | None]:
    if not isinstance(inputs, dict):
        raise TypeError("inputs must be an object")
    raw = inputs.get("points")
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise TypeError("points must be an array")
    entries = []
    if raw and isinstance(raw[0], list):
        labels = inputs.get("labels")
        if not isinstance(labels, list) or len(labels) != len(raw):
            raise ValueError("points and labels length mismatch")
        for coords, label in zip(raw, labels, strict=True):
            if not isinstance(coords, list) or len(coords) != 2:
                raise ValueError("point entries must be [x, y]")
            entries.append((*coords, label))
    else:
        for point in raw:
            if not isinstance(point, dict):
                raise TypeError("point entries must be objects")
            entries.append((point.get("x"), point.get("y"), point.get("label")))
    points = []
    for x, y, label in entries:
        if type(label) is not int or not -(2**31) <= label < 2**31:
            raise ValueError("point label must be an integer")
        points.append((_number(x), _number(y), label))
    box = inputs.get("box")
    if box is not None:
        if not isinstance(box, list) or len(box) != 4:
            raise ValueError("box must be [x1, y1, x2, y2]")
        x1, y1, x2, y2 = map(_number, box)
        return points, (x1, y1, x2, y2)
    if not points:
        raise ValueError("At least one prompt (points or box) is required")
    return points, None


def sam_routes(service: SegmentationService | None, metrics: Metrics) -> APIRouter:
    router = APIRouter()

    async def run(request: Request, infer: bool):
        try:
            document = await _request_json(request)
            model_id, image_id = document.get("model_id"), document.get("image_id")
            if not isinstance(model_id, str) or not isinstance(image_id, str):
                raise SamRequestError(
                    422, "invalid_inputs", "model_id and image_id must be strings"
                )
            with metrics.measure("sam_infer" if infer else "sam_warm"):
                if service is None:
                    raise SamRequestError(
                        503, "model_unavailable", "No models available on this server"
                    )
                if model_id != service.engine.id:
                    raise SamRequestError(
                        400, "model_not_found", f"Model '{model_id}' not found"
                    )
                try:
                    bands = _bands(document)
                    if infer:
                        points, box = _prompts(document.get("inputs"))
                except (TypeError, ValueError) as exc:
                    raise SamRequestError(400, "invalid_inputs", str(exc)) from exc
                if infer:
                    return await run_in_threadpool(
                        service.infer, image_id, bands, points, box
                    )
                await run_in_threadpool(service.warm, image_id, bands)
                return Response(status_code=202)
        except SamRequestError as exc:
            return JSONResponse(
                {"error": str(exc), "code": exc.code}, status_code=exc.status
            )
        except (ImageNotFound, FileNotFoundError):
            return JSONResponse(
                {"error": "Image not found", "code": "image_not_found"}, status_code=404
            )
        except Exception:
            logger.exception("SAM inference or preparation failed")
            code = "inference_failed" if infer else "internal_error"
            return JSONResponse(
                {"error": "SAM could not process this image", "code": code},
                status_code=500,
            )

    @router.post("/sam/infer")
    async def infer(request: Request):
        return await run(request, True)

    @router.post("/sam/warm")
    async def warm(request: Request):
        return await run(request, False)

    return router
