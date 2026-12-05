# Marriage Calculator

A points calculator for the Nepali card game **Marriage**. Players record each hand, the app scores it, keeps a running scoreboard, and works out who pays whom at the end.

- **Frontend:** a single `index.html` (HTML + CSS + vanilla JS, no build step), hosted on GitHub Pages.
- **Backend:** a Flask JSON API in `backend/`, hosted on Railway, backed by PostgreSQL in production or SQLite locally.

---

## Contents

1. [Project structure](#project-structure)
2. [Running locally](#running-locally)
3. [Configuration](#configuration)
4. [Backend architecture](#backend-architecture)
   - [Layers](#layers)
   - [Request lifecycle](#request-lifecycle)
   - [Modules](#modules)
   - [Database layer](#database-layer)
   - [Data model](#data-model)
   - [Authentication](#authentication)
   - [Permissions](#permissions)
   - [Rate limiting](#rate-limiting)
   - [Scoring](#scoring)
   - [Editing hands](#editing-hands)
   - [Weak connections and retries](#weak-connections-and-retries)
5. [API reference](#api-reference)
6. [Frontend overview](#frontend-overview)
7. [Tests](#tests)
8. [Deployment](#deployment)
9. [Conventions for changes](#conventions-for-changes)

---

## Project structure

```
MarriageCalculator/
├── index.html              # The whole frontend (served by GitHub Pages, or by Flask at "/")
└── backend/
    ├── app.py              # Flask app factory, startup checks, CORS, serves index.html
    ├── routes.py           # HTTP layer: auth tokens, permissions, rate limits, validation
    ├── game_model.py       # Games, players, sharing/membership, scoreboard
    ├── hand_model.py       # Scoring formula, creating/editing/deleting hands
    ├── user_model.py       # Registration, login, PIN changes
    ├── database.py         # Connections, transactions, pooling, schema + migrations
    ├── tests.py            # unittest suite (models, routes, frontend integrity)
    ├── requirements.txt
    └── README.md
```

---

## Running locally

Requires **Python 3.11+**. PostgreSQL is optional — without it the backend uses SQLite automatically.

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export FLASK_DEBUG=1               # Windows PowerShell: $env:FLASK_DEBUG = "1"
python app.py
```

Then open **http://localhost:5000**. The schema is created (and migrated) automatically on startup.

When the page is served from `localhost` or `127.0.0.1`, the frontend talks to `http://localhost:5000/api`; anywhere else it talks to production. If you serve `index.html` from a different local port (e.g. VS Code Live Server on `:5500`), add that origin to `CORS_ORIGINS`.

> `FLASK_DEBUG=1` is for local use only. It enables the Werkzeug debugger and allows running without `SECRET_KEY`.

---

## Configuration

All configuration is through environment variables.

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | *(required)* | Signs login tokens. The server refuses to start without it unless `FLASK_DEBUG=1`. Changing it logs everyone out. |
| `FLASK_DEBUG` | off | `1` for local development only (debugger + dev secret). Never in production. |
| `PORT` | `5000` | Port for `python app.py`. |
| `CORS_ORIGINS` | `http://localhost:5000,https://ahtsisab.github.io` | Comma-separated origins allowed to call the API. |
| `DB_BACKEND` | auto | `postgres` or `sqlite`. If unset, tries Postgres on `DB_HOST` and falls back to SQLite. |
| `DB_HOST` / `DB_PORT` / `DB_NAME` / `DB_USER` / `DB_PASSWORD` | `localhost` / `5432` / `marriage_calculator` / `postgres` / *(empty)* | Postgres connection. |
| `DB_POOL_MAX` | `10` | Max pooled Postgres connections per process. |
| `SQLITE_PATH` | `backend/marriage_calculator.db` | SQLite file location. |
| `ADMIN_USERNAME` | *(unset)* | The user with this name sees the Admin Panel menu item. |
| `ADMIN_PASSWORD` | *(unset)* | Password for the `/api/admin/*` endpoints. Admin endpoints return 503 if unset. |

---

## Backend architecture

### Layers

The backend is three thin layers. Each layer only calls the one below it.

```mermaid
flowchart TD
    FE["index.html<br/>(browser)"] -->|"JSON over HTTPS<br/>Authorization: Bearer token"| R

    subgraph Flask app
        A["app.py<br/>app factory · startup checks · CORS"]
        R["routes.py<br/>HTTP layer"]
        subgraph Models["Model layer (no Flask imports)"]
            GM["game_model.py"]
            HM["hand_model.py"]
            UM["user_model.py"]
        end
        D["database.py<br/>db() transactions · pool · schema"]
    end

    A --> R
    R --> GM & HM & UM
    GM & HM & UM --> D
    D --> PG[("PostgreSQL<br/>(production)")]
    D --> SL[("SQLite<br/>(local / tests)")]
```

| Layer | Responsibility | Must not |
|---|---|---|
| **`routes.py`** | Parse requests, authenticate, check permissions, rate-limit, validate input shape, map `ValueError` → HTTP 400, build JSON responses. | Contain SQL. |
| **Models** | Business rules (player limits, unique names, scoring), all SQL. Raise `ValueError` with a user-facing message when a rule is broken. | Import Flask or know about HTTP. |
| **`database.py`** | Connections, transactions, pooling, backend differences (Postgres vs SQLite), schema and migrations. | Contain business rules. |

### Request lifecycle

A typical write — adding a hand — flows like this:

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant R as routes.py
    participant G as game_model
    participant H as hand_model
    participant D as database.db()

    B->>R: POST /api/games/42/hands  {entries, better_game}
    R->>R: _require_auth() — verify HMAC token
    R->>G: get_game(42, viewer_id=uid)
    G->>D: one query: game + viewer's membership, then players
    G-->>R: game dict (with _membership)
    R->>R: _require_editor(game) — owner or admin? (no extra query)
    R->>R: game active? _validate_entries(): shape, players belong to game, no duplicates
    R->>H: finalize_hand(42, entries, **_scoring_settings(game))
    H->>H: compute_points() — pure function, raises ValueError on bad hands
    H->>D: with db(): next hand_number, INSERT hand, INSERT entries
    D-->>H: commit (or rollback on any exception)
    H-->>R: saved hand with entries
    R-->>B: 201 JSON
```

Errors surface as `{"error": "message"}` with status 400 (bad input / broken rule), 401 (not logged in), 403 (no permission), 404 (not found) or 429 (rate-limited).

### Modules

#### `app.py`
- `create_app()` — refuses to start if `SECRET_KEY` is missing (unless `FLASK_DEBUG=1`), configures CORS from `CORS_ORIGINS`, runs `init_db()`, registers the API blueprint.
- Serves **only** `index.html` at `/`. The repo root is deliberately *not* a static folder — that would expose `backend/*.py`, the SQLite file and `.git`.
- `python app.py` runs the dev server; the debugger is on only when `FLASK_DEBUG=1`.

#### `routes.py`
All endpoints live on one blueprint under `/api`. Key helpers:

| Helper | Purpose |
|---|---|
| `_make_token` / `_verify_token` / `_current_user` / `_uid` | Stateless signed tokens (see [Authentication](#authentication)). The decoded user is cached on `flask.g` per request. |
| `_load_game(id)` | `get_game(id, viewer_id=current user)` — loads the game **and** the caller's membership in one query. |
| `_check_access` / `_require_editor` / `_require_owner` | Permission gates; return an error response or `None` (used as `if (e := _require_editor(game)): return e`). |
| `_public(game)` | Prepares a game for a response: adds `is_owner` and `can_edit` for the caller, strips internal keys. |
| `_validate_entries(entries, game)` | Shape/type checks for hand entries, and that each entry is a distinct player of this game. |
| `_scoring_settings(game)` | The per-game scoring parameters passed to `hand_model`. |
| `_FailureLimiter`, `_client_ip` | Rate limiting (see [Rate limiting](#rate-limiting)). |
| `_require_admin` | Password check for `/api/admin/*`. |

#### `game_model.py`
- **Games:** `create_game`, `get_game`, `list_games`, `update_game_settings`, `set_game_active` (`end_game` / `resume_game`), `delete_game`.
- **Scoreboard:** `get_scoreboard` — one joined query over hands → entries → players, grouped into hands with per-player running totals.
- **Sharing & membership:** `get_or_create_join_code`, `join_game_by_code`, `leave_game`, `get_game_members`, `set_member_admin`.
- **Permission checks:** `user_can_access`, `user_can_edit` — reuse the membership cached by `get_game(viewer_id=…)`, falling back to one query.
- **Players:** `add_player`, `rename_player`, `set_player_active`, `delete_player`, `get_player_game_id`, `player_suggestions` (the user's 10 most-used names).
- Enforces `MIN_PLAYERS = 2` / `MAX_PLAYERS = 6` active players and case-insensitive unique names per game.

#### `hand_model.py`
- `compute_points(...)` — the scoring formula. Pure: no database, no side effects on its input. See [Scoring](#scoring).
- `finalize_hand` — score and insert a new hand (next `hand_number`). Accepts an optional `client_id`; saving the same one twice returns the existing hand instead of a duplicate. See [Weak connections and retries](#weak-connections-and-retries).
- `replace_hand` — score and replace an existing hand's entries in one transaction. See [Editing hands](#editing-hands).
- `get_hand`, `is_last_hand`, `delete_hand`.

#### `user_model.py`
- `register`, `login`, `change_pin`. A user is a unique (case-insensitive) name plus a 4-digit PIN stored as a SHA-256 hash. The PIN space is tiny, so protection against guessing comes from the login rate limiter, not the hash.

#### `database.py`
See [Database layer](#database-layer).

### Database layer

**Backend selection.** At import time, `DB_BACKEND` is resolved: forced by the env var, otherwise Postgres if reachable on `DB_HOST`, otherwise SQLite. Everything else is written once and works on both:

- SQL uses `%s` placeholders; the SQLite wrapper rewrites them to `?`.
- Rows are always dicts (`RealDictCursor` on Postgres, `sqlite3.Row` → `dict` on SQLite).
- `bool_val(v)` converts booleans for the active backend (SQLite has no `BOOLEAN`).
- `insert_returning(cur, sql_pg, sql_sqlite, params)` returns the inserted row on both (`RETURNING` on Postgres; `lastrowid` + `SELECT` on SQLite).

**Transactions — always use `db()`.** Every model function does its work inside one block:

```python
from database import db

def rename_player(player_id, name):
    with db() as cur:
        cur.execute("SELECT ...", (...))
        if not cur.fetchone():
            raise ValueError("Player not found.")   # → rollback, then HTTP 400
        cur.execute("UPDATE players SET name = %s WHERE id = %s", (name, player_id))
    # leaving the block commits
```

`db()` commits when the block completes, rolls back if anything raises, and always releases the connection. On Postgres connections come from a `ThreadedConnectionPool` (size `DB_POOL_MAX`); a connection that broke mid-request is discarded rather than returned to the pool. SQLite opens a fresh connection per block (cheap) with foreign keys enabled.

`get_connection()` returns a raw, unpooled connection and is used only by schema setup and tests.

**Schema and migrations.** `init_db()` runs on startup:
1. On Postgres, creates the database if it doesn't exist.
2. Runs the `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS` statements for the active backend.
3. Runs every statement in `_MIGRATIONS_PG` / `_MIGRATIONS_SQLITE`, ignoring ones that fail (e.g. a column that already exists). Migrations must therefore be idempotent.

**Adding a column:** add it to *both* `CREATE TABLE` definitions (for new databases) *and* both migration lists (for existing ones). SQLite's `ALTER TABLE` does not support `IF NOT EXISTS` — a test enforces this.

### Data model

```mermaid
erDiagram
    users ||--o{ games : owns
    users ||--o{ game_members : joins
    games ||--o{ game_members : "shared with"
    games ||--o{ players : has
    games ||--o{ hands : has
    hands ||--o{ hand_entries : contains
    players ||--o{ hand_entries : "scored in"

    users {
        int id PK
        text name UK "case-insensitive in practice"
        text pin_hash "SHA-256 of 4-digit PIN"
        timestamp created_at
    }
    games {
        int id PK
        int user_id FK "owner / creator"
        text name
        text join_code UK "5 chars, for sharing"
        bool is_active "false once ended"
        numeric stake_per_point
        text currency
        bool allow_better_game
        int penalty_seen "Seen points, default 3"
        int penalty_unseen "Unseen points, default 10"
        int penalty_punish "Penalty, default 15"
        int duplee_bonus "0 = off"
    }
    game_members {
        int game_id PK,FK
        int user_id PK,FK
        bool is_admin "can add/edit hands, end/resume"
        timestamp joined_at
    }
    players {
        int id PK
        int game_id FK
        text name "unique per game, case-insensitive"
        int position "display order"
        bool is_active "only active players play hands"
    }
    hands {
        int id PK
        int game_id FK
        int hand_number "unique per game"
        bool better_game "all points doubled"
        timestamp played_at
        text client_id "set by the phone; unique per game"
    }
    hand_entries {
        int id PK
        int hand_id FK
        int player_id FK
        text status "seen | unseen | duplee"
        int maal "as entered; excludes duplee bonus"
        int points "computed at save time"
        bool is_winner
        bool is_punished "penalized this hand"
    }
```

Notes:
- **Players are not users.** A player is a name in one game; the users who can see a game are its owner plus `game_members`.
- **Points are stored, not recomputed.** Changing a game's settings later does not rescore past hands.
- **Deletes cascade** from games to players, hands, entries and memberships.
- The per-game columns are named `penalty_seen` / `penalty_unseen` / `penalty_punish` for historical reasons; the UI calls them **Seen points**, **Unseen points** and **Penalty**.

### Authentication

Login is stateless — there is no session table.

1. `POST /api/auth/login` (or `/register`) checks the name and PIN and returns a token.
2. Token format: `base64url(JSON {uid, name, exp}) + "." + hex(HMAC-SHA256(SECRET_KEY, payload))`, valid for 30 days.
3. The frontend stores it in `localStorage` and sends `Authorization: Bearer <token>` on every request. No cookies, so it works on Safari iOS and across origins.
4. `_verify_token` checks the signature with a constant-time comparison and rejects expired tokens. Logout is client-side (the token is discarded).

**Admin panel.** A separate, coarse mechanism: the user whose name matches `ADMIN_USERNAME` sees the menu item, and the `/api/admin/*` endpoints require `Authorization: Bearer <ADMIN_PASSWORD>`. Admin views are read-only.

### Permissions

Every game has three kinds of viewer:

| Action | Owner (creator) | Admin member | Member | Other users |
|---|:-:|:-:|:-:|:-:|
| View game, scoreboard, members | ✓ | ✓ | ✓ | ✗ |
| Add / edit / delete the last hand | ✓ | ✓ | ✗ | ✗ |
| Add, rename, (de)activate, delete players | ✓ | ✓ | ✗ | ✗ |
| End / resume the game | ✓ | ✓ | ✗ | ✗ |
| Change game settings | ✓ | ✗ | ✗ | ✗ |
| Grant / revoke admin | ✓ | ✗ | ✗ | ✗ |
| Delete the game | ✓ | ✗ | ✗ | ✗ |
| Leave the game | — | ✓ | ✓ | — |

- Anyone with the join code becomes a **member**; the owner promotes members to **admin** from the Share dialog.
- `GET /api/games/:id` returns `is_owner` and `can_edit` for the caller; the frontend uses them only to show or hide controls. **The server is the authority** — every write route re-checks with `_require_editor` or `_require_owner`.
- Ended games reject new hands and hand edits until resumed.

### Rate limiting

`_FailureLimiter` is an in-process sliding window that counts **failed** attempts only:

| Limit | Key | Threshold |
|---|---|---|
| Login | account name | 10 failures / 15 min |
| Login | client IP | 30 failures / 15 min |
| Admin endpoints | client IP | 10 wrong passwords / 5 min |

A successful login clears that name's counter. The client IP is the last `X-Forwarded-For` entry (added by Railway's proxy). Counters live in memory, so they reset on restart and are per worker process.

### Scoring

`hand_model.compute_points` implements the scoring. For a hand with `n` active players:

1. **Penalized** players are treated as **Unseen** for the hand.
2. **Unseen** players' maal is set to 0.
3. `total_maal` = sum of everyone's maal, **plus** the game's duplee bonus if the winner went Duplee.
4. Each **non-winner** scores
   `points = −(total_maal + status_points + penalty − maal × n)`
   where `status_points` is the game's Seen points (default 3), Unseen points (default 10) or 0 for Duplee, and `penalty` is the game's Penalty (default 15) if they were penalized, else 0.
5. The **winner** scores `−(sum of non-winner points)`, so every hand sums to zero.
6. In a **Better Game** hand, all points are doubled.

Rules enforced: 2–6 players; exactly one winner; the winner can't be Unseen or penalized. The winner defaults to **Seen** when selected and can be switched to **Duplee**; several players (including the winner) can be Duplee in the same hand.

**Worked example** (defaults: Seen 3, Unseen 10, Penalty 15). A wins Seen with 10 maal, B is Seen with 5, C is Unseen:

| Scenario | A (winner) | B | C |
|---|--:|--:|--:|
| Basic — total maal 15 | **+28** | −3 | −25 |
| B penalized — B becomes Unseen, total maal 10 | **+55** | −35 | −20 |
| A went Duplee, bonus 5 — total maal 20 | **+38** | −8 | −30 |

The frontend has a copy of this formula (`_computePointsLocally` in `index.html`) used only to show results instantly; the server's result replaces it once saved. **If you change the formula, change both.**

### Editing hands

Only the **last** hand of an **active** game can be edited or deleted.

- `PUT /api/hands/:id` calls `replace_hand`, which updates the hand and replaces all its entries in **one transaction** — an invalid edit changes nothing, and the hand keeps its number.
- The stored `maal` is what the user entered; the duplee bonus is applied only while scoring. Re-saving a hand unchanged therefore produces identical points.
- Hands saved before this rule existed may have the bonus included in the stored maal for a Duplee winner; editing such a hand would apply the bonus again.

### Weak connections and retries

Card games often happen where the signal is poor, so saving a hand never depends on the connection being up at that moment.

**On the phone (`index.html`, "Outbox" section):**
- Finalizing a hand scores it on the phone and adds it to an **outbox** stored in `localStorage` (`mc-outbox`), tagged with the user and game. It survives weak signal, reloads and the phone killing the tab.
- The scoreboard is always drawn as *server data + this device's pending hands*: `_setBoard()` keeps the server copy in `currentGame._serverBoard` and builds `currentGame._lastBoard` from it plus the outbox. Pending hands show ⏳, and a status line above the scoreboard says how many are waiting.
- `_flushOutbox()` sends queued hands **one at a time, oldest first**. It runs after each new hand, when a game opens, after signing in, when the phone comes back online, when the app returns to the foreground, and on a timer.
- **Network failures, 5xx, 408 and 429** keep the hand and retry with backoff (2 s, doubling to a 1-minute cap). **401** keeps it and asks the user to sign in. **Any other 4xx** (e.g. the game was ended, or the hand is invalid) drops it and shows a message — the only way a queued hand is discarded.
- **Roster changes** — switching a player on/off and renaming — use the same outbox (`player-active`, `player-rename` ops), so they keep their order relative to hands. They're applied on screen immediately and re-applied over freshly loaded players (`_applyPendingPlayerChanges`). A newer change to the same player replaces an older one that hasn't been sent yet. If the server rejects one (e.g. the name is taken), the player is put back as they were. Both requests set an explicit value, so resending is harmless.
- **Adding and deleting players still need a connection**: a new player has no id until the server creates it, and hands can't reference it before then. Offline, these show "needs a connection" instead of failing obscurely.
- End Game is blocked while the current game has changes waiting, since the server would refuse hands afterwards.
- Starting the app with no connection no longer logs you out: the token is only discarded on a 401, and the session check retries when the phone is back online.

**On the server:**
- New hands carry a `client_id` (a UUID made on the phone). `hands` has a unique index on `(game_id, client_id)`. If a hand with that `client_id` already exists, `POST /games/:id/hands` returns it with **200** instead of creating a duplicate — even if the game has ended since, because the first attempt got in before it did.
- Two copies racing each other are handled too: the loser of the unique index looks up and returns the winner's hand.
- The scoreboard includes each hand's `client_id`, so if a save succeeded but the reply was lost, the phone sees its hand on the server and removes it from the outbox without resending.
- Edits (`PUT /hands/:id`) replace the whole hand, so sending one twice is harmless.

---

## API reference

All endpoints are under `/api`, take and return JSON, and (except register/login) require `Authorization: Bearer <token>`.

**Auth**

| Method | Path | Who | Description |
|---|---|---|---|
| POST | `/auth/register` | anyone | `{name, pin}` → `{id, name, token, is_admin}` |
| POST | `/auth/login` | anyone | `{name, pin}` → same as register. Rate-limited. |
| POST | `/auth/logout` | anyone | No-op (stateless); the client drops the token. |
| GET | `/auth/me` | user | Current user from the token. |
| POST | `/auth/change-pin` | user | `{current_pin, new_pin}` |

**Games**

| Method | Path | Who | Description |
|---|---|---|---|
| GET | `/games` | user | Games the user owns or has joined, newest first. |
| POST | `/games` | user | Create: `{name, players[], stake_per_point, currency, allow_better_game, penalty_seen, penalty_unseen, penalty_punish, duplee_bonus}` |
| GET | `/games/:id` | member | Game + players + caller's `is_owner` / `can_edit`. |
| DELETE | `/games/:id` | owner | Delete the game and everything in it. |
| GET | `/games/:id/scoreboard` | member | `{hands[], totals{player_id: points}, players[], game}` |
| PATCH | `/games/:id/settings` | owner | `{currency, stake_per_point, allow_better_game, duplee_bonus}` (points/penalty are fixed at creation) |
| POST | `/games/:id/end` | editor | End the game. |
| POST | `/games/:id/resume` | editor | Resume an ended game. |

**Sharing**

| Method | Path | Who | Description |
|---|---|---|---|
| POST | `/games/:id/share` | member | `{join_code, members[]}` (creates the code if needed) |
| POST | `/games/join` | user | `{code}` → the joined game |
| DELETE | `/games/:id/leave` | member | Leave a game you don't own. |
| GET | `/games/:id/members` | member | Joined users with `is_admin`. |
| PUT | `/games/:id/members/:user_id/admin` | owner | `{is_admin}` |

**Players**

| Method | Path | Who | Description |
|---|---|---|---|
| GET | `/players/suggestions` | user | The user's 10 most-used player names. |
| POST | `/games/:id/players` | editor | `{name}` |
| PATCH | `/players/:id` | editor | `{is_active}` |
| PUT | `/players/:id/name` | editor | `{name}` |
| DELETE | `/players/:id` | editor | Only players who have never played a hand. |

**Hands**

| Method | Path | Who | Description |
|---|---|---|---|
| POST | `/games/:id/hands` | editor | `{better_game, client_id?, entries: [{player_id, status, maal, is_winner, is_punished}]}` → 201, or 200 with the existing hand if `client_id` was already saved |
| GET | `/hands/:id` | member | One hand with entries. |
| PUT | `/hands/:id` | editor | Replace the last hand atomically (same body as POST). |
| DELETE | `/hands/:id` | editor | Delete the last hand. |

**Admin** (`Authorization: Bearer <ADMIN_PASSWORD>`)

| Method | Path | Description |
|---|---|---|
| GET | `/admin/overview` | All users with their games and counts. |
| GET | `/admin/game/:id` | Any game (read-only). |
| GET | `/admin/game/:id/scoreboard` | Any game's scoreboard. |

---

## Frontend overview

`index.html` is a single-page app with no framework or build step.

- **Screens** are `<div class="screen">` sections toggled by `showScreen(id)`: auth, home (game list), new game, game, add/edit hand, admin.
- **State** lives in a few globals: `currentUser`, `currentGame` (including `_lastBoard`, the latest scoreboard) and `handEntries` (the hand being entered).
- **API calls** go through `apiFetch(path, opts)`, which adds the token and throws on non-2xx responses.
- **Permissions UI:** `applyGamePermissions()` is the single place that shows or hides game controls from `is_owner`, `can_edit` and `is_active`.
- **Saving hands:** new and edited hands go into an outbox on the device and appear instantly (scored by `_computePointsLocally`), then sync in the background with retries. See [Weak connections and retries](#weak-connections-and-retries).
- **Invite links:** the Share dialog's button opens the phone's native share menu (`navigator.share`), or copies the invite where that isn't available. The link is the page's own URL plus `?join=CODE`; on load the code is stashed in `sessionStorage` and removed from the address bar, and once the user is signed in (`_consumePendingJoin`) they join and land in the game.
- **Security rule:** never interpolate user-provided text (game or player names) into inline `onclick="…"` handlers — pass ids and look the name up in JS. `esc()` is for HTML text and attributes only.

---

## Tests

```bash
cd backend
pip install -r requirements.txt
pip install mini-racer coverage   # optional: frontend logic tests + coverage report
python tests.py                   # or: python -m unittest tests

# coverage (from the repo root)
python -m coverage run --branch --source=backend --omit=backend/tests.py -m unittest backend.tests
python -m coverage report -m
```

The suite uses a fresh temporary SQLite database. Backend coverage is about 91%; most of the rest is Postgres-only code (the connection pool, database creation) that needs a real Postgres to exercise.

| Class | Covers |
|---|---|
| `TestDatabase` | Schema creation, migration rules, `db()` rollback. |
| `TestScoring` | `compute_points`: statuses, Better Game, the **penalty**, the README's worked examples, player-count limits. |
| `TestGameModel`, `TestModelEdgeCases` | Player limits and names, end/resume, duplicate-save race, permission fallbacks. |
| `TestRoutes`, `TestRoutesCoverage` | Every endpoint: tampered/expired tokens, strangers and members denied, owner/admin/member rights, players, settings, PIN change, game list/delete/leave/join, input validation, atomic hand edits, retried saves (`client_id`), rate limiting, admin panel, startup checks. |
| `TestFrontend` | `index.html` structure: JS syntax, required DOM ids, no duplicate ids, inline handlers defined. |
| `TestFrontendLogic` | The page's own JavaScript run in V8 with small fakes for the browser: **phone scoring matches the server** (66 cases incl. randomized) and so does the live points preview; settlement transfers balance; the offline outbox (retries, rejections, expired login, lost replies, reloads, roster changes) and its status bar; hand-entry rules (winner, status, penalty); which controls owners, admins, members and the site admin see; New Game rows, suggestions, missing-field hints and remembered settings; Enter-key handling; invite links; signing back in on load; live refresh; the shared result text and the share/copy fallback. |

Skipped automatically when their dependency is missing: route tests without Flask, `TestFrontendLogic` without `mini-racer`, the JS syntax test without `node` or `mini-racer`.

---

## Deployment

- **Backend → Railway.** Set at least `SECRET_KEY`, the `DB_*` variables (or Railway's Postgres equivalents mapped to them), and `CORS_ORIGINS` including the GitHub Pages origin. Leave `FLASK_DEBUG` unset. Migrations run automatically on boot.
- **Frontend → GitHub Pages.** `index.html` is served as-is. The production API URL is the `PROD_API` constant near the top of its `<script>`.

---

## Conventions for changes

- **SQL only in model files**, always inside `with db() as cur:`. Raise `ValueError("message for the user")` to reject an operation.
- **New write endpoint?** Load the game with `_load_game`, gate it with `_require_editor` or `_require_owner`, and add a test for each role.
- **New column?** Update both `CREATE TABLE` statements and both migration lists in `database.py`.
- **Scoring change?** Update `compute_points` *and* `_computePointsLocally`, and add a test.
- **Booleans:** pass them through `bool_val()` when writing; cast with `bool()` when reading.
