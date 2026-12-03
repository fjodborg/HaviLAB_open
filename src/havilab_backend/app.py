import asyncio
import logging
from contextlib import asynccontextmanager
from threading import Event

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import PlainTextResponse

from .catalog import Catalog, ImageNotFound
from .config import Config
from .images import ImageService
from .loaders import (
    ImageLoader,
    InvalidImage,
    Loaders,
    NpyLoader,
    PillowLoader,
    StandardImageDecodeError,
)
from .metrics import Metrics
from .project_routes import project_routes
from .project_state import ProjectError
from .pyramids import CACHE_NAME, Pyramids
from .routes import BAND_HEADERS, image_routes
from .sam_engine import Sam2Engine
from .sam_routes import sam_routes
from .sam_service import SegmentationEngine, SegmentationService

logger = logging.getLogger(__name__)


def create_app(
    config: Config,
    *,
    extra_loaders: tuple[ImageLoader, ...] = (),
    segmentation_engine: SegmentationEngine | None = None,
) -> FastAPI:
    loaders = Loaders((PillowLoader(), NpyLoader(), *extra_loaders))
    full = config.profile == "full"
    excluded = (config.cache_dir.resolve() / CACHE_NAME,) if full else ()
    catalog = Catalog(config.data_dir, loaders.supports, excluded=excluded)
    images = ImageService(
        catalog,
        loaders,
        cache_bytes=config.max_cache_bytes if config.profile == "full" else 0,
        cache_entries=config.band_cache_size if config.profile == "full" else 0,
    )
    pyramids = (
        Pyramids(config.cache_dir, images, config.pyramid_concurrency) if full else None
    )
    metrics = Metrics() if full else None
    sam = None
    if full and (config.sam_enabled or segmentation_engine is not None):
        engine = segmentation_engine or Sam2Engine(
            config.sam_model_dir,
            config.sam_variant,
            config.sam_provider,
            fetch_missing=not config.sam_offline,
        )
        sam = SegmentationService(images, engine, config.sam_cache_size)

    @asynccontextmanager
    async def lifespan(_app):
        stop = None
        task = None
        if pyramids is not None:
            stop = Event()
            task = asyncio.create_task(asyncio.to_thread(pyramids.pregenerate, stop))
        try:
            yield
        finally:
            if task is not None:
                stop.set()
                await task

    app = FastAPI(
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    app.include_router(
        image_routes(config, images, pyramids, metrics, sam), prefix="/api"
    )
    app.include_router(project_routes(config, catalog), prefix="/api")
    if metrics is not None:
        app.include_router(sam_routes(sam, metrics), prefix="/api")
        app.add_middleware(GZipMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[*BAND_HEADERS, "Content-Disposition"],
    )

    @app.exception_handler(ImageNotFound)
    @app.exception_handler(FileNotFoundError)
    async def missing(_request: Request, _exc: Exception):
        return PlainTextResponse("Image not found", status_code=404)

    @app.exception_handler(InvalidImage)
    async def bad_image(_request: Request, exc: InvalidImage):
        return PlainTextResponse(str(exc), status_code=400)

    @app.exception_handler(ProjectError)
    async def project_error(_request: Request, exc: ProjectError):
        if exc.status >= 500:
            logger.warning("Project operation failed", exc_info=exc)
        return PlainTextResponse(str(exc), status_code=exc.status)

    @app.exception_handler(StandardImageDecodeError)
    async def raster_decode_error(_request: Request, exc: StandardImageDecodeError):
        return PlainTextResponse(str(exc), status_code=500)

    @app.exception_handler(OSError)
    async def filesystem_error(_request: Request, exc: OSError):
        logger.warning("Could not read project image", exc_info=exc)
        return PlainTextResponse("Could not read the project image", status_code=500)

    return app
