# SZSD Owner Review Center v1.0: architecture and design

Status: **DESIGN FOR INDEPENDENT REVIEW. Nothing in this document is built.** No code, migration, route, dependency or deployment accompanies it, and implementation does not start until the architecture, security model, data boundaries and acceptance criteria are approved.

Tags used throughout: **[Existing]** is verified in the repository at `a6435bf`. **[Proposed]** is new and needs approval. **[Decision]** is an open question for the owner.

Governing documents: [GOVERNANCE.md](GOVERNANCE.md) (O01 is the sole required linguistic authority), [SZSF_INSTITUTIONAL_ARCHITECTURE.md](SZSF_INSTITUTIONAL_ARCHITECTURE.md), [SZSD_QUALITY_INTEGRATION.md](SZSD_QUALITY_INTEGRATION.md), [DICTIONARY.md](DICTIONARY.md), [IDENTITY_AND_AUTHORIZATION.md](IDENTITY_AND_AUTHORIZATION.md), [RIGHTS_POLICY.md](RIGHTS_POLICY.md), [DATA_RELEASES.md](DATA_RELEASES.md).

## 1. Purpose and scope

A secure, owner-only web workspace to review the editorial dictionary: browse entries and senses, search, edit, approve, reject, revise or defer, track progress, and read revision and audit history, with stale-record detection and protection against concurrent changes.

**In v1.0:** owner authentication and O01-only authorization; entry and sense browsing; search, filters and pagination; entry and sense editing; approve, reject, revise and defer decisions; review progress; revision and audit history; stale and concurrent-modification protection.

**Out of v1.0:** AI assistance of any kind (future suggestions must be proposals and disabled by default); publishing or any dataset release; the SZST, SZSG and SZSO modules; rights editing; the 75K+ master import (v1 works on the current 50K data model and synthetic fixtures); contributor or multi-reviewer workflows.

## 2. Existing architecture assessment

### 2.1 Data **[Existing]**

- **PostgreSQL editorial dictionary** (`backend/models/dictionary.py`, migration `20261027_0006`): `dictionary_sources` (file, SHA-256, `rights_key`, `rights` JSON captured at import), `dictionary_entries` (`ZE-` ids, headword, `match_key`, POS, `entry_type`, `status`, `merged_into`, `updated_at`), `dictionary_senses` (`ZD-`/`ZS-` ids, `definition_en`, `explanation_ctd`, `usage_tier`, `domain`, `status`, `review_status`, untouched `raw` JSON), `dictionary_equivalents` (Zomi and Burmese), `dictionary_examples`, `dictionary_issues`. Source files are imported as written, unreviewed, and never merged or corrected automatically.
- **Statuses:** entry `draft, in_review, approved, published, rejected, deferred, merged`; sense `draft, in_review, approved, published, rejected, deferred`; sense `review_status` `unreviewed, in_review, needs_correction, approved, rejected`.
- **Gaps found:** senses have no `updated_at` or revision counter; entries have `updated_at` only; nothing in Postgres records who changed a sense or why.

### 2.2 Review decisions **[Existing]**

- Decisions are **append-only JSON-lines records** in the private `siamsil-data` repository (`reviews/dictionary-reviews.jsonl`, `reviews/dictionary-revisions.jsonl`), read by `ml_pipeline/scripts/dictionary_reviews.py` (`load`, `validate`, `decide`). Kinds: `review` (decision `correct|fix|not_tedim|wrong`, with a `shown` digest of the Zomi seen), `approval` (`approve|reject`), `revision` (before and after text) and `declined`.
- **Owner rules:** the owner approves their own review or correction; such records carry `"approval": "owner_sole"`. An approval counts only if newer than every review it rests on, and a revision applies only where the sense still holds the `before` text (stale-hash validation).
- **Workflow today** is command-line and spreadsheet driven (`backend/scripts/dictionary_review.py`: export, record, approve, corrections-sheet, revise, apply, status). `apply` derives each sense's `review_status` and `status` from the decisions and writes them to Postgres.
- **There is no `defer` decision kind** in the dictionary review contract. `deferred` exists only as a sense and entry `status`, and `dictionary_audit.py` has its own accept, reject, defer headword decisions file.
- **Precedent for a database copy of an append-only record file:** `corpus_review_records` and `review_imports` (migration `20261025_0003`) store the corpus decisions in the same order and shape, refuse update, delete and truncate by trigger, and export back byte for byte (`backend/reviews/repository.py`, `backend/scripts/import_reviews.py` and `export_reviews.py`). There is no equivalent table for dictionary decisions.

### 2.3 Identity and authorization **[Existing]**

