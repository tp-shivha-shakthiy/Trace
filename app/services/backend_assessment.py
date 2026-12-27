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

This module holds what is specific to backend work: its path rules, technology
catalogue, crediting, strength and wording. Loading, authorship, pull-request
linking, manifest scopes, coverage and the order of the steps are shared code in
``app.services.assessment``. ``assess`` is pure and is tested without a
database; ``build_backend_assessment`` adds the records and their coverage.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Developer

# Names the rest of the application and the tests import from this module.
from app.services.assessment.attribution import (  # noqa: F401
    CommitGraph,
    commit_exclusion,
    file_exclusion,
)
from app.services.assessment.coverage import (  # noqa: F401
    stream_coverage,
    stream_issues,
    sync_state,
)
from app.services.assessment.engine import (  # noqa: F401
    EVIDENCE_CAP,
    EXCLUDED_CAP,
    EXCLUDED_MIN_PER_REASON,
    LEVEL_AUTHORED_MANIFEST,
    LEVEL_CORROBORATED,
    LEVEL_OBSERVED,
    UNCLASSIFIED_CAP,
    Candidate,
    CategoryWork,
    Domain,
    Entry,
    Gated,
    PathClass,
    PullCounts,
    SignalText,
    assess_domain,
)
from app.services.assessment.loader import (  # noqa: F401
    assessment_response,
    load_inputs,
    load_records,
)
from app.services.assessment.records import (  # noqa: F401
    CommitRec,
    DepRec,
    FileRec,
    Inputs,
    ManifestRec,
    PullRec,
    RepoRec,
    ReviewRec,
    commit_evidence_id,
    dependency_evidence_id,
    file_evidence_id,
    pull_evidence_id,
    review_evidence_id,
)
from app.services.assessment.scope import (  # noqa: F401
    MANIFEST_FAMILY,
    NEUTRAL,
    Scope,
    ScopeResolver,
    Technology,
    TechnologyIndex,
)

RULES_VERSION = "m2.6-backend-5"

STRENGTH_STRONG = "strong"
STRENGTH_MODERATE = "moderate"
STRENGTH_LIMITED = "limited"
STRENGTH_INSUFFICIENT = "insufficient"

# Thresholds (distinct (repository, path) pairs; distinct (repository, sha)).
MODERATE_MIN_PATHS = 3
MODERATE_MIN_COMMITS = 2
STRONG_MIN_INDEPENDENT_REPOSITORIES = 2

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
}


# ------------------------------------------------------ dependency catalogue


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


_TECHNOLOGY_INDEX = TechnologyIndex(TECHNOLOGIES)


def match_technology(ecosystem: str, name: str) -> Technology | None:
    return _TECHNOLOGY_INDEX.match(ecosystem, name)


# ------------------------------------------------------- signals and wording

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


