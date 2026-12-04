"""Time real GitHub syncs and count the API calls they make.

python -m benchmarks.sync_run USERNAME [--runs 3]

Syncs run without a token (public data only, 60 requests/hour) into the
database in BENCH_DATABASE_URL. Use a throwaway database.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

import httpx
from app import _loop
from app.config import Settings
from app.database import build_engine, build_session_factory
from app.github import GitHubClient
from app.models import GithubEvent, Repository
from app.schema import ensure_database_schema
from app.services.ingestion import IngestionService
from sqlalchemy import func, select


async def main(username: str, runs: int) -> None:
    settings = Settings(
        _env_file=None,
        database_url=os.environ["BENCH_DATABASE_URL"],
        github_token=None,
    )
    calls = 0

    async def count_call(_: httpx.Request) -> None:
        nonlocal calls
        calls += 1

    engine = build_engine(settings.database_url)
    await ensure_database_schema(engine)
    sessions = build_session_factory(engine)
    async with httpx.AsyncClient(
        base_url=settings.github_api_url,
        headers={"User-Agent": "trace/0.3"},
        timeout=settings.github_timeout_seconds,
        event_hooks={"request": [count_call]},
    ) as http:
        service = IngestionService(GitHubClient(settings, client=http), sessions)
        for run in range(1, runs + 1):
            calls = 0
            start = time.perf_counter()
            result = await service.run(username)
            elapsed = time.perf_counter() - start
            async with sessions() as session:
                events = await session.scalar(
                    select(func.count()).select_from(GithubEvent)
                )
                repos = await session.scalar(
                    select(func.count()).select_from(Repository)
                )
            print(
                f"run {run}: {elapsed:.2f} s, {calls} GitHub calls, "
                f"{result.events_fetched} events fetched, "
                f"{result.events_persisted} new, "
                f"{result.events_duplicates} duplicates skipped; "
                f"rows now: {events} events, {repos} repositories"
            )
    await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("username")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    _loop.configure_asyncio_policy()
    asyncio.run(main(args.username, args.runs))
