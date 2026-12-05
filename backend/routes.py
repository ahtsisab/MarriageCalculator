"""
REST API routes for Marriage Calculator.
Token-based auth: server issues a signed token on login; client sends it
as "Authorization: Bearer <token>" — no cookies, works on Safari iOS.
"""

import hmac, hashlib, base64, json, time, os, re, threading
from flask import Blueprint, request, jsonify, g
from game_model import (create_game, list_games, get_game, get_scoreboard,
                         add_player, set_player_active, delete_game, end_game, resume_game,
                         get_or_create_join_code, join_game_by_code, leave_game,
                         get_game_members, user_can_access, user_can_edit, set_member_admin,
                         rename_player, delete_player, update_game_settings,
                         get_player_game_id, player_suggestions)
from hand_model import (finalize_hand, replace_hand, get_hand, is_last_hand, delete_hand,
                        hand_id_by_client_id)
from user_model import register, login, change_pin
from database import db

api = Blueprint("api", __name__, url_prefix="/api")

TOKEN_TTL = 60 * 60 * 24 * 30  # 30 days


# ── Token helpers ──────────────────────────────────────────────────────────────

def _secret() -> bytes:
    # app.create_app() refuses to start without SECRET_KEY outside debug mode,
    # so this fallback is only ever used for local development.
    return (os.environ.get("SECRET_KEY") or "dev-secret-change-in-production").encode()


# ── Rate limiting ──────────────────────────────────────────────────────────────

class _FailureLimiter:
    """
    In-process sliding-window counter of *failed* attempts per key.
    Successful requests are never counted. Note: with several worker
    processes each keeps its own counts, so the effective limit is higher.
    """
    def __init__(self, max_failures: int, window_secs: int):
        self.max, self.window = max_failures, window_secs
        self._hits: dict = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        return [t for t in self._hits.get(key, []) if now - t < self.window]

    def blocked(self, key) -> bool:
        now = time.time()
        with self._lock:
            recent = self._recent(key, now)
            if recent: self._hits[key] = recent
            else:      self._hits.pop(key, None)
            return len(recent) >= self.max

    def fail(self, key) -> None:
        now = time.time()
        with self._lock:
            self._hits[key] = self._recent(key, now) + [now]

    def reset(self, key) -> None:
        with self._lock:
            self._hits.pop(key, None)


def _client_ip() -> str:
    # Behind Railway's proxy remote_addr is the proxy; the proxy appends the
    # real client address as the last X-Forwarded-For entry.
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[-1].strip() if fwd else (request.remote_addr or "unknown")


# A 4-digit PIN has only 10,000 values, so failed logins must be throttled.
_login_by_name = _FailureLimiter(max_failures=10, window_secs=15 * 60)
_login_by_ip   = _FailureLimiter(max_failures=30, window_secs=15 * 60)
_admin_by_ip   = _FailureLimiter(max_failures=10, window_secs=5 * 60)


def _is_admin(user_name: str) -> bool:
    admin = os.environ.get("ADMIN_USERNAME", "")
    return bool(admin) and admin.lower() == user_name.lower()


