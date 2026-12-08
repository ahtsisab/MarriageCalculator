"""
Marriage Calculator — backend test suite.
Uses only stdlib unittest + Flask test client (no pytest, no network).
Run with:  python3 tests.py
"""

import os, sys, unittest, json, tempfile

# ── Setup: use a fresh SQLite DB for every test run ──────────────────────────
os.environ["DB_BACKEND"] = "sqlite"
os.environ["SECRET_KEY"] = "test-secret"
os.environ["ADMIN_PASSWORD"] = "adminpass"
os.environ["ADMIN_USERNAME"] = "admin"

_tmp = tempfile.mktemp(suffix=".db")
os.environ["SQLITE_PATH"] = _tmp

sys.path.insert(0, os.path.dirname(__file__))


# ════════════════════════════════════════════════════════════════════════════
# 1. DATABASE — schema + migration integrity
# ════════════════════════════════════════════════════════════════════════════
class TestDatabase(unittest.TestCase):

    def test_migrations_pg_is_list_of_strings(self):
        from database import _MIGRATIONS_PG
        self.assertIsInstance(_MIGRATIONS_PG, list)
        for m in _MIGRATIONS_PG:
            self.assertIsInstance(m, str, f"Migration entry is not a string: {m!r}")

    def test_migrations_sqlite_is_list_of_strings(self):
        from database import _MIGRATIONS_SQLITE
        self.assertIsInstance(_MIGRATIONS_SQLITE, list)
        for m in _MIGRATIONS_SQLITE:
            self.assertIsInstance(m, str, f"Migration entry is not a string: {m!r}")

    def test_no_if_not_exists_in_sqlite_alter(self):
        """SQLite ALTER TABLE does not support IF NOT EXISTS."""
        from database import _MIGRATIONS_SQLITE
        for m in _MIGRATIONS_SQLITE:
            if m.strip().upper().startswith("ALTER TABLE"):
                self.assertNotIn("IF NOT EXISTS", m.upper(),
                    f"SQLite ALTER TABLE cannot use IF NOT EXISTS: {m}")

    def test_init_db_creates_tables(self):
        import database
        database.init_db()
        conn = database.get_connection()
        cur  = conn.cursor()
        for table in ["users", "games", "players", "hands", "hand_entries", "game_members"]:
            cur.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
            self.assertIsNotNone(cur.fetchone(), f"Table '{table}' not created")
        cur.close(); conn.close()

    def test_games_table_has_new_columns(self):
        """Regression: stake, currency, allow_better_game, penalty_seen/unseen columns must exist."""
        import database
        database.init_db()
        conn = database.get_connection()
        cur  = conn.cursor()
        cur.execute("PRAGMA table_info(games)")
        cols = {r["name"] for r in cur.fetchall()}
        cur.close(); conn.close()
        for col in ["stake_per_point", "currency", "allow_better_game", "penalty_seen", "penalty_unseen"]:
            self.assertIn(col, cols, f"Column '{col}' missing from games table")

    def test_db_context_rolls_back_on_error(self):
        """A failure inside `with db()` must not leave partial writes behind."""
        import database
        database.init_db()
        with self.assertRaises(RuntimeError):
            with database.db() as cur:
                cur.execute("INSERT INTO users (name, pin_hash) VALUES (%s, %s)", ("rollback_user", "x"))
                raise RuntimeError("boom")
        with database.db() as cur:
            cur.execute("SELECT 1 FROM users WHERE name = %s", ("rollback_user",))
            self.assertIsNone(cur.fetchone())


# ════════════════════════════════════════════════════════════════════════════
# 2. SCORING — compute_points correctness
# ════════════════════════════════════════════════════════════════════════════
class TestScoring(unittest.TestCase):

    def _make_entries(self, specs):
        """specs: list of (status, maal, is_winner)"""
        return [
            {"player_id": i+1, "status": s, "maal": m, "is_winner": w}
            for i, (s, m, w) in enumerate(specs)
        ]

    def test_points_sum_to_zero(self):
        from hand_model import compute_points
        entries = self._make_entries([
            ("seen", 15, True),
            ("seen", 10, False),
            ("seen",  5, False),
        ])
        result = compute_points(entries)
        self.assertEqual(sum(e["points"] for e in result), 0)

    def test_unseen_maal_forced_to_zero(self):
        from hand_model import compute_points
        entries = self._make_entries([
            ("seen",   20, True),
            ("unseen", 99, False),  # maal should be zeroed
            ("seen",   10, False),
        ])
        result = compute_points(entries)
        self.assertEqual(result[1]["maal"], 0)
        self.assertEqual(sum(e["points"] for e in result), 0)

    def test_better_game_doubles_points(self):
        from hand_model import compute_points
        entries_normal = self._make_entries([("seen",10,True),("seen",5,False),("seen",0,False)])
        entries_better = self._make_entries([("seen",10,True),("seen",5,False),("seen",0,False)])
        res_normal = compute_points(entries_normal, better_game=False)
        res_better = compute_points(entries_better, better_game=True)
        for n, b in zip(res_normal, res_better):
            self.assertEqual(b["points"], n["points"] * 2)

    def test_winner_cannot_be_unseen(self):
        from hand_model import compute_points
        entries = self._make_entries([
            ("unseen", 0, True),
            ("seen",  10, False),
            ("seen",   5, False),
        ])
        with self.assertRaises(ValueError):
            compute_points(entries)

    def test_exactly_one_winner_required(self):
        from hand_model import compute_points
        entries = self._make_entries([("seen",5,False),("seen",5,False),("seen",5,False)])
        with self.assertRaises(ValueError):
            compute_points(entries)

    def test_custom_penalties(self):
        from hand_model import compute_points
        entries = self._make_entries([
            ("seen",  10, True),
            ("seen",   5, False),
            ("unseen", 0, False),
        ])
        result = compute_points(entries, penalty_seen=5, penalty_unseen=20)
        self.assertEqual(sum(e["points"] for e in result), 0)

    def test_duplee_zero_penalty(self):
        from hand_model import compute_points
        entries = self._make_entries([
            ("seen",   10, True),
            ("duplee",  5, False),
            ("seen",    0, False),
        ])
        result = compute_points(entries)
        self.assertEqual(sum(e["points"] for e in result), 0)

    # ── Penalty ("punished") ────────────────────────────────────────────────

    def _readme_hand(self):
        # The README's worked example: A wins Seen with 10, B Seen with 5, C Unseen
        return self._make_entries([("seen", 10, True), ("seen", 5, False), ("unseen", 0, False)])

    def test_readme_worked_examples(self):
        """The three examples documented in README.md must stay true."""
        from hand_model import compute_points
        defaults = dict(penalty_seen=3, penalty_unseen=10, penalty_punish=15)
        basic = compute_points(self._readme_hand(), **defaults)
        self.assertEqual([e["points"] for e in basic], [28, -3, -25])

        penalized = self._readme_hand(); penalized[1]["is_punished"] = True
        self.assertEqual([e["points"] for e in compute_points(penalized, **defaults)], [55, -35, -20])

        duplee = self._readme_hand(); duplee[0]["status"] = "duplee"
        self.assertEqual([e["points"] for e in compute_points(duplee, duplee_bonus=5, **defaults)], [38, -8, -30])

    def test_penalized_player_is_treated_as_unseen(self):
        from hand_model import compute_points
        entries = self._readme_hand()
        entries[1].update(status="duplee", maal=40, is_punished=True)  # status and maal are overridden
        result = compute_points(entries, penalty_punish=15)
        self.assertEqual(result[1]["status"], "unseen")
        self.assertEqual(result[1]["maal"], 0)
        self.assertTrue(result[1]["is_punished"])
        self.assertEqual(sum(e["points"] for e in result), 0)

    def test_penalty_goes_to_the_winner(self):
        from hand_model import compute_points
        unseen = self._readme_hand(); unseen[1].update(status="unseen", maal=0)
        penalized = self._readme_hand(); penalized[1]["is_punished"] = True
        a = compute_points(unseen, penalty_punish=15)
        b = compute_points(penalized, penalty_punish=15)
        # Same as plain Unseen, except the penalized player pays 15 more to the winner
        self.assertEqual(b[1]["points"], a[1]["points"] - 15)
        self.assertEqual(b[0]["points"], a[0]["points"] + 15)
        self.assertEqual(b[2]["points"], a[2]["points"])

    def test_penalty_is_doubled_in_better_game(self):
        from hand_model import compute_points
        e = self._readme_hand(); e[1]["is_punished"] = True
        normal = compute_points(e, penalty_punish=15)
        better = compute_points(e, penalty_punish=15, better_game=True)
        self.assertEqual([x["points"] * 2 for x in normal], [x["points"] for x in better])

    def test_zero_penalty_matches_plain_unseen(self):
        from hand_model import compute_points
        unseen = self._readme_hand(); unseen[1].update(status="unseen", maal=0)
        penalized = self._readme_hand(); penalized[1]["is_punished"] = True
        self.assertEqual([x["points"] for x in compute_points(unseen, penalty_punish=0)],
                         [x["points"] for x in compute_points(penalized, penalty_punish=0)])

    def test_winner_cannot_be_penalized(self):
        from hand_model import compute_points
        e = self._readme_hand(); e[0]["is_punished"] = True
        with self.assertRaises(ValueError):
            compute_points(e, penalty_punish=15)

    def test_does_not_mutate_input(self):
        from hand_model import compute_points
        e = self._readme_hand(); e[1]["is_punished"] = True
        before = [dict(x) for x in e]
        compute_points(e, penalty_punish=15)
        self.assertEqual(e, before)

    def test_player_count_limits(self):
        from hand_model import compute_points
        two = self._make_entries([("seen", 10, True), ("seen", 5, False)])
        self.assertEqual(sum(x["points"] for x in compute_points(two)), 0)
        with self.assertRaises(ValueError):
            compute_points(self._make_entries([("seen", 10, True)]))
        with self.assertRaises(ValueError):
            compute_points(self._make_entries([("seen", 10, True)] + [("seen", 0, False)] * 6))


# ════════════════════════════════════════════════════════════════════════════
# 3. GAME MODEL — business logic
# ════════════════════════════════════════════════════════════════════════════
class TestGameModel(unittest.TestCase):

    def setUp(self):
        import database
        database.init_db()

    def _register_user(self, name="testuser"):
        from user_model import register
        try:
            return register(name, "1234")
        except ValueError:
            from user_model import login
            return login(name, "1234")

    def test_create_game_requires_2_to_6_players(self):
        from game_model import create_game
        u = self._register_user("gm_user1")
        with self.assertRaises(ValueError):
            create_game("Bad", ["A"], user_id=u["id"])
        with self.assertRaises(ValueError):
            create_game("Bad", ["A","B","C","D","E","F","G"], user_id=u["id"])

    def test_create_game_rejects_duplicate_player_names(self):
        from game_model import create_game
        u = self._register_user("gm_user2")
        with self.assertRaises(ValueError):
            create_game("Dup", ["Ram", "Shyam", "ram"], user_id=u["id"])

    def test_add_player_rejects_duplicate_name(self):
        from game_model import create_game, add_player
        u = self._register_user("gm_user3")
        g = create_game("G", ["A","B","C"], user_id=u["id"])
        with self.assertRaises(ValueError):
            add_player(g["id"], "a")  # case-insensitive

    def test_add_player_cap_at_6_active(self):
        from game_model import create_game, add_player
        u = self._register_user("gm_user4")
        g = create_game("G", ["A","B","C","D","E","F"], user_id=u["id"])
        with self.assertRaises(ValueError):
            add_player(g["id"], "G")

    def test_cannot_deactivate_below_2(self):
        from game_model import create_game, set_player_active
        u = self._register_user("gm_user5")
        g = create_game("G", ["A","B"], user_id=u["id"])
        with self.assertRaises(ValueError):
            set_player_active(g["players"][0]["id"], False)

    def test_get_game_returns_new_columns(self):
        from game_model import create_game, get_game
        u = self._register_user("gm_user6")
        g = create_game("G", ["A","B","C"], user_id=u["id"],
                        stake_per_point=0.5, currency="NPR",
                        allow_better_game=True, penalty_seen=5, penalty_unseen=15)
        fetched = get_game(g["id"])
        self.assertEqual(fetched["stake_per_point"], 0.5)
        self.assertEqual(fetched["currency"], "NPR")
        self.assertTrue(fetched["allow_better_game"])
        self.assertEqual(fetched["penalty_seen"], 5)
        self.assertEqual(fetched["penalty_unseen"], 15)

    def test_end_game_prevents_further_hands(self):
        from game_model import create_game, get_game, end_game
        u = self._register_user("gm_user7")
        g = create_game("G", ["A","B","C"], user_id=u["id"])
        end_game(g["id"])
        fetched = get_game(g["id"])
        self.assertFalse(fetched["is_active"])

    def test_resume_game_marks_active(self):
        from game_model import create_game, get_game, end_game, resume_game
        u = self._register_user("gm_user8")
        g = create_game("G", ["A","B","C"], user_id=u["id"])
        end_game(g["id"])
        self.assertFalse(get_game(g["id"])["is_active"])
        resume_game(g["id"])
        self.assertTrue(get_game(g["id"])["is_active"])


