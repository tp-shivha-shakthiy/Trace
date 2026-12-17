import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { getMe, logout as apiLogout } from "../api";
import type { MeIdentity } from "../types";

interface SessionContextValue {
  /** `undefined` while the session is being checked, `null` when signed out. */
  me: MeIdentity | null | undefined;
  logout: () => Promise<void>;
}

const SessionContext = createContext<SessionContextValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<MeIdentity | null | undefined>(undefined);

  useEffect(() => {
    let active = true;
    getMe()
      .then((identity) => active && setMe(identity))
      .catch(() => active && setMe(null));
    return () => {
      active = false;
    };
  }, []);

  const logout = useCallback(async () => {
    await apiLogout();
    setMe(null);
  }, []);

  const value = useMemo(() => ({ me, logout }), [me, logout]);
  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionContextValue {
  const value = useContext(SessionContext);
  if (!value) throw new Error("useSession must be used inside SessionProvider");
  return value;
}

/** Route for a developer, sending the signed-in user's own name to /me. */
export function developerRoute(username: string, me: MeIdentity | null | undefined): string {
  return me && username.toLowerCase() === me.username.toLowerCase()
    ? "/me"
    : `/developers/${encodeURIComponent(username)}`;
}