def _make_token(user_id: int, user_name: str) -> str:
    payload = json.dumps({"uid": user_id, "name": user_name, "exp": int(time.time()) + TOKEN_TTL})
    b64 = base64.urlsafe_b64encode(payload.encode()).decode()
    sig = hmac.new(_secret(), b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_token(token: str) -> dict | None:
    try:
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(_secret(), b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(b64).decode())
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _current_user() -> dict | None:
    """Parse and cache the token for the duration of the request."""
    if "user" not in g:
        auth = request.headers.get("Authorization", "")
        g.user = _verify_token(auth[7:]) if auth.startswith("Bearer ") else None
    return g.user


def _uid() -> int | None:
    u = _current_user()
    return u["uid"] if u else None


# ── Response / auth helpers ────────────────────────────────────────────────────

def _err(msg: str, status: int = 400):
    return jsonify({"error": msg}), status

def _require_auth():
    if not _uid():
        return _err("Not logged in.", 401)

def _check_access(game):
    if game.get("user_id") and not user_can_access(game, _uid()):
        return _err("Access denied.", 403)

def _require_owner(game):
    if game.get("user_id") and game["user_id"] != _uid():
        return _err("Only the owner can modify this game.", 403)


def _require_editor(game):
    if game.get("user_id") and not user_can_edit(game, _uid()):
        return _err("Only the owner or a game admin can do this.", 403)


def _load_game(game_id: int) -> dict | None:
    """Fetch a game along with the current user's membership (one query)."""
    return get_game(game_id, viewer_id=_uid())


def _public(game: dict) -> dict:
    """Game dict for a response: adds the viewer's rights, drops internal keys."""
    uid = _uid()
    game["is_owner"] = game.get("user_id") == uid
    game["can_edit"] = user_can_edit(game, uid)
    game.pop("_membership", None)
    return game


def _get_player_game(player_id: int):
    """
    Look up the game a player belongs to.
    Returns (game, None) or (None, error_response).
    """
    game_id = get_player_game_id(player_id)
    if game_id is None:
        return None, _err("Player not found.", 404)
    game = _load_game(game_id)
    if not game:
        return None, _err("Game not found.", 404)
    return game, None


# ── Auth ───────────────────────────────────────────────────────────────────────

@api.post("/auth/register")
def route_register():
    data = request.get_json(force=True)
    try:
        user = register(data.get("name", ""), data.get("pin", ""))
    except ValueError as e:
        return _err(str(e))
    token = _make_token(user["id"], user["name"])
    return jsonify({"id": user["id"], "name": user["name"], "token": token, "is_admin": _is_admin(user["name"])}), 201


@api.post("/auth/login")
def route_login():
    data = request.get_json(force=True)
    name_key = (data.get("name") or "").strip().lower()
    ip = _client_ip()
    if _login_by_name.blocked(name_key) or _login_by_ip.blocked(ip):
        return _err("Too many failed attempts. Try again in 15 minutes.", 429)
    try:
        user = login(data.get("name", ""), data.get("pin", ""))
    except ValueError as e:
        _login_by_name.fail(name_key)
        _login_by_ip.fail(ip)
        return _err(str(e))
    _login_by_name.reset(name_key)
    token = _make_token(user["id"], user["name"])
    return jsonify({"id": user["id"], "name": user["name"], "token": token, "is_admin": _is_admin(user["name"])})


@api.post("/auth/logout")
def route_logout():
    return jsonify({"ok": True})  # stateless — client discards token


@api.post("/auth/change-pin")
def route_change_pin():
    if (e := _require_auth()): return e
    data = request.get_json(force=True)
    try:
        change_pin(_uid(), data.get("current_pin", ""), data.get("new_pin", ""))
    except ValueError as e:
        return _err(str(e))
    return jsonify({"ok": True})


@api.get("/auth/me")
def route_me():
    u = _current_user()
    if not u:
        return _err("Not logged in.", 401)
    return jsonify({"id": u["uid"], "name": u["name"], "is_admin": _is_admin(u["name"])})


# ── Games ──────────────────────────────────────────────────────────────────────

@api.get("/games")
def route_list_games():
    if (e := _require_auth()): return e
    return jsonify(list_games(user_id=_uid()))


@api.post("/games")
def route_create_game():
    if (e := _require_auth()): return e
    data    = request.get_json(force=True)
    name    = (data.get("name") or "").strip()
    players = data.get("players", [])
    stake             = float(data.get("stake_per_point", 0.25))
    currency          = (data.get("currency") or "USD").strip()
    allow_better_game = bool(data.get("allow_better_game", False))
    penalty_seen      = int(data.get("penalty_seen", 3))
    penalty_unseen    = int(data.get("penalty_unseen", 10))
    duplee_bonus      = int(data.get("duplee_bonus", 0))
    penalty_punish    = int(data.get("penalty_punish", 15))
    if not name:
        return _err("Game name is required.")
    if not isinstance(players, list) or not all(isinstance(p, str) for p in players):
        return _err("players must be a list of strings.")
    if stake <= 0:
        return _err("stake_per_point must be greater than 0.")
    if penalty_seen < 0 or penalty_unseen < 0 or penalty_punish < 0:
        return _err("Penalties must be non-negative.")
    if duplee_bonus < 0:
        return _err("Duplee bonus must be non-negative.")
    try:
        game = create_game(name, players, user_id=_uid(), stake_per_point=stake, currency=currency,
                           allow_better_game=allow_better_game, penalty_seen=penalty_seen,
                           penalty_unseen=penalty_unseen, duplee_bonus=duplee_bonus,
                           penalty_punish=penalty_punish)
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(game), 201


@api.get("/games/<int:game_id>")
def route_get_game(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _check_access(game)): return e
    return jsonify(_public(game))


@api.delete("/games/<int:game_id>")
def route_delete_game(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if game.get("user_id") != _uid():
        return _err("Only the owner can delete this game.", 403)
    delete_game(game_id)
    return jsonify({"deleted": game_id})


@api.get("/games/<int:game_id>/scoreboard")
def route_scoreboard(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _check_access(game)): return e
    board = get_scoreboard(game_id)
    board["players"] = game["players"]
    board["game"]    = {"id": game["id"], "name": game["name"]}
    return jsonify(board)


# ── Sharing ────────────────────────────────────────────────────────────────────

@api.post("/games/<int:game_id>/share")
def route_share_game(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _check_access(game)): return e
    return jsonify({
        "join_code": get_or_create_join_code(game_id),
        "members":   get_game_members(game_id),
    })


@api.delete("/games/<int:game_id>/leave")
def route_leave_game(game_id):
    if (e := _require_auth()): return e
    uid = _uid()
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if game.get("user_id") == uid:
        return _err("You are the owner — delete the game instead.", 400)
    leave_game(game_id, uid)
    return jsonify({"left": game_id})


@api.post("/games/join")
def route_join_game():
    if (e := _require_auth()): return e
    data = request.get_json(force=True)
    code = (data.get("code") or "").strip().upper()
    if not code:
        return _err("Join code is required.")
    try:
        game = join_game_by_code(code, _uid())
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(_public(game))


@api.put("/games/<int:game_id>/members/<int:user_id>/admin")
def route_set_member_admin(game_id, user_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_owner(game)): return e
    data = request.get_json(force=True)
    if "is_admin" not in data:
        return _err("is_admin field is required.")
    try:
        set_member_admin(game_id, user_id, bool(data["is_admin"]))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"user_id": user_id, "is_admin": bool(data["is_admin"])})


