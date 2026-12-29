"""Turns stored records into an evidence assessment of one engineering domain.

``assess_domain`` runs the steps every domain needs, in a fixed order: exclude,
collect authored files, credit, link pull requests, corroborate technologies,
report unclassified files, count ownership. A ``Domain`` supplies the rest: what
its files and technologies are, which files count, how well they support a
signal, and the words for it.

Steps add to one evidence dictionary, so their order matters.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from app.services.assessment.attribution import (
    SharedCommits,
    commit_exclusion,
    file_exclusion,
    pulls_by_commit,
)
from app.services.assessment.records import (
    CommitRec,
    DepRec,
    FileRec,
    Inputs,
    ManifestRec,
    PullRec,
    ReviewRec,
    _md5,
    commit_evidence_id,
    dependency_evidence_id,
    file_evidence_id,
    pull_evidence_id,
    review_evidence_id,
)
from app.services.assessment.scope import (
    MANIFEST_FAMILY,
    NEUTRAL,
    Scope,
    ScopeResolver,
    Technology,
)

# Response caps (totals are always reported).
EVIDENCE_CAP = 50
EXCLUDED_CAP = 100
# Every exclusion reason is listed, with up to this many of its records.
EXCLUDED_MIN_PER_REASON = 5
UNCLASSIFIED_CAP = 100

LEVEL_OBSERVED = "observed_dependency"
LEVEL_AUTHORED_MANIFEST = "authored_manifest_change"
LEVEL_CORROBORATED = "corroborated_usage"
_LEVEL_ORDER = {LEVEL_OBSERVED: 0, LEVEL_AUTHORED_MANIFEST: 1, LEVEL_CORROBORATED: 2}

RELATION_AUTHORED = "authored"
RELATION_REVIEWED = "reviewed"
RELATION_OBSERVED = "observed"

# Review states that are a review the developer submitted.
REVIEW_STATES_COUNTED = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})

MANIFEST_CHANGE_RULE = "manifest:authored_change"
MANIFEST_CHANGE_EXPLANATION = (
    "You authored a change to this dependency manifest. Patches are not "
    "stored, so which lines or dependencies you changed is unknown."
)


# --------------------------------------------------- what a domain supplies


@dataclass(frozen=True)
class PathClass:
    family: str | None  # language family, NEUTRAL, or None (not this domain's)
    categories: frozenset[str]
    rules: tuple[str, ...]  # rule ids, in a fixed order
    excluded_reason: str | None = None
    # Categories matched only by generic conventions (need a dependency).
    generic_categories: frozenset[str] = frozenset()


class Candidate(NamedTuple):
    """An authored file whose path matches one of the domain's categories."""

    file: FileRec
    commit: CommitRec
    path_class: PathClass
    scope: Scope | None


class Entry(NamedTuple):
    """A file credited to a category; ``supported`` by a matching dependency."""

    category: str
    file: FileRec
    commit: CommitRec
    supported: bool


class Gated(NamedTuple):
    """A file the domain matched but does not credit, reported as excluded."""

    category: str
    file: FileRec
    commit: CommitRec
    reason: str
    detail: str


class CategoryWork(NamedTuple):
    """A category's credited files, for the domain to rate and describe."""

    category: str
    entries: list[Entry]
    # The entries that count in displayed numbers: a commit found in several
    # repositories (a fork, a mirror) only in its canonical one.
    counted: list[Entry]
    shared: SharedCommits


class PullCounts(NamedTuple):
    linked: int
    merged_linked: int
    unlinked: int
    reviewed: int


@dataclass(frozen=True)
class SignalText:
    """The part of a signal that only the domain can write."""

    title: str
    summary: str
    why: str
    metrics: dict[str, int]
    streams: tuple[str, ...]
    cannot_infer: list[str]
    strength: str | None = None


