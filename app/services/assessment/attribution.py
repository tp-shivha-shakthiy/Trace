"""Whose work a stored commit is, and where it counts.

Which commits and changed files can be evidence at all, which pull request a
commit belongs to, and which repository a commit shared by forks counts in.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

from app.services.assessment.records import (
    CommitRec,
    FileRec,
    PullRec,
    RepoRec,
)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def commit_exclusion(
    commit: CommitRec, developer_github_id: int | None
) -> tuple[str, str] | None:
    """(reason, detail) when a commit cannot be implementation evidence.

    Merge commits are found from the stored parent SHAs only, never from
    the message. Parent metadata that is missing, empty or malformed cannot
    tell a root commit from an incomplete record, so it is excluded and
    reported rather than treated as a normal commit.
    """
    parents = commit.parent_shas
    if parents is None:
        return "parent_metadata_missing", "No parent SHAs are recorded."
    if any(not isinstance(p, str) or not _SHA_RE.match(p) for p in parents):
        return "parent_metadata_malformed", "A recorded parent SHA is not valid."
    if len(set(parents)) != len(parents):
        return "parent_metadata_malformed", "A parent SHA is recorded twice."
    if len(parents) == 0:
        return (
            "parent_metadata_uncertain",
            "No parent SHAs are recorded: a root commit or incomplete "
            "metadata; TRACE cannot tell which.",
        )
    if len(parents) >= 2:
        return "merge_commit", f"Merge commit ({len(parents)} parents)."
    if developer_github_id is None:
        return "author_unverified", "Your GitHub account id is unknown."
    if commit.author_github_id is None:
        return (
            "author_unverified",
            "GitHub did not link this commit's author to an account.",
        )
    if commit.author_github_id != developer_github_id:
        return "author_mismatch", "The commit's author is another GitHub account."
    return None


def file_exclusion(f: FileRec) -> str | None:
    """Why a changed file of a counted commit is not implementation work."""
    if f.is_binary is True:
        return "binary_file"
    if f.status == "removed":
        return "removed_file"
    if f.status in ("renamed", "copied"):
        if not ((f.additions or 0) + (f.deletions or 0)):
            return "rename_only"
        return None
    if f.status in ("added", "modified", "changed"):
        return None
    return "unsupported_change_status"


# GitHub records a merge commit within a second of ``merged_at``. The same
# head can be merged again later, elsewhere: that merge is not the pull
# request's and has another base.
MERGE_TIME_TOLERANCE = timedelta(seconds=60)


class CommitGraph:
    """Ancestry of one repository's stored commits, from their parent SHAs.

    Only the developer's own commits are stored, so history has holes where
    other people's commits are. Ancestor sets are bit masks, built in one
    pass, so asking about many pull requests stays cheap.

    Known limits: commit dates are trusted, so a commit dated later than work
    built on it can pass for new behind a hole; and a second merge of the same
    head within the tolerance goes unnoticed when neither the pull request's
    own merge nor the other pull request is stored.
    """

    def __init__(self, commits: Iterable[CommitRec]) -> None:
        self._commits = {c.sha: c for c in commits}
        self._bit = {sha: 1 << i for i, sha in enumerate(sorted(self._commits))}
        self._ancestors: dict[str, int] = {}
        # Date of the newest ancestor with a parent that is not stored: what
        # lies beyond that parent is unknown, but it is not newer than this.
        self._hole: dict[str, datetime | None] = {}
        for sha in sorted(self._commits):
            self._visit(sha)
        self._merges: dict[str, list[CommitRec]] = defaultdict(list)
        for c in self._commits.values():
            for parent in (c.parent_shas or ())[1:]:
                self._merges[parent].append(c)

    def _visit(self, start: str) -> None:
        stack = [start]
        entered: set[str] = set()
        while stack:
            sha = stack[-1]
            if sha in self._ancestors:
                stack.pop()
                continue
            c = self._commits[sha]
            parents = c.parent_shas or ()
            if sha not in entered:
                entered.add(sha)
                waiting = [
                    p
                    for p in parents
                    if p in self._commits
                    and p not in self._ancestors
                    and p not in entered
                ]
                if waiting:
                    stack.extend(waiting)
                    continue
            mask = self._bit[sha]
            # No recorded parents: a root commit or incomplete metadata.
            hole = None if parents else c.committed_at
            for p in parents:
                if p in self._ancestors:
                    mask |= self._ancestors[p]
                    older = self._hole[p]
                else:
                    older = c.committed_at
                if older is not None and (hole is None or older > hole):
                    hole = older
            self._ancestors[sha] = mask
            self._hole[sha] = hole
            stack.pop()

    def pull_commits(self, pulls: Iterable[PullRec]) -> dict[int, set[str]]:
        """Stored commits each merged pull request brought in, by its number.

        ``pulls`` must be all of the repository's stored pull requests, other
        people's too: a merge counts as a pull request's own only when it is
        the one merge that fits it and it fits no other pull request. The
        nearest in time is not enough: one head can be merged into two
        branches seconds apart, and a merge someone else made is not stored.
        Pull requests without such a merge are left out.
        """
        fitting = {p.number: self._fitting_merges(p) for p in pulls}
        claims: dict[str, int] = defaultdict(int)
        for merges in fitting.values():
            for merge_sha in {sha for sha, _head in merges}:
                claims[merge_sha] += 1
        return {
            number: self._brought_in(*merges[0])
            for number, merges in fitting.items()
            if len(merges) == 1 and claims[merges[0][0]] == 1
        }

    def _fitting_merges(self, pull: PullRec) -> list[tuple[str, str]]:
        """(merge, head) of every stored merge that could be the pull request's.

        Squash and rebase merges have none, and neither does rewritten history.
        """
        if pull.merged_at is None:
            return []
        return [
            (m.sha, head)
            for head in dict.fromkeys(pull.head_shas)
            for m in self._merges.get(head, ())
            if abs(m.committed_at - pull.merged_at) <= MERGE_TIME_TOLERANCE
        ]

    def _brought_in(self, merge_sha: str, head: str) -> set[str]:
        """The head's stored ancestors that were not in the merge's base.

        A commit old enough to lie behind a hole in the base's history is left
        out: it may have been in the base already.
        """
        base = (self._commits[merge_sha].parent_shas or ("",))[0]
        if head not in self._commits or base not in self._commits:
            return set()
        brought_in = self._ancestors[head] & ~self._ancestors[base]
        hole = self._hole[base]
        return {
            sha
            for sha, bit in self._bit.items()
            if brought_in & bit
            and (hole is None or self._commits[sha].committed_at > hole)
        }


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


class SharedCommits:
    """Commits found in several repositories (forks, mirrors), by SHA."""

    def __init__(
        self,
        commits: Iterable[CommitRec],
        repos: dict[int, RepoRec],
        repo_name: Callable[[int], str],
    ) -> None:
        self.repositories: dict[str, set[int]] = defaultdict(set)
        for c in commits:
            self.repositories[c.sha].add(c.repository_id)
        # A commit is counted in displayed metrics and ownership once, in its
        # canonical repository: a non-fork before a fork, then by name.
        # Evidence records stay per repository, so their provenance is kept.
        self._canonical = {
            sha: min(
                ids,
                key=lambda r: (
                    bool(repos[r].is_fork) if r in repos else True,
                    repo_name(r),
                    r,
                ),
            )
            for sha, ids in self.repositories.items()
        }

    def counts_in(self, sha: str, repository_id: int) -> bool:
        return self._canonical.get(sha) == repository_id

    def independent(self, commits_by_repo: dict[int, set[str]]) -> int:
        """How many of the repositories are independent of each other.

        Repositories sharing one of the given commits are one repository.
        """
        uf = _UnionFind()
        for repository_id, shas in commits_by_repo.items():
            uf.find(repository_id)
            for sha in shas:
                for other in self.repositories[sha]:
                    if other in commits_by_repo:
                        uf.union(repository_id, other)
        return len({uf.find(r) for r in commits_by_repo})


def pulls_by_commit(
    commits: Iterable[CommitRec], pulls: Iterable[PullRec]
) -> dict[tuple[int, str], list[PullRec]]:
    """The developer's pull requests by the (repository, SHA) they contain.

    A pull request contains a head it was seen at and the commits its merge
    brought in. Other people's never link, but they count when deciding whose
    merge it is.
    """
    commits_by_repo: dict[int, list[CommitRec]] = defaultdict(list)
    for c in commits:
        commits_by_repo[c.repository_id].append(c)
    pulls_by_repo: dict[int, list[PullRec]] = defaultdict(list)
    for p in pulls:
        pulls_by_repo[p.repository_id].append(p)
    result: dict[tuple[int, str], list[PullRec]] = defaultdict(list)
    for rid, repo_pulls in pulls_by_repo.items():
        if not any(p.developer_authored for p in repo_pulls):
            continue
        brought_in = CommitGraph(commits_by_repo[rid]).pull_commits(repo_pulls)
        for p in repo_pulls:
            if p.developer_authored:
                for sha in {*p.head_shas, *brought_in.get(p.number, ())}:
                    result[(rid, sha)].append(p)
    return result
