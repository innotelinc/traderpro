# Deployment guide (GitHub, Coolify, DNS, NPM)

Target:

- Repository: `https://github.com/innotelinc/traderpro` (public, branch `main`)
- Coolify: `https://deploy.innotel.us` (behind Authentik SSO)
- Domain: `https://trader.innotel.tech`
- Runtime: the `Dockerfile` in the repository root; container port `8000`; health check `GET /healthz`.
- Live topology: Coolify app `traderpro` on the `localhost` server, published on host port
  `8797` (`8797:8000`), behind Nginx Proxy Manager (NPM) on `192.168.1.54`.

This service uses public market data. Paper trading is the default. The TraderPro Terminal is
served at `/` and the classic research dashboard at `/classic`. Write actions in the terminal
need `DESK_ADMIN_TOKEN` because NPM forwards client headers. The live gateway defaults to
Public.com (real money) and keeps Alpaca as an optional alternative. It stays locked unless
`PUBLIC_API_SECRET` (optional `PUBLIC_ACCOUNT_ID`) or Alpaca keys are set, plus
`DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS`; the operator then uses **Unlock live trading**
and ticks the real-money confirmation checkbox. The topbar Paper/Live toggle switches the
terminal between paper books and the live account. Every real-money order needs a second
confirmation. The Public.com adapter has been verified against the live account with
read-only snapshots and connection tests; the Alpaca adapter is mock-tested only. Optional
Telegram variables are `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

## 1. Build and run locally

```bash
docker build -t traderpro:local .
docker run --rm -p 8000:8000 \
  -v traderpro_data:/app/data -v traderpro_reports:/app/reports \
  traderpro:local
```

Open `http://127.0.0.1:8000/` for the TraderPro Terminal (`/classic` for the legacy dashboard);
JSON status is `/api/status`; raw latest report is `/report`.
Without Docker: `uv run desk serve --port 8000 --include-ml` (uses the local `data/` and
`reports/`).

The container starts the terminal server, a continuous paper-trading loop, the automation
rule loop, and the read-only Public.com reconciliation loop (`desk serve --include-ml --paper-interval 300 --paper-refresh-days 3`). The reconciliation loop only reads the portfolio snapshot; it never submits, cancels, or changes an order and never enables live routing. It syncs positions, open orders, fills, cash, and credential health into Live and Portfolio, with stale-data and drift warnings. The paper
loop runs one cycle every 300 seconds and refreshes a 3-day public candle window before each
cycle. Automation rules are seeded on first start; the enabled defaults are "Sniper scan - all
markets" every 300 seconds and "Sniper paper execution" every 900 seconds. The paper execution
rule places simulated ticket buys under explicit caps (max $250 all-in per order, 1 order per
run, 2 orders per day per rule, grade A or higher, LONG spot crypto/stocks/ETFs only). A server
ceiling caps all automation at 20 orders and $5,000 all-in per UTC day, and fills require a
valid bid/ask and a fresh quote (crypto 2 min, US quotes 30 min). It never sends live orders.
Existing databases with the original four default rules get the paper execution rule added on
startup. Use `--no-automation` locally to disable the rule loop. The daily scheduler is off
by default (`DESK_SCHEDULE_AT=` is empty). Set `DESK_SCHEDULE_AT` to a UTC `HH:MM` value to
enable the daily pipeline too.

Environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DESK_DATA_DIR` | `/app/data` (container) | DuckDB directory (`desk.duckdb`). |
| `DESK_REPORT_DIR` | `/app/reports` (container) | Markdown reports directory. |
| `DESK_SCHEDULE_AT` | empty (off) | UTC `HH:MM` for the optional daily pipeline; empty disables it. |
| `DESK_BIND_HOST` | `0.0.0.0` (container) | Terminal bind host. |
| `PORT` | `8000` | Terminal port (Coolify can override). |
| `DESK_ADMIN_TOKEN` | unset | Required for terminal writes through NPM (browser sends `X-Desk-Token`). Without it, writes work only from direct loopback requests. |
| `PUBLIC_API_SECRET` (or `PUBLIC_COM_API_SECRET`) | unset | Public.com personal API secret, server env only. Leave unset to keep Public.com live routing locked. |
| `PUBLIC_ACCOUNT_ID` | unset | Optional Public.com account id; the first brokerage account is used when unset. |
| `PUBLIC_API_BASE_URL` | `https://api.public.com` | Optional Public.com API base URL (HTTPS; HTTP only for local tests). |
| `DESK_LIVE_BROKER` | auto | `public` or `alpaca`. Auto prefers Public.com when its secret is set, then Alpaca when its keys are set, else Public.com (locked). |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | unset | Optional Alpaca gateway keys, server env only. Leave unset to keep Alpaca routing locked. |
| `ALPACA_ENV` | `paper` | `paper` or `live` when the Alpaca gateway is selected. |
| `DESK_LIVE_TRADING` | unset | Must be `I_UNDERSTAND_REAL_ORDERS` to unlock live order submission. |
| `DESK_LIVE_MAX_NOTIONAL` | `5000` | Server-side USD notional cap for one live order (options use 100x; clamped to 10 through 10,000,000). |
| `DESK_LIVE_DAILY_MAX_NOTIONAL` | `5000` | Server-side USD notional cap across submitted live orders per UTC day (clamped to 10 through 10,000,000). |
| `DESK_LIVE_MAX_ORDERS_PER_DAY` | `10` | Maximum submitted/unknown live orders per UTC day in the same execution mode (1 through 1000). |
| `DESK_LIVE_SYMBOL_COOLDOWN_SECONDS` | `120` | Per-symbol cooldown after a submitted/unknown live order (0 through 86,400; 0 disables). |
| `DESK_LIVE_OPTIONS_MAX_LOSS` | `500` | Defined-risk USD max loss cap for long single-leg option orders and option affordability budget (1 through 1,000,000). |
| `DESK_LIVE_OPTIONS_MAX_CONTRACTS` | `10` | Maximum contracts per single-leg option order (1 through 1000). |
| `DESK_LIVE_SYNC_INTERVAL_SECONDS` | `60` | Read-only Public.com reconciliation sync interval in seconds (10 through 3600). |
| `DESK_LIVE_SYNC_STALE_SECONDS` | `180` | Age after which a reconciliation snapshot is stale and warns (30 through 14400). |
| `DESK_TICKET_PROTECTIONS` | `1` (on) | Set `0`, `off`, or `false` to disable all sim-ticket buy protections (cooldown, losing-close lock, daily loss lock). |
| `DESK_TICKET_COOLDOWN_MINUTES` | `60` | Per-symbol sim-ticket buy cooldown after a losing sell fill; `0` disables it (0 to 1440). |
| `DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY` | `3` | Sim-ticket losing-close lock on new buys until the next UTC day; `0` disables it (0 to 100). |
| `DESK_TICKET_DAILY_LOSS_PCT` | `2` | Sim-ticket daily realized-loss lock as a percent of starting ticket cash; `0` disables it (0 to 100). |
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
   `DESK_SCHEDULE_AT=06:00`. Set `DESK_ADMIN_TOKEN` to a long random secret so terminal writes
   work through NPM, then enter the same token in Connections in the browser. Leave
   `PUBLIC_API_SECRET`, `ALPACA_*`, and `DESK_LIVE_TRADING` unset unless you explicitly configure
   live routing. For Public.com live trading set `PUBLIC_API_SECRET` (server env only), optional
   `PUBLIC_ACCOUNT_ID`, and `DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS`, then deploy and use
   the **Unlock live trading** button with the real-money confirmation checkbox.
7. Ports mapping: set `8797:8000` in Coolify. Do not also enable Coolify's own Traefik
   domain for this app; the host port is proxied by NPM.
8. Deploy and watch logs for `Continuous paper loop started` and `TraderPro Terminal:
   http://...`. Check `http://192.168.1.85:8797/healthz` and the public URL.

### Docker Hub rate limit and the base image

The `Dockerfile` starts with `FROM mirror.gcr.io/library/python:3.12-slim`, not
`FROM python:3.12-slim`. Keep the `mirror.gcr.io/library/` prefix on the base image.

Cause of the failed builds on 2026-12-24: Docker Hub rate-limits anonymous image pulls
per public IPv4 address (documented as 100 pulls per 6 hours; 200 for a signed-in free
account). A normal Coolify build uses the base image that is already on the server, so
it passed. A forced rebuild (Coolify **Force rebuild**, or the API with `force=true`)
passes `--no-cache` and asks Docker Hub again for the `library/python:3.12-slim`
manifest from the host's shared public IP. When that IP was over the limit, the build
failed with
`unexpected status from HEAD request to https://registry-1.docker.io/v2/library/python/manifests/3.12-slim: 429 Too Many Requests`
(Coolify deployments `oysbejpjym47lpewhbpiexrz`, `qhp0rz8ffsryhmhitsb1x5rv`, and
`kifhec0csmsqypu3ewhzqqmt`).

`mirror.gcr.io` is Google's mirror (pull-through cache) of Docker Hub official images.
On 2026-12-24 it served the same multi-arch index digest as Docker Hub
(`sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`) and all
layers of the `linux/amd64` image. Cached pulls from the mirror do not count against
Docker Hub pull limits. Cached and no-cache builds both use it. The `apt-get` and
`pip install` steps use Debian and PyPI, not Docker Hub.

