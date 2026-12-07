"""Build dependency-free Rust and Go examples with the toolchain."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import tomlkit
from astral_dev_toolchain._cli import _build_zygote, _run_zygote

_GO_SOURCE = """\
package main

import "fmt"

func main() {
\tfmt.Println("Hello, world!")
}
"""


def git(directory: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=directory, text=True).strip()


def build_tool(directory: Path, backend: str, image: str, output: Path) -> None:
    (directory / "README.md").write_text(f"# {directory.name}\n")
    git(directory, "init", "-b", "hello")
    git(directory, "add", ".")
    git(
        directory,
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.com",
        "commit",
        "-m",
        "hello",
    )

    commit = git(directory, "rev-parse", "HEAD")
    definition = {
        "version": 1,
        "tool": {
            "backend": backend,
            "name": directory.name,
            "version": "0.1.0",
            "repo": str(directory),
        },
        "source": [{"tag": "hello", "commit": commit}],
    }
    with TemporaryDirectory() as tempdir:
        toolchain = Path(tempdir)
        tool = toolchain / commit
        tool.mkdir()
        (tool / "build.toml").write_text(tomlkit.dumps(definition))
        git(directory, "checkout-index", "--all", f"--prefix={tool / 'src'}/")
        _run_zygote("docker", image, toolchain, output)


def main() -> None:
    output = Path("toolchain-dist").resolve()
    output.mkdir(exist_ok=True)
    image = _build_zygote("docker")
    with TemporaryDirectory() as examples:
        rust = Path(examples) / "hello-rust"
        subprocess.run(["cargo", "new", "--bin", "--vcs", "none", rust], check=True)
        build_tool(rust, "rust", image, output)

        go = Path(examples) / "hello-go"
        go.mkdir()
        (go / "go.mod").write_text("module example.com/hello-go\n")
        (go / "main.go").write_text(_GO_SOURCE)
        build_tool(go, "go", image, output)


if __name__ == "__main__":
    main()
