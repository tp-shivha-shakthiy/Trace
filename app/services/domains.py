"""Deterministic, transparent technical-domain inference for TRACE Intelligence V1.

This is the TRACE intelligence layer: it converts persisted GitHub
evidence into per-domain signals that answer "which domains does this
developer work in, how strong is the evidence, and why?".

Signals (only fields that TRACE actually persists across ``repositories`` and
``github_events`` are used):

* **language**    - the repository's language breakdown (byte share, or the
                    primary language when only one is known)
* **topics**      - repository GitHub topics
* **keywords**    - repository name and description keyword matches against
                    curated domain keyword sets
* **activity**    - event volume on a repository is used only to *amplify*
                    an existing signal and to report "sustained activity";
                    activity alone never creates a domain

Scoring & Deduplication:
* Language evidence: share of bytes * 1.0 (max 1.0 per repo), limited as below.
* Topic evidence: 0.50 per matched topic.
* Name keyword: 0.25 per matched name keyword.
* Description keyword: 0.20 per matched description keyword.
* Deduplication: signal terms matching as topics are not double counted in name or
  description; keyword contribution per repo is capped at 0.80.
* Activity amplification: 0.20 * min(1.0, events / 50) for signaled domains.
* Max intensity per repo per domain: 1.50.

Demonstrated or inferred:
* Metadata says what a repository is about, not what the developer did. It
  demonstrates a domain only in a repository with a recorded contribution of
  the developer's own (``RepositoryDomainEvidence.demonstrates``); a fork needs
  several code files changed in several commits, and its name and description,
  the upstream's words, count only beside a language changed for that domain.
* A general-purpose language never demonstrates a domain by itself: it counts at
  most as much as the topics and keywords that point to the same domain, or in
  full beside a language that belongs to that domain (``DOMAIN_LANGUAGES``).
* When the developer's changed files are known, only languages they changed count.
* Repositories that share most of their history (``history_id``) are one project.
* Everything else is ``inferred``: listed without a score, never as a strength.

Aggregation & Minimum-Evidence Rule:
* Total developer domain score: min(1.0, round(raw / 3.0, 2)).
* Minimum-evidence rule: single weak keywords (e.g. repo name containing 'data' alone)
  are filtered out. A domain requires confirmed language evidence, explicit topic
  evidence, or multiple distinct keywords with raw intensity >= 0.40.
* Strength levels: emerging, moderate, strong (no unverified employment claims),
  or inferred when nothing demonstrates the domain.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from re import IGNORECASE, compile
from typing import Protocol

# Canonical display names for supported domains
DOMAIN_DISPLAY_NAMES: dict[str, str] = {
    "backend": "Backend",
    "frontend": "Frontend",
    "devops": "DevOps",
    "data": "Data",
    "ml": "ML",
    "mobile": "Mobile",
    "security": "Security",
    "systems": "Systems",
    "gaming": "Gaming",
    "web": "Web",
    "testing": "Testing",
}

# language -> coarse domains. Keys match GitHub's canonical language names.
LANGUAGE_DOMAINS: dict[str, set[str]] = {
    "Python": {"backend", "data"},
    "Go": {"backend", "devops"},
    "Rust": {"backend", "systems"},
    "Java": {"backend"},
    "Kotlin": {"mobile", "backend"},
    "Swift": {"mobile"},
    "Objective-C": {"mobile"},
    "C": {"systems", "backend"},
    "C++": {"systems", "gaming", "backend"},
    "C#": {"backend", "gaming", "mobile"},
    "JavaScript": {"frontend"},
    "TypeScript": {"frontend", "backend"},
    "HTML": {"frontend"},
    "CSS": {"frontend"},
    "Vue": {"frontend"},
    "Svelte": {"frontend"},
    "PHP": {"backend", "web"},
    "Ruby": {"backend", "web"},
    "Scala": {"backend", "data"},
    "R": {"data", "ml"},
    "Julia": {"data", "ml"},
    "Shell": {"devops"},
    "Dockerfile": {"devops"},
    "Makefile": {"devops"},
    "SQL": {"data", "backend"},
    "PLpgSQL": {"data", "backend"},
    "Jupyter Notebook": {"data", "ml"},
    "Lua": {"gaming"},
}

# Languages written for one domain. Any other language is general purpose: it
# cannot tell, say, a web service from a model or a script.
DOMAIN_LANGUAGES: dict[str, frozenset[str]] = {
    "frontend": frozenset({"html", "css", "vue", "svelte"}),
    "mobile": frozenset({"swift", "objective-c"}),
    "devops": frozenset({"dockerfile"}),
}

# File extension, or whole name without one -> the language GitHub reports.
LANGUAGE_BY_SUFFIX: dict[str, str] = {
    "py": "Python", "go": "Go", "rs": "Rust", "java": "Java", "kt": "Kotlin",
    "kts": "Kotlin", "swift": "Swift", "m": "Objective-C", "mm": "Objective-C",
    "c": "C", "h": "C", "cpp": "C++", "cc": "C++", "cxx": "C++", "hpp": "C++",
    "cs": "C#", "js": "JavaScript", "jsx": "JavaScript", "mjs": "JavaScript",
    "cjs": "JavaScript", "ts": "TypeScript", "tsx": "TypeScript", "html": "HTML",
    "css": "CSS", "vue": "Vue", "svelte": "Svelte", "php": "PHP", "rb": "Ruby",
    "scala": "Scala", "r": "R", "jl": "Julia", "sh": "Shell",
    "dockerfile": "Dockerfile", "makefile": "Makefile", "sql": "SQL",
    "ipynb": "Jupyter Notebook", "lua": "Lua",
}

# keyword -> domain, matched against topics / name / description
DOMAIN_KEYWORDS: list[tuple[set[str], str]] = [
    (
        {
            "machine-learning", "deep-learning", "pytorch", "tensorflow",
            "keras", "llm", "nlp", "computer-vision", "generative-ai",
            "mlops",
        },
        "ml",
    ),
    (
        {
            "data", "etl", "pipeline", "analytics", "pandas", "spark",
            "database", "databases", "sql", "warehouse", "streaming",
        },
        "data",
    ),
    (
        {
            "docker", "kubernetes", "k8s", "terraform", "ci", "cd",
            "devops", "infrastructure", "aws", "gcp", "azure", "helm",
            "deployment", "cloud",
        },
        "devops",
    ),
    (
        {
            "frontend", "react", "vue", "svelte", "ui", "ux", "css",
            "tailwind", "design-system", "webapp", "dashboard",
        },
        "frontend",
    ),
    (
        {
            "backend", "api", "server", "rest", "graphql", "microservice",
            "microservices", "authentication", "service", "fastapi",
            "django", "flask", "postgresql", "postgres",
        },
        "backend",
    ),
    (
        {
            "security", "cryptography", "crypto", "auth", "oauth",
            "encryption", "vulnerability", "pentest",
        },
        "security",
    ),
    (
        {"mobile", "android", "ios", "flutter", "react-native"},
        "mobile",
    ),
    (
        {"game", "gaming", "unity", "unreal", "godot", "gameplay"},
        "gaming",
    ),
    (
        {"web", "website", "ssg", "blog", "portfolio"},
        "web",
    ),
    (
        {"testing", "qa", "quality", "pytest", "cypress", "unit-test"},
        "testing",
    ),
    (
        {
            "compiler", "kernel", "embedded", "systems", "network",
            "operating-system", "language",
        },
        "systems",
    ),
]

MAX_DOMAINS_PER_REPOSITORY = 3

# Suggested by repository metadata only; not a strength.
STRENGTH_INFERRED = "inferred"

# --- Scoring weights & limits (V1 deterministic evidence model) ---
_WEIGHT_LANGUAGE = 1.0           # max per-domain intensity from 100% byte share
_WEIGHT_TOPIC = 0.50             # per distinct matched topic
_WEIGHT_NAME_KEYWORD = 0.25      # per distinct repository name keyword match
_WEIGHT_DESCRIPTION_KEYWORD = 0.20  # per distinct description keyword match
_KEYWORD_CONTRIBUTION_CAP = 0.80 # max non-language intensity per repo per domain
_ACTIVITY_WORK = 0.20            # max per-domain intensity from event activity
_ACTIVITY_EVENT_SCALE = 50       # events needed for full activity contribution
_REPO_CONTRIBUTION_CAP = 1.50    # max intensity a single repo yields per domain
_SCORE_SCALE = 3.0               # raw intensity -> score (score = min(1, raw/3))
_CONFIDENCE_RAW_HIGH = 2.4       # raw threshold for legacy "high" confidence tier
# A fork demonstrates something from this much of the developer's own work on
# (the Backend/API assessment's minimum for "moderate"); less is a small fix.
_FORK_MIN_CODE_FILES = 3
_FORK_MIN_COMMITS = 2
_MIN_INTENSITY = 1e-9            # threshold below which intensity is ignored
_MAX_EVIDENCE_LINES = 4          # summary lines shown per domain in legacy format


# --- Data Structures ---

@dataclass(frozen=True)
class EvidenceSignal:
    """A single atomic piece of evidence derived from repository metadata."""

    type: str  # "language", "topic", "keyword"
    value: str

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "value": self.value}


@dataclass(frozen=True)
class RepositoryEvidence:
    """The evidence collected from one repository for one domain.

    ``full_name`` (``owner/name``) is the repository identity; ``name`` is
    kept only for display, since different owners can share a repo name.
    """

    full_name: str
    name: str
    evidence: list[EvidenceSignal]

    def to_dict(self) -> dict:
        return {
            "full_name": self.full_name,
            "name": self.name,
            "evidence": [e.to_dict() for e in self.evidence],
        }


@dataclass(frozen=True)
class DomainIntelligence:
    """Developer-level intelligence for a technical domain."""

    name: str  # e.g. "Backend"
    strength: str  # "strong", "moderate", "emerging", "inferred"
    score: float
    repository_count: int
    repositories: list[RepositoryEvidence]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "strength": self.strength,
            "score": self.score,
            "repository_count": self.repository_count,
            "repositories": [r.to_dict() for r in self.repositories],
        }


@dataclass(frozen=True)
class DeveloperIntelligence:
    """Aggregated technical intelligence for a developer."""

    domains: list[DomainIntelligence] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"domains": [d.to_dict() for d in self.domains]}


@dataclass(frozen=True)
class RepositoryDomainEvidence:
    """The persisted evidence TRACE uses to classify one repository."""

    full_name: str
    name: str
    description: str | None
    primary_language: str | None
    languages: dict[str, int]
    topics: list[str]
    event_count: int
    is_fork: bool = False
    # A push, pull request or commit of the developer's own is recorded here.
    contributed: bool = False
    # The developer's own non-merge commits, and the code files they changed.
    # ``changed_languages`` is None when the changed files are not known.
    own_commits: int = 0
    own_code_files: int = 0
    changed_languages: frozenset[str] | None = None
    # Shared by repositories that hold mostly the same commits; None: its own.
    history_id: str | None = None

    @property
    def demonstrates(self) -> bool:
        """Whether the developer's own work here is recorded, not only the repo."""
        if self.is_fork:
            # Pushing to a fork may only bring it up to date with its upstream.
            return (
                self.own_code_files >= _FORK_MIN_CODE_FILES
                and self.own_commits >= _FORK_MIN_COMMITS
            )
        if self.changed_languages is not None:
            return bool(self.changed_languages)
        return self.contributed


