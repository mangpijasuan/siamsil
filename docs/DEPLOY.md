# Deploying Siamsil

Updated: 2026-12-04

**Primary path:** Contabo VPS + [Coolify](DEPLOY_COOLIFY.md) + Cloudflare DNS. Full stack on one server.

| Part | Where | What it is |
| --- | --- | --- |
| Website | Coolify (`frontend/`) | Next.js at `siamsil.org` / `www.siamsil.org` |
| API | Coolify (`backend/`) | FastAPI at `api.siamsil.org`, PostgreSQL, volume at `/data` |
| Data bundle | Private Cloudflare R2 | Language and Bible databases; API downloads into `/data` on first start |

Compose and env templates: [`deploy/coolify/`](../deploy/coolify/). Step-by-step: [DEPLOY_COOLIFY.md](DEPLOY_COOLIFY.md).

Legacy alternatives (not primary):

- Manual VPS with Caddy (API only; website elsewhere): [DEPLOY_VPS.md](DEPLOY_VPS.md)
- Older Railway API + Vercel website notes remain in git history; do not use them for new production cuts.

The domain and its DNS are at Cloudflare. The data bundle changes only when you rebuild and upload it (manual; see below).

## 1. Domain (Cloudflare)

The domain `siamsil.org` is registered at Cloudflare (**Domain Registration**). Point `@`, `www`, and `api` at the Contabo IP as **DNS only** (grey cloud) while Coolify issues certificates. Details: [DEPLOY_COOLIFY.md](DEPLOY_COOLIFY.md) §2.

## 2. The data bundle (R2)

The bundle holds Bible text and dictionaries that Siamsil may show but not redistribute (`docs/DATA_RIGHTS.md`), so the bucket stays **private**.

> The GitHub data-release workflow is on a safety hold and fails on purpose. Build and upload from your own computer as below, never as a workflow artifact. See [DATA_RELEASES.md](DATA_RELEASES.md).

1. **R2 → Create bucket**, for example `siamsil-data-bundle`. Do not turn on public access, and do not connect a custom domain to the bucket.
2. **R2 → Manage API tokens**, then make two tokens limited to that bucket:
   - **Read-only** (*Object Read only*), for the API on Contabo. Note its Access Key ID and Secret Access Key.
   - **Object Read & Write**, for uploading from your computer only. Never put it in Coolify env.
3. Note the account's S3 endpoint, `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, shown on the R2 overview page.

