"""
Hand-level operations: finalize a hand, compute points, retrieve history.
"""

from database import get_connection, insert_returning, DB_BACKEND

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

    # Punished players are treated as unseen for the hand
    for e in entries:
        e["is_punished"] = bool(e.get("is_punished"))
        if e["is_punished"]:
            e["status"] = "unseen"

    # Unseen players have no maal
    for e in entries:
        if e["status"] == "unseen":
            e["maal"] = 0

    # Apply duplee bonus to winner's effective maal if they went duplee
    if winner_entry["status"] == "duplee" and duplee_bonus > 0:
        winner_entry["maal"] = winner_entry.get("maal", 0) + duplee_bonus
        winner_entry["_duplee_bonus_applied"] = duplee_bonus

    total_maal = sum(e["maal"] for e in entries)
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


def finalize_hand(game_id: int, raw_entries: list[dict], better_game: bool = False,
                  penalty_seen: int = 3, penalty_unseen: int = 10,
                  duplee_bonus: int = 0, penalty_punish: int = 0) -> dict:
    """
    Validate, compute points, and persist a new hand.
    Only entries for active players should be passed in.

    raw_entries: list of dicts: player_id, status, maal, is_winner, [is_punished]
    better_game: if True, all points are doubled
    penalty_seen / penalty_unseen: per-game configurable penalties
    """
    entries = compute_points(raw_entries, better_game=better_game,
                             penalty_seen=penalty_seen, penalty_unseen=penalty_unseen,
                             duplee_bonus=duplee_bonus, penalty_punish=penalty_punish)

    conn = get_connection()
    cur = conn.cursor()

    cur.execute(
        "SELECT COALESCE(MAX(hand_number), 0) + 1 AS next_num FROM hands WHERE game_id = %s",
        (game_id,),
    )
    hand_number = cur.fetchone()["next_num"]

    bg_val = better_game if DB_BACKEND == "postgres" else (1 if better_game else 0)

    hand = insert_returning(
        cur, conn,
        sql_pg="INSERT INTO hands (game_id, hand_number, better_game) VALUES (%s, %s, %s) RETURNING id, hand_number, better_game, played_at",
        sql_sqlite="INSERT INTO hands (game_id, hand_number, better_game) VALUES (%s, %s, %s)",
        params=(game_id, hand_number, bg_val),
    )
    hand["better_game"] = bool(hand.get("better_game", better_game))

    for e in entries:
        cur.execute("""
            INSERT INTO hand_entries (hand_id, player_id, status, maal, points, is_winner, is_punished)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (
            hand["id"], e["player_id"], e["status"],
            e["maal"], e["points"], e["is_winner"], e["is_punished"],
        ))

    conn.commit()
    hand["entries"] = _fetch_hand_entries(cur, hand["id"])
    cur.close()
    conn.close()
    return hand


def get_hand(hand_id: int) -> dict | None:
    conn = get_connection()
    cur = conn.cursor()

    cur.execute(
        "SELECT id, game_id, hand_number, better_game, played_at FROM hands WHERE id = %s",
        (hand_id,),
    )
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return None

    hand = dict(row)
    hand["better_game"] = bool(hand["better_game"])
    hand["entries"] = _fetch_hand_entries(cur, hand_id)
    cur.close()
    conn.close()
    return hand
