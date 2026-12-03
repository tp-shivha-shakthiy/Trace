import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { listDevelopers } from "../api";
import type { DeveloperListItem } from "../types";

export default function Home({ meUsername }: { meUsername?: string }) {
  const navigate = useNavigate();
  const [username, setUsername] = useState("");
  const [developers, setDevelopers] = useState<DeveloperListItem[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    listDevelopers()
      .then(setDevelopers)
      .catch(() => setDevelopers([]))
      .finally(() => setLoading(false));
  }, []);

  function submit(event: React.FormEvent) {
    event.preventDefault();
    const name = username.trim();
    if (name) {
      const route =
        meUsername && name.toLowerCase() === meUsername.toLowerCase()
          ? "/me"
          : `/developers/${encodeURIComponent(name)}`;
      navigate(route);
    }
  }

  return (
    <div className="home">
      <section className="hero">
        <h1>Developer domain intelligence</h1>
        <p className="lede">
          TRACE ingests GitHub activity, normalizes it into events, and
          produces an explainable <em>domain profile</em> — domains, evidence
          scores, and the reasons behind them.
        </p>
        <form className="search" onSubmit={submit}>
          <input
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="GitHub username, e.g. octocat"
            aria-label="GitHub username"
          />
          <button type="submit">Trace</button>
        </form>
        <p className="muted">
          {meUsername ? (
            "New username? Enter it above — TRACE will sync it from GitHub."
          ) : (
            <>
              <a href="/auth/github">Connect GitHub</a> to build profiles from
              real activity, or open the demo below to see an example.
            </>
          )}
        </p>
      </section>

      <section className="card">
        <h2>Synced developers</h2>
        {loading ? (
          <p className="muted">Loading…</p>
        ) : developers.length === 0 ? (
          <p className="muted">
            {meUsername
              ? "No developers synced yet. Search for one above."
              : "Connect GitHub to see the developers you have synced."}
          </p>
        ) : (
          <ul className="dev-list">
            {developers.map((dev) => (
              <li key={dev.username}>
                <Link
                  to={
                    meUsername &&
                    dev.username.toLowerCase() === meUsername.toLowerCase()
                      ? "/me"
                      : `/developers/${dev.username}`
                  }
                  className="dev-row"
                >
                  {dev.avatar_url ? (
                    <img
                      src={dev.avatar_url}
                      alt=""
                      className="avatar"
                      width={40}
                      height={40}
                    />
                  ) : (
                    <span className="avatar avatar-placeholder">
                      {dev.username.slice(0, 1).toUpperCase()}
                    </span>
                  )}
                  <span className="dev-name">
                    <span>
                      {dev.name || dev.username}
                      {dev.is_demo && (
                        <span className="pill demo-pill">demo</span>
                      )}
                    </span>
                    <small>@{dev.username}</small>
                  </span>
                  <span className="dev-stats">
                    {dev.total_events} events · {dev.public_repos} repos
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}