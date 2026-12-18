"""Discover upstream updates and keep their observations in build.toml."""

import logging
import os
import re
import tempfile
import tomllib
from collections import defaultdict
from collections.abc import Collection, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import tomlkit
from astral_dev_toolchain_core import Tool, ToolSource
from packaging.version import Version
from tomlkit.items import AoT, Array
from tomlkit.toml_document import TOMLDocument

from ._git import Git, GitError

COOLDOWN = timedelta(days=7)
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")

logger = logging.getLogger(__name__)


def atomic_write(path: Path, content: str) -> None:
    """Replace a whole definition only after its new contents are written."""
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(path.stat().st_mode)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def tag_version(tag: str, prefix: str = "") -> Version | None:
    if not tag.startswith(prefix):
        return None
    value = tag[len(prefix) :].removeprefix("v")
    return Version(value) if _VERSION.fullmatch(value) else None


@dataclass(frozen=True)
class Definition:
    path: Path
    text: str
    tool: Tool

    @classmethod
    def parse(cls, path: Path, text: str) -> Definition:
        return cls(path, text, Tool.model_validate(tomllib.loads(text)))


def definitions(directory: Path, selected: Collection[str] = ()) -> list[Definition]:
    found: dict[str, Definition] = {}
    for path in sorted(directory.glob("*/build.toml")):
        if not path.resolve().is_relative_to(directory.resolve()):
            raise ValueError(f"tool definition outside {directory}: {path}")
        definition = Definition.parse(path, path.read_text(encoding="utf-8"))
        name = definition.tool.tool.name
        if name in found:
            raise ValueError(f"duplicate tool name: {name}")
        found[name] = definition
    if unknown := set(selected) - found.keys():
        raise ValueError(f"unknown tools: {', '.join(sorted(unknown))}")
    return [found[name] for name in sorted(set(selected) or found)]


def _write_sources(document: TOMLDocument, sources: tuple[ToolSource, ...]) -> None:
    tables = document["source"]
    if isinstance(tables, MutableMapping):
        # Convert a legacy definition when updating it, retaining the pin's comments.
        spec = document["tool"]
        assert isinstance(spec, MutableMapping)
        spec["repo"] = tables.pop("repo")
        pin = tomlkit.table()
        pin.update(tables)
        tables = tomlkit.aot()
        tables.append(pin)
        document["source"] = tables
        if isinstance(update := document.get("update"), MutableMapping):
            update.pop("observed", None)

    assert isinstance(tables, (AoT, Array))
    pin = tables[0]
    assert isinstance(pin, MutableMapping)
    first_seen_key = "first_seen" if "first_seen" in pin else "first-seen"
    source = sources[0]
    for key, value in (
        ("tag", source.tag),
        ("commit", source.commit),
        (first_seen_key, source.first_seen),
    ):
        if value is None:
            pin.pop(key, None)
        elif pin.get(key) != value:
            pin[key] = value

    del tables[1:]
    for source in sources[1:]:
        table = tomlkit.inline_table() if isinstance(tables, Array) else tomlkit.table()
        table.update(source.model_dump(by_alias=True, exclude_none=True))
        if isinstance(tables, AoT):
            table.add(tomlkit.nl())
        tables.append(table)


@dataclass(frozen=True)
class Proposal:
    old_version: Version
    version: Version
    tag: str
    commit: str
    first_seen: datetime

    @property
    def eligible_at(self) -> datetime:
        return self.first_seen + COOLDOWN


