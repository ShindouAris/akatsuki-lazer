# akatsuki-lazer

A private-server backend for the osu! lazer client: a Python (FastAPI) API plus Go services for the realtime hubs
(multiplayer, spectator, metadata). It is built to be used with the modified client
<https://github.com/ShindouAris/osu>; an unmodified client needs extra work (see
[Connecting an unmodified osu!lazer client](#connecting-an-unmodified-osu-lazer-client): a small endpoint patch).

```
 osu! lazer client
   |  REST /api/v2, OAuth                                        -> app          (Python, FastAPI)  :8000
   |  /multiplayer  (SignalR + MessagePack)                      -> multiplayer  (Go)               :8081
   |  /spectator    (SignalR + MessagePack)                      -> spectator    (Go)               :8082
   |  /metadata     (SignalR + MessagePack)                      -> metadata     (Go)               :8084
                                                                       |  /internal/*  (X-Internal-Key)
                                                                       v
                                                    app  <->  PostgreSQL + Redis + SeaweedFS/S3
```

| Part | Where | Does |
|---|---|---|
| `app` | `app/` | REST API (`/api/v2`), OAuth2/JWT, scores, beatmaps, chat, internal API |
| `multiplayer` | `multiplayer/cmd/multiplayer` | rooms, ranked play, matchmaking, duels |
| `spectator` | `multiplayer/cmd/spectator` | live gameplay streaming, replay frame buffer in Redis |
| `metadata` | `multiplayer/cmd/metadata` | presence, daily challenge, beatmap updates |
| `seed` | `app/seeders/` | fills the matchmaking pools with ranked/loved beatmaps (metadata only) |

The three Go services are built from one image (`multiplayer/Dockerfile`) and store everything through the app's
internal API.

## Contents

1. [Quick start](#quick-start-docker)
2. [Connecting the modified client](#connecting-the-modified-client)
3. [Connecting an unmodified osu!lazer client](#connecting-an-unmodified-osu-lazer-client)
4. [Public hosting: TLS, nginx, Cloudflare Tunnel](#tls-and-public-hosting)
5. [Configuration](#configuration)
6. [Status: what works and what is missing](#status-what-works-and-what-is-missing)
7. [Storage, running without Docker, tests, layout](#where-replays-and-beatmaps-are-stored)

## Quick start (Docker)

```bash
cp .env.example .env            # edit: SECRET_KEY, OAUTH_CLIENT_SECRET, INTERNAL_API_KEY (required)

# JWT signing keys: the app reads cert/private.pem and cert/public.pem (it does not create them); the Go
# services verify tokens with public.pem.
mkdir -p cert
openssl genrsa -out cert/private.pem 2048
openssl rsa -in cert/private.pem -pubout -out cert/public.pem

# Local HTTPS (SSL=true, the default): development certificates into ./dev-certs (git-ignored, private keys!)
cd multiplayer && go run ./cmd/devcert && cd ..
certutil -user -addstore Root "dev-certs\ca.pem"      # Windows: trust the CA for your user

docker compose up -d --build    # postgres, redis, seaweedfs, app (migrates on start), multiplayer, spectator, metadata
docker compose run --rm seed    # once: matchmaking pools and their beatmaps (needs the beatmap mirror)
```

Optional, for a big pool (roughly 10,000 ranked and loved beatmaps, metadata only; files are fetched when a client
asks for them): run the discover seeder before the pool seeder.

```bash
docker compose run --rm seed python -m app.seeders matchmaking-discover matchmaking
```

- API `https://localhost:8000/api/v2/` (docs at `/docs`)
- Hubs `https://localhost:8081/multiplayer`, `:8082/spectator`, `:8084/metadata`
- PostgreSQL `127.0.0.1:3333`, Redis `127.0.0.1:9090`, SeaweedFS S3 `127.0.0.1:8333` for tools on the host.

Rebuilding a service drops connected clients and closes open rooms; do not do it in the middle of a test.
More detail: [`docs/LOCAL_CLIENT_TESTING.md`](docs/LOCAL_CLIENT_TESTING.md).

## Connecting the modified client

The fork <https://github.com/ShindouAris/osu> adds a custom-server section to the client. Run it, **sign out**, then
Settings -> Debug -> Server:

| Setting | Local (`SSL=true`) | Behind a tunnel / proxy (`SSL=false`, one hostname) |
|---|---|---|
| Use custom server | on | on |
| Server URL | `https://localhost:8000` | `https://lazer.example.com` |
| Metadata socket URL | `https://localhost:8084` | `https://lazer.example.com` |
| Spectator socket URL | `https://localhost:8082` | `https://lazer.example.com` |
| Multiplayer socket URL | `https://localhost:8081` | `https://lazer.example.com` |
| Client ID | `OAUTH_CLIENT_ID` (default `5`) | same |
| Client secret | `OAUTH_CLIENT_SECRET` from `.env` | same |

Press "restart to apply". The client appends `/multiplayer`, `/spectator` and `/metadata` itself. With a single
public hostname the ingress routes those three paths to the Go services (see below), so the three socket URLs can
equal the server URL.

For local testing the development CA must be trusted by the machine running the client, otherwise it cannot reach
the hubs. Test accounts can be created through registration in the client.

Players can also find connection instructions in the in-game Wiki tab or at `/wiki/Main_page` in a browser.
The guide is available in Vietnamese and English. It uses the configured public `API_BASE_URL` and
`OAUTH_CLIENT_ID`. To edit the guide, see [the Markdown source](app/wiki_pages/).

## Connecting an unmodified osu!lazer client

The official client has no custom-server setting, so it needs a small source patch: point its endpoint
configuration at this server. This works on a stock osu!lazer checkout.

1. Add `osu.Game/Online/LocalEndpointConfiguration.cs`:

   ```csharp
   public class LocalEndpointConfiguration : EndpointConfiguration
   {
       public LocalEndpointConfiguration()
       {
           WebsiteUrl = APIUrl = @"http://localhost:8000";
           APIClientSecret = @"change-me";          // OAUTH_CLIENT_SECRET from .env
           APIClientID = "5";                        // OAUTH_CLIENT_ID
           SpectatorUrl = "http://localhost:8000/spectator";
           MultiplayerUrl = "http://localhost:8000/multiplayer";
           MetadataUrl = "http://localhost:8000/metadata";
       }
   }
   ```

2. In `OsuGameBase.cs` make the client use it:

   ```csharp
   public virtual EndpointConfiguration CreateEndpoints() => new LocalEndpointConfiguration();
   ```

3. For plain `http://` (server running with `SSL=false`), bypass certificate checks: add an SSL bypass to the
   `SocketsHttpHandler` in osu-framework's `WebRequest.cs`, and set `OSU_INSECURE_REQUESTS=1` when running.

4. Build and run:

   ```bash
   export OSU_INSECURE_REQUESTS=1
   dotnet build osu.Desktop.slnf
   dotnet run --project osu.Desktop
   ```

With this setup the hubs are separate Go services, so use their ports (or one public hostname that routes the three
paths, see [TLS and public hosting](#tls-and-public-hosting)):

```csharp
SpectatorUrl = "http://localhost:8082/spectator";
MultiplayerUrl = "http://localhost:8081/multiplayer";
MetadataUrl = "http://localhost:8084/metadata";
```

Features that rely on custom client code in the fork (queue pool picker tweaks, server-returned pp on the result
screen, ...) are absent in a stock client.

## TLS and public hosting

One switch in `.env` controls the app **and** the three Go hubs:

| `SSL` | Behaviour |
|---|---|
| `true` (default) | HTTPS with `dev-certs/localhost*.pem`; the hubs trust the dev CA to call the app |
| `false` | plain HTTP everywhere, no pem files needed; put TLS in front (nginx + certbot, Cloudflare Tunnel, ...) |

Set `FORWARDED_ALLOW_IPS` to the IP addresses or CIDRs of the direct trusted proxy peers so
client IPs and schemes are correct behind a proxy. Cloudflare
sends the real client IP in `CF-Connecting-IP`.

**Cloudflare Tunnel (no open ports):** `cloudflared/config.yml` routes `/multiplayer`, `/spectator`, `/metadata` and
everything else on one hostname to the matching service over HTTP.

```bash
cloudflared tunnel login && cloudflared tunnel create akatsuki-lazer
cloudflared tunnel route dns akatsuki-lazer lazer.example.com
# copy the generated <id>.json to cloudflared/credentials.json (git-ignored); put <TUNNEL_ID> and your hostname
# into cloudflared/config.yml; set SSL=false in .env
docker compose --profile tunnel up -d --build
```

**nginx + certbot:** terminate TLS in nginx, proxy `/multiplayer` -> `:8081`, `/spectator` -> `:8082`,
`/metadata` -> `:8084`, `/` -> `:8000`; add `Upgrade`/`Connection` headers for WebSockets and
`proxy_read_timeout 3600s`. Do not publish ports 8081-8085 to the internet (8083/8085 are the internal APIs).

> [!NOTE]
> Both `SSL` modes and plain-HTTP hubs boot, and the Cloudflare Tunnel setup has been tested with a real client.
> nginx + certbot follows the same plain-HTTP setup but has not been tried.

## Configuration

Settings come from environment variables or `.env` (see `.env.example` for every key):

| Variable | Meaning |
|---|---|
| `SSL` | `true`: HTTPS with the dev certificates; `false`: plain HTTP behind a TLS-terminating proxy (app and Go hubs) |
| `DATABASE_URL` | `postgresql+asyncpg://...` (SQLite `sqlite+aiosqlite:///./osu.db` for quick local runs) |
| `REDIS_URL` | Redis, required for caching, the spectator frame buffer and beatmap update queue |
| `SECRET_KEY` | change in production (`openssl rand -hex 32`) |
| `OAUTH_CLIENT_ID` / `OAUTH_CLIENT_SECRET` | must match the client's endpoint configuration |
| `API_BASE_URL` / `WEBSITE_URL` | public URLs of the server; `https://` when the client talks to it |
| `USE_BEATMAP_MIRROR`, `BEATMAP_MIRROR_URL` | beatmap source; with the mirror off, `OSU_API_CLIENT_ID/SECRET` are used |
| `S3_*`, `SEAWEEDFS_*` | object storage for replays and beatmap files (see below) |
| `INTERNAL_API_KEY` | enables `/internal/*`; must equal the Go services' key. Empty disables the internal API |
| `USE_EXTERNAL_MULTIPLAYER` | `true` when the Go service serves `/multiplayer` |
| `USE_EXTERNAL_SPECTATOR`, `SPECTATOR_INTERNAL_URL` | Go spectator service (`http://spectator:8083`) |
| `USE_EXTERNAL_METADATA`, `METADATA_INTERNAL_URL` | Go metadata service (`http://metadata:8085`) |
| `PP_CAP_VANILLA/RELAX/AUTOPILOT` | most pp one play may award per board (0 = no cap) |

`docker-compose.yml` sets the `USE_EXTERNAL_*` flags and the Go services' own variables. Those are documented in
[`multiplayer/README.md`](multiplayer/README.md).

## Status: what works and what is missing

Everything under "Working" has been tested by the maintainer with real clients (two modified clients for ranked
play and multiplayer).

### Working (tested with real clients)

- **Ranked play** with two modified clients: queue, pairing, the **Pick Phase** (card hand) and the **star rating
  decided** screen.
- Login with a custom server, hubs over HTTPS with the dev CA, multiplayer rooms and spectating.

**Players and social:** registration, OAuth2 password + refresh tokens, profiles and statistics for all modes,
friends and blocks (country flag now returned correctly), chat channels and presence, notifications, live rank lookup,
rank history, batch user lookup (no more "Unknown user"), own flag/avatar/cover via API (see below).

**Beatmaps and scores:** lookup by id/checksum/filename, beatmapset search (the "Has Leaderboard" filter lists only
ranked, approved and loved maps), download from a mirror or the official API, cover images, score tokens and
submission, score and replay download (replay frames from the Go spectator are decoded), PP calculation, beatmap
leaderboards, **favouriting beatmapsets** (`POST /beatmapsets/{id}/favourites`, `GET /me/beatmapset-favourites`, and
`has_favourited` on the set). A beatmapset archive that comes back empty or is not a zip is never stored: the next
mirror is tried and a damaged cached copy is downloaded again.

**Boards (nomod / Relax / Autopilot):** a play goes to exactly one board by its mods (**RX** -> Relax in osu!,
taiko and catch; **AP** -> Autopilot in osu! only; anything else -> vanilla). Each board has its own leaderboard,
statistics, Redis pp ranking and rankings page. Endpoints take `?variant=vanilla|rx|ap`.

**Medals:** 84 medals with the rules of score-service-rs, awarded while a play is processed and pushed over the
notifications WebSocket.

**Spectating (Go service):** `/spectator` including the V2 targets, frame buffering for late watchers, replay
frames written for score replays.

**Metadata (Go service):** presence, friends online state, daily challenge, multiplayer room stats, beatmap
updates; the Python app forwards to it through the internal API.

**Multiplayer (Go service):** lobby and rooms (host/queue modes, playlist, mods, ready/start/abort, skip votes,
kick, host transfer, invitations), head-to-head and team versus, start timers, room scores and leaderboards.

**Ranked play and matchmaking:** OpenSkill-rated pairing, duels, card hands, discard/play stages and damage rules.
About 10,000 ranked and loved maps seeded as cards, **5 modes**: HD, RX HD, RX NC, AP HD and AP DT (edit `DUEL_MODES`
in `app/seeders/matchmaking_seeder.py` and re-run the seeder to change them; a mode that is removed is deactivated, not
deleted, so its ratings and history stay). Pool cards are cached in the Go service for a minute. The result screen after a ranked match is faster (beatmap prefetch, PP and replay work off the event loop).

**Own flag, avatar and cover** (the client has no screen for this; `-k` skips the dev certificate check):

```bash
curl -k -X PUT    -H "Authorization: Bearer $TOKEN" -F "file=@avatar.png"  https://localhost:8000/api/v2/me/avatar   # PNG/JPEG/GIF/WebP, 2 MB
curl -k -X PUT    -H "Authorization: Bearer $TOKEN" -F "file=@cover.jpg"   https://localhost:8000/api/v2/me/cover    # 6 MB
curl -k -X PUT    -H "Authorization: Bearer $TOKEN" -F "country_code=JP"   https://localhost:8000/api/v2/me/country  # any 2 letters
curl -k -X DELETE -H "Authorization: Bearer $TOKEN" https://localhost:8000/api/v2/me/avatar                         # same for /cover
```

### New client API support

Run `alembic upgrade head` before using these endpoints. The Docker app runs migrations on startup.

- Results V2 uses `GET /beatmapsets/{id}/ratings` to read the local average and your vote. POST a form
  with `rating` from 1 to 10 to vote, or POST without a rating to clear it. Search includes `has_favourited`.
- New beatmapsets store the source's online timing `offset` in milliseconds. Existing cached sets default
  to zero until refreshed.
- Single-user profiles and `/me` include `matchmaking_stats` for active ranked pools, with the latest
  ten results per pool. Rating and rank follow the multiplayer hub.
- RX Perfect Timing uses the existing Relax board and PP rules. Results V2 can still show locally calculated
  PP when the client has a performance breakdown.

### Multiplayer and maintenance

Upgrade both the API and the multiplayer hub together. The API migration adds playlist item fields
for freestyle and a snapshot of the teams at load time. Freestyle permits another difficulty in
the same set and compatible ruleset conversions. The item scores endpoint includes each player's
`team_id` and `team_scores` (team IDs 0 and 1, one best score per participant) for new team rounds.
Old rounds without a roster retain individual scores only.

A replacement connection starts outside the room and can join again. The host transfers on disconnect.
A disconnect clears the queue. Leaving an ongoing ranked game can forfeit it, including on a network drop.

To preview PP changes for osu! Relax:

```sh
docker compose exec app python -m app.recalculate_pp --mode osu --board relax
```

Omit both filters for all boards. Add `--apply` during maintenance with score submissions paused and
workers drained. Back up PostgreSQL first. Each board commits separately, then rebuilds its Redis
index. Rerun after a Redis failure. The job reads local and object-store .osu files, skips unavailable
maps, and leaves failed or ineligible scores alone. Preview may populate the local file cache.

### Player progression

Apply the new migrations before starting the server. Schedule a UTC Daily Challenge with
`python -m app.manage_progression daily YYYY-MM-DD BEATMAP_ID`. Use a beatmap already in the
database. A challenge runs from midnight UTC to midnight UTC. Profile stats count passed plays
and use the best score per player for placements once the challenge ends.

Use `python -m app.manage_progression season POOL_ID NAME START END` with ISO 8601 timestamps
that include a timezone. One season appears in profiles at a time. A win earns three season
points, a draw earns one, and a loss earns zero. Ties share a rank. The season uses one
division and Elo stays on the pool.
After the season ends, `season-rewards --help` shows how to grant a badge to the top ranks.
Ties at the cutoff receive the same reward. Use the `badge` command to grant a badge to an
individual user.

Owners can pin or unpin a score using PUT or DELETE on `/api/v2/scores/{id}/pin`.
PUT `/api/v2/me/pinned-badge` with a JSON object containing `image`, or set `image`
to null to clear it. Full rating history is available under
`/api/v2/users/{id}/matchmaking/{pool_id}/history`, with a `before` cursor.

### Community

- Lazer can read and post beatmapset comments, reply, vote and delete comments it owns. News uses
  the same API. The editor discussion link opens a separate read-only thread for each difficulty.
  An authenticated API client can post to that thread with comment type `beatmap_discussion`
  and the difficulty ID.
- Publish or update a plain-text article with
  `python -m app.publish_news SLUG TITLE AUTHOR FILE`. The custom client opens the article on
  the configured website. Existing clients with a hardcoded osu! news URL need the client update.
- Playlist totals use one best passing attempt per player and item. The owner can close the playlist.
  The migration restores hosts as initial participants in open playlists. Other players rejoin to
  populate membership because the old room counter did not store user IDs.
  Use `python -m app.manage_progression spotlight ROOM_ID START END` in the server environment
  to expose an existing single-ruleset playlist as a spotlight with a UTC schedule.
- Create teams through `POST /api/v2/teams`. Join or leave open teams through PUT or DELETE on
  `/api/v2/teams/{id}/membership`. Profile and team lookups include local membership.

### Public-server operations

- Set `SERVER_MODE=production` to award PP only when the server can calculate it. The API validates score
  fields and rulesets and consumes score tokens transactionally. It does not replay inputs or detect
  automation. `RATE_LIMIT_REQUESTS` and `RATE_LIMIT_WINDOW_SECONDS` control per-IP limits through Redis.
  Authentication and registration have separate `AUTH_RATE_LIMIT_REQUESTS` and `AUTH_RATE_LIMIT_WINDOW_SECONDS`.
  Terminate public TLS at a trusted proxy and configure its direct address under `FORWARDED_ALLOW_IPS`.
- Grant moderator access with `docker compose exec app python -m app.manage_moderators USER_ID grant`.
  Open `/admin` and use the moderator's access token to view reports and apply actions.
  Restrictions block REST authentication and new Go hub connections. Go hubs recheck connected
  users once a minute. A ban is a permanent restriction until an operator or moderator lifts it.
- Email verification is opt-in through `EMAIL_VERIFICATION_REQUIRED=true`. Configure a STARTTLS relay
  with `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM` and optional `SMTP_USERNAME` and `SMTP_PASSWORD`. Set
  `WEBSITE_URL` to the public site for the verification form. Existing unverified accounts can request
  a code through `POST /api/v2/email/resend` with the `email` form field.
- Use `/ready` to probe PostgreSQL and Redis and `/metrics` for per-process HTTP counts and total
  durations. Hub health is available at each hub's `/health` endpoint.
- Run `python scripts/backup_postgres.py PATH.dump` to create and check a logical PostgreSQL archive.
  Back up object storage, the local data directory, and secrets separately. Restore into a separate
  database to verify the backup before relying on it.
- Run `python scripts/load_smoke.py --workers 16 --requests 180` against a local test deployment.
  The smoke test exercises HTTP read endpoints. It does not simulate a multiplayer match.

### Missing or incomplete

- Beatmap submission from the editor, nomination and modding workflow.
- Forums, chat message reporting, browser discussion posting, and team management UI.
- The unmodified-client patch and an nginx + certbot deployment (see above) are untested.
- Real-client testing is manual: expect rough edges when two clients play ranked play.

## Where replays and beatmaps are stored

Replays (`replays/<score id>.osr`) and beatmap files (`beatmaps/osz/<set>.osz`, `beatmaps/osu/<id>.osu`) are kept in
object storage (`app/services/storage.py`), with backends tried in this order:

1. **S3**, when `S3_BUCKET` is set (AWS, or any S3-compatible service via `S3_ENDPOINT_URL`);
2. **SeaweedFS**, when `SEAWEEDFS_ENDPOINT_URL` is set (a container in `docker-compose.yml`);
3. **the local disk** (`REPLAYS_PATH`, `BEATMAPS_PATH`), always the last resort.

A write goes to the first backend that accepts it, a read asks them in turn, and a backend that just failed is
skipped for 30 seconds. A file written to the fallback is **not** copied back to S3 when S3 returns. Move what is on
the local disk into object storage (safe to repeat, never deletes anything):

```bash
docker compose exec app python -m app.storage_migrate --dry-run
docker compose exec app python -m app.storage_migrate
```

## Running without Docker

```bash
uv sync                                   # or: python -m venv .venv && pip install -e ".[dev]"
alembic upgrade head
SSL=true python -m app.main               # reads .env; SSL=false for plain HTTP

cd multiplayer && go run ./cmd/multiplayer      # also ./cmd/spectator, ./cmd/metadata; see multiplayer/README.md
python -m app.seeders matchmaking               # matchmaking pools
```

`app/main.py` takes the certificate paths from `SSL_KEYFILE` / `SSL_CERTFILE` (default `certs/localhost*.pem`).
`scripts/dev.ps1` automates this on Windows.

## Tests

```bash
uv run pytest                     # Python (SQLite, no services needed)
cd multiplayer && go test ./...   # Go (no external services needed)
```

After upgrading an existing database (the migration sorts old scores into boards by their mods), recompute the
statistics per board and rebuild the Redis index once:

```bash
docker compose exec app python -m app.services.score_worker rebuild
```

## Layout

```
app/api/v2/        REST endpoints compatible with the client
app/api/hubs/      SignalR hubs (used only when the Go services are not external)
app/api/internal/  internal API used by the Go services (rooms, matchmaking, scores, spectator, metadata)
app/models/        SQLAlchemy models        alembic/   migrations
app/services/      beatmaps, scores, ranks, leaderboard, chat, hub state
app/seeders/       matchmaking pool seeders
multiplayer/       Go services (multiplayer, spectator, metadata)     cloudflared/  tunnel ingress
docs/              local testing guide
```
