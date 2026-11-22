"""Build Rust tools with maturin."""

import json
import logging
import os
import shlex
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import tomlkit
from astral_dev_toolchain_core import RustToolSpec, Tool
from packaging.version import Version

from ._metadata import prepare_readme
from ._plan import Plan

logger = logging.getLogger(__name__)


def _upstream_maturin_manifest(src_dir: Path) -> Path | None:
    try:
        pyproject = (src_dir / "pyproject.toml").resolve(strict=True)
    except FileNotFoundError:
        return None
    if not pyproject.is_relative_to(src_dir.resolve()) or not pyproject.is_file():
        raise ValueError(f"expected a regular pyproject.toml inside {src_dir}")
    with pyproject.open("rb") as stream:
        upstream = tomllib.load(stream)

    tool = upstream.get("tool")
    if isinstance(tool, dict):
        maturin = tool.get("maturin")
    else:
        maturin = None

    if isinstance(maturin, dict):
        manifest = maturin.get("manifest-path")
    else:
        manifest = None

    if manifest is None:
        return None
    if not isinstance(manifest, str) or not manifest:
        raise ValueError(
            f"{pyproject}: tool.maturin.manifest-path must be a non-empty string"
        )
    return (src_dir / manifest).resolve()


@dataclass(frozen=True)
class _CargoPackage:
    manifest: Path
    version: str
    readme: Path