If the mirror stops serving the tag (Google keeps frequently pulled images only),
check the tag before changing the `FROM` line. Use a mirrored digest or another
registry that is not rate-limited. As an optional server-level fallback, add a Docker
Hub account in Coolify under **Registries** (or **Servers > localhost > Registries**).
Coolify then runs `docker login` for the server user, and the authenticated quota
applies to Docker Hub pulls from that server. The Python base image does not need
this login.

To verify, start a deploy or a **Force rebuild** and check the build log: it should
pull `mirror.gcr.io/library/python:3.12-slim` and show no `429` error. Then run the
read-only smoke gate from section 6.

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

Run the offline UI browser check before deploy: `node scripts/browser_check.mjs` (needs Node 22+
and Chrome or Edge; it starts a temporary local server with fake providers and checks the
Options expiry picker, Automation paper-order form layout, admin token flow, walk-forward
Research Lab gates and paper promotion, read-only Live/Portfolio reconciliation, option
affordability prefill, and mobile layout; the browser check uses the America/New_York time zone,
so option expiry dates must show their UTC date). GitHub Actions runs the tests, JS checks,
browser check, local deploy smoke, and a Docker image build on every push/PR; the image build
also checks that the `mirror.gcr.io` base image pulls.

After the Coolify redeploy finishes, run the read-only post-deploy smoke gate:

```bash
python scripts/deploy_smoke.py --base-url https://trader.innotel.tech
```

It sends GET requests only (no live orders, no secrets printed) and checks `/healthz`,
`/api/status`, `/api/terminal/summary`, `/api/terminal/portfolio` (read-only reconciliation),
`/api/terminal/live/overview`, `/api/terminal/live/reconciliation`, `/api/terminal/research`,
and the new terminal HTML markers.

```bash
curl -sS https://trader.innotel.tech/healthz
curl -sS https://trader.innotel.tech/api/status
curl -sS -o /dev/null -w '%{http_code}\n' https://trader.innotel.tech/
curl -sS -o /dev/null -w '%{http_code}\n' https://trader.innotel.tech/classic
curl -sS https://trader.innotel.tech/api/terminal/summary | head -c 400
curl -sS 'https://trader.innotel.tech/api/terminal/options?underlying=BTC-USD' | head -c 400
curl -sS -o /dev/null -w '%{http_code}\n' https://trader.innotel.tech/report
```

Expected: `/healthz` returns `{"service":"traderpro","status":"ok",...}`; `/api/status`
returns HTTP 200 with `mode: "research_and_paper_only"` and `safety` text; `/` returns the
terminal HTML; `/classic` returns the legacy HTML; `/api/terminal/summary` returns terminal
state including `write_access`; `/report` returns 200 Markdown. Coolify should show
`running:healthy`. After the first
ML-enabled pipeline completes, `/api/status` shows stored `ml_models` and latest validations
for both `rule` and `ml` families. It also shows `latest_paper_cycle` with each validated
strategy's signal, metric values (funding z-score or ML probability), and block reasons.
The paper loop regenerates the daily report each cycle, so `/report` has the current date.

## 7. Safety boundary in production

- Public market data needs no exchange API keys. Do not add exchange keys to Coolify env vars.
- Set `DESK_ADMIN_TOKEN` so `/api/terminal/*` writes need `X-Desk-Token`; without it, writes
  from behind NPM are rejected. `/api/terminal/ticket/preview` is allowed without write access.
  `/api/status` still rejects write methods with `405`.
- Paper orders and the simulated ticket exist only in DuckDB. Ticket protections (per-symbol
  cooldown after a losing close, losing-close lock, daily loss lock) default on but are
  configurable with `DESK_TICKET_PROTECTIONS`, `DESK_TICKET_COOLDOWN_MINUTES`,
  `DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY`, and `DESK_TICKET_DAILY_LOSS_PCT`. Set the main switch
  off or set a threshold to `0` to turn that guard off. Automation rules can place simulated
  ticket orders only through `paper_ticket` on Sniper rules, under the rule's stored grade,
  per-order USD, per-run, and per-rule per-day caps, the shared server ceiling (20 orders and
  $5,000 all-in per UTC day), the valid-spread and fresh-quote policy, and the ticket's own
  checks. Automation rules never send live orders.
- The live gateway (Public.com by default, Alpaca optional) is off unless the broker keys and
  `DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS` are set, the operator ticks the real-money
  confirmation checkbox to arm the session, and every real-money order gets a second confirmation. It is limit-only, capped by `DESK_LIVE_MAX_NOTIONAL`, and every armed
  attempt (including rejections) is audited. Public.com orders use real money. The Public.com
  adapter is verified against the live account with read-only snapshots and connection tests;
  the Alpaca adapter is mock-tested only. Leave those variables unset for paper-only operation.
  Keys stay in server env; the browser never receives keys, tokens, or account ids.
- Optional Telegram sends notifications only when both Telegram variables are set.
