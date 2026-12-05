# Owner Review Center — operations checklist (RC-2)

Status: backend API (read-only RC-2, owner writes RC-3). No UI, no deployment, no real data. Read `docs/SZSD_OWNER_REVIEW_CENTER_V1.md` first
(sections 6, 7, 16 and 19). This checklist must be complete before any real dictionary text is loaded (RC-7).

## 1. Switching it on (private server only)

The Review Center is **off by default**. With the flag off, the owner routes are not mounted, every `/api/v1/owner/…`
path is a 404, and nothing about them appears in OpenAPI (they are never in OpenAPI).

| Setting | Meaning |
|---|---|
| `SIAMSIL_OWNER_REVIEW_ENABLED=true` | Mounts the owner router. Refused when `SIAMSIL_ENVIRONMENT=production` (decision D1: local/private first). |
| `SIAMSIL_OIDC_ENABLED=true` and the `SIAMSIL_OIDC_*` settings | Required: tokens are verified on every request. |
| `SIAMSIL_OWNER_OIDC_SUBJECT` | The one OIDC subject that may hold the owner role. Pinned; there is no role-grant API for it. |
| `SIAMSIL_OWNER_CURSOR_SECRET` | At least 32 random characters; signs list cursors. Rotating it invalidates open cursors only. |
| `SIAMSIL_OWNER_ROSTER_CODE` | Roster code recorded on decisions. Default `O01`. |
| `SIAMSIL_OWNER_REVIEW_RATE_LIMIT_PER_MINUTE` | Per-owner limit, default 120. In-process, so a single instance only (decision D11). |
| `SIAMSIL_DATABASE_URL` | Required. |

The owner role is bound at sign-in only, to the pinned subject, with an audit event. The database allows one owner row
at most (partial unique index), and start-up refuses to run when the role is held by any other subject.

## 2. Server and proxy

- Run uvicorn with `--no-access-log` behind a proxy that does **not** log request bodies or query strings for
  `/api/v1/owner/`. (The application's own access log records the route pattern only.)
- The application sets `Cache-Control: no-store, private`, `X-Robots-Tag: noindex, nofollow, noarchive`,
  `Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff` on every owner response, including 401, 403,
  404, 422, 429 and 500. The proxy and any CDN must not strip them, cache `/api/v1/owner/`, or add a request log of
  bodies.
- Unhandled errors on owner routes log the exception class and request id only; no message, traceback or value.
- `hide_parameters=True` is set on the database engine, so a database error never carries bound values.

## 3. PostgreSQL (private database)

Bound parameters appear in PostgreSQL's own log when statements are logged. For the private database:

- `log_statement = 'none'`
- `log_min_duration_statement = -1` (or high enough that no routine query is logged), and `log_parameter_max_length = 0`
  and `log_parameter_max_length_on_error = 0` (PostgreSQL 13+)
- `log_min_error_statement = panic` (so an error does not log the statement text)
- `auto_explain` and `pg_stat_statements` off, or with query text not retained
- Extension `pg_trgm` available (migration `20261205_0008` creates it; trusted since PostgreSQL 13)
- Encrypted backups; the decision tables are append-only and hold the owner's history. A backup is not a substitute for
  the JSON-lines export (`backend/scripts/dictionary_review_records.py export`), which belongs in the private data repo.

## 3a. Writes (RC-3)

Owner writes record decisions, revisions and an idempotency record (`owner_actions`) in PostgreSQL. All are append-only,
so back them up with the decision tables and export the decision histories regularly. Nothing writes the decisions files
while the Review Center is in use (decision D2): the files are exports of the database. Request bodies carry the owner's
reason and edited text, so the proxy must not log them (section 2).

## 4. Downgrade warning

Migration 0009 downgrade drops `owner_actions` (replay outcomes only; a retried request would no longer be recognised).
Migration 0008 downgrade removes the trigram indexes and **deletes the owner role row** (it is bound again at the next
owner sign-in). Migration 0007 downgrade drops the decision tables. Export both histories and take a backup first.

## 5. Checks before enabling

1. `alembic upgrade head` and `alembic check` are clean.
2. Full backend suite green with and without a database.
3. Sign in as a non-owner: every owner path returns the same 403. Sign in as the owner: 200.
4. Look at the proxy, application and PostgreSQL logs after a search with a made-up marker: the marker appears nowhere.
5. `scripts/benchmark_owner_review.py` on a `_test`/`_bench` database at full synthetic size.
