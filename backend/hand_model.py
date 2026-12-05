"""
Hand-level operations: finalize a hand, compute points, retrieve history.
"""

from database import db, bool_val, insert_returning


def compute_points(entries: list[dict], better_game: bool = False,
                   penalty_seen: int = 3, penalty_unseen: int = 10,
                   duplee_bonus: int = 0, penalty_punish: int = 0) -> list[dict]:
    """
    Compute points for all entries. Only active players are included.

    Formula for non-winners:
        points = -1 * (total_maal + penalty(status) - maal * num_players)

    A punished player (is_punished) is treated as "unseen" and additionally
    pays `penalty_punish` points, which flow to the winner.

    Winner's points = -1 * sum(non-winner points)
    If better_game is True, all points are doubled.
    Sum must equal 0.
    """
    n = len(entries)
    if n < 2 or n > 6:
        raise ValueError("A hand must have between 2 and 6 active players.")

    winners = [e for e in entries if e.get("is_winner")]
    if len(winners) != 1:
        raise ValueError("Exactly one winner must be designated.")

    if winners[0]["status"] == "unseen":
        raise ValueError("The winner cannot have Unseen status.")

    if winners[0].get("is_punished"):
        raise ValueError("The winner cannot be punished.")

    # Work on shallow copies to avoid mutating caller's data
    entries = [dict(e) for e in entries]
    winner_entry = next(e for e in entries if e.get("is_winner"))

    for e in entries:
        e["is_punished"] = bool(e.get("is_punished"))
        if e["is_punished"]:
            e["status"] = "unseen"      # punished players are treated as unseen
        if e["status"] == "unseen":
            e["maal"] = 0               # unseen players have no maal

    # Duplee bonus counts toward the winner's maal for scoring, but the stored
    # maal stays as entered so that editing a hand doesn't add the bonus twice.
    bonus = duplee_bonus if winner_entry["status"] == "duplee" and duplee_bonus > 0 else 0

    total_maal = sum(e["maal"] for e in entries) + bonus
    status_penalty = {"seen": penalty_seen, "unseen": penalty_unseen, "duplee": 0}

    non_winner_total = 0
    for e in entries:
        if e["is_winner"]:
            continue
        extra = penalty_punish if e["is_punished"] else 0
        pts = -1 * (total_maal + status_penalty[e["status"]] + extra - e["maal"] * n)
        e["points"] = pts
        non_winner_total += pts

    winner_entry["points"] = -1 * non_winner_total

    if better_game:
        for e in entries:
            e["points"] *= 2

    total_points = sum(e["points"] for e in entries)
    if total_points != 0:
        raise ValueError(
            f"Points do not sum to zero (got {total_points}). "
            "Please check the entry values."
        )

    return entries


def _fetch_hand_entries(cur, hand_id: int) -> list[dict]:
    cur.execute("""
        SELECT he.player_id, p.name AS player_name, p.position,
               he.status, he.maal, he.points, he.is_winner, he.is_punished
        FROM hand_entries he
        JOIN players p ON p.id = he.player_id
        WHERE he.hand_id = %s
        ORDER BY p.position
    """, (hand_id,))
    entries = [dict(r) for r in cur.fetchall()]
    for e in entries:
        e["is_winner"] = bool(e["is_winner"])
        e["is_punished"] = bool(e["is_punished"])
    return entries


