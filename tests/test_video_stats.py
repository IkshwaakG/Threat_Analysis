import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from goodgame.serving.bigquery_repository import BigQueryServingRepository
from goodgame.video_stats import player_snapshots
from goodgame.web import app


def attempt(identifier, minute, kind="shot_on_target", **extra):
    return {"id": identifier, "player_id": 5, "minute": minute,
            "semantic_type": kind, "source_kind": "event", **extra}


class VideoStatsTests(unittest.TestCase):
    def test_order_halftime_precision_and_missing_xg(self):
        stats = player_snapshots([
            attempt(3, 46, "shot"),
            attempt(2, 45, "goal", extra_minute=3, related_player_id=7, detail={"xg": .7}),
            attempt(1, 20, detail={"xg": "0.1"}),
        ])
        self.assertEqual([(s["half"], s["match_seconds"], s["player_id"]) for s in stats],
                         [(1, 1200, 5), (1, 2880, 5), (1, 2880, 7), (2, 2760, 5)])
        self.assertEqual((stats[0]["shots"], stats[0]["goals"], stats[0]["xg"]), (1, 0, .1))
        self.assertEqual(stats[1]["xg"], .8)
        self.assertEqual(stats[2]["assists"], 1)
        self.assertEqual(stats[3]["shots"], 3)
        self.assertIsNone(stats[3]["xg"])
        self.assertIsNone(stats[3]["on_target"])

    def test_replays_duplicate_rows_and_decisions_do_not_inflate_counts(self):
        rows = [
            attempt(1, 30), attempt(1, 30), attempt(2, 30),
            attempt(3, 30, source_kind="timeline"),
            attempt(4, 30, source_kind="video"),
            attempt(5, 30, "goal_disallowed"),
            attempt(6, 30, "goal", original_type="Own Goal"),
            attempt(7, 30, "goal", commentary_text="Goal ruled out"),
            attempt(8, None), attempt(9, 100), attempt(10, 30, player_id=None),
            attempt(11, 31, "blocked_shot", commentary_id=42),
            attempt(12, 31, "blocked_shot", commentary_id=42, source_kind="timeline"),
        ]
        self.assertEqual([row["shots"] for row in player_snapshots(rows)], [2, 3])

    def test_only_identified_defenders_get_credit(self):
        stats = player_snapshots([
            attempt(1, 1, spatial={"outcome_kind": "save", "outcome_actor_id": 9},
                    commentary_text="Shot saved by the goalkeeper"),
            attempt(2, 2, "blocked_shot", spatial={"outcome_kind": "block", "outcome_actor_id": 4}),
            attempt(3, 3, spatial={"outcome_kind": "save"}),
        ])
        self.assertEqual([r["player_id"] for r in stats], [5, 9, 5, 4, 5])
        self.assertEqual((stats[1]["saves"], stats[1]["shots"], stats[3]["blocks"]), (1, 0, 1))

    def test_game_endpoint_uses_one_query_and_ignores_final_totals(self):
        repo = BigQueryServingRepository(client=Mock())
        clock = [{"half": 1, "match_start_seconds": 80, "video_start_seconds": 1,
                  "video_end_seconds": 5, "source": "manual", "tracks": []}]
        rows = [
            ("fixture", {"id": 8}),
            ("team", {"id": 1, "location": "home", "name": "Home"}),
            ("team", {"id": 2, "location": "away", "name": "Away"}),
            ("player", {"player_id": 5, "name": "Forward", "team_location": "home"}),
            ("player_stat", {"player_id": 5, "name": "Shots", "value": 98}),
            ("event", {"id": 1, "player_id": 5, "team_id": 1, "minute": 1, "type": "Goal",
                       "raw_event": {"xg": .45}}),
            ("video_reference", {"video_id": "edit", "provider": "youtube", "clock_segments": clock}),
        ]
        repo._query = Mock(return_value=[{"row_kind": k, "payload": v} for k, v in rows])
        with patch("goodgame.web._repository", return_value=repo):
            response = TestClient(app).get("/api/games/8")
        repo._query.assert_called_once()
        self.assertIn("JSON_QUERY(TO_JSON(v), '$.clock_segments')", repo._query.call_args.args[0])
        self.assertEqual(response.status_code, 200)
        game = response.json()
        self.assertEqual(game["video_reference"]["clock_segments"], clock)
        self.assertEqual(game["selectable_events"], [])
        self.assertEqual(game["video_player_stats"], [{
            "player_id": 5, "half": 1, "match_seconds": 60,
            "shots": 1, "on_target": 1, "goals": 1, "assists": 0, "xg": .45, "saves": 0, "blocks": 0,
        }])