OIDC bearer tokens (RS256 or ES256) are verified against a JWKS endpoint; **roles come from the `user_roles` table, never from provider claims** (`backend/identity/`). `require_roles(...)` is a FastAPI dependency. Roles today: `learner, contributor, reviewer, editor, moderator, administrator`. There is **no `owner` role** and the roster's single `owner` code (O01) lives only in the private roster CSV. `audit_events` stores actor, action, target and metadata; **it is append-only by convention, not by a database trigger** (only `corpus_review_records` and `speaker_consents` have triggers). No OIDC provider is configured, and **the frontend has no sign-in flow** today (`frontend/lib/api.ts` can attach a bearer token when given one, but nothing obtains it).

### 2.4 Rights and privacy **[Existing]**

Per-source rights are captured on `dictionary_sources.rights`; `rights_policy.py` decides uses, default deny. The access log records the route pattern only, never queries or bodies (`http_contract.py`, test-enforced), and the validation-error handler returns location, message and type, not the submitted values. **Two gaps:** `logger.exception` records a full traceback for unexpected errors, and the SQLAlchemy engine is created without `hide_parameters`, so a database error message can carry bound parameter values, which here could be dictionary text.

### 2.5 Frontend **[Existing]**

Next.js 16 with the Siamsil design system (`siamsil-design.css`, `siamsil-theme.css`: navy, gold, neutral, light and dark). The API client is `frontend/lib/api.ts`. `robots.ts` and `sitemap.ts` exist; headers are set in `vercel.json` (`X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`) but there is no Content-Security-Policy.

## 3. What is reused and what is new

| Need | Reuse **[Existing]** | New **[Proposed]** |
|---|---|---|
| Editorial data | `dictionary_*` tables and ids unchanged | `row_version` on senses and entries; indexes for search |
| Decisions | The `dictionary_reviews` record shapes, `owner_sole` marker, `decide()` rules, `shown`-digest stale rule | A Postgres table of the **same records** (section 5.2) |
| Stale detection | Existing digest rule | Generalised `content_hash` over every reviewed field |
| Authentication | OIDC verifier, `user_roles`, `require_roles`, request ids | An `owner` role bound to one pinned identity; a web session layer (section 6) |
| Audit | `audit_events` | Trigger making it append-only; new action names |
| Rights | `dictionary_sources.rights`, `rights_policy.py` | Read-only display; no use is granted by review |
| UI | Design tokens, layout shell | Review Center pages, outside public navigation |

**Not introduced:** a second approval store, a duplicate editorial database, a new service or microservice, a queue, a cache layer, or any AI component.

## 4. Proposed system architecture

```mermaid
flowchart LR
  O["O01 browser"] -->|"HTTPS, session cookie"| N["Next.js: /owner/review (BFF route handlers)"]
  N -->|"server-side bearer token"| A["FastAPI: /api/v1/owner/dictionary/* (owner-only router)"]
  A --> P[("PostgreSQL: dictionary_*, decision records, audit_events")]
  P -. "export, same record format" .-> F["siamsil-data JSONL (existing contract)"]
  C["Existing CLI: dictionary_review.py"] --> F
```

- **One backend, one database.** The Review Center is a router inside the existing FastAPI app, behind a feature flag that is **off by default**, mounted only when explicitly enabled.
- **Backend-for-frontend (BFF).** The browser never holds an API token. Next.js route handlers keep the session and call the API server-side. This removes token theft from the browser's reach and lets us set `SameSite=Strict`, `HttpOnly`, `Secure` cookies.
- **Records flow to the existing contract.** Web decisions are stored as records in the existing shapes and exported to the JSON-lines format, so the CLI, `decide()` and `build_language_db.py` keep working. The CLI and web flows must not both write: section 5.2 makes the cutover explicit.

## 5. Database and API requirements

### 5.1 Schema changes (one Alembic migration, reversible) **[Proposed]**

- `dictionary_senses.row_version bigint not null default 1` and `dictionary_entries.row_version`, incremented on every change by the repository.
- `dictionary_review_records` (append-only, trigger-protected like `corpus_review_records`): `position`, `record_id`, `kind` (`review`, `approval`, `revision`, `declined`, and the proposed `deferral`), `sense_id` or `entry_id`, `actor_code` (`O01`), `actor_user_id`, `decided_on`, `content_hash_at_decision`, `expected_row_version`, `record` JSON in the existing shape, `created_at`. Constraints reject any kind other than the allowed set and any actor other than the roster owner.
- `dictionary_sense_revisions` (append-only): sense id, `revision_no`, changed fields as `before` and `after` JSON, actor, `created_at`. The imported `raw` JSON is never modified.
- Trigger making `audit_events` append-only (today only a convention).
- Search indexes on `match_key`, `headword` and `definition_en` (trigram) and on `(review_status, status)`; keyset pagination uses the primary key.

