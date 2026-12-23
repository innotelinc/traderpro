# Deployment guide (GitHub, Coolify, DNS, NPM)

Target:

- Repository: `https://github.com/innotelinc/traderpro` (public, branch `main`)
- Coolify: `https://deploy.innotel.us` (behind Authentik SSO)
- Domain: `https://trader.innotel.tech`
- Runtime: the `Dockerfile` in the repository root; container port `8000`; health check `GET /healthz`.
- Live topology: Coolify app `traderpro` on the `localhost` server, published on host port
  `8797` (`8797:8000`), behind Nginx Proxy Manager (NPM) on `192.168.1.54`.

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
Without Docker: `uv run desk serve --port 8000 --include-ml` (uses the local `data/` and
`reports/`).

The container starts the dashboard and a continuous paper-trading loop
(`desk serve --include-ml --paper-interval 300 --paper-refresh-days 3`). The loop runs one
paper cycle every 300 seconds and refreshes a 3-day public candle window before each cycle.
The daily scheduler is off by default (`DESK_SCHEDULE_AT=` is empty). Set `DESK_SCHEDULE_AT`
to a UTC `HH:MM` value to enable the daily pipeline too.

Environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DESK_DATA_DIR` | `/app/data` (container) | DuckDB directory (`desk.duckdb`). |
| `DESK_REPORT_DIR` | `/app/reports` (container) | Markdown reports directory. |
| `DESK_SCHEDULE_AT` | empty (off) | UTC `HH:MM` for the optional daily pipeline; empty disables it. |
| `DESK_BIND_HOST` | `0.0.0.0` (container) | Dashboard bind host. |
| `PORT` | `8000` | Dashboard port (Coolify can override). |
| `DESK_EXCHANGE` | `okx` | Public market venue. |
| `DESK_SYMBOLS` | `BTC/USDT,ETH/USDT,SOL/USDT` | Research universe. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | Optional; without them alerts are local dry-run rows. |

ML candidates train causally on the training window only and use the same holdout gates and
paper eligibility rules as the rule baseline. CLI commands still default to rule-only unless
`--include-ml` is passed.

## 2. GitHub repository

The public repository `innotelinc/traderpro` already exists with `main` as the deployment
branch. Push updates to `main` (Coolify pulls the latest commit):

```bash
git push origin main
```

Use a GitHub PAT or SSH key with `repo` access for pushes. Do not commit tokens.

## 3. Coolify application

1. Open `https://deploy.innotel.us` and log in through Authentik.
2. Project `TraderPro` contains the application `traderpro`, built from
   `https://github.com/innotelinc/traderpro` (branch `main`).
3. Build pack: **Dockerfile** (path `/Dockerfile`). Port: `8000`.
4. Health check: path `/healthz`, port `8000`.
5. Persistent storage volumes:
   - `/app/data`
   - `/app/reports`
6. Environment variables: keep defaults or set `DESK_SYMBOLS`, `TELEGRAM_*`; optional
   `DESK_SCHEDULE_AT=06:00`.
7. Ports mapping: set `8797:8000` in Coolify. Do not also enable Coolify's own Traefik
   domain for this app; the host port is proxied by NPM.
8. Deploy and watch logs for `Continuous paper loop started` and `Read-only dashboard`. Check
   `http://192.168.1.85:8797/healthz` and the public URL.

## 4. Nginx Proxy Manager

Create or verify this proxy host in NPM (`https://proxy.innotel.us`):

- Domain: `trader.innotel.tech`
- Scheme: `http`
- Forward hostname / IP: `192.168.1.85`
- Forward port: `8797`
- Block Common Exploits: enabled; Cache Assets: disabled
- Access list: Public
- SSL certificate: Custom Certificate `cerulean-innotel.tech-wildcard`
  (`*.innotel.tech`, issued by Let's Encrypt, valid through Jan 23, 2027)
- Force SSL: enabled; HTTP/2 Support: enabled

`cashflow.innotel.tech` uses the same wildcard certificate and NPM pattern on port `8794`.
After saving, NPM should show `Online` for `trader.innotel.tech`.

## 5. DNS

The `innotel.tech` zone is managed in Technitium via Cerulean (`https://cerulean.innotel.us`),
not in Coolify. The record already exists:

```text
Type: A    Name: trader    Value: 73.68.203.71    TTL: 300
```

Verify from public DNS:

```bash
nslookup -type=A trader.innotel.tech. 8.8.8.8
```

If the Coolify host public IP changes, update this A record and the NPM forward target/port if
needed. The wildcard certificate is already installed in NPM, so no new certificate is needed
for `trader.innotel.tech`.

## 6. Verify the deployment

```bash
curl -sS https://trader.innotel.tech/healthz
curl -sS https://trader.innotel.tech/api/status
curl -sS -o /dev/null -w '%{http_code}\n' https://trader.innotel.tech/
curl -sS -o /dev/null -w '%{http_code}\n' https://trader.innotel.tech/report
```

Expected: `/healthz` returns `{"service":"traderpro","status":"ok",...}`; `/api/status`
returns HTTP 200 with `mode: "research_and_paper_only"` and `safety` text; `/` returns 200
HTML; `/report` returns 200 Markdown. Coolify should show `running:healthy`. After the first
ML-enabled pipeline completes, `/api/status` shows stored `ml_models` and latest validations
for both `rule` and `ml` families. It also shows `latest_paper_cycle` with each validated
strategy's signal, metric values (funding z-score or ML probability), and block reasons.
The paper loop regenerates the daily report each cycle, so `/report` has the current date.

## 7. Safety boundary in production

- No exchange API keys are needed or read. Do not add them to Coolify env vars.
- The dashboard is read-only: only `GET`/`HEAD`; write methods return `405`.
- Paper orders exist only in DuckDB. No real order code path exists.
- Optional Telegram sends notifications only when both Telegram variables are set.
