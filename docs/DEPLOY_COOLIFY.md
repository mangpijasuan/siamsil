# Deploy Siamsil on Contabo + Coolify

Status: **primary production path** (see [DEPLOY.md](DEPLOY.md)). Full stack on one VPS: website (`frontend/`), API (`backend/`), and PostgreSQL. Coolify’s Traefik terminates TLS; the compose file in `deploy/coolify/` does **not** run Caddy.

## What you need

- Contabo (or similar) Ubuntu VPS: about **2–4 vCPU, ≥8 GB RAM, ≥60 GB disk** for the on-server Next.js build, Docker images and persistent data.
- Coolify installed on that server ([Coolify docs](https://coolify.io/docs)).
- Domain `siamsil.org` in Cloudflare DNS.
- Private R2 bucket with the data bundle + `release.json`, and the **read-only** R2 token (never the upload token on the server). See [DEPLOY.md](DEPLOY.md) §2 and [DATA_RELEASES.md](DATA_RELEASES.md).

## 1. Server and Coolify

1. For the first production cut, finish the [O01 R2 upload in §7](#7-operator-checklist-first-production-cut). Then create the Contabo VPS (Ubuntu 24.04) and note its public IPv4 address.
2. In the [Contabo firewall](https://docs.contabo.com/docs/network-services/firewall/), allow inbound TCP **22** for SSH and **80** and **443** for public web traffic and TLS. Confirm SSH access before proceeding.
3. SSH in and run the [official Coolify installer](https://coolify.io/docs/start-with-self-hosted) in a root shell:

   ```bash
   curl -fsSL https://cdn.coollabs.io/coolify/install.sh | bash
   ```

   For first login, run `ssh -N -L 8000:127.0.0.1:8000 root@YOUR_VPS_IP` from the laptop and open `http://localhost:8000` while the tunnel is up. Create the admin account immediately. The tunnel gives access to the dashboard over SSH. For dashboard updates and the web terminal, use an HTTPS dashboard domain or follow the [Coolify firewall guide](https://coolify.io/docs/core/infrastructure/servers/firewall) for direct access.
4. Keep Siamsil on its **own** server, apart from trading or financial software.

## 2. Cloudflare DNS

Add **A** records, **DNS only** (grey cloud) while Coolify issues Let’s Encrypt certificates:

| Name | Value | Proxy |
| --- | --- | --- |
| `@` | Contabo IP | DNS only |
| `www` | Contabo IP | DNS only |
| `api` | Contabo IP | DNS only |

Wait until `dig +short A siamsil.org`, `dig +short A www.siamsil.org` and `dig +short A api.siamsil.org` all return the Contabo IPv4 address. Check for stale AAAA records for those names if any clients still reach the old host.

## 3. Deploy the compose stack in Coolify

1. Choose this Git repository as the source for a new application and select **Docker Compose**. Select a branch that already contains `deploy/coolify/docker-compose.yml` and the corresponding frontend Dockerfile build arguments. Coolify builds from Git, so publish the reviewed deployment files to that branch first if they are still local.
2. Set **Base Directory** to `/deploy/coolify` and **Docker Compose Location** to `/docker-compose.yml`. These settings locate `deploy/coolify/docker-compose.yml` and resolve its `../../backend` and `../../frontend` build contexts within the repository. [Coolify Docker Compose settings](https://coolify.io/docs/applications/builds/docker-compose)
3. Start with [`deploy/coolify/.env.example`](../deploy/coolify/.env.example) in the resource's Environment Variables. Set the three release pins in §7 and replace the credential placeholders:
   - `POSTGRES_PASSWORD` (letters and digits only: `openssl rand -hex 32`)
   - `SIAMSIL_CORS_ORIGINS` is `["https://siamsil.org","https://www.siamsil.org"]` when entered in an individual value field. The dotenv file surrounds the JSON with single quotes.
   - R2 endpoint, bucket, key, read-only access key + secret
   - `SIAMSIL_DATA_BUNDLE_SHA256`
   - `SIAMSIL_DATA_RELEASE_MANIFEST_SHA256`
   - Leave `SIAMSIL_SERVE_PARALLEL_CORPUS=false`
4. Add `https://siamsil.org:3002` and `https://www.siamsil.org:3002` to **`web`** and `https://api.siamsil.org:8000` to **`api`**. These suffixes specify the container ports. Visitors use HTTPS on 443. Leave **`postgres`** without a public domain.
5. Deploy and open Deployment Logs. The first API boot downloads and verifies the R2 bundle, runs the PostgreSQL migrations and then starts serving. The API health check has a 10-minute startup grace period. Wait for `/health/ready` to return HTTP 200 before testing the site.

## 4. Two ways to build (same Dockerfiles)

| Path | How | When |
| --- | --- | --- |
| **Coolify (default)** | Coolify clones the repo and runs `docker build` on Contabo for `api` and `web` | Production deploys and git-push redeploys |
| **Local** | From the repo: `cd deploy/coolify && cp .env.example .env` (fill values), then `docker compose --env-file .env build` or `up -d --build` | Validate images before push; day-to-day use root [`docker-compose.yml`](../docker-compose.yml) for development |

Rules:

- Build contexts stay relative (`backend/`, `frontend/`). No Coolify-only absolute paths.
- For a local browser smoke with a separately published API port, point both `NEXT_PUBLIC_API_URL` and `SIAMSIL_API_URL_BUILD` at that API URL before building. The Coolify Compose file leaves host port publishing to the proxy.
- Optional later: build locally → push to a registry (GHCR) → Coolify **pulls** images instead of building. Useful if Next.js OOMs on a small box. Not required when the VPS has ≥8 GB RAM.

## 5. Smoke checks

```bash
curl -fsS https://api.siamsil.org/health
curl -fsS https://api.siamsil.org/health/ready
curl -fsS 'https://api.siamsil.org/api/v1/dictionary?q=water'
```

Both health responses should report `"status":"ok"`. For O01, readiness should also report `language.database: true` and `language.parallel_sentences: 0`. The dictionary response should include “water” → *tui*.

Open `https://siamsil.org` and `https://www.siamsil.org` in a browser. Check that Dictionary returns results for “water”, Translate and Bible load and Siamsil AI can look up a verse such as John 3:16. To verify the exact deployed release, run this in the **`api`** container:

```bash
python scripts/check_release.py --url http://127.0.0.1:8000 \
  --sha256 "$SIAMSIL_DATA_BUNDLE_SHA256" --data-root /data
```

## 6. Updating and rollback

| Task | Action |
| --- | --- |
| Code | Merge to `main`; Coolify redeploys (or trigger Deploy). |
| New data release | Upload the bundle and its sibling `release.json` under a new `releases/sha256-<bundle digest>/` prefix. Update `SIAMSIL_DATA_BUNDLE_S3_KEY`, `SIAMSIL_DATA_BUNDLE_SHA256`, and `SIAMSIL_DATA_RELEASE_MANIFEST_SHA256` **together**, then redeploy the API. |
| Rollback data | Restore the previous release’s three pin values together and redeploy. A newer manifest SHA will block an older bundle from starting ([DATA_RELEASES.md](DATA_RELEASES.md)). |
| Postgres password | Change the role inside Postgres first, then update `POSTGRES_PASSWORD` and redeploy (same caution as [DEPLOY_VPS.md](DEPLOY_VPS.md)). |

## 7. Operator checklist (first production cut)

Do these in order; secrets stay off git and out of chat screenshots.

### Pins for the approved O01 schema-2 bundle (local `dist/`, 2026-12-04)

Use `dist/release.production.json` for this cut. The archive is about 22 MiB and unpacks to about 84 MiB.

| Pin | Value |
| --- | --- |
| Bundle object key | `releases/sha256-2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca/siamsil-data.tar.gz` |
| `SIAMSIL_DATA_BUNDLE_SHA256` | `2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca` |
| Manifest object key | `releases/sha256-2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca/release.json` |
| `SIAMSIL_DATA_RELEASE_MANIFEST_SHA256` | `96692885ea0eea11692c5ff907acdcc4393c77638e51cca6272c00f207a53a4a` |
| `SIAMSIL_RIGHTS_SHA256` (optional) | `422b6ae718775968a67f526c9e1e92178a8b26162c1b053c2cad118025e68790` |

In Cloudflare R2, scope an **Object Read & Write** token and a separate **Object Read only** token to the private bucket. On the laptop, run `aws configure --profile siamsil-r2-upload` and enter the upload token's S3 Access Key ID and Secret Access Key. Use region `auto`. Use the read-only token in Coolify. [Cloudflare R2 token setup](https://developers.cloudflare.com/r2/api/tokens/)

From the repository root, replace the endpoint with the S3 API endpoint shown for your bucket. Change `BUCKET` if you chose a different name. Then run:

```bash
(
  set -e
  ENDPOINT='https://YOUR-ACCOUNT-ID.r2.cloudflarestorage.com'
  BUCKET=siamsil-data-bundle
  BUNDLE_SHA=2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca
  MANIFEST_SHA=96692885ea0eea11692c5ff907acdcc4393c77638e51cca6272c00f207a53a4a
  RELEASE_URI="s3://${BUCKET}/releases/sha256-${BUNDLE_SHA}"
  export AWS_REQUEST_CHECKSUM_CALCULATION=when_required

  printf '%s  %s\n' "$BUNDLE_SHA" dist/siamsil-data.tar.gz \
    "$MANIFEST_SHA" dist/release.production.json | shasum -a 256 -c -

  r2_copy() {
    aws s3 cp --profile siamsil-r2-upload --endpoint-url "$ENDPOINT" --region auto "$@"
  }
  r2_copy --no-overwrite dist/siamsil-data.tar.gz "$RELEASE_URI/siamsil-data.tar.gz"
  r2_copy --no-overwrite dist/release.production.json "$RELEASE_URI/release.json"

  VERIFY_DIR=$(mktemp -d)
  trap 'rm -rf -- "$VERIFY_DIR"' EXIT
  r2_copy "$RELEASE_URI/siamsil-data.tar.gz" "$VERIFY_DIR/siamsil-data.tar.gz"
  r2_copy "$RELEASE_URI/release.json" "$VERIFY_DIR/release.json"
  printf '%s  %s\n' "$BUNDLE_SHA" "$VERIFY_DIR/siamsil-data.tar.gz" \
    "$MANIFEST_SHA" "$VERIFY_DIR/release.json" | shasum -a 256 -c -
)
```

Continue when both downloaded objects report `OK`. Use a current AWS CLI v2 for `--no-overwrite`. If an existing object fails verification, investigate before changing that release prefix. [AWS CLI `s3 cp` options](https://docs.aws.amazon.com/cli/latest/reference/s3/cp.html)

In step 4, set these Coolify variables together. The API derives the sibling `release.json` from the bundle key, so leave `SIAMSIL_DATA_RELEASE_MANIFEST_KEY` unset.

```text
SIAMSIL_DATA_BUNDLE_S3_KEY=releases/sha256-2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca/siamsil-data.tar.gz
SIAMSIL_DATA_BUNDLE_SHA256=2f86e2585f6f4f8ba9e0db9001ae1b67fb38e65bbed62c74c8835b2920efdfca
SIAMSIL_DATA_RELEASE_MANIFEST_SHA256=96692885ea0eea11692c5ff907acdcc4393c77638e51cca6272c00f207a53a4a
```

### Checklist

1. [ ] Verify local hashes, upload both O01 files to private R2 from the laptop and verify the hashes of the downloaded copies.
2. [ ] Provision Contabo, install Coolify and complete its first login (§1).
3. [ ] Point Cloudflare A records `@`, `www` and `api` to Contabo in DNS-only mode (§2).
4. [ ] Configure Coolify from the Git branch with `deploy/coolify/docker-compose.yml`, set the env and domains, deploy and wait for `/health/ready` (§3).
5. [ ] Run the smoke checks (§5). Keep the protected GitHub data-release workflow paused and `SIAMSIL_SERVE_PARALLEL_CORPUS=false`.

## Rules

- Never put the upload token, `.env`, or database passwords in the repository.
- Do not unpause the GitHub data-release workflow; releases stay manual.
- Do not enable OpenAI pilot or paid features here without the rights and approvals in DATA_RIGHTS.md and PRO_PLAN.md.
- The parallel corpus stays hidden (`SIAMSIL_SERVE_PARALLEL_CORPUS=false`).