### 5.2 One decision store **[Decision D2]**

The authoritative record of a decision must live in exactly one place. Proposal: after a one-time import of the existing `dictionary-reviews.jsonl` and `dictionary-revisions.jsonl` (verified byte for byte, as the corpus import does), **PostgreSQL becomes authoritative** and the JSON-lines files are **exports** of it, produced by the same export code path pattern as `export_reviews.py`. The CLI review commands would then read and write the database or be retired for dictionary review; running both writers against the files and the table is not allowed. The alternative, writing JSON-lines from the web server, is rejected because it would require the hosted API to hold write access to the private data repository.

### 5.3 Record kinds and the missing `defer` **[Decision D3]**

Approve, reject and revise map to existing kinds (`approval` approve or reject, `revision`, `review` for a Zomi judgement). Defer has no existing kind. Proposal: a new `deferral` kind `{"kind": "deferral", "sense_id", "reason", "approval": "owner_sole", ...}` that sets `status = deferred` and is lifted by any later decision. `decide()` and the export need a backward-compatible update (old files still load; unknown-kind rejection is kept for everything else).

### 5.4 API (`/api/v1/owner/dictionary`, all routes owner-only) **[Proposed]**

| Method and path | Purpose |
|---|---|
| `GET /summary` | Progress counts by review status, source, POS, letter |
| `GET /senses?cursor&limit&q&review_status&status&source&pos&issue&sort` | Keyset-paginated list; `limit` max 100 |
| `GET /entries/{id}` | One entry with its senses, equivalents, examples, open issues, rights summary, `row_version`, `content_hash` |
| `GET /senses/{id}` | One sense with the same detail and its revision history |
| `PATCH /senses/{id}` and `/entries/{id}` | Edit allow-listed fields; requires `expected_row_version`; writes a revision |
| `POST /senses/{id}/decisions` | `{decision: approve|reject|revise|defer, reason, expected_row_version, content_hash}`; writes a record |
| `GET /senses/{id}/history`, `GET /audit` | Revisions, decisions and audit events for a target |

Rules: Pydantic models with `extra="forbid"` and an explicit field allow-list (no mass assignment); `Cache-Control: no-store`; no bulk export route; no route sets `published`; `limit` and total page count capped so the API cannot be used to scrape the dictionary; responses never include `raw`.

## 6. Authentication and authorization model **[Proposed]**

1. **Identity provider.** One OIDC provider must be chosen and configured; none exists today **[Decision D5]**. The identity provider authenticates; it does not authorize.
2. **Owner role.** Add an `owner` role to `user_roles`. It is not grantable through the administrator role-assignment endpoint. It is bound by configuration to **one pinned OIDC subject** (`SIAMSIL_OWNER_OIDC_SUBJECT`) and one roster code (`SIAMSIL_OWNER_ROSTER_CODE=O01`); the backend refuses to start the Review Center if either is missing, or if more than one account holds the role. A `reviewer`, `editor` or `administrator` is not enough.
3. **Deny by default.** The Review Center router is built with a router-level `Depends(require_owner)`, so a route cannot be added without it. A test introspects every route under `/api/v1/owner/` and fails if one lacks the dependency. With the feature flag off, the router is not mounted and the paths return 404.
4. **Sessions (BFF).** The Next.js layer performs the OIDC authorization-code flow with PKCE, stores the session in an encrypted `HttpOnly; Secure; SameSite=Strict` cookie with a short idle timeout and absolute lifetime, rotates it at login, and revokes it at logout. The backend independently verifies the access token and the owner role on **every** request; it never trusts the BFF or the UI.
5. **State-changing requests** require the session cookie, a custom header and a matching `Origin`; GET routes never change state.
6. **Step-up for decisions.** Decisions and edits are bound to `expected_row_version` and `content_hash`; a missing or stale value is rejected, never defaulted.
7. **Rate limits** per session on every route, tighter on decisions, so a stolen session cannot scrape quickly.

## 7. Threat model and privacy controls

