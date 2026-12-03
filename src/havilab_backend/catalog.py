"""Project-relative image paths and wire IDs shared by image and project routes."""

import os
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

_IMAGE_ID = re.compile(r"id:((?:[0-9a-fA-F]{2})+)")


@dataclass(frozen=True, slots=True)
class ImageEntry:
    id: str
    name: str
    path: str
    format: str


class ImageNotFound(Exception):
    pass


class Catalog:
    def __init__(
        self,
        root: Path,
        supports: Callable[[Path], bool],
        *,
        excluded: tuple[Path, ...] = (),
    ) -> None:
        self.root = root.resolve()
        self.supports = supports
        self._excluded = tuple(path.resolve() for path in excluded)

    def contains_data(self, path: Path) -> bool:
        return not any(path.is_relative_to(directory) for directory in self._excluded)

    def paths(self) -> Iterator[Path]:
        # Do not enter symlinked directories or include symlinked images.
        pending = [self.root]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        # Python uses surrogate escapes for non-UTF-8 names on
                        # Unix. Such names cannot produce valid wire IDs.
                        try:
                            entry.name.encode()
                        except UnicodeEncodeError:
                            continue
                        path = Path(entry.path)
                        if not self.contains_data(path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif entry.is_file(follow_symlinks=False) and self.supports(
                            path
                        ):
                            yield path
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                continue

    def entries(self) -> list[ImageEntry]:
        entries = []
        for path in self.paths():
            relative = path.relative_to(self.root).as_posix()
            entries.append(
                ImageEntry(
                    "id:" + relative.encode().hex(),
                    path.name,
                    relative,
                    path.suffix[1:].upper(),
                )
            )
        return sorted(entries, key=lambda entry: entry.path)

    def resolve(self, image_id: str) -> Path:
        match = _IMAGE_ID.fullmatch(image_id)
        if match:
            try:
                relative = bytes.fromhex(match[1]).decode()
            except UnicodeError:
                raise ImageNotFound(image_id) from None
            components = relative.split("/")
            if any(part in {"", ".", ".."} or "\x00" in part for part in components):
                raise ImageNotFound(image_id)
            if os.name == "nt" and any(
                "\\" in part or ":" in part for part in components
            ):
                raise ImageNotFound(image_id)
            path = self.root
            for part in components:
                path = path / part
                if path.is_symlink():
                    raise ImageNotFound(image_id)
            if (
                path.is_file()
                and path.resolve().is_relative_to(self.root)
                and self.contains_data(path)
                and self.supports(path)
            ):
                return path
        elif not image_id.startswith("id:"):
            # Older project bundles may still refer to the original lossy IDs.
            for path in self.paths():
                relative = path.relative_to(self.root).as_posix()
                legacy_id = "".join(
                    char
                    if char in "-_"
                    or char.isalpha()
                    or unicodedata.category(char)[0] == "N"
                    else "_"
                    for char in relative
                )
                if legacy_id == image_id:
                    return path
        raise ImageNotFound(image_id)