@dataclass(frozen=True)
class Domain:
    """One engineering domain's rules and words."""

    # In display order.
    categories: tuple[str, ...]
    path_family: Callable[[str], str | None]
    classify_path: Callable[[str], PathClass]
    # (ecosystem, dependency name) -> the domain's technology.
    match_technology: Callable[[str, str], Technology | None]
    # Which candidates count, given the technology kinds their scope declares.
    credit: Callable[
        [list[Candidate], Callable[[Scope | None], set[str]]],
        tuple[list[Entry], list[Gated]],
    ]
    # (reason, file kind) when an uncredited file is worth reporting.
    unclassified: Callable[
        [str, PathClass, Scope | None, set[str]], tuple[str, str] | None
    ]
    # Reason -> text, the best-supported reason first.
    unclassified_details: Mapping[str, str]
    # Path rule id -> text.
    rule_explanations: Mapping[str, str]
    category_signal: Callable[[CategoryWork], SignalText]
    technology_signal: Callable[[list[dict[str, Any]], dict[str, int]], SignalText]
    pull_signal: Callable[[PullCounts], SignalText]
    ownership_signal: Callable[[int, bool], SignalText]
    # Of an authored pull request, by the categories of its linked commits.
    pull_explanation: Callable[[list[str]], str]
    review_explanation: Callable[[ReviewRec], str]
    # For a domain that knows more about a changed file than its path: the
    # file's class, used instead of ``classify_path`` to collect candidates.
    classify_file: Callable[[FileRec], PathClass] | None = None
    # The path a credited file counts under in ownership (its own by default).
    counted_path: Callable[[FileRec], str] | None = None


# ------------------------------------------------------------------ assess


def assess_domain(inputs: Inputs, domain: Domain) -> dict[str, Any]:
    """The assessment of one developer's records (pure, deterministic)."""
    run = _Run(inputs, domain)
    candidates = run.collect_authored_files()
    run.credit(candidates)
    category_signals = run.category_signals()
    run.corroborate_technologies()
    unclassified = run.unclassified()
    technologies = run.technologies()
    signals = [
        run.technology_signal(technologies),
        *category_signals,
        run.pull_signal(),
    ]
    ownership = run.ownership()
    signals.append(run.ownership_signal(ownership))
    return {
        "has_implementation_evidence": bool(run.entries),
        "signals": signals,
        "technologies": technologies,
        "evidence": run.referenced_evidence(signals, technologies),
        "excluded": _listed_exclusions(run.excluded.values()),
        "excluded_total": len(run.excluded),
        "excluded_by_reason": _count_by_reason(run.excluded.values()),
        "unclassified": unclassified[:UNCLASSIFIED_CAP],
        "unclassified_total": len(unclassified),
        "unclassified_by_reason": _count_by_reason(unclassified),
        "ownership": ownership,
    }