@dataclass
class Discovery:
    definition: Definition
    repo: str
    observed: dict[str, ToolSource]
    proposal: Proposal | None

    @property
    def name(self) -> str:
        return self.definition.tool.tool.name

    def render(self) -> str:
        """Apply a proposal and record observations."""
        base = self.definition
        document = tomlkit.parse(base.text)
        pin = base.tool.source
        prefix = base.tool.update.tag_prefix
        if (proposal := self.proposal) is not None:
            explicit = base.tool.tool.version
            if explicit is not None and Version(explicit) != proposal.old_version:
                raise ValueError(
                    f"{self.name}: explicit tool.version differs from the pinned tag; update manually"
                )
            spec = document["tool"]
            assert isinstance(spec, MutableMapping)
            if explicit is not None:
                spec["version"] = str(proposal.version)
            spec.pop("rebuild", None)
            pin = ToolSource(
                tag=proposal.tag, commit=proposal.commit, first_seen=proposal.first_seen
            )
            floor = proposal.version
        else:
            first_seen = (
                observed_pin.first_seen
                if (observed_pin := self.observed.get(pin.tag)) is not None
                else None
            )
            pin = pin.model_copy(update={"first_seen": first_seen})
            floor = tag_version(pin.tag, prefix)

        sources = (
            pin,
            *(
                observation
                for tag, observation in sorted(self.observed.items())
                if tag != pin.tag
                and (
                    floor is None
                    or (version := tag_version(tag, prefix)) is not None
                    and version >= floor
                )
            ),
        )
        if sources != base.tool.sources:
            _write_sources(document, sources)
        rendered = tomlkit.dumps(document)
        Tool.model_validate(tomllib.loads(rendered))
        return rendered


@dataclass
class Scan:
    discoveries: list[Discovery] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _check_pin(tool: Tool, tags: Mapping[str, str]) -> None:
    commit = tags.get(tool.source.tag)
    if commit is None:
        raise ValueError(
            f"{tool.tool.name}: pinned tag {tool.source.tag} is missing; review manually"
        )
    if commit != tool.source.commit:
        raise ValueError(
            f"{tool.tool.name}: pinned tag {tool.source.tag} moved from "
            f"{tool.source.commit} to {commit}; review manually"
        )


def _version_floor(tool: Tool) -> tuple[str, Version]:
    prefix = tool.update.tag_prefix
    current = tag_version(tool.source.tag, prefix)
    if current is None:
        raise ValueError(f"{tool.tool.name}: pinned tag is not a stable version")
    return prefix, current


def _observe_tags(
    tool: Tool,
    repo: str,
    tags: Mapping[str, str],
    prior: Tool,
    observed_at: datetime,
) -> dict[str, ToolSource]:
    prefix, current = _version_floor(tool)
    old = (
        {
            source.tag: source
            for source in prior.sources
            if source.first_seen is not None
        }
        if prior.update.tag_prefix == prefix and prior.tool.repo == repo
        else {}
    )
    observed = {}
    for tag, commit in tags.items():
        version = tag_version(tag, prefix)
        if version is None or version < current:
            continue
        observation = old.get(tag)
        if version == current and observation is None:
            continue
        if (
            observation is not None
            and observation.first_seen is not None
            and observation.first_seen > observed_at
        ):
            raise ValueError(f"{repo}/{tag}: first-seen timestamp is in the future")
        if observation is None or observation.commit != commit:
            observation = ToolSource(tag=tag, commit=commit, first_seen=observed_at)
        observed[tag] = observation
    return observed


def _select_proposal(
    tool: Tool, observed: Mapping[str, ToolSource], observed_at: datetime
) -> tuple[Proposal | None, list[str]]:
    prefix, current = _version_floor(tool)
    candidates, messages = [], []
    for tag, observation in observed.items():
        version = tag_version(tag, prefix)
        assert version is not None
        if version == current:
            continue
        assert observation.first_seen is not None
        candidate = Proposal(
            current, version, tag, observation.commit, observation.first_seen
        )
        if candidate.eligible_at > observed_at:
            messages.append(
                f"{tool.tool.name}: {tag} cooling down until {candidate.eligible_at.isoformat()}"
            )
        else:
            candidates.append(candidate)
    if not candidates:
        messages.append(f"{tool.tool.name}: no eligible update")
        return None, messages
    proposal = max(candidates, key=lambda candidate: (candidate.version, candidate.tag))
    if len({c.commit for c in candidates if c.version == proposal.version}) != 1:
        raise ValueError(f"{tool.tool.name}: ambiguous tags for {proposal.version}")
    return proposal, messages


def _scan_tool(
    definition: Definition,
    repo: str,
    tags: Mapping[str, str],
    prior: Tool,
    observed_at: datetime,
) -> tuple[Discovery, list[str]]:
    tool = definition.tool
    _check_pin(tool, tags)
    observed = _observe_tags(tool, repo, tags, prior, observed_at)
    proposal, messages = _select_proposal(tool, observed, observed_at)
    discovery = Discovery(definition, repo, observed, proposal)
    discovery.render()
    return discovery, messages


