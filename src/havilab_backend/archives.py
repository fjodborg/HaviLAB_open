"""Plan and build project ZIP downloads without buffering entire archives."""

import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from .catalog import Catalog
from .project_state import ProjectError

MIB = 1024**2


@dataclass(frozen=True)
class Entry:
    path: Path
    name: str
    size: int


@dataclass(frozen=True)
class Part:
    filename: str
    entries: list[Entry]


@dataclass(frozen=True)
class DownloadPlan:
    id: str
    size: int
    parts: list[Part]

    def document(self) -> dict:
        parts = [
            {
                "index": index,
                "filename": part.filename,
                "file_count": len(part.entries),
                "total_bytes": sum(entry.size for entry in part.entries),
            }
            for index, part in enumerate(self.parts)
        ]
        return {
            "plan_id": self.id,
            "part_size_bytes": self.size,
            "part_count": len(parts),
            "total_files": sum(part["file_count"] for part in parts),
            "total_bytes": sum(part["total_bytes"] for part in parts),
            "parts": parts,
        }


def archive_base(project_name: str) -> str:
    return re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', "_", project_name.strip()) or "project"


def snapshot(catalog: Catalog) -> list[Entry]:
    entries = []
    for image in catalog.entries():
        path = catalog.root / image.path
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            continue
        parts = image.path.replace("\\", "/").split("/")
        if any(part in {"", ".", ".."} or ":" in part for part in parts):
            raise ProjectError(
                400, "An image name is not safe to include in a ZIP archive"
            )
        entries.append(Entry(path, image.path, size))
    if not entries:
        raise ProjectError(404, "No project images available for download")
    return entries


def plan(entries: list[Entry], project_name: str, size: int) -> DownloadPlan:
    # Opaque plan token; the path/size snapshot and requested part size bind it.
    fingerprint = json.dumps(
        [size, [(e.name, e.size) for e in entries]], separators=(",", ":")
    )
    ident = hashlib.blake2b(fingerprint.encode(), digest_size=8).hexdigest()
    groups: list[list[Entry]] = [[]]
    group_size = 0
    for entry in entries:
        estimate = max(1, entry.size)
        if groups[-1] and group_size + estimate > size:
            groups.append([])
            group_size = 0
        groups[-1].append(entry)
        group_size += estimate
    return DownloadPlan(
        ident,
        size,
        [
            Part(f"{archive_base(project_name)}_images_part{i:03}.zip", group)
            for i, group in enumerate(groups, 1)
        ],
    )


def build(part: Part) -> BinaryIO:
    # ArchiveResponse owns the file after a successful build.
    archive = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115
    try:
        with ZipFile(archive, "w", compression=ZIP_STORED) as output:
            for entry in part.entries:
                info = ZipInfo(entry.name)
                info.external_attr = 0o100644 << 16
                info.file_size = entry.size
                with (
                    entry.path.open("rb") as source,
                    output.open(info, "w", force_zip64=entry.size >= 2**31) as target,
                ):
                    shutil.copyfileobj(source, target, length=128 * 1024)
        archive.seek(0)
        return archive
    except BaseException:
        archive.close()
        raise