def _implementation_summary(
    category: str,
    strength: str,
    paths: int,
    commits: int,
    repos: int,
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


def _technology_signal(
    technologies: list[dict[str, Any]], metrics: dict[str, int]
) -> SignalText:
    return SignalText(
        title=SIGNAL_TITLES["frameworks"],
        summary=_frameworks_summary(technologies),
        why=(
            "Technologies come from dependencies declared in your "
            "repositories' current manifests. Each technology is labelled "
            "on its own: observed (declared only), in a manifest you edited "
            "(you changed the manifest that declares it, not necessarily "
            "this dependency), or corroborated usage (you authored a file "
            "that follows a convention specific to that technology, in the "
            "manifest's own scope). This signal has no overall level."
        ),
        metrics=metrics,
        streams=SIGNAL_STREAMS["frameworks"],
        cannot_infer=CANNOT_INFER["frameworks"],
    )


def _pull_signal(counts: PullCounts) -> SignalText:
    return SignalText(
        title=SIGNAL_TITLES["pull_requests"],
        summary=(
            f"{counts.linked} authored pull request(s) linked to qualifying "
            f"backend commits ({counts.merged_linked} merged), {counts.unlinked} "
            f"authored with backend relevance unknown, {counts.reviewed} review(s) "
            "you submitted on others' pull requests."
            if counts.linked or counts.unlinked or counts.reviewed
            else "No authored pull requests or submitted reviews are stored."
        ),
        why=(
            "A pull request is linked to backend work only when it contains "
            "a qualifying commit of yours in the same repository: its head, "
            "or a commit its recorded merge commit brought in. A merged "
            "linked pull request corroborates that implementation evidence "
            "but never raises its strength on its own. Reviews are listed as "
            "reviewed work and never count as implementation."
        ),
        metrics={
            "authored_linked": counts.linked,
            "authored_merged_linked": counts.merged_linked,
            "authored_relevance_unknown": counts.unlinked,
            "reviews_submitted": counts.reviewed,
        },
        streams=SIGNAL_STREAMS["pull_requests"],
        cannot_infer=CANNOT_INFER["pull_requests"],
    )


def _pull_explanation(categories: list[str]) -> str:
    if categories:
        return (
            "You authored this pull request; it contains at least one of "
            f"your qualifying {', '.join(categories)} commits."
        )
    return (
        "You authored this pull request. Backend relevance unknown: "
        "none of the commits TRACE can trace to it is one of your "
        "qualifying commits. Commits cannot be traced after a squash or "
        "rebase merge or a history rewrite, and pull-request files are "
        "not ingested."
    )


def _review_explanation(review: ReviewRec) -> str:
    return (
        f"You reviewed ({review.state}) a pull request by "
        f"{review.pull_author_login or 'another author'}. Backend relevance "
        "unknown: other authors' commits and pull-request files are not "
        "ingested. Reviews never add to implementation strength."
    )


def _ownership_signal(repositories: int, any_work: bool) -> SignalText:
    return SignalText(
        title=SIGNAL_TITLES["ownership"],
        summary=(
            f"Backend paths you authored in {repositories} "
            "repository(ies). Only your own commits are stored, so nothing "
            "here is credited from other contributors. A commit found in "
            "several repositories (e.g. a fork) is counted once."
            if any_work
            else "No authored backend paths in the stored records."
        ),
        why=(
            "TRACE lists only commits GitHub attributes to your account "
            "(and whose author id matches yours). Repository-wide facts "
            "such as languages, topics and other people's work are never "
            "attributed to you."
        ),
        metrics={"repositories": repositories},
        streams=SIGNAL_STREAMS["ownership"],
        cannot_infer=CANNOT_INFER["ownership"],
    )


# ---------------------------------------------------- crediting and strength


def _credit(
    candidates: list[Candidate], scope_kinds: Callable[[Scope | None], set[str]]
) -> tuple[list[Entry], list[Gated]]:
    """The candidates that count as backend work, by category.

    Node source files need a Node backend dependency in their own scope (the
    same extensions are used for browser code), generic conventions a matching
    dependency, and tests a backend scope.
    """
    entries: list[Entry] = []
    gated: list[Gated] = []
    backend_scopes_with_code: set[tuple[int, tuple[str, ...]]] = set()
    for f, c, pclass, scope in candidates:
        kinds = scope_kinds(scope)
        for category in sorted(pclass.categories):
            if category == CATEGORY_TESTING:
                continue
            supported = bool(kinds & CATEGORY_SUPPORT_KINDS[category])
            if pclass.family == "node" and not supported:
                continue
            if category in pclass.generic_categories and not supported:
                detail = (
                    f"Matches only a generic {category} convention, and its "
                    "nearest manifest declares no matching dependency."
                )
                reason = "generic_path_without_dependency"
                gated.append(Gated(category, f, c, reason, detail))
                continue
            entries.append(Entry(category, f, c, supported))
            # Only dependency-supported code makes a scope a backend scope
            # for tests; an unsupported convention match (an API client's
            # api.py, a db.py helper) is not enough to call its tests backend.
            if supported and scope is not None:
                backend_scopes_with_code.add((f.repository_id, scope.directory))
    for f, c, pclass, scope in candidates:
        if CATEGORY_TESTING not in pclass.categories:
            continue
        kinds = scope_kinds(scope)
        backend_scope = bool(kinds & BACKEND_KINDS) or (
            scope is not None
            and (f.repository_id, scope.directory) in backend_scopes_with_code
        )
        if not backend_scope:
            continue  # a test outside any backend scope is not backend testing
        entries.append(Entry(CATEGORY_TESTING, f, c, KIND_TEST in kinds))
    return entries, gated


def _rate(work: CategoryWork) -> tuple[str, int]:
    """(strength, independent repositories that reach moderate)."""
    paths: dict[int, set[str]] = defaultdict(set)
    commits: dict[int, set[str]] = defaultdict(set)
    # The first commit (by committed_at, then SHA) that touched each
    # supported path contributed it; later edits of it contribute nothing.
    first_touch: dict[tuple[int, str], tuple[datetime, str]] = {}
    for _, f, c, supported in work.entries:
        if supported:
            paths[f.repository_id].add(f.path)
            commits[f.repository_id].add(f.sha)
            key = (f.repository_id, f.path)
            touch = (c.committed_at, f.sha)
            if key not in first_touch or touch < first_touch[key]:
                first_touch[key] = touch
    contributing: dict[int, set[str]] = defaultdict(set)
    for (rid, _path), (_at, sha) in first_touch.items():
        contributing[rid].add(sha)
    moderate = [
        r
        for r in paths
        if len(paths[r]) >= MODERATE_MIN_PATHS
        and len(contributing[r]) >= MODERATE_MIN_COMMITS
    ]
    # Repositories sharing a qualifying SHA (forks) are one repository.
    independent = work.shared.independent({r: commits[r] for r in moderate})
    if not work.entries:
        return STRENGTH_INSUFFICIENT, independent
    if independent >= STRONG_MIN_INDEPENDENT_REPOSITORIES:
        return STRENGTH_STRONG, independent
    if moderate:
        return STRENGTH_MODERATE, independent
    return STRENGTH_LIMITED, independent


def _category_signal(work: CategoryWork) -> SignalText:
    category = work.category
    strength, independent = _rate(work)
    paths = {(e.file.repository_id, e.file.path) for e in work.counted}
    supported = {
        (e.file.repository_id, e.file.path) for e in work.counted if e.supported
    }
    commits = {e.file.sha for e in work.counted}
    repositories = {e.file.repository_id for e in work.counted}
    return SignalText(
        title=SIGNAL_TITLES[category],
        strength=strength,
        summary=_implementation_summary(
            category, strength, len(paths), len(commits), len(repositories)
        ),
        why=_implementation_why(category, strength),
        metrics={
            "distinct_paths": len(paths),
            "distinct_commits": len(commits),
            "repositories": len(repositories),
            "dependency_supported_paths": len(supported),
            "independent_moderate_repositories": independent,
        },
        streams=SIGNAL_STREAMS[category],
        cannot_infer=CANNOT_INFER[category],
    )


def _unclassified(
    path: str, pclass: PathClass, scope: Scope | None, kinds: set[str]
) -> tuple[str, str] | None:
    reason = unclassified_reason(path, pclass, scope, kinds)
    if reason is None:
        return None
    return reason, "test" if CATEGORY_TESTING in pclass.categories else "application"


# ------------------------------------------------------------------ assess

BACKEND = Domain(
    categories=IMPLEMENTATION_CATEGORIES,
    path_family=path_family,
    classify_path=classify_path,
    match_technology=match_technology,
    credit=_credit,
    unclassified=_unclassified,
    unclassified_details=UNCLASSIFIED_DETAILS,
    rule_explanations=RULE_EXPLANATIONS,
    category_signal=_category_signal,
    technology_signal=_technology_signal,
    pull_signal=_pull_signal,
    ownership_signal=_ownership_signal,
    pull_explanation=_pull_explanation,
    review_explanation=_review_explanation,
)


def assess(inputs: Inputs) -> dict[str, Any]:
    """The backend assessment of one developer's records (pure, deterministic)."""
    return assess_domain(inputs, BACKEND)


async def build_backend_assessment(
    session: AsyncSession, developer: Developer, *, history_days: int
) -> dict[str, Any]:
    """The Backend/API assessment of the signed-in developer's own records."""
    records = await load_records(session, developer, history_days=history_days)
    # Pure CPU work on plain records (no session): run it in a thread so other
    # requests, including the health check, are answered meanwhile.
    result = await asyncio.to_thread(assess, records.inputs)
    return assessment_response(
        records, result, rules_version=RULES_VERSION, limitations=LIMITATIONS
    )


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