For the existing O01 bundle, start with the [Coolify operator checklist](DEPLOY_COOLIFY.md#7-operator-checklist-first-production-cut). To build a future bundle, use the computer that holds `siamsil-data` (beside this repository):

```bash
python3 ml_pipeline/scripts/build_language_db.py     # dictionary, corpus, approved corrections
python3 ml_pipeline/scripts/import_usx_bibles.py     # Bible versions cleared for display
python3 backend/scripts/package_data.py              # writes dist/siamsil-data.tar.gz and prints its SHA-256
# Also produce/pin release.json (docs/DATA_RELEASES.md) and record SIAMSIL_DATA_RELEASE_MANIFEST_SHA256
```

Use a SHA-256-specific folder for each approved release and upload its production `release.json` beside the bundle. Set `BUNDLE_SHA` to the verified full digest, replace the example endpoint and use the laptop's **Object Read & Write** profile:

```bash
ENDPOINT='https://YOUR-ACCOUNT-ID.r2.cloudflarestorage.com'
RELEASE_URI="s3://siamsil-data-bundle/releases/sha256-${BUNDLE_SHA:?set the verified bundle digest}"
aws s3 cp --no-overwrite dist/siamsil-data.tar.gz "$RELEASE_URI/siamsil-data.tar.gz" \
  --profile siamsil-r2-upload --endpoint-url "$ENDPOINT" --region auto
aws s3 cp --no-overwrite dist/release.production.json "$RELEASE_URI/release.json" \
  --profile siamsil-r2-upload --endpoint-url "$ENDPOINT" --region auto
```

The bundle contains `siamsil_language.sqlite`, `bible_versions.sqlite` and any reviewed phrase lists in `backend/data`. It leaves out material not cleared for display.

## 3. Contabo + Coolify (website + API + Postgres)

Follow [DEPLOY_COOLIFY.md](DEPLOY_COOLIFY.md): install Coolify, set DNS, deploy `deploy/coolify/docker-compose.yml`, paste secrets from `deploy/coolify/.env.example`, assign domains:

- `web` → `siamsil.org`, `www.siamsil.org` (port 3002)
- `api` → `api.siamsil.org` (port 8000)

Required API pins (also listed in the Coolify env example):

| Variable | Value |
| --- | --- |
| `SIAMSIL_ENVIRONMENT` | `production` (set in compose) |
| `SIAMSIL_DATABASE_URL` | set in compose from `POSTGRES_PASSWORD` |
| `SIAMSIL_DATABASE_REQUIRED` | `true` |
| `SIAMSIL_CORS_ORIGINS` | `["https://siamsil.org","https://www.siamsil.org"]` |
| `SIAMSIL_DATA_BUNDLE_S3_ENDPOINT` | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` |
| `SIAMSIL_DATA_BUNDLE_S3_BUCKET` | `siamsil-data-bundle` |
| `SIAMSIL_DATA_BUNDLE_S3_KEY` | `releases/sha256-<bundle digest>/siamsil-data.tar.gz` |
| `SIAMSIL_DATA_BUNDLE_S3_ACCESS_KEY_ID` | read-only token Access Key ID |
| `SIAMSIL_DATA_BUNDLE_S3_SECRET_ACCESS_KEY` | read-only token Secret Access Key |
| `SIAMSIL_DATA_BUNDLE_SHA256` | SHA-256 from `package_data.py` |
| `SIAMSIL_DATA_RELEASE_MANIFEST_SHA256` | SHA-256 of that release’s `release.json` |
| `SIAMSIL_SERVE_PARALLEL_CORPUS` | `false` |

Website build-time vars (compose build args / Coolify):

| Variable | Value |
| --- | --- |
| `NEXT_PUBLIC_API_URL` | `https://api.siamsil.org` |
| `SIAMSIL_API_URL_BUILD` | `https://api.siamsil.org` |
| `SIAMSIL_SITE_URL` | `https://siamsil.org` |

At **runtime** inside Docker, the `web` service uses `SIAMSIL_API_URL=http://api:8000` for SSR while the browser still calls `https://api.siamsil.org`.

## 4. Builds: Coolify and local

Same Dockerfiles (`backend/Dockerfile`, `frontend/Dockerfile`):

- **Coolify (default production):** builds on the VPS from git.
- **Local:** copy `deploy/coolify/.env.example` to `deploy/coolify/.env` and fill it in. From the repository root, run `docker compose -f deploy/coolify/docker-compose.yml --env-file deploy/coolify/.env build` to verify the images. Use the root `docker-compose.yml` for day-to-day development.

See [DEPLOY_COOLIFY.md](DEPLOY_COOLIFY.md) §4. Optional later: push pre-built images to a registry and have Coolify pull them if Contabo RAM is tight during Next.js builds.

## 5. Check

- `https://api.siamsil.org/health` reports `"status": "ok"`, the dictionary and corpus counts, and the database check.
- `https://api.siamsil.org/health/ready` succeeds after the first-boot bundle install.
- On `https://siamsil.org`:
  - the Dictionary finds "water" → *tui*;
  - Translate in Zomi → English offers completions while typing;
  - the Bible shows Genesis 1 in Zomi with English;
  - Siamsil AI answers "John 3:16".

## Updating

- **Code:** merge a pull request into `main`, then redeploy in Coolify (or auto-deploy if configured).
- **Data** (new dictionary corrections, a new Bible version, a rebuilt corpus): rebuild and upload the bundle and `release.json` under a new prefix as in §2, then change `SIAMSIL_DATA_BUNDLE_S3_KEY`, `SIAMSIL_DATA_BUNDLE_SHA256`, and `SIAMSIL_DATA_RELEASE_MANIFEST_SHA256` **together** in Coolify and redeploy the API.
- **Rollback:** keep the previous bundle and manifest in R2. Restore the previous object key and both SHA-256 pins together ([DATA_RELEASES.md](DATA_RELEASES.md)).

## Keep private

Tokens, the database password, and the bundle never go in this repository or in a public place. Keep them in Coolify’s environment UI and on the computer that uploads the bundle.

## The parallel corpus is hidden by default

The 1.77 million sentence pairs are `blocked` in `data/rights.json` (docs/DATA_RIGHTS.md, 2026-11-18). The data bundle does not carry that file, so the running API obeys a setting instead: `SIAMSIL_SERVE_PARALLEL_CORPUS` defaults to **false**, and Translate, search and Siamsil AI return no corpus sentence matches. The dictionary, the Bible and reviewed phrases are not affected. Do not set it to `true` on any deployed or shared host until the corpus's rights are cleared and recorded in `docs/DATA_RIGHTS.md`. The only exception is the owner's own computer, for the owner's private review work; the unit tests switch it on themselves.