class TestModelEdgeCases(unittest.TestCase):
    """Model paths the HTTP routes can't easily reach."""

    @classmethod
    def setUpClass(cls):
        import database
        database.init_db()
        from user_model import register
        from game_model import create_game
        cls.user = register("edge_case_user", "1234")
        cls.game = create_game("Edge", ["A", "B", "C"], user_id=cls.user["id"])

    def _entries(self):
        p = self.game["players"]
        return [{"player_id": p[0]["id"], "status": "seen", "maal": 10, "is_winner": True},
                {"player_id": p[1]["id"], "status": "seen", "maal": 5,  "is_winner": False},
                {"player_id": p[2]["id"], "status": "seen", "maal": 0,  "is_winner": False}]

    def test_simultaneous_duplicate_saves_return_the_same_hand(self):
        """Two copies of one hand racing: the loser hits the unique index and returns the winner's hand."""
        from unittest import mock
        import hand_model
        first = hand_model.finalize_hand(self.game["id"], self._entries(), client_id="race-1")
        real_lookup = hand_model.hand_id_by_client_id
        calls = []
        def lookup(game_id, client_id):
            calls.append(client_id)
            # Pretend the early duplicate check ran before the other copy was saved
            return None if len(calls) == 1 else real_lookup(game_id, client_id)
        with mock.patch.object(hand_model, "hand_id_by_client_id", side_effect=lookup):
            second = hand_model.finalize_hand(self.game["id"], self._entries(), client_id="race-1")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(calls), 2)  # early check + fallback after the insert failed
        from game_model import get_scoreboard
        ids = [h["id"] for h in get_scoreboard(self.game["id"])["hands"] if h["client_id"] == "race-1"]
        self.assertEqual(ids, [first["id"]])

    def test_model_level_duplicate_save_returns_existing(self):
        import hand_model
        a = hand_model.finalize_hand(self.game["id"], self._entries(), client_id="model-dup")
        b = hand_model.finalize_hand(self.game["id"], self._entries(), client_id="model-dup")
        self.assertEqual(a["id"], b["id"])

    def test_missing_records_return_none(self):
        from hand_model import get_hand
        from game_model import get_game, get_player_game_id
        self.assertIsNone(get_hand(999999))
        self.assertIsNone(get_game(999999))
        self.assertIsNone(get_player_game_id(999999))

    def test_permission_checks_without_cached_membership(self):
        """user_can_* fall back to a query when the game wasn't loaded with viewer_id."""
        from user_model import register
        from game_model import get_game, get_or_create_join_code, join_game_by_code, \
            set_member_admin, user_can_access, user_can_edit
        member = register("edge_member", "1234")
        stranger = register("edge_stranger", "1234")
        join_game_by_code(get_or_create_join_code(self.game["id"]), member["id"])
        game = get_game(self.game["id"])          # no viewer_id → no cached membership
        self.assertNotIn("_membership", game)
        self.assertTrue(user_can_access(game, member["id"]))
        self.assertFalse(user_can_edit(game, member["id"]))
        self.assertFalse(user_can_access(game, stranger["id"]))
        set_member_admin(self.game["id"], member["id"], True)
        self.assertTrue(user_can_edit(game, member["id"]))
        self.assertTrue(user_can_edit(game, self.user["id"]))  # owner, no query needed


