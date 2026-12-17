import { useEffect, useState, type ReactNode } from "react";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { allFindings, allRepositories } from "../lib/derive";
import { formatRelative } from "../lib/format";
import { useSession } from "../lib/session";
import { useTheme, type ThemePreference } from "../lib/theme";
import { useWorkspace } from "../lib/workspace";
import { Icon, type IconName } from "./Icon";
import { Avatar } from "./ui";

interface NavItem {
  to: string;
  label: string;
  icon: IconName;
  count?: number;
  end?: boolean;
}

export function ThemeToggle() {
  const { preference, setPreference } = useTheme();
  const options: Array<{ value: ThemePreference; label: string; icon: IconName }> = [
    { value: "light", label: "Light", icon: "sun" },
    { value: "dark", label: "Dark", icon: "moon" },
    { value: "system", label: "System", icon: "monitor" },
  ];
  return (
    <div className="segmented" role="radiogroup" aria-label="Color theme">
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          role="radio"
          aria-checked={preference === option.value}
          onClick={() => setPreference(option.value)}
          title={`${option.label} theme`}
        >
          <Icon name={option.icon} />
          <span>{option.label}</span>
        </button>
      ))}
    </div>
  );
}

function Sidebar({ onNavigate }: { onNavigate: () => void }) {
  const { me, logout } = useSession();
  const { profiles, members } = useWorkspace();
  const navigate = useNavigate();
  const repoCount = allRepositories(profiles).length;
  const findingCount = allFindings(profiles).length;

  const primary: NavItem[] = [
    { to: "/", label: "Overview", icon: "overview", end: true },
    { to: "/repositories", label: "Repositories", icon: "repo", count: repoCount },
    { to: "/developers", label: "Developers", icon: "developer", count: members.length },
    { to: "/activity", label: "Activity", icon: "activity" },
  ];
  const intelligence: NavItem[] = [
    { to: "/insights", label: "Engineering Insights", icon: "insight", count: findingCount },
    { to: "/evidence", label: "Evidence Explorer", icon: "evidence" },
  ];

  async function handleLogout() {
    await logout();
    onNavigate();
    navigate("/");
  }

  const renderItem = (item: NavItem) => (
    <NavLink key={item.to} to={item.to} end={item.end} className="nav-link" onClick={onNavigate}>
      <Icon name={item.icon} />
      <span>{item.label}</span>
      {item.count !== undefined && item.count > 0 && <span className="nav-count">{item.count}</span>}
    </NavLink>
  );

  return (
    <aside className="sidebar" id="primary-navigation" aria-label="Primary">
      <Link to="/" className="brand" onClick={onNavigate}>
        <span className="brand-mark" aria-hidden="true">
          <Icon name="layers" />
        </span>
        <span>
          TRACE
          <span className="brand-sub">Engineering intelligence</span>
        </span>
      </Link>

      <nav className="nav-section" aria-label="Workspace">
        <span className="nav-label">Workspace</span>
        {primary.map(renderItem)}
      </nav>

      <nav className="nav-section" aria-label="Intelligence">
        <span className="nav-label">Intelligence</span>
        {intelligence.map(renderItem)}
      </nav>

      <div className="sidebar-footer">
        <ThemeToggle />
        {me ? (
          <div className="stack" style={{ gap: "var(--space-2)" }}>
            <NavLink to="/me" className="nav-link" onClick={onNavigate}>
              <Avatar src={me.avatar_url} name={me.username} size="sm" />
              <span className="truncate">
                <span style={{ display: "block", color: "var(--text)" }} className="truncate">
                  {me.name || me.username}
                </span>
                <span className="mono subtle" style={{ fontSize: "var(--text-xs)" }}>
                  @{me.username}
                </span>
              </span>
            </NavLink>
            <button type="button" className="btn btn-ghost" style={{ justifyContent: "flex-start" }} onClick={handleLogout}>
              <Icon name="logout" /> Sign out
            </button>
          </div>
        ) : me === null ? (
          // /auth/github is a backend route; a full-page anchor (not a
          // router <Link>, which stays client-side) starts OAuth.
          <a href="/auth/github" className="btn btn-primary">
            <Icon name="github" /> Connect GitHub
          </a>
        ) : null}
      </div>
    </aside>
  );
}

function TopBar({ onOpenNav, navOpen }: { onOpenNav: () => void; navOpen: boolean }) {
  const { me } = useSession();
  const { status, pendingCount, loadedAt, refresh, members } = useWorkspace();
  const loading = status === "loading" || pendingCount > 0;
  const scope =
    me === undefined
      ? "Checking session…"
      : me
        ? `${members.length} ${members.length === 1 ? "developer" : "developers"} in your workspace`
        : "Signed out · demo workspace";

  return (
    <header className="topbar">
      <button
        type="button"
        className="btn btn-icon btn-ghost menu-button"
        onClick={onOpenNav}
        aria-label="Open navigation"
        aria-expanded={navOpen}
        aria-controls="primary-navigation"
      >
        <Icon name="menu" />
      </button>
      <div className="topbar-scope">
        <span className="truncate">{scope}</span>
        {loadedAt && !loading && (
          <span className="mono subtle hide-sm" title={new Date(loadedAt).toLocaleString()}>
            · loaded {formatRelative(loadedAt)}
          </span>
        )}
      </div>
      <div className="topbar-actions">
        <button
          type="button"
          className="btn btn-ghost"
          onClick={() => void refresh()}
          disabled={loading}
          aria-label="Reload workspace data"
        >
          {loading ? <span className="spinner" aria-hidden="true" /> : <Icon name="refresh" />}
          <span className="hide-sm">{loading ? "Loading" : "Reload"}</span>
        </button>
        {me === null && (
          <a href="/auth/github" className="btn btn-primary">
            <Icon name="github" />
            <span className="hide-sm">Connect GitHub</span>
          </a>
        )}
      </div>
    </header>
  );
}

export function AppShell({ children }: { children: ReactNode }) {
  const [navOpen, setNavOpen] = useState(false);
  const location = useLocation();

  useEffect(() => {
    setNavOpen(false);
    window.scrollTo(0, 0);
  }, [location.pathname]);

  useEffect(() => {
    if (!navOpen) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setNavOpen(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navOpen]);

  return (
    <div className="shell" data-nav-open={navOpen}>
      <a href="#main-content" className="skip-link" onClick={(e) => {
        e.preventDefault();
        document.getElementById("main-content")?.focus();
      }}>
        Skip to content
      </a>
      <Sidebar onNavigate={() => setNavOpen(false)} />
      <button
        type="button"
        className="scrim"
        aria-label="Close navigation"
        tabIndex={navOpen ? 0 : -1}
        onClick={() => setNavOpen(false)}
      />
      <div className="main">
        <TopBar onOpenNav={() => setNavOpen(true)} navOpen={navOpen} />
        <main id="main-content" className="content" tabIndex={-1} style={{ outline: "none" }}>
          {children}
        </main>
        <footer className="footer-note">
          TRACE derives findings deterministically from synced repository metadata and activity.
          Scores are evidence signals, not verified expertise.
        </footer>
      </div>
    </div>
  );
}