@api.get("/games/<int:game_id>/members")
def route_game_members(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _check_access(game)): return e
    return jsonify(get_game_members(game_id))


@api.get("/players/suggestions")
def route_player_suggestions():
    if (e := _require_auth()): return e
    return jsonify(player_suggestions(_uid()))


# ── Players ────────────────────────────────────────────────────────────────────

@api.post("/games/<int:game_id>/players")
def route_add_player(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e
    data = request.get_json(force=True)
    name = (data.get("name") or "").strip()
    if not name: return _err("Player name is required.")
    try:
        player = add_player(game_id, name)
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(player), 201


@api.patch("/players/<int:player_id>")
def route_set_player_active(player_id):
    if (e := _require_auth()): return e
    game, err = _get_player_game(player_id)
    if err: return err
    if (e := _require_editor(game)): return e
    data = request.get_json(force=True)
    if "is_active" not in data:
        return _err("is_active field is required.")
    try:
        player = set_player_active(player_id, bool(data["is_active"]))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(player)


@api.put("/players/<int:player_id>/name")
def route_rename_player(player_id):
    if (e := _require_auth()): return e
    game, err = _get_player_game(player_id)
    if err: return err
    if (e := _require_editor(game)): return e
    name = (request.get_json(force=True).get("name") or "").strip()
    if not name: return _err("Name is required.")
    try:
        player = rename_player(player_id, name)
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(player)


@api.delete("/players/<int:player_id>")
def route_delete_player(player_id):
    if (e := _require_auth()): return e
    game, err = _get_player_game(player_id)
    if err: return err
    if (e := _require_editor(game)): return e
    try:
        delete_player(player_id)
    except ValueError as exc:
        return _err(str(exc))
    return jsonify({"deleted": player_id})


@api.patch("/games/<int:game_id>/settings")
def route_update_game_settings(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_owner(game)): return e
    data         = request.get_json(force=True)
    currency     = (data.get("currency") or "USD").strip()
    stake        = float(data.get("stake_per_point", game["stake_per_point"]))
    allow_better = bool(data.get("allow_better_game", game["allow_better_game"]))
    duplee_bonus = int(data.get("duplee_bonus", game.get("duplee_bonus", 0)))
    if stake <= 0: return _err("Stake per point must be greater than 0.")
    if duplee_bonus < 0: return _err("Duplee bonus must be non-negative.")
    update_game_settings(game_id, currency=currency, stake_per_point=stake, allow_better_game=allow_better, duplee_bonus=duplee_bonus)
    return jsonify({ **_public(game), "currency": currency, "stake_per_point": stake, "allow_better_game": allow_better, "duplee_bonus": duplee_bonus })


@api.post("/games/<int:game_id>/resume")
def route_resume_game(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e
    if game.get("is_active", True):
        return _err("Game is already active.", 400)
    resume_game(game_id)
    return jsonify({"resumed": game_id})


@api.post("/games/<int:game_id>/end")
def route_end_game(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e
    if not game.get("is_active", True):
        return _err("Game is already ended.", 400)
    end_game(game_id)
    return jsonify({"ended": game_id})


# ── Hands ──────────────────────────────────────────────────────────────────────

@api.post("/games/<int:game_id>/hands")
def route_finalize_hand(game_id):
    if (e := _require_auth()): return e
    game = _load_game(game_id)
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e

    data = request.get_json(force=True)
    client_id = data.get("client_id")
    if client_id is not None and not _valid_client_id(client_id):
        return _err("client_id must be 1-64 letters, digits, '-' or '_'.")
    # A retry of a hand that was already saved succeeds even if the game has
    # ended since — the first attempt got in before it did.
    if client_id and (existing := hand_id_by_client_id(game_id, client_id)):
        return jsonify(get_hand(existing)), 200

    if not game.get("is_active", True):
        return _err("This game has ended. No more hands can be added.", 400)
    raw_entries, err = _validate_entries(data.get("entries", []), game)
    if err: return err

    try:
        hand = finalize_hand(game_id, raw_entries, better_game=bool(data.get("better_game", False)),
                             client_id=client_id, **_scoring_settings(game))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(hand), 201


def _valid_client_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) is not None


def _scoring_settings(game: dict) -> dict:
    return {
        "penalty_seen":   game.get("penalty_seen", 3),
        "penalty_unseen": game.get("penalty_unseen", 10),
        "duplee_bonus":   game.get("duplee_bonus", 0),
        "penalty_punish": game.get("penalty_punish", 15),
    }


def _validate_entries(raw_entries, game: dict):
    """Check hand entries' shape and that each is a distinct player of this game.
    Returns (entries, None) or (None, error_response)."""
    if not isinstance(raw_entries, list):
        return None, _err("entries must be a list.")
    game_player_ids = {p["id"] for p in game["players"]}
    seen_ids = set()
    required = {"player_id", "status", "maal", "is_winner"}
    for i, e in enumerate(raw_entries):
        if not isinstance(e, dict):
            return None, _err(f"Entry {i} must be an object.")
        if missing := required - set(e.keys()):
            return None, _err(f"Entry {i} is missing fields: {missing}")
        if e["status"] not in ("seen", "unseen", "duplee"):
            return None, _err(f"Entry {i} has invalid status '{e['status']}'.")
        if not isinstance(e["maal"], int) or isinstance(e["maal"], bool) or e["maal"] < 0:
            return None, _err(f"Entry {i}: maal must be a non-negative integer.")
        if e["player_id"] not in game_player_ids:
            return None, _err(f"Entry {i}: player is not in this game.")
        if e["player_id"] in seen_ids:
            return None, _err(f"Entry {i}: player appears more than once.")
        seen_ids.add(e["player_id"])
    return raw_entries, None


@api.put("/hands/<int:hand_id>")
def route_replace_hand(hand_id):
    """Edit the last hand atomically (replaces the old DELETE-then-POST flow)."""
    if (e := _require_auth()): return e
    hand = get_hand(hand_id)
    if not hand: return _err("Hand not found.", 404)
    game = _load_game(hand["game_id"])
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e
    if not game.get("is_active", True):
        return _err("This game has ended. Hands can no longer be edited.", 400)
    if not is_last_hand(game["id"], hand_id):
        return _err("Only the last hand can be edited.", 400)

    data = request.get_json(force=True)
    raw_entries, err = _validate_entries(data.get("entries", []), game)
    if err: return err
    try:
        updated = replace_hand(hand_id, raw_entries, better_game=bool(data.get("better_game", False)),
                               **_scoring_settings(game))
    except ValueError as exc:
        return _err(str(exc))
    return jsonify(updated)


@api.get("/hands/<int:hand_id>")
def route_get_hand(hand_id):
    if (e := _require_auth()): return e
    hand = get_hand(hand_id)
    if not hand: return _err("Hand not found.", 404)
    game = _load_game(hand["game_id"])
    if not game: return _err("Game not found.", 404)
    if (e := _check_access(game)): return e
    return jsonify(hand)


@api.delete("/hands/<int:hand_id>")
def route_delete_hand(hand_id):
    if (e := _require_auth()): return e
    hand = get_hand(hand_id)
    if not hand: return _err("Hand not found.", 404)
    game = _load_game(hand["game_id"])
    if not game: return _err("Game not found.", 404)
    if (e := _require_editor(game)): return e
    if not is_last_hand(game["id"], hand_id):
        return _err("Only the last hand can be deleted.", 400)
    delete_hand(hand_id)
    return jsonify({"deleted": hand_id})


# ── Admin ──────────────────────────────────────────────────────────────────────

def _require_admin():
    ip = _client_ip()
    if _admin_by_ip.blocked(ip):
        return _err("Too many attempts. Try again later.", 429)
    admin_pw = os.environ.get("ADMIN_PASSWORD", "")
    if not admin_pw:
        return _err("Admin access not configured.", 503)
    # Use hmac.compare_digest to prevent timing attacks
    provided = request.headers.get("Authorization", "")
    expected = f"Bearer {admin_pw}"
    if not hmac.compare_digest(provided, expected):
        _admin_by_ip.fail(ip)  # only wrong passwords count toward the limit
        return _err("Unauthorized.", 401)


@api.get("/admin/game/<int:game_id>")
def route_admin_get_game(game_id):
    if (e := _require_admin()): return e
    game = get_game(game_id)
    if not game: return _err("Game not found.", 404)
    game["is_owner"] = False
    return jsonify(game)


@api.get("/admin/game/<int:game_id>/scoreboard")
def route_admin_scoreboard(game_id):
    if (e := _require_admin()): return e
    game = get_game(game_id)
    if not game: return _err("Game not found.", 404)
    board = get_scoreboard(game_id)
    board["players"] = game["players"]
    board["game"]    = {"id": game["id"], "name": game["name"]}
    return jsonify(board)


@api.get("/admin/overview")
def route_admin_overview():
    if (e := _require_admin()): return e

    with db() as cur:
        cur.execute("""
        SELECT u.id, u.name, u.created_at,
               COUNT(DISTINCT g.id) AS game_count,
               COUNT(DISTINCT h.id) AS hand_count
        FROM users u
        LEFT JOIN games g ON g.user_id = u.id
        LEFT JOIN hands h ON h.game_id = g.id
        GROUP BY u.id
        ORDER BY u.created_at DESC, u.id DESC
    """)
        users = [dict(r) for r in cur.fetchall()]

        cur.execute("""
        SELECT g.id, g.name, g.created_at, g.join_code, g.user_id,
               COUNT(DISTINCT h.id)        AS hand_count,
               COUNT(DISTINCT gm.user_id)  AS member_count
        FROM games g
        LEFT JOIN hands h  ON h.game_id  = g.id
        LEFT JOIN game_members gm ON gm.game_id = g.id
        GROUP BY g.id
        ORDER BY g.created_at DESC, g.id DESC
    """)
        games = [dict(r) for r in cur.fetchall()]

    # Nest games under their owner
    games_by_user = {}
    for g in games:
        g["join_code"] = g["join_code"] or None
        games_by_user.setdefault(g["user_id"], []).append(g)

    for u in users:
        u["games"] = games_by_user.get(u["id"], [])

    return jsonify({"users": users, "total_games": len(games)})
