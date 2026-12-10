"""Dependency and configuration manifests: which files, and what they declare.

The formats are the architecture audit's §4.5 allowlist. Each parser is a
pure function from the file's text to the dependencies it declares; nothing
is executed, nothing is fetched, and the text itself is never stored.

* JSON (``json``), TOML (``tomllib``), Go modules and Dockerfiles (small
  line grammars), requirements files (a PEP 508 subset);
* YAML with ``yaml.SafeLoader`` and aliases rejected (no expansion bombs);
* Maven XML with ``xml.etree`` after rejecting any ``<!DOCTYPE``/``<!ENTITY``
  (no entity expansion, no external fetches).

Formats that cannot be parsed safely or have no dependency list (Gradle
scripts, Gemfile, Makefile, Terraform, tsconfig.json, .gitlab-ci.yml) are
recorded by presence only. Malformed input raises ``ManifestInvalid``.
"""

from __future__ import annotations

import json
import re
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml

# Bumped when a parser changes what it extracts: stored blobs are parsed
# again (by SHA) and their dependency rows replaced.
PARSER_VERSION = "1"
MAX_MANIFEST_BYTES = 256 * 1024
MAX_MANIFESTS_PER_REPOSITORY = 20
MAX_DEPTH = 4  # directories above the file
EXCLUDED_DIRECTORIES = frozenset(
    {"node_modules", "vendor", "third_party", "dist", "build", ".venv"}
)
SCOPE_MAX = 64


class ManifestInvalid(Exception):  # noqa: N818 - an outcome, recorded as data
    """The file is malformed or uses a construct that is refused."""


@dataclass(frozen=True)
class Dependency:
    ecosystem: str
    name: str
    version_spec: str | None
    scope: str


# ------------------------------------------------------------- classification

_EXACT = {
    "package.json": "npm",
    "composer.json": "composer",
    "tsconfig.json": "tsconfig",
    "constraints.txt": "constraints",
    "pyproject.toml": "pyproject",
    "Pipfile": "pipfile",
    "environment.yml": "conda",
    "Cargo.toml": "cargo",
    "go.mod": "gomod",
    "pom.xml": "maven",
    "build.gradle": "gradle",
    "build.gradle.kts": "gradle",
    "Gemfile": "gemfile",
    "Chart.yaml": "helm",
    "Makefile": "makefile",
}
PRESENCE_ONLY = frozenset({"tsconfig", "gradle", "gemfile", "makefile", "terraform"})
PRESENCE_ONLY_ROOT = {".gitlab-ci.yml": "gitlab-ci"}


def manifest_type(path: str) -> str | None:
    """The manifest type of a repository path, or None when not a manifest."""
    parts = path.split("/")
    name = parts[-1]
    directories = parts[:-1]
    if len(directories) > MAX_DEPTH or EXCLUDED_DIRECTORIES & set(directories):
        return None
    if directories == [".github", "workflows"] and name.endswith(".yml"):
        return "github-workflow"
    if not directories and name in PRESENCE_ONLY_ROOT:
        return PRESENCE_ONLY_ROOT[name]
    if name in _EXACT:
        return _EXACT[name]
    if name.startswith("requirements") and name.endswith(".txt"):
        return "requirements"
    if name.startswith("Dockerfile"):
        return "dockerfile"
    if (name.startswith("docker-compose") or name.startswith("compose")) and (
        name.endswith(".yml")
    ):
        return "compose"
    if name.endswith(".tf"):
        return "terraform"
    return None


def is_presence_only(kind: str) -> bool:
    return kind in PRESENCE_ONLY or kind in PRESENCE_ONLY_ROOT.values()


# -------------------------------------------------------------------- loaders


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that refuses aliases (``*ref``), so nothing is expanded."""

    def compose_node(self, parent, index):  # type: ignore[override]
        if self.check_event(yaml.AliasEvent):
            raise ManifestInvalid("yaml_alias")
        return super().compose_node(parent, index)


def _yaml(text: str) -> Any:
    try:
        return yaml.load(text, Loader=_NoAliasLoader)  # noqa: S506 - safe subclass
    except yaml.YAMLError as exc:
        raise ManifestInvalid("yaml") from exc


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ManifestInvalid("json") from exc


def _toml(text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestInvalid("toml") from exc


def _mapping(value: Any, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ManifestInvalid(what)
    return value


def _list(value: Any, what: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ManifestInvalid(what)
    return value


def _str(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _spec(value: Any) -> str | None:
    """A version from a string, or from a table's ``version`` (TOML/JSON)."""
    if isinstance(value, dict):
        return _str(value.get("version"))
    return _str(value)


