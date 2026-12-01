"""Keep build directories out of COFF archive member names copied into PDBs."""

import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def _expand(args: list[str]) -> list[str]:
    expanded = []
    for arg in args:
        if arg.startswith("@"):
            raw = Path(arg[1:]).read_bytes()
            encoding = "utf-16" if raw.startswith(b"\xff\xfe") else "utf-8-sig"
            expanded.extend(shlex.split(raw.decode(encoding)))
        else:
            expanded.append(arg)
    return expanded


def main() -> int:
    archiver = "/usr/bin/llvm-lib"
    original = sys.argv[1:]
    args = _expand(original)
    # A thin archive needs persistent references to its original inputs.
    if any(arg.lower() in ("/llvmlibthin", "-llvmlibthin") for arg in args):
        return subprocess.call([archiver, *original])
    objects = {
        arg: Path(arg).absolute()
        for arg in args
        if arg.lower().endswith((".o", ".obj")) and Path(arg).is_file()
    }
    if not objects or not any(
        arg.lower().startswith(("/out:", "-out:")) for arg in args
    ):
        return subprocess.call([archiver, *original])

    # llvm-lib stores the input spelling as the member name. A single working
    # directory lets us pass basenames even when a library mixes generated
    # and prebuilt objects from different directories.
    with TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for i, arg in enumerate(args):
            if arg in objects:
                source = objects[arg]
                alias = cwd / source.name
                # Disambiguate equal basenames by input order, which is stable
                # when the build directories move.
                while alias.is_symlink() and alias.readlink() != source:
                    alias = alias.with_name(f"{i}-{alias.name}")
                if not alias.is_symlink():
                    alias.symlink_to(source)
                args[i] = alias.name
            elif arg.lower().startswith(
                ("/out:", "-out:", "/libpath:", "-libpath:", "/def:", "-def:")
            ):
                option, path = arg.split(":", 1)
                args[i] = f"{option}:{Path(path).absolute()}"
            elif Path(arg).is_file():
                args[i] = str(Path(arg).absolute())
        response = cwd / "args.rsp"
        response.write_text(subprocess.list2cmdline(args))
        return subprocess.call([archiver, f"@{response}"], cwd=cwd)
