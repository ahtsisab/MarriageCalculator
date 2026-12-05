"""
Game-level operations: create, list, fetch, share games and their players.
"""

import random
import string
from collections import defaultdict
from database import db, bool_val, insert_returning


# ── Helpers ───────────────────────────────────────────────────────────────────

MIN_PLAYERS, MAX_PLAYERS = 2, 6


def _norm_player(p: dict) -> dict:
    """Normalise a player row: cast is_active to Python bool."""
    p["is_active"] = bool(p.get("is_active", 1))
    return p


def _gen_join_code() -> str:
    chars = string.ascii_uppercase + string.digits
    return ''.join(random.choices(chars, k=5))


def _unique_join_code(cur) -> str:
    for _ in range(10):
        code = _gen_join_code()
        cur.execute("SELECT id FROM games WHERE join_code = %s", (code,))
        if not cur.fetchone():
            return code
    raise RuntimeError("Could not generate a unique join code. Try again.")


def _fetch_player(cur, player_id: int) -> dict:
    cur.execute("SELECT id, name, position, is_active FROM players WHERE id = %s", (player_id,))
    return _norm_player(dict(cur.fetchone()))


def _active_count(cur, game_id: int, exclude_id: int | None = None) -> int:
    sql = "SELECT COUNT(*) AS cnt FROM players WHERE game_id = %s AND is_active = %s"
    params = [game_id, bool_val(True)]
    if exclude_id is not None:
        sql += " AND id != %s"
        params.append(exclude_id)
    cur.execute(sql, tuple(params))
    return cur.fetchone()["cnt"]


def _name_taken(cur, game_id: int, name: str, exclude_id: int | None = None) -> bool:
    sql = "SELECT 1 FROM players WHERE game_id = %s AND lower(name) = lower(%s)"
    params = [game_id, name]
    if exclude_id is not None:
        sql += " AND id != %s"
        params.append(exclude_id)
    cur.execute(sql, tuple(params))
    return cur.fetchone() is not None


# ── Game CRUD ─────────────────────────────────────────────────────────────────

def create_game(name: str, player_names: list[str], user_id: int | None = None,
                stake_per_point: float = 0.25, currency: str = "USD",
                allow_better_game: bool = False, penalty_seen: int = 3,
                penalty_unseen: int = 10, duplee_bonus: int = 0,
                penalty_punish: int = 15) -> dict:
    if not MIN_PLAYERS <= len(player_names) <= MAX_PLAYERS:
        raise ValueError(f"A game must start with between {MIN_PLAYERS} and {MAX_PLAYERS} players.")
    seen = set()
    for n in player_names:
        key = n.strip().lower()
        if key in seen:
            raise ValueError(f"Duplicate player name: '{n.strip()}'. All player names must be unique.")
        seen.add(key)

    with db() as cur:
        join_code = _unique_join_code(cur)
        game = insert_returning(
            cur,
            sql_pg="INSERT INTO games (name, user_id, stake_per_point, currency, allow_better_game, penalty_seen, penalty_unseen, duplee_bonus, penalty_punish, join_code) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, name, created_at, user_id, join_code, stake_per_point, currency, allow_better_game, penalty_seen, penalty_unseen, duplee_bonus, penalty_punish",
            sql_sqlite="INSERT INTO games (name, user_id, stake_per_point, currency, allow_better_game, penalty_seen, penalty_unseen, duplee_bonus, penalty_punish, join_code) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            params=(name, user_id, stake_per_point, currency, bool_val(allow_better_game),
                    penalty_seen, penalty_unseen, duplee_bonus, penalty_punish, join_code),
        )
        game["players"]  = []
        game["is_owner"] = True
        game["can_edit"] = True

        for i, pname in enumerate(player_names):
            player = insert_returning(
                cur,
                sql_pg="INSERT INTO players (game_id, name, position) VALUES (%s, %s, %s) RETURNING id, name, position, is_active",
                sql_sqlite="INSERT INTO players (game_id, name, position) VALUES (%s, %s, %s)",
                params=(game["id"], pname.strip(), i),
            )
            game["players"].append(_norm_player(player))
    return game


def update_game_settings(game_id: int, currency: str, stake_per_point: float,
                         allow_better_game: bool, duplee_bonus: int = 0) -> None:
    """Update editable game settings (currency, stake, better game flag, duplee bonus)."""
    with db() as cur:
        cur.execute(
            "UPDATE games SET currency = %s, stake_per_point = %s, allow_better_game = %s, duplee_bonus = %s WHERE id = %s",
            (currency, stake_per_point, bool_val(allow_better_game), duplee_bonus, game_id),
        )


