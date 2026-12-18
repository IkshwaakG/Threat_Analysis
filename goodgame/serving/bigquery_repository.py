"""BigQuery read models optimized for frontend serving.

Each public method executes exactly one BigQuery query job. The query may
return multiple row kinds; Python assembles those rows into the API response.
This avoids N+1/nested BigQuery calls while keeping football_core normalized.
"""

from __future__ import annotations

import json
import os
from typing import Any

from google.cloud import bigquery


PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "gg-football-data")
CORE_DATASET = os.environ.get("BIGQUERY_CORE_DATASET", "football_core")
BQ_LOCATION = os.environ.get("BIGQUERY_LOCATION", "US")
BQ_MAX_BYTES_BILLED = int(
    os.environ.get("GOODGAME_BIGQUERY_MAX_BYTES_BILLED", "1000000000")
)
BQ_QUERY_TIMEOUT_SECONDS = float(
    os.environ.get("GOODGAME_BIGQUERY_TIMEOUT_SECONDS", "20")
)


def _payload(row: Any) -> dict[str, Any]:
    value = row["payload"]
    if isinstance(value, str):
        return json.loads(value)
    if isinstance(value, dict):
        return value
    return dict(value or {})


def _stat_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return value
    if isinstance(value, dict):
        for key in ("total", "value", "count", "average"):
            if key in value:
                return value[key]
    return value


