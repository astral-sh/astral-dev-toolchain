import logging
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from pathlib import Path

from ._tool import Tool

logger = logging.getLogger(__name__)


@dataclass(kw_only=True, frozen=True)
class Toolchain:
    tools: list[Tool]

    @staticmethod
    def definition_paths(toolchain_dir: Path) -> Iterator[Path]:
        root = toolchain_dir.resolve()
        for tool_dir in toolchain_dir.iterdir():
            if not tool_dir.is_dir():
                logger.warning("non-directory in toolchain dir: %s", tool_dir)
                continue

            path = tool_dir / "build.toml"
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(root) or not resolved.is_file():
                raise ValueError(f"expected a file inside {root}: {path}")
            yield resolved

    @classmethod
    def load(
        cls, toolchain_dir: Path, selected_tools: Collection[str] = ()
    ) -> Toolchain:
        tools = []
        selected = set(selected_tools)
        for path in cls.definition_paths(toolchain_dir):
            tool = Tool.load(path)
            if not selected or tool.tool.name in selected:
                tools.append(tool)

        tools.sort(key=lambda tool: tool.tool.name)
        return cls(tools=tools)
