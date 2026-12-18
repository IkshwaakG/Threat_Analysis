import unittest
from goodgame.tracked_replay import bind_replays


def fixture():
    clip = {"score": [1, 0], "player_ids": ["11", "22"],
            "frames": [[0, 89, 33, .11, 89, 33, 104, 34], [.6, 104, 34, .9, 90, 33, 104, 34]],
            "events": [{"t": 0, "player": "11", "type": "Shot", "xg": .35},
                       {"t": .6, "player": "22", "type": "Save"}]}
    return {"home_team": {"name": "East"}, "away_team": {"name": "West"},
            "players": [{"player_id": 22, "team_location": "away", "name": "Keeper",
                         "position_id": 24, "height": 190, "jersey_number": 1},
                        {"player_id": 11, "team_location": "home", "name": "Forward",
                         "position_id": 27, "jersey_number": 9}],
            "video_reference": {"clock_segments": [{
                "half": 2, "match_start_seconds": 4000, "video_start_seconds": 5,
                "video_end_seconds": 6, "replay": clip, "tracks": []}]}}


class TestReplay(unittest.TestCase):
    def test_bind_in_tracking_order(self):
        g = fixture()
        bind_replays(g)
        clip = g["video_reference"]["clock_segments"][0]["replay"]
        self.assertEqual(clip["players"][0]["name"], "Forward")
        self.assertEqual(clip["players"][1]["heightCm"], 190)
        self.assertEqual(clip["players"][1]["position"], "GK")
        self.assertEqual(clip["attacks"][0]["until"], .6)
        self.assertEqual(clip["start"], 4000)
        self.assertNotIn("player_ids", clip)

    def test_competition_context_survives_export(self):
        g = fixture()
        g["fixture"] = {"season_name": "2025/26", "competition_name": "Cup", "country": "France"}
        bind_replays(g)
        clip = g["video_reference"]["clock_segments"][0]["replay"]
        self.assertEqual((clip["season"], clip["league"], clip["country"]), ("2025/26", "Cup", "France"))

    def test_stale_or_malformed_replay_does_not_invalidate_clock(self):
        bind_replays({})
        for invalid in [{"player_ids": ["11", "23"]}, {"frames": [[], []]},
                        {"events": [{"player": "11", "t": 2}]}]:
            g = fixture()
            segment = g["video_reference"]["clock_segments"][0]
            segment["replay"].update(invalid)
            bind_replays(g)
            self.assertIn("replay", segment)
            self.assertNotIn("replay", g["video_reference"]["clock_segments"][0])
            self.assertEqual(segment["match_start_seconds"], 4000)
