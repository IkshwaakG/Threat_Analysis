import unittest
from unittest.mock import Mock

from goodgame.serving.bigquery_repository import BigQueryServingRepository


class AnalysisFiltersTest(unittest.TestCase):
    def test_old_and_new_leagues_share_one_listing(self):
        db = BigQueryServingRepository(client=Mock())
        rows = [{"id": 9, "name": "Division", "country": "Spain"}, {"id": 7, "name": "Cup"}]
        db._query = Mock(return_value=rows)
        self.assertEqual(db.list_competitions(), rows)
        db._query.assert_called_once()
        self.assertIn("$.country_name", db._query.call_args.args[0])

    def test_transfer_retains_both_clubs(self):
        db = BigQueryServingRepository(client=Mock())
        rows = [{"id": 8, "name": "Test", "club_ids": [10, 20]}]
        db._query = Mock(return_value=rows)
        self.assertEqual(db.list_players(42, 15), rows)
        db._query.assert_called_once()
        sql, params = db._query.call_args.args
        self.assertIn("ARRAY_AGG(DISTINCT fl.team_id", sql)
        self.assertEqual([p.value for p in params], [42, 15])
