"""Build Rust tools with maturin."""

import json
import logging
import os
import shlex
import subprocess
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import tomlkit
from astral_dev_toolchain_core import RustToolSpec, Tool
from packaging.version import Version

from ._metadata import prepare_readme
from ._plan import Plan

logger = logging.getLogger(__name__)


def _configure_backports(lockfile: Path, build_dir: Path) -> None:
    with lockfile.open("rb") as stream:
        packages = tomllib.load(stream)["package"]
    registry = "registry+https://github.com/rust-lang/crates.io-index"
    # Cargo applies paths by name across all versions and sources.
    counts = Counter(pkg["name"] for pkg in packages)
    locked = {
        f"{pkg['name']}-{pkg['version']}"
        for pkg in packages
        if pkg.get("source") == registry and counts[pkg["name"]] == 1
    }
    paths = [
        str(path)
        for path in sorted(Path("/app/patched-crates").glob("*"))
        if path.name in locked
    ]
    if paths:
        # Maturin omits --config from the Cargo metadata call for the
        # SBOM. Both metadata and compilation read the build config.
        cargo_dir = build_dir / ".cargo"
        cargo_dir.mkdir()
        (cargo_dir / "config.toml").write_text(
            tomlkit.dumps({"paths": paths}), encoding="utf-8"
        )


@dataclass(frozen=True)
class _CargoPackage:
    version: str
    readme: Path
    lockfile: Path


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

    def _environment(self) -> dict[str, str]:
        env = os.environ | self.tool.tool.env
        # rustup reads the checkout's rust-toolchain.toml even for cargo
        # metadata. Default to the image's pin so discovery and compilation
        # both start with a provisioned compiler.
        if self.plan.rust_toolchain:
            env.setdefault("RUSTUP_TOOLCHAIN", self.plan.rust_toolchain)
        return env

    def build(self, src_dir: Path, build_dir: Path) -> None:
        lockfile = self._prepare(src_dir, build_dir)

        command = [self.plan.maturin_bin, "build", "--release", "--zig"]
        if self.tool.tool.no_default_features:
            command.append("--no-default-features")
        if self.tool.tool.features:
            command.extend(["--features", ",".join(self.tool.tool.features)])
        command.extend(["--out", self.plan.output_dir])

        # Select backports by the versions in Cargo.lock. Enforce that same
        # lockfile so Cargo can't resolve a different version during the build.
        if lockfile.is_file():
            command.append("--locked")
            _configure_backports(lockfile, build_dir)

        checkout = src_dir.resolve()
        env = self._environment()
        # file!() in a source generated under OUT_DIR can embed the absolute
        # target path. Maturin runs in build_dir, so relative targets start there.
        # rustc uses the last matching prefix, so checkout paths keep /src.
        remaps = tomlkit.array()
        if target_dir := env.get("CARGO_TARGET_DIR"):
            target_path = build_dir / target_dir
            remaps.append(f"--remap-path-prefix={target_path}=/target")
        else:
            target_path = lockfile.parent / "target"
        remaps.append(f"--remap-path-prefix={checkout}=/src")

        # Cargo combines cfg(all()) flags with the target triple's flags.
        # Both take precedence over build.rustflags.
        # TODO(#142): Use trim-paths once we upgrade to Rust 1.101.
        # Stabilization: https://github.com/rust-lang/cargo/pull/17488
        command.extend(
            ["--config", f"target.'cfg(all())'.rustflags={remaps.as_string()}"]
        )

        if self.plan.dry_run and self.tool.tool.env:
            logger.info("[dry-run] environment overrides: %r", self.tool.tool.env)

        for target in self.plan.targets:
            target_env = env.copy()
            windows = target.endswith("-windows-msvc")

            # Native dependencies compile outside rustc. Remap __FILE__ and
            # debug filenames in Clang for checked-in and generated sources.
            maps = [
                f"-ffile-prefix-map={checkout}=/src",
                f"-ffile-prefix-map={target_path}=/target",
            ]
            overrides = target_env.get("CCC_OVERRIDE_OPTIONS", "#")
            if windows:
                cl_flags = target_env.get("CL_FLAGS", "")
                native = subprocess.list2cmdline([f"/clang:{flag}" for flag in maps])
                # The compiler command line itself contains the physical paths
                # on the left of each prefix map. Omit it from CodeView.
                target_env["CL_FLAGS"] = (
                    f"{cl_flags} {native} /clang:-gno-codeview-command-line"
                )
                # CodeView's S_OBJNAME also records the absolute output object
                # path. Pass an empty name to both clang and clang-cl. Each ^
                # prepends one argument, so -Xclang precedes -object-file-name=.
                # Switch to CC_REPRODUCIBLE_CODEVIEW=1 once the affected tools
                # lock a version of cc with both changes:
                # https://github.com/rust-lang/cc-rs/pull/2136 adds the env var.
                # https://github.com/rust-lang/cc-rs/pull/2137 supports plain
                # clang targeting Windows, which ring uses on ARM64.
                overrides += " ^-object-file-name= ^-Xclang"
            else:
                # Clang splits CCC_OVERRIDE_OPTIONS on spaces.
                overrides += "".join(f" +{flag}" for flag in maps if " " not in flag)
            target_env["CCC_OVERRIDE_OPTIONS"] = overrides

            target_command = [*command, "--target", target]
            if windows:
                # Derive the PE timestamp from the binary's contents.
                target_command.extend(["--", "-C", "link-arg=/Brepro"])
            if self.plan.dry_run:
                logger.info(
                    "[dry-run] would have run: '%s' in '%s'",
                    shlex.join([str(arg) for arg in target_command]),
                    build_dir,
                )
            else:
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

    def _prepare(self, src_dir: Path, build_dir: Path) -> Path:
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

        manifest = src_dir / self.tool.tool.manifest
        package = self._manifest_metadata(src_dir, manifest)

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
            "tool": {"maturin": {"bindings": "bin", "manifest-path": str(manifest)}},
        }
        (build_dir / "pyproject.toml").write_text(
            tomlkit.dumps(pyproject), encoding="utf-8"
        )
        return package.lockfile

    def _manifest_metadata(self, src_dir: Path, manifest: Path) -> _CargoPackage:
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
            env=self._environment(),
            stdout=subprocess.PIPE,
            text=True,
        )
        metadata = json.loads(result.stdout)
        manifest = manifest.resolve()
        for package in metadata["packages"]:
            if Path(package["manifest_path"]).resolve() == manifest:
                readme = package.get("readme")
                if not isinstance(readme, str):
                    raise ValueError(f"package does not declare a README: {manifest}")
                readme_path = Path(readme)
                if not readme_path.is_absolute():
                    readme_path = manifest.parent / readme_path
                readme_path = readme_path.resolve()
                if not readme_path.is_relative_to(src_dir.resolve()):
                    raise ValueError(
                        f"package README is outside the source checkout: {readme_path}"
                    )
                if not readme_path.is_file():
                    raise ValueError(f"package README does not exist: {readme_path}")
                return _CargoPackage(
                    version=package["version"],
                    readme=readme_path,
                    lockfile=Path(metadata["workspace_root"]) / "Cargo.lock",
                )
        raise ValueError(f"no package found for manifest: {manifest}")
