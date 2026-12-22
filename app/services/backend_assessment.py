"""M2.1 Backend/API Engineering evidence assessment (deterministic rules).

Reads the M1.5 deep-sync records of the signed-in developer's own partition
(``owner_id == developer_id == current user``) and explains which of them are
evidence of Backend/API engineering work, how well supported each signal is,
and what the records cannot show. Nothing is written; no ingested evidence is
copied anywhere. The same records always give the same answer.

Evidence principles:

* Direct implementation evidence (changed files of the developer's own
  commits) outranks a manifest declaring a dependency. A dependency alone is
  only *observed*.
* Commit counts, line counts, popularity and activity frequency are never
  used as a measure. Strength counts distinct ``(repository, path)`` pairs
  and distinct ``(repository, sha)`` commits.
* Only the developer's own commits are stored, so nothing about other
  contributors' work is attributed to them. Every evidence item says whether
  it was *authored*, *reviewed* or merely *observed*.
* Evidence identity always includes the repository; the same SHA in two
  repositories (a fork) is two items, and forks cannot double a signal.
* Strength is ``limited`` / ``moderate`` / ``strong`` / ``insufficient``: how
  well the stored records support a signal, never a proficiency level.

The pure part (``classify_path``, ``commit_exclusion``, ``assess``) takes
plain records and is tested without a database; ``build_backend_assessment``
loads the records and the stream-specific coverage.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    FILES_COMPLETE,
    FILES_EXCLUDED,
    FILES_NOT_APPLICABLE,
    FILES_PENDING,
    FILES_UNAVAILABLE,
    JOB_KIND_DEEP,
    PARSE_PARSED,
    PARSE_PRESENCE_ONLY,
    REVIEWS_COMPLETE,
    REVIEWS_PENDING,
    REVIEWS_UNAVAILABLE,
    Commit,
    CommitFile,
    Developer,
    ManifestDependency,
    PullRequest,
    PullRequestHead,
    PullRequestReview,
    Repository,
    RepositoryManifest,
    RepositorySyncState,
    SyncJob,
)
from app.services.deep.coverage import repository_commit_coverage

RULES_VERSION = "m2.6-backend-5"

# Per-signal evidence list cap (totals are always reported in full).
EVIDENCE_CAP = 50
EXCLUDED_CAP = 100
# Records of each exclusion reason that are listed whatever their age.
EXCLUDED_MIN_PER_REASON = 5
UNCLASSIFIED_CAP = 100

STRENGTH_STRONG = "strong"
STRENGTH_MODERATE = "moderate"
STRENGTH_LIMITED = "limited"
STRENGTH_INSUFFICIENT = "insufficient"
_STRENGTH_ORDER = {
    STRENGTH_INSUFFICIENT: 0,
    STRENGTH_LIMITED: 1,
    STRENGTH_MODERATE: 2,
    STRENGTH_STRONG: 3,
}

# Thresholds (distinct (repository, path) pairs; distinct (repository, sha)).
MODERATE_MIN_PATHS = 3
MODERATE_MIN_COMMITS = 2
STRONG_MIN_INDEPENDENT_REPOSITORIES = 2

LEVEL_OBSERVED = "observed_dependency"
LEVEL_AUTHORED_MANIFEST = "authored_manifest_change"
LEVEL_CORROBORATED = "corroborated_usage"
_LEVEL_ORDER = {LEVEL_OBSERVED: 0, LEVEL_AUTHORED_MANIFEST: 1, LEVEL_CORROBORATED: 2}

RELATION_AUTHORED = "authored"
RELATION_REVIEWED = "reviewed"
RELATION_OBSERVED = "observed"

CATEGORY_API = "api"
CATEGORY_PERSISTENCE = "persistence"
CATEGORY_TESTING = "testing"
IMPLEMENTATION_CATEGORIES = (CATEGORY_API, CATEGORY_PERSISTENCE, CATEGORY_TESTING)

KIND_WEB = "web_framework"
KIND_API_TOOLING = "api_tooling"
KIND_ORM = "orm"
KIND_MIGRATIONS = "migrations"
KIND_DB_DRIVER = "db_driver"
KIND_TEST = "test_framework"
# Which dependency kinds support classifying a path into a category.
CATEGORY_SUPPORT_KINDS = {
    CATEGORY_API: frozenset({KIND_WEB, KIND_API_TOOLING}),
    CATEGORY_PERSISTENCE: frozenset({KIND_ORM, KIND_MIGRATIONS, KIND_DB_DRIVER}),
    CATEGORY_TESTING: frozenset({KIND_TEST}),
}
BACKEND_KINDS = frozenset(
    {KIND_WEB, KIND_API_TOOLING, KIND_ORM, KIND_MIGRATIONS, KIND_DB_DRIVER}
)

# Review states that are a review the developer submitted.
REVIEW_STATES_COUNTED = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# ------------------------------------------------------------------ records


@dataclass(frozen=True)
class RepoRec:
    id: int
    full_name: str
    html_url: str | None = None
    is_private: bool = False
    is_fork: bool = False
    name_superseded: bool = False


@dataclass(frozen=True)
class CommitRec:
    repository_id: int
    sha: str
    committed_at: datetime
    parent_shas: tuple[str, ...] | None
    author_github_id: int | None
    html_url: str | None = None
    files_status: str = FILES_COMPLETE


@dataclass(frozen=True)
class FileRec:
    repository_id: int
    sha: str
    path: str
    status: str
    additions: int | None = None
    deletions: int | None = None
    is_binary: bool | None = None
    previous_path: str | None = None


@dataclass(frozen=True)
class ManifestRec:
    id: int
    repository_id: int
    path: str
    manifest_type: str
    parse_status: str
    commit_sha: str


@dataclass(frozen=True)
class DepRec:
    manifest_id: int
    repository_id: int
    ecosystem: str
    name: str
    scope: str = "dependencies"


@dataclass(frozen=True)
class PullRec:
    repository_id: int
    number: int
    title: str
    developer_authored: bool
    state: str
    created_at: datetime
    merged_at: datetime | None
    head_shas: tuple[str, ...] = ()
    author_login: str | None = None


@dataclass(frozen=True)
class ReviewRec:
    repository_id: int
    pull_number: int
    github_id: int
    state: str
    submitted_at: datetime | None
    pull_title: str = ""
    pull_author_login: str | None = None
    pull_developer_authored: bool = False


@dataclass
class Inputs:
    developer_github_id: int | None
    repositories: list[RepoRec] = field(default_factory=list)
    commits: list[CommitRec] = field(default_factory=list)
    files: list[FileRec] = field(default_factory=list)
    manifests: list[ManifestRec] = field(default_factory=list)
    dependencies: list[DepRec] = field(default_factory=list)
    pulls: list[PullRec] = field(default_factory=list)
    reviews: list[ReviewRec] = field(default_factory=list)


# ------------------------------------------------------------ path rules

# Directories whose contents are vendored, generated or build output.
EXCLUDED_DIRS = frozenset(
    {
        "node_modules",
        "vendor",
        "third_party",
        "third-party",
        "dist",
        "build",
        ".venv",
        "venv",
        "site-packages",
        "__pycache__",
        ".next",
        "bower_components",
        "target",
        "coverage",
        ".tox",
        ".mypy_cache",
    }
)
LOCK_FILES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "poetry.lock",
        "pipfile.lock",
        "cargo.lock",
        "go.sum",
        "composer.lock",
        "gemfile.lock",
        "uv.lock",
        "npm-shrinkwrap.json",
    }
)
GENERATED_SUFFIXES = (".min.js", ".min.css", "_pb2.py", "_pb2_grpc.py", ".pb.go")
# Directories that hold frontend code (no backend classification).
FRONTEND_DIRS = frozenset({"frontend", "client", "components", "public", "static"})

# Language family of a backend source file, by extension.
FAMILY_BY_EXTENSION = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".ts": "node",
    ".go": "go",
    ".java": "jvm",
    ".kt": "jvm",
    ".scala": "jvm",
    ".rb": "ruby",
    ".php": "php",
    ".rs": "rust",
    ".cs": "dotnet",
}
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

API_DIRS = frozenset(
    {
        "routes",
        "routers",
        "router",
        "controllers",
        "controller",
        "endpoints",
        "resolvers",
    }
)
# Generic directory names that API clients, CLIs and event code use too: they
# count only with a matching dependency in the file's nearest manifest scope.
GENERIC_API_DIRS = frozenset({"api", "apis", "handlers"})
API_FILENAMES = frozenset(
    {
        "urls.py",
        "views.py",
        "routes.py",
        "router.py",
        "routers.py",
        "api.py",
        "endpoints.py",
        "handlers.py",
        "routes.rb",
    }
)
API_NAME_RE = re.compile(
    r"(controller\.(java|kt|cs|php|ts|js)$)|(\.(controller|routes?|resolver)"
    r"\.(ts|js)$)|(handlers?\.go$)",
)
OPENAPI_RE = re.compile(r"(^|/)(openapi|swagger)[^/]*\.(ya?ml|json)$")
# Schema files that clients use as much as servers (gated, like generic dirs).
SCHEMA_FILE_RE = re.compile(r"\.(proto|graphql|gql)$")
API_SPEC_RE = re.compile(
    r"(^|/)(openapi|swagger)[^/]*\.(ya?ml|json)$|\.(proto|graphql|gql)$"
)

PERSISTENCE_DIRS = frozenset(
    {
        "migrations",
        "migration",
        "alembic",
        "entities",
        "entity",
        "repositories",
        "repository",
        "dao",
        "db",
        "database",
        "prisma",
    }
)
PERSISTENCE_FILENAMES = frozenset(
    {"database.py", "db.py", "schema.prisma", "alembic.ini"}
)
# ``models`` is also how ML, data and UI code name their modules: gated.
GENERIC_PERSISTENCE_DIRS = frozenset({"models"})
GENERIC_PERSISTENCE_FILENAMES = frozenset({"models.py"})
PERSISTENCE_NAME_RE = re.compile(
    r"(\.(entity|model)\.(ts|js)$)|(^(ormconfig|knexfile)\.)"
)
# Class-name suffixes, matched on the original-case name: UserRepository.java
# but not Identity.java.
PERSISTENCE_CLASS_NAME_RE = re.compile(r"(Repository|Entity|Dao|DAO)\.(java|kt|cs)$")

TEST_NAME_RE = re.compile(
    r"(^test_.*\.py$)|(_test\.py$)|(^conftest\.py$)|(_test\.go$)"
    r"|(\.(test|spec)\.(ts|js|mjs|cjs)$)|(_spec\.rb$)|(_test\.rb$)"
)
# Class-name suffixes, matched on the original-case name: UserTest.java,
# UserIT.kt, UserTest.php, UserTests.cs, but not Audit.java, Unit.kt or
# Latest.php.
TEST_CLASS_NAME_RE = re.compile(r"((Tests?|IT)\.(java|kt)$)|(Test\.php$)|(Tests\.cs$)")
TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec"})


@dataclass(frozen=True)
class PathClass:
    family: str | None  # language family, NEUTRAL, or None (not backend)
    categories: frozenset[str]
    rules: tuple[str, ...]  # rule ids, in a fixed order
    excluded_reason: str | None = None
    # Categories matched only by generic conventions (need a dependency).
    generic_categories: frozenset[str] = frozenset()


def _split(path: str) -> tuple[list[str], str]:
    parts = path.split("/")
    return parts[:-1], parts[-1]


def path_family(path: str) -> str | None:
    directories, name = _split(path)
    lower = name.lower()
    if API_SPEC_RE.search(path.lower()) or lower.endswith(".sql"):
        return NEUTRAL
    if lower == "schema.prisma":
        return NEUTRAL
    for ext, family in FAMILY_BY_EXTENSION.items():
        if lower.endswith(ext):
            return family
    return None


def classify_path(path: str) -> PathClass:
    """Backend categories of a repository path, by path conventions only.

    A path says what a file is *likely* for; the file's contents are never
    stored, so a classification is a convention match, not a proof.
    """
    directories, name = _split(path)
    lower_dirs = [d.lower() for d in directories]
    lower = name.lower()
    if (
        set(lower_dirs) & EXCLUDED_DIRS
        or lower in LOCK_FILES
        or lower.endswith(GENERATED_SUFFIXES)
    ):
        return PathClass(None, frozenset(), (), "vendored_or_generated")
    family = path_family(path)
    if family is None or set(lower_dirs) & FRONTEND_DIRS:
        return PathClass(None, frozenset(), ())
    dirset = set(lower_dirs)
    categories: set[str] = set()
    rules: list[str] = []

    is_test = family != NEUTRAL and (
        bool(TEST_NAME_RE.search(lower))
        or bool(TEST_CLASS_NAME_RE.search(name))
        or bool(dirset & TEST_DIRS)
        or "/src/test/" in f"/{path}"
    )
    if is_test:
        # A test file is testing evidence only, whatever directory it is in.
        categories.add(CATEGORY_TESTING)
        rules.append("testing:test_file_convention")
        return PathClass(family, frozenset(categories), tuple(rules))

    if family == NEUTRAL:
        if OPENAPI_RE.search(path.lower()):
            categories.add(CATEGORY_API)
            rules.append("api:openapi_definition")
        elif SCHEMA_FILE_RE.search(lower):
            categories.add(CATEGORY_API)
            rules.append("api:generic_schema_file")
        if lower == "schema.prisma":
            categories.add(CATEGORY_PERSISTENCE)
            rules.append("persistence:prisma_schema")
        elif lower.endswith(".sql"):
            categories.add(CATEGORY_PERSISTENCE)
            rules.append("persistence:generic_sql_file")
        return _path_class(family, categories, rules)

    if dirset & API_DIRS:
        categories.add(CATEGORY_API)
        rules.append("api:api_directory")
    if dirset & GENERIC_API_DIRS:
        categories.add(CATEGORY_API)
        rules.append("api:generic_api_directory")
    if lower in API_FILENAMES or API_NAME_RE.search(lower):
        categories.add(CATEGORY_API)
        rules.append("api:api_filename")
    if dirset & PERSISTENCE_DIRS:
        categories.add(CATEGORY_PERSISTENCE)
        rules.append("persistence:persistence_directory")
    if (
        lower in PERSISTENCE_FILENAMES
        or PERSISTENCE_NAME_RE.search(lower)
        or PERSISTENCE_CLASS_NAME_RE.search(name)
    ):
        categories.add(CATEGORY_PERSISTENCE)
        rules.append("persistence:persistence_filename")
    if dirset & GENERIC_PERSISTENCE_DIRS or lower in GENERIC_PERSISTENCE_FILENAMES:
        categories.add(CATEGORY_PERSISTENCE)
        rules.append("persistence:generic_models")
    return _path_class(family, categories, rules)


# Unclassified candidates: files that may be backend work but that no rule can
# credit. They are reported only, and never reach a signal, a metric, a
# strength, a technology or ownership.
SERVER_DIRS = frozenset({"backend", "server"})
# File names that usually start a server, by language family.
ENTRY_POINT_RES = {
    "python": re.compile(r"^(main|app|server|wsgi|asgi|manage)\.py$"),
    "node": re.compile(r"^server\.(js|mjs|cjs|ts)$"),
}
# Names browser code uses as much as servers do: an entry point only in a
# server directory or right beside the manifest.
AMBIGUOUS_NODE_ENTRY_RE = re.compile(r"^(app|main|index)\.(js|mjs|cjs|ts)$")
# Tooling configuration, type declarations and packaging, not application code.
NOT_APPLICATION_RE = re.compile(
    r"\.config\.(js|mjs|cjs|ts)$|\.d\.ts$|^__init__\.py$|^setup\.py$"
)
UNCLASSIFIED_ENTRY_POINT = "entry_point_not_classified"
UNCLASSIFIED_DIRECTORY = "backend_directory_not_classified"
UNCLASSIFIED_NO_DEPENDENCY = "backend_directory_without_dependency"
UNCLASSIFIED_TEST = "test_without_backend_scope"
# Listing order: the best-supported candidates first.
UNCLASSIFIED_DETAILS = {
    UNCLASSIFIED_ENTRY_POINT: (
        "May be backend work: a server entry-point file name, and the nearest "
        "manifest declares a web framework. No rule says what the file does, "
        "so it is not counted."
    ),
    UNCLASSIFIED_DIRECTORY: (
        "May be backend work: in a backend or server directory whose nearest "
        "manifest declares a backend dependency, but no rule recognises the "
        "path, so it is not counted."
    ),
    UNCLASSIFIED_NO_DEPENDENCY: (
        "Uncertain: in a backend or server directory, but no manifest in its "
        "scope declares a backend dependency for its language. It may be code "
        "that a frontend imports, so it is not counted."
    ),
    UNCLASSIFIED_TEST: (
        "Uncertain: a test in a backend or server directory, but its scope has "
        "no recognised backend dependency, so it is not counted as backend "
        "testing."
    ),
}


def unclassified_reason(
    path: str, pclass: PathClass, scope: Scope | None, kinds: set[str]
) -> str | None:
    """Why an uncredited path is worth reporting, or None to leave it out.

    A backend dependency alone is not enough (every file of the project would
    be listed); neither is a directory name taken as proof of backend work.
    """
    if pclass.excluded_reason or pclass.family in (None, NEUTRAL):
        return None
    directories, name = _split(path)
    lower = name.lower()
    if NOT_APPLICATION_RE.search(lower):
        return None
    in_server_dir = bool({d.lower() for d in directories} & SERVER_DIRS)
    if CATEGORY_TESTING in pclass.categories:
        return UNCLASSIFIED_TEST if in_server_dir else None
    entry_re = ENTRY_POINT_RES.get(pclass.family)
    entry = entry_re is not None and bool(entry_re.search(lower))
    if pclass.family == "node" and AMBIGUOUS_NODE_ENTRY_RE.search(lower):
        entry = in_server_dir or (
            scope is not None and tuple(directories) == scope.directory
        )
    if entry and kinds & CATEGORY_SUPPORT_KINDS[CATEGORY_API]:
        return UNCLASSIFIED_ENTRY_POINT
    if not in_server_dir:
        return None
    return (
        UNCLASSIFIED_DIRECTORY if kinds & BACKEND_KINDS else UNCLASSIFIED_NO_DEPENDENCY
    )


# Rules matched by generic conventions. A category supported only by these
# counts only when the file's nearest manifest scope declares a dependency of
# a kind that supports the category (CATEGORY_SUPPORT_KINDS).
GENERIC_RULES = frozenset(
    {
        "api:generic_api_directory",
        "api:generic_schema_file",
        "persistence:generic_models",
        "persistence:generic_sql_file",
    }
)


def _path_class(family: str, categories: set[str], rules: list[str]) -> PathClass:
    generic = frozenset(
        category
        for category in categories
        if all(r in GENERIC_RULES for r in rules if r.split(":")[0] == category)
    )
    return PathClass(family, frozenset(categories), tuple(rules), None, generic)


RULE_EXPLANATIONS = {
    "api:api_directory": (
        "Backend source file in a directory conventionally used for request "
        "handling (routes, routers, controllers, endpoints, resolvers)."
    ),
    "api:api_filename": (
        "File name conventionally used for routing or request handlers "
        "(e.g. urls.py, views.py, routes.py, *Controller.java, *.controller.ts)."
    ),
    "api:generic_api_directory": (
        "Backend source file in a generic api, apis or handlers directory. "
        "Counted only because the file's nearest manifest declares a web "
        "framework or API library."
    ),
    "api:openapi_definition": "OpenAPI/Swagger API definition.",
    "api:generic_schema_file": (
        "Protobuf or GraphQL schema file. Counted only because the nearest "
        "manifest declares a web framework or API library."
    ),
    "persistence:persistence_directory": (
        "Backend source file in a directory conventionally used for data "
        "access or schema changes (migrations, alembic, entities, "
        "repositories, db)."
    ),
    "persistence:persistence_filename": (
        "File name conventionally used for data models or database access "
        "(e.g. database.py, *Repository.java, *.entity.ts)."
    ),
    "persistence:prisma_schema": "Prisma schema.",
    "persistence:generic_sql_file": (
        "SQL file. Counted only because the nearest manifest declares an ORM, "
        "migration tool or database driver."
    ),
    "persistence:generic_models": (
        "Backend source file named or placed as models (models.py, models/). "
        "Counted only because the nearest manifest declares an ORM, migration "
        "tool or database driver."
    ),
    "testing:test_file_convention": (
        "Test file by naming or directory convention (e.g. test_*.py, "
        "*_test.go, *.test.ts, src/test/)."
    ),
    "manifest:authored_change": (
        "You authored a change to this dependency manifest. Patches are not "
        "stored, so which lines or dependencies you changed is unknown."
    ),
}


# ------------------------------------------------------ dependency catalogue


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


def _t(
    key: str,
    label: str,
    kind: str,
    ecosystems: Iterable[str],
    names: Iterable[str],
    *,
    prefixes: tuple[str, ...] = (),
    usage: str | None = None,
    usage_explanation: str | None = None,
) -> Technology:
    return Technology(
        key=key,
        label=label,
        kind=kind,
        ecosystems=frozenset(ecosystems),
        names=frozenset(names),
        prefixes=prefixes,
        usage=re.compile(usage) if usage else None,
        usage_explanation=usage_explanation,
    )


PY = ("pypi", "conda")
TECHNOLOGIES: tuple[Technology, ...] = (
    # Python
    _t("fastapi", "FastAPI", KIND_WEB, PY, ["fastapi"]),
    _t(
        "django",
        "Django",
        KIND_WEB,
        PY,
        ["django"],
        usage=r"(^|/)urls\.py$|(^|/)migrations/\d{4}_[^/]*\.py$",
        usage_explanation="Django URL configuration or numbered migration.",
    ),
    _t("flask", "Flask", KIND_WEB, PY, ["flask"]),
    _t("starlette", "Starlette", KIND_WEB, PY, ["starlette"]),
    _t("tornado", "Tornado", KIND_WEB, PY, ["tornado"]),
    _t("falcon", "Falcon", KIND_WEB, PY, ["falcon"]),
    _t("sanic", "Sanic", KIND_WEB, PY, ["sanic"]),
    _t("litestar", "Litestar", KIND_WEB, PY, ["litestar"]),
    _t(
        "drf",
        "Django REST framework",
        KIND_API_TOOLING,
        PY,
        ["djangorestframework"],
        usage=r"(^|/)serializers\.py$",
        usage_explanation="Django REST framework serializers module.",
    ),
    _t("sqlalchemy", "SQLAlchemy", KIND_ORM, PY, ["sqlalchemy", "sqlmodel"]),
    _t("peewee", "Peewee", KIND_ORM, PY, ["peewee"]),
    _t("tortoise", "Tortoise ORM", KIND_ORM, PY, ["tortoise-orm"]),
    _t(
        "alembic",
        "Alembic",
        KIND_MIGRATIONS,
        PY,
        ["alembic"],
        usage=r"(^|/)alembic\.ini$|(^|/)(alembic|migrations)/(env\.py|versions/[^/]+\.py)$",
        usage_explanation="Alembic configuration, environment or revision file.",
    ),
    _t(
        "psycopg",
        "psycopg / asyncpg",
        KIND_DB_DRIVER,
        PY,
        [
            "psycopg",
            "psycopg2",
            "psycopg2-binary",
            "asyncpg",
            "pymysql",
            "mysqlclient",
            "aiosqlite",
        ],
    ),
    _t(
        "pytest",
        "pytest",
        KIND_TEST,
        PY,
        ["pytest"],
        usage=r"(^|/)conftest\.py$|(^|/)pytest\.ini$",
        usage_explanation="pytest configuration or fixture module (conftest.py).",
    ),
    # Node
    _t("express", "Express", KIND_WEB, ["npm"], ["express"]),
    _t("fastify", "Fastify", KIND_WEB, ["npm"], ["fastify"]),
    _t("koa", "Koa", KIND_WEB, ["npm"], ["koa"]),
    _t("hapi", "hapi", KIND_WEB, ["npm"], ["@hapi/hapi"]),
    _t("hono", "Hono", KIND_WEB, ["npm"], ["hono"]),
    _t(
        "nestjs",
        "NestJS",
        KIND_WEB,
        ["npm"],
        ["@nestjs/core"],
        usage=r"\.(controller|module)\.ts$",
        usage_explanation="NestJS controller or module file.",
    ),
    _t(
        "apollo",
        "Apollo Server",
        KIND_API_TOOLING,
        ["npm"],
        ["@apollo/server", "apollo-server", "apollo-server-express"],
        usage=r"\.(graphql|gql)$",
        usage_explanation="GraphQL schema file.",
    ),
    _t(
        "prisma",
        "Prisma",
        KIND_ORM,
        ["npm"],
        ["prisma", "@prisma/client"],
        usage=r"(^|/)schema\.prisma$|(^|/)prisma/migrations/",
        usage_explanation="Prisma schema or Prisma migration.",
    ),
    _t(
        "typeorm",
        "TypeORM",
        KIND_ORM,
        ["npm"],
        ["typeorm"],
        usage=r"\.entity\.(ts|js)$|(^|/)ormconfig\.",
        usage_explanation="TypeORM entity or ormconfig file.",
    ),
    _t(
        "sequelize",
        "Sequelize",
        KIND_ORM,
        ["npm"],
        ["sequelize"],
        usage=r"(^|/)\.sequelizerc$",
        usage_explanation="Sequelize CLI configuration.",
    ),
    _t(
        "knex",
        "Knex",
        KIND_MIGRATIONS,
        ["npm"],
        ["knex"],
        usage=r"(^|/)knexfile\.(js|ts)$",
        usage_explanation="Knex configuration file.",
    ),
    _t("mongoose", "Mongoose", KIND_ORM, ["npm"], ["mongoose"]),
    _t("node-pg", "node-postgres / mysql2", KIND_DB_DRIVER, ["npm"], ["pg", "mysql2"]),
    _t(
        "jest",
        "Jest",
        KIND_TEST,
        ["npm"],
        ["jest"],
        usage=r"(^|/)jest\.config\.[^/]+$",
        usage_explanation="Jest configuration file.",
    ),
    _t(
        "vitest",
        "Vitest",
        KIND_TEST,
        ["npm"],
        ["vitest"],
        usage=r"(^|/)vitest\.config\.[^/]+$",
        usage_explanation="Vitest configuration file.",
    ),
    _t(
        "mocha",
        "Mocha",
        KIND_TEST,
        ["npm"],
        ["mocha"],
        usage=r"(^|/)\.mocharc(\.[^/]+)?$",
        usage_explanation="Mocha configuration file.",
    ),
    _t("supertest", "SuperTest", KIND_TEST, ["npm"], ["supertest"]),
    # Go
    _t("gin", "Gin", KIND_WEB, ["go"], [], prefixes=("github.com/gin-gonic/gin",)),
    _t("echo", "Echo", KIND_WEB, ["go"], [], prefixes=("github.com/labstack/echo",)),
    _t("chi", "chi", KIND_WEB, ["go"], [], prefixes=("github.com/go-chi/chi",)),
    _t("fiber", "Fiber", KIND_WEB, ["go"], [], prefixes=("github.com/gofiber/fiber",)),
    _t("gorm", "GORM", KIND_ORM, ["go"], [], prefixes=("gorm.io/gorm",)),
    _t(
        "go-pg-driver",
        "pgx / pq",
        KIND_DB_DRIVER,
        ["go"],
        [],
        prefixes=("github.com/jackc/pgx", "github.com/lib/pq"),
    ),
    _t(
        "golang-migrate",
        "golang-migrate",
        KIND_MIGRATIONS,
        ["go"],
        [],
        prefixes=("github.com/golang-migrate/migrate",),
        usage=r"(^|/)migrations/[^/]+\.(up|down)\.sql$",
        usage_explanation="golang-migrate up/down migration file.",
    ),
    _t(
        "testify",
        "testify",
        KIND_TEST,
        ["go"],
        [],
        prefixes=("github.com/stretchr/testify",),
    ),
    # JVM (Maven names are groupId:artifactId)
    _t(
        "spring-web",
        "Spring Boot (web)",
        KIND_WEB,
        ["maven"],
        [
            "org.springframework.boot:spring-boot-starter-web",
            "org.springframework.boot:spring-boot-starter-webflux",
        ],
        usage=r"Controller\.(java|kt)$",
        usage_explanation="Spring controller class by naming convention.",
    ),
    _t(
        "spring-data-jpa",
        "Spring Data JPA",
        KIND_ORM,
        ["maven"],
        ["org.springframework.boot:spring-boot-starter-data-jpa"],
        usage=r"Repository\.(java|kt)$",
        usage_explanation="Spring Data repository interface by naming convention.",
    ),
    _t(
        "hibernate",
        "Hibernate",
        KIND_ORM,
        ["maven"],
        ["org.hibernate:hibernate-core", "org.hibernate.orm:hibernate-core"],
    ),
    _t(
        "flyway",
        "Flyway",
        KIND_MIGRATIONS,
        ["maven"],
        ["org.flywaydb:flyway-core"],
        usage=r"(^|/)db/migration/V[^/]*__[^/]+\.sql$",
        usage_explanation="Flyway versioned migration (V<n>__name.sql).",
    ),
    _t(
        "junit",
        "JUnit",
        KIND_TEST,
        ["maven"],
        [
            "junit:junit",
            "org.junit.jupiter:junit-jupiter",
            "org.junit.jupiter:junit-jupiter-api",
        ],
        usage=r"(^|/)src/test/.+\.(java|kt)$",
        usage_explanation="Test source under src/test/.",
    ),
    # PHP
    _t(
        "laravel",
        "Laravel",
        KIND_WEB,
        ["packagist"],
        ["laravel/framework"],
        usage=r"(^|/)routes/(api|web)\.php$|(^|/)database/migrations/[^/]+\.php$",
        usage_explanation="Laravel route file or migration.",
    ),
    _t("symfony", "Symfony", KIND_WEB, ["packagist"], ["symfony/framework-bundle"]),
    _t(
        "phpunit",
        "PHPUnit",
        KIND_TEST,
        ["packagist"],
        ["phpunit/phpunit"],
        usage=r"(^|/)phpunit\.xml(\.dist)?$",
        usage_explanation="PHPUnit configuration file.",
    ),
    # Rust
    _t("axum", "axum", KIND_WEB, ["cargo"], ["axum"]),
    _t("actix-web", "Actix Web", KIND_WEB, ["cargo"], ["actix-web"]),
    _t("rocket", "Rocket", KIND_WEB, ["cargo"], ["rocket"]),
    _t(
        "diesel",
        "Diesel",
        KIND_ORM,
        ["cargo"],
        ["diesel"],
        usage=r"(^|/)diesel\.toml$",
        usage_explanation="Diesel configuration file.",
    ),
    _t("sqlx", "SQLx", KIND_DB_DRIVER, ["cargo"], ["sqlx"]),
    _t("sea-orm", "SeaORM", KIND_ORM, ["cargo"], ["sea-orm"]),
)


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


_TECHNOLOGY_INDEX = TechnologyIndex(TECHNOLOGIES)


def match_technology(ecosystem: str, name: str) -> Technology | None:
    return _TECHNOLOGY_INDEX.match(ecosystem, name)


# -------------------------------------------------------- commit exclusion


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


# ------------------------------------------------------ pull-request commits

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


# ------------------------------------------------------------ manifest scope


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


# --------------------------------------------------------------- evidence ids


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()  # noqa: S324 - id only


def file_evidence_id(repository_id: int, sha: str, path: str) -> str:
    return f"file:{repository_id}:{sha}:{_md5(path)}"


def commit_evidence_id(repository_id: int, sha: str) -> str:
    return f"commit:{repository_id}:{sha}"


def dependency_evidence_id(dep: DepRec) -> str:
    return f"dep:{dep.repository_id}:{dep.manifest_id}:{dep.ecosystem}:{dep.name}"


def pull_evidence_id(repository_id: int, number: int) -> str:
    return f"pr:{repository_id}:{number}"


def review_evidence_id(repository_id: int, github_id: int) -> str:
    return f"review:{repository_id}:{github_id}"


# ------------------------------------------------------------------ assess

CANNOT_INFER = {
    "frameworks": [
        "Proficiency or depth with any technology.",
        "Who added a dependency (manifest patches are not stored).",
        "Whether a declared dependency is actually imported or used.",
    ],
    CATEGORY_API: [
        "API design quality, correctness or scale.",
        "What the code does: file contents and patches are not stored; "
        "classification uses path conventions only.",
        "Work outside the covered repositories, branches and period.",
    ],
    CATEGORY_PERSISTENCE: [
        "Database design quality, data volume or query performance.",
        "Which database is used in production.",
        "What the code does: classification uses path conventions only.",
    ],
    CATEGORY_TESTING: [
        "Test quality, coverage or whether tests pass.",
        "Whether the tests exercise backend behaviour: path conventions only.",
    ],
    "pull_requests": [
        "Which files a pull request changed (pull-request files are not ingested).",
        "Backend relevance of pull requests you reviewed (other authors' "
        "commits are not ingested).",
        "Review depth or content (review text is never stored).",
    ],
    "ownership": [
        "Your share of a repository: other contributors' commits are not ingested.",
        "Whether you designed or maintain a component.",
    ],
}

SIGNAL_TITLES = {
    "frameworks": "Backend frameworks and technologies",
    CATEGORY_API: "API implementation",
    CATEGORY_PERSISTENCE: "Database and persistence implementation",
    CATEGORY_TESTING: "Backend testing",
    "pull_requests": "Pull requests and reviews",
    "ownership": "Contribution ownership and attribution",
}

SIGNAL_STREAMS = {
    "frameworks": ("manifests", "changed_files", "commits"),
    CATEGORY_API: ("commits", "changed_files", "manifests"),
    CATEGORY_PERSISTENCE: ("commits", "changed_files", "manifests"),
    CATEGORY_TESTING: ("commits", "changed_files", "manifests"),
    "pull_requests": ("pulls", "reviews", "commits"),
    "ownership": ("commits", "changed_files"),
}


def _sort_key_time(ts: datetime | None) -> float:
    return -ts.timestamp() if ts is not None else float("inf")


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


def assess(inputs: Inputs) -> dict[str, Any]:
    """The assessment of one developer's records (pure, deterministic)."""
    repos = {r.id: r for r in inputs.repositories}
    commits = {(c.repository_id, c.sha): c for c in inputs.commits}
    manifests = {m.id: m for m in inputs.manifests}
    resolver = ScopeResolver(inputs.manifests)
    deps_by_manifest: dict[int, list[DepRec]] = defaultdict(list)
    for d in inputs.dependencies:
        if d.manifest_id in manifests:
            deps_by_manifest[d.manifest_id].append(d)

    def repo_name(repository_id: int) -> str:
        r = repos.get(repository_id)
        return r.full_name if r else f"repository {repository_id}"

    def commit_url(repository_id: int, sha: str) -> str | None:
        c = commits.get((repository_id, sha))
        if c is not None and c.html_url:
            return c.html_url
        return f"https://github.com/{repo_name(repository_id)}/commit/{sha}"

    evidence: dict[str, dict[str, Any]] = {}
    excluded: dict[str, dict[str, Any]] = {}
    excluded_counts: dict[str, int] = defaultdict(int)

    def exclude(item_id: str, **values: Any) -> None:
        if item_id not in excluded:
            excluded[item_id] = {"id": item_id, **values}
            excluded_counts[values["reason"]] += 1

    # Same SHA in several repositories (forks, mirrors): cross-reference.
    repos_by_sha: dict[str, set[int]] = defaultdict(set)
    for c in inputs.commits:
        repos_by_sha[c.sha].add(c.repository_id)

    # Commit-level exclusions.
    commit_excl: dict[tuple[int, str], tuple[str, str]] = {}
    for c in inputs.commits:
        reason = commit_exclusion(c, inputs.developer_github_id)
        if reason is not None:
            commit_excl[(c.repository_id, c.sha)] = reason

    manifest_paths: dict[tuple[int, str], list[ManifestRec]] = defaultdict(list)
    for m in inputs.manifests:
        manifest_paths[(m.repository_id, m.path)].append(m)

    # ---- changed files -> qualifying implementation evidence
    # (category -> repository -> path -> list of (sha, committed_at, id))
    qualifying: list[tuple[FileRec, CommitRec, PathClass, Scope | None]] = []
    manifest_changes: dict[int, list[str]] = defaultdict(list)  # manifest -> ids
    for f in inputs.files:
        c = commits.get((f.repository_id, f.sha))
        if c is None:
            continue
        pclass = classify_path(f.path)
        touched_manifests = manifest_paths.get((f.repository_id, f.path), []) + (
            manifest_paths.get((f.repository_id, f.previous_path), [])
            if f.previous_path
            else []
        )
        relevant = bool(pclass.categories) or bool(touched_manifests)
        if not relevant:
            continue
        fid = file_evidence_id(f.repository_id, f.sha, f.path)
        cexcl = commit_excl.get((f.repository_id, f.sha))
        if cexcl is not None:
            exclude(
                commit_evidence_id(f.repository_id, f.sha),
                type="commit",
                repository=repo_name(f.repository_id),
                sha=f.sha,
                path=None,
                reason=cexcl[0],
                detail=cexcl[1],
                url=commit_url(f.repository_id, f.sha),
                committed_at=c.committed_at,
            )
            continue
        reason = pclass.excluded_reason or file_exclusion(f)
        if reason is not None:
            exclude(
                fid,
                type="commit_file",
                repository=repo_name(f.repository_id),
                sha=f.sha,
                path=f.path,
                reason=reason,
                detail=None,
                url=commit_url(f.repository_id, f.sha),
                committed_at=c.committed_at,
            )
            continue
        rules = list(pclass.rules)
        if touched_manifests:
            rules.append("manifest:authored_change")
            for m in touched_manifests:
                manifest_changes[m.id].append(fid)
        evidence[fid] = {
            "id": fid,
            "type": "commit_file",
            "relation": RELATION_AUTHORED,
            "repository": repo_name(f.repository_id),
            "repository_id": f.repository_id,
            "sha": f.sha,
            "path": f.path,
            "change_status": f.status,
            "occurred_at": c.committed_at,
            "url": commit_url(f.repository_id, f.sha),
            "rules": rules,
            "explanations": [RULE_EXPLANATIONS[r] for r in rules],
            "shared_sha_repositories": sorted(
                repo_name(r) for r in repos_by_sha[f.sha] if r != f.repository_id
            ),
            "number": None,
            "title": None,
            "state": None,
        }
        if pclass.categories:
            scope = resolver.resolve(f.repository_id, f.path, pclass.family or "")
            qualifying.append((f, c, pclass, scope))

    def scope_kinds(scope: Scope | None) -> set[str]:
        kinds: set[str] = set()
        if scope is None:
            return kinds
        for mid in scope.manifest_ids:
            for d in deps_by_manifest.get(mid, ()):
                tech = match_technology(d.ecosystem, d.name)
                if tech is not None:
                    kinds.add(tech.kind)
        return kinds

    # Node source files need a Node backend dependency in their own scope
    # (the same extensions are used for browser code).
    backend_scopes_with_code: set[tuple[int, tuple[str, ...]]] = set()
    entries: list[tuple[str, FileRec, CommitRec, Scope | None, bool]] = []
    # Paths already reported as evidence or as a gated exclusion.
    accounted: set[tuple[int, str]] = set()
    for f, c, pclass, scope in qualifying:
        kinds = scope_kinds(scope)
        for category in sorted(pclass.categories):
            if category == CATEGORY_TESTING:
                continue
            supported = bool(kinds & CATEGORY_SUPPORT_KINDS[category])
            if pclass.family == "node" and not supported:
                continue
            if category in pclass.generic_categories and not supported:
                exclude(
                    f"{file_evidence_id(f.repository_id, f.sha, f.path)}:{category}",
                    type="commit_file",
                    repository=repo_name(f.repository_id),
                    sha=f.sha,
                    path=f.path,
                    reason="generic_path_without_dependency",
                    detail=(
                        f"Matches only a generic {category} convention, and its "
                        "nearest manifest declares no matching dependency."
                    ),
                    url=commit_url(f.repository_id, f.sha),
                    committed_at=c.committed_at,
                )
                accounted.add((f.repository_id, f.path))
                continue
            entries.append((category, f, c, scope, supported))
            accounted.add((f.repository_id, f.path))
            # Only dependency-supported code makes a scope a backend scope
            # for tests; an unsupported convention match (an API client's
            # api.py, a db.py helper) is not enough to call its tests backend.
            if supported and scope is not None:
                backend_scopes_with_code.add((f.repository_id, scope.directory))
    for f, c, pclass, scope in qualifying:
        if CATEGORY_TESTING not in pclass.categories:
            continue
        kinds = scope_kinds(scope)
        backend_scope = bool(kinds & BACKEND_KINDS) or (
            scope is not None
            and (f.repository_id, scope.directory) in backend_scopes_with_code
        )
        if not backend_scope:
            continue  # a test outside any backend scope is not backend testing
        entries.append((CATEGORY_TESTING, f, c, scope, KIND_TEST in kinds))
        accounted.add((f.repository_id, f.path))

    # ---- implementation signals
    # Your pull requests by the commits they contain: a head they were seen
    # at, or a commit their merge brought in. Other people's never link, but
    # they count when deciding whose merge it is.
    commits_by_repo: dict[int, list[CommitRec]] = defaultdict(list)
    for c in inputs.commits:
        commits_by_repo[c.repository_id].append(c)
    pulls_by_repo: dict[int, list[PullRec]] = defaultdict(list)
    for p in inputs.pulls:
        pulls_by_repo[p.repository_id].append(p)
    pulls_by_commit: dict[tuple[int, str], list[PullRec]] = defaultdict(list)
    for rid, repo_pulls in pulls_by_repo.items():
        if not any(p.developer_authored for p in repo_pulls):
            continue
        brought_in = CommitGraph(commits_by_repo[rid]).pull_commits(repo_pulls)
        for p in repo_pulls:
            if p.developer_authored:
                for sha in {*p.head_shas, *brought_in.get(p.number, ())}:
                    pulls_by_commit[(rid, sha)].append(p)

    # A commit present in several repositories (a fork, a mirror) is counted
    # in displayed metrics and ownership once, in its canonical repository: a
    # non-fork before a fork, then by name. Evidence records stay per
    # repository, so their provenance is kept.
    canonical_repo: dict[str, int] = {
        sha_: min(
            rids,
            key=lambda r: (
                bool(repos[r].is_fork) if r in repos else True,
                repo_name(r),
                r,
            ),
        )
        for sha_, rids in repos_by_sha.items()
    }

    signals: list[dict[str, Any]] = []
    linked_pulls: dict[tuple[int, int], set[str]] = defaultdict(set)
    implementation_levels: dict[str, str] = {}
    category_evidence: dict[str, list[str]] = {}
    for category in IMPLEMENTATION_CATEGORIES:
        items = [e for e in entries if e[0] == category]
        per_repo_supported_paths: dict[int, set[str]] = defaultdict(set)
        per_repo_supported_commits: dict[int, set[str]] = defaultdict(set)
        # The first commit (by committed_at, then SHA) that touched each
        # supported path contributed it; later edits of it contribute nothing.
        first_touch: dict[tuple[int, str], tuple[datetime, str]] = {}
        ids: dict[str, datetime] = {}
        for _, f, c, _scope, supported in items:
            if supported:
                per_repo_supported_paths[f.repository_id].add(f.path)
                per_repo_supported_commits[f.repository_id].add(f.sha)
                key = (f.repository_id, f.path)
                touch = (c.committed_at, f.sha)
                if key not in first_touch or touch < first_touch[key]:
                    first_touch[key] = touch
            ids[file_evidence_id(f.repository_id, f.sha, f.path)] = c.committed_at
        contributing: dict[int, set[str]] = defaultdict(set)
        for (rid, _path), (_at, sha_) in first_touch.items():
            contributing[rid].add(sha_)
        moderate_repos = sorted(
            r
            for r in per_repo_supported_paths
            if len(per_repo_supported_paths[r]) >= MODERATE_MIN_PATHS
            and len(contributing[r]) >= MODERATE_MIN_COMMITS
        )
        # Repositories sharing a qualifying SHA (forks) are one repository.
        uf = _UnionFind()
        for r in moderate_repos:
            uf.find(r)
        for r in moderate_repos:
            for sha in per_repo_supported_commits[r]:
                for other in repos_by_sha[sha]:
                    if other in per_repo_supported_paths and other in moderate_repos:
                        uf.union(r, other)
        independent = len({uf.find(r) for r in moderate_repos})
        if not items:
            strength = STRENGTH_INSUFFICIENT
        elif independent >= STRONG_MIN_INDEPENDENT_REPOSITORIES:
            strength = STRENGTH_STRONG
        elif moderate_repos:
            strength = STRENGTH_MODERATE
        else:
            strength = STRENGTH_LIMITED
        implementation_levels[category] = strength
        # Displayed counts: each commit once, in its canonical repository.
        counted = [
            (f, supported)
            for _, f, _c, _scope, supported in items
            if canonical_repo.get(f.sha) == f.repository_id
        ]
        distinct_paths = len({(f.repository_id, f.path) for f, _ in counted})
        distinct_commits = len({f.sha for f, _ in counted})
        counted_repos = len({f.repository_id for f, _ in counted})
        supported_paths = len({(f.repository_id, f.path) for f, s_ in counted if s_})
        # Corroboration: merged authored PRs that contain a qualifying commit.
        # Shown; never raises the strength.
        corroboration: set[str] = set()
        for _, f, *_ in items:
            for p in pulls_by_commit.get((f.repository_id, f.sha), ()):
                linked_pulls[(p.repository_id, p.number)].add(category)
                if p.merged_at is not None:
                    corroboration.add(pull_evidence_id(p.repository_id, p.number))
        ordered = sorted(ids, key=lambda i: (_sort_key_time(ids[i]), i))
        category_evidence[category] = ordered
        times = sorted(ids.values())
        signals.append(
            {
                "key": category,
                "title": SIGNAL_TITLES[category],
                "strength": strength,
                "level": None,
                "summary": _implementation_summary(
                    category,
                    strength,
                    distinct_paths,
                    distinct_commits,
                    counted_repos,
                    independent,
                ),
                "why": _implementation_why(category, strength),
                "metrics": {
                    "distinct_paths": distinct_paths,
                    "distinct_commits": distinct_commits,
                    "repositories": counted_repos,
                    "dependency_supported_paths": supported_paths,
                    "independent_moderate_repositories": independent,
                },
                "period": _period(times),
                "evidence_ids": ordered[:EVIDENCE_CAP],
                "evidence_total": len(ordered),
                "corroboration_ids": sorted(corroboration),
                "streams": list(SIGNAL_STREAMS[category]),
                "caveats": [],
                "cannot_infer": CANNOT_INFER[category],
            }
        )

    # ---- technologies (three levels, per repository and manifest)
    # Technology-specific usage conventions, checked on every authored,
    # counted file (they also match files outside every category, e.g.
    # jest.config.js or .sequelizerc), in the file's nearest manifest scope.
    corroborating: dict[tuple[int, int, str], list[str]] = defaultdict(list)
    for f in inputs.files:
        if (f.repository_id, f.sha) not in commits or (
            f.repository_id,
            f.sha,
        ) in commit_excl:
            continue
        if file_exclusion(f) is not None or classify_path(f.path).excluded_reason:
            continue
        scope = resolver.resolve(
            f.repository_id, f.path, path_family(f.path) or NEUTRAL
        )
        if scope is not None:
            for mid in scope.manifest_ids:
                for d in deps_by_manifest.get(mid, ()):
                    tech = match_technology(d.ecosystem, d.name)
                    if tech is None or tech.usage is None:
                        continue
                    if not tech.usage.search(f.path):
                        continue
                    fid = file_evidence_id(f.repository_id, f.sha, f.path)
                    if fid not in evidence:
                        c = commits[(f.repository_id, f.sha)]
                        evidence[fid] = {
                            "id": fid,
                            "type": "commit_file",
                            "relation": RELATION_AUTHORED,
                            "repository": repo_name(f.repository_id),
                            "repository_id": f.repository_id,
                            "sha": f.sha,
                            "path": f.path,
                            "change_status": f.status,
                            "occurred_at": c.committed_at,
                            "url": commit_url(f.repository_id, f.sha),
                            "rules": [f"usage:{tech.key}"],
                            "explanations": [tech.usage_explanation or ""],
                            "shared_sha_repositories": sorted(
                                repo_name(r)
                                for r in repos_by_sha[f.sha]
                                if r != f.repository_id
                            ),
                            "number": None,
                            "title": None,
                            "state": None,
                        }
                    else:
                        rule = f"usage:{tech.key}"
                        if rule not in evidence[fid]["rules"]:
                            evidence[fid]["rules"].append(rule)
                            evidence[fid]["explanations"].append(
                                tech.usage_explanation or ""
                            )
                    accounted.add((f.repository_id, f.path))
                    key = (f.repository_id, mid, tech.key)
                    if fid not in corroborating[key]:
                        corroborating[key].append(fid)

    # ---- unclassified candidates (reported only; one per repository path)
    candidates: dict[tuple[int, str], dict[str, Any]] = {}
    for f in inputs.files:
        path_key = (f.repository_id, f.path)
        c = commits.get((f.repository_id, f.sha))
        if (
            c is None
            or path_key in accounted
            or (f.repository_id, f.sha) in commit_excl
            or file_exclusion(f) is not None
            # A commit shared with a fork is reported once, where it counts.
            or canonical_repo.get(f.sha) != f.repository_id
        ):
            continue
        candidate = candidates.get(path_key)
        if candidate is None:
            pclass = classify_path(f.path)
            scope = resolver.resolve(f.repository_id, f.path, pclass.family or "")
            reason = unclassified_reason(f.path, pclass, scope, scope_kinds(scope))
            if reason is None:
                continue
            candidate = candidates[path_key] = {
                "reason": reason,
                "file_kind": (
                    "test" if CATEGORY_TESTING in pclass.categories else "application"
                ),
                "commits": {},
            }
        candidate["commits"][f.sha] = c.committed_at
    unclassified: list[dict[str, Any]] = []
    for (rid, path), candidate in candidates.items():
        last_sha, last_at = max(
            candidate["commits"].items(), key=lambda item: (item[1], item[0])
        )
        unclassified.append(
            {
                "id": f"unclassified:{rid}:{_md5(path)}",
                "repository": repo_name(rid),
                "path": path,
                "file_kind": candidate["file_kind"],
                "reason": candidate["reason"],
                "detail": UNCLASSIFIED_DETAILS[candidate["reason"]],
                "authored_commits": len(candidate["commits"]),
                "last_sha": last_sha,
                "last_changed_at": last_at,
                "url": commit_url(rid, last_sha),
            }
        )
    reason_order = list(UNCLASSIFIED_DETAILS)
    unclassified.sort(
        key=lambda u: (
            reason_order.index(u["reason"]),
            _sort_key_time(u["last_changed_at"]),
            u["id"],
        )
    )
    unclassified_counts: dict[str, int] = defaultdict(int)
    for u in unclassified:
        unclassified_counts[u["reason"]] += 1

    tech_occurrences: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tech_by_key = {t.key: t for t in TECHNOLOGIES}
    seen_dep: set[tuple[int, str, str]] = set()
    # (repository, ecosystem, name) -> the manifests declaring it.
    manifests_declaring: dict[tuple[int, str, str], list[int]] = defaultdict(list)
    for mid in sorted(deps_by_manifest):
        for dd in deps_by_manifest[mid]:
            key = (dd.repository_id, dd.ecosystem, dd.name.lower())
            if mid not in manifests_declaring[key]:
                manifests_declaring[key].append(mid)
    for mid in sorted(deps_by_manifest):
        m = manifests[mid]
        if MANIFEST_FAMILY.get(m.manifest_type) is None:
            continue
        for d in sorted(
            deps_by_manifest[mid], key=lambda x: (x.ecosystem, x.name, x.scope)
        ):
            tech = match_technology(d.ecosystem, d.name)
            if tech is None:
                continue
            # One dependency counts once per (repository, ecosystem, name).
            dkey = (d.repository_id, d.ecosystem, d.name.lower())
            dep_id = dependency_evidence_id(d)
            if dep_id not in evidence:
                evidence[dep_id] = {
                    "id": dep_id,
                    "type": "manifest_dependency",
                    "relation": RELATION_OBSERVED,
                    "repository": repo_name(d.repository_id),
                    "repository_id": d.repository_id,
                    "sha": m.commit_sha,
                    "path": m.path,
                    "change_status": None,
                    "occurred_at": None,
                    "url": f"https://github.com/{repo_name(d.repository_id)}"
                    f"/blob/{m.commit_sha}/{m.path}",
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
            if dkey in seen_dep:
                continue
            seen_dep.add(dkey)
            manifest_ids = manifests_declaring[dkey]
            authored_ids = sorted(
                {i for x in manifest_ids for i in manifest_changes.get(x, ())}
            )
            usage_ids = sorted(
                {
                    i
                    for x in manifest_ids
                    for i in corroborating.get((d.repository_id, x, tech.key), ())
                }
            )
            if usage_ids:
                level = LEVEL_CORROBORATED
            elif authored_ids:
                level = LEVEL_AUTHORED_MANIFEST
            else:
                level = LEVEL_OBSERVED
            dep_ids = sorted(
                dependency_evidence_id(dd)
                for x in manifest_ids
                for dd in deps_by_manifest.get(x, ())
                if dd.ecosystem == d.ecosystem and dd.name.lower() == d.name.lower()
            )
            for did in dep_ids:
                if did not in evidence:
                    # same dependency in another manifest of the repository
                    dd_rec = next(
                        dd
                        for x in manifest_ids
                        for dd in deps_by_manifest.get(x, ())
                        if dependency_evidence_id(dd) == did
                    )
                    mm = manifests[dd_rec.manifest_id]
                    evidence[did] = {
                        **evidence[dep_id],
                        "id": did,
                        "path": mm.path,
                        "sha": mm.commit_sha,
                        "url": f"https://github.com/{repo_name(d.repository_id)}"
                        f"/blob/{mm.commit_sha}/{mm.path}",
                        "explanations": [
                            f"{mm.path} declares {dd_rec.name} ({dd_rec.scope}). "
                            "A declared dependency shows the project depends on "
                            "it, not that you used it."
                        ],
                    }
            tech_occurrences[tech.key].append(
                {
                    "repository": repo_name(d.repository_id),
                    "level": level,
                    "dependency_ids": dep_ids,
                    "manifest_change_ids": authored_ids[:EVIDENCE_CAP],
                    "usage_ids": usage_ids[:EVIDENCE_CAP],
                }
            )

    technologies: list[dict[str, Any]] = []
    for key in sorted(tech_occurrences, key=lambda k: tech_by_key[k].label.lower()):
        tech = tech_by_key[key]
        occ = sorted(tech_occurrences[key], key=lambda o: o["repository"])
        best = max(occ, key=lambda o: _LEVEL_ORDER[o["level"]])["level"]
        technologies.append(
            {
                "key": key,
                "label": tech.label,
                "kind": tech.kind,
                "level": best,
                "level_explanation": _level_explanation(best, tech),
                "repositories": occ,
            }
        )

    fw_ids = sorted(
        {
            i
            for t in technologies
            for o in t["repositories"]
            for i in (o["usage_ids"] + o["manifest_change_ids"] + o["dependency_ids"])
        }
    )
    signals.insert(
        0,
        {
            "key": "frameworks",
            "title": SIGNAL_TITLES["frameworks"],
            "strength": None,
            # No aggregate level: one technology's level says nothing about the
            # others. The per-level counts are in metrics.
            "level": None,
            "summary": _frameworks_summary(technologies),
            "why": (
                "Technologies come from dependencies declared in your "
                "repositories' current manifests. Each technology is labelled "
                "on its own: observed (declared only), in a manifest you edited "
                "(you changed the manifest that declares it, not necessarily "
                "this dependency), or corroborated usage (you authored a file "
                "that follows a convention specific to that technology, in the "
                "manifest's own scope). This signal has no overall level."
            ),
            "metrics": {
                "technologies": len(technologies),
                "corroborated": sum(
                    1 for t in technologies if t["level"] == LEVEL_CORROBORATED
                ),
                "authored_manifest_change": sum(
                    1 for t in technologies if t["level"] == LEVEL_AUTHORED_MANIFEST
                ),
                "observed_only": sum(
                    1 for t in technologies if t["level"] == LEVEL_OBSERVED
                ),
            },
            "period": _period(
                sorted(
                    evidence[i]["occurred_at"]
                    for i in fw_ids
                    if evidence[i]["occurred_at"] is not None
                )
            ),
            "evidence_ids": fw_ids[:EVIDENCE_CAP],
            "evidence_total": len(fw_ids),
            "corroboration_ids": [],
            "streams": list(SIGNAL_STREAMS["frameworks"]),
            "caveats": [],
            "cannot_infer": CANNOT_INFER["frameworks"],
        },
    )

    # ---- pull requests and reviews
    pr_ids: list[tuple[datetime | None, str]] = []
    authored_linked = authored_unlinked = merged_linked = 0
    for p in sorted(inputs.pulls, key=lambda x: (x.repository_id, x.number)):
        if not p.developer_authored:
            continue  # other authors' pull requests are only observed
        pid = pull_evidence_id(p.repository_id, p.number)
        cats = sorted(linked_pulls.get((p.repository_id, p.number), ()))
        if cats:
            authored_linked += 1
            if p.merged_at is not None:
                merged_linked += 1
            explanation = (
                "You authored this pull request; it contains at least one of "
                f"your qualifying {', '.join(cats)} commits."
            )
            rules = [f"pull_request:linked_{c}" for c in cats]
        else:
            authored_unlinked += 1
            explanation = (
                "You authored this pull request. Backend relevance unknown: "
                "none of the commits TRACE can trace to it is one of your "
                "qualifying commits. Commits cannot be traced after a squash or "
                "rebase merge or a history rewrite, and pull-request files are "
                "not ingested."
            )
            rules = ["pull_request:relevance_unknown"]
        evidence[pid] = {
            "id": pid,
            "type": "pull_request",
            "relation": RELATION_AUTHORED,
            "repository": repo_name(p.repository_id),
            "repository_id": p.repository_id,
            "sha": p.head_shas[-1] if p.head_shas else None,
            "path": None,
            "change_status": None,
            "occurred_at": p.merged_at or p.created_at,
            "url": f"https://github.com/{repo_name(p.repository_id)}/pull/{p.number}",
            "rules": rules,
            "explanations": [explanation],
            "shared_sha_repositories": [],
            "number": p.number,
            "title": p.title,
            "state": "merged" if p.merged_at is not None else p.state,
        }
        pr_ids.append((p.merged_at or p.created_at, pid))
    reviewed = 0
    for rv in sorted(inputs.reviews, key=lambda x: (x.repository_id, x.github_id)):
        if rv.pull_developer_authored or rv.state not in REVIEW_STATES_COUNTED:
            continue
        rid = review_evidence_id(rv.repository_id, rv.github_id)
        reviewed += 1
        evidence[rid] = {
            "id": rid,
            "type": "review",
            "relation": RELATION_REVIEWED,
            "repository": repo_name(rv.repository_id),
            "repository_id": rv.repository_id,
            "sha": None,
            "path": None,
            "change_status": None,
            "occurred_at": rv.submitted_at,
            "url": f"https://github.com/{repo_name(rv.repository_id)}/pull/"
            f"{rv.pull_number}#pullrequestreview-{rv.github_id}",
            "rules": ["review:relevance_unknown"],
            "explanations": [
                f"You reviewed ({rv.state}) a pull request by "
                f"{rv.pull_author_login or 'another author'}. Backend relevance "
                "unknown: other authors' commits and pull-request files are not "
                "ingested. Reviews never add to implementation strength."
            ],
            "shared_sha_repositories": [],
            "number": rv.pull_number,
            "title": rv.pull_title,
            "state": rv.state,
        }
        pr_ids.append((rv.submitted_at, rid))
    pr_ordered = [
        i for _, i in sorted(pr_ids, key=lambda x: (_sort_key_time(x[0]), x[1]))
    ]
    signals.append(
        {
            "key": "pull_requests",
            "title": SIGNAL_TITLES["pull_requests"],
            "strength": None,
            "level": None,
            "summary": (
                f"{authored_linked} authored pull request(s) linked to qualifying "
                f"backend commits ({merged_linked} merged), {authored_unlinked} "
                f"authored with backend relevance unknown, {reviewed} review(s) "
                "you submitted on others' pull requests."
                if pr_ordered
                else "No authored pull requests or submitted reviews are stored."
            ),
            "why": (
                "A pull request is linked to backend work only when it contains "
                "a qualifying commit of yours in the same repository: its head, "
                "or a commit its recorded merge commit brought in. A merged "
                "linked pull request corroborates that implementation evidence "
                "but never raises its strength on its own. Reviews are listed as "
                "reviewed work and never count as implementation."
            ),
            "metrics": {
                "authored_linked": authored_linked,
                "authored_merged_linked": merged_linked,
                "authored_relevance_unknown": authored_unlinked,
                "reviews_submitted": reviewed,
            },
            "period": _period(sorted(t for t, _ in pr_ids if t is not None)),
            "evidence_ids": pr_ordered[:EVIDENCE_CAP],
            "evidence_total": len(pr_ordered),
            "corroboration_ids": [],
            "streams": list(SIGNAL_STREAMS["pull_requests"]),
            "caveats": [],
            "cannot_infer": CANNOT_INFER["pull_requests"],
        }
    )

    # ---- ownership (only what you authored; no share of the repository)
    ownership_rows: list[dict[str, Any]] = []
    by_repo: dict[int, dict[str, Any]] = {}
    for category, f, c, _scope, _supported in entries:
        row = by_repo.setdefault(
            f.repository_id,
            {
                "paths": defaultdict(set),
                "commits": set(),
                "shared": set(),
                "times": [],
            },
        )
        row["times"].append(c.committed_at)
        if canonical_repo.get(f.sha) != f.repository_id:
            # Counted in the repository it is shared with (a fork's copy).
            row["shared"].add(f.sha)
            continue
        row["paths"][category].add(f.path)
        row["commits"].add(f.sha)
    for rid in sorted(by_repo, key=repo_name):
        row = by_repo[rid]
        r = repos.get(rid)
        times = sorted(row["times"])
        ownership_rows.append(
            {
                "repository": repo_name(rid),
                "is_fork": bool(r and r.is_fork),
                "is_private": bool(r and r.is_private),
                "authored_paths": {
                    c: len(row["paths"].get(c, ())) for c in IMPLEMENTATION_CATEGORIES
                },
                "authored_commits": len(row["commits"]),
                "shared_commits_counted_elsewhere": len(row["shared"]),
                "first_authored_at": times[0] if times else None,
                "last_authored_at": times[-1] if times else None,
                "shared_sha_repositories": sorted(
                    {
                        repo_name(o)
                        for sha in row["commits"] | row["shared"]
                        for o in repos_by_sha[sha]
                        if o != rid
                    }
                ),
            }
        )
    counted_ownership = sum(1 for row in ownership_rows if row["authored_commits"])
    own_ids = sorted(
        {i for cat in IMPLEMENTATION_CATEGORIES for i in category_evidence[cat]},
        key=lambda i: (_sort_key_time(evidence[i]["occurred_at"]), i),
    )
    signals.append(
        {
            "key": "ownership",
            "title": SIGNAL_TITLES["ownership"],
            "strength": None,
            "level": None,
            "summary": (
                f"Backend paths you authored in {counted_ownership} "
                "repository(ies). Only your own commits are stored, so nothing "
                "here is credited from other contributors. A commit found in "
                "several repositories (e.g. a fork) is counted once."
                if ownership_rows
                else "No authored backend paths in the stored records."
            ),
            "why": (
                "TRACE lists only commits GitHub attributes to your account "
                "(and whose author id matches yours). Repository-wide facts "
                "such as languages, topics and other people's work are never "
                "attributed to you."
            ),
            "metrics": {"repositories": counted_ownership},
            "period": _period(
                sorted(
                    t
                    for row in ownership_rows
                    for t in (row["first_authored_at"], row["last_authored_at"])
                    if t is not None
                )
            ),
            "evidence_ids": own_ids[:EVIDENCE_CAP],
            "evidence_total": len(own_ids),
            "corroboration_ids": [],
            "streams": list(SIGNAL_STREAMS["ownership"]),
            "caveats": [],
            "cannot_infer": CANNOT_INFER["ownership"],
        }
    )

    # Evidence list: every item referenced by a signal or a technology.
    referenced: set[str] = set()
    for s in signals:
        referenced.update(s["evidence_ids"])
        referenced.update(s["corroboration_ids"])
    for t in technologies:
        for o in t["repositories"]:
            referenced.update(o["dependency_ids"])
            referenced.update(o["manifest_change_ids"])
            referenced.update(o["usage_ids"])
    evidence_list = sorted(
        (evidence[i] for i in referenced if i in evidence),
        key=lambda e: (_sort_key_time(e["occurred_at"]), e["id"]),
    )

    has_implementation = any(
        _STRENGTH_ORDER[implementation_levels[c]] >= _STRENGTH_ORDER[STRENGTH_LIMITED]
        for c in IMPLEMENTATION_CATEGORIES
    )
    return {
        "has_implementation_evidence": has_implementation,
        "signals": signals,
        "technologies": technologies,
        "evidence": evidence_list,
        "excluded": _listed_exclusions(excluded.values()),
        "excluded_total": len(excluded),
        "excluded_by_reason": dict(sorted(excluded_counts.items())),
        "unclassified": unclassified[:UNCLASSIFIED_CAP],
        "unclassified_total": len(unclassified),
        "unclassified_by_reason": dict(sorted(unclassified_counts.items())),
        "ownership": ownership_rows,
    }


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


def _period(times: list[datetime]) -> dict[str, datetime | None]:
    return {"start": times[0] if times else None, "end": times[-1] if times else None}


def _implementation_summary(
    category: str,
    strength: str,
    paths: int,
    commits: int,
    repos: int,
    independent: int,
) -> str:
    if strength == STRENGTH_INSUFFICIENT:
        return (
            "No qualifying authored changes in the stored records. This is "
            "not evidence that you lack this ability: it may sit in "
            "repositories, branches or periods TRACE does not cover."
        )
    noun = {
        CATEGORY_API: "API-related",
        CATEGORY_PERSISTENCE: "persistence-related",
        CATEGORY_TESTING: "backend test",
    }[category]
    return (
        f"{paths} distinct {noun} path(s) changed in {commits} of your commits "
        f"across {repos} repository(ies) (commits shared by forks counted once)."
    )


def _implementation_why(category: str, strength: str) -> str:
    base = {
        STRENGTH_INSUFFICIENT: (
            "No authored, non-merge commit changed a file matching this "
            "category's path conventions in the covered data."
        ),
        STRENGTH_LIMITED: (
            "Limited: at least one qualifying authored change, but not, in one "
            f"repository, {MODERATE_MIN_PATHS}+ distinct paths supported by a "
            "matching dependency in their own manifest scope, contributed by "
            f"{MODERATE_MIN_COMMITS}+ different commits (a commit contributes a "
            "path when it is the first to touch it; editing a path again "
            "contributes nothing)."
        ),
        STRENGTH_MODERATE: (
            f"Moderate: in one repository, {MODERATE_MIN_PATHS}+ distinct paths "
            "in a manifest scope that declares a matching dependency, "
            f"contributed by {MODERATE_MIN_COMMITS}+ different commits (each "
            "the first to touch at least one of them). The dependency supports "
            "classifying the paths; it does not show framework use."
        ),
        STRENGTH_STRONG: (
            "Strong: the moderate conditions hold independently in "
            f"{STRONG_MIN_INDEPENDENT_REPOSITORIES}+ repositories (repositories "
            "sharing commits, such as forks, count once)."
        ),
    }[strength]
    return (
        base + " Strength describes how well the stored records support the "
        "signal, not skill or seniority."
    )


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


def _frameworks_summary(technologies: list[dict[str, Any]]) -> str:
    if not technologies:
        return "No recognised backend technologies in the current manifests."
    parts = []
    for level, label in (
        (LEVEL_CORROBORATED, "corroborated usage"),
        (LEVEL_AUTHORED_MANIFEST, "in a manifest you edited"),
        (LEVEL_OBSERVED, "observed only"),
    ):
        names = [t["label"] for t in technologies if t["level"] == level]
        if names:
            parts.append(f"{label}: {', '.join(names)}")
    return "; ".join(parts) + "."


# --------------------------------------------------------------- sync state

SYNC_NONE = "none"
SYNC_QUEUED = "queued"
SYNC_PAUSED = "paused"
SYNC_RUNNING = "running"
SYNC_SUCCEEDED = "succeeded"
SYNC_INTERRUPTED = "interrupted"
SYNC_FAILED = "failed"


def sync_state(job: SyncJob | None) -> dict[str, Any]:
    """The latest deep job, read from ``sync_jobs`` (no error text exposed).

    ``provisional`` is false only for a job that succeeded *and* reported
    ``deep_incomplete = false``; anything else, including an unknown
    ``deep_incomplete``, keeps the assessment provisional.
    """
    from app.services.jobs import INTERRUPTED_MESSAGE

    if job is None:
        return {
            "state": SYNC_NONE,
            "job_id": None,
            "created_at": None,
            "finished_at": None,
            "deep_incomplete": None,
            "paused_reason": None,
            "provisional": True,
        }
    if job.status == "queued":
        state = (
            SYNC_PAUSED
            if job.not_before is not None or job.paused_reason is not None
            else SYNC_QUEUED
        )
    elif job.status == "running":
        state = SYNC_RUNNING
    elif job.status == "succeeded":
        state = SYNC_SUCCEEDED
    elif job.error_message == INTERRUPTED_MESSAGE:
        state = SYNC_INTERRUPTED
    else:
        state = SYNC_FAILED
    return {
        "state": state,
        "job_id": job.id,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
        "deep_incomplete": job.deep_incomplete,
        "paused_reason": job.paused_reason if state == SYNC_PAUSED else None,
        "provisional": not (state == SYNC_SUCCEEDED and job.deep_incomplete is False),
    }


# ----------------------------------------------------------- stream coverage


COVERAGE_SYNCED = "synced"
COVERAGE_NOT_INVENTORIED = "not_inventoried"
COVERAGE_EXCLUDED_BY_CAP = "excluded_by_cap"
COVERAGE_OUTSIDE_WINDOW = "outside_window"
COVERAGE_NOT_SYNCED = "not_synced"
COVERAGE_UNAVAILABLE = "unavailable"

# Why a repository has no deep-sync coverage, as one caveat (no stream list).
COVERAGE_STATE_ISSUES = {
    COVERAGE_NOT_INVENTORIED: (
        "Not yet part of a deep-sync inventory, so none of its records are "
        "covered."
    ),
    COVERAGE_EXCLUDED_BY_CAP: (
        "Not selected in the latest deep-sync inventory: left out by the "
        "repository-selection cap. Records from earlier syncs, if any, are kept "
        "but not updated."
    ),
    COVERAGE_OUTSIDE_WINDOW: (
        "Not selected in the latest deep-sync inventory: no push within the "
        "sync window. Records from earlier syncs, if any, are kept but not "
        "updated."
    ),
    COVERAGE_NOT_SYNCED: (
        "Selected for deep sync, but no pass has covered its commits yet."
    ),
}


def coverage_state(state: Any | None) -> str:
    """How far deep sync got with one repository, from repository_sync_state.

    Only ``synced`` (a commit range has been resolved) counts as deep-sync
    coverage. Selection says whether the latest inventory picked it.
    """
    if state is None or state.selection_status is None:
        return COVERAGE_NOT_INVENTORIED
    if state.selection_status == "excluded_limit":
        return COVERAGE_EXCLUDED_BY_CAP
    if state.selection_status == "ineligible_window":
        return COVERAGE_OUTSIDE_WINDOW
    if state.commits_resolved_to is not None:
        return COVERAGE_SYNCED
    if state.commits_status == "never":
        return COVERAGE_NOT_SYNCED
    return COVERAGE_UNAVAILABLE


def stream_coverage(
    repo: RepoRec,
    commit_cov: dict[str, Any],
    commits: list[CommitRec],
    pulls: list[PullRequest],
    manifests: list[ManifestRec],
    state: Any | None = None,
) -> dict[str, Any]:
    """Coverage of one repository, one block per stream, never merged.

    Selection and stream statuses come from the repository's sync-state row
    (``repository_commit_coverage`` omits them for a repository whose commit
    range was never resolved).
    """
    files_counts = {
        s: 0
        for s in (
            FILES_COMPLETE,
            FILES_NOT_APPLICABLE,
            FILES_PENDING,
            FILES_EXCLUDED,
            FILES_UNAVAILABLE,
        )
    }
    for c in commits:
        if c.files_status in files_counts:
            files_counts[c.files_status] += 1
    reviews_counts = {REVIEWS_COMPLETE: 0, REVIEWS_PENDING: 0, REVIEWS_UNAVAILABLE: 0}
    for p in pulls:
        if p.reviews_status in reviews_counts:
            reviews_counts[p.reviews_status] += 1
    pulls_block = commit_cov.get("pulls") or {}
    manifests_block = commit_cov.get("manifests") or {}
    if state is not None:
        selection = state.selection_status
        commits_status = state.commits_status
        pulls_status = state.pulls_status
        listing_complete = state.pulls_listing_complete
        updated_through = state.pulls_cursor_updated_at
        manifests_status = state.manifests_status
        partial_reason = state.manifests_coverage_reason
    else:
        selection = commit_cov.get("selection_status")
        commits_status = commit_cov.get("status")
        pulls_status = pulls_block.get("status")
        listing_complete = pulls_block.get("listing_complete")
        updated_through = pulls_block.get("updated_through")
        manifests_status = manifests_block.get("status")
        partial_reason = manifests_block.get("partial_reason")
    presence_only = sorted(
        {m.manifest_type for m in manifests if m.parse_status == PARSE_PRESENCE_ONLY}
    )
    not_parsed = sorted(
        {
            f"{m.path} ({m.parse_status})"
            for m in manifests
            if m.parse_status not in (PARSE_PARSED, PARSE_PRESENCE_ONLY)
        }
    )
    return {
        "repository": repo.full_name,
        "selection_status": selection,
        "coverage_state": coverage_state(state),
        "commits": {
            "status": commits_status,
            "as_of": commit_cov.get("as_of"),
            "resolved_from": (commit_cov.get("history") or {}).get("resolved_from"),
            "pass_complete": commit_cov.get("pass_complete"),
            "window_complete": commit_cov.get("window_complete"),
            "history_complete": commit_cov.get("history_complete"),
            "reasons": commit_cov.get("reasons"),
            "retained": len(commits),
        },
        "changed_files": {
            "commits_by_files_status": files_counts,
        },
        "pulls": {
            "status": pulls_status,
            "listing_complete": listing_complete,
            "updated_through": updated_through,
            "retained": len(pulls),
            "note": (
                "Pull-request listing records no time intervals; completeness "
                "is the last listing's status only."
            ),
        },
        "reviews": {"pulls_by_reviews_status": reviews_counts},
        "manifests": {
            "status": manifests_status,
            "partial_reason": partial_reason,
            "current": len(manifests),
            "not_parsed": not_parsed,
            "presence_only_types": presence_only,
        },
    }


def stream_issues(cov: dict[str, Any]) -> list[dict[str, str]]:
    """Caveats of one repository's coverage, each tagged with its stream."""
    repo = cov["repository"]
    out: list[dict[str, str]] = []

    def add(stream: str, issue: str) -> None:
        out.append({"stream": stream, "repository": repo, "issue": issue})

    state = cov.get("coverage_state", COVERAGE_SYNCED)
    if state in COVERAGE_STATE_ISSUES:
        # One caveat for the whole repository; its streams were never synced,
        # so per-stream statuses would only repeat that.
        add("commits", COVERAGE_STATE_ISSUES[state])
        return out

    c = cov["commits"]
    if c["window_complete"] is None:
        add("commits", "Commit coverage of the active window is unknown.")
    elif c["window_complete"] is False:
        reasons = c.get("reasons") or {}
        detail = "; ".join(
            f"{group}: {', '.join(items)}"
            for group, items in sorted(reasons.items())
            if items
        )
        add("commits", f"Commit window not fully covered ({detail}).")
    if c["status"] not in (None, "ok"):
        add("commits", f"Commit stream status: {_status_text(c['status'])}.")
    f = cov["changed_files"]["commits_by_files_status"]
    missing = f[FILES_PENDING] + f[FILES_EXCLUDED] + f[FILES_UNAVAILABLE]
    if missing:
        add(
            "changed_files",
            f"{missing} commit(s) without a complete changed-file list "
            f"(pending {f[FILES_PENDING]}, excluded {f[FILES_EXCLUDED]}, "
            f"unavailable {f[FILES_UNAVAILABLE]}).",
        )
    p = cov["pulls"]
    if p["status"] != "ok":
        add("pulls", f"Pull-request stream status: {_status_text(p['status'])}.")
    elif p["listing_complete"] is not True:
        add("pulls", "The last pull-request listing did not complete.")
    r = cov["reviews"]["pulls_by_reviews_status"]
    if r[REVIEWS_PENDING] or r[REVIEWS_UNAVAILABLE]:
        add(
            "reviews",
            f"Reviews not fetched for {r[REVIEWS_PENDING]} pull request(s) "
            f"(pending) and unavailable for {r[REVIEWS_UNAVAILABLE]}.",
        )
    m = cov["manifests"]
    if m["status"] != "ok":
        add("manifests", f"Manifest stream status: {_status_text(m['status'])}.")
    if m["partial_reason"]:
        add("manifests", f"Manifests only partly covered: {m['partial_reason']}.")
    if m["not_parsed"]:
        add("manifests", f"Not parsed: {', '.join(m['not_parsed'])}.")
    if m["presence_only_types"]:
        add(
            "manifests",
            "Dependencies not read for: "
            f"{', '.join(m['presence_only_types'])} (recorded as present only).",
        )
    return out


def _status_text(status: str | None) -> str:
    if status is None or status == "never":
        return "not synced yet"
    return status


# ------------------------------------------------------------------- loader


async def load_inputs(
    session: AsyncSession, developer: Developer
) -> tuple[Inputs, list[PullRequest]]:
    """The developer's own records (owner_id == developer_id == developer)."""
    owner = developer.id
    repos = [
        RepoRec(
            id=r.id,
            full_name=r.full_name,
            html_url=r.html_url,
            is_private=r.is_private,
            is_fork=r.is_fork,
            name_superseded=r.name_superseded_at is not None,
        )
        for r in await session.scalars(
            select(Repository).where(Repository.owner_id == owner)
        )
    ]
    commit_rows = (
        await session.execute(
            select(
                Commit.repository_id,
                Commit.sha,
                Commit.committed_at,
                Commit.parent_shas,
                Commit.author_github_id,
                Commit.html_url,
                Commit.files_status,
            ).where(Commit.owner_id == owner, Commit.developer_id == developer.id)
        )
    ).all()
    commits = [
        CommitRec(
            repository_id=row[0],
            sha=row[1],
            committed_at=row[2],
            parent_shas=tuple(row[3]) if row[3] is not None else None,
            author_github_id=row[4],
            html_url=row[5],
            files_status=row[6],
        )
        for row in commit_rows
    ]
    file_rows = (
        await session.execute(
            select(
                CommitFile.repository_id,
                Commit.sha,
                CommitFile.path,
                CommitFile.status,
                CommitFile.additions,
                CommitFile.deletions,
                CommitFile.is_binary,
                CommitFile.previous_path,
            )
            .join(
                Commit,
                (Commit.id == CommitFile.commit_id)
                & (Commit.owner_id == CommitFile.owner_id),
            )
            .where(
                CommitFile.owner_id == owner,
                Commit.developer_id == developer.id,
            )
        )
    ).all()
    files = [FileRec(*row) for row in file_rows]
    manifests = [
        ManifestRec(
            id=m.id,
            repository_id=m.repository_id,
            path=m.path,
            manifest_type=m.manifest_type,
            parse_status=m.parse_status,
            commit_sha=m.commit_sha,
        )
        for m in await session.scalars(
            select(RepositoryManifest).where(
                RepositoryManifest.owner_id == owner,
                RepositoryManifest.is_current.is_(True),
            )
        )
    ]
    manifest_ids = {m.id for m in manifests}
    deps = [
        DepRec(d.manifest_id, d.repository_id, d.ecosystem, d.name, d.scope)
        for d in await session.scalars(
            select(ManifestDependency).where(ManifestDependency.owner_id == owner)
        )
        if d.manifest_id in manifest_ids
    ]
    pull_rows = list(
        await session.scalars(select(PullRequest).where(PullRequest.owner_id == owner))
    )
    heads: dict[int, list[str]] = defaultdict(list)
    for h in await session.scalars(
        select(PullRequestHead)
        .where(PullRequestHead.owner_id == owner)
        .order_by(PullRequestHead.first_seen_at, PullRequestHead.id)
    ):
        heads[h.pull_request_id].append(h.head_sha)
    pulls = []
    by_id = {}
    for p in pull_rows:
        by_id[p.id] = p
        shas = list(heads.get(p.id, ()))
        if p.head_sha and p.head_sha not in shas:
            shas.append(p.head_sha)
        pulls.append(
            PullRec(
                repository_id=p.repository_id,
                number=p.number,
                title=p.title,
                developer_authored=p.developer_authored,
                state=p.state,
                created_at=p.gh_created_at,
                merged_at=p.merged_at,
                head_shas=tuple(shas),
                author_login=p.author_login,
            )
        )
    reviews: list[ReviewRec] = []
    if developer.github_id is not None:
        for rv in await session.scalars(
            select(PullRequestReview).where(
                PullRequestReview.owner_id == owner,
                PullRequestReview.reviewer_github_id == developer.github_id,
            )
        ):
            p = by_id.get(rv.pull_request_id)
            if p is None:
                continue
            reviews.append(
                ReviewRec(
                    repository_id=rv.repository_id,
                    pull_number=p.number,
                    github_id=rv.github_id,
                    state=rv.state,
                    submitted_at=rv.submitted_at,
                    pull_title=p.title,
                    pull_author_login=p.author_login,
                    pull_developer_authored=p.developer_authored,
                )
            )
    return Inputs(
        developer_github_id=developer.github_id,
        repositories=repos,
        commits=commits,
        files=files,
        manifests=manifests,
        dependencies=deps,
        pulls=pulls,
        reviews=reviews,
    ), pull_rows


async def build_backend_assessment(
    session: AsyncSession, developer: Developer, *, history_days: int
) -> dict[str, Any]:
    """The Backend/API assessment of the signed-in developer's own records."""
    inputs, pull_rows = await load_inputs(session, developer)
    job = await session.scalar(
        select(SyncJob)
        .where(SyncJob.owner_id == developer.id, SyncJob.kind == JOB_KIND_DEEP)
        .order_by(SyncJob.created_at.desc(), SyncJob.id.desc())
        .limit(1)
    )
    sync = sync_state(job)
    states = list(
        await session.scalars(
            select(RepositorySyncState).where(
                RepositorySyncState.owner_id == developer.id
            )
        )
    )
    repos = {r.id: r for r in inputs.repositories}
    state_by_repo = {s.repository_id: s for s in states}
    covered_ids = sorted(
        {s.repository_id for s in states} | {c.repository_id for c in inputs.commits},
        key=lambda rid: (repos[rid].full_name if rid in repos else "", rid),
    )
    coverage_blocks: list[dict[str, Any]] = []
    caveats: list[dict[str, str]] = []
    for rid in covered_ids:
        repo = repos.get(rid)
        if repo is None:
            continue
        cov = await repository_commit_coverage(
            session, owner_id=developer.id, repository_id=rid, history_days=history_days
        )
        block = stream_coverage(
            repo,
            cov,
            [c for c in inputs.commits if c.repository_id == rid],
            [p for p in pull_rows if p.repository_id == rid],
            [m for m in inputs.manifests if m.repository_id == rid],
            state_by_repo.get(rid),
        )
        coverage_blocks.append(block)
        caveats.extend(stream_issues(block))

    # Pure CPU work on plain records (no session): run it in a thread so other
    # requests, including the health check, are answered meanwhile.
    result = await asyncio.to_thread(assess, inputs)
    for signal in result["signals"]:
        streams = set(signal["streams"])
        signal["caveats"] = [c for c in caveats if c["stream"] in streams]

    # Repositories that were never synced (excluded by the cap, outside the
    # window, not reached) are not deep-sync data.
    has_data = bool(inputs.commits) or any(
        b["coverage_state"] == COVERAGE_SYNCED for b in coverage_blocks
    )
    if not has_data:
        status = "not_available"
    elif result["has_implementation_evidence"]:
        status = "assessed"
    else:
        status = "insufficient_evidence"
    del result["has_implementation_evidence"]

    commit_times = sorted(c.committed_at for c in inputs.commits)
    return {
        "developer": developer.username,
        "rules_version": RULES_VERSION,
        "assessment_status": status,
        "provisional": sync["provisional"],
        "sync": sync,
        "period": {
            "start": commit_times[0] if commit_times else None,
            "end": commit_times[-1] if commit_times else None,
            "history_days": history_days,
        },
        "coverage": coverage_blocks,
        **result,
        "limitations": LIMITATIONS,
    }


LIMITATIONS = [
    "Only repositories you own and that GitHub showed to TRACE's sign-in "
    "(public repositories) are covered; work in other repositories is not.",
    "Only default-branch commits GitHub attributes to your account, within "
    "the sync window and per-repository budgets, are stored.",
    "File contents and patches are never stored: categories come from path "
    "conventions, which can mislead (e.g. models.py in a non-database "
    "project).",
    "Generic conventions (api/, apis/, handlers/ and models/ directories, "
    "models.py, .graphql, .sql and .proto files) count only when the file's "
    "nearest manifest declares a matching dependency, so projects whose "
    "manifests list no dependencies (Gradle, Gemfile) lose that evidence.",
    "Unclassified files are listed only for server entry points beside a web "
    "framework and for backend/ or server/ directories. Other files no rule "
    "recognises (e.g. app/services/) are not listed, even in a backend project.",
    "Pull-request files are not ingested. Squash-merged and rebase-merged "
    "pull requests, and those whose history was rewritten, do not link to your "
    "commits; an unmerged one links only by its head commit.",
    "Gemfile, Gradle and other presence-only manifests list no dependencies, "
    "so their frameworks cannot be detected.",
    "Co-authored-by trailers are ignored; commits whose author GitHub could "
    "not link to your account are excluded.",
    "A merge commit whose parent list was recorded incompletely may look like "
    "a normal commit; TRACE cannot detect that.",
    "Strength describes how well the records support a signal. It is not a "
    "skill or seniority rating.",
]
