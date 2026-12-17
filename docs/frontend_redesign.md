# Frontend redesign: architecture assessment and backend gaps

## 1. What existed before

- **Stack:** React 19, React Router 7 (`HashRouter`), Vite 8, TypeScript 7. No UI,
  chart or state libraries, no ESLint, no frontend tests.
- **Routes:** `/` (search and developer list), `/me`, `/developers/:username`.
- **Files:** `api.ts` (fetch wrapper, sync polling), `types.ts`, a single
  `components.tsx`, two pages, and a dark-only `styles.css`.
- **Auth:** an HttpOnly session cookie from GitHub OAuth. `GET /api/v1/me` tells
  signed-in visitors apart from signed-out ones. OAuth returns to
  `/#/me?job=…` or `/#/developers/{u}?job=…`, and the page then polls that sync job.

## 2. Backend capabilities (unchanged)

| Endpoint | Returns |
| --- | --- |
| `GET /api/v1/developers` | Developers the viewer can see (demo profiles, plus profiles the viewer fetched): totals, `last_synced_at` |
| `GET /api/v1/developers/{u}` | A profile: `summary` (languages, domains, `domain_signals`, `events_by_domain`, `activity`, `events_per_month`), `repositories` (top 20), `recent_activity` (10 most recent), `intelligence.domains[]` (name, strength, score, repositories[] with evidence signals) |
| `GET /api/v1/me`, `GET /api/v1/me/profile` | The owner's identity and full profile, including private repositories |
| `POST /api/v1/sync`, `GET /api/v1/sync/{id}` | Queue a sync job and read its status |
| `DELETE /api/v1/developers/{u}/fetched` | Delete the viewer's fetched snapshot |
| `POST /auth/logout`, `GET /auth/github` | Sign out; start OAuth (with an optional `?next=`) |

The API is **developer-centric**. It has no repository, activity-feed,
findings or evidence endpoints.

## 3. How the redesign maps onto those capabilities

All workspace-wide views are **client-side aggregations** of the profiles the
viewer can already read (`lib/workspace.tsx`). Profiles are loaded only for
developers that `GET /developers` (or the session) already returns, so the
owner-scoped authorization is unchanged. The aggregations themselves are pure
functions (`lib/derive.ts`).

| Section | Data source |
| --- | --- |
| Overview | Sums of `summary.*`, merged `events_per_month`, top `repositories[].event_count`, `recent_activity`, `last_synced_at` |
| Repositories / detail | `repositories[]` from every profile; detail adds the findings whose evidence cites the repository |
| Developers / profile | `GET /developers`, plus the existing profile page (sync, OAuth job polling, delete fetched data) |
| Activity | `recent_activity` (timeline), `events_per_month` and `activity` (totals) |
| Engineering Insights | `intelligence.domains[]` across profiles; falls back to `summary.domain_signals` |
| Evidence Explorer | Finding → `repositories[].evidence[]` → source field in `repositories[]` metadata, with the matched value highlighted |

Every metric card names its API field. The detection logic shown in the Evidence
Explorer restates `app/services/domains.py` (`lib/methodology.ts`). It is never
used to recompute or change a score.

Existing routes and behaviour are kept: `/`, `/me`, `/developers/:username`,
OAuth `?job=` polling, sync, delete fetched data, the demo banner, and private
repository badges. The username search moved to **Developers → Trace a
developer**.

## 4. Backend gaps

These are frontend experiences that the current API cannot fully support. The UI
names each gap rather than filling it in:

1. **No repository endpoints.** Repositories are only available nested in
   profiles, and each profile returns at most 20 (most starred). Workspace
   repository views are incomplete for developers with more repositories. Listing
   and detail views need `GET /repositories` and `GET /repositories/{owner}/{name}`.
2. **No activity feed.** Profiles return only the 10 most recent events, so the
   timeline is shallow. A paginated `GET /activity` with developer, repository and
   type filters is needed.
3. **No per-signal contributions.** Evidence signals carry `type` and `value`
   only. The language byte share, the topic or keyword weight actually applied,
   the cap effects and the per-repository intensity are not returned, so the UI
   shows documented weights rather than exact contributions.
4. **No link from evidence to events.** Signals come from repository metadata,
   and no evidence item references an event id. Events count only through
   activity amplification, which is not reported per repository.
5. **No detection timestamp or history.** Intelligence is recomputed on every
   read. There is no stored finding id, `detected_at`, or change history.
6. **Methodology is not versioned in the API.** The UI restates the V1 rules, and
   they will drift if the backend changes. A `methodology_version` field (or a
   `GET /intelligence/methodology` endpoint) would remove that duplication.
7. **Sync timing is approximate.** `last_synced_at` is the latest event
   `received_at`, not the time a sync job ran. It is null for developers with no
   events, and it is missing from `/me/profile`. There is no endpoint that lists
   recent sync jobs.
8. **Two score models.** `summary.domain_signals` (confidence) and
   `intelligence.domains` (strength) are computed differently and disagree
   slightly, for example 0.882 against 0.88. The UI treats the latter as primary.

## 5. Known limitations of this frontend

- The workspace makes N+1 requests (the list, then each profile, four at a time).
  This is fine for small workspaces; gaps 1–2 are the real fix.
- Geist fonts load from Google Fonts. If they are blocked, the UI falls back to
  Inter or system fonts.
- The project has no ESLint or frontend test setup. `tsc --noEmit` (strict, with
  no unused locals or parameters) is the only static check.