def set_game_active(game_id: int, is_active: bool) -> None:
    """End (False) or resume (True) a game."""
    with db() as cur:
        cur.execute("UPDATE games SET is_active = %s WHERE id = %s", (bool_val(is_active), game_id))


def resume_game(game_id: int) -> None:
    set_game_active(game_id, True)


def end_game(game_id: int) -> None:
    set_game_active(game_id, False)


def delete_game(game_id: int) -> None:
    with db() as cur:
        cur.execute("DELETE FROM games WHERE id = %s", (game_id,))


def list_games(user_id: int | None = None) -> list[dict]:
    """Return all games visible to user_id (owned + joined), most recent first."""
    with db() as cur:
        if user_id is not None:
            cur.execute("""
                SELECT g.id, g.name, g.created_at, g.is_active, g.user_id, g.join_code,
                       COUNT(h.id) AS hand_count,
                       CASE WHEN g.user_id = %s THEN 1 ELSE 0 END AS is_owner
                FROM games g
                LEFT JOIN game_members gm ON gm.game_id = g.id AND gm.user_id = %s
                LEFT JOIN hands h ON h.game_id = g.id
                WHERE g.user_id = %s OR gm.user_id = %s
                GROUP BY g.id
                ORDER BY g.created_at DESC, g.id DESC   -- id breaks same-second ties
            """, (user_id, user_id, user_id, user_id))
        else:
            cur.execute("""
                SELECT g.id, g.name, g.created_at, g.is_active, g.user_id, g.join_code,
                       COUNT(h.id) AS hand_count, 1 AS is_owner
                FROM games g
                LEFT JOIN hands h ON h.game_id = g.id
                GROUP BY g.id
                ORDER BY g.created_at DESC, g.id DESC   -- id breaks same-second ties
            """)
        rows = cur.fetchall()

    games = []
    for r in rows:
        g = dict(r)
        g["is_owner"]  = bool(g["is_owner"])
        g["is_active"] = bool(g.get("is_active", True))
        games.append(g)
    return games


def get_game(game_id: int, viewer_id: int | None = None) -> dict | None:
    """
    Fetch a game and its players. When viewer_id is given, that user's
    membership is looked up in the same query and kept in game["_membership"]
    so later permission checks don't need another round trip.
    """
    with db() as cur:
        cur.execute("""
            SELECT g.id, g.name, g.created_at, g.is_active, g.user_id, g.join_code,
                   g.stake_per_point, g.currency, g.allow_better_game,
                   g.penalty_seen, g.penalty_unseen, g.duplee_bonus, g.penalty_punish,
                   gm.user_id AS member_id, gm.is_admin AS member_is_admin
            FROM games g
            LEFT JOIN game_members gm ON gm.game_id = g.id AND gm.user_id = %s
            WHERE g.id = %s
        """, (viewer_id, game_id))
        row = cur.fetchone()
        if not row:
            return None
        cur.execute(
            "SELECT id, name, position, is_active FROM players WHERE game_id = %s ORDER BY position",
            (game_id,),
        )
        players = [_norm_player(dict(r)) for r in cur.fetchall()]

    game = dict(row)
    member_id       = game.pop("member_id")
    member_is_admin = game.pop("member_is_admin")
    if viewer_id is not None:
        game["_membership"] = {
            "user_id":   viewer_id,
            "is_member": member_id is not None,
            "is_admin":  bool(member_is_admin),
        }
    game["is_active"]         = bool(game["is_active"])
    game["allow_better_game"] = bool(game.get("allow_better_game") or False)
    game["penalty_seen"]      = int(game.get("penalty_seen") if game.get("penalty_seen") is not None else 3)
    game["penalty_unseen"]    = int(game.get("penalty_unseen") if game.get("penalty_unseen") is not None else 10)
    game["duplee_bonus"]      = int(game.get("duplee_bonus") or 0)
    pp = game.get("penalty_punish")
    game["penalty_punish"]    = 15 if pp is None else int(pp)
    game["players"] = players
    return game


