import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import {
  assessedFixture,
  jsonResponse,
  notAvailableFixture,
} from "../test/assessmentFixture";
import type { BackendAssessment as Assessment } from "../types";
import BackendAssessment from "./BackendAssessment";

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function renderPage(responses: Array<() => Response>, initial = "/me/assessment") {
  const fetchMock = vi.fn(async () => {
    const next = responses.length > 1 ? responses.shift()! : responses[0];
    return next();
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <MemoryRouter initialEntries={[initial]}>
      <Routes>
        <Route
          path="/me/assessment"
          element={
            <>
              <BackendAssessment />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
  return fetchMock;
}

function withAssessment(overrides: Partial<Assessment>): () => Response {
  return () => jsonResponse({ ...assessedFixture(), ...overrides });
}

function signalCard(title: string): HTMLElement {
  return screen.getByRole("article", { name: title });
}

describe("BackendAssessment page states", () => {
  it("shows a loading state, then the assessment", async () => {
    renderPage([withAssessment({})]);
    expect(screen.getByText("Loading your assessment…")).toBeTruthy();
    expect(await screen.findByText("Sync finished, with coverage caveats.")).toBeTruthy();
  });

  it("asks to connect GitHub when the session is missing", async () => {
    renderPage([() => jsonResponse({ detail: "Not authenticated" }, 401)]);
    expect(await screen.findByText("Not connected")).toBeTruthy();
    expect(screen.getByRole("link", { name: /Connect GitHub/ }).getAttribute("href")).toBe(
      "/auth/github?next=/me/assessment",
    );
  });

  it("shows an error with a working retry", async () => {
    const fetchMock = renderPage([
      () => jsonResponse({ detail: "Database unavailable" }, 503),
      withAssessment({}),
    ]);
    expect(await screen.findByText("Database unavailable")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Try again/ }));
    expect(await screen.findByText("Sync finished, with coverage caveats.")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("explains a missing assessment instead of showing empty signals", async () => {
    renderPage([() => jsonResponse(notAvailableFixture())]);
    expect(await screen.findByText("No deep-sync records yet")).toBeTruthy();
    expect(screen.getByText(/No deep sync has run for your account yet/)).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Signals" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Limitations" })).toBeTruthy();
  });

  it("explains a missing assessment while a deep sync is already running", async () => {
    const base = notAvailableFixture();
    renderPage([
      () => jsonResponse({ ...base, sync: { ...base.sync, state: "running", job_id: "job-2" } }),
    ]);
    expect(await screen.findByText(/has not stored any yet/)).toBeTruthy();
    expect(screen.getByText(/still running/)).toBeTruthy();
  });

  it("says when records exist but show no implementation evidence", async () => {
    renderPage([withAssessment({ assessment_status: "insufficient_evidence" })]);
    expect(await screen.findByText("No implementation evidence.")).toBeTruthy();
    expect(screen.getByText(/This is not evidence that you lack these abilities/)).toBeTruthy();
  });

  it.each([
    [{ state: "paused", paused_reason: "rate_limit" }, /paused \(rate_limit\)/],
    [{ state: "running" }, /still running/],
    [{ state: "failed" }, /last deep sync failed/],
    [{ state: "succeeded", deep_incomplete: true }, /reported incomplete data/],
    [{ state: "succeeded", deep_incomplete: null }, /did not report whether/],
  ] as const)("marks the assessment provisional for sync %o", async (sync, reason) => {
    const base = assessedFixture();
    renderPage([
      withAssessment({
        provisional: true,
        sync: { ...base.sync, paused_reason: null, deep_incomplete: false, ...sync, provisional: true },
      }),
    ]);
    expect(await screen.findByText("Provisional.")).toBeTruthy();
    expect(screen.getByText(reason)).toBeTruthy();
    expect(screen.queryByText("Complete for the covered data.")).toBeNull();
    expect(screen.queryByText("Sync finished, with coverage caveats.")).toBeNull();
  });

  it("says complete only when the finished sync left no coverage caveats", async () => {
    const base = assessedFixture();
    renderPage([withAssessment({ signals: base.signals.map((s) => ({ ...s, caveats: [] })) })]);
    expect(await screen.findByText("Complete for the covered data.")).toBeTruthy();
    expect(screen.queryByText("Sync finished, with coverage caveats.")).toBeNull();
  });

  it("does not call a finished sync with caveats complete (M2.3)", async () => {
    renderPage([withAssessment({})]);
    expect(await screen.findByText("Sync finished, with coverage caveats.")).toBeTruthy();
    expect(screen.queryByText("Complete for the covered data.")).toBeNull();
    expect(screen.queryByText(/reported no missing data/)).toBeNull();
  });

  it("refreshes in place", async () => {
    const fetchMock = renderPage([withAssessment({})]);
    await screen.findByText("Sync finished, with coverage caveats.");
    fireEvent.click(screen.getByRole("button", { name: /Refresh/ }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(await screen.findByRole("button", { name: /Refresh/ })).toBeTruthy();
  });
});

describe("signals", () => {
  it("shows all six signals and rates only what the API rates", async () => {
    renderPage([withAssessment({})]);
    await screen.findByText("Sync finished, with coverage caveats.");

    expect(screen.getAllByRole("article")).toHaveLength(6);
    expect(within(signalCard("API development")).getByText("Moderate evidence")).toBeTruthy();
    expect(within(signalCard("Persistence")).getByText("Limited evidence")).toBeTruthy();
    expect(within(signalCard("Backend testing")).getByText("Insufficient evidence")).toBeTruthy();
    const frameworks = signalCard("Backend frameworks and technologies");
    expect(within(frameworks).getByText("Rated per technology")).toBeTruthy();
    expect(within(frameworks).queryByText("Corroborated usage")).toBeNull();
    expect(within(signalCard("Pull requests and reviews")).getByText("Not rated")).toBeTruthy();
    expect(
      within(signalCard("Contribution ownership and attribution")).getByText("Not rated"),
    ).toBeTruthy();
  });

  it("gives the frameworks signal no level when no technology is recognised", async () => {
    const base = assessedFixture();
    renderPage([
      withAssessment({
        technologies: [],
        signals: base.signals.map((s) =>
          s.key === "frameworks"
            ? { ...s, level: null, metrics: { technologies: 0, corroborated: 0, authored_manifest_change: 0, observed_only: 0 } }
            : s,
        ),
      }),
    ]);
    const card = signalCard((await screen.findByText("Backend frameworks and technologies")).textContent!);
    expect(within(card).getByText("No level")).toBeTruthy();
    expect(within(card).queryByText("Not rated")).toBeNull();
  });

  it("never shows percentages or numeric scores", async () => {
    renderPage([withAssessment({})]);
    await screen.findByText("Sync finished, with coverage caveats.");
    expect(document.body.textContent).not.toMatch(/\d\s*%|score/i);
  });

  it("explains the rating and its limits, and refers to its caveats", async () => {
    renderPage([withAssessment({})]);
    const card = signalCard((await screen.findByText("API development")).textContent!);
    expect(within(card).getByText("Why this rating")).toBeTruthy();
    expect(within(card).getByText(/3\+ distinct paths/)).toBeTruthy();
    expect(within(card).getByText("API design quality.")).toBeTruthy();
    expect(card.textContent).toMatch(
      /1 coverage caveat applies to this signal \(changed files\), listed under Coverage by stream/,
    );
    expect(within(card).queryByText(/without a complete changed-file list/)).toBeNull();
    expect(within(card).getByText("1 of 120 evidence items listed · 1 corroborating PR")).toBeTruthy();
  });
});

describe("evidence exploration", () => {
  it("opens a signal's evidence with provenance and keeps it in the URL", async () => {
    renderPage([withAssessment({})]);
    await screen.findByText("Sync finished, with coverage caveats.");

    fireEvent.click(screen.getByRole("button", { name: "Inspect evidence for API development" }));

    expect(screen.getByTestId("location").textContent).toBe("?signal=api");
    const panel = screen.getByRole("region", { name: "Evidence: API development" });
    expect(within(panel).getByText("app/api/routes.py")).toBeTruthy();
    expect(within(panel).getByText("@ aaaaaaa")).toBeTruthy();
    expect(within(panel).getAllByRole("link", { name: /GitHub/ })[0].getAttribute("href")).toBe(
      `https://github.com/octocat/api/commit/${"a".repeat(40)}`,
    );
    expect(within(panel).getByText("Path is under an API directory (api/).")).toBeTruthy();
    expect(
      within(panel).getByText(/also in octocat\/api-fork \(counted once toward\s+strength\)/),
    ).toBeTruthy();
    expect(within(panel).getByText("Add orders endpoint")).toBeTruthy();
    // The corroborating PR is not one of the 120, so it is counted apart, as on the card.
    expect(
      within(panel).getByText(/Showing 1 of 120 evidence items .* Plus 1 corroborating PR, counted separately/),
    ).toBeTruthy();

    fireEvent.click(within(panel).getByRole("button", { name: "Close evidence" }));
    expect(screen.queryByRole("region", { name: "Evidence: API development" })).toBeNull();
    expect(screen.getByTestId("location").textContent).toBe("");
  });

  it("restores the evidence focus from the URL", async () => {
    renderPage([withAssessment({})], "/me/assessment?signal=pull_requests");
    const panel = await screen.findByRole("region", { name: "Evidence: Pull requests and reviews" });
    expect(within(panel).getByText("reviewed")).toBeTruthy();
    expect(within(panel).getByText("Fix pagination")).toBeTruthy();
  });

  it("names a referenced record the response did not include", async () => {
    const base = assessedFixture();
    renderPage(
      [withAssessment({ evidence: base.evidence.filter((e) => e.id !== "file-routes") })],
      "/me/assessment?signal=api",
    );
    const panel = await screen.findByRole("region", { name: "Evidence: API development" });
    expect(within(panel).getByText("file-routes")).toBeTruthy();
    expect(within(panel).getByText(/was not included in the response/)).toBeTruthy();
  });
});

describe("evidence counts", () => {
  it("still reports the cap when corroborating PRs would fill the gap", async () => {
    const base = assessedFixture();
    // 1 of 2 listed plus 1 corroborating PR: adding them would hide that one is missing.
    const signals = base.signals.map((s) => (s.key === "api" ? { ...s, evidence_total: 2 } : s));
    renderPage([withAssessment({ signals })], "/me/assessment?signal=api");
    const panel = await screen.findByRole("region", { name: "Evidence: API development" });
    expect(within(panel).getByText(/Showing 1 of 2 evidence items/)).toBeTruthy();
  });

  it("shows no cap when every evidence item is listed", async () => {
    const base = assessedFixture();
    const signals = base.signals.map((s) => (s.key === "api" ? { ...s, evidence_total: 1 } : s));
    renderPage([withAssessment({ signals })], "/me/assessment?signal=api");
    const panel = await screen.findByRole("region", { name: "Evidence: API development" });
    expect(within(panel).queryByText(/Showing/)).toBeNull();
    expect(within(panel).getByText(/Source: evidence\[\].*Plus 1 corroborating PR, counted separately/)).toBeTruthy();
  });
});

describe("technology evidence", () => {
  it("separates observed dependencies from corroborated usage", async () => {
    renderPage([withAssessment({})]);
    await screen.findByText("Sync finished, with coverage caveats.");

    const observed = screen.getByRole("region", { name: "Observed dependency" });
    expect(within(observed).getByText("Redis")).toBeTruthy();
    expect(
      within(observed).getByText("Only declared in a manifest. No authored work links you to it."),
    ).toBeTruthy();
    expect(within(observed).queryByText("FastAPI")).toBeNull();

    const corroborated = screen.getByRole("region", { name: "Corroborated usage" });
    expect(within(corroborated).getByText("FastAPI")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "In a manifest you edited" })).toBeNull();
  });

  it("labels a manifest edit without claiming each dependency", async () => {
    const base = assessedFixture();
    const technologies = base.technologies.map((t) =>
      t.key === "redis"
        ? {
            ...t,
            level: "authored_manifest_change" as const,
            repositories: t.repositories.map((r) => ({ ...r, level: "authored_manifest_change" as const })),
          }
        : t,
    );
    renderPage([withAssessment({ technologies })]);
    const region = await screen.findByRole("region", { name: "In a manifest you edited" });
    expect(within(region).getByText("Redis")).toBeTruthy();
    expect(within(region).getByText(/does not show you added or changed this dependency/)).toBeTruthy();
    expect(screen.queryByText("Authored manifest change")).toBeNull();
  });

  it("lists a dependency-only technology as declared, never as usage", async () => {
    renderPage([withAssessment({})], "/me/assessment?technology=redis");
    const panel = await screen.findByRole("region", { name: "Evidence: Redis" });
    expect(within(panel).getByRole("region", { name: "Declared dependencies (observed only)" })).toBeTruthy();
    expect(within(panel).queryByRole("region", { name: "Authored usage" })).toBeNull();
    expect(within(panel).getByText("redis declared in requirements.txt.")).toBeTruthy();
  });

  it("groups corroborated usage apart from the declaration", async () => {
    renderPage([withAssessment({})], "/me/assessment?technology=fastapi");
    const panel = await screen.findByRole("region", { name: "Evidence: FastAPI" });
    expect(
      within(within(panel).getByRole("region", { name: "Authored usage" })).getByText("app/api/routes.py"),
    ).toBeTruthy();
    expect(
      within(
        within(panel).getByRole("region", { name: "Declared dependencies (observed only)" }),
      ).getByText("fastapi declared in requirements.txt."),
    ).toBeTruthy();
  });
});

describe("coverage and limitations", () => {
  it("reports each stream on its own and lists caveats once", async () => {
    const base = assessedFixture();
    const caveat = base.signals[1].caveats[0];
    renderPage([
      withAssessment({
        // The same caveat appears on every signal that relies on the stream.
        signals: base.signals.map((s) => ({ ...s, caveats: [caveat] })),
        coverage: [
          {
            ...base.coverage[0],
            commits: { ...base.coverage[0].commits, window_complete: false },
            pulls: { ...base.coverage[0].pulls, status: "forbidden", listing_complete: null },
          },
        ],
      }),
    ]);
    const panel = await screen.findByRole("region", { name: "Coverage by stream" });
    const row = panel.querySelector<HTMLElement>('tr[data-repository="octocat/api"]')!;
    expect(within(row).getByText("window incomplete")).toBeTruthy();
    expect(within(row).getByText("forbidden")).toBeTruthy();
    expect(within(row).getByText("unknown")).toBeTruthy();
    expect(within(row).getByText("1 current")).toBeTruthy();
    expect(within(panel).getByText("1 coverage caveat.")).toBeTruthy();
    // The full text appears once on the whole page; signals only refer to it.
    expect(screen.getAllByText(/without a complete changed-file list/)).toHaveLength(1);
    expect(within(panel).getByText(/without a complete changed-file list/)).toBeTruthy();
  });

  it("moves focus from a signal to the shared caveat list and keeps the route", async () => {
    renderPage([withAssessment({})]);
    fireEvent.click(
      await screen.findByRole("button", { name: "Show coverage caveats for API development" }),
    );
    const list = screen.getByRole("group", { name: "Coverage caveats" });
    expect(document.activeElement).toBe(list);
    expect(within(list).getByText(/without a complete changed-file list/)).toBeTruthy();
    expect(screen.getByTestId("location").textContent).toBe("");
  });

  it("reports repositories that were never synced apart from covered ones", async () => {
    const base = assessedFixture();
    renderPage([
      withAssessment({
        coverage: [
          base.coverage[0],
          {
            ...base.coverage[0],
            repository: "octocat/capped",
            selection_status: "excluded_limit",
            coverage_state: "excluded_by_cap",
          },
        ],
      }),
    ]);
    expect(await screen.findByText(/1 with deep-sync coverage/)).toBeTruthy();
    expect(screen.getByText(/1 not synced/)).toBeTruthy();
    const panel = screen.getByRole("region", { name: "Coverage by stream" });
    const row = panel.querySelector<HTMLElement>('tr[data-repository="octocat/capped"]')!;
    expect(within(row).getByText("Not selected: repository cap")).toBeTruthy();
  });

  it("says where a fork's shared commits are counted", async () => {
    const base = assessedFixture();
    renderPage([
      withAssessment({
        ownership: [
          ...base.ownership,
          {
            ...base.ownership[0],
            repository: "octocat/api-fork",
            is_fork: true,
            authored_commits: 0,
            authored_paths: { api: 0, persistence: 0, testing: 0 },
            shared_commits_counted_elsewhere: 2,
            shared_sha_repositories: ["octocat/api"],
          },
        ],
      }),
    ]);
    expect(await screen.findByText(/Shares commits with octocat\/api · 2 counted there/)).toBeTruthy();
  });

  it("reports excluded totals beyond the listed records", async () => {
    renderPage([withAssessment({})]);
    const panel = await screen.findByRole("region", { name: "Excluded records" });
    expect(within(panel).getByText(/Listing 1 of 140/)).toBeTruthy();
    // Names only what the API lists: no claim that lock or generated files appear here.
    const description = within(panel).getByText(/Commits and changed files the rules set aside/);
    expect(description.textContent).toMatch(/generic paths without a matching dependency/);
    expect(description.textContent).toMatch(/Vendored, lock and generated files are skipped without being listed/);
    expect(description.textContent).not.toMatch(/Your commits/);
    // Once in the by-reason summary, once on the listed record.
    expect(within(panel).getAllByText("Merge commit")).toHaveLength(2);
  });

  it("lists unclassified files as uncounted, with their reason and link", async () => {
    renderPage([withAssessment({})]);
    const panel = await screen.findByRole("region", { name: "Unclassified files" });
    expect(within(panel).getByText(/They are not evidence and do not affect any signal/)).toBeTruthy();
    expect(within(panel).getByText("backend/server.js")).toBeTruthy();
    expect(within(panel).getByText(/8 commits, last/)).toBeTruthy();
    expect(within(panel).getByText(/May be backend work/)).toBeTruthy();
    expect(within(panel).getByRole("link", { name: /GitHub/ }).getAttribute("href")).toMatch(
      /octocat\/shop\/commit/,
    );
    expect(within(panel).queryByText(/missed/i)).toBeNull();
  });

  it("reports unclassified totals beyond the listed files", async () => {
    renderPage([withAssessment({ unclassified_total: 120 })]);
    const panel = await screen.findByRole("region", { name: "Unclassified files" });
    expect(within(panel).getByText(/Listing 1 of 120/)).toBeTruthy();
  });

  it("omits the unclassified panel when there is nothing to report", async () => {
    renderPage([
      withAssessment({ unclassified: [], unclassified_total: 0, unclassified_by_reason: {} }),
    ]);
    await screen.findByRole("region", { name: "Limitations" });
    expect(screen.queryByRole("region", { name: "Unclassified files" })).toBeNull();
  });

  it("shows the API's limitations verbatim", async () => {
    renderPage([withAssessment({})]);
    const panel = await screen.findByRole("region", { name: "Limitations" });
    expect(within(panel).getByText(/It is not a skill or seniority rating./)).toBeTruthy();
  });
});
