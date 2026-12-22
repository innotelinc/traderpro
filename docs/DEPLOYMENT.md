# Deployment guide (GitHub, Coolify, DNS)

Target:

- Repository: `github.com/innotelinc/traderpro`
- Coolify: `https://deploy.innotel.us` (behind Authentik SSO)
- Domain: `https://trader.innotel.tech`
- Runtime: the `Dockerfile` in the repository root; port `8000`; health check `GET /healthz`.

This service is public-data research and simulated paper trading only. Do not add exchange API
keys. Optional Telegram variables are `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

## 1. Build and run locally

```bash
docker build -t traderpro:local .
docker run --rm -p 8000:8000 \
  -v traderpro_data:/app/data -v traderpro_reports:/app/reports \
  traderpro:local
```

Open `http://127.0.0.1:8000/`; JSON status is `/api/status`; raw latest report is `/report`.
Without Docker: `uv run desk serve --port 8000` (uses the local `data/` and `reports/`).

The container starts the dashboard and runs one daily pipeline pass on first start
(`desk serve --run-now`), then schedules the pipeline at `DESK_SCHEDULE_AT` (default `06:00`
UTC). Set `DESK_SCHEDULE_AT=` to an empty value to disable the scheduler.

Environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DESK_DATA_DIR` | `/app/data` (container) | DuckDB directory (`desk.duckdb`). |
| `DESK_REPORT_DIR` | `/app/reports` (container) | Markdown reports directory. |
| `DESK_SCHEDULE_AT` | `06:00` | UTC `HH:MM` for the daily pipeline; empty disables it. |
| `DESK_BIND_HOST` | `0.0.0.0` (container) | Dashboard bind host. |
| `PORT` | `8000` | Dashboard port (Coolify can override). |
| `DESK_EXCHANGE` | `okx` | Public market venue. |
| `DESK_SYMBOLS` | `BTC/USDT,ETH/USDT,SOL/USDT` | Research universe. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | Optional; without them alerts are local dry-run rows. |

The first startup pipeline uses the rule baseline. To include the optional ML candidates in
scheduled runs, set the container command to `desk serve --run-now --include-ml` (or add
`--include-ml` in a custom start command in Coolify).

## 2. GitHub repository

Create `innotelinc/traderpro` and push the local `main` branch:

```bash
git remote add origin https://github.com/innotelinc/traderpro.git
git push -u origin main
```

Authentication needs a GitHub PAT or SSH key with `repo` access. Do not commit tokens.

## 3. Coolify application

1. Open `https://deploy.innotel.us` and log in through Authentik.
2. Create a Project (for example `traderpro`), then add a Resource from a **Public/Private
   Git Repository** pointing at `https://github.com/innotelinc/traderpro` (branch `main`).
   For a private repo, add a GitHub source/app or deploy key in Coolify.
3. Build pack: **Dockerfile** (path `/Dockerfile`). Port: `8000`.
4. Health check: path `/healthz`, port `8000`.
5. Persistent storage: mount two volumes:
   - `/app/data`
   - `/app/reports`
6. Environment variables: keep defaults or set `DESK_SYMBOLS`, `TELEGRAM_*`; optional
   `DESK_SCHEDULE_AT=06:00`.
7. Domain: add `https://trader.innotel.tech` in Coolify's Domains field and enable HTTPS.
8. Deploy and watch logs for `Read-only dashboard` and the daily pipeline summary. Check
   `https://trader.innotel.tech/healthz` and `https://trader.innotel.tech/api/status`.

## 4. DNS

`trader.innotel.tech` needs a DNS `A` record (and `AAAA` if the server has IPv6) pointing to
the Coolify server IP. At the time of writing `deploy.innotel.us` resolves to `73.68.203.71`
and `api.github.com/repos/innotelinc/traderpro` returned 404 (repo not created yet). Verify
before changing DNS:

```bash
nslookup -type=A deploy.innotel.us. 8.8.8.8
nslookup -type=A trader.innotel.tech. 8.8.8.8
```

If Coolify's server IP is unchanged, create:

```text
Type: A    Name: trader    Value: 73.68.203.71    TTL: auto/300
```

If Coolify uses a different IP or a proxy (Cloudflare), use the value Coolify shows for the
domain. DNS changes require access to the `innotel.tech` zone; if the zone is not in Coolify,
set the record at the DNS provider, then wait for propagation before issuing the certificate
in Coolify.

## 5. Safety boundary in production

- No exchange API keys are needed or read. Do not add them to Coolify env vars.
- The dashboard is read-only: only `GET`/`HEAD`; write methods return `405`.
- Paper orders exist only in DuckDB. No real order code path exists.
- Optional Telegram sends notifications only when both Telegram variables are set.
