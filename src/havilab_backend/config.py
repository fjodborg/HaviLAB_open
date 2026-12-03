from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Profile = Literal["simple", "full"]


@dataclass(frozen=True, slots=True)
class Config:
    data_dir: Path
    cache_dir: Path
    profile: Profile = "simple"
    name: str | None = None
    max_cache_bytes: int = 2 * 1024**3
    band_cache_size: int = 4
    pyramid_concurrency: int = 2
    sam_enabled: bool = False
    sam_offline: bool = True
    sam_model_dir: Path = Path(".cache/models")
    sam_variant: str = "tiny"
    sam_provider: str = "auto"
    sam_cache_size: int = 50

    @property
    def project_name(self) -> str:
        return self.name if self.name is not None else self.data_dir.name or "project"
