import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ImageConfig:
    targets: tuple[str, ...]
    rust_toolchain: str | None = None

    @classmethod
    def load(cls, path: Path) -> ImageConfig:
        with path.open("rb") as stream:
            raw = tomllib.load(stream)

        if raw.get("version") != 1:
            raise ValueError(
                f"unsupported image configuration version: {raw.get('version')!r}"
            )

        rust = raw.get("rust")
        if not isinstance(rust, dict):
            raise TypeError("missing or invalid [rust] table")

        # New configs map triples to CI runners; existing images contain a list.
        return cls(
            targets=tuple(str(target) for target in rust["targets"]),
            rust_toolchain=rust.get("toolchain"),
        )