| Threat | Control |
|---|---|
| Unauthenticated or non-owner access to routes | Router-level `require_owner`, deny by default, flag off by default, route-introspection test |
| **Direct object reference** (ids like `ZE-000123` are guessable) | Authorization is by role, never by secrecy of the id; there is one owner and no per-record sharing; unknown ids return 404 identical to forbidden-by-flag |
| Role escalation | `owner` not grantable via API; pinned subject; startup check; provider role claims ignored (existing) |
| CSRF | SameSite=Strict, custom header plus `Origin` check, no state change on GET |
| XSS | Text rendered as text (no `dangerouslySetInnerHTML`), a Content-Security-Policy for these pages, no third-party scripts |
| Session theft, fixation | HttpOnly cookie, rotation at login, short lifetimes, tokens never in browser storage or URLs |
| Dictionary content in logs | Access log stays route-pattern-only (existing); **new:** set `hide_parameters=True` on the engine; catch database errors in the router and return a generic message; the unhandled-exception logger must not receive bound parameters; no request or response bodies in logs, traces or telemetry; a test plants a marker string and fails if it appears in any captured log or error body |
| Dictionary content in caches | `Cache-Control: no-store` and `Vary: Cookie` on every owner response; no CDN rule; dynamic rendering only (no static or ISR for these pages) |
| Indexing and discovery | Not in navigation or sitemap; `Disallow` in `robots.txt`; `X-Robots-Tag: noindex, nofollow` and `<meta name="robots" content="noindex">` on every page |
| Scraping through the API | Page-size cap, rate limits, no export route |
| Lost update or double submit | Optimistic concurrency (section 9), idempotent decision requests |
| Tampering with history | Append-only triggers on decision, revision and audit tables; exports carry hashes |
| Repudiation | Every state change writes a decision or revision record and an audit event with actor, request id, target and hashes, **never text** |
| Restricted data sent to AI providers | No AI code in v1; no outbound network call from the Review Center; test blocks sockets |
| Restricted data in the wrong place | Development and tests use **synthetic fixtures only**; the center runs only where the editorial database already lives (section 12, D1) |
| Approval mistaken for rights clearance | A fixed banner and a read-only rights panel per source; no approval writes to `data/rights.json` |

## 8. UI and user workflows

### 8.1 Design language

French navy, gold and neutral tokens from the existing design system, light and dark themes, a desktop-first three-pane workspace that collapses to one pane on mobile, visible focus rings, targets of at least 44 px on touch, and status never conveyed by colour alone.

### 8.2 Status vocabulary (colour plus icon plus text)

| State | Meaning |
|---|---|
| Unreviewed | Imported as written; no decision |
| In review | Edited or revised; needs a decision |
| Approved | O01 approved the current content hash |
| Rejected | O01 rejected it with a reason |
| Deferred | O01 postponed it; returns to the queue when lifted |
| Stale | A prior decision no longer matches the content hash |

### 8.3 Wireframes

Workspace (desktop):

```text
+--------------------------------------------------------------------------------+
| SIAMSIL  Owner review (private)                       [light|dark]  O01  [sign out]|
+----------------------+--------------------------------+------------------------+
| Filters / progress   | Senses (keyset pages of 50)    | Detail                  |
| search [___________] | ZD-000123  water (n.)  Unrev.  | ZE-000045  water (n.)   |
| Status [v] Source [v]| ZD-000124  water (v.)  Unrev.  | Sense 1  ZD-000123       |
| POS [v] Issues [ ]   | ZD-000125  waste (n.)  Defer.  | English: ...             |
| ---------------------| ...                            | Zomi:    ...             |
| Progress  62% of 50K | [ < prev ]            [ next > ]| Examples, issues, source |
| Unrev 18k  Appr 31k  |                                | Rights: needs_review     |
| Rej 1k  Defer 2k     |                                | [Approve][Reject][Defer] |
+----------------------+--------------------------------+ [Edit] [History]        |
```

Edit and revise, side by side:

```text
+-------------------------- Original (as imported) --+--------- Revised (draft) ---------+
| definition_en : ...                                | definition_en : [ editable ]       |
| equivalents   : ...                                | equivalents   : [ editable rows ]  |
| examples      : ...                                | examples      : [ editable rows ]  |
+-----------------------------------------------------+------------------------------------+
| Changed fields are highlighted. Reason [______]   [Cancel]  [Save as revision + approve]  |
+--------------------------------------------------------------------------------------------+
```

History drawer: reverse-chronological revisions and decisions (kind, date, actor O01, reason, field-level before and after), plus the audit events for the target. Dashboard strip: counts per state, per source and per POS, no dictionary text.

### 8.4 Keyboard

`j` / `k` next or previous sense, `/` focus search, `a` approve, `r` reject, `d` defer, `e` edit, `h` history, `[` and `]` previous or next entry, `?` shortcuts, `Esc` closes dialogs. Shortcuts are inactive while typing in a field; reject and defer require a reason before they submit; an approval of an edited sense requires the edit to be saved first.

### 8.5 Workflows