def _insert_entries(cur, hand_id: int, entries: list[dict]) -> None:
    for e in entries:
        cur.execute("""
            INSERT INTO hand_entries (hand_id, player_id, status, maal, points, is_winner, is_punished)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            hand_id, e["player_id"], e["status"],
            e["maal"], e["points"], bool_val(e["is_winner"]), bool_val(e["is_punished"]),
        ))


def hand_id_by_client_id(game_id: int, client_id: str) -> int | None:
    with db() as cur:
        cur.execute("SELECT id FROM hands WHERE game_id = %s AND client_id = %s", (game_id, client_id))
        row = cur.fetchone()
    return row["id"] if row else None


def finalize_hand(game_id: int, raw_entries: list[dict], better_game: bool = False,
                  penalty_seen: int = 3, penalty_unseen: int = 10,
                  duplee_bonus: int = 0, penalty_punish: int = 0,
                  client_id: str | None = None) -> dict:
    """
    Validate, compute points, and persist a new hand.
    Only entries for active players should be passed in.

    raw_entries: list of dicts: player_id, status, maal, is_winner, [is_punished]
    better_game: if True, all points are doubled
    penalty_seen / penalty_unseen: per-game configurable penalties
    client_id:   id generated on the phone. Saving the same client_id twice
                 (e.g. a retry after a timeout) returns the hand saved the
                 first time instead of creating a duplicate.
    """
    if client_id and (existing := hand_id_by_client_id(game_id, client_id)):
        return get_hand(existing)

    entries = compute_points(raw_entries, better_game=better_game,
                             penalty_seen=penalty_seen, penalty_unseen=penalty_unseen,
                             duplee_bonus=duplee_bonus, penalty_punish=penalty_punish)

    try:
        with db() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(hand_number), 0) + 1 AS next_num FROM hands WHERE game_id = %s",
                (game_id,),
            )
            hand_number = cur.fetchone()["next_num"]

            hand = insert_returning(
                cur,
                sql_pg="INSERT INTO hands (game_id, hand_number, better_game, client_id) VALUES (%s, %s, %s, %s) RETURNING id, hand_number, better_game, played_at",
                sql_sqlite="INSERT INTO hands (game_id, hand_number, better_game, client_id) VALUES (%s, %s, %s, %s)",
                params=(game_id, hand_number, bool_val(better_game), client_id),
            )
            hand.pop("client_id", None)
            hand["better_game"] = bool(hand.get("better_game", better_game))
            _insert_entries(cur, hand["id"], entries)
            hand["entries"] = _fetch_hand_entries(cur, hand["id"])
    except Exception:
        # Two copies of the same hand raced each other: the other one won the
        # unique index, so return it. Anything else is a real error.
        if client_id and (existing := hand_id_by_client_id(game_id, client_id)):
            return get_hand(existing)
        raise
    return hand


def replace_hand(hand_id: int, raw_entries: list[dict], better_game: bool = False,
                 penalty_seen: int = 3, penalty_unseen: int = 10,
                 duplee_bonus: int = 0, penalty_punish: int = 0) -> dict:
    """
    Replace an existing hand's entries in a single transaction, keeping its
    hand number. Either the whole edit is saved or nothing changes.
    """
    entries = compute_points(raw_entries, better_game=better_game,
                             penalty_seen=penalty_seen, penalty_unseen=penalty_unseen,
                             duplee_bonus=duplee_bonus, penalty_punish=penalty_punish)

    with db() as cur:
        cur.execute("UPDATE hands SET better_game = %s WHERE id = %s", (bool_val(better_game), hand_id))
        cur.execute("DELETE FROM hand_entries WHERE hand_id = %s", (hand_id,))
        _insert_entries(cur, hand_id, entries)
    return get_hand(hand_id)


def get_hand(hand_id: int) -> dict | None:
    with db() as cur:
        cur.execute(
            "SELECT id, game_id, hand_number, better_game, played_at FROM hands WHERE id = %s",
            (hand_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        hand = dict(row)
        hand["better_game"] = bool(hand["better_game"])
        hand["entries"] = _fetch_hand_entries(cur, hand_id)
    return hand


def is_last_hand(game_id: int, hand_id: int) -> bool:
    with db() as cur:
        cur.execute(
            "SELECT id FROM hands WHERE game_id = %s ORDER BY hand_number DESC LIMIT 1",
            (game_id,),
        )
        last = cur.fetchone()
    return bool(last) and last["id"] == hand_id


def delete_hand(hand_id: int) -> None:
    with db() as cur:
        cur.execute("DELETE FROM hands WHERE id = %s", (hand_id,))