def get_scoreboard(game_id: int) -> dict:
    with db() as cur:
        # Single query: join hands → hand_entries → players, ordered for easy grouping
        cur.execute("""
            SELECT h.id AS hand_id, h.hand_number, h.better_game, h.played_at, h.client_id,
                   he.player_id, he.status, he.maal, he.points, he.is_winner, he.is_punished,
                   p.name AS player_name, p.position
            FROM hands h
            LEFT JOIN hand_entries he ON he.hand_id = h.id
            LEFT JOIN players p      ON p.id = he.player_id
            WHERE h.game_id = %s
            ORDER BY h.hand_number, p.position
        """, (game_id,))
        rows = cur.fetchall()

    hands_map: dict = {}
    totals: dict    = defaultdict(int)

    for r in rows:
        r = dict(r)
        hid = r["hand_id"]
        if hid not in hands_map:
            hands_map[hid] = {
                "id":          hid,
                "hand_number": r["hand_number"],
                "better_game": bool(r["better_game"]),
                "played_at":   r["played_at"],
                "client_id":   r["client_id"],   # lets the phone match its pending hands
                "entries":     [],
            }
        if r["player_id"] is not None:
            hands_map[hid]["entries"].append({
                "hand_id":     hid,
                "player_id":   r["player_id"],
                "player_name": r["player_name"],
                "position":    r["position"],
                "status":      r["status"],
                "maal":        r["maal"],
                "points":      r["points"],
                "is_winner":   bool(r["is_winner"]),
                "is_punished": bool(r["is_punished"]),
            })
            totals[r["player_id"]] += r["points"]

    hands = sorted(hands_map.values(), key=lambda h: h["hand_number"])
    return {"hands": hands, "totals": dict(totals)}


# ── Sharing & permissions ─────────────────────────────────────────────────────

def get_or_create_join_code(game_id: int) -> str:
    """Return the existing join code for a game, or generate and persist one."""
    with db() as cur:
        cur.execute("SELECT join_code FROM games WHERE id = %s", (game_id,))
        row = cur.fetchone()
        if row and row["join_code"]:
            return row["join_code"]
        code = _unique_join_code(cur)
        cur.execute("UPDATE games SET join_code = %s WHERE id = %s", (code, game_id))
    return code


def join_game_by_code(code: str, user_id: int) -> dict:
    """Add user as a member of the game identified by code (no-op if already a member)."""
    with db() as cur:
        cur.execute("SELECT id, user_id FROM games WHERE join_code = %s", (code.strip().upper(),))
        row = cur.fetchone()
        if not row:
            raise ValueError("No game found with that code. Check and try again.")
        if row["user_id"] == user_id:
            raise ValueError("You already own this game — it's already in your list.")
        # Check first rather than relying on a unique-constraint error, which
        # would abort the whole transaction on Postgres.
        cur.execute("SELECT 1 FROM game_members WHERE game_id = %s AND user_id = %s",
                    (row["id"], user_id))
        if not cur.fetchone():
            cur.execute("INSERT INTO game_members (game_id, user_id) VALUES (%s, %s)",
                        (row["id"], user_id))
    return get_game(row["id"], viewer_id=user_id)


def leave_game(game_id: int, user_id: int) -> None:
    with db() as cur:
        cur.execute("DELETE FROM game_members WHERE game_id = %s AND user_id = %s",
                    (game_id, user_id))


def get_game_members(game_id: int) -> list[dict]:
    """Return users who have joined this game (excludes the owner)."""
    with db() as cur:
        cur.execute("""
            SELECT u.id, u.name, gm.joined_at, gm.is_admin
            FROM game_members gm
            JOIN users u ON u.id = gm.user_id
            WHERE gm.game_id = %s
            ORDER BY gm.joined_at
        """, (game_id,))
        members = [dict(r) for r in cur.fetchall()]
    for m in members:
        m["is_admin"] = bool(m["is_admin"])
    return members


def set_member_admin(game_id: int, user_id: int, is_admin: bool) -> None:
    """Grant or revoke admin (hand/roster editing) rights for a joined member."""
    with db() as cur:
        cur.execute("SELECT 1 FROM game_members WHERE game_id = %s AND user_id = %s",
                    (game_id, user_id))
        if not cur.fetchone():
            raise ValueError("That user is not a member of this game.")
        cur.execute(
            "UPDATE game_members SET is_admin = %s WHERE game_id = %s AND user_id = %s",
            (bool_val(is_admin), game_id, user_id),
        )


def _membership(game: dict, user_id: int) -> dict:
    """Viewer membership, from get_game(viewer_id=...) if available, else one query."""
    cached = game.get("_membership")
    if cached and cached["user_id"] == user_id:
        return cached
    with db() as cur:
        cur.execute("SELECT is_admin FROM game_members WHERE game_id = %s AND user_id = %s",
                    (game["id"], user_id))
        row = cur.fetchone()
    return {"user_id": user_id, "is_member": row is not None, "is_admin": bool(row and row["is_admin"])}