1. **Triage queue:** filter `Unreviewed`, open the first sense, decide, and the next sense opens automatically.
2. **Edit and approve:** edit fields, review the side-by-side diff, save as a revision, then approve the new content hash.
3. **Stale resolution:** a stale banner shows what changed since the decision and offers re-review.
4. **Defer and return:** deferred senses leave the main queue and appear under the Deferred filter.

## 9. Decision states, concurrency and revisions

### 9.1 Transitions (sense `status` and `review_status`)

| From | Action | To |
|---|---|---|
| Unreviewed | approve | Approved |
| Unreviewed | reject | Rejected |
| Unreviewed | defer | Deferred |
| Any non-published | edit and save | In review (revision written, prior approval becomes stale) |
| In review | approve, reject, defer | Approved, Rejected, Deferred |
| Approved | edit | In review (stale approval recorded) |
| Approved | reject | Rejected, reason required |
| Rejected | reopen | In review |
| Deferred | any decision, or lift | the chosen state, or Unreviewed |
| Published | any | **not allowed in v1**; shown read-only |

The UI and API can never set `published`, and no transition publishes or releases anything.

### 9.2 Optimistic concurrency

Every write carries `expected_row_version` and, for decisions, the `content_hash` the owner saw. The repository compares both inside the transaction with `SELECT ... FOR UPDATE` on the sense: a mismatch returns `409` with the current version and an unchanged record, and the UI shows a conflict view (theirs versus yours). Duplicate submissions are made idempotent by a client-supplied request id.

### 9.3 Staleness

`content_hash` is SHA-256 over a canonical JSON of every reviewed field (headword, POS, definition, equivalents, examples, usage tier, domain). A decision whose stored hash differs from the current hash is **stale** and ignored by `decide()`, matching the existing rule that an approval counts only against unchanged text. Stale records stay in history.

### 9.4 Revisions

An edit writes a `dictionary_sense_revisions` row with before and after values and bumps `row_version`; `raw` is untouched. A revision approved by O01 is `owner_sole`, as in the existing contract. Rollback is a new revision restoring earlier values; nothing is deleted.

## 10. Performance requirements

Target scale: **150K+ headwords** and several times as many senses, **never loaded wholesale into the browser**.

- Server-side keyset pagination (default 50, maximum 100); no `OFFSET` on large pages; no unbounded list endpoint.
- The detail view loads one entry with its senses only; history loads on demand.
- Progress counts are aggregate queries on indexed columns (and a short in-process memo is allowed only for counts, never for text).
- Virtualised list rendering in the browser; request cancellation on every keystroke.
- **Targets to verify, not claims:** p95 list and search response and p95 decision write time are measured against a **synthetic dataset of at least 150K entries and 450K senses** on the project's reference hardware, and the targets are set by the owner after the first measurement. This document sets no figure that has not been measured.

## 11. Testing strategy

All tests use synthetic fixtures. Sockets are blocked in backend tests.

| Area | Tests |
|---|---|
| Authorization matrix | no token 401; learner, reviewer, editor, administrator 403; owner 200; two accounts with `owner` fails startup; flag off means 404; route-introspection test that every owner route has `require_owner` |
| IDOR and enumeration | sequential-id probing returns uniform responses for unauthorised callers |
| CSRF and sessions | missing header, wrong origin, cookie flags, rotation, expiry, logout revocation |
| State machine | every allowed and forbidden transition; `published` unreachable |
| Concurrency | two writers on one sense: exactly one succeeds, the other gets 409; idempotent repeat of a request id |
| Stale detection | editing after approval makes the approval stale; `decide()` ignores it |
| Append-only | update, delete and truncate on decision, revision and audit tables fail |
| Contract parity | records exported from Postgres load and decide identically with `dictionary_reviews.decide()`; round trip of the existing files is byte for byte |
| Privacy | planted marker text never appears in logs, error bodies or captured traces, including forced database errors; `Cache-Control`, `X-Robots-Tag`, robots and sitemap checks |
| Pagination and search | cursor stability under writes; page-size cap; accent and case normalisation via `match_key` |
| Migration | upgrade and downgrade on a database that already holds the 50K model |
| Frontend | keyboard flows, focus order, light and dark, mobile layout, no overflow, accessibility checks, screenshots with synthetic content |
| Performance | benchmark on the synthetic 150K dataset, results recorded, not asserted against invented figures |

## 12. Acceptance criteria (measurable)