@dataclass(frozen=True)
class DeveloperDomainResult:
    """Per-domain inference outcome for a developer (backward-compatible view).

    ``score`` is an evidence score bounded in [0, 1]. ``confidence`` is one of
    ``high`` / ``medium`` / ``low``. ``evidence`` lists human-readable summary lines.
    """

    domain: str
    score: float
    confidence: str
    evidence: list[str]
    repository_count: int


class DomainInference(Protocol):
    """Extension point for repository/developer -> domain classification."""

    def infer_repository_domains(
        self,
        *,
        languages: list[str],
        topics: list[str],
        name: str,
        description: str | None,
    ) -> list[str]: ...

    def infer_developer_domains(
        self,
        *,
        repositories: Iterable[RepositoryDomainEvidence] = (),
    ) -> list[DeveloperDomainResult]: ...

    def infer_developer_intelligence(
        self,
        *,
        repositories: Iterable[RepositoryDomainEvidence] = (),
    ) -> DeveloperIntelligence: ...


def _language_domains(language: str) -> set[str]:
    exact = LANGUAGE_DOMAINS.get(language)
    if exact is not None:
        return exact
    folded = language.casefold()
    for key, domains in LANGUAGE_DOMAINS.items():
        if key.casefold() == folded:
            return domains
    if language.capitalize() in LANGUAGE_DOMAINS:
        return LANGUAGE_DOMAINS[language.capitalize()]
    return set()


