import { HashRouter, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/shell";
import { SessionProvider } from "./lib/session";
import { ThemeProvider } from "./lib/theme";
import { WorkspaceProvider } from "./lib/workspace";
import Activity from "./pages/Activity";
import BackendAssessment from "./pages/BackendAssessment";
import Developer from "./pages/Developer";
import Developers from "./pages/Developers";
import EvidenceExplorer from "./pages/EvidenceExplorer";
import Insights from "./pages/Insights";
import NotFound from "./pages/NotFound";
import Overview from "./pages/Overview";
import Repositories from "./pages/Repositories";
import RepositoryDetail from "./pages/RepositoryDetail";

// Hash routing is kept: FastAPI serves the built SPA as static files with no
// server-side fallback, and the OAuth callback lands on /#/me and
// /#/developers/{username}?job=... (see app/api/routes_auth.py).
export default function App() {
  return (
    <ThemeProvider>
      <SessionProvider>
        <WorkspaceProvider>
          <HashRouter>
            <AppShell>
              <Routes>
                <Route path="/" element={<Overview />} />
                <Route path="/repositories" element={<Repositories />} />
                <Route path="/repositories/:owner/:name" element={<RepositoryDetail />} />
                <Route path="/developers" element={<Developers />} />
                <Route path="/developers/:username" element={<Developer />} />
                <Route path="/me" element={<Developer self />} />
                <Route path="/me/assessment" element={<BackendAssessment />} />
                <Route path="/activity" element={<Activity />} />
                <Route path="/insights" element={<Insights />} />
                <Route path="/evidence" element={<EvidenceExplorer />} />
                <Route path="*" element={<NotFound />} />
              </Routes>
            </AppShell>
          </HashRouter>
        </WorkspaceProvider>
      </SessionProvider>
    </ThemeProvider>
  );
}