def user_can_edit(game: dict, user_id: int) -> bool:
    """True if user owns the game or is a member with admin rights."""
    return game.get("user_id") == user_id or _membership(game, user_id)["is_admin"]


def user_can_access(game: dict, user_id: int) -> bool:
    """True if user owns or is a member of this game."""
    return game.get("user_id") == user_id or _membership(game, user_id)["is_member"]


def player_suggestions(user_id: int, limit: int = 10) -> list[str]:
    """The user's most-used player names across the games they own."""
    with db() as cur:
        cur.execute("""
            SELECT p.name
            FROM players p
            JOIN games g ON g.id = p.game_id
            WHERE g.user_id = %s
            GROUP BY p.name
            ORDER BY COUNT(*) DESC, p.name
            LIMIT %s
        """, (user_id, limit))
        return [r["name"] for r in cur.fetchall()]


# ── Player CRUD ───────────────────────────────────────────────────────────────

def get_player_game_id(player_id: int) -> int | None:
    with db() as cur:
        cur.execute("SELECT game_id FROM players WHERE id = %s", (player_id,))
        row = cur.fetchone()
    return row["game_id"] if row else None


def add_player(game_id: int, name: str) -> dict:
    name = name.strip()
    with db() as cur:
        # New players are added as active — cap active players
        if _active_count(cur, game_id) >= MAX_PLAYERS:
            raise ValueError(f"Cannot add player: already {MAX_PLAYERS} active players. Deactivate one first.")
        if _name_taken(cur, game_id, name):
            raise ValueError(f"A player named '{name}' is already in this game.")
        cur.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM players WHERE game_id = %s",
            (game_id,),
        )
        next_pos = cur.fetchone()["next_pos"]
        player = insert_returning(
            cur,
            sql_pg="INSERT INTO players (game_id, name, position) VALUES (%s, %s, %s) RETURNING id, name, position, is_active",
            sql_sqlite="INSERT INTO players (game_id, name, position) VALUES (%s, %s, %s)",
            params=(game_id, name, next_pos),
        )
    return _norm_player(player)


def rename_player(player_id: int, name: str) -> dict:
    name = name.strip()
    if not name:
        raise ValueError("Player name cannot be empty.")
    with db() as cur:
        cur.execute("SELECT id, game_id FROM players WHERE id = %s", (player_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Player not found.")
        if _name_taken(cur, row["game_id"], name, exclude_id=player_id):
            raise ValueError(f"A player named '{name}' is already in this game.")
        cur.execute("UPDATE players SET name = %s WHERE id = %s", (name, player_id))
        return _fetch_player(cur, player_id)


def set_player_active(player_id: int, is_active: bool) -> dict:
    with db() as cur:
        cur.execute("SELECT game_id FROM players WHERE id = %s", (player_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Player not found.")
        game_id = row["game_id"]

        if not is_active and _active_count(cur, game_id, exclude_id=player_id) < MIN_PLAYERS:
            raise ValueError(f"Cannot deactivate: at least {MIN_PLAYERS} active players required.")
        if is_active and _active_count(cur, game_id) >= MAX_PLAYERS:
            raise ValueError(f"Cannot activate: already {MAX_PLAYERS} active players. Deactivate one first.")

        cur.execute("UPDATE players SET is_active = %s WHERE id = %s", (bool_val(is_active), player_id))
        return _fetch_player(cur, player_id)


def delete_player(player_id: int) -> None:
    """Delete a player only if they have never appeared in a hand."""
    with db() as cur:
        cur.execute("SELECT game_id FROM players WHERE id = %s", (player_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError("Player not found.")
        game_id = row["game_id"]

        cur.execute("SELECT COUNT(*) AS cnt FROM hand_entries WHERE player_id = %s", (player_id,))
        if cur.fetchone()["cnt"] > 0:
            raise ValueError("Cannot delete a player who has already played hands.")

        cur.execute("SELECT COUNT(*) AS cnt FROM players WHERE game_id = %s AND id != %s",
                    (game_id, player_id))
        if cur.fetchone()["cnt"] < MIN_PLAYERS:
            raise ValueError(f"Cannot delete: game must always have at least {MIN_PLAYERS} players.")

        cur.execute("DELETE FROM players WHERE id = %s", (player_id,))