1. With the flag off, every `/api/v1/owner/*` path returns 404 and no Review Center page is reachable.
2. Every route under `/api/v1/owner/` rejects non-owner callers; the introspection test passes; startup fails with zero or two owners.
3. No decision, edit or revision can be written without a matching `expected_row_version`; a conflicting write returns 409 and changes nothing.
4. An approval is invalidated when its content hash changes, and `decide()` ignores it.
5. Decision, revision and audit tables reject update and delete; exports reproduce the existing JSON-lines format and load with the existing validators.
6. No dictionary text appears in any log line, telemetry event, error body or cache header test.
7. No route sets `published`, exports in bulk, calls an external service, or writes to rights files.
8. List, search and detail work on the 150K synthetic dataset without loading it into the browser; measured timings are recorded.
9. Keyboard-only completion of triage, edit-and-approve and defer flows; light, dark, desktop and mobile verified with screenshots.
10. The existing 50K dictionary and its current build input are unchanged; no migration alters or deletes existing rows.
11. Independent review of the diff finds no unresolved high-severity security finding.

## 13. Implementation milestones (after design approval)

| Milestone | Content | Gate |
|---|---|---|
| RC-0 | This design reviewed and approved | owner approval |
| RC-1 | Migration (row versions, decision and revision tables, triggers); repository layer; contract-parity import and export; unit tests | tests pass on synthetic data |
| RC-2 | Owner role, startup checks, owner-only router, read endpoints, authorization and privacy tests | authz matrix green |
| RC-3 | Write endpoints, state machine, concurrency and stale tests | concurrency tests green |
| RC-4 | Frontend shell: OIDC BFF session, list, filters, search, detail | local verification with synthetic data |
| RC-5 | Edit, side-by-side diff, decisions, keyboard flows, history, progress | screenshots and keyboard review |
| RC-6 | Hardening: CSP, rate limits, log-leak and cache tests, 150K benchmark, independent security review | review passes |
| RC-7 | Dry run on real data **only after** the data gates below | owner approval |

## 14. Risks, dependencies and unresolved decisions

### 14.1 Open decisions for the owner

| ID | Decision | Recommendation |
|---|---|---|
| D1 | **Where does it run?** Local workstation, a private VPS, or the production API | Start local or private. Do not enable it on the public production API until the data gates are met |
| D2 | **One decision store:** Postgres authoritative with JSON-lines export (5.2) | Approve |
| D3 | **Add a `deferral` record kind** (5.3) | Approve; keep it backward compatible |
| D4 | **Owner binding:** one pinned OIDC subject plus roster code O01 | Approve |
| D5 | **Which OIDC provider** and who administers it | Needed before RC-4; none configured |
| D6 | **BFF cookie session** instead of tokens in the browser | Approve |
| D7 | **Hosted use of `needs_review` dictionary text:** the owner reviewing text inside an authenticated tool is not public display, but the rights register has no use called review | Record an owner decision that internal owner review is permitted and distinct from `display` |
| D8 | **`published` handling:** read-only in v1 | Approve |
| D9 | **Reasons:** required for reject and defer; optional for approve | Approve |

### 14.2 Dependencies and tracked gates (parallel; they do not block synthetic development)

| Item | Why it matters | Blocks |
|---|---|---|
| Local Docker verification | Confirms the app and database run together | RC-4 verification |
| Private `siamsil-data` governance CI | Guards the repository that holds decisions | RC-7 |
| Review of `data/governance.json` (`owner_review: pending`) | Enforcement list for restricted sources | RC-7 |
| Church-capture migration decisions | Restricted personal data sits beside source data | RC-7 |
| 75K+ SZSD master received, audited and mapped | Real schema for import | RC-7 |
| Third-party rights evidence | Decides which dictionary content may be released | any release; **not** review |
| OIDC provider chosen | Required for authentication | RC-4 |

### 14.3 Risks

- **Two writers.** If the CLI and web flows both write decisions, the stores diverge. Mitigation: D2 cutover, and a startup check that refuses writes if the JSON-lines export is newer than the database.
- **Scope growth.** The long-term review centre (SZST, SZSG and SZSO modules, release management, AI suggestions) is deliberately excluded; each needs its own reviewed design.
- **Real-data exposure.** Hosting restricted text is the main risk; it is contained by D1, D7, the privacy controls and the rule that development is synthetic only.
- **Contract change.** Adding `deferral` touches `decide()`; backward compatibility tests are required.
- **Identity effort.** Building a safe OIDC session layer is real work and a security-sensitive part of the project.

## 15. Boundaries kept

O01 remains the sole required linguistic authority. Linguistic approval is not rights clearance and approves no use. No publishing or release is possible from the Review Center, and the protected release workflow stays paused. The current 50K dictionary stays the build input until the SZSD master completes the approved cutover. No AI assistance is included; any later suggestions must be proposals, disabled by default, and may not process restricted text with an external provider. No restricted raw data was accessed to produce this design, and development uses synthetic fixtures only.