# ════════════════════════════════════════════════════════════════════════════
# 4. API ROUTES — Flask test client
# ════════════════════════════════════════════════════════════════════════════
class TestRoutes(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import database
        database.init_db()
        # Mock flask_cors if not installed (no network in test env)
        try:
            from app import create_app
        except ModuleNotFoundError:
            import unittest
            raise unittest.SkipTest("flask_cors not installed — skipping route tests")
        cls.app = create_app()
        cls.client = cls.app.test_client()
        # Register a user and get token
        r = cls.client.post("/api/auth/register",
            json={"name": "routeuser", "pin": "9999"},
            content_type="application/json")
        cls.token = r.get_json()["token"]
        cls.headers = {"Authorization": f"Bearer {cls.token}"}

    def _create_game(self, players=None):
        r = self.client.post("/api/games",
            json={"name": "Test", "players": players or ["A","B","C"]},
            headers=self.headers)
        return r.get_json()

    def test_register_returns_token(self):
        r = self.client.post("/api/auth/register",
            json={"name": "newuser_tok", "pin": "1234"})
        data = r.get_json()
        self.assertEqual(r.status_code, 201)
        self.assertIn("token", data)
        self.assertIn("is_admin", data)

    def test_login_returns_token(self):
        self.client.post("/api/auth/register", json={"name": "logintest", "pin": "5678"})
        r = self.client.post("/api/auth/login", json={"name": "logintest", "pin": "5678"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("token", r.get_json())

    def test_auth_me(self):
        r = self.client.get("/api/auth/me", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["name"], "routeuser")

    def test_create_game(self):
        g = self._create_game()
        self.assertIn("id", g)
        self.assertEqual(len(g["players"]), 3)

    def test_create_game_stores_options(self):
        r = self.client.post("/api/games", headers=self.headers, json={
            "name": "Opts", "players": ["X","Y","Z"],
            "stake_per_point": 1.0, "currency": "NPR",
            "allow_better_game": True, "penalty_seen": 4, "penalty_unseen": 12,
        })
        g = r.get_json()
        self.assertEqual(r.status_code, 201)
        fetched = self.client.get(f"/api/games/{g['id']}", headers=self.headers).get_json()
        self.assertEqual(fetched["currency"], "NPR")
        self.assertTrue(fetched["allow_better_game"])
        self.assertEqual(fetched["penalty_seen"], 4)

    def test_member_admin_permissions(self):
        g = self._create_game()
        gid = g["id"]
        code = self.client.post(f"/api/games/{gid}/share", headers=self.headers).get_json()["join_code"]
        r = self.client.post("/api/auth/register", json={"name": "adminmember", "pin": "1111"})
        member = r.get_json()
        mh = {"Authorization": f"Bearer {member['token']}"}
        self.client.post("/api/games/join", json={"code": code}, headers=mh)
        hand = {"better_game": False, "entries": [
            {"player_id": g["players"][0]["id"], "status": "seen", "maal": 10, "is_winner": True},
            {"player_id": g["players"][1]["id"], "status": "seen", "maal": 5, "is_winner": False},
            {"player_id": g["players"][2]["id"], "status": "seen", "maal": 0, "is_winner": False},
        ]}
        # Plain member cannot edit
        self.assertEqual(self.client.post(f"/api/games/{gid}/hands", json=hand, headers=mh).status_code, 403)
        self.assertFalse(self.client.get(f"/api/games/{gid}", headers=mh).get_json()["can_edit"])
        # Only the owner can grant admin
        url = f"/api/games/{gid}/members/{member['id']}/admin"
        self.assertEqual(self.client.put(url, json={"is_admin": True}, headers=mh).status_code, 403)
        self.assertEqual(self.client.put(url, json={"is_admin": True}, headers=self.headers).status_code, 200)
        # Admin can add hands, end and resume
        self.assertTrue(self.client.get(f"/api/games/{gid}", headers=mh).get_json()["can_edit"])
        self.assertEqual(self.client.post(f"/api/games/{gid}/hands", json=hand, headers=mh).status_code, 201)
        self.assertEqual(self.client.post(f"/api/games/{gid}/end", headers=mh).status_code, 200)
        self.assertEqual(self.client.post(f"/api/games/{gid}/resume", headers=mh).status_code, 200)
        # ...but not change settings or delete the game
        self.assertEqual(self.client.patch(f"/api/games/{gid}/settings", json={"stake_per_point": 1}, headers=mh).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/games/{gid}", headers=mh).status_code, 403)
        # Revoking works
        self.client.put(url, json={"is_admin": False}, headers=self.headers)
        self.assertEqual(self.client.post(f"/api/games/{gid}/hands", json=hand, headers=mh).status_code, 403)

    def _hand(self, g, maal0=10, status0="seen"):
        return {"better_game": False, "entries": [
            {"player_id": g["players"][0]["id"], "status": status0, "maal": maal0, "is_winner": True},
            {"player_id": g["players"][1]["id"], "status": "seen", "maal": 5, "is_winner": False},
            {"player_id": g["players"][2]["id"], "status": "seen", "maal": 0, "is_winner": False},
        ]}

    def test_edit_hand_replaces_atomically(self):
        g = self._create_game()
        h1 = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand(g), headers=self.headers).get_json()
        h2 = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand(g), headers=self.headers).get_json()
        # Only the last hand can be edited
        r = self.client.put(f"/api/hands/{h1['id']}", json=self._hand(g, maal0=20), headers=self.headers)
        self.assertEqual(r.status_code, 400)
        # Editing keeps the hand number and replaces the entries
        r = self.client.put(f"/api/hands/{h2['id']}", json=self._hand(g, maal0=20), headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["hand_number"], h2["hand_number"])
        self.assertEqual(r.get_json()["entries"][0]["maal"], 20)
        # An invalid edit leaves the original hand intact (no more lost hands)
        bad = self._hand(g); bad["entries"][0]["is_winner"] = False
        r = self.client.put(f"/api/hands/{h2['id']}", json=bad, headers=self.headers)
        self.assertEqual(r.status_code, 400)
        board = self.client.get(f"/api/games/{g['id']}/scoreboard", headers=self.headers).get_json()
        self.assertEqual(len(board["hands"]), 2)
        self.assertEqual(board["hands"][1]["entries"][0]["maal"], 20)

    def test_edit_does_not_double_count_duplee_bonus(self):
        r = self.client.post("/api/games", headers=self.headers, json={
            "name": "Bonus", "players": ["A", "B", "C"], "duplee_bonus": 5})
        g = r.get_json()
        h = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand(g, status0="duplee"),
                             headers=self.headers).get_json()
        self.assertEqual(h["entries"][0]["maal"], 10)  # stored as entered, bonus not baked in
        # Re-submitting the stored values unchanged must give identical points
        resubmit = {"better_game": False, "entries": [
            {k: e[k] for k in ("player_id", "status", "maal", "is_winner", "is_punished")}
            for e in h["entries"]]}
        h2 = self.client.put(f"/api/hands/{h['id']}", json=resubmit, headers=self.headers).get_json()
        self.assertEqual([e["points"] for e in h2["entries"]], [e["points"] for e in h["entries"]])

    def test_retried_hand_with_same_client_id_is_saved_once(self):
        g = self._create_game()
        body = {**self._hand(g), "client_id": "phone-abc-123"}
        r1 = self.client.post(f"/api/games/{g['id']}/hands", json=body, headers=self.headers)
        r2 = self.client.post(f"/api/games/{g['id']}/hands", json=body, headers=self.headers)
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r1.get_json()["id"], r2.get_json()["id"])
        board = self.client.get(f"/api/games/{g['id']}/scoreboard", headers=self.headers).get_json()
        self.assertEqual(len(board["hands"]), 1)
        # A different client_id is a different hand
        r3 = self.client.post(f"/api/games/{g['id']}/hands", json={**body, "client_id": "phone-xyz"}, headers=self.headers)
        self.assertEqual(r3.status_code, 201)
        self.assertNotEqual(r3.get_json()["id"], r1.get_json()["id"])

    def test_retry_succeeds_after_game_ended(self):
        g = self._create_game()
        body = {**self._hand(g), "client_id": "late-retry-1"}
        first = self.client.post(f"/api/games/{g['id']}/hands", json=body, headers=self.headers).get_json()
        self.client.post(f"/api/games/{g['id']}/end", headers=self.headers)
        r = self.client.post(f"/api/games/{g['id']}/hands", json=body, headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["id"], first["id"])
        # ...but a genuinely new hand is still refused
        r = self.client.post(f"/api/games/{g['id']}/hands", json={**body, "client_id": "new-one"}, headers=self.headers)
        self.assertEqual(r.status_code, 400)

    def test_invalid_client_id_rejected(self):
        g = self._create_game()
        for bad in ["", "has space", "x" * 65, 123]:
            r = self.client.post(f"/api/games/{g['id']}/hands", json={**self._hand(g), "client_id": bad}, headers=self.headers)
            self.assertEqual(r.status_code, 400, repr(bad))

    def test_hand_rejects_foreign_or_duplicate_players(self):
        g, other = self._create_game(), self._create_game()
        bad = self._hand(g); bad["entries"][2]["player_id"] = other["players"][0]["id"]
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/hands", json=bad, headers=self.headers).status_code, 400)
        dup = self._hand(g); dup["entries"][2]["player_id"] = g["players"][1]["id"]
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/hands", json=dup, headers=self.headers).status_code, 400)

    def test_login_is_rate_limited_after_failures(self):
        self.client.post("/api/auth/register", json={"name": "bruteme", "pin": "4321"})
        for _ in range(10):
            r = self.client.post("/api/auth/login", json={"name": "bruteme", "pin": "0000"})
            self.assertEqual(r.status_code, 400)
        # Even the correct PIN is refused while locked
        r = self.client.post("/api/auth/login", json={"name": "bruteme", "pin": "4321"})
        self.assertEqual(r.status_code, 429)

    def test_admin_successes_do_not_trigger_rate_limit(self):
        h = {"Authorization": "Bearer adminpass"}
        for _ in range(15):
            self.assertEqual(self.client.get("/api/admin/overview", headers=h).status_code, 200)

    def test_index_served_but_not_backend_files(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Marriage", r.data)
        r.close()
        for path in ("/backend/app.py", "/backend/marriage_calculator.db", "/.git/config", "/index.html/../backend/app.py"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_app_refuses_to_start_without_secret_key(self):
        from app import create_app
        saved = os.environ.pop("SECRET_KEY")
        try:
            with self.assertRaises(RuntimeError):
                create_app()
        finally:
            os.environ["SECRET_KEY"] = saved

    def test_ended_game_rejects_new_hands(self):
        g = self._create_game()
        # End the game
        self.client.post(f"/api/games/{g['id']}/end", headers=self.headers)
        # Try to add a hand
        r = self.client.post(f"/api/games/{g['id']}/hands", headers=self.headers, json={
            "better_game": False,
            "entries": [
                {"player_id": g["players"][0]["id"], "status":"seen","maal":10,"is_winner":True},
                {"player_id": g["players"][1]["id"], "status":"seen","maal":5,"is_winner":False},
                {"player_id": g["players"][2]["id"], "status":"seen","maal":0,"is_winner":False},
            ]
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("ended", r.get_json()["error"].lower())

    def test_resume_game_allows_hands_again(self):
        g = self._create_game()
        pid = [p["id"] for p in g["players"]]
        # End then resume
        self.client.post(f"/api/games/{g['id']}/end", headers=self.headers)
        r = self.client.post(f"/api/games/{g['id']}/resume", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["resumed"], g["id"])
        # Verify is_active is True
        fetched = self.client.get(f"/api/games/{g['id']}", headers=self.headers).get_json()
        self.assertTrue(fetched["is_active"])
        # Can now add a hand
        r = self.client.post(f"/api/games/{g['id']}/hands", headers=self.headers, json={
            "better_game": False,
            "entries": [
                {"player_id":pid[0],"status":"seen","maal":10,"is_winner":True},
                {"player_id":pid[1],"status":"seen","maal":5,"is_winner":False},
                {"player_id":pid[2],"status":"seen","maal":0,"is_winner":False},
            ]
        })
        self.assertEqual(r.status_code, 201)

    def test_resume_active_game_rejected(self):
        g = self._create_game()
        r = self.client.post(f"/api/games/{g['id']}/resume", headers=self.headers)
        self.assertEqual(r.status_code, 400)

    def test_delete_only_last_hand(self):
        g = self._create_game()
        pid = [p["id"] for p in g["players"]]
        def add_hand():
            return self.client.post(f"/api/games/{g['id']}/hands", headers=self.headers, json={
                "better_game": False,
                "entries": [
                    {"player_id":pid[0],"status":"seen","maal":10,"is_winner":True},
                    {"player_id":pid[1],"status":"seen","maal":5,"is_winner":False},
                    {"player_id":pid[2],"status":"seen","maal":0,"is_winner":False},
                ]
            }).get_json()
        h1 = add_hand()
        h2 = add_hand()
        # Can't delete first hand
        r = self.client.delete(f"/api/hands/{h1['id']}", headers=self.headers)
        self.assertEqual(r.status_code, 400)
        # Can delete last hand
        r = self.client.delete(f"/api/hands/{h2['id']}", headers=self.headers)
        self.assertEqual(r.status_code, 200)

    def test_unauthenticated_requests_rejected(self):
        r = self.client.get("/api/games")
        self.assertEqual(r.status_code, 401)

    def test_admin_overview_requires_password(self):
        r = self.client.get("/api/admin/overview",
            headers={"Authorization": "Bearer wrongpassword"})
        self.assertEqual(r.status_code, 401)

    def test_admin_overview_works(self):
        r = self.client.get("/api/admin/overview",
            headers={"Authorization": "Bearer adminpass"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn("users", data)
        self.assertIn("total_games", data)
        # Users have nested games
        for u in data["users"]:
            self.assertIn("games", u)

    def test_player_suggestions(self):
        self._create_game(["SuggestA", "SuggestB", "SuggestC"])
        r = self.client.get("/api/players/suggestions", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        names = r.get_json()
        self.assertIn("SuggestA", names)


class TestRoutesCoverage(unittest.TestCase):
    """Security, permissions and the endpoints TestRoutes doesn't exercise."""

    _n = 0

    @classmethod
    def setUpClass(cls):
        try:
            from app import create_app
        except ModuleNotFoundError:
            raise unittest.SkipTest("flask not installed — skipping route tests")
        cls.client = create_app().test_client()

    # ── helpers ─────────────────────────────────────────────────────────────
    def _user(self, prefix="u"):
        """Register a fresh user; returns (headers, user_json)."""
        TestRoutesCoverage._n += 1
        r = self.client.post("/api/auth/register", json={"name": f"{prefix}_{TestRoutesCoverage._n}", "pin": "1234"})
        data = r.get_json()
        return {"Authorization": f"Bearer {data['token']}"}, data

    def _game(self, headers, players=("A", "B", "C", "D"), **opts):
        r = self.client.post("/api/games", json={"name": "Cov", "players": list(players), **opts}, headers=headers)
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()

    def _hand_body(self, g, **extra):
        p = g["players"]
        return {"better_game": False, **extra, "entries": [
            {"player_id": p[0]["id"], "status": "seen", "maal": 10, "is_winner": True},
            {"player_id": p[1]["id"], "status": "seen", "maal": 5,  "is_winner": False},
            {"player_id": p[2]["id"], "status": "seen", "maal": 0,  "is_winner": False}]}

    def _join(self, g, owner_h, member_h, admin=False, member=None):
        code = self.client.post(f"/api/games/{g['id']}/share", headers=owner_h).get_json()["join_code"]
        self.assertEqual(self.client.post("/api/games/join", json={"code": code}, headers=member_h).status_code, 200)
        if admin:
            self.client.put(f"/api/games/{g['id']}/members/{member['id']}/admin", json={"is_admin": True}, headers=owner_h)

    # ── 1. Security ─────────────────────────────────────────────────────────
    def test_tampered_tokens_rejected(self):
        h, _ = self._user()
        token = h["Authorization"][7:]
        payload, sig = token.rsplit(".", 1)
        bad_sig = f"{payload}.{'0' if sig[0] != '0' else '1'}{sig[1:]}"
        import base64, json as _json
        forged_payload = base64.urlsafe_b64encode(_json.dumps({"uid": 1, "name": "x", "exp": 9999999999}).encode()).decode()
        for bad in (bad_sig, f"{forged_payload}.{sig}", "garbage", "", "a.b.c"):
            r = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"})
            self.assertEqual(r.status_code, 401, bad)
        self.assertEqual(self.client.get("/api/auth/me", headers={"Authorization": f"Basic {token}"}).status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)

    def test_expired_token_rejected(self):
        import routes, json as _json, base64, hmac, hashlib, time
        payload = base64.urlsafe_b64encode(_json.dumps({"uid": 1, "name": "x", "exp": int(time.time()) - 5}).encode()).decode()
        sig = hmac.new(routes._secret(), payload.encode(), hashlib.sha256).hexdigest()
        r = self.client.get("/api/auth/me", headers={"Authorization": f"Bearer {payload}.{sig}"})
        self.assertEqual(r.status_code, 401)

    def test_strangers_cannot_see_or_change_a_game(self):
        owner, _ = self._user("owner")
        stranger, _ = self._user("stranger")
        g = self._game(owner)
        hand = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand_body(g), headers=owner).get_json()
        pid = g["players"][3]["id"]
        for method, url, body in [
            ("get",    f"/api/games/{g['id']}", None),
            ("get",    f"/api/games/{g['id']}/scoreboard", None),
            ("get",    f"/api/games/{g['id']}/members", None),
            ("post",   f"/api/games/{g['id']}/share", None),
            ("get",    f"/api/hands/{hand['id']}", None),
            ("post",   f"/api/games/{g['id']}/hands", self._hand_body(g)),
            ("put",    f"/api/hands/{hand['id']}", self._hand_body(g)),
            ("delete", f"/api/hands/{hand['id']}", None),
            ("post",   f"/api/games/{g['id']}/players", {"name": "Z"}),
            ("patch",  f"/api/players/{pid}", {"is_active": False}),
            ("put",    f"/api/players/{pid}/name", {"name": "Z"}),
            ("delete", f"/api/players/{pid}", None),
            ("post",   f"/api/games/{g['id']}/end", None),
            ("patch",  f"/api/games/{g['id']}/settings", {"stake_per_point": 1}),
            ("delete", f"/api/games/{g['id']}", None),
        ]:
            r = getattr(self.client, method)(url, json=body, headers=stranger)
            self.assertEqual(r.status_code, 403, f"{method.upper()} {url}")

    def test_plain_members_can_view_but_not_change(self):
        owner, _ = self._user("owner")
        member, _ = self._user("member")
        g = self._game(owner)
        self._join(g, owner, member)
        pid = g["players"][3]["id"]
        self.assertEqual(self.client.get(f"/api/games/{g['id']}/scoreboard", headers=member).status_code, 200)
        self.assertEqual(self.client.get(f"/api/games/{g['id']}/members", headers=member).status_code, 200)
        for method, url, body in [
            ("post",   f"/api/games/{g['id']}/players", {"name": "Z"}),
            ("patch",  f"/api/players/{pid}", {"is_active": False}),
            ("put",    f"/api/players/{pid}/name", {"name": "Z"}),
            ("delete", f"/api/players/{pid}", None),
            ("post",   f"/api/games/{g['id']}/end", None),
        ]:
            r = getattr(self.client, method)(url, json=body, headers=member)
            self.assertEqual(r.status_code, 403, f"{method.upper()} {url}")

    # ── Players ─────────────────────────────────────────────────────────────
    def test_add_player(self):
        owner, _ = self._user()
        g = self._game(owner, players=("A", "B", "C", "D", "E"))
        url = f"/api/games/{g['id']}/players"
        r = self.client.post(url, json={"name": "  Fay  "}, headers=owner)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.get_json()["name"], "Fay")
        self.assertTrue(r.get_json()["is_active"])
        self.assertEqual(self.client.post(url, json={"name": "fay"}, headers=owner).status_code, 400)  # duplicate, any case
        self.assertEqual(self.client.post(url, json={"name": "  "}, headers=owner).status_code, 400)
        self.assertEqual(self.client.post(url, json={"name": "Gus"}, headers=owner).status_code, 400)  # 7th active

    def test_switch_player_on_and_off(self):
        owner, _ = self._user()
        g = self._game(owner, players=("A", "B", "C"))
        a, b, c = (p["id"] for p in g["players"])
        r = self.client.patch(f"/api/players/{c}", json={"is_active": False}, headers=owner)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["is_active"])
        # Sending the same value again is harmless (the phone may resend)
        self.assertEqual(self.client.patch(f"/api/players/{c}", json={"is_active": False}, headers=owner).status_code, 200)
        # Can't go below 2 active players
        self.assertEqual(self.client.patch(f"/api/players/{b}", json={"is_active": False}, headers=owner).status_code, 400)
        self.assertEqual(self.client.patch(f"/api/players/{c}", json={"is_active": True}, headers=owner).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/players/{c}", json={}, headers=owner).status_code, 400)
        self.assertEqual(self.client.patch("/api/players/999999", json={"is_active": True}, headers=owner).status_code, 404)

    def test_cannot_activate_a_seventh_player(self):
        owner, _ = self._user()
        g = self._game(owner, players=("A", "B", "C", "D", "E", "F"))
        f = g["players"][5]["id"]
        self.client.patch(f"/api/players/{f}", json={"is_active": False}, headers=owner)
        self.client.post(f"/api/games/{g['id']}/players", json={"name": "G"}, headers=owner)
        r = self.client.patch(f"/api/players/{f}", json={"is_active": True}, headers=owner)
        self.assertEqual(r.status_code, 400)

    def test_rename_player(self):
        owner, _ = self._user()
        g = self._game(owner)
        a, b = g["players"][0]["id"], g["players"][1]["id"]
        r = self.client.put(f"/api/players/{a}/name", json={"name": "Alice"}, headers=owner)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["name"], "Alice")
        self.assertEqual(self.client.put(f"/api/players/{a}/name", json={"name": "alice"}, headers=owner).status_code, 200)  # own name, new case
        self.assertEqual(self.client.put(f"/api/players/{b}/name", json={"name": "ALICE"}, headers=owner).status_code, 400)
        self.assertEqual(self.client.put(f"/api/players/{b}/name", json={"name": " "}, headers=owner).status_code, 400)
        self.assertEqual(self.client.put("/api/players/999999/name", json={"name": "X"}, headers=owner).status_code, 404)

    def test_delete_player(self):
        owner, _ = self._user()
        g = self._game(owner)
        self.client.post(f"/api/games/{g['id']}/hands", json=self._hand_body(g), headers=owner)
        played, unplayed = g["players"][0]["id"], g["players"][3]["id"]
        self.assertEqual(self.client.delete(f"/api/players/{played}", headers=owner).status_code, 400)
        self.assertEqual(self.client.delete(f"/api/players/{unplayed}", headers=owner).status_code, 200)
        names = [p["name"] for p in self.client.get(f"/api/games/{g['id']}", headers=owner).get_json()["players"]]
        self.assertEqual(names, ["A", "B", "C"])
        two = self._game(owner, players=("X", "Y"))
        self.assertEqual(self.client.delete(f"/api/players/{two['players'][0]['id']}", headers=owner).status_code, 400)
        self.assertEqual(self.client.delete("/api/players/999999", headers=owner).status_code, 404)

    def test_admin_member_can_manage_roster(self):
        owner, _ = self._user("owner")
        admin_h, admin = self._user("admin")
        g = self._game(owner)
        self._join(g, owner, admin_h, admin=True, member=admin)
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/players", json={"name": "New"}, headers=admin_h).status_code, 201)
        pid = g["players"][3]["id"]
        self.assertEqual(self.client.put(f"/api/players/{pid}/name", json={"name": "Dee"}, headers=admin_h).status_code, 200)
        self.assertEqual(self.client.patch(f"/api/players/{pid}", json={"is_active": False}, headers=admin_h).status_code, 200)

    # ── Settings ────────────────────────────────────────────────────────────
    def test_settings(self):
        owner, _ = self._user("owner")
        admin_h, admin = self._user("admin")
        g = self._game(owner, penalty_seen=4, penalty_unseen=12, penalty_punish=20)
        self._join(g, owner, admin_h, admin=True, member=admin)
        url = f"/api/games/{g['id']}/settings"
        r = self.client.patch(url, json={"currency": "NPR", "stake_per_point": 10, "allow_better_game": True,
                                         "duplee_bonus": 5, "penalty_seen": 99, "penalty_punish": 99}, headers=owner)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("_membership", r.get_json())
        got = self.client.get(f"/api/games/{g['id']}", headers=owner).get_json()
        self.assertEqual((got["currency"], float(got["stake_per_point"]), got["allow_better_game"], got["duplee_bonus"]),
                         ("NPR", 10.0, True, 5))
        # Points and penalty are fixed at creation
        self.assertEqual((got["penalty_seen"], got["penalty_unseen"], got["penalty_punish"]), (4, 12, 20))
        self.assertEqual(self.client.patch(url, json={"stake_per_point": 0}, headers=owner).status_code, 400)
        self.assertEqual(self.client.patch(url, json={"duplee_bonus": -1}, headers=owner).status_code, 400)
        self.assertEqual(self.client.patch(url, json={"stake_per_point": 1}, headers=admin_h).status_code, 403)

    # ── Account ─────────────────────────────────────────────────────────────
    def test_change_pin(self):
        h, user = self._user("pin")
        url = "/api/auth/change-pin"
        self.assertEqual(self.client.post(url, json={"current_pin": "0000", "new_pin": "5678"}, headers=h).status_code, 400)
        self.assertEqual(self.client.post(url, json={"current_pin": "1234", "new_pin": "12a4"}, headers=h).status_code, 400)
        self.assertEqual(self.client.post(url, json={"current_pin": "1234", "new_pin": "123"}, headers=h).status_code, 400)
        self.assertEqual(self.client.post(url, json={"current_pin": "1234", "new_pin": "5678"}, headers=h).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"name": user["name"], "pin": "5678"}).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/login", json={"name": user["name"], "pin": "1234"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"current_pin": "5678", "new_pin": "1111"}).status_code, 401)

    def test_register_validation(self):
        _, user = self._user("reg")
        url = "/api/auth/register"
        self.assertEqual(self.client.post(url, json={"name": user["name"].upper(), "pin": "1234"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"name": "   ", "pin": "1234"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"name": "newname_x", "pin": "12"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"name": "newname_x", "pin": "abcd"}).status_code, 400)

    def test_login_is_case_insensitive_and_logout_works(self):
        _, user = self._user("CaseUser")
        r = self.client.post("/api/auth/login", json={"name": user["name"].lower(), "pin": "1234"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.client.post("/api/auth/logout").get_json(), {"ok": True})

    # ── Games ───────────────────────────────────────────────────────────────
    def test_list_games_shows_owned_and_joined_newest_first(self):
        me, _ = self._user("lister")
        other, _ = self._user("other")
        first = self._game(me)
        joined = self._game(other)
        self._join(joined, other, me)
        unrelated = self._game(other)
        latest = self._game(me)
        games = self.client.get("/api/games", headers=me).get_json()
        ids = [x["id"] for x in games]
        self.assertEqual(ids, [latest["id"], joined["id"], first["id"]])
        self.assertNotIn(unrelated["id"], ids)
        owner_flags = {x["id"]: x["is_owner"] for x in games}
        self.assertEqual(owner_flags, {latest["id"]: True, joined["id"]: False, first["id"]: True})

    def test_delete_game(self):
        owner, _ = self._user("owner")
        admin_h, admin = self._user("admin")
        g = self._game(owner)
        self._join(g, owner, admin_h, admin=True, member=admin)
        self.client.post(f"/api/games/{g['id']}/hands", json=self._hand_body(g), headers=owner)
        self.assertEqual(self.client.delete(f"/api/games/{g['id']}", headers=admin_h).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/games/{g['id']}", headers=owner).status_code, 200)
        self.assertEqual(self.client.get(f"/api/games/{g['id']}", headers=owner).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/games/{g['id']}", headers=owner).status_code, 404)

    def test_leave_game(self):
        owner, _ = self._user("owner")
        member, _ = self._user("member")
        g = self._game(owner)
        self._join(g, owner, member)
        self.assertEqual(self.client.delete(f"/api/games/{g['id']}/leave", headers=owner).status_code, 400)
        self.assertEqual(self.client.delete(f"/api/games/{g['id']}/leave", headers=member).status_code, 200)
        self.assertEqual(self.client.get(f"/api/games/{g['id']}", headers=member).status_code, 403)
        self.assertEqual(self.client.delete("/api/games/999999/leave", headers=member).status_code, 404)

    def test_join_errors_and_rejoin(self):
        owner, _ = self._user("owner")
        member, _ = self._user("member")
        g = self._game(owner)
        code = self.client.post(f"/api/games/{g['id']}/share", headers=owner).get_json()["join_code"]
        self.assertEqual(self.client.post("/api/games/join", json={"code": ""}, headers=member).status_code, 400)
        self.assertEqual(self.client.post("/api/games/join", json={"code": "ZZZZZ"}, headers=member).status_code, 400)
        self.assertEqual(self.client.post("/api/games/join", json={"code": code}, headers=owner).status_code, 400)
        r1 = self.client.post("/api/games/join", json={"code": code.lower()}, headers=member)
        r2 = self.client.post("/api/games/join", json={"code": code}, headers=member)  # already a member: fine
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual(r1.get_json()["can_edit"], False)
        self.assertNotIn("_membership", r1.get_json())
        members = self.client.get(f"/api/games/{g['id']}/members", headers=owner).get_json()
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["is_admin"], False)
        # The share code stays the same
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/share", headers=owner).get_json()["join_code"], code)

    def test_set_admin_errors(self):
        owner, _ = self._user("owner")
        _, stranger = self._user("stranger")
        g = self._game(owner)
        url = f"/api/games/{g['id']}/members/{stranger['id']}/admin"
        self.assertEqual(self.client.put(url, json={}, headers=owner).status_code, 400)
        self.assertEqual(self.client.put(url, json={"is_admin": True}, headers=owner).status_code, 400)  # not a member

    def test_create_game_validation(self):
        h, _ = self._user()
        base = {"name": "V", "players": ["A", "B", "C"]}
        for bad in ({**base, "name": "  "}, {**base, "players": "A,B"}, {**base, "players": ["A", 2]},
                    {**base, "players": ["A"]}, {**base, "players": ["A", "a"]}, {**base, "stake_per_point": 0},
                    {**base, "penalty_seen": -1}, {**base, "penalty_punish": -1}, {**base, "duplee_bonus": -1}):
            self.assertEqual(self.client.post("/api/games", json=bad, headers=h).status_code, 400, bad)
        g = self.client.post("/api/games", json=base, headers=h).get_json()
        self.assertEqual((g["penalty_seen"], g["penalty_unseen"], g["penalty_punish"]), (3, 10, 15))
        self.assertTrue(g["is_owner"] and g["can_edit"])

    def test_end_game_twice_rejected(self):
        h, _ = self._user()
        g = self._game(h)
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/end", headers=h).status_code, 200)
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/end", headers=h).status_code, 400)

    # ── Hands ───────────────────────────────────────────────────────────────
    def test_hand_entry_validation(self):
        h, _ = self._user()
        g = self._game(h)
        url = f"/api/games/{g['id']}/hands"
        good = self._hand_body(g)
        def with_entry0(**changes):
            body = self._hand_body(g); body["entries"][0] = {**body["entries"][0], **changes}; return body
        missing = self._hand_body(g); del missing["entries"][0]["maal"]
        two_winners = self._hand_body(g); two_winners["entries"][1]["is_winner"] = True
        for bad in ({"entries": "nope"}, {"entries": ["nope"]}, missing,
                    with_entry0(status="blind"), with_entry0(maal=-1), with_entry0(maal=True),
                    with_entry0(maal="10"), two_winners):
            r = self.client.post(url, json=bad, headers=h)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("error", r.get_json())
        self.assertEqual(self.client.post(url, json=good, headers=h).status_code, 201)

    def test_penalized_hand_through_the_api(self):
        h, _ = self._user()
        g = self._game(h, players=("A", "B", "C"))
        body = self._hand_body(g)
        body["entries"][2].update(status="unseen")
        body["entries"][1]["is_punished"] = True
        r = self.client.post(f"/api/games/{g['id']}/hands", json=body, headers=h)
        self.assertEqual(r.status_code, 201)
        e = {x["player_id"]: x for x in r.get_json()["entries"]}
        b = e[g["players"][1]["id"]]
        self.assertEqual((b["status"], b["maal"], b["is_punished"], b["points"]), ("unseen", 0, True, -35))
        self.assertEqual(e[g["players"][0]["id"]]["points"], 55)
        board = self.client.get(f"/api/games/{g['id']}/scoreboard", headers=h).get_json()
        self.assertTrue(board["hands"][0]["entries"][1]["is_punished"])
        winner_penalized = self._hand_body(g); winner_penalized["entries"][0]["is_punished"] = True
        self.assertEqual(self.client.post(f"/api/games/{g['id']}/hands", json=winner_penalized, headers=h).status_code, 400)

    def test_get_single_hand(self):
        owner, _ = self._user("owner")
        member, _ = self._user("member")
        g = self._game(owner)
        self._join(g, owner, member)
        hand = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand_body(g), headers=owner).get_json()
        r = self.client.get(f"/api/hands/{hand['id']}", headers=member)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["entries"]), 3)
        self.assertEqual(self.client.get("/api/hands/999999", headers=owner).status_code, 404)
        self.assertEqual(self.client.put("/api/hands/999999", json=self._hand_body(g), headers=owner).status_code, 404)
        self.assertEqual(self.client.delete("/api/hands/999999", headers=owner).status_code, 404)

    def test_cannot_edit_hands_in_an_ended_game(self):
        h, _ = self._user()
        g = self._game(h)
        hand = self.client.post(f"/api/games/{g['id']}/hands", json=self._hand_body(g), headers=h).get_json()
        self.client.post(f"/api/games/{g['id']}/end", headers=h)
        self.assertEqual(self.client.put(f"/api/hands/{hand['id']}", json=self._hand_body(g), headers=h).status_code, 400)

    # ── Admin panel ─────────────────────────────────────────────────────────
    def test_admin_game_views(self):
        h, _ = self._user()
        g = self._game(h)
        admin = {"Authorization": "Bearer adminpass"}
        r = self.client.get(f"/api/admin/game/{g['id']}", headers=admin)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["is_owner"])
        self.assertEqual(self.client.get(f"/api/admin/game/{g['id']}/scoreboard", headers=admin).status_code, 200)
        self.assertEqual(self.client.get("/api/admin/game/999999", headers=admin).status_code, 404)
        self.assertEqual(self.client.get("/api/admin/game/999999/scoreboard", headers=admin).status_code, 404)
        self.assertEqual(self.client.get(f"/api/admin/game/{g['id']}", headers=h).status_code, 401)  # user token isn't the admin password

    def test_admin_disabled_without_password(self):
        saved = os.environ.pop("ADMIN_PASSWORD")
        try:
            r = self.client.get("/api/admin/overview", headers={"Authorization": "Bearer adminpass"})
            self.assertEqual(r.status_code, 503)
        finally:
            os.environ["ADMIN_PASSWORD"] = saved

    def test_is_admin_flag_for_configured_admin_user(self):
        r = self.client.post("/api/auth/register", json={"name": "Admin", "pin": "1234"})
        if r.status_code == 400:  # already registered by an earlier run in this DB
            r = self.client.post("/api/auth/login", json={"name": "admin", "pin": "1234"})
        self.assertTrue(r.get_json()["is_admin"])
        h = {"Authorization": f"Bearer {r.get_json()['token']}"}
        self.assertTrue(self.client.get("/api/auth/me", headers=h).get_json()["is_admin"])


# ════════════════════════════════════════════════════════════════════════════
# 5. FRONTEND — HTML structure and JS integrity
# ════════════════════════════════════════════════════════════════════════════
class TestFrontend(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(__file__), "../index.html")
        with open(path, encoding="utf-8") as f:
            cls.html = f.read()
        # Extract JS
        import re
        m = re.search(r'<script>(.*?)</script>', cls.html, re.DOTALL)
        cls.js = m.group(1) if m else ""

    def test_js_syntax(self):
        """Regression: missing function headers cause SyntaxError that silently kills all JS."""
        import shutil, subprocess, tempfile
        if shutil.which("node"):
            with tempfile.NamedTemporaryFile(mode="w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(self.js); fname = f.name
            r = subprocess.run(["node", "--check", fname], capture_output=True, text=True)
            os.unlink(fname)
            self.assertEqual(r.returncode, 0, f"JS syntax error:\n{r.stderr}")
            return
        # Fallback: V8 via `pip install mini-racer` — parse only, nothing is executed
        try:
            from py_mini_racer import MiniRacer
        except ImportError:
            self.skipTest("Neither node nor mini-racer is installed")
        try:
            MiniRacer().eval("new Function(" + json.dumps(self.js) + "); 0")
        except Exception as exc:
            self.fail(f"JS syntax error:\n{exc}")

    def test_required_dom_ids_present(self):
        """Regression: refactors have dropped required element IDs."""
        required_ids = [
            # Auth
            "screen-auth", "login-name", "login-pin", "login-error",
            "reg-name", "reg-pin", "reg-pin2", "reg-error",
            "tab-login", "tab-register",
            # Home
            "screen-home", "game-list",
            # New game
            "screen-new-game", "new-game-name",
            "player-names-section", "player-inputs",
            "suggestion-pills", "suggestion-pill-list",
            "new-game-error",
            # Game options
            "currency-select", "stake-input",
            "penalty-seen-input", "penalty-unseen-input",
            "allow-better-game-switch", "allow-better-game-label",
            # Game screen
            "screen-game", "game-breadcrumb-bar", "game-title-text",
            "player-roster", "add-player-section", "new-player-name",
            "add-hand-btn", "end-game-btn", "resume-game-header-btn", "share-btn", "game-settings-btn",
            "game-settings-overlay", "gs-currency", "gs-stake", "gs-better-game-switch", "gs-better-game-label",
            "scoreboard-full", "scoreboard-condensed",
            "score-thead", "score-tbody", "score-tfoot",
            "scoreboard-empty", "settlement-panel",
            # Add hand
            "screen-add-hand", "hand-entries",
            "better-game-toggle", "add-hand-error", "add-hand-success",
            # Dialogs
            "loading-overlay", "dialog-overlay",
            "end-game-confirm-overlay",
            "admin-dialog-overlay", "admin-pw-input",
            "join-dialog-overlay", "join-code-input",
            "share-dialog-overlay",
            # Admin
            "screen-admin", "admin-user-list",
            # Theme / user
            "user-badge-wrap", "theme-btn", "change-pin-overlay", "change-pin-current", "change-pin-new", "change-pin-confirm", "change-pin-error",
        ]
        import re
        found_ids = set(re.findall(r'id="([^"]+)"', self.html))
        for eid in required_ids:
            self.assertIn(eid, found_ids, f'Missing required id="{eid}"')

    def test_no_duplicate_ids(self):
        """Duplicate IDs break getElementById."""
        import re
        ids = re.findall(r'id="([^"]+)"', self.html)
        # Exclude JS template literal IDs like pname-${i}
        ids = [eid for eid in ids if '${' not in eid]
        seen = {}
        for eid in ids:
            seen[eid] = seen.get(eid, 0) + 1
        dupes = {k: v for k, v in seen.items() if v > 1}
        self.assertEqual(dupes, {}, f"Duplicate IDs found: {dupes}")

    def test_required_js_functions_present(self):
        """Regression: refactors have renamed or deleted functions called from HTML."""
        required_fns = [
            # Auth
            "doLogin", "doRegister", "doLogout", "switchAuthTab",
            # Navigation
            "showScreen", "openGame", "goToCurrentGame",
            # New game
            "addPlayerRow", "removePlayerRow", "createGame", "setCurrency",
            "toggleGameOptions", "toggleAllowBetterGame",
            "pickSuggestionPill", "loadPlayerSuggestions",
            # Game
            "renderPlayerRoster", "renderScoreboard",
            "refreshScoreboard", "_refreshGameView",
            "togglePlayerActive", "startRenamePlayer",
            "doDeletePlayer", "addPlayer",
            # Hand
            "showAddHand", "finalizeHand", "setWinner", "setStatus", "setMaal",
            "toggleBetterGame", "editLastHand",
            # Share/join
            "showShareDialog", "closeShareDialog", "shareInvite",
            "showJoinDialog", "closeJoinDialog", "doJoinGame",
            # End/resume game
            "showEndGame", "closeEndGameConfirm", "confirmEndGame",
            "renderSettlementPanel", "doResumeGame",
            # Admin
            "openAdminDialog", "submitAdminPassword", "loadAdminScreen",
            "renderAdminScreen", "toggleAdminUser", "adminOpenGame",
            # Scoreboard
            "toggleScoreboardCollapse", "renderCondensedScoreboard",
            # Utilities
            "loading", "showError", "showSuccess", "apiFetch",
            "esc", "fmtDate", "ptsClass", "applyTheme", "toggleTheme",
            # Delete/leave
            "promptDelete", "confirmDelete", "promptLeave",
            "showChangePinDialog", "closeChangePinDialog", "doChangePin",
            "showGameSettings", "closeGameSettings", "saveGameSettings", "toggleGsBetterGame",
            "toggleUserMenu", "closeUserMenu",
        ]
        import re
        defined = set(re.findall(r'function\s+(\w+)\s*\(', self.js))
        for fn in required_fns:
            self.assertIn(fn, defined, f'Required function "{fn}" not defined in JS')

    def test_all_onclick_functions_defined(self):
        """Every function called via onclick/onchange must be defined."""
        import re
        called = set(re.findall(r'on(?:click|change|input|keydown)="([a-zA-Z_]\w*)\(', self.html))
        defined = set(re.findall(r'function\s+(\w+)\s*\(', self.js))
        missing = called - defined
        self.assertEqual(missing, set(), f"onclick/onchange calls to undefined functions: {missing}")

    def test_loading_overlay_starts_hidden(self):
        self.assertIn('id="loading-overlay"', self.html)
        # Should not have 'visible' class on the loading overlay element
        import re
        m = re.search(r'id="loading-overlay"[^>]*class="([^"]*)"', self.html)
        if m:
            self.assertNotIn("visible", m.group(1))

    def test_screens_defined(self):
        for screen in ["screen-auth", "screen-home", "screen-new-game",
                       "screen-game", "screen-add-hand", "screen-admin"]:
            self.assertIn(f'id="{screen}"', self.html, f'Screen "{screen}" missing')

    def test_api_url_configured(self):
        self.assertIn("marriagecalculator-production.up.railway.app", self.js)


# ════════════════════════════════════════════════════════════════════════════
# 6. FRONTEND LOGIC — the page's own JavaScript, run in V8
# ════════════════════════════════════════════════════════════════════════════
# Functions are lifted out of index.html and run with small fakes standing in
# for the browser (localStorage, timers, apiFetch). Needs `pip install mini-racer`;
# skipped otherwise.

def _load_page_js():
    import re
    with open(os.path.join(os.path.dirname(__file__), "../index.html"), encoding="utf-8") as f:
        return re.search(r"<script>(.*?)</script>", f.read(), re.S).group(1)


def _extract(js, name):
    """Source of a top-level function (or const) from the page script."""
    import re
    one_line = re.search(r"^(?:async )?function %s\(.*\}\s*$" % name, js, re.M)
    if one_line:
        return one_line.group(0)
    const = re.search(r"^const %s\b.*;\s*$" % name, js, re.M)
    if const:
        return const.group(0)
    m = re.search(r"^((?:async )?function %s\(.*?\n\})" % name, js, re.S | re.M)
    if not m:
        raise AssertionError(f"function {name} not found in index.html")
    return m.group(1)


class TestFrontendLogic(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        try:
            from py_mini_racer import MiniRacer  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("mini-racer not installed — skipping frontend logic tests")
        cls.js = _load_page_js()

    def _ctx(self, names, prelude=""):
        from py_mini_racer import MiniRacer
        ctx = MiniRacer()
        ctx.eval(prelude + "\n" + "\n".join(_extract(self.js, n) for n in names))
        return ctx

    # ── Scoring: the phone must agree with the server ───────────────────────
    def _parity_cases(self):
        import random
        rnd = random.Random(1234)
        cases = [
            # (entries [(status, maal, winner, punished)], better, seen, unseen, bonus, punish)
            ([("seen", 10, True, False), ("seen", 5, False, False), ("unseen", 0, False, False)], False, 3, 10, 0, 15),
            ([("duplee", 10, True, False), ("seen", 5, False, True), ("unseen", 7, False, False)], False, 3, 10, 5, 15),
            ([("seen", 12, True, False), ("duplee", 4, False, True), ("seen", 3, False, False)], True, 3, 10, 0, 15),
            ([("seen", 9, True, False), ("seen", 2, False, False)], False, 3, 10, 0, 15),
            ([("duplee", 20, True, False), ("duplee", 8, False, False), ("unseen", 30, False, False),
              ("seen", 0, False, True), ("seen", 6, False, False), ("seen", 1, False, False)], True, 4, 12, 5, 20),
            ([("seen", 10, True, False), ("seen", 5, False, True), ("unseen", 0, False, False)], False, 5, 20, 0, 0),
        ]
        for _ in range(60):
            n = rnd.randint(2, 6)
            winner = rnd.randrange(n)
            entries = []
            for i in range(n):
                status = rnd.choice(["seen", "duplee"] if i == winner else ["seen", "unseen", "duplee"])
                entries.append((status, rnd.randint(0, 30), i == winner, i != winner and rnd.random() < 0.2))
            cases.append((entries, rnd.random() < 0.3, rnd.randint(0, 5), rnd.randint(5, 15),
                          rnd.choice([0, 5]), rnd.choice([0, 15, 20])))
        return cases

    def test_phone_scoring_matches_server(self):
        import json as _json
        from hand_model import compute_points
        ctx = self._ctx(["_computePointsLocally"])
        for entries, better, seen, unseen, bonus, punish in self._parity_cases():
            rows = [{"player_id": i + 1, "status": s, "maal": m, "is_winner": w, "is_punished": p}
                    for i, (s, m, w, p) in enumerate(entries)]
            server = [e["points"] for e in compute_points(rows, better_game=better, penalty_seen=seen,
                      penalty_unseen=unseen, duplee_bonus=bonus, penalty_punish=punish)]
            phone = ctx.eval(f"_computePointsLocally({_json.dumps(rows)}, {_json.dumps(better)}, "
                             f"{seen}, {unseen}, {bonus}, {punish}).map(e => e.points)")
            self.assertEqual(list(phone), server, f"phone and server disagree for {rows}")

    # ── Settlement ──────────────────────────────────────────────────────────
    def _settle(self, totals, stake):
        import json as _json
        ctx = self._ctx(["_computeSettlements"])
        players = [{"id": pid, "name": f"P{pid}"} for pid in totals]
        totals_js = _json.dumps({str(k): v for k, v in totals.items()})
        return _json.loads(ctx.eval(f"JSON.stringify(_computeSettlements({_json.dumps(players)}, {totals_js}, {stake}))"))

    def test_settlement_transfers_balance_everyone(self):
        for totals, stake in [({1: 120, 2: -45, 3: -75}, 10), ({1: 7, 2: -3, 3: -4}, 0.25),
                              ({1: 33, 2: 17, 3: -21, 4: -29}, 0.1), ({1: 1, 2: 1, 3: -1, 4: -1, 5: 0}, 0.33)]:
            transfers = self._settle(totals, stake)
            net = {f"P{p}": 0.0 for p in totals}
            for t in transfers:
                self.assertGreater(t["amount"], 0)
                net[t["from"]] -= t["amount"]
                net[t["to"]] += t["amount"]
            for p, pts in totals.items():
                self.assertAlmostEqual(net[f"P{p}"], pts * stake, places=6, msg=f"{totals} @ {stake}")
            self.assertLessEqual(len(transfers), len(totals) - 1)
            # Only debtors pay, only creditors receive
            for t in transfers:
                self.assertLess(totals[int(t["from"][1:])], 0)
                self.assertGreater(totals[int(t["to"][1:])], 0)

    def test_settlement_nobody_owes_when_even(self):
        self.assertEqual(self._settle({1: 0, 2: 0, 3: 0}, 1), [])

    # ── Offline outbox ──────────────────────────────────────────────────────
    _OUTBOX_FNS = ["_loadOutbox", "_saveOutbox", "_myOps", "_pendingOpsFor", "_removeOp", "_isHandOp",
                   "_newClientId", "_isTransient", "_withPending", "_setBoard", "_applySavedHand",
                   "_flushOutbox", "_sendOp", "_describeOp", "_undoRosterOp",
                   "togglePlayerActive", "doRenamePlayer", "_queuePlayerChange", "_applyPendingPlayerChanges"]

    _OUTBOX_FAKES = r"""
        var store = {};
        var localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } };
        var STORAGE_OUTBOX = 'mc-outbox', MIN_PLAYERS = 2, MAX_PLAYERS = 6;
        var currentUser = { id: 7 }, _adminMode = false;
        var _flushing = false, _retryTimer = null, _retryDelay = 0, _inFlightOpId = null;
        var timers = [], errors = [], calls = [], responses = [];
        function setTimeout(fn, ms) { timers.push(ms); return 1; }
        function clearTimeout() {}
        function _renderSyncStatus() {} function _rerenderCurrentGame() {}
        function renderPlayerRoster() {} function renderScoreboard() {}
        function _canEditGame() { return true; }
        function showError(id, m) { errors.push(m); } function alert(m) { errors.push(m); }
        function _showSyncError(m) { errors.push(m); }
        async function apiFetch(url, opts) {
          calls.push((opts && opts.method || 'GET') + ' ' + url + (opts && opts.body ? ' ' + opts.body : ''));
          if (!responses.length) { const e = new Error('no scripted response'); throw e; }  // looks like a network error
          const r = responses.shift();
          if (r.fail) { const e = new Error(r.msg || 'failed'); if (r.status) e.status = r.status; throw e; }
          return r.body;
        }
        var crypto = { randomUUID: (() => { let n = 0; return () => 'uuid' + (++n); })() }, window = { crypto };
        var currentGame = { id: 1, _serverBoard: { hands: [], totals: {} }, _lastBoard: { hands: [], totals: {} },
          players: [{ id: 1, name: 'Ram', is_active: true }, { id: 2, name: 'Shyam', is_active: true },
                    { id: 3, name: 'Hari', is_active: false }] };
    """

    def _outbox(self):
        ctx = self._ctx(self._OUTBOX_FNS, self._OUTBOX_FAKES)
        ctx.eval("var _outbox = _loadOutbox();")
        return ctx

    def _q(self, ctx, js):
        import json as _json
        return _json.loads(ctx.eval(f"JSON.stringify({js})"))

    def _flush(self, ctx):
        ctx.eval("_flushOutbox()").get()

    def _add_hand_op(self, ctx, op_id, points=(5, -5)):
        ctx.eval(f"""_outbox.push({{ id: '{op_id}', userId: 7, gameId: 1, kind: 'add', handNumber: 1,
            payload: {{ better_game: false, entries: [] }}, betterGame: false,
            entries: [{{ player_id: 1, points: {points[0]} }}, {{ player_id: 2, points: {points[1]} }}] }}); _saveOutbox();""")

    def test_network_error_keeps_hand_and_backs_off(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1")
        ctx.eval("responses = [{ fail: true }]")
        self._flush(ctx)
        ctx.eval("responses = [{ fail: true, status: 503 }]")
        self._flush(ctx)
        self.assertEqual(self._q(ctx, "_myOps().map(o => o.id)"), ["h1"])
        self.assertEqual(self._q(ctx, "timers"), [2000, 4000])
        self.assertEqual(self._q(ctx, "errors"), [])
        self.assertEqual(len(self._q(ctx, "JSON.parse(store['mc-outbox'])")), 1)  # still on the device

    def test_hands_sent_in_order_with_client_id(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1"); self._add_hand_op(ctx, "h2")
        # Both saves succeed; the follow-up scoreboard refresh then fails (no scripted reply)
        ctx.eval("""responses = [{ body: { id: 101, hand_number: 1, entries: [{ player_id: 1, points: 5 }] } },
                                 { body: { id: 102, hand_number: 2, entries: [{ player_id: 1, points: -2 }] } }]""")
        self._flush(ctx)
        calls = self._q(ctx, "calls")
        self.assertIn('"client_id":"h1"', calls[0])
        self.assertIn('"client_id":"h2"', calls[1])
        self.assertEqual(self._q(ctx, "_myOps().length"), 0)
        # The server's replies were folded in, so the saved hands still show without the refresh
        self.assertEqual(self._q(ctx, "currentGame._serverBoard.hands.map(h => h.client_id)"), ["h1", "h2"])
        self.assertEqual(self._q(ctx, "currentGame._serverBoard.totals"), {"1": 3})

    def test_rejected_hand_is_dropped_with_message(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1")
        ctx.eval("responses = [{ fail: true, status: 400, msg: 'This game has ended.' }]")
        self._flush(ctx)
        self.assertEqual(self._q(ctx, "_myOps().length"), 0)
        self.assertEqual(self._q(ctx, "errors"), ["Hand 1 wasn't saved: This game has ended."])

    def test_expired_login_keeps_hand(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1")
        ctx.eval("responses = [{ fail: true, status: 401 }]")
        self._flush(ctx)
        self.assertEqual(self._q(ctx, "_myOps().map(o => o.id)"), ["h1"])
        self.assertEqual(self._q(ctx, "timers"), [])  # waits for sign-in rather than retrying
        self.assertIn("Sign in again", self._q(ctx, "errors")[0])

    def test_lost_reply_is_detected_from_scoreboard(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1")
        ctx.eval("_setBoard({ hands: [{ id: 9, hand_number: 1, client_id: 'h1', entries: [] }], totals: {} })")
        self.assertEqual(self._q(ctx, "_myOps().length"), 0)
        self.assertEqual(self._q(ctx, "calls"), [])  # never resent

    def test_outbox_survives_reload(self):
        ctx = self._outbox()
        self._add_hand_op(ctx, "h1")
        ctx.eval("_outbox = []; _outbox = _loadOutbox();")  # what a page reload does
        self.assertEqual(self._q(ctx, "_myOps().map(o => o.id)"), ["h1"])

    def test_pending_hands_merged_into_scoreboard(self):
        ctx = self._outbox()
        ctx.eval("""
          _outbox.push({ id: 'e1', userId: 7, gameId: 1, kind: 'edit', handId: 11, handNumber: 1, betterGame: false,
                         entries: [{ player_id: 1, points: 4 }, { player_id: 2, points: -4 }] });
          _outbox.push({ id: 'a1', userId: 7, gameId: 1, kind: 'add', betterGame: false,
                         entries: [{ player_id: 1, points: -6 }, { player_id: 2, points: 6 }] });
          _outbox.push({ id: 'x1', userId: 99, gameId: 1, kind: 'add', entries: [{ player_id: 1, points: 100 }] });
          _outbox.push({ id: 'r1', userId: 7, gameId: 1, kind: 'player-active', playerId: 3, value: true });
          var merged = _withPending(1, { hands: [{ id: 11, hand_number: 1, entries:
              [{ player_id: 1, points: 10 }, { player_id: 2, points: -10 }] }], totals: { 1: 10, 2: -10 } });
        """)
        self.assertEqual(self._q(ctx, "merged.hands.map(h => [h.hand_number, !!h._pending])"), [[1, True], [2, True]])
        self.assertEqual(self._q(ctx, "merged.totals"), {"1": -2, "2": 2})  # edit replaced hand 1; other user + roster ops ignored

    def test_switching_a_player_is_queued_and_coalesced(self):
        ctx = self._outbox()
        ctx.eval("responses = []")                 # offline: every send fails like a network error
        ctx.eval("togglePlayerActive(3, false)")   # Hari on
        self._flush(ctx)
        ctx.eval("togglePlayerActive(3, true)")    # ...and off again before it synced
        self._flush(ctx)
        self.assertEqual(self._q(ctx, "currentGame.players[2].is_active"), False)
        self.assertEqual(self._q(ctx, "_myOps().map(o => [o.kind, o.playerId, o.value])"), [["player-active", 3, False]])

    def test_switch_respects_player_limits(self):
        ctx = self._outbox()
        ctx.eval("currentGame.players[1].is_active = false")  # only Ram active... plus nobody else
        ctx.eval("currentGame.players[2].is_active = true")   # Ram + Hari active = 2
        ctx.eval("togglePlayerActive(1, true)")               # would leave 1 active
        self.assertEqual(self._q(ctx, "currentGame.players[0].is_active"), True)
        self.assertEqual(self._q(ctx, "_myOps().length"), 0)
        self.assertEqual(len(self._q(ctx, "errors")), 1)

    def test_rejected_rename_is_undone(self):
        ctx = self._outbox()
        ctx.eval("responses = []")                 # first attempt: no connection
        ctx.eval("doRenamePlayer(2, 'Shyamu')")
        self.assertEqual(self._q(ctx, "currentGame.players[1].name"), "Shyamu")  # shown immediately
        ctx.eval("responses = [{ fail: true, status: 400, msg: 'Name taken' }]")
        self._flush(ctx)
        self.assertEqual(self._q(ctx, "currentGame.players[1].name"), "Shyam")
        self.assertEqual(self._q(ctx, "errors"), ["Renaming Shyam to Shyamu wasn't saved: Name taken"])

    def test_rename_to_existing_name_is_refused_locally(self):
        ctx = self._outbox()
        ctx.eval("doRenamePlayer(2, 'ram')")
        self.assertEqual(self._q(ctx, "currentGame.players[1].name"), "Shyam")
        self.assertEqual(self._q(ctx, "_myOps().length"), 0)

    def test_waiting_roster_changes_reapplied_on_reload(self):
        ctx = self._outbox()
        ctx.eval("""
          _outbox.push({ id: 'r1', userId: 7, gameId: 1, kind: 'player-active', playerId: 3, value: true });
          _outbox.push({ id: 'r2', userId: 7, gameId: 1, kind: 'player-rename', playerId: 2, value: 'Shyamu' });
          var fresh = { id: 1, players: [{ id: 1, name: 'Ram', is_active: true },
                                         { id: 2, name: 'Shyam', is_active: true },
                                         { id: 3, name: 'Hari', is_active: false }] };
          _applyPendingPlayerChanges(fresh);
        """)
        self.assertEqual(self._q(ctx, "fresh.players.map(p => [p.name, p.is_active])"),
                         [["Ram", True], ["Shyamu", True], ["Hari", True]])

    # ── Adding / deleting players ───────────────────────────────────────────
    _ROSTER_FAKES = r"""
        var els = { 'new-player-name': { value: '' } };
        var document = { getElementById: id => els[id] || null };
        var navigator = { onLine: true };
        function loading() {} function confirm() { return true; }
    """

    def _roster(self):
        ctx = self._ctx(self._OUTBOX_FNS + ["_refreshGameView", "_refreshAfterRosterChange",
                                            "_needsConnectionMsg", "addPlayer", "doDeletePlayer", "_playerName"],
                        self._OUTBOX_FAKES + self._ROSTER_FAKES)
        ctx.eval("var _outbox = _loadOutbox();")
        return ctx

    def test_added_player_not_reported_as_failed_when_refresh_fails(self):
        ctx = self._roster()
        # The add succeeds; the scoreboard refresh after it gets no reply
        ctx.eval("els['new-player-name'].value = 'Gita'; responses = [{ body: { id: 4, name: 'Gita' } }]")
        ctx.eval("addPlayer()").get()
        self.assertEqual(self._q(ctx, "errors"), [])
        self.assertEqual(self._q(ctx, "currentGame.players.map(p => p.name)"), ["Ram", "Shyam", "Hari", "Gita"])
        self.assertEqual(self._q(ctx, "els['new-player-name'].value"), "")

    def test_failed_add_player_says_it_needs_a_connection(self):
        ctx = self._roster()
        ctx.eval("els['new-player-name'].value = 'Gita'; responses = []")  # no connection
        ctx.eval("addPlayer()").get()
        self.assertEqual(self._q(ctx, "errors"), ["Adding a player needs a connection. Try again when you're back online."])
        self.assertEqual(len(self._q(ctx, "currentGame.players")), 3)
        self.assertEqual(self._q(ctx, "els['new-player-name'].value"), "Gita")  # kept so they can retry

    def test_deleted_player_not_reported_as_failed_when_refresh_fails(self):
        ctx = self._roster()
        ctx.eval("responses = [{ body: { ok: true } }]")
        ctx.eval("doDeletePlayer(3)").get()
        self.assertEqual(self._q(ctx, "errors"), [])
        self.assertEqual(self._q(ctx, "currentGame.players.map(p => p.id)"), [1, 2])

    # ── Invite-link hint on the sign-in screen ──────────────────────────────
    def test_join_hint_shown_only_while_an_invite_is_waiting(self):
        ctx = self._ctx(["esc", "_renderJoinHint"], r"""
            var STORAGE_PENDING_JOIN = 'mc-pending-join', ss = {};
            var sessionStorage = { getItem: k => ss[k] ?? null };
            var hint = { hidden: true, innerHTML: '' };
            var document = { getElementById: id => id === 'join-hint' ? hint : null };
        """)
        ctx.eval("_renderJoinHint()")
        self.assertTrue(self._q(ctx, "hint.hidden"))
        ctx.eval("ss['mc-pending-join'] = 'AB12C'; _renderJoinHint()")
        self.assertFalse(self._q(ctx, "hint.hidden"))
        self.assertIn("AB12C", self._q(ctx, "hint.innerHTML"))
        ctx.eval("delete ss['mc-pending-join']; _renderJoinHint()")   # joined
        self.assertTrue(self._q(ctx, "hint.hidden"))
        self.assertEqual(self._q(ctx, "hint.innerHTML"), "")

    # ── Add Hand: live points preview ───────────────────────────────────────
    def test_points_preview_matches_saved_scoring(self):
        from hand_model import compute_points
        ctx = self._ctx(["fmtPts", "ptsClass", "_computePointsLocally", "_scoreHandEntries", "_updatePointsPreview"], r"""
            var els = { 'hand-preview-hint': { textContent: '' } };
            for (let i = 0; i < 3; i++) els['pts-prev-' + i] = { textContent: '', className: '' };
            var document = { getElementById: id => els[id] || null };
            var isBetterGame = false;
            var currentGame = { penalty_seen: 3, penalty_unseen: 10, duplee_bonus: 0, penalty_punish: 15 };
            var handEntries = [
              { player_id: 1, status: 'seen',   maal: 10,   is_winner: false },
              { player_id: 2, status: 'seen',   maal: null, is_winner: false },
              { player_id: 3, status: 'unseen', maal: null, is_winner: false, is_punished: true }];
        """)
        ctx.eval("_updatePointsPreview()")
        self.assertEqual(self._q(ctx, "els['pts-prev-0'].textContent"), "")          # no winner yet
        self.assertIn("winner", self._q(ctx, "els['hand-preview-hint'].textContent"))
        ctx.eval("handEntries[0].is_winner = true; isBetterGame = true; _updatePointsPreview()")
        rows = [{"player_id": 1, "status": "seen", "maal": 10, "is_winner": True, "is_punished": False},
                {"player_id": 2, "status": "seen", "maal": 0, "is_winner": False, "is_punished": False},
                {"player_id": 3, "status": "unseen", "maal": 0, "is_winner": False, "is_punished": True}]
        expected = [f"{p:+d}" if p else "0" for p in
                    (e["points"] for e in compute_points(rows, better_game=True, penalty_punish=15))]
        self.assertEqual(self._q(ctx, "[0,1,2].map(i => els['pts-prev-' + i].textContent)"), expected)
        self.assertEqual(self._q(ctx, "els['hand-preview-hint'].textContent"), "")
        self.assertIn("pts-pos", self._q(ctx, "els['pts-prev-0'].className"))

    # ── New game form ───────────────────────────────────────────────────────
    _NEW_GAME_FAKES = r"""
        var MIN_PLAYERS = 2, MAX_PLAYERS = 6;
        var els = { 'new-game-name': { value: '' } };
        var rows = [];
        var document = {
          getElementById: id => els[id] || null,
          querySelectorAll: sel => sel === '#player-inputs input' ? rows : [] };
        function setRows(names) { rows = names.map(v => ({ value: v })); }
    """

    def test_create_game_says_what_is_missing(self):
        ctx = self._ctx(["_playerNameValues", "_createGameBlocker"], self._NEW_GAME_FAKES)
        check = lambda: self._q(ctx, "_createGameBlocker()")
        ctx.eval("setRows(['Ram', 'Shyam'])")
        self.assertEqual(check(), "Add a game name.")
        ctx.eval("els['new-game-name'].value = 'Friday'; setRows(['Ram', ''])")
        self.assertEqual(check(), "Name player 2.")
        ctx.eval("setRows(['Ram', 'Shyam', ''])")
        self.assertEqual(check(), "Name player 3, or remove that row.")
        ctx.eval("setRows(['Ram', 'ram '])")
        self.assertEqual(check(), '"ram" is listed twice.')
        ctx.eval("setRows(['Ram', 'Shyam'])")
        self.assertEqual(check(), "")

    def test_last_game_settings_are_remembered(self):
        ctx = self._ctx(["_loadLastSettings", "_saveLastSettings"], r"""
            var store = {};
            var localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } };
            var STORAGE_LAST_SETTINGS = 'mc-last-settings';
            var DEFAULT_SETTINGS = { currency: 'USD', stake: 0.25, seen: 3, unseen: 10, punish: 15, duplee: 0, betterGame: false };
        """)
        self.assertEqual(self._q(ctx, "_loadLastSettings().currency"), "USD")     # first time: defaults
        ctx.eval("_saveLastSettings({ currency: 'NPR', stake: 10, seen: 5, unseen: 12, punish: 20, duplee: 5, betterGame: true })")
        self.assertEqual(self._q(ctx, "_loadLastSettings()"),
                         {"currency": "NPR", "stake": 10, "seen": 5, "unseen": 12, "punish": 20, "duplee": 5, "betterGame": True})
        ctx.eval("store['mc-last-settings'] = '{broken'")                         # corrupt storage
        self.assertEqual(self._q(ctx, "_loadLastSettings().stake"), 0.25)
        ctx.eval("localStorage.getItem = () => { throw new Error('blocked'); }")  # storage blocked
        self.assertEqual(self._q(ctx, "_loadLastSettings().punish"), 15)

    # ── Live refresh ────────────────────────────────────────────────────────
    def _live(self):
        ctx = self._ctx(self._OUTBOX_FNS + ["_liveRefresh"], self._OUTBOX_FAKES + r"""
            var draws = 0, toasts = [];
            function renderScoreboard() { draws++; } function _applyGameStateUI() {}
            function showToast(m) { toasts.push(m); }
            var document = { getElementById: () => ({ textContent: '' }) };
            currentGame.is_active = true; currentGame.can_edit = true; currentGame.name = 'G';
            function serverGame(extra) {
              return Object.assign({ id: 1, name: 'G', is_active: true, can_edit: true,
                players: JSON.parse(JSON.stringify(currentGame.players)) }, extra || {});
            }
        """)
        ctx.eval("var _outbox = _loadOutbox();")
        return ctx

    def test_live_refresh_skips_redraw_when_nothing_changed(self):
        ctx = self._live()
        ctx.eval("responses = [{ body: serverGame() }, { body: { hands: [], totals: {} } }]")
        ctx.eval("_liveRefresh()").get()
        self.assertEqual(self._q(ctx, "draws"), 0)

    def test_live_refresh_shows_other_phones_changes(self):
        ctx = self._live()
        hand = "{ id: 5, hand_number: 1, client_id: 'z', entries: [{ player_id: 1, points: 7 }] }"
        ctx.eval(f"""responses = [{{ body: serverGame({{ is_active: false }}) }},
                                  {{ body: {{ hands: [{hand}], totals: {{ 1: 7 }} }} }}]""")
        ctx.eval("_liveRefresh()").get()
        self.assertEqual(self._q(ctx, "draws"), 1)
        self.assertEqual(self._q(ctx, "currentGame._lastBoard.hands.length"), 1)
        self.assertEqual(self._q(ctx, "toasts"), ["This game has been ended."])

    def test_live_refresh_keeps_this_phones_unsynced_rename(self):
        ctx = self._live()
        ctx.eval("_outbox.push({ id: 'r1', userId: 7, gameId: 1, kind: 'player-rename', playerId: 2, value: 'Shyamu' })")
        ctx.eval("responses = [{ body: serverGame() }, { body: { hands: [], totals: {} } }]")  # server: still 'Shyam'
        ctx.eval("_liveRefresh()").get()
        self.assertEqual(self._q(ctx, "currentGame.players[1].name"), "Shyamu")

    # ── Hand entry rules ────────────────────────────────────────────────────
    _HAND_FAKES = r"""
        var SUITS = ['♠','♥','♦','♣','♠','♥'], SUIT_RED = [false, true, true, false, false, true];
        var hostEl = { innerHTML: '' };
        var document = { getElementById: id => id === 'hand-entries' ? hostEl : { classList: { remove() {} } } };
        function _checkHandReady() {} function _updatePointsPreview() {}
        var currentGame = { penalty_punish: 15, duplee_bonus: 5 };
        var _showPenalties = true;
        var handEntries = [
          { player_id: 1, name: 'Ram',      status: 'unseen', maal: null, is_winner: false },
          { player_id: 2, name: '<b>Hari</b>', status: 'seen', maal: 4,   is_winner: false },
          { player_id: 3, name: 'Gita',     status: 'seen',   maal: 2,    is_winner: false }];
    """

    def _hand(self):
        return self._ctx(["esc", "renderHandEntries", "setWinner", "setStatus", "togglePunish"], self._HAND_FAKES)

    def test_winner_cannot_be_unseen_or_penalized(self):
        ctx = self._hand()
        ctx.eval("togglePunish(0); setWinner(0)")          # penalized+unseen player picked as winner
        self.assertEqual(self._q(ctx, "[handEntries[0].status, !!handEntries[0].is_punished]"), ["seen", False])
        ctx.eval("setStatus(0, 'unseen'); togglePunish(0)")  # both refused for the winner
        self.assertEqual(self._q(ctx, "[handEntries[0].status, !!handEntries[0].is_punished]"), ["seen", False])
        ctx.eval("setWinner(2)")                             # moving the win clears the old winner
        self.assertEqual(self._q(ctx, "handEntries.map(e => e.is_winner)"), [False, False, True])

    def test_penalty_forces_unseen_and_choosing_a_status_lifts_it(self):
        ctx = self._hand()
        ctx.eval("togglePunish(1)")
        self.assertEqual(self._q(ctx, "[handEntries[1].status, handEntries[1].maal, handEntries[1].is_punished]"),
                         ["unseen", None, True])
        ctx.eval("setStatus(1, 'seen')")
        self.assertEqual(self._q(ctx, "[handEntries[1].status, handEntries[1].is_punished]"), ["seen", False])
        ctx.eval("togglePunish(2); togglePunish(2)")         # second tap removes it
        self.assertFalse(self._q(ctx, "handEntries[2].is_punished"))

    def test_hand_cards_show_the_right_controls(self):
        ctx = self._hand()
        ctx.eval("setWinner(2); handEntries[2].status = 'duplee'; togglePunish(1)")
        cards = self._q(ctx, "hostEl.innerHTML.split('entry-card ').slice(1)")
        self.assertEqual(len(cards), 3)
        self.assertIn("🚩 Penalty", cards[0])                 # plain player: labelled button
        self.assertIn('disabled style="opacity:.35', cards[0])  # unseen: maal box disabled
        self.assertIn("🚩 −15", cards[1])                     # penalized player shows the cost
        self.assertIn("&lt;b&gt;Hari&lt;/b&gt;", cards[1])    # names are escaped
        self.assertNotIn("punish-btn", cards[2])             # winner has no penalty button
        self.assertIn("+5 bonus", cards[2])                  # duplee winner sees the bonus

    def test_penalty_buttons_only_shown_in_penalty_mode(self):
        ctx = self._ctx(["esc", "renderHandEntries", "togglePunish", "togglePenaltyMode", "_setPenaltyMode"],
                        self._HAND_FAKES.replace("var _showPenalties = true;", "") + r"""
            var sw = { on: false, classList: { toggle(c, v) { sw.on = v; } }, setAttribute() {} };
            var _origGet = document.getElementById;
            document.getElementById = id => id === 'penalty-mode-switch' ? sw : _origGet(id);
        """)
        ctx.eval("_setPenaltyMode(false)")
        self.assertNotIn("punish-btn", self._q(ctx, "hostEl.innerHTML"))     # off: no flags at all
        ctx.eval("togglePenaltyMode()")
        self.assertEqual(self._q(ctx, "[_showPenalties, sw.on]"), [True, True])
        self.assertEqual(self._q(ctx, "(hostEl.innerHTML.match(/punish-btn/g) || []).length"), 3)
        ctx.eval("togglePunish(1); togglePenaltyMode()")                     # switching off clears penalties
        self.assertEqual(self._q(ctx, "[_showPenalties, handEntries[1].is_punished]"), [False, False])
        self.assertNotIn("punish-btn", self._q(ctx, "hostEl.innerHTML"))

    # ── Who sees which game controls ────────────────────────────────────────
    _PERM_IDS = ["add-hand-btn", "end-game-btn", "resume-game-header-btn", "add-player-section",
                 "game-settings-btn", "share-btn"]

    def _visible(self, game, admin_mode=False):
        import json as _json
        ctx = self._ctx(["applyGamePermissions"], f"""
            var els = {{}};
            {_json.dumps(self._PERM_IDS)}.forEach(id => els[id] = {{ style: {{ display: '' }} }});
            var document = {{ getElementById: id => els[id] || null }};
            var rosterEditable = null;
            function renderPlayerRoster(p, canEdit) {{ rosterEditable = canEdit; }}
            var _adminMode = {_json.dumps(admin_mode)};
            var currentGame = Object.assign({{ players: [] }}, {_json.dumps(game)});
            applyGamePermissions();
        """)
        shown = self._q(ctx, f"{_json.dumps(self._PERM_IDS)}.filter(id => els[id].style.display !== 'none')")
        return set(shown), self._q(ctx, "rosterEditable")

    def test_owner_sees_everything_while_active(self):
        shown, roster = self._visible({"is_active": True, "can_edit": True, "is_owner": True})
        self.assertEqual(shown, {"add-hand-btn", "end-game-btn", "add-player-section", "game-settings-btn", "share-btn"})
        self.assertTrue(roster)

    def test_admin_member_can_play_but_not_change_settings(self):
        shown, roster = self._visible({"is_active": True, "can_edit": True, "is_owner": False})
        self.assertEqual(shown, {"add-hand-btn", "end-game-btn", "add-player-section", "share-btn"})
        self.assertTrue(roster)

    def test_plain_member_only_views_and_shares(self):
        shown, roster = self._visible({"is_active": True, "can_edit": False, "is_owner": False})
        self.assertEqual(shown, {"share-btn"})
        self.assertFalse(roster)

    def test_ended_game_offers_only_resume(self):
        shown, roster = self._visible({"is_active": False, "can_edit": True, "is_owner": True})
        self.assertEqual(shown, {"resume-game-header-btn"})
        self.assertFalse(roster)

    def test_site_admin_view_is_read_only(self):
        shown, roster = self._visible({"is_active": True, "can_edit": True, "is_owner": True}, admin_mode=True)
        self.assertEqual(shown, set())
        self.assertFalse(roster)

    # ── "Waiting to sync" bar ───────────────────────────────────────────────
    def _sync_bar(self, ops, online=True, flushing=False, retrying=False):
        import json as _json
        ctx = self._ctx(["_myOps", "_pendingOpsFor", "_isHandOp", "_renderSyncStatus"], f"""
            var bar = {{ hidden: true, innerHTML: 'stale' }};
            var document = {{ getElementById: id => id === 'sync-status' ? bar : null }};
            var navigator = {{ onLine: {_json.dumps(online)} }};
            var currentUser = {{ id: 7 }}, currentGame = {{ id: 1 }}, _adminMode = false;
            var _flushing = {_json.dumps(flushing)}, _retryTimer = {_json.dumps(retrying or None)};
            var _outbox = {_json.dumps(ops)};
        """)
        ctx.eval("_renderSyncStatus()")
        return self._q(ctx, "bar")

    _ADD = {"id": "a", "userId": 7, "gameId": 1, "kind": "add"}
    _REN = {"id": "r", "userId": 7, "gameId": 1, "kind": "player-rename"}

    def test_sync_bar_hidden_and_emptied_when_nothing_is_waiting(self):
        other = {**self._ADD, "userId": 99}                  # someone else's op on a shared phone
        self.assertEqual(self._sync_bar([other]), {"hidden": True, "innerHTML": ""})

    def test_sync_bar_messages(self):
        bar = self._sync_bar([self._ADD, self._REN], online=False)
        self.assertFalse(bar["hidden"])
        self.assertIn("Offline — 1 hand and 1 player change saved on this device", bar["innerHTML"])
        bar = self._sync_bar([self._ADD, {**self._ADD, "id": "b"}], flushing=True)
        self.assertIn("Syncing 2 hands", bar["innerHTML"])
        self.assertNotIn("Retry now", bar["innerHTML"])       # no retry button mid-sync
        bar = self._sync_bar([self._ADD], retrying=True)
        self.assertIn("weak connection, retrying", bar["innerHTML"])
        self.assertIn("Retry now", bar["innerHTML"])

    # ── Edit from the saved-hand message ────────────────────────────────────
    def _edit_by_number(self, hands, n, can_edit=True):
        import json as _json
        ctx = self._ctx(["_editHandByNumber"], f"""
            var edited = null, toasts = [];
            function editLastHand(id) {{ edited = id; }} function showToast(m) {{ toasts.push(m); }}
            function _canEditGame() {{ return {_json.dumps(can_edit)}; }}
            var currentGame = {{ _lastBoard: {{ hands: {_json.dumps(hands)} }} }};
            _editHandByNumber({n});
        """)
        return self._q(ctx, "[edited, toasts]")

    def test_edit_from_saved_message(self):
        synced  = [{"id": 10, "hand_number": 1}, {"id": 11, "hand_number": 2}]
        pending = [{"id": 10, "hand_number": 1}, {"id": "opt-x", "hand_number": 2}]
        self.assertEqual(self._edit_by_number(synced, 2), [11, []])
        self.assertEqual(self._edit_by_number(pending, 2)[1], ["Still syncing — Edit will work once the hand is saved."])
        self.assertEqual(self._edit_by_number(synced, 1)[1], ["Only the latest hand can be edited."])
        self.assertEqual(self._edit_by_number(synced, 2, can_edit=False)[1], ["Only the latest hand can be edited."])

    # ── New game player rows ────────────────────────────────────────────────
    _ROWS_FAKES = r"""
        var MIN_PLAYERS = 2, MAX_PLAYERS = 6, SUITS = ['♠','♥','♦','♣','♠','♥'];
        var selectedPlayerCount = 0, focused = null, _playerSuggestions = ['Ram', 'Sita'];
        var inputs = [], addBtn = { hidden: false };
        var unesc = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
        var container = {
          set innerHTML(h) {
            this._h = h;
            inputs = [...h.matchAll(/id="(pname-\d+)"[^>]*value="([^"]*)"/g)]
              .map(m => ({ id: m[1], value: unesc(m[2]), focus() { focused = this.id; } }));
          },
          get innerHTML() { return this._h; } };
        var document = {
          getElementById: id => id === 'player-inputs' ? container : id === 'add-player-row-btn' ? addBtn
                              : inputs.find(i => i.id === id) || null,
          querySelectorAll: sel => sel === '#player-inputs input' ? inputs : [] };
        function refreshSuggestionPills() {} function _checkCreateGameReady() {}
        var names = () => inputs.map(i => i.value);
    """

    def _rows(self):
        ctx = self._ctx(["esc", "_playerNameValues", "_renderPlayerInputs", "addPlayerRow", "removePlayerRow",
                         "pickSuggestionPill"], self._ROWS_FAKES)
        ctx.eval("_renderPlayerInputs(['', ''])")
        return ctx

    def test_new_game_starts_with_two_rows_that_cannot_be_removed(self):
        ctx = self._rows()
        self.assertEqual(self._q(ctx, "names()"), ["", ""])
        self.assertNotIn("player-row-remove", self._q(ctx, "container.innerHTML"))
        ctx.eval("removePlayerRow(0)")
        self.assertEqual(self._q(ctx, "inputs.length"), 2)

    def test_add_player_rows_up_to_six(self):
        ctx = self._rows()
        ctx.eval("addPlayerRow()")
        self.assertEqual(self._q(ctx, "[inputs.length, focused, selectedPlayerCount]"), [3, "pname-2", 3])
        self.assertIn("player-row-remove", self._q(ctx, "container.innerHTML"))
        ctx.eval("addPlayerRow(); addPlayerRow(); addPlayerRow(); addPlayerRow()")   # tries a 7th
        self.assertEqual(self._q(ctx, "[inputs.length, addBtn.hidden]"), [6, True])

    def test_removing_a_row_keeps_the_other_names_in_order(self):
        ctx = self._rows()
        ctx.eval("""addPlayerRow(); inputs[0].value = "O'Neil"; inputs[1].value = 'X'; inputs[2].value = 'A "B" <c>';
                    removePlayerRow(1)""")
        self.assertEqual(self._q(ctx, "names()"), ["O'Neil", 'A "B" <c>'])   # quotes survive the redraw

    def test_suggestion_fills_next_empty_row_then_adds_one(self):
        ctx = self._rows()
        ctx.eval("inputs[0].value = 'Hari'; pickSuggestionPill(0)")
        self.assertEqual(self._q(ctx, "names()"), ["Hari", "Ram"])
        ctx.eval("pickSuggestionPill(0)")                     # Ram already listed: ignored
        self.assertEqual(self._q(ctx, "names()"), ["Hari", "Ram"])
        ctx.eval("pickSuggestionPill(1)")                     # all full: adds a row
        self.assertEqual(self._q(ctx, "names()"), ["Hari", "Ram", "Sita"])

    # ── Enter / Go key ──────────────────────────────────────────────────────
    def test_enter_moves_to_next_empty_box_then_submits(self):
        ctx = self._ctx(["_onEnter"], r"""
            var submitted = 0, focused = null;
            function box(id) { return { id, value: '', handlers: [], focus() { focused = id; },
                                        addEventListener(t, f) { this.handlers.push(f); } }; }
            var els = { a: box('a'), b: box('b') };
            var document = { getElementById: id => els[id] || null };
            function press(id) { els[id].handlers.forEach(f => f({ key: 'Enter', preventDefault() {} })); }
            _onEnter(['a', 'b'], () => submitted++);
        """)
        ctx.eval("els.a.value = 'Ram'; press('a')")
        self.assertEqual(self._q(ctx, "[focused, submitted]"), ["b", 0])
        ctx.eval("els.b.value = '1234'; press('b')")
        self.assertEqual(self._q(ctx, "submitted"), 1)
        ctx.eval("press('a')")                                # both filled: Enter anywhere submits
        self.assertEqual(self._q(ctx, "submitted"), 2)

    # ── Invite links ────────────────────────────────────────────────────────
    _URL_FAKES = r"""
        class URLSearchParams {
          constructor(s) { this.m = new Map(); s.replace(/^\?/, '').split('&').filter(Boolean)
            .forEach(p => { const [k, v = ''] = p.split('='); this.m.set(decodeURIComponent(k), decodeURIComponent(v)); }); }
          get(k) { return this.m.has(k) ? this.m.get(k) : null; } has(k) { return this.m.has(k); }
          delete(k) { this.m.delete(k); } toString() { return [...this.m].map(([k, v]) => k + '=' + v).join('&'); } }
        var ss = {}, newUrl = null;
        var sessionStorage = { getItem: k => ss[k] ?? null, setItem: (k, v) => { ss[k] = v; }, removeItem: k => { delete ss[k]; } };
        var history = { replaceState: (a, b, u) => { newUrl = u; } };
        var STORAGE_PENDING_JOIN = 'mc-pending-join';
    """

    def _capture(self, search):
        import json as _json
        ctx = self._ctx(["_captureJoinParam"], self._URL_FAKES +
                        f"var location = {{ search: {_json.dumps(search)}, pathname: '/app', hash: '' }}; _captureJoinParam();")
        return self._q(ctx, "[ss['mc-pending-join'] ?? null, newUrl]")

    def test_invite_code_is_captured_and_removed_from_the_address(self):
        self.assertEqual(self._capture("?join=ab12c"), ["AB12C", "/app"])
        self.assertEqual(self._capture("?join=bad!!&x=1"), [None, "/app?x=1"])   # invalid code ignored, still removed
        self.assertEqual(self._capture("?x=1"), [None, None])                   # nothing to do

    def _consume(self, response):
        import json as _json
        ctx = self._ctx(["_consumePendingJoin"], self._URL_FAKES + f"""
            ss['mc-pending-join'] = 'AB12C';
            var opened = null, dialog = false, errs = [], codeBox = {{ value: '' }};
            function _renderJoinHint() {{}} function openGame(id) {{ opened = id; }}
            function showJoinDialog() {{ dialog = true; }} function showError(id, m) {{ errs.push(m); }}
            var document = {{ getElementById: id => id === 'join-code-input' ? codeBox : null }};
            async function apiFetch() {{ const r = {_json.dumps(response)}; if (r.fail) throw new Error(r.msg); return r.body; }}
        """)
        ctx.eval("_consumePendingJoin()").get()
        return self._q(ctx, "{ opened, dialog, errs, code: codeBox.value, left: ss['mc-pending-join'] ?? null }")

    def test_pending_invite_joins_and_opens_the_game(self):
        r = self._consume({"body": {"id": 42}})
        self.assertEqual((r["opened"], r["dialog"], r["left"]), (42, False, None))

    def test_failed_invite_opens_join_dialog_prefilled(self):
        r = self._consume({"fail": True, "msg": "You own this game."})
        self.assertEqual((r["opened"], r["dialog"], r["code"], r["errs"], r["left"]),
                         (None, True, "AB12C", ["You own this game."], None))

    # ── Signing back in on page load ────────────────────────────────────────
    def _restore(self, response):
        import json as _json
        ctx = self._ctx(["_restoreSession"], f"""
            var store = {{ 'mc-token': 't' }}, STORAGE_TOKEN = 'mc-token';
            var localStorage = {{ removeItem: k => {{ delete store[k]; }} }};
            var currentUser = null, screen = null, calls = [], errs = [], listeners = [];
            function renderUserBadge() {{}} function showScreen(s) {{ screen = s; }}
            function _consumePendingJoin() {{ calls.push('join'); }} function _flushOutbox() {{ calls.push('flush'); }}
            function _renderJoinHint() {{ calls.push('hint'); }} function showError(id, m) {{ errs.push(m); }}
            var window = {{ addEventListener: (t) => listeners.push(t) }};
            async function apiFetch() {{
              const r = {_json.dumps(response)};
              if (r.status !== undefined || r.network) {{ const e = new Error('x'); if (r.status) e.status = r.status; throw e; }}
              return r.body; }}
        """)
        ctx.eval("_restoreSession()").get()
        return self._q(ctx, "{ token: store['mc-token'] ?? null, user: currentUser, screen, calls, errs, listeners }")

    def test_valid_saved_login_goes_home_and_resumes(self):
        r = self._restore({"body": {"id": 7, "name": "Ram", "is_admin": False}})
        self.assertEqual((r["user"]["name"], r["screen"], r["calls"]), ("Ram", "screen-home", ["join", "flush"]))

    def test_expired_login_is_forgotten_and_invite_hint_shown(self):
        r = self._restore({"status": 401})
        self.assertEqual((r["token"], r["calls"], r["listeners"]), (None, ["hint"], []))

    def test_no_connection_keeps_login_and_retries_when_online(self):
        r = self._restore({"network": True})
        self.assertEqual((r["token"], r["listeners"]), ("t", ["online"]))
        self.assertIn("Can't reach the server", r["errs"][0])

    # ── Shared result and money formatting ──────────────────────────────────
    def _result_text(self, totals, stake):
        import json as _json
        ctx = self._ctx(["fmtPts", "currencySymbol", "_computeSettlements", "_settlementData", "_settlementText"], f"""
            var CURRENCY_SYMBOLS = {{ NPR: 'Rs' }};
            var currentGame = {{ name: 'Dashain', currency: 'NPR', stake_per_point: {stake},
              players: [{{ id: 1, name: 'Ram' }}, {{ id: 2, name: 'Sita' }}, {{ id: 3, name: 'Hari' }}],
              _lastBoard: {{ hands: [{{}}, {{}}], totals: {_json.dumps(totals)} }} }};
        """)
        return self._q(ctx, "_settlementText()").split("\n")

    def test_shared_result_text_with_stake(self):
        lines = self._result_text({"1": -30, "2": 50, "3": -20}, 0.5)
        self.assertEqual(lines[0], "🃏 Dashain — final result (2 hands)")
        self.assertEqual(lines[1], "🏆 Sita wins with +50 pts")
        self.assertEqual(lines[4:7], ["1. Sita: +50 (Rs25.00)", "2. Hari: -20 (-Rs10.00)", "3. Ram: -30 (-Rs15.00)"])
        self.assertIn("Settle up:", lines)
        self.assertIn("• Ram pays Sita Rs15.00", lines)
        self.assertIn("• Hari pays Sita Rs10.00", lines)

    def test_shared_result_text_without_stake_has_no_money(self):
        lines = self._result_text({"1": 5, "2": -5, "3": 0}, 0)
        self.assertNotIn("Settle up:", lines)
        self.assertFalse(any("Rs" in l for l in lines))

    def test_total_cells_show_money_with_sign(self):
        ctx = self._ctx(["fmtPts", "ptsClass", "currencySymbol", "totalCells"], """
            var CURRENCY_SYMBOLS = { NPR: 'Rs' };
            var currentGame = { stake_per_point: 0.25, currency: 'NPR' };
        """)
        html = self._q(ctx, "totalCells([{ id: 1 }, { id: 2 }], { 1: -10, 2: 10 }, 'td')")
        self.assertIn("-10", html); self.assertIn("-Rs2.50", html)
        self.assertIn("+10", html); self.assertIn(">Rs2.50", html)

    # ── Share menu / copy fallback ──────────────────────────────────────────
    def _share(self, share_mode, clipboard_ok=True):
        import json as _json
        ctx = self._ctx(["_shareOrCopy"], f"""
            var copied = null, prompted = null, shared = 0, label = {{ textContent: 'Share' }};
            var btn = {{ querySelector: () => label }};
            var mode = {_json.dumps(share_mode)};
            var navigator = {{
              share: mode === 'none' ? undefined : async () => {{
                shared++;
                if (mode === 'cancel') {{ const e = new Error('c'); e.name = 'AbortError'; throw e; }}
                if (mode === 'denied') {{ const e = new Error('d'); e.name = 'NotAllowedError'; throw e; }} }},
              clipboard: {{ writeText: async t => {{ if (!{_json.dumps(clipboard_ok)}) throw new Error('no'); copied = t; }} }} }};
            function setTimeout() {{}} function prompt(m, t) {{ prompted = t; }}
        """)
        ctx.eval("_shareOrCopy({ text: 'hi' }, btn, 'COPY')").get()
        return self._q(ctx, "{ shared, copied, prompted, label: label.textContent }")

    def test_share_menu_used_when_available(self):
        self.assertEqual(self._share("ok"), {"shared": 1, "copied": None, "prompted": None, "label": "Share"})

    def test_closing_the_share_menu_does_not_copy(self):
        self.assertEqual(self._share("cancel")["copied"], None)

    def test_copy_fallback(self):
        r = self._share("none")
        self.assertEqual((r["copied"], r["label"]), ("COPY", "Copied!"))
        self.assertEqual(self._share("denied")["copied"], "COPY")        # share refused: copy instead
        self.assertEqual(self._share("none", clipboard_ok=False)["prompted"], "COPY")  # last resort


# ════════════════════════════════════════════════════════════════════════════
# Run
# ════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    import atexit
    atexit.register(lambda: os.path.exists(_tmp) and os.unlink(_tmp))
    unittest.main(verbosity=2)