@dataclass
class _RepoDomainEvidence:
    """Internal per-repository classification used by the inference."""

    domains: dict[str, float]
    languages: dict[str, list[str]]
    keywords: dict[str, list[str]]
    signals: dict[str, list[EvidenceSignal]]
    language_intensity: dict[str, float]
    keyword_intensity: dict[str, float]


@dataclass
class _DomainEvidence:
    """What a developer's repositories say about one domain."""

    demonstrated: bool
    # The repositories that support it, one per project, with their intensity.
    repositories: list[tuple[RepositoryDomainEvidence, _RepoDomainEvidence, float]]

    @property
    def raw(self) -> float:
        """Demonstrated intensity; what is only inferred scores nothing."""
        if not self.demonstrated:
            return 0.0
        return sum(intensity for *_, intensity in self.repositories)


class KeywordDomainInference:
    """Deterministic, transparent domain inference (see module docstring)."""

    def __init__(self) -> None:
        self._patterns = [
            (compile(rf"\b(?:{'|'.join(keys)})\b", IGNORECASE), domain)
            for keys, domain in DOMAIN_KEYWORDS
        ]
        # Sorted per-domain keyword lists for extracting *which* keyword
        # matched (keeps evidence strings deterministic).
        self._keyword_words: dict[str, list[str]] = {
            domain: sorted(keys) for keys, domain in DOMAIN_KEYWORDS
        }

    def infer_repository_domains(
        self,
        *,
        languages: list[str],
        topics: list[str],
        name: str,
        description: str | None,
    ) -> list[str]:
        known = [lang for lang in languages if lang]
        evidence = RepositoryDomainEvidence(
            full_name=name or "unknown",
            name=name or "",
            description=description,
            primary_language=known[0] if known else None,
            languages=(
                {lang: 1 for lang in known} if known else {}
            ),
            topics=topics,
            event_count=0,
        )
        classified = self._score_repository(evidence)
        ranked = sorted(
            classified.domains, key=lambda d: (-classified.domains[d], d)
        )
        return ranked[:MAX_DOMAINS_PER_REPOSITORY]

    def infer_developer_intelligence(
        self,
        *,
        repositories: Iterable[RepositoryDomainEvidence] = (),
    ) -> DeveloperIntelligence:
        domain_intelligences: list[DomainIntelligence] = []
        evidence = self._domain_evidence(repositories, self._enough_evidence)
        for domain, found in evidence.items():
            signals = [
                (repo, classified.signals.get(domain, []))
                for repo, classified, _ in found.repositories
            ]
            score = min(1.0, round(found.raw / _SCORE_SCALE, 2))
            type_order = {"language": 0, "topic": 1, "keyword": 2}
            repo_evidences = [
                RepositoryEvidence(
                    full_name=repo.full_name,
                    name=repo.name,
                    evidence=sorted(
                        {(s.type, s.value): s for s in repo_signals}.values(),
                        key=lambda s: (type_order.get(s.type, 99), s.value),
                    ),
                )
                for repo, repo_signals in sorted(
                    signals, key=lambda pair: pair[0].full_name
                )
            ]
            domain_intelligences.append(
                DomainIntelligence(
                    name=DOMAIN_DISPLAY_NAMES.get(domain, domain.title()),
                    strength=(
                        self._strength_for(
                            score=score, repository_count=len(repo_evidences)
                        )
                        if found.demonstrated
                        else STRENGTH_INFERRED
                    ),
                    score=score,
                    repository_count=len(repo_evidences),
                    repositories=repo_evidences,
                )
            )

        domain_intelligences.sort(
            key=lambda d: (
                d.strength == STRENGTH_INFERRED,
                -d.score,
                -d.repository_count,
                d.name,
            )
        )
        return DeveloperIntelligence(domains=domain_intelligences)

    def infer_developer_domains(
        self,
        *,
        repositories: Iterable[RepositoryDomainEvidence] = (),
    ) -> list[DeveloperDomainResult]:
        results: list[DeveloperDomainResult] = []
        for domain, found in self._domain_evidence(repositories).items():
            repos = sorted(repo.full_name for repo, *_ in found.repositories)
            languages: set[str] = set()
            keywords: set[str] = set()
            events = 0
            for repo, classified, _ in found.repositories:
                languages.update(classified.languages.get(domain, []))
                keywords.update(classified.keywords.get(domain, []))
                events += repo.event_count
            confidence = (
                self._confidence_for(
                    raw=found.raw,
                    repository_count=len(repos),
                    has_language=bool(languages),
                    has_keyword=bool(keywords),
                    has_activity=events > 0,
                )
                if found.demonstrated
                else "low"
            )
            results.append(
                DeveloperDomainResult(
                    domain=domain,
                    score=round(min(1.0, found.raw / _SCORE_SCALE), 3),
                    confidence=confidence,
                    evidence=self._evidence_for(
                        domain,
                        languages=languages,
                        keywords=keywords,
                        repos=repos,
                        events=events,
                        has_activity=events > 0,
                    ),
                    repository_count=len(repos),
                )
            )

        results.sort(key=lambda r: (-r.score, -r.repository_count, r.domain))
        return results

    # -- internals -----------------------------------------------------------

    def _domain_evidence(
        self,
        repositories: Iterable[RepositoryDomainEvidence],
        accept: Callable[[str, _DomainEvidence], bool] = lambda domain, found: True,
    ) -> dict[str, _DomainEvidence]:
        """Per domain, the projects that demonstrate it, else that suggest it.

        Evidence that ``accept`` refuses is not used: too little demonstrated
        evidence leaves the domain inferred. Copies of one project count once,
        by the copy that says most.
        """
        # (demonstrated, domain) -> project -> (repository, classified, intensity)
        found: dict[tuple[bool, str], dict[str, tuple]] = {}
        for repo in sorted(repositories, key=lambda r: r.full_name):
            classified = self._score_repository(repo)
            project = repo.history_id or repo.full_name
            for domain, suggested in classified.domains.items():
                shown = self._demonstrated_intensity(repo, classified, domain)
                for demonstrated, intensity in ((True, shown), (False, suggested)):
                    if intensity <= _MIN_INTENSITY:
                        continue
                    projects = found.setdefault((demonstrated, domain), {})
                    if project not in projects or intensity > projects[project][2]:
                        projects[project] = (repo, classified, intensity)
        result: dict[str, _DomainEvidence] = {}
        for demonstrated, domain in sorted(found, reverse=True):
            evidence = _DomainEvidence(
                demonstrated, list(found[demonstrated, domain].values())
            )
            if domain not in result and accept(domain, evidence):
                result[domain] = evidence
        return result

    def _enough_evidence(self, domain: str, found: _DomainEvidence) -> bool:
        signals = [
            signal
            for _, classified, _ in found.repositories
            for signal in classified.signals.get(domain, [])
        ]
        types = {signal.type for signal in signals}
        return self._passes_minimum_evidence(
            has_language="language" in types,
            has_topic="topic" in types,
            keyword_count=len({s.value for s in signals if s.type == "keyword"}),
            raw_intensity=sum(intensity for *_, intensity in found.repositories),
        )

    def _demonstrated_intensity(
        self,
        repo: RepositoryDomainEvidence,
        classified: _RepoDomainEvidence,
        domain: str,
    ) -> float:
        """How much the developer's work here demonstrates ``domain`` (0: not)."""
        if not repo.demonstrates:
            return 0.0
        language = classified.language_intensity.get(domain, 0.0)
        named = classified.keyword_intensity.get(domain, 0.0)
        if repo.is_fork and language <= _MIN_INTENSITY:
            # The name and description are the upstream's words.
            return 0.0
        own = DOMAIN_LANGUAGES.get(domain, frozenset())
        if not any(
            lang.casefold() in own for lang in classified.languages.get(domain, [])
        ):
            language = min(language, named)
        base = language + named
        if base <= _MIN_INTENSITY:
            return 0.0
        return min(_REPO_CONTRIBUTION_CAP, base + _activity_intensity(repo))

    def _score_repository(
        self, repo: RepositoryDomainEvidence
    ) -> _RepoDomainEvidence:
        domains: dict[str, float] = {}
        languages_by_domain: dict[str, list[str]] = {}
        keywords_by_domain: dict[str, list[str]] = {}
        signals_by_domain: dict[str, list[EvidenceSignal]] = {}

        # 1. Language evidence (byte-share weighted, deterministic)
        shares = _language_shares(repo)
        if repo.changed_languages:
            # The rest of the repository is other people's work, or older.
            shares = {
                lang: share
                for lang, share in shares.items()
                if lang in repo.changed_languages
            }
        for language, share in shares.items():
            if share <= 0:
                continue
            for domain in _language_domains(language):
                if not domain:
                    continue
                lang_weight = share * _WEIGHT_LANGUAGE
                domains[domain] = domains.get(domain, 0.0) + lang_weight
                languages_by_domain.setdefault(domain, []).append(language)
                signals_by_domain.setdefault(domain, []).append(
                    EvidenceSignal(type="language", value=language)
                )

        # 2. Topic evidence & keyword deduplication
        # Track seen normalized terms per domain in this repository to prevent
        # double-counting
        seen_terms: dict[str, set[str]] = {}
        keyword_weights: dict[str, float] = {}

        # Check explicit topics first
        for topic in repo.topics:
            topic_norm = topic.strip().lower()
            if not topic_norm:
                continue
            for pattern, domain in self._patterns:
                if pattern.search(topic_norm):
                    matched = self._matched_keywords(domain, topic_norm)
                    for term in matched:
                        if term not in seen_terms.setdefault(domain, set()):
                            seen_terms[domain].add(term)
                            keyword_weights[domain] = (
                                keyword_weights.get(domain, 0.0) + _WEIGHT_TOPIC
                            )
                            signals_by_domain.setdefault(domain, []).append(
                                EvidenceSignal(type="topic", value=topic)
                            )
                            keywords_by_domain.setdefault(domain, []).append(term)

        # 3. Repository Name keywords
        repo_name_lower = repo.name.lower()
        for pattern, domain in self._patterns:
            if pattern.search(repo_name_lower):
                matched = self._matched_keywords(domain, repo_name_lower)
                for term in matched:
                    if term not in seen_terms.setdefault(domain, set()):
                        seen_terms[domain].add(term)
                        keyword_weights[domain] = (
                            keyword_weights.get(domain, 0.0) + _WEIGHT_NAME_KEYWORD
                        )
                        signals_by_domain.setdefault(domain, []).append(
                            EvidenceSignal(type="keyword", value=term)
                        )
                        keywords_by_domain.setdefault(domain, []).append(term)

        # 4. Description keywords
        if repo.description:
            desc_lower = repo.description.lower()
            for pattern, domain in self._patterns:
                if pattern.search(desc_lower):
                    matched = self._matched_keywords(domain, desc_lower)
                    for term in matched:
                        if term not in seen_terms.setdefault(domain, set()):
                            seen_terms[domain].add(term)
                            keyword_weights[domain] = (
                                keyword_weights.get(domain, 0.0)
                                + _WEIGHT_DESCRIPTION_KEYWORD
                            )
                            signals_by_domain.setdefault(domain, []).append(
                                EvidenceSignal(type="keyword", value=term)
                            )
                            keywords_by_domain.setdefault(domain, []).append(term)

        # Combine language and capped keyword evidence
        final_domains: dict[str, float] = {}
        keyword_intensity = {
            domain: min(_KEYWORD_CONTRIBUTION_CAP, weight)
            for domain, weight in keyword_weights.items()
        }

        for domain in domains.keys() | keyword_intensity.keys():
            base_intensity = domains.get(domain, 0.0) + keyword_intensity.get(
                domain, 0.0
            )
            # Activity only amplifies existing evidence
            if base_intensity > 0:
                base_intensity += _activity_intensity(repo)
            final_domains[domain] = min(_REPO_CONTRIBUTION_CAP, base_intensity)

        return _RepoDomainEvidence(
            domains=final_domains,
            languages=languages_by_domain,
            keywords=keywords_by_domain,
            signals=signals_by_domain,
            language_intensity=domains,
            keyword_intensity=keyword_intensity,
        )

    def _passes_minimum_evidence(
        self,
        *,
        has_language: bool,
        has_topic: bool,
        keyword_count: int,
        raw_intensity: float,
    ) -> bool:
        """Enforce the minimum-evidence rule for TRACE Intelligence V1.

        A domain is only considered meaningful if it has:
        1. Confirmed language evidence in the domain, OR
        2. Explicit repository topic tag evidence in the domain, OR
        3. Multiple distinct keyword matches (>= 2) AND sufficient aggregate
           intensity (>= 0.40).

        A single weak keyword (e.g. repo name containing 'data' alone) yields
        raw intensity < 0.40 and keyword_count < 2, so it is filtered out.
        """
        if has_language or has_topic:
            return True
        if keyword_count >= 2 and raw_intensity >= 0.40:
            return True
        return False

    def _strength_for(self, *, score: float, repository_count: int) -> str:
        """Map evidence score to human-readable strength levels.

        Returns 'strong', 'moderate', or 'emerging'.
        """
        if score >= 0.70 and (repository_count >= 2 or score >= 0.85):
            return "strong"
        if score >= 0.40:
            return "moderate"
        return "emerging"

    def _matched_keywords(self, domain: str, haystack: str) -> list[str]:
        words = []
        for keyword in self._keyword_words[domain]:
            if compile(rf"\b{keyword}\b", IGNORECASE).search(haystack):
                words.append(keyword)
        return words

    def _confidence_for(
        self,
        *,
        raw: float,
        repository_count: int,
        has_language: bool,
        has_keyword: bool,
        has_activity: bool,
    ) -> str:
        if (
            repository_count >= 2
            and has_language
            and has_keyword
            and has_activity
            and raw >= _CONFIDENCE_RAW_HIGH
        ):
            return "high"
        if (has_language and has_keyword) or repository_count >= 2:
            return "medium"
        return "low"

    def _evidence_for(
        self,
        domain: str,
        *,
        languages: set[str],
        keywords: set[str],
        repos: list[str],
        events: int,
        has_activity: bool,
    ) -> list[str]:
        lines: list[str] = []
        repo_sample = ", ".join(repos[:_MAX_EVIDENCE_LINES])
        if languages:
            lines.append(
                f"{domain} signaled by language evidence "
                f"({', '.join(sorted(languages)[:4])}) in {repo_sample}"
            )
        if keywords:
            lines.append(
                f"{domain} keywords detected "
                f"({', '.join(sorted(keywords)[:4])}) in {repo_sample}"
            )
        if has_activity and events > 0:
            unit = "event" if events == 1 else "events"
            lines.append(
                f"sustained activity: {events} {unit} across "
                f"{len(repos)} {domain}-related repositories"
            )
        return lines[:_MAX_EVIDENCE_LINES]


