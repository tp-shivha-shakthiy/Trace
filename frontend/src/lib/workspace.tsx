/**
 * The workspace: every developer profile the current viewer may see.
 *
 * The backend is developer-centric. It has no repository, activity-feed or
 * findings endpoints, so workspace-wide views (Overview, Repositories,
 * Activity, Insights, Evidence) are derived on the client from the profiles
 * returned by the existing, owner-scoped endpoints:
 *
 *   GET /api/v1/developers             - developers visible to the viewer
 *   GET /api/v1/developers/{username}  - each fetched / demo profile
 *   GET /api/v1/me/profile             - the signed-in owner's full profile
 *
 * Nothing here widens access: a profile is only loaded when the list endpoint
 * (or the session) already says the viewer may read it.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ApiError, getMyProfile, getProfile, listDevelopers } from "../api";
import type { DeveloperListItem, DeveloperProfile } from "../types";
import { useSession } from "./session";

export type ProfileEntry =
  | { status: "loading" }
  | { status: "ready"; profile: DeveloperProfile }
  | { status: "error"; message: string };

export interface WorkspaceMember {
  item: DeveloperListItem;
  entry: ProfileEntry;
}

interface WorkspaceContextValue {
  status: "loading" | "ready" | "error";
  error: string | null;
  members: WorkspaceMember[];
  /** Profiles that loaded successfully, in list order. */
  profiles: DeveloperProfile[];
  /** Members whose profile is still loading. */
  pendingCount: number;
  /** Members whose profile failed to load. */
  failed: WorkspaceMember[];
  loadedAt: string | null;
  refresh: () => Promise<void>;
}

const WorkspaceContext = createContext<WorkspaceContextValue | null>(null);

const PROFILE_CONCURRENCY = 4;

function selfListItem(profile: DeveloperProfile): DeveloperListItem {
  return {
    username: profile.username,
    name: profile.name,
    avatar_url: profile.avatar_url,
    html_url: profile.html_url,
    public_repos: profile.public_repos,
    total_events: profile.summary.total_events,
    last_synced_at: null,
    is_demo: profile.is_demo,
  };
}

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const { me } = useSession();
  const [status, setStatus] = useState<WorkspaceContextValue["status"]>("loading");
  const [error, setError] = useState<string | null>(null);
  const [items, setItems] = useState<DeveloperListItem[]>([]);
  const [entries, setEntries] = useState<Record<string, ProfileEntry>>({});
  const [loadedAt, setLoadedAt] = useState<string | null>(null);
  const generation = useRef(0);

  const load = useCallback(async () => {
    if (me === undefined) return; // wait for the session check
    const run = ++generation.current;
    const isCurrent = () => run === generation.current;
    setStatus("loading");
    setError(null);

    let list: DeveloperListItem[];
    try {
      list = await listDevelopers();
    } catch (err) {
      if (!isCurrent()) return;
      setStatus("error");
      setError(err instanceof ApiError ? err.message : "Could not load developers");
      return;
    }
    if (!isCurrent()) return;

    const selfName = me?.username.toLowerCase();
    // Signed-in users always see their own profile, even before it appears
    // in the fetched-developers list.
    let selfProfile: DeveloperProfile | null = null;
    if (me && !list.some((d) => d.username.toLowerCase() === selfName)) {
      try {
        selfProfile = await getMyProfile();
      } catch {
        selfProfile = null;
      }
      if (!isCurrent()) return;
      if (selfProfile) list = [selfListItem(selfProfile), ...list];
    }

    const initial: Record<string, ProfileEntry> = {};
    for (const item of list) initial[item.username] = { status: "loading" };
    if (selfProfile) initial[selfProfile.username] = { status: "ready", profile: selfProfile };
    setItems(list);
    setEntries(initial);
    setStatus("ready");

    const queue = list.filter((item) => initial[item.username].status === "loading");
    const worker = async () => {
      for (let next = queue.shift(); next; next = queue.shift()) {
        const item = next;
        let entry: ProfileEntry;
        try {
          const isSelf = item.username.toLowerCase() === selfName;
          const profile = isSelf ? await getMyProfile() : await getProfile(item.username);
          entry = { status: "ready", profile };
        } catch (err) {
          entry = {
            status: "error",
            message: err instanceof ApiError ? err.message : "Profile failed to load",
          };
        }
        if (!isCurrent()) return;
        setEntries((prev) => ({ ...prev, [item.username]: entry }));
      }
    };
    await Promise.all(Array.from({ length: PROFILE_CONCURRENCY }, worker));
    if (isCurrent()) setLoadedAt(new Date().toISOString());
  }, [me]);

  useEffect(() => {
    void load();
  }, [load]);

  const value = useMemo<WorkspaceContextValue>(() => {
    const members = items.map((item) => ({
      item,
      entry: entries[item.username] ?? { status: "loading" as const },
    }));
    const profiles: DeveloperProfile[] = [];
    const failed: WorkspaceMember[] = [];
    let pendingCount = 0;
    for (const member of members) {
      if (member.entry.status === "ready") profiles.push(member.entry.profile);
      else if (member.entry.status === "error") failed.push(member);
      else pendingCount += 1;
    }
    return {
      status: me === undefined ? "loading" : status,
      error,
      members,
      profiles,
      pendingCount,
      failed,
      loadedAt,
      refresh: load,
    };
  }, [items, entries, status, error, loadedAt, load, me]);

  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>;
}

export function useWorkspace(): WorkspaceContextValue {
  const value = useContext(WorkspaceContext);
  if (!value) throw new Error("useWorkspace must be used inside WorkspaceProvider");
  return value;
}
