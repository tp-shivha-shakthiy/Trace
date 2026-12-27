"""The manifest a file belongs to, and the technologies a manifest declares.

The technology catalogue itself belongs to each domain.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from app.services.assessment.records import ManifestRec

NEUTRAL = "neutral"  # schema/spec files that belong to no one language

# Manifest type -> the language family whose dependencies it declares.
# Constraints files only pin versions and are not declarations; container,
# CI and infrastructure manifests do not define a code project's scope.
MANIFEST_FAMILY = {
    "requirements": "python",
    "pyproject": "python",
    "pipfile": "python",
    "conda": "python",
    "npm": "node",
    "gomod": "go",
    "maven": "jvm",
    "gradle": "jvm",
    "gemfile": "ruby",
    "composer": "php",
    "cargo": "rust",
}


def _dir_of(path: str) -> tuple[str, ...]:
    return tuple(path.split("/")[:-1])


@dataclass(frozen=True)
class Scope:
    repository_id: int
    directory: tuple[str, ...]
    manifest_ids: tuple[int, ...]


class ScopeResolver:
    """Nearest-manifest scope of a file (monorepos with nested projects).

    A source file belongs to the *nearest* package manifest of its own
    language family: the deepest directory, among the directories holding a
    current manifest of that family in the same repository, that contains
    the file. All manifests of that family in that one directory form the
    scope (e.g. ``requirements.txt`` + ``pyproject.toml``). Manifests in
    shallower directories are not inherited. Language-neutral files (SQL,
    Prisma, OpenAPI, protobuf, GraphQL) take the nearest package manifests
    of any family; at equal depth all of them. A file with no such manifest
    has no scope, so no dependency can support it.
    """

    def __init__(self, manifests: Iterable[ManifestRec]) -> None:
        self._by_repo: dict[int, list[tuple[tuple[str, ...], str, int]]] = defaultdict(
            list
        )
        for m in manifests:
            family = MANIFEST_FAMILY.get(m.manifest_type)
            if family is None:
                continue
            self._by_repo[m.repository_id].append((_dir_of(m.path), family, m.id))

    def resolve(self, repository_id: int, path: str, family: str) -> Scope | None:
        directory = _dir_of(path)
        best: tuple[str, ...] | None = None
        chosen: list[int] = []
        for mdir, mfamily, mid in self._by_repo.get(repository_id, ()):
            if family != NEUTRAL and mfamily != family:
                continue
            if directory[: len(mdir)] != mdir:
                continue
            if best is None or len(mdir) > len(best):
                best, chosen = mdir, [mid]
            elif len(mdir) == len(best):
                chosen.append(mid)
        if best is None:
            return None
        return Scope(repository_id, best, tuple(sorted(chosen)))


@dataclass(frozen=True)
class Technology:
    key: str
    label: str
    kind: str
    ecosystems: frozenset[str]
    names: frozenset[str]
    prefixes: tuple[str, ...] = ()
    # Path conventions specific to this technology; a technology without
    # one can never reach corroborated_usage.
    usage: re.Pattern[str] | None = None
    usage_explanation: str | None = None


class TechnologyIndex:
    """Constant-time lookup over a fixed catalogue.

    Built once from the catalogue and never written again: it holds no
    dependency names from users' records and no results, so there is nothing to
    invalidate. A changed catalogue is new code, which is a new process.
    """

    def __init__(self, technologies: Iterable[Technology]) -> None:
        # (ecosystem, name or prefix) -> (catalogue position, technology). The
        # first technology in the catalogue wins, as in a scan of it.
        self._names: dict[tuple[str, str], tuple[int, Technology]] = {}
        self._prefixes: dict[tuple[str, str], tuple[int, Technology]] = {}
        for position, tech in enumerate(technologies):
            for ecosystem in tech.ecosystems:
                for name in tech.names:
                    self._names.setdefault((ecosystem, name), (position, tech))
                for prefix in tech.prefixes:
                    self._prefixes.setdefault((ecosystem, prefix), (position, tech))

    def match(self, ecosystem: str, name: str) -> Technology | None:
        lowered = name.lower()
        best = self._names.get((ecosystem, lowered))
        # A prefix matches the whole name or a leading part that ends at "/".
        end = len(lowered)
        while end != -1:
            found = self._prefixes.get((ecosystem, lowered[:end]))
            if found is not None and (best is None or found[0] < best[0]):
                best = found
            end = lowered.rfind("/", 0, end)
        return best[1] if best is not None else None
