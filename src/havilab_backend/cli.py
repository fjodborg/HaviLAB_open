import argparse
import os
from importlib.util import find_spec
from pathlib import Path

import uvicorn

from . import __version__
from .app import create_app
from .config import Config
from .sam_engine import PROVIDERS
from .sam_models import VARIANTS, SamStartupError

DEFAULT_SAM_PROVIDER = "cpu"


def _env_boolean(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    value = raw.lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def main() -> None:
    parser = argparse.ArgumentParser(description="HaviLAB REST backend")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--profile",
        choices=("simple", "full"),
        default="full",
        help="backend profile (default: %(default)s)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address (default: %(default)s; use 0.0.0.0 for all IPv4 interfaces)",
    )
    parser.add_argument(
        "-p", "--port", type=int, default=os.getenv("HVAT_PORT", "3000")
    )
    parser.add_argument(
        "-d", "--data-dir", type=Path, default=os.getenv("HVAT_DATA_DIR", "./data")
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=os.getenv("HVAT_CACHE_DIR", "./.cache/pyramids"),
    )
    parser.add_argument(
        "--max-cache-mb", type=int, default=os.getenv("HVAT_MAX_CACHE_MB", "2048")
    )
    parser.add_argument("-n", "--name", default=os.getenv("HVAT_PROJECT_NAME"))
    parser.add_argument(
        "--pyramid-concurrency",
        type=int,
        default=os.getenv("HVAT_PYRAMID_CONCURRENCY", "2"),
    )
    parser.add_argument(
        "--band-cache-size", type=int, default=os.getenv("HVAT_BAND_CACHE_SIZE", "4")
    )
    sam_flags = parser.add_mutually_exclusive_group()
    sam_flags.add_argument(
        "--sam-enabled",
        action="store_true",
        default=None,
        help="require SAM (full profile enables it automatically with SAM dependencies)",
    )
    sam_flags.add_argument(
        "--no-sam",
        dest="sam_enabled",
        action="store_false",
        help="run without loading or downloading SAM models",
    )
    parser.add_argument(
        "--sam-offline", action="store_true", help="require existing SAM2 model files"
    )
    parser.add_argument(
        "--sam-model-dir", type=Path, default=os.getenv("HVAT_SAM_MODEL_DIR")
    )
    parser.add_argument(
        "--sam-variant",
        choices=tuple(VARIANTS),
        default=os.getenv("HVAT_SAM_VARIANT", "tiny"),
        help="SAM2 model variant (default: tiny)",
    )
    parser.add_argument(
        "--sam-provider",
        choices=("auto", *PROVIDERS),
        default=os.getenv("HVAT_SAM_PROVIDER", DEFAULT_SAM_PROVIDER),
        help=f"SAM2 execution provider (default: {DEFAULT_SAM_PROVIDER})",
    )
    parser.add_argument(
        "--sam-cache-size", type=int, default=os.getenv("HVAT_SAM_CACHE_SIZE", "50")
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.max_cache_mb < 0:
        parser.error("--max-cache-mb cannot be negative")
    if args.data_dir.exists() and not args.data_dir.is_dir():
        parser.error("--data-dir must be a directory")
    if min(args.band_cache_size, args.sam_cache_size, args.pyramid_concurrency) < 0:
        parser.error("Cache sizes and pyramid concurrency must be non-negative")
    try:
        requested_sam = args.sam_enabled
        if requested_sam is None:
            requested_sam = _env_boolean("HVAT_SAM_ENABLED")
        sam_offline = args.sam_offline or bool(_env_boolean("HVAT_SAM_OFFLINE"))
    except ValueError as exc:
        parser.error(str(exc))
    sam_enabled = requested_sam
    if sam_enabled is None:
        sam_enabled = args.profile == "full" and all(
            find_spec(package) is not None for package in ("onnxruntime", "scipy")
        )
    if (
        args.sam_provider not in ("auto", *PROVIDERS)
        or args.sam_variant not in VARIANTS
    ):
        parser.error("Invalid SAM provider or model variant; refer to --help")
    if sam_enabled and args.profile != "full":
        parser.error("SAM requires --profile full")
    if (
        args.profile == "full"
        and not sam_enabled
        and requested_sam is None
        and (
            args.sam_model_dir is not None
            or args.sam_variant != "tiny"
            or args.sam_provider != DEFAULT_SAM_PROVIDER
            or args.sam_cache_size != 50
        )
    ):
        parser.error(
            "SAM settings require SAM dependencies (the default uv group or the sam/sam-cuda extra)"
        )
    config = Config(
        data_dir=args.data_dir,
        cache_dir=args.cache_dir,
        profile=args.profile,
        name=args.name,
        max_cache_bytes=args.max_cache_mb * 1024**2,
        band_cache_size=args.band_cache_size,
        pyramid_concurrency=max(1, args.pyramid_concurrency),
        sam_enabled=sam_enabled,
        sam_offline=sam_offline,
        sam_model_dir=args.sam_model_dir or Path(".cache/models"),
        sam_variant=args.sam_variant,
        sam_provider=args.sam_provider,
        sam_cache_size=args.sam_cache_size,
    )
    try:
        app = create_app(config)
    except SamStartupError as exc:
        parser.exit(1, f"havilab-backend: {exc}\n")
    uvicorn.run(app, host=args.host, port=args.port)
