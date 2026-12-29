"""A fake GitHub for deep (M1.5) ingestion tests.

Serves, through ``httpx.MockTransport``:

* ``GET /rate_limit`` and ``x-ratelimit-*`` headers on every response, from
  a simple counter (``limit``/``remaining``/``reset``), or scripted values;
* ``GET /user/repos`` (owned, ``sort=pushed`` newest first) with ``Link``;
* ``GET /repos/{o}/{r}/commits?author&since&until&page`` filtered by
  committer date, **in a shuffled order** (GitHub does not document one), so
  the order-independent cut is exercised;
* ``GET /repos/{o}/{r}/commits/{ref}[?page=N]``: the head SHA (``Accept:
  ...sha``) or one page of a commit's detail: stats and up to 300 ``files``
  per page with a ``Link`` to the next, at most 3,000 files in all (GitHub's
  ceiling). Files are modified with a patch, or binary (no patch, no line
  changes), or renamed (``previous_filename``, no patch);
* ``GET /repos/{o}/{r}/pulls``: pull requests, most recently updated first,
  paginated by ``per_page``; ``/pulls/{n}/reviews``: their reviews;
* ``GET /repos/{o}/{r}/git/trees/{sha}?recursive=1`` and ``/git/blobs/{sha}``:
  the repository's ``files`` (path -> text) as a git tree and base64 blobs;
* scripted failures per path (``fail[path] = [status, ...]``) or per page of
  a commit's detail (``fail_pages[(path, page)] = [status, ...]``).

Every request is recorded in ``requests`` for assertions such as "no detail
was fetched twice". Nothing here talks to the network.
"""

from __future__ import annotations

import base64
import hashlib
import random
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from app.config import Settings
from app.github import GitHubClient
from app.normalizers import parse_iso

LOGIN = "octocat"
GITHUB_ID = 1
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def blob_sha(text: str) -> str:
    """Git's blob SHA of ``text``."""
    data = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def sha_for(*parts) -> str:
    return hashlib.sha1("-".join(map(str, parts)).encode()).hexdigest()


def make_commit(
    repo: str, idx: int, committed_at: datetime, *, login: str = LOGIN
) -> dict:
    sha = sha_for(repo, idx)
    return {
        "sha": sha,
        "html_url": f"https://github.com/{repo}/commit/{sha}",
        "commit": {
            "message": f"commit {idx} in {repo}",
            "author": {
                "name": "Mona",
                "email": "mona@example.com",  # must never be stored
                "date": iso(committed_at - timedelta(minutes=5)),
            },
            "committer": {
                "name": "Mona",
                "email": "mona@example.com",
                "date": iso(committed_at),
            },
        },
        "author": {"id": GITHUB_ID, "login": login},
        "committer": {"id": GITHUB_ID, "login": login},
        "parents": [{"sha": sha_for(repo, idx - 1)}],
    }


def make_pull(
    repo: str,
    number: int,
    updated_at: datetime,
    *,
    author_id: int = GITHUB_ID,
    login: str = LOGIN,
    state: str = "open",
    merged: bool = False,
    body: str | None = "Describes the change.",
    head: int = 1,
) -> dict:
    """A raw pull request as GitHub lists it (fields TRACE ignores included)."""
    closed_at = iso(updated_at) if state == "closed" else None
    return {
        "id": 900_000 + number,
        "number": number,
        "state": state,
        "title": f"PR {number} in {repo}",
        "body": body,
        "user": {"id": author_id, "login": login},
        "created_at": iso(updated_at - timedelta(days=2)),
        "updated_at": iso(updated_at),
        "closed_at": closed_at,
        "merged_at": closed_at if merged else None,
        "base": {"ref": "main", "sha": sha_for(repo, 0)},
        "head": {"ref": f"feature-{number}", "sha": sha_for(f"{repo}#{number}", head)},
        "diff_url": f"https://github.com/{repo}/pull/{number}.diff",
        "draft": False,
    }


def make_review(review_id: int, state: str, submitted_at: datetime | None) -> dict:
    return {
        "id": review_id,
        "user": {"id": 5000 + review_id, "login": f"reviewer{review_id}"},
        "state": state,
        "submitted_at": iso(submitted_at) if submitted_at else None,
        "body": "a reviewer's comment (never stored)",
        "commit_id": "c" * 40,
    }


def fake_file(i: int) -> dict:
    """The i-th changed file of a fake commit (deterministic mix)."""
    if i % 11 == 10:
        return {
            "filename": f"f{i}.py",
            "previous_filename": f"old/f{i}.py",
            "status": "renamed",
            "additions": 0,
            "deletions": 0,
            "changes": 0,
        }
    if i % 7 == 6:
        return {
            "filename": f"f{i}.png",
            "status": "added",
            "additions": 0,
            "deletions": 0,
            "changes": 0,
        }
    return {
        "filename": f"f{i}.py",
        "status": "modified",
        "additions": i % 5 + 1,
        "deletions": i % 3,
        "changes": i % 5 + 1 + i % 3,
        "patch": f"@@ -1 +1 @@ secret source line {i}",
        "contents_url": f"https://api.github.com/repos/x/y/contents/f{i}.py",
    }