## 17. Siamsil Studio visual direction — owner-approved, design review pending

The private workspace is named **Siamsil Studio**; SZSD Owner Review Center is its only v1 module. This amendment changes no approved data architecture or route contract. RC-1 is already proposed separately in stacked PR #145; no further implementation is authorized by this visual amendment.

Reuse the exact existing BrandWordmark asset, Inter typography, appearance preference and semantic tokens from frontend/app/siamsil-design.css. Existing palette: midnight #051b3b, French navy #123a6b, gold #e5b522; light surface #ffffff, dark surface #0f1d33. Gold text uses the existing contrast-safe token. Do not replace global colors with concept colors, redraw the logo, or introduce a public Studio navigation link. Private shell excludes consumer navigation, search, analytics and third-party assets. Light/dark/system, flat surfaces, no decorative artwork.

### Responsive design previews (synthetic, not runtime screenshots)

Each cell below describes the same synthetic record (SYN-001, Sample headword, noun, Sample definition). No counts represent real data.

| Viewport | Light preview | Dark preview |
|---|---|---|
| Desktop 1440×900 | White detail and queue, pale background, navy header; 240px filters, 320px queue, flexible detail | Navy header, dark surfaces, pale text; same three panes |
| Tablet 768×1024 | White queue and detail, filters in modal drawer; history in drawer | Dark queue and detail, same drawers and focus order |
| Mobile 390×844 | White single-pane queue → detail → edit/history; sticky safe-area actions | Dark single-pane flow, same action order and contrast-safe focus |

```text
DESKTOP
[SIAMSIL STUDIO • Private]                 [Theme] [O01] [Sign out]
[Filters / progress] [Review queue       ] [SYN-001 • Unreviewed       ]
[Search            ] [Sample headword   ] [Source / rights: needs_review]
[Status / POS      ] [Sample entry 002  ] [Original | Revised          ]
[12 of 40 demo     ] [Previous / Next   ] [Edit | History              ]
[                  ] [                  ] [Approve | Reject | Defer    ]

TABLET
[Studio • Private] [Theme] [O01]
[Filters] [12 of 40 demo]
[Queue             ] [SYN-001 / Sample headword]
[Sample entry 001  ] [Original / Revised tabs  ]
[Sample entry 002  ] [Edit | History           ]
[Previous / Next   ] [Approve | Reject | Defer ]

MOBILE
[Studio • Private] [O01]
[Back to queue] [History]
[SYN-001 • Unreviewed]
[Sample headword / noun]
[Rights: needs_review]
[Original / Revised tabs]
[Sample definition]
[Edit]
[Approve] [Reject] [Defer]
```

### Reusable components and interaction contract

PrivateStudioShell, ReviewQueue, ReviewFilters, ReviewProgress, SenseDetail, RightsNotice, RevisionDiff, DecisionDialog, HistoryDrawer and ConflictNotice are proposed component responsibilities, not new stores. Use existing typed API contracts and server-side private BFF; never use the public API client's SSR revalidation policy for owner requests. No persistent browser storage of text, search queries, drafts or tokens. Search uses private request handling without text in URL/logs; reconcile with section 5.4 before implementation. Clear in-memory drafts on logout/session expiry. All decisions require explicit confirmation; keyboard shortcuts open the same confirmation, never silently submit. Save revision then approve the new hash; stale 409 preserves unsaved edits in memory and offers reload/compare, never automatic overwrite. Published records read-only. No bulk approval, AI, rights editing or release actions.

### Accessibility acceptance

WCAG 2.2 AA target: normal text 4.5:1, large text and meaningful controls 3:1; 44px touch targets; keyboard-only review, visible focus, dialog focus trap/return, status text and icons, screen-reader announcements for results/conflicts, reduced motion, 200% zoom and 320 CSS px reflow without page-level horizontal scrolling. Test six viewport/theme combinations plus system theme, empty/loading/error/expired-session/conflict states. Use synthetic screenshots only; no claim of visual verification until browser tests run.

### Read-only public UI source audit (main, 2026-12-04)

Inspected frontend/app/page.tsx, layout.tsx, globals.css, siamsil-design.css, frontend/components/SidebarNav.tsx, BottomNav.tsx, frontend/app/zomidictionary/page.tsx, zomitranslate/page.tsx and frontend/lib/api.ts. Findings are source-based, not rendered measurements.

