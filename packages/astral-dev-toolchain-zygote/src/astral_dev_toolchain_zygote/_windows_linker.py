"""Give rust-lld stable input paths for the PDB when cross-linking with Cargo."""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _arguments(args: list[str]) -> list[str]:
    # For long commands rustc writes one quoted argument per line to a UTF-16
    # response file, escaping embedded quotes. Leave user response files to LLD.
    if len(args) == 1 and args[0].startswith("@"):
        response = Path(args[0][1:])
        if response.name == "linker-arguments":
            return [
                line[1:-1].replace(r"\"", '"')
                for line in response.read_text(encoding="utf-16").splitlines()
            ]
    return args


def _path_argument(arg: str) -> tuple[str, Path]:
    option, sep, value = arg.partition(":")
    if sep and option.lower() in {
        "/out",
        "/libpath",
        "/natvis",
        "/manifestinput",
        "/wholearchive",
        "/pdb",
        "/implib",
        "/def",
        "/defaultlib",
    }:
        return option + sep, Path(value)
    return "", Path(arg)


def _map_paths(args: list[str], output_dir: Path, directory: Path) -> list[str]:
    # LLD records object paths and options such as /MANIFESTINPUT in the PDB.
    # Those paths affect the PDB identifier embedded in the executable.
    # /PDBSOURCEPATH supplies a base for relative paths, so give LLD relative
    # aliases that still resolve to the real files during the link.
    checkout = Path(os.environ["ASTRAL_LINK_CHECKOUT"])
    target = Path(os.environ.get("CARGO_TARGET_DIR", checkout / "target"))
    roots = {target: "target", checkout: "checkout"}
    inputs = [_path_argument(arg) for arg in args]

    # A target-relative path still contains rustc<random>/ for staged .rlib
    # and .natvis files. Give their shared directory its own alias.
    # https://github.com/rust-lang/rust/issues/112587 describes the same leak
    # for symbols.o, which https://github.com/rust-lang/rust/pull/165971 fixes.
    for _, path in inputs:
        if path.is_relative_to(output_dir):
            parts = path.relative_to(output_dir).parts
            if len(parts) > 1 and parts[0].startswith("rustc"):
                roots[output_dir / parts[0]] = "staged"
                break

    for root, name in roots.items():
        (directory / name).symlink_to(root, target_is_directory=True)

    # Match the staging directory before its enclosing target or checkout.
    ordered = sorted(roots, key=lambda root: len(root.parts), reverse=True)
    mapped = []
    for arg, (option, path) in zip(args, inputs, strict=True):
        for root in ordered:
            if path.is_relative_to(root):
                arg = option + str(directory / roots[root] / path.relative_to(root))
                break
        mapped.append(arg)
    return mapped


def main() -> int:
    flavor = ["-flavor", "link"]
    args = sys.argv[1:]
    if args[:2] == flavor:
        args = args[2:]
    args = _arguments(args)
    command = ["rust-lld", *flavor]
    output = next(
        (Path(arg[5:]) for arg in args if arg.lower().startswith("/out:")), None
    )
    if output is None:
        return subprocess.call([*command, *args])

    # Keep aliases in the linker's cwd so relative build-script arguments
    # resolve. Key them by output basename so parallel links have separate
    # directories and moving the checkout preserves the names in the PDB.
    key = hashlib.sha256(os.fsencode(output.name)).hexdigest()[:16]
    directory = Path(f".astral-link-{key}")
    directory.mkdir()
    try:
        mapped = _map_paths(args, output.absolute().parent, directory)
        # LLD resolves relative paths in the PDB against this logical root.
        # Use a response file since aliasing can increase the command length.
        response = directory / "arguments.rsp"
        response.write_text(subprocess.list2cmdline(mapped), encoding="utf-16")
        return subprocess.call([*command, "/PDBSOURCEPATH:/src", f"@{response}"])
    finally:
        shutil.rmtree(directory)