def _profile_stat_value(value: Any, label: str = "", matches_played: int | None = None) -> Any:
    """Flatten Sportmonks season-stat objects into a meaningful display scalar."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            cleaned = value.strip().rstrip("%")
            try:
                return float(cleaned) if "." in cleaned else int(cleaned)
            except ValueError:
                return value

    normalized = label.casefold().replace("_", " ").replace("-", " ")

    if isinstance(value, dict):
        # Season statistics frequently arrive as {"all": {...}, "home": {...}, "away": {...}}.
        if isinstance(value.get("all"), dict):
            all_value = value["all"]
            prefer_average = any(
                token in normalized
                for token in (
                    "possession",
                    "percentage",
                    "accuracy",
                    "rating",
                    "average",
                    "per game",
                    "per match",
                )
            )
            preferred_keys = (
                ("average", "percentage", "value", "count", "total")
                if prefer_average
                else ("count", "total", "value", "average", "percentage")
            )
            for key in preferred_keys:
                if key in all_value and not isinstance(all_value[key], (dict, list)):
                    return all_value[key]

        prefer_average = any(
            token in normalized
            for token in (
                "possession",
                "percentage",
                "accuracy",
                "rating",
                "average",
                "per game",
                "per match",
            )
        )
        preferred_keys = (
            ("average", "percentage", "value", "count", "total")
            if prefer_average
            else ("count", "total", "value", "average", "percentage")
        )
        for key in preferred_keys:
            if key in value and not isinstance(value[key], (dict, list)):
                return value[key]

        return None

    scalar = _stat_value(value)
    if (
        isinstance(scalar, (int, float))
        and matches_played
        and matches_played > 0
        and "possession" in normalized
        and scalar > 100
    ):
        return round(float(scalar) / matches_played, 2)
    return scalar


def _coordinate_pair(value: Any) -> tuple[float, float] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None

    if isinstance(value, dict):
        coordinate_keys = (
            ("x", "y"),
            ("X", "Y"),
            ("lng", "lat"),
            ("longitude", "latitude"),
        )
        found = False
        for x_key, y_key in coordinate_keys:
            if x_key in value and y_key in value:
                try:
                    x = float(value[x_key])
                    y = float(value[y_key])
                    found = True
                    break
                except (TypeError, ValueError):
                    return None
        if not found:
            for key in (
                "coordinates",
                "coordinate",
                "location",
                "position",
                "point",
                "start",
                "end",
                "ball",
                "data",
            ):
                if key in value:
                    pair = _coordinate_pair(value.get(key))
                    if pair is not None:
                        return pair
            return None
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            x = float(value[0])
            y = float(value[1])
        except (TypeError, ValueError):
            return None
    else:
        return None

    if abs(x) <= 1.5 and abs(y) <= 1.5:
        x *= 100.0
        y *= 100.0
    elif x <= 120.0 and y <= 80.0 and (x > 100.0 or y > 100.0):
        x = x / 120.0 * 100.0
        y = y / 80.0 * 100.0

    return (
        round(max(0.0, min(100.0, x)), 3),
        round(max(0.0, min(100.0, y)), 3),
    )


def _event_ball_path(raw: Any, *, is_home: bool | None, event_type: str) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw, dict):
        return None

    shot = raw.get("shot") if isinstance(raw.get("shot"), dict) else {}

    start = None
    for candidate in (
        raw.get("coordinates"),
        raw.get("coordinate"),
        raw.get("location"),
        raw.get("position"),
        raw.get("start"),
        raw.get("start_coordinates"),
        raw.get("start_location"),
        raw.get("ball_coordinates"),
        raw.get("ballCoordinates"),
        shot.get("coordinates"),
        shot.get("coordinate"),
        shot.get("location"),
        shot.get("position"),
        shot.get("start"),
    ):
        start = _coordinate_pair(candidate)
        if start is not None:
            break

    end = None
    for candidate in (
        raw.get("end"),
        raw.get("end_coordinates"),
        raw.get("end_location"),
        raw.get("goal_coordinates"),
        raw.get("target_coordinates"),
        raw.get("target"),
        shot.get("end"),
        shot.get("end_coordinates"),
        shot.get("end_location"),
        shot.get("goal_coordinates"),
        shot.get("target_coordinates"),
        shot.get("target"),
    ):
        end = _coordinate_pair(candidate)
        if end is not None:
            break

    normalized = event_type.casefold()
    if start is not None and end is None and "goal" in normalized and is_home is not None:
        end = (100.0 if is_home else 0.0, 50.0)

    if start is None:
        return None

    return {
        "start": {"x": start[0], "y": start[1]},
        "end": {"x": end[0], "y": end[1]} if end is not None else None,
    }


def _event_player_positions(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(raw, dict):
        return []

    candidates = raw.get("player_positions") or raw.get("positions") or raw.get("tracking")
    if not isinstance(candidates, list):
        return []

    result: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        pair = _coordinate_pair(item)
        player_id = item.get("player_id") or item.get("id")
        if pair is None or player_id is None:
            continue
        try:
            player_id = int(player_id)
        except (TypeError, ValueError):
            continue
        result.append({"player_id": player_id, "x": pair[0], "y": pair[1]})
    return result

def _event_detail(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if not isinstance(raw, dict):
        return {}

    shot = raw.get("shot") if isinstance(raw.get("shot"), dict) else {}
    subtype = (
        raw.get("subtype")
        if isinstance(raw.get("subtype"), dict)
        else raw.get("subType")
        if isinstance(raw.get("subType"), dict)
        else {}
    )
    period = raw.get("period") if isinstance(raw.get("period"), dict) else {}

    def first(*values: Any) -> Any:
        for value in values:
            if value not in (None, "", [], {}):
                return value
        return None

    def scalar(value: Any) -> Any:
        if isinstance(value, dict):
            return first(
                value.get("value"),
                value.get("name"),
                value.get("label"),
                value.get("display_name"),
                value.get("developer_name"),
            )
        return value

    subtype_name = scalar(first(
        subtype.get("name"),
        subtype.get("developer_name"),
        subtype.get("code"),
    ))
    info = scalar(raw.get("info"))
    body_part_hint = first(
        raw.get("body_part"),
        raw.get("bodypart"),
        shot.get("body_part"),
        shot.get("bodypart"),
        subtype_name if subtype_name and any(token in str(subtype_name).casefold() for token in ("foot", "head")) else None,
        info if info and any(token in str(info).casefold() for token in ("foot", "head")) else None,
    )
    period_minutes = scalar(period.get("minutes"))
    period_seconds = scalar(period.get("seconds"))
    period_counts_from = scalar(period.get("counts_from"))
    period_length = scalar(period.get("period_length"))
    period_time_added = scalar(period.get("time_added"))
    period_clock = None
    period_elapsed_seconds = None
    try:
        if period_minutes is not None and period_seconds is not None:
            period_clock = f"{int(period_minutes)}:{int(period_seconds):02d}"
            period_elapsed_seconds = int(period_minutes) * 60 + int(period_seconds)
    except (TypeError, ValueError):
        period_clock = None
        period_elapsed_seconds = None

    result = {
        "xg": scalar(first(raw.get("xg"), raw.get("expected_goals"), shot.get("xg"), shot.get("expected_goals"))),
        "xgot": scalar(first(raw.get("xgot"), raw.get("expected_goals_on_target"), shot.get("xgot"), shot.get("expected_goals_on_target"))),
        "body_part": scalar(body_part_hint),
        "situation": scalar(first(raw.get("situation"), raw.get("play_pattern"), shot.get("situation"), shot.get("play_pattern"))),
        "outcome": scalar(first(raw.get("outcome"), raw.get("result"), shot.get("outcome"), shot.get("result"))),
        "shot_type": scalar(first(subtype_name, raw.get("shot_type"), shot.get("type"), raw.get("type"))),
        "sub_type": subtype_name,
        "period_clock": period_clock,
        "period_minutes": period_minutes,
        "period_seconds": period_seconds,
        "period_elapsed_seconds": period_elapsed_seconds,
        "period_counts_from": period_counts_from,
        "period_length": period_length,
        "period_time_added": period_time_added,
        "period_description": scalar(period.get("description")),
    }
    return {key: value for key, value in result.items() if value not in (None, "")}



def _profile_stat_rows(
    rows: list[dict[str, Any]],
    *,
    matches_played: int | None = None,
) -> list[dict[str, Any]]:
    """Prefer season totals and flatten provider composites; otherwise aggregate fixtures."""
    season_rows = [row for row in rows if row.get("fixture_id") is None]
    if season_rows:
        cleaned: list[dict[str, Any]] = []
        for row in season_rows:
            current = dict(row)
            label = str(
                current.get("developer_name")
                or current.get("name")
                or current.get("code")
                or ""
            )
            current["value"] = _profile_stat_value(
                current.get("value"),
                label,
                matches_played,
            )
            if current["value"] is not None:
                cleaned.append(current)
        return cleaned

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = str(
            row.get("type_id")
            or row.get("developer_name")
            or row.get("name")
            or row.get("code")
            or "stat"
        )
        grouped.setdefault(key, []).append(row)

    aggregate_rows: list[dict[str, Any]] = []
    for group in grouped.values():
        base = dict(group[0])
        label = str(
            base.get("developer_name")
            or base.get("name")
            or base.get("code")
            or ""
        ).casefold().replace("_", " ").replace("-", " ")

        values: list[float] = []
        for row in group:
            value = _profile_stat_value(row.get("value"), label, matches_played)
            if isinstance(value, bool):
                values.append(1.0 if value else 0.0)
            elif isinstance(value, (int, float)):
                values.append(float(value))
            elif isinstance(value, str):
                cleaned = value.strip().rstrip("%")
                try:
                    values.append(float(cleaned))
                except ValueError:
                    pass

        if values:
            should_average = any(
                token in label
                for token in (
                    "rating",
                    "average",
                    "accuracy",
                    "percentage",
                    "possession",
                    "per game",
                    "per match",
                )
            )
            value = sum(values) / len(values) if should_average else sum(values)
            if all(float(item).is_integer() for item in values) and not should_average:
                value = int(value)
            else:
                value = round(value, 2)
            base["value"] = value
        else:
            base["value"] = _profile_stat_value(base.get("value"), label, matches_played)

        base["fixture_id"] = None
        aggregate_rows.append(base)

    return aggregate_rows


def _comparison_stats(
    home_rows: list[dict[str, Any]],
    away_rows: list[dict[str, Any]],
    keywords: tuple[str, ...],
    limit: int,
) -> list[dict[str, Any]]:
    def keyed(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(
                row.get("developer_name")
                or row.get("name")
                or row.get("code")
                or row.get("type_id")
                or ""
            ).casefold()
            if key:
                result[key] = row
        return result

    home = keyed(home_rows)
    away = keyed(away_rows)
    comparisons: list[dict[str, Any]] = []

    for keyword in keywords:
        match_key = next(
            (
                key
                for key in list(home.keys()) + list(away.keys())
                if keyword in key.replace("_", " ").replace("-", " ")
            ),
            None,
        )
        if match_key is None:
            continue
        home_row = home.get(match_key, {})
        away_row = away.get(match_key, {})
        label = (
            home_row.get("name")
            or away_row.get("name")
            or home_row.get("developer_name")
            or away_row.get("developer_name")
            or keyword.title()
        )
        comparisons.append(
            {
                "type_id": home_row.get("type_id") or away_row.get("type_id"),
                "name": label,
                "developer_name": home_row.get("developer_name")
                or away_row.get("developer_name"),
                "group": home_row.get("stat_group") or away_row.get("stat_group"),
                "value": f"{_stat_value(home_row.get('value')) if home_row else '–'} - "
                f"{_stat_value(away_row.get('value')) if away_row else '–'}",
            }
        )
        if len(comparisons) >= limit:
            break

    return comparisons


def _rank_stats(
    rows: list[dict[str, Any]],
    keywords: tuple[str, ...],
    limit: int,
) -> list[dict[str, Any]]:
    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for row in rows:
        label = str(
            row.get("developer_name")
            or row.get("name")
            or row.get("code")
            or row.get("type_id")
            or ""
        )
        normalized = label.casefold().replace("_", " ").replace("-", " ")
        priority = next(
            (index for index, keyword in enumerate(keywords) if keyword in normalized),
            len(keywords) + 1,
        )
        item = {
            "type_id": row.get("type_id"),
            "period_id": row.get("period_id"),
            "name": row.get("name") or row.get("developer_name") or row.get("code"),
            "developer_name": row.get("developer_name"),
            "group": row.get("stat_group"),
            "value": _stat_value(row.get("value")),
        }
        ranked.append((priority, label, item))

    ranked.sort(key=lambda current: (current[0], current[1]))
    return [item for _, _, item in ranked[:limit]]


class BigQueryServingRepository:
    """Purpose-built read repository for GoodGame web/Quest clients."""

    def __init__(
        self,
        project_id: str = PROJECT_ID,
        dataset: str = CORE_DATASET,
        client: bigquery.Client | None = None,
    ) -> None:
        self.project_id = project_id
        self.dataset = dataset
        self.client = client or bigquery.Client(
            project=project_id,
            location=BQ_LOCATION,
        )

    def _table(self, name: str) -> str:
        return f"`{self.project_id}.{self.dataset}.{name}`"

    def _query(
        self,
        sql: str,
        params: list[bigquery.ScalarQueryParameter],
    ) -> list[Any]:
        config = bigquery.QueryJobConfig(
            query_parameters=params,
            maximum_bytes_billed=BQ_MAX_BYTES_BILLED,
            use_query_cache=True,
        )
        job = self.client.query(sql, job_config=config)
        return list(job.result(timeout=BQ_QUERY_TIMEOUT_SECONDS))

    def list_competitions(self) -> list[dict[str, Any]]:
        rows = self._query(
            f"""
            SELECT DISTINCT
              l.league_id AS id,
              l.name,
              JSON_VALUE(TO_JSON_STRING(l), '$.country_name') AS country
            FROM {self._table("leagues")} l
            WHERE EXISTS (
              SELECT 1
              FROM {self._table("fixtures")} f
              WHERE f.league_id = l.league_id
            )
            ORDER BY l.name
            """,
            [],
        )
        return [{"id": int(row["id"]), "name": str(row["name"]),
                 **({"country": row.get("country")} if row.get("country") else {})}
                for row in rows]

    def list_seasons(self, competition_id: int) -> list[dict[str, Any]]:
        rows = self._query(
            f"""
            SELECT DISTINCT
              s.season_id AS id,
              s.name,
              s.league_id AS competition_id,
              s.starting_at
            FROM {self._table("seasons")} s
            WHERE s.league_id = @competition_id
              AND EXISTS (
                SELECT 1
                FROM {self._table("fixtures")} f
                WHERE f.league_id = s.league_id
                  AND f.season_id = s.season_id
              )
            ORDER BY s.starting_at DESC, s.season_id DESC
            """,
            [bigquery.ScalarQueryParameter("competition_id", "INT64", competition_id)],
        )
        return [
            {
                "id": int(row["id"]),
                "name": str(row["name"]),
                "competition_id": int(row["competition_id"]),
            }
            for row in rows
        ]

    def list_matches(self, competition_id: int, season_id: int) -> list[dict[str, Any]]:
        rows = self._query(
            f"""
            WITH participants AS (
              SELECT
                fp.fixture_id,
                MAX(IF(fp.location = 'home', fp.team_id, NULL)) AS home_team_id,
                MAX(IF(fp.location = 'away', fp.team_id, NULL)) AS away_team_id,
                MAX(IF(fp.location = 'home', t.name, NULL)) AS home_team,
                MAX(IF(fp.location = 'away', t.name, NULL)) AS away_team
              FROM {self._table("fixture_participants")} fp
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = fp.team_id
               AND t.league_id = fp.league_id
               AND t.season_id = fp.season_id
              WHERE fp.league_id = @competition_id
                AND fp.season_id = @season_id
              GROUP BY fp.fixture_id
            )
            SELECT
              f.fixture_id AS id,
              CAST(f.starting_at AS STRING) AS date,
              p.home_team_id,
              p.away_team_id,
              COALESCE(p.home_team, SPLIT(f.name, ' vs ')[SAFE_OFFSET(0)], 'Home') AS home_team,
              COALESCE(p.away_team, SPLIT(f.name, ' vs ')[SAFE_OFFSET(1)], 'Away') AS away_team
            FROM {self._table("fixtures")} f
            LEFT JOIN participants p USING (fixture_id)
            WHERE f.league_id = @competition_id
              AND f.season_id = @season_id
            ORDER BY f.starting_at DESC, f.fixture_id DESC
            """,
            [
                bigquery.ScalarQueryParameter("competition_id", "INT64", competition_id),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
            ],
        )
        return [dict(row.items()) for row in rows]

    def list_teams(self, season_id: int, competition_id: int | None = None) -> list[dict[str, Any]]:
        """List teams that participate in fixtures for this competition/season."""
        rows = self._query(
            f"""
            WITH scoped_teams AS (
              SELECT DISTINCT
                fp.team_id,
                f.league_id,
                f.season_id
              FROM {self._table("fixture_participants")} fp
              JOIN {self._table("fixtures")} f USING (fixture_id)
              WHERE f.season_id = @season_id
                AND (@competition_id IS NULL OR f.league_id = @competition_id)
            )
            SELECT
              st.team_id AS id,
              COALESCE(t.name, CONCAT('Team ', CAST(st.team_id AS STRING))) AS name,
              t.short_code,
              t.image_path
            FROM scoped_teams st
            LEFT JOIN {self._table("teams")} t
              ON t.team_id = st.team_id
             AND t.league_id = st.league_id
             AND t.season_id = st.season_id
            QUALIFY ROW_NUMBER() OVER (
              PARTITION BY st.team_id
              ORDER BY t.updated_at DESC
            ) = 1
            ORDER BY name
            """,
            [
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("competition_id", "INT64", competition_id),
            ],
        )
        return [dict(row.items()) for row in rows]

    def list_players(self, season_id: int, competition_id: int | None = None) -> list[dict[str, Any]]:
        """List players present in fixture lineups for this competition/season."""
        rows = self._query(
            f"""
            WITH scoped_players AS (
              SELECT
                fl.player_id,
                ARRAY_AGG(DISTINCT fl.team_id IGNORE NULLS ORDER BY fl.team_id) AS club_ids,
                ANY_VALUE(fl.player_name HAVING MAX fl.updated_at) AS lineup_name,
                f.league_id,
                f.season_id
              FROM {self._table("fixture_lineups")} fl
              JOIN {self._table("fixtures")} f USING (fixture_id)
              WHERE f.season_id = @season_id
                AND (@competition_id IS NULL OR f.league_id = @competition_id)
              GROUP BY fl.player_id, f.league_id, f.season_id
            )
            SELECT
              sp.player_id AS id,
              sp.club_ids,
              COALESCE(
                p.display_name,
                p.name,
                p.common_name,
                sp.lineup_name,
                CONCAT('Player ', CAST(sp.player_id AS STRING))
              ) AS name,
              p.position_id,
              p.image_path
            FROM scoped_players sp
            LEFT JOIN {self._table("players")} p
              ON p.player_id = sp.player_id
             AND p.league_id = sp.league_id
             AND p.season_id = sp.season_id
            QUALIFY ROW_NUMBER() OVER (
              PARTITION BY sp.player_id
              ORDER BY p.updated_at DESC
            ) = 1
            ORDER BY name
            """,
            [
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("competition_id", "INT64", competition_id),
            ],
        )
        return [dict(row.items()) for row in rows]

    def search_entities(
        self,
        query: str,
        season_id: int | None = None,
        league_id: int | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Search players and teams with one bounded BigQuery job."""

        normalized = query.strip().casefold()
        if len(normalized) < 2:
            return []

        rows = self._query(
            f"""
            WITH team_candidates AS (
              SELECT
                'team' AS entity_type,
                team_id AS id,
                name,
                short_code AS subtitle,
                image_path AS image,
                league_id,
                season_id,
                updated_at,
                CASE
                  WHEN LOWER(name) = @query THEN 0
                  WHEN STARTS_WITH(LOWER(name), @query) THEN 1
                  ELSE 2
                END AS rank
              FROM {self._table("teams")}
              WHERE LOWER(name) LIKE CONCAT('%', @query, '%')
                AND (@season_id IS NULL OR season_id = @season_id)
                AND (@league_id IS NULL OR league_id = @league_id)
            ),
            team_matches AS (
              SELECT * EXCEPT(updated_at)
              FROM team_candidates
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY id
                ORDER BY rank, updated_at DESC
              ) = 1
            ),
            player_candidates AS (
              SELECT
                'player' AS entity_type,
                player_id AS id,
                COALESCE(display_name, name, common_name) AS name,
                CASE position_id
                  WHEN 24 THEN 'Goalkeeper'
                  WHEN 25 THEN 'Defender'
                  WHEN 26 THEN 'Midfielder'
                  WHEN 27 THEN 'Attacker'
                  ELSE 'Player'
                END AS subtitle,
                image_path AS image,
                league_id,
                season_id,
                updated_at,
                CASE
                  WHEN LOWER(COALESCE(display_name, name, common_name)) = @query THEN 0
                  WHEN STARTS_WITH(LOWER(COALESCE(display_name, name, common_name)), @query) THEN 1
                  ELSE 2
                END AS rank
              FROM {self._table("players")}
              WHERE LOWER(COALESCE(display_name, name, common_name)) LIKE CONCAT('%', @query, '%')
                AND (@season_id IS NULL OR season_id = @season_id)
                AND (@league_id IS NULL OR league_id = @league_id)
            ),
            player_matches AS (
              SELECT * EXCEPT(updated_at)
              FROM player_candidates
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY id
                ORDER BY rank, updated_at DESC
              ) = 1
            )
            SELECT entity_type, id, name, subtitle, image, league_id, season_id
            FROM (
              SELECT * FROM team_matches
              UNION ALL
              SELECT * FROM player_matches
            )
            ORDER BY rank, name
            LIMIT @limit
            """,
            [
                bigquery.ScalarQueryParameter("query", "STRING", normalized),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("league_id", "INT64", league_id),
                bigquery.ScalarQueryParameter("limit", "INT64", max(1, min(limit, 20))),
            ],
        )
        return [dict(row.items()) for row in rows]

    def get_game_view(self, fixture_id: int) -> dict[str, Any]:
        """Return everything the game screen needs using one BigQuery job."""

        rows = self._query(
            f"""
            WITH fixture AS (
              SELECT *
              FROM {self._table("fixtures")}
              WHERE fixture_id = @fixture_id
              LIMIT 1
            ),
            fixture_facts AS (
              SELECT *
              FROM {self._table("fixture_facts")}
              WHERE fixture_id = @fixture_id
              LIMIT 1
            ),
            fixture_advanced AS (
              SELECT
                pressure,
                xg_fixture,
                trends,
                expected_lineups,
                match_facts,
                ai_overviews
              FROM {self._table("fixture_advanced")}
              WHERE fixture_id = @fixture_id
              LIMIT 1
            ),
            normalized_match_facts AS (
              SELECT
                match_fact_id AS id,
                fixture_id,
                type_id,
                participant,
                basis,
                category,
                scope,
                natural_language,
                data,
                related_player_id,
                related_player_name
              FROM {self._table("match_facts")}
              WHERE fixture_id = @fixture_id
              QUALIFY source_fetched_at = MAX(source_fetched_at) OVER (
                PARTITION BY fixture_id
              )
              ORDER BY category, match_fact_id
            ),
            fixture_video AS (
              SELECT
                provider,
                video_id,
                url,
                title,
                role,
                event_sync,
                -- Keep fixtures readable before the optional column is deployed.
                JSON_QUERY(TO_JSON(v), '$.clock_segments') AS clock_segments
              FROM {self._table("fixture_videos")} v
              WHERE fixture_id = @fixture_id
              ORDER BY updated_at DESC
              LIMIT 1
            ),
            fixture_video_event_batch AS (
              SELECT MAX(ve.created_at) AS created_at
              FROM {self._table("fixture_video_events")} ve
              JOIN fixture_video fv
                ON fv.provider = ve.provider
               AND fv.video_id = ve.video_id
              WHERE ve.fixture_id = @fixture_id
            ),
            fixture_video_events AS (
              SELECT ve.*
              FROM {self._table("fixture_video_events")} ve
              JOIN fixture_video fv
                ON fv.provider = ve.provider
               AND fv.video_id = ve.video_id
              CROSS JOIN fixture_video_event_batch batch
              WHERE ve.fixture_id = @fixture_id
                AND ve.created_at = batch.created_at
                AND ve.event_type != '__analysis_empty__'
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY COALESCE(CAST(ve.match_event_id AS STRING), ve.video_event_id)
                ORDER BY ve.confidence DESC, ve.updated_at DESC
              ) = 1
            ),
            fixture_cv_run AS (
              SELECT r.*
              FROM {self._table("fixture_video_cv_runs")} r
              JOIN fixture_video fv ON fv.video_id = r.video_id
              WHERE r.fixture_id = @fixture_id
                AND r.status = 'completed'
              ORDER BY r.updated_at DESC
              LIMIT 1
            ),
            fixture_cv_tracks AS (
              SELECT
                t.cv_run_id,
                t.match_event_id,
                t.frame_index,
                t.video_time_seconds,
                t.object_kind,
                t.track_id,
                t.player_id,
                t.team_id,
                t.x,
                t.y,
                t.confidence,
                t.identity_confidence
              FROM {self._table("fixture_video_cv_tracks")} t
              JOIN fixture_cv_run r USING (cv_run_id)
              WHERE t.fixture_id = @fixture_id
                AND t.x IS NOT NULL
                AND t.y IS NOT NULL
            ),
            season_standing_rows AS (
              SELECT
                s.league_id,
                s.season_id,
                s.team_id,
                s.position,
                s.points,
                detail
              FROM {self._table("standings")} s
              CROSS JOIN fixture f
              LEFT JOIN UNNEST(IFNULL(JSON_QUERY_ARRAY(s.details), [])) AS detail
              WHERE s.league_id = f.league_id
                AND s.season_id = f.season_id
            ),
            season_standing_details AS (
              SELECT
                sr.league_id,
                sr.season_id,
                sr.team_id,
                sr.position,
                sr.points,
                SAFE_CAST(JSON_VALUE(sr.detail, '$.type_id') AS INT64) AS type_id,
                ty.name,
                ty.developer_name,
                COALESCE(
                  JSON_VALUE(sr.detail, '$.value'),
                  JSON_VALUE(sr.detail, '$.value.total'),
                  JSON_VALUE(sr.detail, '$.value.count')
                ) AS value
              FROM season_standing_rows sr
              LEFT JOIN {self._table("types")} ty
                ON ty.type_id = SAFE_CAST(JSON_VALUE(sr.detail, '$.type_id') AS INT64)
            ),
            season_standings AS (
              SELECT
                sr.team_id,
                t.name AS team_name,
                t.image_path AS team_logo,
                ANY_VALUE(sr.position) AS position,
                ANY_VALUE(sr.points) AS points,
                ARRAY_AGG(
                  IF(
                    sr.type_id IS NULL AND sr.name IS NULL AND sr.developer_name IS NULL AND sr.value IS NULL,
                    NULL,
                    STRUCT(sr.type_id, sr.name, sr.developer_name, sr.value)
                  )
                  IGNORE NULLS
                ) AS details
              FROM season_standing_details sr
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = sr.team_id
               AND t.league_id = sr.league_id
               AND t.season_id = sr.season_id
              GROUP BY sr.team_id, t.name, t.image_path
            ),
            participants AS (
              SELECT
                fp.fixture_id,
                fp.team_id,
                fp.location,
                fp.winner,
                fp.position,
                t.name,
                t.short_code,
                t.image_path
              FROM {self._table("fixture_participants")} fp
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = fp.team_id
               AND t.league_id = fp.league_id
               AND t.season_id = fp.season_id
              WHERE fp.fixture_id = @fixture_id
            ),
            current_team_ids AS (
              SELECT
                MAX(IF(location = 'home', team_id, NULL)) AS home_team_id,
                MAX(IF(location = 'away', team_id, NULL)) AS away_team_id
              FROM {self._table("fixture_participants")}
              WHERE fixture_id = @fixture_id
            ),
            h2h_candidates AS (
              SELECT
                f.fixture_id,
                f.league_id,
                f.season_id,
                f.starting_at,
                f.result_info,
                f.name,
                COUNT(DISTINCT IF(
                  fp.team_id IN (current_teams.home_team_id, current_teams.away_team_id),
                  fp.team_id,
                  NULL
                )) AS matched_teams
              FROM {self._table("fixtures")} f
              CROSS JOIN current_team_ids current_teams
              JOIN {self._table("fixture_participants")} fp
                ON fp.fixture_id = f.fixture_id
              CROSS JOIN fixture current_fixture
              WHERE f.fixture_id != @fixture_id
                AND f.starting_at < current_fixture.starting_at
                AND current_teams.home_team_id IS NOT NULL
                AND current_teams.away_team_id IS NOT NULL
              GROUP BY
                f.fixture_id,
                f.league_id,
                f.season_id,
                f.starting_at,
                f.result_info,
                f.name
              HAVING matched_teams = 2
            ),
            h2h_fixtures AS (
              SELECT *
              FROM h2h_candidates
              ORDER BY starting_at DESC
              LIMIT 10
            ),
            h2h_participants AS (
              SELECT
                fp.fixture_id,
                fp.team_id,
                fp.location,
                t.name AS team_name,
                t.image_path AS team_logo
              FROM {self._table("fixture_participants")} fp
              JOIN h2h_fixtures h ON h.fixture_id = fp.fixture_id
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = fp.team_id
               AND t.league_id = fp.league_id
               AND t.season_id = fp.season_id
            ),
            h2h_scores AS (
              SELECT
                fs.fixture_id,
                fs.team_id,
                MAX(fs.goals) AS goals
              FROM {self._table("fixture_scores")} fs
              JOIN h2h_fixtures h ON h.fixture_id = fs.fixture_id
              WHERE fs.team_id IS NOT NULL
                AND fs.goals IS NOT NULL
              GROUP BY fs.fixture_id, fs.team_id
            ),
            lineup AS (
              SELECT
                l.fixture_id,
                l.team_id,
                l.player_id,
                l.position_id,
                l.detailed_position_id,
                l.lineup_type_id,
                l.jersey_number,
                l.formation_field,
                l.formation_position,
                COALESCE(
                  p.display_name,
                  p.name,
                  p.common_name,
                  l.player_name
                ) AS player_name,
                p.image_path AS player_image,
                p.height AS height,
                participant.location AS team_location,
                participant.name AS team_name
              FROM {self._table("fixture_lineups")} l
              LEFT JOIN {self._table("players")} p
                ON p.player_id = l.player_id
               AND p.league_id = l.league_id
               AND p.season_id = l.season_id
              LEFT JOIN participants participant
                ON participant.team_id = l.team_id
              WHERE l.fixture_id = @fixture_id
            ),
            stats AS (
              SELECT
                s.fixture_id,
                s.period_id,
                s.team_id,
                s.player_id,
                s.entity_type,
                s.entity_id,
                s.period_id,
                s.type_id,
                s.value,
                ty.name,
                ty.code,
                ty.developer_name,
                ty.stat_group
              FROM {self._table("statistics")} s
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE s.fixture_id = @fixture_id
                AND (
                  (s.player_id IS NOT NULL AND s.entity_type = 'player')
                  OR (s.player_id IS NULL AND s.team_id IS NOT NULL AND s.entity_type = 'fixture')
                  OR (s.player_id IS NULL AND s.team_id IS NULL AND s.entity_type = 'fixture')
                )
            ),
            goals AS (
              SELECT e.team_id, COUNT(*) AS goals
              FROM {self._table("fixture_events")} e
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE e.fixture_id = @fixture_id
                AND LOWER(COALESCE(ty.name, ty.developer_name, '')) LIKE '%goal%'
              GROUP BY e.team_id
            ),
            events AS (
              SELECT
                e.event_id,
                e.minute,
                e.extra_minute,
                e.period_id,
                e.type_id,
                e.team_id,
                e.player_id,
                e.related_player_id,
                e.player_name,
                e.related_player_name,
                e.info,
                e.addition,
                e.result,
                e.raw_event,
                ty.name AS type_name,
                ty.developer_name AS type_developer_name
              FROM {self._table("fixture_events")} e
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE e.fixture_id = @fixture_id
            ),
            timeline AS (
              SELECT
                t.timeline_id,
                t.minute,
                t.extra_minute,
                t.period_id,
                t.type_id,
                t.team_id,
                t.player_id,
                t.related_player_id,
                t.info,
                t.addition,
                t.result,
                t.sort_order,
                t.raw_timeline,
                ty.name AS type_name,
                ty.developer_name AS type_developer_name
              FROM {self._table("fixture_timeline")} t
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE t.fixture_id = @fixture_id
            ),
            commentary AS (
              SELECT
                commentary_id,
                minute,
                extra_minute,
                comment,
                is_goal,
                is_important,
                sort_order
              FROM {self._table("fixture_comments")}
              WHERE fixture_id = @fixture_id
            ),
            scores AS (
              SELECT score_id, type_id, team_id, goals, participant, description
              FROM {self._table("fixture_scores")}
              WHERE fixture_id = @fixture_id
            ),
            venue AS (
              SELECT v.*
              FROM fixture f
              JOIN {self._table("venues")} v ON v.venue_id = f.venue_id
              LIMIT 1
            ),
            weather AS (
              SELECT *
              FROM {self._table("fixture_weather")}
              WHERE fixture_id = @fixture_id
              LIMIT 1
            ),
            sidelined AS (
              SELECT
                s.sideline_id,
                s.player_id,
                s.type_id,
                s.start_date,
                s.end_date,
                s.games_missed,
                p.display_name AS player_name,
                ty.name AS type_name
              FROM {self._table("fixture_sidelined")} s
              LEFT JOIN {self._table("players")} p
                ON p.player_id = s.player_id
               AND p.league_id = s.league_id
               AND p.season_id = s.season_id
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE s.fixture_id = @fixture_id
            ),
            ball_coordinates AS (
              SELECT
                coordinate_id,
                period_id,
                timer,
                LEAST(100.0, GREATEST(0.0,
                  IF(ABS(x) <= 1.5, x * 100.0, x)
                )) AS x,
                LEAST(100.0, GREATEST(0.0,
                  IF(ABS(y) <= 1.5, y * 100.0, y)
                )) AS y
              FROM {self._table("fixture_ball_coordinates")}
              WHERE fixture_id = @fixture_id
            )
            SELECT
              'fixture' AS row_kind,
              TO_JSON_STRING(STRUCT(
                f.fixture_id AS id,
                f.league_id AS competition_id,
                f.season_id,
                f.name,
                CAST(f.starting_at AS STRING) AS starting_at,
                f.starting_at_timestamp,
                f.state_id,
                f.stage_id,
                f.round_id,
                f.venue_id,
                f.leg,
                f.length,
                f.result_info,
                l.name AS competition_name,
                JSON_VALUE(TO_JSON_STRING(l), '$.country_name') AS country,
                season.name AS season_name
              )) AS payload
            FROM fixture f
            LEFT JOIN {self._table("leagues")} l USING (league_id)
            LEFT JOIN {self._table("seasons")} season
              ON season.season_id = f.season_id AND season.league_id = f.league_id

            UNION ALL

            SELECT
              'team' AS row_kind,
              TO_JSON_STRING(STRUCT(
                p.team_id AS id,
                p.location,
                p.name,
                p.short_code,
                p.image_path AS logo,
                p.winner,
                p.position,
                COALESCE(g.goals, 0) AS goals
              )) AS payload
            FROM participants p
            LEFT JOIN goals g USING (team_id)

            UNION ALL

            SELECT
              'player' AS row_kind,
              TO_JSON_STRING(STRUCT(
                l.player_id,
                l.player_name AS name,
                l.player_image AS image,
                l.height,
                l.team_id,
                l.team_name,
                l.team_location,
                l.jersey_number,
                l.position_id,
                l.detailed_position_id,
                l.lineup_type_id,
                l.formation_field,
                l.formation_position
              )) AS payload
            FROM lineup l

            UNION ALL

            SELECT
              CASE
                WHEN s.player_id IS NOT NULL THEN 'player_stat'
                WHEN s.team_id IS NOT NULL THEN 'team_stat'
                ELSE 'game_stat'
              END AS row_kind,
              TO_JSON_STRING(STRUCT(
                s.team_id,
                s.player_id,
                s.entity_type,
                s.entity_id,
                s.type_id,
                s.name,
                s.code,
                s.developer_name,
                s.stat_group,
                s.value
              )) AS payload
            FROM stats s

            UNION ALL

            SELECT
              'event' AS row_kind,
              TO_JSON_STRING(STRUCT(
                e.event_id AS id,
                e.minute,
                e.extra_minute,
                e.period_id,
                COALESCE(e.type_name, e.type_developer_name, e.info, 'event') AS type,
                e.team_id,
                e.player_id,
                e.related_player_id,
                e.player_name AS player,
                e.related_player_name,
                COALESCE(e.info, e.addition, e.type_name, e.type_developer_name, 'Event') AS text,
                e.result AS class,
                e.raw_event
              )) AS payload
            FROM events e

            UNION ALL

            SELECT
              'timeline' AS row_kind,
              TO_JSON_STRING(STRUCT(
                t.timeline_id AS id,
                t.minute,
                t.extra_minute,
                t.period_id,
                COALESCE(t.type_name, t.type_developer_name, t.addition, 'timeline') AS type,
                t.team_id,
                t.player_id,
                t.related_player_id,
                COALESCE(t.addition, t.info, t.type_name, t.type_developer_name, 'Timeline event') AS text,
                t.result AS class,
                t.sort_order,
                t.raw_timeline
              )) AS payload
            FROM timeline t

            UNION ALL

            SELECT
              'commentary' AS row_kind,
              TO_JSON_STRING(STRUCT(
                c.commentary_id AS id,
                c.minute,
                c.extra_minute,
                c.comment,
                c.is_goal,
                c.is_important,
                c.sort_order
              )) AS payload
            FROM commentary c

            UNION ALL

            SELECT
              'score' AS row_kind,
              TO_JSON_STRING(STRUCT(
                s.score_id AS id,
                s.type_id,
                s.team_id,
                s.goals,
                s.participant,
                s.description
              )) AS payload
            FROM scores s

            UNION ALL

            SELECT
              'venue' AS row_kind,
              TO_JSON_STRING(STRUCT(
                v.venue_id AS id,
                v.name,
                v.address,
                v.city_name,
                v.latitude,
                v.longitude,
                v.capacity,
                v.image_path,
                v.surface
              )) AS payload
            FROM venue v

            UNION ALL

            SELECT
              'weather' AS row_kind,
              TO_JSON_STRING(STRUCT(
                w.temperature_day,
                w.temperature_current,
                w.feels_like_day,
                w.feels_like_current,
                w.wind_speed,
                w.wind_direction,
                w.humidity,
                w.pressure,
                w.clouds,
                w.description,
                w.icon,
                w.metric
              )) AS payload
            FROM weather w

            UNION ALL

            SELECT
              'sidelined' AS row_kind,
              TO_JSON_STRING(STRUCT(
                s.sideline_id AS id,
                s.player_id,
                s.player_name,
                s.type_id,
                s.type_name,
                CAST(s.start_date AS STRING) AS start_date,
                CAST(s.end_date AS STRING) AS end_date,
                s.games_missed
              )) AS payload
            FROM sidelined s

            UNION ALL

            SELECT
              'raw_fact' AS row_kind,
              TO_JSON_STRING(STRUCT(
                rf.state_name,
                rf.stage_name,
                rf.round_name,
                rf.league_name,
                rf.match_length,
                rf.leg,
                rf.attendance,
                rf.referee_id,
                rf.referee_name,
                rf.referee_image,
                rf.referee_country
              )) AS payload
            FROM fixture_facts rf

            UNION ALL

            SELECT
              'advanced' AS row_kind,
              TO_JSON_STRING(STRUCT(
                a.pressure,
                a.xg_fixture,
                a.trends,
                a.expected_lineups,
                a.match_facts,
                a.ai_overviews
              )) AS payload
            FROM fixture_advanced a

            UNION ALL

            SELECT
              'match_fact' AS row_kind,
              TO_JSON_STRING(STRUCT(
                mf.id,
                mf.fixture_id,
                mf.type_id,
                mf.participant,
                mf.basis,
                mf.category,
                mf.scope,
                mf.natural_language,
                mf.data,
                IF(
                  mf.related_player_id IS NULL AND mf.related_player_name IS NULL,
                  NULL,
                  STRUCT(
                    mf.related_player_id AS player_id,
                    mf.related_player_name AS display_name
                  )
                ) AS related_player
              )) AS payload
            FROM normalized_match_facts mf

            UNION ALL

            SELECT
              'video_reference' AS row_kind,
              TO_JSON_STRING(STRUCT(
                v.provider,
                v.video_id,
                v.url,
                v.title,
                v.role,
                v.clock_segments,
                EXISTS(SELECT 1 FROM fixture_video_events) AS event_sync
              )) AS payload
            FROM fixture_video v

            UNION ALL

            SELECT
              'video_event' AS row_kind,
              TO_JSON_STRING(v) AS payload
            FROM fixture_video_events v

            UNION ALL

            SELECT
              'video_cv_track' AS row_kind,
              TO_JSON_STRING(t) AS payload
            FROM fixture_cv_tracks t

            UNION ALL

            SELECT
              'ball_coordinate' AS row_kind,
              TO_JSON_STRING(STRUCT(
                b.coordinate_id AS id,
                b.period_id,
                b.timer,
                b.x,
                b.y
              )) AS payload
            FROM ball_coordinates b

            UNION ALL

            SELECT
              'standing' AS row_kind,
              TO_JSON_STRING(STRUCT(
                s.team_id,
                s.team_name,
                s.team_logo,
                s.position,
                s.points,
                s.details
              )) AS payload
            FROM season_standings s
            UNION ALL

            SELECT
              'h2h' AS row_kind,
              TO_JSON_STRING(STRUCT(
                h.fixture_id AS id,
                h.league_id AS competition_id,
                h.season_id,
                CAST(h.starting_at AS STRING) AS starting_at,
                h.result_info,
                h.name,
                MAX(IF(p.location = 'home', p.team_id, NULL)) AS home_team_id,
                MAX(IF(p.location = 'home', p.team_name, NULL)) AS home_team,
                MAX(IF(p.location = 'home', p.team_logo, NULL)) AS home_team_logo,
                MAX(IF(p.location = 'away', p.team_id, NULL)) AS away_team_id,
                MAX(IF(p.location = 'away', p.team_name, NULL)) AS away_team,
                MAX(IF(p.location = 'away', p.team_logo, NULL)) AS away_team_logo,
                MAX(IF(p.location = 'home', score.goals, NULL)) AS home_score,
                MAX(IF(p.location = 'away', score.goals, NULL)) AS away_score
              )) AS payload
            FROM h2h_fixtures h
            LEFT JOIN h2h_participants p ON p.fixture_id = h.fixture_id
            LEFT JOIN h2h_scores score
              ON score.fixture_id = p.fixture_id
             AND score.team_id = p.team_id
            GROUP BY
              h.fixture_id,
              h.league_id,
              h.season_id,
              h.starting_at,
              h.result_info,
              h.name
            """,
            [bigquery.ScalarQueryParameter("fixture_id", "INT64", fixture_id)],
        )

        fixture: dict[str, Any] | None = None
        teams_by_location: dict[str, dict[str, Any]] = {}
        players_by_id: dict[int, dict[str, Any]] = {}
        team_stats: dict[int, list[dict[str, Any]]] = {}
        player_stats: dict[int, list[dict[str, Any]]] = {}
        game_stats: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        timeline: list[dict[str, Any]] = []
        commentary: list[dict[str, Any]] = []
        scores: list[dict[str, Any]] = []
        venue: dict[str, Any] | None = None
        weather: dict[str, Any] | None = None
        sidelined: list[dict[str, Any]] = []
        raw_fact: dict[str, Any] = {}
        advanced: dict[str, Any] = {}
        video_reference: dict[str, Any] | None = None
        video_events: list[dict[str, Any]] = []
        video_cv_tracks: list[dict[str, Any]] = []
        ball_coordinates: list[dict[str, Any]] = []
        standings: list[dict[str, Any]] = []
        normalized_match_facts: list[dict[str, Any]] = []
        head_to_head: list[dict[str, Any]] = []

        for row in rows:
            kind = row["row_kind"]
            data = _payload(row)
            if kind == "fixture":
                fixture = data
            elif kind == "team":
                location = str(data.get("location") or "")
                data["profile_url"] = f"/teams/{data['id']}"
                teams_by_location[location] = data
            elif kind == "player":
                player_id = int(data["player_id"])
                data["profile_url"] = f"/players/{player_id}"
                players_by_id[player_id] = data
            elif kind == "team_stat" and data.get("team_id") is not None:
                team_stats.setdefault(int(data["team_id"]), []).append(data)
            elif kind == "player_stat" and data.get("player_id") is not None:
                player_stats.setdefault(int(data["player_id"]), []).append(data)
            elif kind == "game_stat":
                game_stats.append(data)
            elif kind == "event":
                team_id = data.get("team_id")
                data["is_home"] = (
                    int(team_id) == int(teams_by_location["home"]["id"])
                    if team_id is not None and "home" in teams_by_location
                    else None
                )
                normalized = str(data.get("type") or "event").casefold()
                if "goal" in normalized:
                    data["original_type"] = data.get("type")
                    data["type"] = "goal"
                elif "substitution" in normalized:
                    data["type"] = "substitution"
                    data["player_in"] = data.get("related_player_name")
                    data["player_out"] = data.get("player")
                elif "card" in normalized:
                    data["type"] = "card"
                elif "shot" in normalized:
                    data["type"] = "shot"
                raw_event = data.pop("raw_event", None)
                data["ball_path"] = _event_ball_path(
                    raw_event,
                    is_home=data.get("is_home"),
                    event_type=str(data.get("type") or "event"),
                )
                data["player_positions"] = _event_player_positions(raw_event)
                data["detail"] = _event_detail(raw_event)
                events.append(data)
            elif kind == "timeline":
                team_id = data.get("team_id")
                data["is_home"] = (
                    int(team_id) == int(teams_by_location["home"]["id"])
                    if team_id is not None and "home" in teams_by_location
                    else None
                )
                raw_timeline = data.pop("raw_timeline", None)
                data["ball_path"] = _event_ball_path(
                    raw_timeline,
                    is_home=data.get("is_home"),
                    event_type=str(data.get("type") or data.get("text") or "timeline"),
                )
                timeline.append(data)
            elif kind == "commentary":
                commentary.append(data)
            elif kind == "score":
                scores.append(data)
            elif kind == "venue":
                venue = data
            elif kind == "weather":
                weather = data
            elif kind == "sidelined":
                sidelined.append(data)
            elif kind == "raw_fact":
                raw_fact = data
            elif kind == "advanced":
                advanced = data
            elif kind == "match_fact":
                normalized_match_facts.append(data)
            elif kind == "video_reference":
                video_reference = data
            elif kind == "video_event":
                video_events.append(data)
            elif kind == "video_cv_track":
                video_cv_tracks.append(data)
            elif kind == "ball_coordinate":
                ball_coordinates.append(data)
            elif kind == "standing":
                standings.append(data)
            elif kind == "h2h":
                head_to_head.append(data)

        if fixture is None:
            raise LookupError(f"Fixture {fixture_id} not found in BigQuery")

        home = teams_by_location.get("home")
        away = teams_by_location.get("away")
        if home is None or away is None:
            raise LookupError(
                f"Fixture {fixture_id} is missing home/away participants in BigQuery"
            )

        team_keywords = (
            "goal",
            "expected goal",
            "xg",
            "possession",
            "shot",
            "pass",
            "corner",
            "foul",
            "offside",
            "save",
        )
        player_keywords = (
            "rating",
            "minute",
            "goal",
            "assist",
            "expected goal",
            "xg",
            "shot",
            "pass",
            "key pass",
            "duel",
            "tackle",
            "interception",
            "clearance",
            "save",
        )

        for team in (home, away):
            team["stats"] = _rank_stats(
                team_stats.get(int(team["id"]), []),
                team_keywords,
                30,
            )

        players = []
        for player in players_by_id.values():
            player["match_stats"] = _rank_stats(
                player_stats.get(int(player["player_id"]), []),
                player_keywords,
                40,
            )
            players.append(player)

        players.sort(
            key=lambda player: (
                0 if player.get("team_location") == "home" else 1,
                player.get("formation_position") or 999,
                player.get("jersey_number") or 999,
            )
        )

        default_game_stats = _comparison_stats(
            team_stats.get(int(home["id"]), []),
            team_stats.get(int(away["id"]), []),
            (
                "possession",
                "expected goal",
                "xg",
                "shots on target",
                "shot",
                "pass",
                "corner",
                "foul",
                "offside",
                "save",
            ),
            10,
        )
        extra_game_stats = _rank_stats(
            game_stats,
            ("attendance", "duration", "weather"),
            3,
        )

        events.sort(
            key=lambda event: (
                event.get("minute") if event.get("minute") is not None else 999,
                event.get("extra_minute") if event.get("extra_minute") is not None else 0,
                event.get("id") if event.get("id") is not None else 0,
            )
        )

        timeline.sort(
            key=lambda item: (
                item.get("minute") if item.get("minute") is not None else 999,
                item.get("extra_minute") if item.get("extra_minute") is not None else 0,
                item.get("sort_order") if item.get("sort_order") is not None else 999,
                item.get("id") if item.get("id") is not None else 0,
            )
        )

        commentary.sort(
            key=lambda item: (
                item.get("sort_order") if item.get("sort_order") is not None else -1,
                item.get("id") if item.get("id") is not None else -1,
            ),
            reverse=True,
        )

        def _timer_seconds(item: dict[str, Any]) -> tuple[int, int]:
            timer = str(item.get("timer") or "")
            try:
                minute, second = timer.split(":", 1)
                return int(minute), int(second)
            except (TypeError, ValueError):
                return 999, 999

        ball_coordinates.sort(
            key=lambda item: (
                item.get("period_id") if item.get("period_id") is not None else 999999999,
                *_timer_seconds(item),
                item.get("id") if item.get("id") is not None else 0,
            )
        )
        video_events.sort(
            key=lambda item: (
                item.get("sequence") if item.get("sequence") is not None else 999999999,
                item.get("video_start_seconds") if item.get("video_start_seconds") is not None else 999999999,
            )
        )

        video_cv_tracks.sort(
            key=lambda item: (
                item.get("match_event_id") if item.get("match_event_id") is not None else 999999999,
                item.get("video_time_seconds") if item.get("video_time_seconds") is not None else 999999999,
                item.get("frame_index") if item.get("frame_index") is not None else 999999999,
            )
        )

        head_to_head.sort(
            key=lambda item: str(item.get("starting_at") or ""),
            reverse=True,
        )

        return {
            "fixture": fixture,
            "home_team": home,
            "away_team": away,
            "game_stats": default_game_stats + extra_game_stats,
            "players": players,
            "events": events,
            "timeline": timeline,
            "commentary": commentary,
            "scores": scores,
            "venue": venue,
            "weather": weather,
            "sidelined": sidelined,
            "raw_fact": raw_fact,
            "ball_coordinates": ball_coordinates,
            "pressure": advanced.get("pressure"),
            "xg_fixture": advanced.get("xg_fixture"),
            "trends": advanced.get("trends"),
            "expected_lineups": advanced.get("expected_lineups"),
            "match_facts": normalized_match_facts or advanced.get("match_facts") or [],
            "ai_overviews": advanced.get("ai_overviews") or [],
            "video_reference": video_reference,
            "video_events": video_events,
            "video_cv_tracks": video_cv_tracks,
            "standings": standings,
            "head_to_head": head_to_head,
            "source": "bigquery",
        }

    def get_team_view(
        self,
        team_id: int,
        season_id: int,
        league_id: int | None = None,
    ) -> dict[str, Any]:
        """Return team profile + concise stats + players + 10 recent fixtures."""

        rows = self._query(
            f"""
            WITH selected_team AS (
              SELECT *
              FROM {self._table("teams")}
              WHERE team_id = @team_id
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                ORDER BY source_fetched_at DESC, updated_at DESC
              ) = 1
            ),
            team_stats AS (
              SELECT
                s.fixture_id,
                s.type_id,
                s.value,
                ty.name,
                ty.code,
                ty.developer_name,
                ty.stat_group
              FROM {self._table("statistics")} s
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE s.team_id = @team_id
                AND s.season_id = @season_id
                AND (@league_id IS NULL OR s.league_id = @league_id)
            ),
            team_feature AS (
              SELECT
                matches,
                minutes,
                features,
                feature_version,
                updated_at
              FROM {self._table("entity_feature_mart")}
              WHERE entity_type = 'team'
                AND entity_id = @team_id
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              ORDER BY updated_at DESC
              LIMIT 1
            ),
            team_players AS (
              SELECT
                p.player_id,
                COALESCE(p.display_name, p.name, p.common_name) AS name,
                p.position_id,
                p.image_path
              FROM {self._table("players")} p
              WHERE p.season_id = @season_id
                AND (@league_id IS NULL OR p.league_id = @league_id)
                AND p.player_id IN (
                  SELECT DISTINCT player_id
                  FROM {self._table("fixture_lineups")}
                  WHERE team_id = @team_id
                    AND season_id = @season_id
                    AND (@league_id IS NULL OR league_id = @league_id)
                )
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY p.player_id
                ORDER BY p.updated_at DESC
              ) = 1
            ),
            team_results AS (
              SELECT
                COUNT(DISTINCT f.fixture_id) AS matches_played,
                COUNT(DISTINCT IF(me.winner IS TRUE, f.fixture_id, NULL)) AS wins,
                COUNT(DISTINCT IF(
                  NOT EXISTS (
                    SELECT 1
                    FROM {self._table("fixture_participants")} allp
                    WHERE allp.fixture_id = f.fixture_id
                      AND allp.winner IS TRUE
                  ),
                  f.fixture_id,
                  NULL
                )) AS draws
              FROM {self._table("fixtures")} f
              JOIN {self._table("fixture_participants")} me
                ON me.fixture_id = f.fixture_id
               AND me.team_id = @team_id
              WHERE f.season_id = @season_id
                AND (@league_id IS NULL OR f.league_id = @league_id)
                AND f.starting_at <= CURRENT_TIMESTAMP()
            ),
            recent_fixture_ids AS (
              SELECT f.fixture_id
              FROM {self._table("fixtures")} f
              WHERE f.season_id = @season_id
                AND (@league_id IS NULL OR f.league_id = @league_id)
                AND EXISTS (
                  SELECT 1
                  FROM {self._table("fixture_participants")} fp
                  WHERE fp.fixture_id = f.fixture_id
                    AND fp.team_id = @team_id
                )
              ORDER BY f.starting_at DESC
              LIMIT 10
            ),
            recent_fixtures AS (
              SELECT
                f.fixture_id,
                f.name,
                CAST(f.starting_at AS STRING) AS starting_at,
                f.league_id,
                f.season_id,
                MAX(IF(fp.location = 'home', fp.team_id, NULL)) AS home_team_id,
                MAX(IF(fp.location = 'home', t.name, NULL)) AS home_team,
                MAX(IF(fp.location = 'away', fp.team_id, NULL)) AS away_team_id,
                MAX(IF(fp.location = 'away', t.name, NULL)) AS away_team
              FROM recent_fixture_ids r
              JOIN {self._table("fixtures")} f USING (fixture_id)
              LEFT JOIN {self._table("fixture_participants")} fp USING (fixture_id)
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = fp.team_id
               AND t.league_id = fp.league_id
               AND t.season_id = fp.season_id
              GROUP BY f.fixture_id, f.name, f.starting_at, f.league_id, f.season_id
            )
            SELECT
              'team' AS row_kind,
              TO_JSON_STRING(STRUCT(
                team_id AS id,
                name,
                short_code,
                image_path AS logo,
                league_id AS competition_id,
                season_id
              )) AS payload
            FROM selected_team

            UNION ALL

            SELECT
              'stat' AS row_kind,
              TO_JSON_STRING(STRUCT(
                fixture_id,
                type_id,
                name,
                code,
                developer_name,
                stat_group,
                value
              )) AS payload
            FROM team_stats

            UNION ALL

            SELECT
              'player' AS row_kind,
              TO_JSON_STRING(STRUCT(
                player_id,
                name,
                position_id,
                image_path AS image
              )) AS payload
            FROM team_players

            UNION ALL

            SELECT
              'feature_profile' AS row_kind,
              TO_JSON_STRING(STRUCT(
                matches,
                minutes,
                features,
                feature_version
              )) AS payload
            FROM team_feature

            UNION ALL

            SELECT
              'summary' AS row_kind,
              TO_JSON_STRING(STRUCT(
                matches_played,
                wins,
                draws,
                GREATEST(matches_played - wins - draws, 0) AS losses,
                (wins * 3 + draws) AS points
              )) AS payload
            FROM team_results

            UNION ALL

            SELECT
              'fixture' AS row_kind,
              TO_JSON_STRING(STRUCT(
                fixture_id AS id,
                name,
                starting_at,
                league_id AS competition_id,
                season_id,
                home_team_id,
                home_team,
                away_team_id,
                away_team
              )) AS payload
            FROM recent_fixtures
            """,
            [
                bigquery.ScalarQueryParameter("team_id", "INT64", team_id),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("league_id", "INT64", league_id),
            ],
        )

        team: dict[str, Any] | None = None
        stats: list[dict[str, Any]] = []
        players: list[dict[str, Any]] = []
        fixtures: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        feature_profile: dict[str, Any] | None = None

        for row in rows:
            kind = row["row_kind"]
            data = _payload(row)
            if kind == "team":
                team = data
                team["profile_url"] = f"/teams/{team_id}"
            elif kind == "stat":
                stats.append(data)
            elif kind == "player":
                data["profile_url"] = f"/players/{data['player_id']}"
                players.append(data)
            elif kind == "fixture":
                data["profile_url"] = f"/games/{data['id']}"
                fixtures.append(data)
            elif kind == "summary":
                summary = data
            elif kind == "feature_profile":
                feature_profile = data

        if team is None:
            raise LookupError(f"Team {team_id} not found for season {season_id}")

        season_stats = _rank_stats(
            _profile_stat_rows(
                stats,
                matches_played=int(summary.get("matches_played") or 0),
            ),
            (
                "goal",
                "expected goal",
                "xg",
                "possession",
                "shot",
                "pass",
                "clean sheet",
                "corner",
                "foul",
                "offside",
            ),
            30,
        )

        # Results-derived values are authoritative for season result cards.
        derived_stats = [
            {"name": "Points", "developer_name": "points", "value": summary.get("points")},
            {"name": "Matches", "developer_name": "matches_played", "value": summary.get("matches_played")},
            {"name": "Wins", "developer_name": "wins", "value": summary.get("wins")},
            {"name": "Draws", "developer_name": "draws", "value": summary.get("draws")},
            {"name": "Losses", "developer_name": "losses", "value": summary.get("losses")},
        ]

        return {
            "team": team,
            "summary": summary,
            "stats": derived_stats + season_stats,
            "players": sorted(players, key=lambda player: str(player.get("name") or "")),
            "recent_fixtures": fixtures,
            "feature_profile": feature_profile,
            "source": "bigquery",
        }

    def get_player_view(
        self,
        player_id: int,
        season_id: int,
        league_id: int | None = None,
    ) -> dict[str, Any]:
        """Return player profile + concise stats + team + 10 recent fixtures."""

        rows = self._query(
            f"""
            WITH selected_player AS (
              SELECT *
              FROM {self._table("players")}
              WHERE player_id = @player_id
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                ORDER BY source_fetched_at DESC, updated_at DESC
              ) = 1
            ),
            player_stats AS (
              SELECT
                s.fixture_id,
                s.type_id,
                s.value,
                ty.name,
                ty.code,
                ty.developer_name,
                ty.stat_group
              FROM {self._table("statistics")} s
              LEFT JOIN {self._table("types")} ty USING (type_id)
              WHERE s.player_id = @player_id
                AND s.season_id = @season_id
                AND (@league_id IS NULL OR s.league_id = @league_id)
            ),
            player_feature AS (
              SELECT
                team_id,
                position_id,
                matches,
                minutes,
                features,
                feature_version,
                updated_at
              FROM {self._table("entity_feature_mart")}
              WHERE entity_type = 'player'
                AND entity_id = @player_id
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              ORDER BY updated_at DESC
              LIMIT 1
            ),
            player_teams AS (
              SELECT DISTINCT
                t.team_id,
                t.name,
                t.short_code,
                t.image_path AS logo
              FROM {self._table("fixture_lineups")} l
              JOIN {self._table("teams")} t
                ON t.team_id = l.team_id
               AND t.league_id = l.league_id
               AND t.season_id = l.season_id
              WHERE l.player_id = @player_id
                AND l.season_id = @season_id
                AND (@league_id IS NULL OR l.league_id = @league_id)
            ),
            player_summary AS (
              SELECT
                COUNT(DISTINCT l.fixture_id) AS appearances,
                COUNT(DISTINCT IF(l.lineup_type_id = 11, l.fixture_id, NULL)) AS starts
              FROM {self._table("fixture_lineups")} l
              JOIN {self._table("fixtures")} f USING (fixture_id)
              WHERE l.player_id = @player_id
                AND l.season_id = @season_id
                AND (@league_id IS NULL OR l.league_id = @league_id)
                AND f.starting_at <= CURRENT_TIMESTAMP()
            ),
            recent_fixture_ids AS (
              SELECT f.fixture_id
              FROM {self._table("fixtures")} f
              WHERE f.season_id = @season_id
                AND (@league_id IS NULL OR f.league_id = @league_id)
                AND EXISTS (
                  SELECT 1
                  FROM {self._table("fixture_lineups")} l
                  WHERE l.fixture_id = f.fixture_id
                    AND l.player_id = @player_id
                )
              ORDER BY f.starting_at DESC
              LIMIT 10
            ),
            recent_fixtures AS (
              SELECT
                f.fixture_id,
                f.name,
                CAST(f.starting_at AS STRING) AS starting_at,
                f.league_id,
                f.season_id,
                MAX(IF(fp.location = 'home', fp.team_id, NULL)) AS home_team_id,
                MAX(IF(fp.location = 'home', t.name, NULL)) AS home_team,
                MAX(IF(fp.location = 'away', fp.team_id, NULL)) AS away_team_id,
                MAX(IF(fp.location = 'away', t.name, NULL)) AS away_team
              FROM recent_fixture_ids r
              JOIN {self._table("fixtures")} f USING (fixture_id)
              LEFT JOIN {self._table("fixture_participants")} fp USING (fixture_id)
              LEFT JOIN {self._table("teams")} t
                ON t.team_id = fp.team_id
               AND t.league_id = fp.league_id
               AND t.season_id = fp.season_id
              GROUP BY f.fixture_id, f.name, f.starting_at, f.league_id, f.season_id
            )
            SELECT
              'player' AS row_kind,
              TO_JSON_STRING(STRUCT(
                player_id AS id,
                COALESCE(display_name, name, common_name) AS name,
                image_path AS image,
                position_id,
                detailed_position_id,
                height,
                weight,
                CAST(date_of_birth AS STRING) AS date_of_birth,
                nationality_id,
                league_id AS competition_id,
                season_id
              )) AS payload
            FROM selected_player

            UNION ALL

            SELECT
              'stat' AS row_kind,
              TO_JSON_STRING(STRUCT(
                fixture_id,
                type_id,
                name,
                code,
                developer_name,
                stat_group,
                value
              )) AS payload
            FROM player_stats

            UNION ALL

            SELECT
              'feature_profile' AS row_kind,
              TO_JSON_STRING(STRUCT(
                team_id,
                position_id,
                matches,
                minutes,
                features,
                feature_version
              )) AS payload
            FROM player_feature

            UNION ALL

            SELECT
              'summary' AS row_kind,
              TO_JSON_STRING(STRUCT(
                appearances,
                starts
              )) AS payload
            FROM player_summary

            UNION ALL

            SELECT
              'team' AS row_kind,
              TO_JSON_STRING(STRUCT(
                team_id AS id,
                name,
                short_code,
                logo
              )) AS payload
            FROM player_teams

            UNION ALL

            SELECT
              'fixture' AS row_kind,
              TO_JSON_STRING(STRUCT(
                fixture_id AS id,
                name,
                starting_at,
                league_id AS competition_id,
                season_id,
                home_team_id,
                home_team,
                away_team_id,
                away_team
              )) AS payload
            FROM recent_fixtures
            """,
            [
                bigquery.ScalarQueryParameter("player_id", "INT64", player_id),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("league_id", "INT64", league_id),
            ],
        )

        player: dict[str, Any] | None = None
        stats: list[dict[str, Any]] = []
        teams: list[dict[str, Any]] = []
        fixtures: list[dict[str, Any]] = []
        summary: dict[str, Any] = {}
        feature_profile: dict[str, Any] | None = None

        for row in rows:
            kind = row["row_kind"]
            data = _payload(row)
            if kind == "player":
                player = data
                player["profile_url"] = f"/players/{player_id}"
            elif kind == "stat":
                stats.append(data)
            elif kind == "team":
                data["profile_url"] = f"/teams/{data['id']}"
                teams.append(data)
            elif kind == "fixture":
                data["profile_url"] = f"/games/{data['id']}"
                fixtures.append(data)
            elif kind == "summary":
                summary = data
            elif kind == "feature_profile":
                feature_profile = data

        if player is None:
            raise LookupError(f"Player {player_id} not found for season {season_id}")

        season_stats = _rank_stats(
            _profile_stat_rows(
                stats,
                matches_played=int(summary.get("appearances") or 0),
            ),
            (
                "rating",
                "minute",
                "goal",
                "assist",
                "expected goal",
                "xg",
                "shot",
                "pass",
                "key pass",
                "tackle",
                "interception",
                "duel",
                "save",
                "clean sheet",
            ),
            40,
        )

        derived_stats = [
            {"name": "Appearances", "developer_name": "appearances", "value": summary.get("appearances")},
            {"name": "Starts", "developer_name": "starts", "value": summary.get("starts")},
        ]

        return {
            "player": player,
            "summary": summary,
            "stats": derived_stats + season_stats,
            "teams": teams,
            "recent_fixtures": fixtures,
            "feature_profile": feature_profile,
            "source": "bigquery",
        }
    def get_similar_players(
        self,
        player_id: int,
        season_id: int,
        league_id: int | None = None,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Return role-aware player similarity from standardized feature vectors."""

        rows = self._query(
            f"""
            WITH target AS (
              SELECT position_id
              FROM {self._table("entity_feature_mart")}
              WHERE entity_type = 'player'
                AND entity_id = @player_id
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              ORDER BY updated_at DESC
              LIMIT 1
            ),
            eligible AS (
              SELECT
                m.entity_id,
                m.team_id,
                m.position_id,
                m.features
              FROM {self._table("entity_feature_mart")} m
              CROSS JOIN target t
              WHERE m.entity_type = 'player'
                AND m.season_id = @season_id
                AND (@league_id IS NULL OR m.league_id = @league_id)
                AND (
                  t.position_id IS NULL
                  OR m.position_id IS NULL
                  OR m.position_id = t.position_id
                )
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY m.entity_id
                ORDER BY m.updated_at DESC
              ) = 1
            ),
            raw_vectors AS (
              SELECT
                e.entity_id,
                e.team_id,
                SAFE_CAST(JSON_VALUE(metric, '$.type_id') AS INT64) AS type_id,
                SAFE_CAST(JSON_VALUE(metric, '$.avg_value') AS FLOAT64) AS value
              FROM eligible e,
              UNNEST(IFNULL(JSON_QUERY_ARRAY(e.features), [])) metric
              WHERE SAFE_CAST(JSON_VALUE(metric, '$.avg_value') AS FLOAT64) IS NOT NULL
            ),
            metric_distribution AS (
              SELECT
                type_id,
                AVG(value) AS mean_value,
                STDDEV_POP(value) AS std_value
              FROM raw_vectors
              GROUP BY type_id
              HAVING COUNT(DISTINCT entity_id) >= 3
            ),
            normalized AS (
              SELECT
                v.entity_id,
                v.team_id,
                v.type_id,
                SAFE_DIVIDE(v.value - d.mean_value, NULLIF(d.std_value, 0)) AS z
              FROM raw_vectors v
              JOIN metric_distribution d USING (type_id)
            ),
            target_vector AS (
              SELECT type_id, z
              FROM normalized
              WHERE entity_id = @player_id
                AND z IS NOT NULL
            ),
            candidate_scores AS (
              SELECT
                n.entity_id,
                MAX(n.team_id) AS team_id,
                COUNT(*) AS shared_metrics,
                SAFE_DIVIDE(
                  SUM(t.z * n.z),
                  SQRT(SUM(t.z * t.z) * SUM(n.z * n.z))
                ) AS similarity
              FROM normalized n
              JOIN target_vector t USING (type_id)
              WHERE n.entity_id != @player_id
                AND n.z IS NOT NULL
              GROUP BY n.entity_id
              HAVING shared_metrics >= 4
            ),
            player_names AS (
              SELECT
                player_id,
                COALESCE(display_name, name, common_name) AS name,
                image_path AS image,
                position_id
              FROM {self._table("players")}
              WHERE season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY player_id
                ORDER BY updated_at DESC
              ) = 1
            ),
            team_names AS (
              SELECT team_id, name
              FROM {self._table("teams")}
              WHERE season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY team_id
                ORDER BY updated_at DESC
              ) = 1
            )
            SELECT
              score.entity_id AS player_id,
              p.name,
              p.image,
              p.position_id,
              score.team_id,
              team.name AS team_name,
              score.shared_metrics,
              score.similarity
            FROM candidate_scores score
            LEFT JOIN player_names p ON p.player_id = score.entity_id
            LEFT JOIN team_names team ON team.team_id = score.team_id
            WHERE score.similarity IS NOT NULL
            ORDER BY score.similarity DESC, score.shared_metrics DESC, p.name
            LIMIT @limit
            """,
            [
                bigquery.ScalarQueryParameter("player_id", "INT64", player_id),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("league_id", "INT64", league_id),
                bigquery.ScalarQueryParameter("limit", "INT64", max(1, min(limit, 12))),
            ],
        )
        return [dict(row.items()) for row in rows]

    def get_similar_teams(
        self,
        team_id: int,
        season_id: int,
        league_id: int | None = None,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Return team-style similarity from standardized feature vectors."""

        rows = self._query(
            f"""
            WITH eligible AS (
              SELECT entity_id, features
              FROM {self._table("entity_feature_mart")}
              WHERE entity_type = 'team'
                AND season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY entity_id
                ORDER BY updated_at DESC
              ) = 1
            ),
            raw_vectors AS (
              SELECT
                e.entity_id,
                SAFE_CAST(JSON_VALUE(metric, '$.type_id') AS INT64) AS type_id,
                SAFE_CAST(JSON_VALUE(metric, '$.avg_value') AS FLOAT64) AS value
              FROM eligible e,
              UNNEST(IFNULL(JSON_QUERY_ARRAY(e.features), [])) metric
              WHERE SAFE_CAST(JSON_VALUE(metric, '$.avg_value') AS FLOAT64) IS NOT NULL
            ),
            metric_distribution AS (
              SELECT
                type_id,
                AVG(value) AS mean_value,
                STDDEV_POP(value) AS std_value
              FROM raw_vectors
              GROUP BY type_id
              HAVING COUNT(DISTINCT entity_id) >= 3
            ),
            normalized AS (
              SELECT
                v.entity_id,
                v.type_id,
                SAFE_DIVIDE(v.value - d.mean_value, NULLIF(d.std_value, 0)) AS z
              FROM raw_vectors v
              JOIN metric_distribution d USING (type_id)
            ),
            target_vector AS (
              SELECT type_id, z
              FROM normalized
              WHERE entity_id = @team_id
                AND z IS NOT NULL
            ),
            scores AS (
              SELECT
                n.entity_id,
                COUNT(*) AS shared_metrics,
                SAFE_DIVIDE(
                  SUM(t.z * n.z),
                  SQRT(SUM(t.z * t.z) * SUM(n.z * n.z))
                ) AS similarity
              FROM normalized n
              JOIN target_vector t USING (type_id)
              WHERE n.entity_id != @team_id
                AND n.z IS NOT NULL
              GROUP BY n.entity_id
              HAVING shared_metrics >= 4
            ),
            team_names AS (
              SELECT
                team_id,
                name,
                short_code,
                image_path AS logo
              FROM {self._table("teams")}
              WHERE season_id = @season_id
                AND (@league_id IS NULL OR league_id = @league_id)
              QUALIFY ROW_NUMBER() OVER (
                PARTITION BY team_id
                ORDER BY updated_at DESC
              ) = 1
            )
            SELECT
              score.entity_id AS team_id,
              team.name,
              team.short_code,
              team.logo,
              score.shared_metrics,
              score.similarity
            FROM scores score
            LEFT JOIN team_names team ON team.team_id = score.entity_id
            WHERE score.similarity IS NOT NULL
            ORDER BY score.similarity DESC, score.shared_metrics DESC, team.name
            LIMIT @limit
            """,
            [
                bigquery.ScalarQueryParameter("team_id", "INT64", team_id),
                bigquery.ScalarQueryParameter("season_id", "INT64", season_id),
                bigquery.ScalarQueryParameter("league_id", "INT64", league_id),
                bigquery.ScalarQueryParameter("limit", "INT64", max(1, min(limit, 12))),
            ],
        )
        return [dict(row.items()) for row in rows]