# --------------------------------------------------------------- PEP 508 lines

_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?(.*)$"
)


def pypi_name(name: str) -> str:
    """PEP 503 normalised project name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement(line: str, scope: str) -> Dependency | None:
    """``name[extras] spec ; marker`` -> Dependency; None for what is not one."""
    match = _REQUIREMENT.match(line.strip())
    if match is None:
        return None
    rest = match.group(3).split(";", 1)[0].strip()
    spec = None if rest.startswith("@") else rest or None
    return Dependency("pypi", pypi_name(match.group(1)), spec, scope)


_EDITABLE = re.compile(r"^(?:-e|--editable)(?:\s+|=)(\S.*)$")
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s]+@")
UNPARSED_MAX = 512


def _unparsed(target: str, scope: str, kind: str) -> Dependency:
    """A declaration kept as written (never followed or downloaded); any
    ``user:token@`` in a URL is removed first."""
    declared = _URL_CREDENTIALS.sub("", target.strip())[:UNPARSED_MAX]
    return Dependency("pypi", declared, None, f"{scope}:unparsed-{kind}")


def _requirement_line(line: str, scope: str) -> Dependency | None:
    """One pip requirements line (comments already removed).

    Named requirements are parsed; editable installs, URLs and local paths
    are recorded unparsed (architecture audit §4.5); includes (``-r``,
    ``-c``) and other options are not followed and not recorded.
    """
    if not line or line.startswith("#"):
        return None
    if editable := _EDITABLE.match(line):
        return _unparsed(editable.group(1), scope, "editable")
    if line.startswith("-"):
        return None
    if "://" in line.split("@", 1)[0] or line.startswith("file:"):
        return _unparsed(line, scope, "url")
    if line.startswith((".", "/", "~")):
        return _unparsed(line, scope, "path")
    return _requirement(line, scope)


# -------------------------------------------------------------------- parsers


def parse_npm(text: str) -> list[Dependency]:
    data = _mapping(_json(text), "package_json")
    deps = []
    for scope in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        for name, spec in _mapping(data.get(scope), scope).items():
            deps.append(Dependency("npm", name, _str(spec), scope))
    for name, spec in _mapping(data.get("engines"), "engines").items():
        deps.append(Dependency("engine", name, _str(spec), "engines"))
    return deps


def parse_composer(text: str) -> list[Dependency]:
    data = _mapping(_json(text), "composer_json")
    return [
        Dependency("packagist", name, _str(spec), scope)
        for scope in ("require", "require-dev")
        for name, spec in _mapping(data.get(scope), scope).items()
    ]


def _requirements_lines(text: str, scope: str) -> list[Dependency]:
    deps = []
    for raw in text.splitlines():
        if dep := _requirement_line(raw.split(" #", 1)[0].strip(), scope):
            deps.append(dep)
    return deps


def parse_requirements(text: str) -> list[Dependency]:
    return _requirements_lines(text, "requirements")


def parse_constraints(text: str) -> list[Dependency]:
    return _requirements_lines(text, "constraints")


def _poetry(table: Any, scope: str) -> list[Dependency]:
    deps = []
    for name, spec in _mapping(table, scope).items():
        if name.lower() == "python":
            deps.append(Dependency("engine", "python", _spec(spec), scope))
        else:
            deps.append(Dependency("pypi", pypi_name(name), _spec(spec), scope))
    return deps


def parse_pyproject(text: str) -> list[Dependency]:
    data = _toml(text)
    project = _mapping(data.get("project"), "project")
    deps = []
    for line in _list(project.get("dependencies"), "dependencies"):
        if isinstance(line, str) and (dep := _requirement(line, "dependencies")):
            deps.append(dep)
    for group, lines in _mapping(
        project.get("optional-dependencies"), "optional"
    ).items():
        for line in _list(lines, "optional"):
            if isinstance(line, str) and (
                dep := _requirement(line, f"optional:{group}")
            ):
                deps.append(dep)
    if isinstance(project.get("requires-python"), str):
        deps.append(
            Dependency(
                "engine", "python", project["requires-python"], "requires-python"
            )
        )
    for line in _list(
        _mapping(data.get("build-system"), "build").get("requires"), "build"
    ):
        if isinstance(line, str) and (dep := _requirement(line, "build")):
            deps.append(dep)
    poetry = _mapping(_mapping(data.get("tool"), "tool").get("poetry"), "poetry")
    deps += _poetry(poetry.get("dependencies"), "poetry")
    deps += _poetry(poetry.get("dev-dependencies"), "poetry:dev")
    for group, table in _mapping(poetry.get("group"), "group").items():
        deps += _poetry(_mapping(table, "group").get("dependencies"), f"poetry:{group}")
    return deps


def parse_pipfile(text: str) -> list[Dependency]:
    data = _toml(text)
    deps = [
        Dependency("pypi", pypi_name(name), _spec(spec), scope)
        for scope in ("packages", "dev-packages")
        for name, spec in _mapping(data.get(scope), scope).items()
    ]
    python = _mapping(data.get("requires"), "requires").get("python_version")
    if isinstance(python, str):
        deps.append(Dependency("engine", "python", python, "requires"))
    return deps


_CONDA = re.compile(r"^([A-Za-z0-9_.\-]+)\s*(.*)$")


def parse_conda(text: str) -> list[Dependency]:
    data = _mapping(_yaml(text), "environment")
    deps = []
    for item in _list(data.get("dependencies"), "dependencies"):
        if isinstance(item, str):
            spec = item.split("::", 1)[-1].strip()
            match = _CONDA.match(spec)
            if match:
                version = match.group(2).strip() or None
                deps.append(
                    Dependency("conda", match.group(1).lower(), version, "dependencies")
                )
        elif isinstance(item, dict):
            for line in _list(item.get("pip"), "pip"):
                if isinstance(line, str) and (
                    dep := _requirement_line(line.strip(), "pip")
                ):
                    deps.append(dep)
    return deps


def parse_cargo(text: str) -> list[Dependency]:
    data = _toml(text)
    return [
        Dependency("cargo", name, _spec(spec), scope)
        for scope in ("dependencies", "dev-dependencies", "build-dependencies")
        for name, spec in _mapping(data.get(scope), scope).items()
    ]


def parse_gomod(text: str) -> list[Dependency]:
    deps = []
    in_block = False
    for raw in text.splitlines():
        line, _, comment = raw.partition("//")
        tokens = line.split()
        if not tokens:
            continue
        if in_block:
            if tokens[0] == ")":
                in_block = False
                continue
            entry = tokens
        elif tokens[0] == "require":
            if tokens[1:2] == ["("]:
                in_block = True
                continue
            entry = tokens[1:]
        elif tokens[0] == "go" and len(tokens) == 2:
            deps.append(Dependency("engine", "go", tokens[1], "go"))
            continue
        else:
            continue
        if len(entry) >= 2:
            scope = "indirect" if "indirect" in comment else "require"
            deps.append(Dependency("go", entry[0], entry[1], scope))
    return deps


def parse_maven(text: str) -> list[Dependency]:
    upper = text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ManifestInvalid("xml_doctype")
    try:
        root = ET.fromstring(text)  # noqa: S314 - DTDs rejected above
    except ET.ParseError as exc:
        raise ManifestInvalid("xml") from exc

    def local(element) -> str:
        return element.tag.rsplit("}", 1)[-1]

    def child(element, name: str):
        return next((c for c in element if local(c) == name), None)

    def text_of(element, name: str) -> str | None:
        found = child(element, name)
        return _str(found.text) if found is not None else None

    deps = []
    container = child(root, "dependencies")
    for dependency in container if container is not None else []:
        if local(dependency) != "dependency":
            continue
        group, artifact = (
            text_of(dependency, "groupId"),
            text_of(dependency, "artifactId"),
        )
        if group and artifact:
            deps.append(
                Dependency(
                    "maven",
                    f"{group}:{artifact}",
                    text_of(dependency, "version"),
                    text_of(dependency, "scope") or "compile",
                )
            )
    return deps


def _image(reference: str, scope: str) -> Dependency:
    """``registry/name:tag`` or ``name@digest`` -> Dependency(docker)."""
    if "$" in reference:
        return Dependency("docker", reference, None, scope)  # ARG kept raw
    name, version = reference, None
    if "@" in reference:
        name, version = reference.split("@", 1)
    elif ":" in reference.rsplit("/", 1)[-1]:
        name, version = reference.rsplit(":", 1)
    return Dependency("docker", name, version, scope)


def parse_dockerfile(text: str) -> list[Dependency]:
    deps, stages = [], set()
    for raw in text.splitlines():
        tokens = raw.split()
        if not tokens or tokens[0].upper() != "FROM":
            continue
        args = [t for t in tokens[1:] if not t.startswith("--")]
        if not args:
            continue
        image = args[0]
        if len(args) >= 3 and args[1].upper() == "AS":
            stages.add(args[2].lower())
        if image.lower() == "scratch" or image.lower() in stages:
            continue
        deps.append(_image(image, "base_image"))
    return deps


def parse_compose(text: str) -> list[Dependency]:
    data = _mapping(_yaml(text), "compose")
    deps = []
    for service in _mapping(data.get("services"), "services").values():
        if isinstance(service, dict) and isinstance(service.get("image"), str):
            deps.append(_image(service["image"], "service"))
    return deps


def _action(uses: str, scope: str) -> Dependency | None:
    if uses.startswith("./"):
        return None  # a local action: no external dependency
    if uses.startswith("docker://"):
        return _image(uses.removeprefix("docker://"), scope)
    name, _, ref = uses.partition("@")
    return Dependency("github-actions", name, ref or None, scope)


def parse_workflow(text: str) -> list[Dependency]:
    data = _mapping(_yaml(text), "workflow")
    deps = []
    for job in _mapping(data.get("jobs"), "jobs").values():
        if not isinstance(job, dict):
            continue
        if isinstance(job.get("uses"), str) and (
            dep := _action(job["uses"], "workflow")
        ):
            deps.append(dep)
        runs_on = job.get("runs-on")
        for label in runs_on if isinstance(runs_on, list) else [runs_on]:
            if isinstance(label, str):
                deps.append(Dependency("github-runner", label, None, "runs-on"))
        for step in _list(job.get("steps"), "steps"):
            if isinstance(step, dict) and isinstance(step.get("uses"), str):
                if dep := _action(step["uses"], "uses"):
                    deps.append(dep)
    return deps


def parse_helm(text: str) -> list[Dependency]:
    data = _mapping(_yaml(text), "chart")
    return [
        Dependency("helm", d["name"], _str(d.get("version")), "dependencies")
        for d in _list(data.get("dependencies"), "dependencies")
        if isinstance(d, dict) and isinstance(d.get("name"), str)
    ]


PARSERS: dict[str, Callable[[str], list[Dependency]]] = {
    "npm": parse_npm,
    "composer": parse_composer,
    "requirements": parse_requirements,
    "constraints": parse_constraints,
    "pyproject": parse_pyproject,
    "pipfile": parse_pipfile,
    "conda": parse_conda,
    "cargo": parse_cargo,
    "gomod": parse_gomod,
    "maven": parse_maven,
    "dockerfile": parse_dockerfile,
    "compose": parse_compose,
    "github-workflow": parse_workflow,
    "helm": parse_helm,
}


def parse_manifest(kind: str, text: str) -> list[Dependency]:
    """The dependencies a manifest declares, one per (ecosystem, name, scope)."""
    try:
        declared = PARSERS[kind](text)
    except ManifestInvalid:
        raise
    except (TypeError, AttributeError, ValueError, RecursionError) as exc:
        # Well-formed syntax, unexpected structure (e.g. a string where a
        # table belongs).
        raise ManifestInvalid("structure") from exc
    unique: dict[tuple[str, str, str], Dependency] = {}
    for dep in declared:
        if any("\x00" in (v or "") for v in (dep.name, dep.version_spec, dep.scope)):
            # e.g. a JSON "\u0000" escape: PostgreSQL text cannot hold it.
            raise ManifestInvalid("nul_character")
        if not dep.name or not isinstance(dep.name, str):
            continue
        dep = Dependency(
            dep.ecosystem, dep.name, dep.version_spec, dep.scope[:SCOPE_MAX]
        )
        unique.setdefault((dep.ecosystem, dep.name, dep.scope), dep)
    return list(unique.values())