def _scan_repository(
    repo: str,
    tools: list[Definition],
    git: Git,
    now: datetime | None,
    previous: Mapping[str, Tool],
) -> Scan:
    minimums = [_version_floor(definition.tool) for definition in tools]

    def relevant(tag: str) -> bool:
        return any(
            (version := tag_version(tag, prefix)) is not None and version >= current
            for prefix, current in minimums
        )

    prefix = os.path.commonprefix([prefix for prefix, _ in minimums])
    tags = git.tags(repo, prefix, include=relevant)
    logger.debug("%s: fetched %d relevant tags", repo, len(tags))
    observed_at = now or datetime.now(UTC)
    # Keep results local until every tool succeeds: incomplete scans must not
    # discard observations of missing tags or update only part of a repository.
    result = Scan()
    for definition in tools:
        prior = previous.get(definition.tool.tool.name, definition.tool)
        discovery, messages = _scan_tool(definition, repo, tags, prior, observed_at)
        result.discoveries.append(discovery)
        result.messages.extend(messages)
    return result


def scan(
    selected: list[Definition],
    git: Git,
    now: datetime | None = None,
    *,
    previous: Mapping[str, Tool] | None = None,
) -> Scan:
    result = Scan()
    groups: dict[str, list[Definition]] = defaultdict(list)
    for definition in selected:
        tool = definition.tool
        if not tool.update.enabled:
            result.messages.append(f"{tool.tool.name}: automatic updates disabled")
            continue
        groups[tool.tool.repo].append(definition)

    for index, (repo, tools) in enumerate(groups.items(), 1):
        logger.info("[%d/%d] checking upstream tags for %s", index, len(groups), repo)
        try:
            scanned = _scan_repository(repo, tools, git, now, previous or {})
            result.discoveries.extend(scanned.discoveries)
            result.messages.extend(scanned.messages)
        except (GitError, ValueError) as error:
            logger.warning("%s: discovery failed: %s", repo, error)
            result.errors.append(f"{repo}: {error}")
    return result


def recheck(discovery: Discovery, git: Git, now: datetime | None = None) -> None:
    """Recheck a proposal, recording moved or deleted candidates in its manifest."""
    proposal = discovery.proposal
    if proposal is None:
        return
    tool = discovery.definition.tool
    tags = git.resolve_tags(discovery.repo, (tool.source.tag, proposal.tag))
    _check_pin(tool, tags)
    commit = tags.get(proposal.tag)
    if commit is None:
        discovery.observed.pop(proposal.tag, None)
        discovery.proposal = None
        raise ValueError(f"{discovery.name}: candidate tag {proposal.tag} is missing")
    if commit != proposal.commit:
        discovery.observed[proposal.tag] = ToolSource(
            tag=proposal.tag, commit=commit, first_seen=now or datetime.now(UTC)
        )
        discovery.proposal = None
        raise ValueError(f"{discovery.name}: candidate tag moved; cooldown restarted")


def update_local(
    directory: Path,
    selected: Collection[str] = (),
    *,
    dry_run: bool = False,
    git: Git | None = None,
    now: datetime | None = None,
) -> Scan:
    git = git or Git()
    result = scan(definitions(directory, selected), git, now)
    for discovery in result.discoveries:
        try:
            try:
                recheck(discovery, git, now)
            except (GitError, ValueError) as error:
                # A changed/deleted candidate still needs its observation saved;
                # other failures must not apply the unverified proposal.
                discovery.proposal = None
                result.errors.append(str(error))
            content = discovery.render()
            if content != discovery.definition.text:
                if not dry_run:
                    if (
                        discovery.definition.path.read_text(encoding="utf-8")
                        != discovery.definition.text
                    ):
                        raise ValueError(
                            f"{discovery.name}: definition changed during update"
                        )
                    atomic_write(discovery.definition.path, content)
                action = "would update" if dry_run else "updated"
                proposal = discovery.proposal
                detail = (
                    f"{proposal.old_version} -> {proposal.version} ({proposal.commit})"
                    if proposal
                    else "observations in build.toml"
                )
                result.messages.append(f"{discovery.name}: {action} {detail}")
        except (ValueError, OSError) as error:
            result.errors.append(str(error))
    return result