class IntelligenceService:
    """Service orchestrating TRACE Intelligence V1."""

    def __init__(self, inference: DomainInference | None = None) -> None:
        self._inference = inference or KeywordDomainInference()

    def build_developer_intelligence(
        self, repositories: Iterable[RepositoryDomainEvidence]
    ) -> DeveloperIntelligence:
        return self._inference.infer_developer_intelligence(repositories=repositories)


def _activity_intensity(repo: RepositoryDomainEvidence) -> float:
    return _ACTIVITY_WORK * min(1.0, repo.event_count / _ACTIVITY_EVENT_SCALE)


def _language_shares(repo: RepositoryDomainEvidence) -> dict[str, float]:
    """Map known languages to their byte share of the repository (0..1).

    Falls back to the primary language (full share) when only one language is
    known. Always sorted by (-share, name) so the result is deterministic.
    """
    shares: dict[str, float] = {}
    if repo.languages:
        total = sum(repo.languages.values())
        if total > 0:
            for lang in sorted(
                repo.languages, key=lambda lng: (-repo.languages[lng], lng)
            ):
                count = repo.languages[lang]
                if count > 0:
                    shares[lang] = count / total
    elif repo.primary_language:
        shares[repo.primary_language] = 1.0
    return shares


@dataclass(frozen=True)
class DomainAggregate:
    """Aggregated domain evidence across a developer's repositories."""

    repository_count: int
    repository_names: list[str]


def aggregate_repository_domains(
    repo_domains: list[tuple[str, list[str]]],
) -> dict[str, DomainAggregate]:
    """Aggregate per-repository domain lists into a developer-level profile.

    ``repo_domains`` is a list of ``(repo_full_name, domain_list)`` pairs.
    """
    aggregated: dict[str, list[str]] = {}
    for full_name, domains in repo_domains:
        for domain in domains:
            aggregated.setdefault(domain, []).append(full_name)
    return {
        domain: DomainAggregate(
            repository_count=len(names), repository_names=names
        )
        for domain, names in sorted(
            aggregated.items(), key=lambda kv: (-len(kv[1]), kv[0])
        )
    }