- P0 private isolation: root layout currently wraps children in SidebarNav and BottomNav; design a private layout boundary and verify no public shell, indexing or shared cached responses for Studio. Public API helper revalidates server GETs for 60 seconds; do not reuse that policy for private data.
- P1 navigation: sidebar already groups Language, Read, Learn, community and company links; bottom navigation uses a separate More route list and hides on home. Consolidate route metadata where practical and test active states, drawer keyboard behavior and mobile discoverability. Preserve current routes and icons.
- P1 design consistency: final design stylesheet already maps legacy tokens and uses a global focus ring. Audit remaining overrides and actual contrast rather than replacing the system; verify focus on navy and dark surfaces.
- P1 dictionary resilience: dictionary page uses Promise.all for letters and results, so one failure discards both. Consider independent error handling and retry without changing API contracts.
- P1 translation: page already keys results by query and direction; preserve this and the retrieval-only/source labels. Test loading, no results, errors and mobile input; no fabricated generation capability.
- P2 landing: existing home uses settled API calls and hides zero stats; preserve this behavior and honest product claims. Refine spacing and hierarchy only after rendered comparison.
- Follow-up audit: Bible, library, learning, chat, workspace, services, products and static Church Hub require separate rendered review; no claim of full application coverage.

Independent reviewer must assess these design additions, reconcile the stacked RC-1 branch without discarding its section 16, and approve before UI implementation. No deployment or restricted data access.

## 18. Cross-PR design review and required clarifications (2026-12-04)

Review scope: design amendment 0d0eba868 and RC-1 documentation at 76b54a38. This is a self-review of the visual amendment by its author, not independent approval of that amendment or a full RC-1 code review. Section 16 remains the RC-1 implementation record, not evidence of merged code. No runtime changes.

**Disposition: conditional design acceptance; resolve the following before the affected milestones.**

- RC-2/RC-4 (high): move public SidebarNav and BottomNav into a public route-group layout, retaining URLs and shared root appearance/fonts; private route-group layout must not inherit the public shell. Backend owner authorization remains mandatory; layout and robots are not security boundaries. Verify direct navigation, prefetch, disabled flag, unauthorized HTML/RSC/API responses and logout/back navigation. No owner data in static output, shared cache, service worker or CDN. Use dedicated server-only BFF transport with no-store for all owner reads and errors; never use public revalidate:60 helper. Disable private prefetch where needed; clear client state on expiry/logout.
- RC-2 (high): section 5.4 GET q conflicts with section 17 no text in URLs. Proposed resolution: POST /senses/search for text-bearing search, body-only, read-only semantics, bounded input, same owner/session/origin protections, no-store, no body logging; GET /senses for non-text filters and opaque cursors. Update OpenAPI and tests before implementing; no contract change is implemented here.
- RC-2/RC-4 (high): reconcile encrypted cookie wording with D6 server-side session: prefer opaque session identifier, server-side token storage and revocation, issuer+subject binding, OIDC state/nonce/PKCE and callback-compatible transient cookie; Strict session cookie after login. Provider still unchosen. No tokens in browser JS or URLs.
- RC-3 (high): D10 remains open. Recommend refuse headword collisions with a generic conflict and no automatic merge; owner decision required. Entry changes affecting sense hashes must invalidate dependent approvals atomically. Keep RC-1 reject mapping and separate save revision then explicit approve; remove combined save-and-approve ambiguity in section 8.3. Define idempotency scope and replay behavior; never auto-advance on failed write. No approval shortcut bypasses confirmation.
- RC-4/RC-5 (medium): three panes only when space permits (proposed >=1200 CSS px), two panes 768–1199, one pane below 768; at 320px/zoom use one pane regardless of device. Preserve queue/filter position in memory, restore focus after drawer or detail navigation, provide explicit mobile sign-out/theme access. Sticky actions must not obscure focused content. Single-character shortcuts off by default or user-disable/remap (WCAG 2.1.4), no shortcuts in editable controls; semantic labels and live announcements. Verify actual contrast, including focus against navy, and touch targets. Use existing BrandWordmark, not a recreated text logo.
- RC-7 (high): internal owner review is distinct from public display, not blanket authorization to host restricted material. Explicit source-specific internal handling permission and governance gates before real-data access. Keep release paused. No AI, publishing, bulk approval, rights editing or new modules.

Public UI audit remains source-only and separate from Studio implementation. No public UI refactor authorized by this review. Six viewport/theme screenshots and accessibility evidence are required in RC-5/6, not claimed here.

Reconciliation: preserve section 16 verbatim on the stacked branch; synchronize section 17 and this review. Branch ancestry must still be reconciled by the maintainer (merge/rebase design base into RC-1 without losing section 16); do not force-push or merge either PR as part of this review. Independent non-author review remains required.