class _Run:
    """The state of one assessment, filled step by step."""

    def __init__(self, inputs: Inputs, domain: Domain) -> None:
        self.inputs = inputs
        self.domain = domain
        self.repos = {r.id: r for r in inputs.repositories}
        self.commits = {(c.repository_id, c.sha): c for c in inputs.commits}
        self.manifests = {m.id: m for m in inputs.manifests}
        self.resolver = ScopeResolver(inputs.manifests)
        self.deps_by_manifest: dict[int, list[DepRec]] = defaultdict(list)
        for d in inputs.dependencies:
            if d.manifest_id in self.manifests:
                self.deps_by_manifest[d.manifest_id].append(d)
        self.shared = SharedCommits(inputs.commits, self.repos, self.repo_name)
        self.commit_excl: dict[tuple[int, str], tuple[str, str]] = {}
        for c in inputs.commits:
            reason = commit_exclusion(c, inputs.developer_github_id)
            if reason is not None:
                self.commit_excl[(c.repository_id, c.sha)] = reason

        self.evidence: dict[str, dict[str, Any]] = {}
        self.excluded: dict[str, dict[str, Any]] = {}
        # Manifest -> evidence ids of the authored changes to it.
        self.manifest_changes: dict[int, list[str]] = defaultdict(list)
        self.entries: list[Entry] = []
        # Paths already reported as evidence or as a gated exclusion.
        self.accounted: set[tuple[int, str]] = set()
        # Category -> evidence ids, newest first.
        self.category_evidence: dict[str, list[str]] = {}
        # (repository, pull request number) -> categories of its commits.
        self.linked_pulls: dict[tuple[int, int], set[str]] = defaultdict(set)
        # (repository, manifest, technology) -> evidence ids of its usage.
        self.usage: dict[tuple[int, int, str], list[str]] = defaultdict(list)

    # ---- helpers

    def repo_name(self, repository_id: int) -> str:
        r = self.repos.get(repository_id)
        return r.full_name if r else f"repository {repository_id}"

    def commit_url(self, repository_id: int, sha: str) -> str | None:
        c = self.commits.get((repository_id, sha))
        if c is not None and c.html_url:
            return c.html_url
        return f"https://github.com/{self.repo_name(repository_id)}/commit/{sha}"

    def scope_kinds(self, scope: Scope | None) -> set[str]:
        """Kinds of the domain's technologies that a scope's manifests declare."""
        kinds: set[str] = set()
        if scope is None:
            return kinds
        for mid in scope.manifest_ids:
            for d in self.deps_by_manifest.get(mid, ()):
                tech = self.domain.match_technology(d.ecosystem, d.name)
                if tech is not None:
                    kinds.add(tech.kind)
        return kinds

    def exclude(
        self,
        item_id: str,
        item_type: str,
        f: FileRec,
        c: CommitRec,
        reason: str,
        detail: str | None,
    ) -> None:
        if item_id in self.excluded:
            return
        self.excluded[item_id] = {
            "id": item_id,
            "type": item_type,
            "repository": self.repo_name(f.repository_id),
            "sha": f.sha,
            "path": f.path if item_type == "commit_file" else None,
            "reason": reason,
            "detail": detail,
            "url": self.commit_url(f.repository_id, f.sha),
            "committed_at": c.committed_at,
        }

    def add_file_evidence(
        self,
        evidence_id: str,
        f: FileRec,
        c: CommitRec,
        rules: list[str],
        explanations: list[str],
    ) -> None:
        self.evidence[evidence_id] = {
            "id": evidence_id,
            "type": "commit_file",
            "relation": RELATION_AUTHORED,
            "repository": self.repo_name(f.repository_id),
            "repository_id": f.repository_id,
            "sha": f.sha,
            "path": f.path,
            "change_status": f.status,
            "occurred_at": c.committed_at,
            "url": self.commit_url(f.repository_id, f.sha),
            "rules": rules,
            "explanations": explanations,
            "shared_sha_repositories": sorted(
                self.repo_name(r)
                for r in self.shared.repositories[f.sha]
                if r != f.repository_id
            ),
            "number": None,
            "title": None,
            "state": None,
        }

    # ---- steps, in the order they run

    def collect_authored_files(self) -> list[Candidate]:
        """Files of the developer's own commits that match a category.

        Changes to a manifest are evidence too, whatever the domain. Files that
        cannot count are recorded as excluded, with the reason.
        """
        explanations = {
            **self.domain.rule_explanations,
            MANIFEST_CHANGE_RULE: MANIFEST_CHANGE_EXPLANATION,
        }
        manifest_paths: dict[tuple[int, str], list[ManifestRec]] = defaultdict(list)
        for m in self.inputs.manifests:
            manifest_paths[(m.repository_id, m.path)].append(m)

        candidates: list[Candidate] = []
        for f in self.inputs.files:
            c = self.commits.get((f.repository_id, f.sha))
            if c is None:
                continue
            pclass = (
                self.domain.classify_file(f)
                if self.domain.classify_file is not None
                else self.domain.classify_path(f.path)
            )
            touched_manifests = manifest_paths.get((f.repository_id, f.path), []) + (
                manifest_paths.get((f.repository_id, f.previous_path), [])
                if f.previous_path
                else []
            )
            if not pclass.categories and not touched_manifests:
                continue
            fid = file_evidence_id(f.repository_id, f.sha, f.path)
            cexcl = self.commit_excl.get((f.repository_id, f.sha))
            if cexcl is not None:
                cid = commit_evidence_id(f.repository_id, f.sha)
                self.exclude(cid, "commit", f, c, *cexcl)
                continue
            reason = pclass.excluded_reason or file_exclusion(f)
            if reason is not None:
                self.exclude(fid, "commit_file", f, c, reason, None)
                continue
            rules = list(pclass.rules)
            if touched_manifests:
                rules.append(MANIFEST_CHANGE_RULE)
                for m in touched_manifests:
                    self.manifest_changes[m.id].append(fid)
            self.add_file_evidence(fid, f, c, rules, [explanations[r] for r in rules])
            if pclass.categories:
                scope = self.resolver.resolve(
                    f.repository_id, f.path, pclass.family or ""
                )
                candidates.append(Candidate(f, c, pclass, scope))
        return candidates

    def credit(self, candidates: list[Candidate]) -> None:
        self.entries, gated = self.domain.credit(candidates, self.scope_kinds)
        for g in gated:
            fid = file_evidence_id(g.file.repository_id, g.file.sha, g.file.path)
            item_id = f"{fid}:{g.category}"
            self.exclude(item_id, "commit_file", g.file, g.commit, g.reason, g.detail)
        for item in (*self.entries, *gated):
            self.accounted.add((item.file.repository_id, item.file.path))

    def category_signals(self) -> list[dict[str, Any]]:
        pulls = pulls_by_commit(self.inputs.commits, self.inputs.pulls)
        signals: list[dict[str, Any]] = []
        for category in self.domain.categories:
            items = [e for e in self.entries if e.category == category]
            ids: dict[str, datetime] = {}
            # Merged authored pull requests that contain a credited commit.
            # Shown; never raises the strength.
            corroboration: set[str] = set()
            for _, f, c, _supported in items:
                ids[file_evidence_id(f.repository_id, f.sha, f.path)] = c.committed_at
                for p in pulls.get((f.repository_id, f.sha), ()):
                    self.linked_pulls[(p.repository_id, p.number)].add(category)
                    if p.merged_at is not None:
                        corroboration.add(pull_evidence_id(p.repository_id, p.number))
            ordered = sorted(ids, key=lambda i: (_sort_key_time(ids[i]), i))
            self.category_evidence[category] = ordered
            counted = [
                e
                for e in items
                if self.shared.counts_in(e.file.sha, e.file.repository_id)
            ]
            text = self.domain.category_signal(
                CategoryWork(category, items, counted, self.shared)
            )
            signals.append(
                _signal(category, text, sorted(ids.values()), ordered, corroboration)
            )
        return signals

    def corroborate_technologies(self) -> None:
        """Files that follow a convention specific to a declared technology.

        Checked on every authored, counted file (they also match files outside
        every category, e.g. a tool's own configuration), in the file's nearest
        manifest scope.
        """
        for f in self.inputs.files:
            commit_key = (f.repository_id, f.sha)
            if commit_key not in self.commits or commit_key in self.commit_excl:
                continue
            if (
                file_exclusion(f) is not None
                or self.domain.classify_path(f.path).excluded_reason
            ):
                continue
            scope = self.resolver.resolve(
                f.repository_id, f.path, self.domain.path_family(f.path) or NEUTRAL
            )
            if scope is None:
                continue
            for mid in scope.manifest_ids:
                for d in self.deps_by_manifest.get(mid, ()):
                    tech = self.domain.match_technology(d.ecosystem, d.name)
                    if tech is None or tech.usage is None:
                        continue
                    if not tech.usage.search(f.path):
                        continue
                    fid = file_evidence_id(f.repository_id, f.sha, f.path)
                    rule = f"usage:{tech.key}"
                    explanation = tech.usage_explanation or ""
                    item = self.evidence.get(fid)
                    if item is None:
                        c = self.commits[commit_key]
                        self.add_file_evidence(fid, f, c, [rule], [explanation])
                    elif rule not in item["rules"]:
                        item["rules"].append(rule)
                        item["explanations"].append(explanation)
                    self.accounted.add((f.repository_id, f.path))
                    usage = self.usage[(f.repository_id, mid, tech.key)]
                    if fid not in usage:
                        usage.append(fid)

    def unclassified(self) -> list[dict[str, Any]]:
        """Files the domain could not credit (reported only; one per path)."""
        domain = self.domain
        found: dict[tuple[int, str], dict[str, Any]] = {}
        for f in self.inputs.files:
            path_key = (f.repository_id, f.path)
            c = self.commits.get((f.repository_id, f.sha))
            if (
                c is None
                or path_key in self.accounted
                or (f.repository_id, f.sha) in self.commit_excl
                or file_exclusion(f) is not None
                # A commit shared with a fork is reported once, where it counts.
                or not self.shared.counts_in(f.sha, f.repository_id)
            ):
                continue
            item = found.get(path_key)
            if item is None:
                pclass = domain.classify_path(f.path)
                if pclass.excluded_reason:
                    continue
                scope = self.resolver.resolve(
                    f.repository_id, f.path, pclass.family or ""
                )
                report = domain.unclassified(
                    f.path, pclass, scope, self.scope_kinds(scope)
                )
                if report is None:
                    continue
                reason, kind = report
                item = {"reason": reason, "file_kind": kind, "commits": {}}
                found[path_key] = item
            item["commits"][f.sha] = c.committed_at
        rows: list[dict[str, Any]] = []
        for (rid, path), item in found.items():
            last_sha, last_at = max(
                item["commits"].items(), key=lambda pair: (pair[1], pair[0])
            )
            rows.append(
                {
                    "id": f"unclassified:{rid}:{_md5(path)}",
                    "repository": self.repo_name(rid),
                    "path": path,
                    "file_kind": item["file_kind"],
                    "reason": item["reason"],
                    "detail": domain.unclassified_details[item["reason"]],
                    "authored_commits": len(item["commits"]),
                    "last_sha": last_sha,
                    "last_changed_at": last_at,
                    "url": self.commit_url(rid, last_sha),
                }
            )
        reason_order = list(domain.unclassified_details)
        rows.sort(
            key=lambda u: (
                reason_order.index(u["reason"]),
                _sort_key_time(u["last_changed_at"]),
                u["id"],
            )
        )
        return rows

    def technologies(self) -> list[dict[str, Any]]:
        """Declared technologies in three levels, per repository."""
        found: dict[str, Technology] = {}
        occurrences: dict[str, list[dict[str, Any]]] = defaultdict(list)
        seen: set[tuple[int, str, str]] = set()
        # (repository, ecosystem, name) -> the manifests declaring it.
        declaring: dict[tuple[int, str, str], list[int]] = defaultdict(list)
        for mid in sorted(self.deps_by_manifest):
            for d in self.deps_by_manifest[mid]:
                manifest_ids = declaring[(d.repository_id, d.ecosystem, d.name.lower())]
                if mid not in manifest_ids:
                    manifest_ids.append(mid)
        for mid in sorted(self.deps_by_manifest):
            if MANIFEST_FAMILY.get(self.manifests[mid].manifest_type) is None:
                continue
            for d in sorted(
                self.deps_by_manifest[mid], key=lambda x: (x.ecosystem, x.name, x.scope)
            ):
                tech = self.domain.match_technology(d.ecosystem, d.name)
                if tech is None:
                    continue
                self.add_dependency_evidence(d, tech)
                # One dependency counts once per (repository, ecosystem, name).
                key = (d.repository_id, d.ecosystem, d.name.lower())
                if key in seen:
                    continue
                seen.add(key)
                found[tech.key] = tech
                occurrences[tech.key].append(
                    self.technology_occurrence(d, tech, declaring[key])
                )

        technologies: list[dict[str, Any]] = []
        for key in sorted(occurrences, key=lambda k: found[k].label.lower()):
            tech = found[key]
            rows = sorted(occurrences[key], key=lambda o: o["repository"])
            best = max(rows, key=lambda o: _LEVEL_ORDER[o["level"]])["level"]
            technologies.append(
                {
                    "key": key,
                    "label": tech.label,
                    "kind": tech.kind,
                    "level": best,
                    "level_explanation": _level_explanation(best, tech),
                    "repositories": rows,
                }
            )
        return technologies

    def add_dependency_evidence(self, d: DepRec, tech: Technology) -> None:
        """Evidence that a manifest declares ``d``; the first record wins."""
        dep_id = dependency_evidence_id(d)
        if dep_id in self.evidence:
            return
        m = self.manifests[d.manifest_id]
        repository = self.repo_name(d.repository_id)
        self.evidence[dep_id] = {
            "id": dep_id,
            "type": "manifest_dependency",
            "relation": RELATION_OBSERVED,
            "repository": repository,
            "repository_id": d.repository_id,
            "sha": m.commit_sha,
            "path": m.path,
            "change_status": None,
            "occurred_at": None,
            "url": f"https://github.com/{repository}/blob/{m.commit_sha}/{m.path}",
            "rules": [f"dependency:{tech.key}"],
            "explanations": [
                f"{m.path} declares {d.name} ({d.scope}). A declared "
                "dependency shows the project depends on it, not that "
                "you used it."
            ],
            "shared_sha_repositories": [],
            "number": None,
            "title": None,
            "state": None,
        }

    def technology_occurrence(
        self, d: DepRec, tech: Technology, manifest_ids: list[int]
    ) -> dict[str, Any]:
        """One repository's evidence for a technology, from every manifest."""
        authored_ids = sorted(
            {i for x in manifest_ids for i in self.manifest_changes.get(x, ())}
        )
        usage_ids = sorted(
            {
                i
                for x in manifest_ids
                for i in self.usage.get((d.repository_id, x, tech.key), ())
            }
        )
        if usage_ids:
            level = LEVEL_CORROBORATED
        elif authored_ids:
            level = LEVEL_AUTHORED_MANIFEST
        else:
            level = LEVEL_OBSERVED
        declared = [
            dd
            for x in manifest_ids
            for dd in self.deps_by_manifest.get(x, ())
            if dd.ecosystem == d.ecosystem and dd.name.lower() == d.name.lower()
        ]
        for dd in declared:
            self.add_dependency_evidence(dd, tech)
        return {
            "repository": self.repo_name(d.repository_id),
            "level": level,
            "dependency_ids": sorted(dependency_evidence_id(dd) for dd in declared),
            "manifest_change_ids": authored_ids[:EVIDENCE_CAP],
            "usage_ids": usage_ids[:EVIDENCE_CAP],
        }

    def technology_signal(self, technologies: list[dict[str, Any]]) -> dict[str, Any]:
        ids = sorted(
            {
                i
                for t in technologies
                for o in t["repositories"]
                for i in (
                    o["usage_ids"] + o["manifest_change_ids"] + o["dependency_ids"]
                )
            }
        )
        levels = [t["level"] for t in technologies]
        text = self.domain.technology_signal(
            technologies,
            {
                "technologies": len(technologies),
                "corroborated": levels.count(LEVEL_CORROBORATED),
                "authored_manifest_change": levels.count(LEVEL_AUTHORED_MANIFEST),
                "observed_only": levels.count(LEVEL_OBSERVED),
            },
        )
        times = [self.evidence[i]["occurred_at"] for i in ids]
        return _signal("frameworks", text, sorted(t for t in times if t), ids)

    def pull_signal(self) -> dict[str, Any]:
        """Authored pull requests and submitted reviews, as evidence."""
        dated: list[tuple[datetime | None, str]] = []
        linked = unlinked = merged_linked = reviewed = 0
        for p in sorted(self.inputs.pulls, key=lambda x: (x.repository_id, x.number)):
            if not p.developer_authored:
                continue  # other authors' pull requests are only observed
            categories = sorted(self.linked_pulls.get((p.repository_id, p.number), ()))
            if categories:
                linked += 1
                merged_linked += p.merged_at is not None
            else:
                unlinked += 1
            dated.append((p.merged_at or p.created_at, self.add_pull(p, categories)))
        for rv in sorted(
            self.inputs.reviews, key=lambda x: (x.repository_id, x.github_id)
        ):
            if rv.pull_developer_authored or rv.state not in REVIEW_STATES_COUNTED:
                continue
            reviewed += 1
            dated.append((rv.submitted_at, self.add_review(rv)))
        ids = [i for _, i in sorted(dated, key=lambda x: (_sort_key_time(x[0]), x[1]))]
        text = self.domain.pull_signal(
            PullCounts(linked, merged_linked, unlinked, reviewed)
        )
        times = sorted(t for t, _ in dated if t is not None)
        return _signal("pull_requests", text, times, ids)

    def add_pull(self, p: PullRec, categories: list[str]) -> str:
        pid = pull_evidence_id(p.repository_id, p.number)
        repository = self.repo_name(p.repository_id)
        self.evidence[pid] = {
            "id": pid,
            "type": "pull_request",
            "relation": RELATION_AUTHORED,
            "repository": repository,
            "repository_id": p.repository_id,
            "sha": p.head_shas[-1] if p.head_shas else None,
            "path": None,
            "change_status": None,
            "occurred_at": p.merged_at or p.created_at,
            "url": f"https://github.com/{repository}/pull/{p.number}",
            "rules": [f"pull_request:linked_{c}" for c in categories]
            or ["pull_request:relevance_unknown"],
            "explanations": [self.domain.pull_explanation(categories)],
            "shared_sha_repositories": [],
            "number": p.number,
            "title": p.title,
            "state": "merged" if p.merged_at is not None else p.state,
        }
        return pid

    def add_review(self, rv: ReviewRec) -> str:
        rid = review_evidence_id(rv.repository_id, rv.github_id)
        repository = self.repo_name(rv.repository_id)
        self.evidence[rid] = {
            "id": rid,
            "type": "review",
            "relation": RELATION_REVIEWED,
            "repository": repository,
            "repository_id": rv.repository_id,
            "sha": None,
            "path": None,
            "change_status": None,
            "occurred_at": rv.submitted_at,
            "url": f"https://github.com/{repository}/pull/"
            f"{rv.pull_number}#pullrequestreview-{rv.github_id}",
            "rules": ["review:relevance_unknown"],
            "explanations": [self.domain.review_explanation(rv)],
            "shared_sha_repositories": [],
            "number": rv.pull_number,
            "title": rv.pull_title,
            "state": rv.state,
        }
        return rid

    def ownership(self) -> list[dict[str, Any]]:
        """Only what the developer authored; no share of the repository."""
        by_repo: dict[int, _OwnWork] = defaultdict(_OwnWork)
        for category, f, c, _supported in self.entries:
            work = by_repo[f.repository_id]
            work.times.append(c.committed_at)
            if not self.shared.counts_in(f.sha, f.repository_id):
                # Counted in the repository it is shared with (a fork's copy).
                work.shared.add(f.sha)
                continue
            work.paths[category].add(
                self.domain.counted_path(f)
                if self.domain.counted_path is not None
                else f.path
            )
            work.commits.add(f.sha)
        rows: list[dict[str, Any]] = []
        for rid in sorted(by_repo, key=self.repo_name):
            work = by_repo[rid]
            r = self.repos.get(rid)
            rows.append(
                {
                    "repository": self.repo_name(rid),
                    "is_fork": bool(r and r.is_fork),
                    "is_private": bool(r and r.is_private),
                    "authored_paths": {
                        c: len(work.paths.get(c, ())) for c in self.domain.categories
                    },
                    "authored_commits": len(work.commits),
                    "shared_commits_counted_elsewhere": len(work.shared),
                    "first_authored_at": min(work.times),
                    "last_authored_at": max(work.times),
                    "shared_sha_repositories": sorted(
                        {
                            self.repo_name(o)
                            for sha in work.commits | work.shared
                            for o in self.shared.repositories[sha]
                            if o != rid
                        }
                    ),
                }
            )
        return rows

    def ownership_signal(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        ids = sorted(
            {i for found in self.category_evidence.values() for i in found},
            key=lambda i: (_sort_key_time(self.evidence[i]["occurred_at"]), i),
        )
        counted = sum(1 for row in rows if row["authored_commits"])
        text = self.domain.ownership_signal(counted, bool(rows))
        times = sorted(
            row[key]
            for row in rows
            for key in ("first_authored_at", "last_authored_at")
        )
        return _signal("ownership", text, times, ids)

    def referenced_evidence(
        self, signals: list[dict[str, Any]], technologies: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Every evidence item that a signal or a technology lists."""
        referenced: set[str] = set()
        for s in signals:
            referenced.update(s["evidence_ids"])
            referenced.update(s["corroboration_ids"])
        for t in technologies:
            for o in t["repositories"]:
                referenced.update(o["dependency_ids"])
                referenced.update(o["manifest_change_ids"])
                referenced.update(o["usage_ids"])
        return sorted(
            (self.evidence[i] for i in referenced if i in self.evidence),
            key=lambda e: (_sort_key_time(e["occurred_at"]), e["id"]),
        )


@dataclass
class _OwnWork:
    """What the developer authored in one repository."""

    paths: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    commits: set[str] = field(default_factory=set)
    shared: set[str] = field(default_factory=set)
    times: list[datetime] = field(default_factory=list)


def _signal(
    key: str,
    text: SignalText,
    times: list[datetime],
    evidence_ids: list[str],
    corroboration: Iterable[str] = (),
) -> dict[str, Any]:
    """A signal as the API returns it; ``times`` are sorted."""
    return {
        "key": key,
        "title": text.title,
        "strength": text.strength,
        # No aggregate level: one technology's level says nothing about the
        # others. The per-level counts are in metrics.
        "level": None,
        "summary": text.summary,
        "why": text.why,
        "metrics": text.metrics,
        "period": {
            "start": times[0] if times else None,
            "end": times[-1] if times else None,
        },
        "evidence_ids": evidence_ids[:EVIDENCE_CAP],
        "evidence_total": len(evidence_ids),
        "corroboration_ids": sorted(corroboration),
        "streams": list(text.streams),
        "caveats": [],
        "cannot_infer": text.cannot_infer,
    }


def _sort_key_time(ts: datetime | None) -> float:
    return -ts.timestamp() if ts is not None else float("inf")


def _count_by_reason(items: Iterable[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[item["reason"]] += 1
    return dict(sorted(counts.items()))


def _listed_exclusions(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The exclusions to list: at most ``EXCLUDED_CAP``, merge commits last.

    The newest few of every reason are always listed, so a frequent reason
    cannot hide a rare one; the rest of the room goes to the newest records
    that are not merge commits, then to merge commits. Totals count them all.
    """

    def order(e: dict[str, Any]) -> tuple[bool, float, str]:
        is_merge = e["reason"] == "merge_commit"
        return is_merge, _sort_key_time(e["committed_at"]), e["id"]

    ranked = sorted(items, key=order)
    if len(ranked) <= EXCLUDED_CAP:
        return ranked
    seen: dict[str, int] = defaultdict(int)
    first: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    for e in ranked:
        seen[e["reason"]] += 1
        few = seen[e["reason"]] <= EXCLUDED_MIN_PER_REASON
        (first if few else rest).append(e)
    return sorted([*first, *rest][:EXCLUDED_CAP], key=order)


def _level_explanation(level: str, tech: Technology) -> str:
    if level == LEVEL_CORROBORATED:
        return (
            f"You authored a file following a {tech.label}-specific convention "
            f"({tech.usage_explanation}) in the scope of a manifest that "
            "declares it. Based on file paths, not file contents."
        )
    if level == LEVEL_AUTHORED_MANIFEST:
        return (
            "In a manifest you edited: you authored a change to a manifest that "
            "declares it. Patches are not stored, so this does not show that "
            "you added or changed this dependency, or every dependency listed "
            "there, and it does not show you use it."
        )
    return "Declared in your repository's manifest; no authored work links you to it."