@dataclass
class RustBuilder:
    plan: Plan
    tool: Tool[RustToolSpec]
    package_name: str

    @classmethod
    def prepare(
        cls, plan: Plan, tool: Tool[RustToolSpec], package_name: str
    ) -> RustBuilder:
        return cls(plan=plan, tool=tool, package_name=package_name)

    def build(self, src_dir: Path, build_dir: Path) -> None:
        self._prepare(src_dir, build_dir)

        command = [self.plan.maturin_bin, "build", "--release", "--zig"]
        if self.tool.tool.no_default_features:
            command.append("--no-default-features")
        if self.tool.tool.features:
            command.extend(["--features", ",".join(self.tool.tool.features)])
        command.extend(["--out", self.plan.output_dir])

        # Remap the temporary checkout to /src so paths in debug info and
        # file!() are reproducible across builds.
        remap = tomlkit.string(f"--remap-path-prefix={src_dir.resolve()}=/src")

        # Cargo combines cfg(all()) flags with the target triple's flags.
        # Both take precedence over build.rustflags.
        # TODO(#142): Use trim-paths once we upgrade to Rust 1.101.
        # Stabilization: https://github.com/rust-lang/cargo/pull/17488
        command.extend(
            ["--config", f"target.'cfg(all())'.rustflags=[{remap.as_string()}]"]
        )

        if self.plan.dry_run and self.tool.tool.env:
            logger.info("[dry-run] environment overrides: %r", self.tool.tool.env)

        for target in self.plan.targets:
            target_command = [*command, "--target", target]
            if target.endswith("-windows-msvc"):
                # Derive the PE timestamp from the binary's contents.
                target_command.extend(["--", "-C", "link-arg=/Brepro"])
            if self.plan.dry_run:
                logger.info(
                    "[dry-run] would have run: '%s' in '%s'",
                    shlex.join([str(arg) for arg in target_command]),
                    build_dir,
                )
            else:
                target_env = os.environ | self.tool.tool.env

                # Record '.' as the compilation directory to keep the temporary
                # build path out of the debug info for glibc and libunwind.
                # See https://github.com/ziglang/zig/issues/9361 for the broader
                # request for relative debug paths in Zig.
                if target.endswith("-linux-gnu"):
                    # Rust and linker flags don't reach Zig's Clang invocations.
                    # In CCC_OVERRIDE_OPTIONS, '+' appends the flag and '#'
                    # silences Clang's override log.
                    # See https://github.com/llvm/llvm-project/pull/142396
                    overrides = target_env.get("CCC_OVERRIDE_OPTIONS", "#")
                    target_env["CCC_OVERRIDE_OPTIONS"] = (
                        f"{overrides} +-fdebug-compilation-dir=."
                    )
                subprocess.run(
                    target_command,
                    check=True,
                    cwd=build_dir,
                    env=target_env,
                )

    def _prepare(self, src_dir: Path, build_dir: Path) -> None:
        if not self.tool.tool.cargo_config:
            # Cargo has no option to disable configuration discovered in a source
            # tree, and higher-priority configuration cannot clear array values.
            # The checkout is temporary, so remove both supported filenames.
            cargo_dir = src_dir / ".cargo"
            for name in ("config.toml", "config"):
                config = cargo_dir / name
                if config.is_file() or config.is_symlink():
                    logger.info("ignoring upstream Cargo configuration: %s", config)
                    config.unlink()

        package = self._manifest_metadata(src_dir)

        raw_version = self.tool.tool.version or package.version
        version = Version(raw_version)
        if self.tool.tool.rebuild:
            version = version.__replace__(post=self.tool.tool.rebuild)

        readme = prepare_readme(self.tool, package.readme, build_dir)
        pyproject = {
            "build-system": {
                "requires": ["maturin>=1,<2"],
                "build-backend": "maturin",
            },
            "project": {
                "name": self.package_name,
                "version": str(version),
                "maintainers": [
                    {"name": "Astral", "email": "hey@astral.sh"},
                ],
                "readme": readme.name,
                "dynamic": [
                    "description",
                    "keywords",
                    "license",
                    "urls",
                ],
            },
            "tool": {
                "maturin": {"bindings": "bin", "manifest-path": str(package.manifest)}
            },
        }
        (build_dir / "pyproject.toml").write_text(
            tomlkit.dumps(pyproject), encoding="utf-8"
        )

    def _cargo_metadata(self, src_dir: Path, manifest: Path) -> dict:
        result = subprocess.run(
            [
                self.plan.cargo_bin,
                "metadata",
                "--format-version",
                "1",
                "--no-deps",
                "--manifest-path",
                manifest,
            ],
            check=True,
            cwd=src_dir,
            env=os.environ | self.tool.tool.env,
            stdout=subprocess.PIPE,
            text=True,
        )
        return json.loads(result.stdout)

    def _manifest_metadata(self, src_dir: Path) -> _CargoPackage:
        override = self.tool.tool.manifest
        if override is None:
            manifest = src_dir / "Cargo.toml"
        else:
            manifest = src_dir / override

        metadata = self._cargo_metadata(src_dir, manifest)
        packages = metadata["packages"]
        if override is None:
            default_members = set(metadata["workspace_default_members"])
            packages = [pkg for pkg in packages if pkg["id"] in default_members]

        if override is None and len(packages) == 1:
            package = packages[0]
        else:
            if override is None:
                selected_manifest = _upstream_maturin_manifest(src_dir)
            else:
                selected_manifest = manifest.resolve()

            for package in packages:
                if Path(package["manifest_path"]).resolve() == selected_manifest:
                    break
            else:
                package = None
        if package is None:
            raise ValueError(
                f"could not select a Cargo package for {manifest}. "
                "Set tool.manifest to the package's Cargo.toml."
            )

        member_manifest = Path(package["manifest_path"])
        manifest = member_manifest.resolve()
        if override is None and manifest.parent != member_manifest.parent.resolve():
            raise ValueError(
                f"inferred manifest changes package directory: {member_manifest}"
            )
        # Maturin invokes Cargo on the member, which can inherit dependencies
        # from a nested workspace instead of the one that selected it.
        if override is None and manifest != src_dir / "Cargo.toml":
            member_metadata = self._cargo_metadata(src_dir, manifest)
            if member_metadata["workspace_root"] != metadata["workspace_root"]:
                raise ValueError(
                    f"inferred manifest selects a different Cargo workspace: {manifest}"
                )
        readme = package.get("readme")
        if readme is None:
            raise ValueError(f"package does not declare a README: {manifest}")
        readme_path = (manifest.parent / readme).resolve()
        if not readme_path.is_relative_to(src_dir.resolve()):
            raise ValueError(
                f"package README is outside the source checkout: {readme_path}"
            )
        if not readme_path.is_file():
            raise ValueError(f"package README does not exist: {readme_path}")
        return _CargoPackage(
            manifest=manifest, version=package["version"], readme=readme_path
        )