def make_repo_payload(idx: int, pushed_at: datetime, *, name: str | None = None):
    name = name or f"deep-{idx}"
    return {
        "id": 5000 + idx,
        "name": name,
        "full_name": f"{LOGIN}/{name}",
        "owner": {"id": GITHUB_ID, "login": LOGIN},
        "description": None,
        "html_url": f"https://github.com/{LOGIN}/{name}",
        "homepage": None,
        "default_branch": "main",
        "language": "Python",
        "topics": [],
        "fork": False,
        "private": idx % 2 == 1,
        "stargazers_count": 0,
        "forks_count": 0,
        "open_issues_count": 0,
        "watchers_count": 0,
        "created_at": "2020-01-01T00:00:00Z",
        "updated_at": iso(pushed_at),
        "pushed_at": iso(pushed_at),
    }


@dataclass
class FakeGitHub:
    repos: list[dict] = field(default_factory=list)
    # full_name -> list of raw commits (default branch)
    commits: dict[str, list[dict]] = field(default_factory=dict)
    # sha -> number of changed files reported by the detail
    files: dict[str, int] = field(default_factory=dict)
    default_files: int = 0
    # sha -> the exact `files` entries of its detail (instead of `files`)
    patched: dict[str, list[dict]] = field(default_factory=dict)
    # GitHub lists at most this many files of a commit; raise it to simulate
    # GitHub linking past its documented ceiling.
    file_ceiling: int = 3000
    # full_name -> raw pull requests; (full_name, number) -> raw reviews
    pulls: dict[str, list[dict]] = field(default_factory=dict)
    reviews: dict[tuple[str, int], list[dict]] = field(default_factory=dict)
    # full_name -> {path: text} served as the git tree and blobs
    files_by_repo: dict[str, dict[str, str]] = field(default_factory=dict)
    # full_names whose tree GitHub reports as truncated
    truncated_trees: set[str] = field(default_factory=set)
    # full_name -> head sha (default: newest commit's sha)
    heads: dict[str, str] = field(default_factory=dict)
    # path -> list of statuses to return before succeeding (consumed)
    fail: dict[str, list[int]] = field(default_factory=dict)
    # (detail path, page) -> statuses to return before succeeding (consumed)
    fail_pages: dict[tuple[str, int], list[int]] = field(default_factory=dict)
    limit: int = 5000
    remaining: int = 5000
    reset: int = int((NOW + timedelta(hours=1)).timestamp())
    # Respond to the Nth deep request (1-based, /rate_limit excluded) with a
    # primary rate-limit 403.
    primary_limit_at: int | None = None
    send_headers: bool = True
    seed: int = 7
    requests: list[str] = field(default_factory=list)

    def counts(self) -> Counter:
        return Counter(self.requests)

    def detail_requests(self) -> Counter:
        return Counter(
            path
            for path in self.requests
            if "/commits/" in path and not path.endswith("/main")
        )

    def _headers(self) -> dict[str, str]:
        if not self.send_headers:
            return {}
        return {
            "x-ratelimit-limit": str(self.limit),
            "x-ratelimit-remaining": str(self.remaining),
            "x-ratelimit-reset": str(self.reset),
            "x-ratelimit-resource": "core",
        }

    def _json(self, body, status=200, link: bool = False) -> httpx.Response:
        headers = self._headers()
        if link:
            headers["link"] = '<https://api.github.com/next>; rel="next"'
        return httpx.Response(status, json=body, headers=headers)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        if path == "/rate_limit":
            return self._json(
                {
                    "resources": {
                        "core": {
                            "limit": self.limit,
                            "remaining": self.remaining,
                            "reset": self.reset,
                        }
                    }
                }
            )
        self.requests.append(path)
        if self.primary_limit_at is not None and len(self.requests) == (
            self.primary_limit_at
        ):
            return httpx.Response(
                403,
                json={"message": "API rate limit exceeded"},
                headers={
                    "x-ratelimit-limit": str(self.limit),
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(self.reset),
                },
            )
        self.remaining = max(self.remaining - 1, 0)
        if self.fail.get(path):
            status = self.fail[path].pop(0)
            return self._json({"message": "scripted failure"}, status=status)
        page_key = (path, int(params.get("page", "1")))
        if self.fail_pages.get(page_key):
            status = self.fail_pages[page_key].pop(0)
            return self._json({"message": "scripted failure"}, status=status)

        if path == "/user/repos":
            ordered = sorted(
                self.repos, key=lambda r: parse_iso(r["pushed_at"]), reverse=True
            )
            return self._page(ordered, params)

        parts = path.split("/")
        # /repos/{owner}/{name}/git/trees/{sha} and /git/blobs/{sha}
        if len(parts) == 7 and parts[1] == "repos" and parts[4] == "git":
            full_name = f"{parts[2]}/{parts[3]}"
            files = self.files_by_repo.get(full_name, {})
            if parts[5] == "trees":
                return self._json(
                    {
                        "sha": parts[6],
                        "tree": [{"path": "src", "type": "tree", "sha": "0" * 40}]
                        + [
                            {
                                "path": path,
                                "type": "blob",
                                "sha": blob_sha(text),
                                "size": len(text.encode()),
                            }
                            for path, text in sorted(files.items())
                        ],
                        "truncated": full_name in self.truncated_trees,
                    }
                )
            if parts[5] == "blobs":
                for text in files.values():
                    if blob_sha(text) == parts[6]:
                        return self._json(
                            {
                                "sha": parts[6],
                                "encoding": "base64",
                                "content": base64.b64encode(text.encode()).decode(),
                            }
                        )
            return self._json({"message": "Not Found"}, status=404)

        # /repos/{owner}/{name}/pulls[/{number}/reviews]
        if len(parts) >= 5 and parts[1] == "repos" and parts[4] == "pulls":
            full_name = f"{parts[2]}/{parts[3]}"
            if full_name not in self.pulls and not any(
                r["full_name"] == full_name for r in self.repos
            ):
                return self._json({"message": "Not Found"}, status=404)
            if len(parts) == 5:
                ordered = sorted(
                    self.pulls.get(full_name, []),
                    key=lambda p: (p["updated_at"], p["number"]),
                    reverse=True,
                )
                return self._page(ordered, params)
            if len(parts) == 7 and parts[6] == "reviews":
                return self._page(
                    self.reviews.get((full_name, int(parts[5])), []), params
                )
            return self._json({"message": "Not Found"}, status=404)

        # /repos/{owner}/{name}/commits[/{ref}]
        if len(parts) >= 5 and parts[1] == "repos" and parts[4] == "commits":
            full_name = f"{parts[2]}/{parts[3]}"
            if full_name not in self.commits and not any(
                r["full_name"] == full_name for r in self.repos
            ):
                return self._json({"message": "Not Found"}, status=404)
            commits = self.commits.get(full_name, [])
            if len(parts) == 5:
                return self._list(commits, params)
            ref = parts[5]
            if "sha" in request.headers.get("accept", ""):
                head = self.heads.get(full_name) or self._newest_sha(commits)
                if head is None:
                    return self._json({"message": "Git Repository is empty."}, 409)
                return httpx.Response(200, text=head, headers=self._headers())
            for commit in commits:
                if commit["sha"] == ref and ref in self.patched:
                    return self._json(
                        {**commit, "stats": {}, "files": self.patched[ref]}
                    )
                if commit["sha"] == ref:
                    listed = min(
                        self.files.get(ref, self.default_files), self.file_ceiling
                    )
                    page = int(params.get("page", "1"))
                    first = (page - 1) * 300
                    return self._json(
                        {
                            **commit,
                            "stats": {
                                "additions": 10,
                                "deletions": 2,
                                "total": 12,
                            },
                            "files": [
                                fake_file(i)
                                for i in range(first, min(first + 300, listed))
                            ],
                        },
                        link=first + 300 < listed,
                    )
            return self._json({"message": "No commit found"}, status=422)
        return self._json({"message": "Not Found"}, status=404)

    @staticmethod
    def _newest_sha(commits: list[dict]) -> str | None:
        if not commits:
            return None
        newest = max(commits, key=lambda c: c["commit"]["committer"]["date"])
        return newest["sha"]

    def _page(self, items: list[dict], params) -> httpx.Response:
        page = int(params.get("page", "1"))
        per_page = int(params.get("per_page", "30"))
        start = (page - 1) * per_page
        chunk = items[start : start + per_page]
        return self._json(chunk, link=start + per_page < len(items))

    def _list(self, commits: list[dict], params) -> httpx.Response:
        since = parse_iso(params.get("since"))
        until = parse_iso(params.get("until"))
        author = params.get("author")
        selected = [
            c
            for c in commits
            if (author is None or (c.get("author") or {}).get("login") == author)
            and (since is None or parse_iso(c["commit"]["committer"]["date"]) >= since)
            and (until is None or parse_iso(c["commit"]["committer"]["date"]) <= until)
        ]
        # A stable but arbitrary order: GitHub documents none.
        random.Random(self.seed).shuffle(selected)
        return self._page(selected, params)

    def client(self, settings: Settings) -> GitHubClient:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler),
            base_url="https://api.github.com",
        )
        return GitHubClient(settings, client=http)
