"""Copy tool sources and dispatch to the appropriate build backend."""

import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from astral_dev_toolchain_core import GoToolSpec, RustToolSpec, Tool

from ._build_go import GoBuilder
from ._build_rust import RustBuilder
from ._plan import Plan


@dataclass
class Builder:
    plan: Plan
    tool: Tool

    def build(self) -> None:
        with TemporaryDirectory() as tempdir:
            # Build up our directory structure. Roughly:
            #
            # {tmpdir}
            # |
            # |- builder/
            # | |
            # | |- pyproject.toml (generated for Rust builds)
            # | |- README.md (generated for Rust and Go builds)
            # |
            # |- src/ (git clone contents)
            src_dir = Path(tempdir) / "src"
            build_dir = Path(tempdir) / "builder"
            build_dir.mkdir()
            # Builds can modify the checkout, including its Cargo configuration.
            source = self.plan.toolchain_dir / self.tool.source.commit / "src"
            shutil.copytree(source, src_dir, symlinks=True)

            package_name = self.tool.python_package_name
            match self.tool.tool:
                case GoToolSpec():
                    go_builder = GoBuilder.prepare(self.plan, self.tool, package_name)
                    go_builder.build(src_dir, build_dir)
                case RustToolSpec():
                    rust_builder = RustBuilder.prepare(
                        self.plan, self.tool, package_name
                    )
                    rust_builder.build(src_dir, build_dir)
