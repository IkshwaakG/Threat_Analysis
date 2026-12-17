"""Secure FastAPI surface for the GoodGame web/AR/VR frontends."""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from goodgame.serving.repository_factory import create_serving_repository
from goodgame.video_stats import player_snapshots


logger = logging.getLogger("goodgame.web")

_PRODUCTION = os.environ.get("GOODGAME_ENV", "development").strip().casefold() == "production"
_DOCS_ENABLED = not _PRODUCTION or os.environ.get("GOODGAME_ENABLE_DOCS", "").strip().casefold() in {
    "1",
    "true",
    "yes",
}

app = FastAPI(
    title="GoodGame API",
    version="0.4.0",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

_allowed_origins = [
    item.strip()
    for item in os.environ.get(
        "GOODGAME_WEB_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if item.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["Accept", "Content-Type"],
)


# Per-instance protection against accidental/hostile query amplification.
# For a public Cloud Run deployment, pair this with Cloud Armor/API Gateway
# limits because this in-memory limiter is intentionally lightweight.
_RATE_LIMIT_PER_MINUTE = max(
    1,
    int(os.environ.get("GOODGAME_RATE_LIMIT_PER_MINUTE", "120")),
)
_rate_windows: dict[str, deque[float]] = defaultdict(deque)
_rate_lock = threading.Lock()


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.url.path != "/api/health":
        now = time.monotonic()
        client_key = request.client.host if request.client else "unknown"
        cutoff = now - 60.0

        with _rate_lock:
            window = _rate_windows[client_key]
            while window and window[0] < cutoff:
                window.popleft()
            if len(window) >= _RATE_LIMIT_PER_MINUTE:
                return JSONResponse(
                    {"detail": "Too many requests. Try again shortly."},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            window.append(now)

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=()",
    )

    if _PRODUCTION:
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' https://www.youtube.com/iframe_api https://www.youtube.com/s/; "
            "frame-src https://www.youtube-nocookie.com; "
            "media-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    return response


def _repository():
    return create_serving_repository()


def _service_error(error: Exception) -> HTTPException:
    # Log the detailed provider/query error server-side, but do not expose
    # project IDs, table names, query text, or credentials to the browser.
    logger.exception("GoodGame data request failed", exc_info=error)
    if isinstance(error, LookupError):
        return HTTPException(
            status_code=404,
            detail="Requested football data was not found.",
        )
    return HTTPException(
        status_code=502,
        detail="Football data service is temporarily unavailable.",
    )


def _positive(value: int, field: str) -> int:
    if value <= 0:
        raise HTTPException(status_code=422, detail=f"{field} must be positive.")
    return value


def _stat_scalar(value: Any) -> str | int | float | bool | None:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        for key in ("total", "value", "count", "average"):
            nested = value.get(key)
            if isinstance(nested, (str, int, float, bool)) or nested is None:
                return nested
    return str(value)


def _visual_role(position_id: Any) -> str:
    try:
        current = int(position_id) if position_id is not None else None
    except (TypeError, ValueError):
        current = None
    return {
        24: "Goalkeeper",
        25: "Defender",
        26: "Midfielder",
        27: "Attacker",
    }.get(current, "Player")


_FORMATION_RE = re.compile(r"\d+")


def _formation_cell(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    parts = _FORMATION_RE.findall(str(value))
    if len(parts) >= 2:
        return int(parts[0]), int(parts[1])
    return None


def _visual_players(game: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [
        row
        for row in game.get("players", [])
        if isinstance(row, dict)
    ]

    result: list[dict[str, Any]] = []
    for side in ("home", "away"):
        side_rows = [row for row in rows if row.get("team_location") == side]
        parsed = [(row, _formation_cell(row.get("formation_field"))) for row in side_rows]
        line_numbers = sorted(
            {
                cell[0]
                for _, cell in parsed
                if cell is not None
            }
        )
        line_index = {line: index for index, line in enumerate(line_numbers)}

        for index, (row, cell) in enumerate(parsed):
            if cell is not None and line_numbers:
                line, slot = cell
                same_line = [
                    current
                    for _, current in parsed
                    if current is not None and current[0] == line
                ]
                max_slot = max(
                    (current[1] for current in same_line),
                    default=max(1, len(same_line)),
                )
                if len(line_numbers) == 1:
                    x = 28.0
                else:
                    # Starting formations must stay inside the team's own half.
                    # Home is rendered on the left, away is mirrored to the right.
                    x = 6.0 + (line_index[line] / (len(line_numbers) - 1)) * 40.0
                y = (slot / (max_slot + 1)) * 100.0
            else:
                role = _visual_role(row.get("position_id")).casefold()
                if "goal" in role:
                    x = 7.0
                elif "def" in role:
                    x = 19.0
                elif "mid" in role:
                    x = 32.0
                else:
                    x = 44.0
                y = ((index + 1) / (len(side_rows) + 1)) * 100.0

            if side == "away":
                x = 100.0 - x

            stats: dict[str, str | int | float | bool | None] = {}
            for stat in row.get("match_stats", []) or []:
                if not isinstance(stat, dict):
                    continue
                key = str(
                    stat.get("developer_name")
                    or stat.get("name")
                    or stat.get("type_id")
                    or "stat"
                ).strip().casefold()
                key = re.sub(r"[^a-z0-9]+", "_", key).strip("_")
                if key:
                    stats[key] = _stat_scalar(stat.get("value"))

            result.append(
                {
                    "player_id": row.get("player_id"),
                    "name": str(row.get("name") or f"Player {row.get('player_id', '')}"),
                    "number": row.get("jersey_number") or 0,
                    "captain": False,
                    "role": _visual_role(row.get("position_id")),
                    "formation_field": row.get("formation_field"),
                    "formation_position": row.get("formation_position"),
                    "x": round(max(2.0, min(98.0, x)), 2),
                    "y": round(max(2.0, min(98.0, y)), 2),
                    "team": side,
                    "color": "#32e58c" if side == "home" else "#edf3f0",
                    "stats": stats,
                }
            )

    return result


def _normalize_ball_coordinates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert provider unit-space ball samples to the API's 0..100 pitch.

    The feed may supply x/y as fractions, including minor float overshoot
    such as -0.00999999. Decide the scale once per fixture, not per sample,
    so near-corner positions on an already normalized pitch stay intact.
    """
    samples: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            x, y = float(row["x"]), float(row["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        samples.append({**row, "x": x, "y": y})

    unit_space = (
        len(samples) >= 4
        and all(-0.05 <= p[axis] <= 1.05 for p in samples for axis in ("x", "y"))
        and any(p[axis] >= 0.20 for p in samples for axis in ("x", "y"))
    )
    scale = 100.0 if unit_space else 1.0
    return [
        {
            **point,
            "x": round(max(0.0, min(100.0, point["x"] * scale)), 3),
            "y": round(max(0.0, min(100.0, point["y"] * scale)), 3),
        }
        for point in samples
    ]


def _selectable_events(game: dict[str, Any]) -> list[dict[str, Any]]:
    """Merge provider events + timeline into one selectable spatial event list."""
    visual_players = _visual_players(game)
    players_by_id = {
        int(player["player_id"]): player
        for player in visual_players
        if player.get("player_id") is not None
    }

    # 105 x 68 m reference pitch. IFAB goal opening is 7.32 m wide.
    GOAL_HALF_WIDTH_PERCENT = (7.32 / 68.0) * 50.0
    GOAL_CORNER_INSET_PERCENT = GOAL_HALF_WIDTH_PERCENT * 0.82
    GOAL_NET_DEPTH_PERCENT = (0.85 / 105.0) * 100.0
    PENALTY_SPOT_FROM_GOAL_PERCENT = (11.0 / 105.0) * 100.0
    PENALTY_SPOT_RIGHT_X = 100.0 - PENALTY_SPOT_FROM_GOAL_PERCENT
    PENALTY_SPOT_LEFT_X = PENALTY_SPOT_FROM_GOAL_PERCENT

    SHOT_LIKE_KINDS = {
        "shot",
        "shot_on_target",
        "shot_off_target",
        "blocked_shot",
        "woodwork",
        "penalty",
    }
    ATTEMPT_KINDS = {"goal", *SHOT_LIKE_KINDS}

    def category(item: dict[str, Any]) -> str:
        value = f"{item.get('type') or ''} {item.get('text') or ''}".casefold()
        if "substitution" in value:
            return "substitution"
        # Referee/VAR decisions are metadata, not scored goals or attempted
        # penalty kicks. Handle them before the generic goal/penalty tokens.
        if "penalty" in value and any(
            phrase in value
            for phrase in ("disallow", "cancel", "overturn", "rescinded", "withdrawn")
        ):
            return "penalty_disallowed"
        if re.search(r"\\bgoal\\b", value) and any(
            phrase in value
            for phrase in ("disallow", "cancel", "overturn", "ruled out")
        ):
            return "goal_disallowed"
        # "goalkeeper" is not a goal, and WOODWORK is not a scored attempt.
        if re.search(r"\bgoal\b", value):
            return "goal"
        if "woodwork" in value or "crossbar" in value or "goalpost" in value:
            return "woodwork"
        if "yellow" in value or "red" in value or "card" in value:
            return "card"
        if "corner" in value:
            return "corner"
        if "woodwork" in value or "hit the post" in value or "hit the bar" in value or "crossbar" in value:
            return "woodwork"
        if "blocked shot" in value or "shot blocked" in value:
            return "blocked_shot"
        if "shot on target" in value:
            return "shot_on_target"
        if "shot off target" in value:
            return "shot_off_target"
        if "shot" in value:
            return "shot"
        if "offside" in value:
            return "offside"
        if "penalty" in value:
            return "penalty"
        return re.sub(r"[^a-z0-9]+", "_", str(item.get("type") or "event").casefold()).strip("_") or "event"

    def player_for(item: dict[str, Any]) -> dict[str, Any] | None:
        player_id = item.get("player_id")
        if player_id is not None:
            try:
                current = players_by_id.get(int(player_id))
                if current is not None:
                    return current
            except (TypeError, ValueError):
                pass
        player_name = str(item.get("player") or "").strip().casefold()
        if player_name:
            for current in visual_players:
                if str(current.get("name") or "").strip().casefold() == player_name:
                    return current
        return None

    def player_name_for_id(value: Any) -> str | None:
        if value is None:
            return None
        try:
            player = players_by_id.get(int(value))
        except (TypeError, ValueError):
            player = None
        return str(player.get("name")) if player and player.get("name") else None

    home_team_id = game.get("home_team", {}).get("id")
    away_team_id = game.get("away_team", {}).get("id")

    def side(item: dict[str, Any]) -> str | None:
        # Timeline rows do not always carry is_home. Resolve ownership from the
        # actual participant/team id first so every attacking event is mirrored
        # into the opponent's half correctly.
        team_id = item.get("team_id")
        if team_id is not None:
            try:
                normalized_team_id = int(team_id)
                if home_team_id is not None and normalized_team_id == int(home_team_id):
                    return "home"
                if away_team_id is not None and normalized_team_id == int(away_team_id):
                    return "away"
            except (TypeError, ValueError):
                pass

        if item.get("is_home") is True:
            return "home"
        if item.get("is_home") is False:
            return "away"

        player = player_for(item)
        if player is not None:
            return str(player.get("team") or "") or None
        return None

    def event_half(item: dict[str, Any]) -> int:
        """Return regulation half from event match minute.

        Provider period ids are opaque identifiers, while event minute is
        directly usable for first/second-half attacking direction. Extra time
        continues alternating ends every period.
        """
        try:
            minute = int(item.get("minute") or 0)
        except (TypeError, ValueError):
            minute = 0
        # 45' and 90' are regulation stoppage-time anchors, not the next
        # period. Provider carries added time separately in extra_minute.
        if minute <= 45:
            return 1
        if minute <= 90:
            return 2
        if minute <= 105:
            return 3
        return 4

    def attacking_x(
        item: dict[str, Any],
        team_side: str | None,
        home_x: float,
        away_x: float,
    ) -> float:
        """Resolve attacking end, reversing sides after each regulation half."""
        half = event_half(item)
        reversed_ends = half in {2, 4}

        if team_side == "home":
            return away_x if reversed_ends else home_x
        if team_side == "away":
            return home_x if reversed_ends else away_x

        # Unknown ownership stays central instead of inventing direction.
        return 50.0

    ball_coordinates = _normalize_ball_coordinates(
        game.get("ball_coordinates", []) or []
    )

    def timer_seconds(value: Any) -> int | None:
        """Provider timer is match time in MM:SS."""
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            if ":" in text:
                minute, second = text.split(":", 1)
                return int(minute) * 60 + int(float(second))
            return int(float(text) * 60)
        except (TypeError, ValueError):
            return None

    coordinate_stream = [
        (point, timer_seconds(point.get("timer")))
        for point in ball_coordinates
    ]
    coordinate_stream = [
        (point, seconds)
        for point, seconds in coordinate_stream
        if seconds is not None
    ]
    coordinate_stream.sort(
        key=lambda item: (
            item[1],
            int(item[0].get("id") or 0),
        )
    )

    commentary_rows = [
        item
        for item in game.get("commentary", []) or []
        if isinstance(item, dict)
    ]

    def _clock_number(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _commentary_order(item: dict[str, Any]) -> tuple[int, int, int, int]:
        # Sort by actual match clock, then the provider's within-fixture
        # commentary order. Same minute can contain several distinct plays.
        return (
            _clock_number(item.get("minute"), 999),
            _clock_number(item.get("extra_minute")),
            _clock_number(item.get("sort_order", item.get("order")), 999999),
            _clock_number(item.get("id")),
        )

    commentary_rows.sort(key=_commentary_order)

    def _commentary_penalty_step(comment: dict[str, Any]) -> dict[str, Any] | None:
        message = " ".join(str(comment.get("comment") or "").split())
        lower = message.casefold()
        if not message or "penalty" not in lower:
            return None

        if "var" in lower and any(
            token in lower for token in ("review", "check", "potential")
        ):
            kind, label = "review", "VAR penalty review"
        elif any(phrase in lower for phrase in (
            "penalty awarded", "awarded a penalty", "penalty given to",
        )):
            kind, label = "award", "Penalty awarded"
        elif any(phrase in lower for phrase in (
            "given away a penalty", "conceded a penalty",
            "concedes a penalty", "gives away a penalty",
        )):
            kind, label = "conceded", "Penalty conceded"
        else:
            return None

        home_name = str(game.get("home_team", {}).get("name") or "").casefold()
        away_name = str(game.get("away_team", {}).get("name") or "").casefold()
        beneficiary = None
        if kind in {"award", "review"}:
            for side_name, name in (("home", home_name), ("away", away_name)):
                if name and any(
                    f"{phrase} {name}" in lower for phrase in (
                        "to", "for",
                    )
                ):
                    beneficiary = side_name
        else:
            for side_name, name in (("home", home_name), ("away", away_name)):
                if name and name in lower:
                    beneficiary = "away" if side_name == "home" else "home"

        if beneficiary is None:
            return None
        matched_names = [
            (lower.find(str(player.get("name") or "").strip().casefold()),
             str(player.get("name") or "").strip())
            for player in game.get("players", []) or []
            if isinstance(player, dict) and str(player.get("name") or "").strip()
            and str(player.get("name") or "").strip().casefold() in lower
        ]
        matched_names.sort(key=lambda entry: entry[0])
        actor = matched_names[0][1] if matched_names else None
        return {
            "kind": kind,
            "label": label,
            "minute": comment.get("minute"),
            "extra_minute": comment.get("extra_minute"),
            "sort_order": comment.get("sort_order", comment.get("order")),
            "commentary_id": comment.get("id"),
            "actor_name": actor,
            "team_side": beneficiary,
            "commentary": message,
            "evidence": "provider_commentary",
        }

    penalty_commentary_steps = [
        step for comment in commentary_rows
        if (step := _commentary_penalty_step(comment)) is not None
    ]

    trends_value = game.get("trends") or []
    if isinstance(trends_value, str):
        try:
            import json
            trends_value = json.loads(trends_value)
        except (TypeError, ValueError):
            trends_value = []
    trend_rows = [item for item in trends_value if isinstance(item, dict)] if isinstance(trends_value, list) else []

    trend_type_labels: dict[int, dict[str, Any]] = {}
    for stat_group in (
        game.get("game_stats", []) or [],
        game.get("home_team", {}).get("stats", []) or [],
        game.get("away_team", {}).get("stats", []) or [],
    ):
        for stat in stat_group:
            if not isinstance(stat, dict) or stat.get("type_id") is None:
                continue
            try:
                type_id = int(stat["type_id"])
            except (TypeError, ValueError):
                continue
            trend_type_labels[type_id] = {
                "name": stat.get("name"),
                "developer_name": stat.get("developer_name"),
            }

    def commentary_player_for_role(
        text: str,
        role: str,
        *,
        exclude_player_id: Any = None,
    ) -> dict[str, Any] | None:
        """Resolve a named player from commentary only when role wording supports it."""
        lower = str(text or "").casefold()
        if not lower:
            return None

        players = [
            row for row in game.get("players", []) or []
            if isinstance(row, dict) and row.get("name")
        ]
        mentions: list[tuple[dict[str, Any], int]] = []
        for player in players:
            if exclude_player_id is not None and str(player.get("player_id")) == str(exclude_player_id):
                continue
            name = str(player.get("name") or "").strip()
            if not name:
                continue
            pos = lower.find(name.casefold())
            if pos >= 0:
                mentions.append((player, pos))

        if not mentions:
            return None

        if role == "shooter":
            anchors = [
                lower.find(token)
                for token in (
                    " shot",
                    " strike",
                    " attempt",
                    " header",
                    " heads the ball",
                    " headed the ball",
                    " shoots",
                    " fires",
                )
                if lower.find(token) >= 0
            ]
        else:
            anchors = [
                lower.find(token)
                for token in (
                    "assist",
                    "assisted by",
                    "comes from",
                    "cross",
                    "through ball",
                    "cutback",
                )
                if lower.find(token) >= 0
            ]

        if not anchors:
            return None

        def score(entry: tuple[dict[str, Any], int]) -> float:
            _, position = entry
            weighted: list[float] = []
            for anchor_position in anchors:
                delta = anchor_position - position
                if role == "shooter":
                    # "Xavi Simons ... takes a shot": prefer the named player
                    # immediately before the shot/strike wording. Names after
                    # it are often the goalkeeper/defender in save/block text.
                    weighted.append(
                        delta * 0.55 if delta >= 0 else abs(delta) * 1.8 + 15.0
                    )
                else:
                    # "assisted by Richarlison" / "cross from Kudus": the
                    # assister normally follows the assist/cross wording.
                    weighted.append(
                        abs(delta) * 0.55 if delta <= 0 else delta * 1.6 + 10.0
                    )
            return min(weighted)

        player, position = min(mentions, key=score)
        if score((player, position)) > 110:
            return None
        return player

    def defensive_actor_from_comment(
        item: dict[str, Any],
        comment: str,
        outcome: str,
        *,
        attacker_side: str | None = None,
    ) -> dict[str, Any] | None:
        """Find an explicitly named saver/blocker on the opposing team.

        Never promote the shooter or an assister to defensive actor, and do
        not guess a name from a keeper's lineup position alone.
        """
        attacker_side = attacker_side or side(item)
        if attacker_side not in {"home", "away"}:
            return None
        defender_side = "away" if attacker_side == "home" else "home"
        phrase = " ".join(str(comment or "").casefold().split())
        verbs = (
            r"\b(?:sav(?:e|es|ed|ing)|den(?:y|ies|ied)|stopp?ed|"
            r"parr(?:y|ies|ied))\b"
            if outcome == "save"
            else r"\b(?:block(?:s|ed|ing)?|deflect(?:s|ed|ing)?)\b"
        )
        candidates: list[tuple[int, dict[str, Any]]] = []
        for player in game.get("players", []) or []:
            if not isinstance(player, dict):
                continue
            if player.get("team_location") != defender_side:
                continue
            name = " ".join(str(player.get("name") or "").casefold().split())
            if not name:
                continue
            for mention in re.finditer(r"\b" + re.escape(name) + r"\b", phrase):
                prefix = phrase[max(0, mention.start() - 120):mention.start()]
                suffix = phrase[mention.end():mention.end() + 90]
                # "saved in the top corner by Robin Roefs"
                by_actor = re.search(
                    verbs + r".{0,105}\bby\s+(?:[\w'-]+\s+){0,3}$",
                    prefix,
                )
                # "Robin Roefs from Sunderland makes a great save"
                actor_verb = re.search(
                    (r"\b(?:makes?.{0,35}save|saves?|saved|denies|stops|parries)\b"
                     if outcome == "save"
                     else r"\b(?:blocks?|deflects?|makes?.{0,35}block)\b"),
                    suffix,
                )
                if by_actor:
                    candidates.append((0, player))
                elif actor_verb:
                    candidates.append((1, player))
        if not candidates:
            return None
        candidates.sort(key=lambda entry: entry[0])
        return candidates[0][1]

    def defensive_actor_spatial(
        item: dict[str, Any],
        spatial_data: dict[str, Any],
        context: dict[str, Any],
    ) -> None:
        hint = str(context.get("shot_outcome_hint") or "").casefold()
        if hint not in {"saved", "blocked"}:
            return
        outcome = "save" if hint == "saved" else "block"
        spatial_data["outcome_kind"] = outcome
        spatial_data.pop("outcome_marker", None)

        defender = defensive_actor_from_comment(
            item, str(item.get("commentary_text") or ""), outcome
        )
        if defender is None:
            return  # Unknown actor: keep only the result label, never an icon.
        actor_id = defender.get("player_id")
        point = player_position_anchor(item, actor_id)
        anchor_source = "event_player_positions" if point else None
        if point is None:
            path = spatial_data.get("ball_path")
            end = path.get("end") if isinstance(path, dict) else None
            if isinstance(end, dict) and end.get("x") is not None and end.get("y") is not None:
                point = {"x": float(end["x"]), "y": float(end["y"])}
                anchor_source = "inferred_contact_point"
        if point is None:
            point = semantic_shot_end(item, side(item), context, str(spatial_data.get("kind") or "shot"))
            anchor_source = "inferred_contact_point"

        role = _visual_role(defender.get("position_id"))
        spatial_data.update({
            "outcome_actor_id": actor_id,
            "outcome_actor_name": str(defender.get("name") or "").strip(),
            "outcome_actor_role": role,
            "outcome_actor_team": defender.get("team_location"),
            "outcome_actor_anchor": point,
            "outcome_actor_anchor_source": anchor_source,
        })

    def commentary_action_kind(comment: dict[str, Any]) -> str:
        text = str(comment.get("comment") or "").casefold()
        if comment.get("is_goal") is True or text.startswith("goal!") or " scores " in f" {text} ":
            return "goal"

        if (
            "hits the post" in text
            or "hit the post" in text
            or "off the post" in text
            or "strikes the post" in text
            or "hits the bar" in text
            or "hit the bar" in text
            or "off the bar" in text
            or "crossbar" in text
            or "woodwork" in text
        ):
            return "woodwork"

        if (
            "attempt blocked" in text
            or "shot blocked" in text
            or "blocked by" in text
            or " blocks the shot" in f" {text} "
            or " blocks the attempt" in f" {text} "
            or (
                re.search(r"\bblocked\b", text)
                and re.search(r"\b(?:shot|strike|attempt|header)\b", text)
            )
        ):
            return "blocked_shot"

        if (
            "attempt saved" in text
            or " is saved " in f" {text} "
            or " saved by " in f" {text} "
            or "makes a save" in text
            or " saves " in f" {text} "
            or "denied by" in text
        ):
            return "shot_on_target"

        if (
            "attempt missed" in text
            or " misses " in f" {text} "
            or " missed " in f" {text} "
            or "wide to the" in text
            or "goes wide" in text
            or "too high" in text
            or "over the bar" in text
        ):
            return "shot_off_target"

        if (
            re.search(r"\bshot\b", text)
            or " shot " in f" {text} "
            or "header" in text
            or "heads the ball" in text
            or "headed the ball" in text
            or "attempt blocked" in text
        ):
            return "shot"

        corner_action = (
            "wins a corner" in text
            or "win a corner" in text
            or "corner awarded" in text
            or "concedes a corner" in text
            or ("corner" in text and "after" in text and "concedes" in text)
        )
        if corner_action:
            return "corner"

        if "offside" in text:
            return "offside"
        if "yellow card" in text or "red card" in text or "booked" in text:
            return "card"
        if "foul" in text or "free kick" in text:
            return "foul"
        return "event"

    def commentary_for_event(item: dict[str, Any], kind: str) -> dict[str, Any] | None:
        try:
            minute = int(item.get("minute"))
        except (TypeError, ValueError):
            return None

        # Provider timeline rows often contain only player_id. Resolve that
        # name before comparing commentary candidates; otherwise two shots
        # from different players in the same minute can grab the same text.
        scorer = str(
            item.get("player") or player_name_for_id(item.get("player_id")) or ""
        ).strip().casefold()
        candidates: list[tuple[int, int, dict[str, Any]]] = []
        for comment in commentary_rows:
            source_id = item.get("source_commentary_id")
            if source_id is not None and str(source_id) != str(comment.get("id")):
                # A synthesized narrative action belongs to exactly one
                # ordered comment, not another action in the same minute.
                continue
            try:
                comment_minute = int(comment.get("minute"))
            except (TypeError, ValueError):
                continue
            action_kind = commentary_action_kind(comment)
            minute_delta = abs(comment_minute - minute)
            # Distinct stoppage-time minutes must never share the same shot
            # description. Unknown extras are resolved only with actor/type
            # evidence; they are not silently treated as 45+0.
            event_extra = item.get("extra_minute")
            comment_extra = comment.get("extra_minute")
            if event_extra is not None and comment_extra is not None:
                if _clock_number(event_extra) != _clock_number(comment_extra):
                    continue
            if kind == "woodwork":
                # A separately reported woodwork milestone is NOT the same
                # attempt as a saved shot in that minute. Only attach text
                # explicitly describing a contact with the goal frame.
                woodwork_text = str(comment.get("comment") or "").casefold()
                if comment_minute != minute or not (
                    "woodwork" in woodwork_text
                    or re.search(
                        r"\b(?:hit|hits|struck|strikes|clips|clipped|off)\b"
                        r".{0,35}\b(?:post|upright|crossbar|bar)\b",
                        woodwork_text,
                    )
                ):
                    continue
            elif kind in {"penalty_disallowed", "goal_disallowed"}:
                # This is an administrative decision, not the attack itself.
                # Never borrow an unrelated blocked/saved shot commentary just
                # because it shares the same clock minute.
                if comment_minute != minute:
                    continue
                decision_text = str(comment.get("comment") or "").casefold()
                if (
                    ("penalty" not in decision_text if kind == "penalty_disallowed"
                     else "goal" not in decision_text)
                    or not any(verb in decision_text for verb in (
                        "disallow", "cancel", "overturn", "ruled out", "not awarded",
                    ))
                ):
                    continue
            elif kind == "corner":
                # Corner timeline rows are occasionally one display minute after
                # the commentary. Allow that small offset, but only for a true
                # corner-award comment. Never attach "shot ... after a corner".
                if minute_delta > 1 or action_kind != "corner":
                    continue
            else:
                if comment_minute != minute:
                    continue
                if kind == "goal" and action_kind != "goal":
                    continue
                if kind in SHOT_LIKE_KINDS and action_kind not in SHOT_LIKE_KINDS:
                    continue
                if kind not in ATTEMPT_KINDS and action_kind == "goal":
                    continue
                # A generic same-minute comment is not adequate evidence for
                # unrelated yellow cards, offsides, fouls and referee decisions.
                if kind in {"card", "offside", "foul"} and action_kind != kind:
                    continue

            text = str(comment.get("comment") or "")
            lower_text = text.casefold()
            if kind in SHOT_LIKE_KINDS and kind != "woodwork":
                named_shooter = commentary_player_for_role(text, "shooter")
                if named_shooter is not None:
                    stated_side = named_shooter.get("team_location")
                    item_side = side(item)
                    current_actor = player_for(item)
                    if stated_side in {"home", "away"} and item_side in {"home", "away"} and stated_side != item_side:
                        # The lone valid exception: provider labeled the
                        # saver/blocker as the shooter (known data defect).
                        outcome = (
                            "save" if action_kind == "shot_on_target"
                            else "block" if action_kind == "blocked_shot"
                            else None
                        )
                        defender = (
                            defensive_actor_from_comment(
                                item, text, outcome, attacker_side=stated_side
                            )
                            if outcome else None
                        )
                        actor_is_defender = bool(
                            current_actor and defender
                            and str(current_actor.get("player_id")) == str(defender.get("player_id"))
                        )
                        if not actor_is_defender:
                            continue
                    elif (
                        current_actor is not None
                        and stated_side == item_side
                        and str(current_actor.get("player_id")) != str(named_shooter.get("player_id"))
                        and int(current_actor.get("position_id") or 0) != 24
                    ):
                        # Two different same-team shooters in one minute are
                        # separate actions, not copies of one commentary.
                        continue
            score = minute_delta * 2
            if scorer and scorer in lower_text:
                score -= 5
            if item.get("related_player_name") and str(item.get("related_player_name")).casefold() in lower_text:
                score -= 2

            kind_tokens = {
                "goal": ("goal", "scores"),
                "shot_off_target": ("miss", "wide", "off target"),
                "shot_on_target": ("shot", "saved", "on target"),
                "blocked_shot": ("blocked", "block"),
                "woodwork": ("woodwork", "post", "bar", "crossbar"),
                "shot": ("shot", "attempt"),
                "corner": ("corner",),
                "card": ("card", "booked", "yellow", "red"),
                "offside": ("offside",),
                "foul": ("foul", "free kick"),
                "penalty": ("penalty",),
            }
            tokens = kind_tokens.get(kind, ())
            if any(token in lower_text for token in tokens):
                score -= 3

            if action_kind == kind:
                score -= 5
            elif kind in SHOT_LIKE_KINDS and action_kind in SHOT_LIKE_KINDS:
                score -= 2

            if event_extra is not None and comment_extra is not None:
                score -= 12  # Exact injury-time clock outranks token overlap.
            candidates.append((
                score,
                _clock_number(comment.get("sort_order", comment.get("order")), 999999),
                comment,
            ))

        return min(candidates, key=lambda row: (row[0], row[1]))[2] if candidates else None

    def shot_context_from_comment(text: str) -> dict[str, Any]:
        normalized = " ".join(str(text or "").split())
        lower = normalized.casefold()
        if not lower:
            return {}

        context: dict[str, Any] = {"commentary": normalized}

        if "left-footed" in lower or "left footed" in lower or "left foot shot" in lower:
            context["body_part"] = "Left foot"
        elif "right-footed" in lower or "right footed" in lower or "right foot shot" in lower:
            context["body_part"] = "Right foot"
        elif (
            "header" in lower
            or "headed" in lower
            or "heads the ball" in lower
            or "head the ball" in lower
        ):
            context["body_part"] = "Header"

        origin_phrases = (
            ("left side of the six-yard box", "left side of the six-yard box"),
            ("right side of the six-yard box", "right side of the six-yard box"),
            ("center of the six-yard box", "center of the six-yard box"),
            ("centre of the six-yard box", "center of the six-yard box"),
            ("left side of the box", "left side of the box"),
            ("right side of the box", "right side of the box"),
            ("center of the box", "center of the box"),
            ("centre of the box", "center of the box"),
            ("middle of the penalty area", "center of the box"),
            ("middle of penalty area", "center of the box"),
            ("inside the penalty area", "center of the box"),
            ("inside penalty area", "center of the box"),
            ("edge of the penalty area", "outside the box"),
            ("edge of the box", "outside the box"),
            ("outside the penalty area", "outside the box"),
            ("outside penalty area", "outside the box"),
            ("outside the box", "outside the box"),
            ("very close range", "very close range"),
            ("over 35 yards", "over 35 yards"),
        )
        for phrase, normalized_origin in origin_phrases:
            if phrase in lower:
                context["shot_origin"] = normalized_origin
                break

        if "shot_origin" not in context:
            if "tough angle on the left" in lower or "tight angle on the left" in lower:
                context["shot_origin"] = "left side of the box"
            elif "tough angle on the right" in lower or "tight angle on the right" in lower:
                context["shot_origin"] = "right side of the box"

        assist_origin_phrases = (
            ("cross from the left", "left wing"),
            ("cross from the right", "right wing"),
            ("cross from the left wing", "left wing"),
            ("cross from the right wing", "right wing"),
            ("from the left wing", "left wing"),
            ("from the right wing", "right wing"),
            ("from the left flank", "left wing"),
            ("from the right flank", "right wing"),
            ("from the byline on the left", "left byline"),
            ("from the byline on the right", "right byline"),
        )
        for phrase, assist_origin in assist_origin_phrases:
            if phrase in lower:
                context["assist_origin"] = assist_origin
                break

        goal_targets = (
            "top left corner",
            "top right corner",
            "bottom left corner",
            "bottom right corner",
            "high center of the goal",
            "high centre of the goal",
            "center of the goal",
            "centre of the goal",
            "left side of the goal",
            "right side of the goal",
        )
        for phrase in goal_targets:
            if phrase in lower:
                normalized_target = phrase.replace("centre", "center")
                context["goal_target"] = normalized_target
                if "top" in normalized_target or "high" in normalized_target:
                    context["goal_height"] = "high"
                    context["goal_height_ratio"] = 0.82
                elif "bottom" in normalized_target:
                    context["goal_height"] = "low"
                    context["goal_height_ratio"] = 0.18
                else:
                    context["goal_height"] = "middle"
                    context["goal_height_ratio"] = 0.48
                if "left" in normalized_target:
                    context["goal_side"] = "left"
                elif "right" in normalized_target:
                    context["goal_side"] = "right"
                else:
                    context["goal_side"] = "center"
                break

        miss_phrases = (
            ("misses to the left", "left"),
            ("missed to the left", "left"),
            ("wide to the left", "left"),
            ("misses to the right", "right"),
            ("missed to the right", "right"),
            ("wide to the right", "right"),
            ("too high", "high"),
            ("over the bar", "high"),
            ("hits the crossbar", "bar"),
            ("hit the crossbar", "bar"),
            ("off the crossbar", "bar"),
            ("hits the bar", "bar"),
            ("hit the bar", "bar"),
            ("off the bar", "bar"),
            ("hits the post", "post"),
            ("hit the post", "post"),
            ("off the post", "post"),
            ("woodwork", "woodwork"),
            ("blocked", "blocked"),
            ("makes a save", "saved"),
            ("make a save", "saved"),
            ("saved", "saved"),
            ("saves", "saved"),
            ("save", "saved"),
            ("denied by", "saved"),
        )
        for phrase, outcome in miss_phrases:
            if phrase in lower:
                context["shot_outcome_hint"] = outcome
                break

        if context.get("shot_outcome_hint") == "bar":
            context["goal_height"] = "crossbar"
            context["goal_height_ratio"] = 1.0
            context["frame_contact"] = "crossbar"
        elif context.get("shot_outcome_hint") == "post":
            context["frame_contact"] = "post"
            if "left post" in lower or "left upright" in lower:
                context["goal_side"] = "left"
            elif "right post" in lower or "right upright" in lower:
                context["goal_side"] = "right"
            context.setdefault("goal_height_ratio", 0.38)
        elif context.get("shot_outcome_hint") == "woodwork":
            context["frame_contact"] = "woodwork"

        if "shot_outcome_hint" not in context and (
            "miss" in lower or "attempt missed" in lower
        ):
            if "to the left" in lower or "goes left" in lower or "wide left" in lower:
                context["shot_outcome_hint"] = "left"
            elif "to the right" in lower or "goes right" in lower or "wide right" in lower:
                context["shot_outcome_hint"] = "right"
            elif "over" in lower or "high" in lower:
                context["shot_outcome_hint"] = "high"

        for phrase in ("through ball", "cross", "cutback", "long ball"):
            if phrase in lower:
                context["assist_type"] = phrase
                break

        if "fast break" in lower:
            context["situation"] = "Fast break"
        elif "after a corner" in lower or "from a corner" in lower:
            context["situation"] = "Corner"
        elif "direct free kick" in lower:
            context["situation"] = "Direct free kick"
        elif re.search(r"\\bpenalty\\s+(?:kick|spot|taken|awarded|scored)\\b", lower):
            context["situation"] = "Penalty"

        return context

    def semantic_kind_from_comment(
        original_kind: str,
        matched_commentary: dict[str, Any] | None,
        context: dict[str, Any],
    ) -> str:
        # Structured Goal is authoritative and can never be downgraded by text.
        if original_kind in {"goal", "woodwork"}:
            return original_kind

        text = str((matched_commentary or {}).get("comment") or "").casefold()
        if matched_commentary and matched_commentary.get("is_goal") is True:
            return "goal"
        if text.startswith("goal!") or " goal! " in f" {text} ":
            return "goal"

        if original_kind in SHOT_LIKE_KINDS:
            outcome = str(context.get("shot_outcome_hint") or "").casefold()
            if outcome == "saved":
                return "shot_on_target"
            if outcome == "blocked":
                return "blocked_shot"
            if outcome in {"bar", "post", "woodwork"}:
                return "woodwork"
            if outcome in {"left", "right", "high"}:
                return "shot_off_target"

        return original_kind

    def player_position_anchor(
        item: dict[str, Any],
        player_id: Any,
    ) -> dict[str, float] | None:
        if player_id is None:
            return None
        for position in item.get("player_positions", []) or []:
            if not isinstance(position, dict):
                continue
            if str(position.get("player_id")) != str(player_id):
                continue
            try:
                return {
                    "x": float(position["x"]),
                    "y": float(position["y"]),
                }
            except (KeyError, TypeError, ValueError):
                return None
        return None

    def semantic_assist_anchor(
        item: dict[str, Any],
        team_side: str | None,
        context: dict[str, Any],
    ) -> dict[str, float] | None:
        origin = str(context.get("assist_origin") or "").casefold()
        if not origin:
            return None

        target_x = attacking_x(item, team_side, 100.0, 0.0)
        attacks_right = target_x > 50.0
        x = 80.0 if attacks_right else 20.0
        if "byline" in origin:
            x = 94.0 if attacks_right else 6.0

        if "left" in origin:
            y = 15.0 if attacks_right else 85.0
        elif "right" in origin:
            y = 85.0 if attacks_right else 15.0
        else:
            y = 50.0
        return {"x": x, "y": y}

    def trend_context_for_event(item: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            minute = int(item.get("minute"))
        except (TypeError, ValueError):
            return []
        period_id = item.get("period_id")
        result: list[dict[str, Any]] = []
        for trend in trend_rows:
            try:
                trend_minute = int(trend.get("minute"))
            except (TypeError, ValueError):
                continue
            if trend_minute != minute:
                continue
            if period_id is not None and trend.get("period_id") not in (None, period_id):
                continue
            participant = trend.get("participant") if isinstance(trend.get("participant"), dict) else {}
            try:
                trend_type_id = int(trend.get("type_id")) if trend.get("type_id") is not None else None
            except (TypeError, ValueError):
                trend_type_id = None
            labels = trend_type_labels.get(trend_type_id or -1, {})
            result.append({
                "id": trend.get("id"),
                "type_id": trend_type_id,
                "name": labels.get("name"),
                "developer_name": labels.get("developer_name"),
                "minute": trend_minute,
                "period_id": trend.get("period_id"),
                "participant_id": trend.get("participant_id"),
                "participant_name": participant.get("name"),
                "participant_code": participant.get("short_code"),
                "value": trend.get("value"),
            })
        return result[:20]

    def semantic_shot_start(
        item: dict[str, Any],
        team_side: str | None,
        context: dict[str, Any],
    ) -> dict[str, float] | None:
        origin = str(context.get("shot_origin") or "").casefold()
        if not origin:
            return None
        target_x = attacking_x(item, team_side, 100.0, 0.0)
        attacks_right = target_x > 50.0

        if "six-yard" in origin:
            distance_from_goal = 6.0
        elif "center of the box" in origin or "side of the box" in origin:
            distance_from_goal = 14.0
        elif "outside the box" in origin:
            distance_from_goal = 24.0
        elif "35 yards" in origin:
            distance_from_goal = 34.0
        elif "close range" in origin:
            distance_from_goal = 5.0
        else:
            distance_from_goal = 18.0

        x = 100.0 - distance_from_goal if attacks_right else distance_from_goal
        if "left side" in origin:
            y = 34.0 if attacks_right else 66.0
        elif "right side" in origin:
            y = 66.0 if attacks_right else 34.0
        else:
            y = 50.0
        return {"x": x, "y": y}

    def goal_target_y(
        attacks_right: bool,
        context: dict[str, Any],
        *,
        frame: bool = False,
    ) -> float:
        side_label = str(context.get("goal_side") or "center").casefold()
        offset = GOAL_HALF_WIDTH_PERCENT if frame else GOAL_CORNER_INSET_PERCENT
        if side_label == "left":
            return 50.0 - offset if attacks_right else 50.0 + offset
        if side_label == "right":
            return 50.0 + offset if attacks_right else 50.0 - offset
        return 50.0

    def semantic_shot_end(
        item: dict[str, Any],
        team_side: str | None,
        context: dict[str, Any],
        kind: str,
    ) -> dict[str, float]:
        target_x = attacking_x(item, team_side, 100.0, 0.0)
        attacks_right = target_x > 50.0
        hint = str(context.get("shot_outcome_hint") or "").casefold()
        target_y = goal_target_y(attacks_right, context)

        if hint == "blocked":
            launch = semantic_shot_start(item, team_side, context) or {
                "x": attacking_x(item, team_side, 82.0, 18.0),
                "y": 50.0,
            }
            # A block occurs before the goal frame. Keep the contact point on
            # the shot line rather than snapping the ball onto the goalkeeper.
            x = float(launch["x"]) + (target_x - float(launch["x"])) * 0.42
            y = float(launch["y"]) + (target_y - float(launch["y"])) * 0.42
            return {"x": x, "y": y}

        if hint == "saved":
            # A save happens in front of the goal line. Use the exact target
            # side from commentary but never place the ball inside the net.
            x = 99.15 if attacks_right else 0.85
            return {"x": x, "y": target_y}

        if hint == "post":
            frame_y = goal_target_y(attacks_right, context, frame=True)
            if frame_y == 50.0:
                seed = int(item.get("id") or 0) + int(item.get("minute") or 0)
                frame_y = 50.0 + (
                    GOAL_HALF_WIDTH_PERCENT
                    if seed % 2
                    else -GOAL_HALF_WIDTH_PERCENT
                )
            return {"x": target_x, "y": frame_y}

        if hint == "bar":
            return {"x": target_x, "y": target_y}

        if hint == "woodwork":
            # Provider sometimes says only "woodwork" without post/bar detail.
            # Keep the terminal on the frame line without inventing a side.
            return {"x": target_x, "y": target_y}

        if hint == "left":
            y = 50.0 - (GOAL_HALF_WIDTH_PERCENT + 2.6)
        elif hint == "right":
            y = 50.0 + (GOAL_HALF_WIDTH_PERCENT + 2.6)
        elif hint == "high":
            y = 50.0
        elif kind == "shot_off_target":
            seed = int(item.get("id") or 0) + int(item.get("minute") or 0)
            offsets = (
                -(GOAL_HALF_WIDTH_PERCENT + 3.2),
                -(GOAL_HALF_WIDTH_PERCENT + 1.8),
                GOAL_HALF_WIDTH_PERCENT + 1.8,
                GOAL_HALF_WIDTH_PERCENT + 3.2,
            )
            y = 50.0 + offsets[seed % len(offsets)]
        else:
            y = target_y
        return {"x": target_x, "y": y}

    def semantic_goal_end(
        item: dict[str, Any],
        team_side: str | None,
        context: dict[str, Any],
    ) -> dict[str, float]:
        goal_line_x = attacking_x(item, team_side, 100.0, 0.0)
        attacks_right = goal_line_x > 50.0
        # A scored ball should finish just inside the net, not on the painted
        # goal line. 0.85 m is within the rendered 2 m goal depth.
        x = (
            goal_line_x + GOAL_NET_DEPTH_PERCENT
            if attacks_right
            else goal_line_x - GOAL_NET_DEPTH_PERCENT
        )
        y = goal_target_y(attacks_right, context)
        return {"x": x, "y": y}

    def fixture_role_anchor(
        item: dict[str, Any],
        player_id: Any,
        role: str,
        reference: dict[str, float] | None = None,
    ) -> dict[str, float] | None:
        if player_id is None:
            return None
        try:
            player = players_by_id.get(int(player_id))
        except (TypeError, ValueError):
            player = None
        if player is None:
            return None

        team_side = side(item)
        target_x = attacking_x(item, team_side, 100.0, 0.0)
        direction = 1.0 if target_x > 50.0 else -1.0
        try:
            base_y = float(player.get("y"))
        except (TypeError, ValueError):
            base_y = 50.0

        role_name = str(player.get("role") or "").casefold()
        if role == "shooter":
            distance = 20.0 if "attack" in role_name else 25.0 if "mid" in role_name else 30.0
            x = target_x - direction * distance
            y = base_y
        else:
            if reference is not None:
                x = float(reference["x"]) - direction * 18.0
                y = base_y * 0.65 + float(reference["y"]) * 0.35
            else:
                x = target_x - direction * 34.0
                y = base_y

        return {
            "x": round(max(2.0, min(98.0, x)), 3),
            "y": round(max(2.0, min(98.0, y)), 3),
        }

    def fuse_with_coordinate_evidence(
        expected: dict[str, float] | None,
        coordinate_track: list[dict[str, Any]],
        *,
        max_distance: float,
        weight: float = 0.25,
    ) -> dict[str, float] | None:
        if expected is None or not coordinate_track:
            return expected

        candidates: list[tuple[float, dict[str, Any]]] = []
        for point in coordinate_track:
            if not isinstance(point, dict):
                continue
            try:
                px = float(point["x"])
                py = float(point["y"])
            except (KeyError, TypeError, ValueError):
                continue
            distance = (
                (px - float(expected["x"])) ** 2
                + (py - float(expected["y"])) ** 2
            ) ** 0.5
            if distance <= max_distance:
                candidates.append((distance, point))

        if not candidates:
            return expected

        _, nearest = min(candidates, key=lambda row: row[0])
        px = float(nearest["x"])
        py = float(nearest["y"])
        return {
            "x": round(float(expected["x"]) * (1.0 - weight) + px * weight, 3),
            "y": round(float(expected["y"]) * (1.0 - weight) + py * weight, 3),
        }

    def semantic_attempt_spatial(
        item: dict[str, Any],
        kind: str,
        context: dict[str, Any],
        coordinate_track: list[dict[str, Any]],
        base_spatial: dict[str, Any],
    ) -> dict[str, Any]:
        """Build player-led attempt geometry from all available evidence.

        Event + commentary define the action and actors. Fixture/lineup facts
        provide fallback player locations. ballCoordinates may refine a
        supported semantic location, but never create the story by themselves.
        """
        team_side = side(item)

        semantic_shooter = semantic_shot_start(item, team_side, context)
        explicit_shooter = player_position_anchor(item, item.get("player_id"))
        fallback_shooter = fixture_role_anchor(item, item.get("player_id"), "shooter")
        shooter = semantic_shooter or explicit_shooter or fallback_shooter
        if shooter is not None:
            shooter = fuse_with_coordinate_evidence(
                shooter,
                coordinate_track,
                max_distance=11.0 if semantic_shooter is not None else 7.0,
                weight=0.20 if semantic_shooter is not None else 0.12,
            )

        if kind == "goal":
            outcome = semantic_goal_end(item, team_side, context)
        else:
            outcome = semantic_shot_end(item, team_side, context, kind)

        explicit_outcome = bool(
            context.get("goal_target")
            or context.get("shot_outcome_hint")
        )
        if not explicit_outcome and coordinate_track:
            outcome = fuse_with_coordinate_evidence(
                outcome,
                [coordinate_track[-1]],
                max_distance=10.0,
                weight=0.30,
            ) or outcome

        has_assist = bool(
            item.get("related_player_id")
            or item.get("related_player_name")
            or item.get("assist")
        )
        assist = None
        if has_assist:
            explicit_assist = player_position_anchor(
                item,
                item.get("related_player_id"),
            )
            semantic_assist = semantic_assist_anchor(item, team_side, context)
            fallback_assist = fixture_role_anchor(
                item,
                item.get("related_player_id"),
                "assist",
                shooter,
            )
            assist = semantic_assist or explicit_assist or fallback_assist
            if assist is not None:
                assist = fuse_with_coordinate_evidence(
                    assist,
                    coordinate_track[:-1],
                    max_distance=14.0 if semantic_assist is not None else 9.0,
                    weight=0.18 if semantic_assist is not None else 0.10,
                )

        if shooter is None:
            # A known event actor should normally resolve through fixture data,
            # but if it cannot, keep the existing inferred geometry rather than
            # pretending a random ball coordinate is the player's body.
            return base_spatial

        if assist is not None:
            separation = (
                (float(assist["x"]) - float(shooter["x"])) ** 2
                + (float(assist["y"]) - float(shooter["y"])) ** 2
            ) ** 0.5
            if separation < 6.0:
                target_x = attacking_x(item, team_side, 100.0, 0.0)
                direction = 1.0 if target_x > 50.0 else -1.0
                assist = {
                    "x": round(max(2.0, min(98.0, float(shooter["x"]) - direction * 14.0)), 3),
                    "y": round(max(2.0, min(98.0, float(assist["y"]))), 3),
                }

        points: list[dict[str, Any]] = []
        if assist is not None:
            points.append({
                "x": float(assist["x"]),
                "y": float(assist["y"]),
                "timer": None,
                "period_id": item.get("period_id"),
            })
        points.append({
            "x": float(shooter["x"]),
            "y": float(shooter["y"]),
            "timer": None,
            "period_id": item.get("period_id"),
        })
        points.append({
            "x": float(outcome["x"]),
            "y": float(outcome["y"]),
            "timer": coordinate_track[-1].get("timer") if coordinate_track else None,
            "period_id": item.get("period_id"),
        })

        shot_start_index = 1 if assist is not None else 0
        spatial_data = dict(base_spatial)
        spatial_data.update({
            "kind": kind,
            "source": "semantic_fused" if coordinate_track else "semantic_reconstructed",
            "anchor": points[0],
            "ball_track": points,
            "ball_path": {
                "start": points[0],
                "end": points[-1],
            },
            "shot_actor_anchor": {
                "x": float(shooter["x"]),
                "y": float(shooter["y"]),
            },
            "shot_start_index": shot_start_index,
            "phases": (
                [
                    {"kind": "assist", "start_index": 0, "end_index": 1},
                    {"kind": "shot", "start_index": 1, "end_index": 2},
                ]
                if assist is not None
                else [
                    {"kind": "shot", "start_index": 0, "end_index": 1}
                ]
            ),
            "coordinate_support": {
                "points": len(coordinate_track),
                "terminal_timer": (
                    coordinate_track[-1].get("timer")
                    if coordinate_track
                    else None
                ),
            },
        })
        if assist is not None:
            spatial_data["assist_actor_anchor"] = {
                "x": float(assist["x"]),
                "y": float(assist["y"]),
            }
        else:
            spatial_data.pop("assist_actor_anchor", None)

        marker = outcome_marker_for_shot(item, context, points[-1], kind)
        if marker:
            spatial_data["outcome_marker"] = marker
        else:
            spatial_data.pop("outcome_marker", None)

        return spatial_data

    def event_coordinate_track(
        item: dict[str, Any],
        spatial_data: dict[str, Any],
        kind: str,
    ) -> list[dict[str, Any]]:
        """Match an event to the most plausible stored Provider ball segment.

        ballCoordinates are a frequent time series rather than event-attached
        paths. Match by period/time, then score short contiguous segments
        against the *correct attacking goal* for the event team and half.
        Provider x/y values are rendered directly; they are never mirrored.
        """
        if kind not in {"goal", "corner", "offside", *SHOT_LIKE_KINDS}:
            return []

        try:
            minute = int(item.get("minute"))
        except (TypeError, ValueError):
            return []
        try:
            extra = int(item.get("extra_minute") or 0)
        except (TypeError, ValueError):
            extra = 0

        # Football event minutes are ordinal display minutes:
        #   13'   -> 12:00-12:59
        #   45+1' -> 45:00-45:59
        #   45+2' -> 46:00-46:59
        # Therefore the canonical timer minute is minute - 1 + extra_minute.
        timer_minute = max(0, minute - 1 + extra)
        target_windows = [
            (timer_minute * 60, timer_minute * 60 + 59)
        ]
        # The displayed shot/goal minute represents the outcome time. The
        # pass/shot launch may start shortly before that minute boundary, so
        # allow a short backward support window but never treat it as the
        # event's terminal minute.
        support_start = max(0, target_windows[0][0] - 24)
        support_end = target_windows[0][1]
        event_period_id = item.get("period_id")
        team_side = side(item)
        target_goal_x = attacking_x(item, team_side, 100.0, 0.0)
        detail_context = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        semantic_launch = semantic_shot_start(item, team_side, detail_context)

        # period.minutes + period.seconds describe the period clock boundary.
        # They are NOT the individual event second, but they let us reject ball
        # samples that cannot belong to this period. counts_from gives the lower
        # match-clock boundary when the provider exposes it (e.g. 45 for 2H).
        try:
            period_clock_ceiling = int(detail_context.get("period_elapsed_seconds"))
        except (TypeError, ValueError):
            period_clock_ceiling = None
        try:
            period_counts_from = int(detail_context.get("period_counts_from"))
        except (TypeError, ValueError):
            period_counts_from = None
        period_clock_floor = (
            period_counts_from * 60
            if period_counts_from is not None
            else None
        )

        def provider_point(point: dict[str, Any]) -> dict[str, Any]:
            return {
                "x": round(float(point["x"]), 3),
                "y": round(float(point["y"]), 3),
                "timer": point.get("timer"),
                "period_id": point.get("period_id"),
            }

        def distance_to_target_goal(point: dict[str, Any]) -> float:
            return abs(float(point["x"]) - target_goal_x)

        def nearest_goal_line_distance(point: dict[str, Any]) -> float:
            x = float(point["x"])
            return min(abs(x), abs(100.0 - x))

        def goal_center_distance(point: dict[str, Any]) -> float:
            return abs(float(point["y"]) - 50.0)

        def touchline_distance(point: dict[str, Any]) -> float:
            y = float(point["y"])
            return min(abs(y), abs(100.0 - y))

        same_period = [
            (point, seconds)
            for point, seconds in coordinate_stream
            if (event_period_id is None or point.get("period_id") == event_period_id)
            and (period_clock_floor is None or seconds >= period_clock_floor)
            and (period_clock_ceiling is None or seconds <= period_clock_ceiling)
        ]
        if not same_period:
            same_period = [
                (point, seconds)
                for point, seconds in coordinate_stream
                if (period_clock_floor is None or seconds >= period_clock_floor)
                and (period_clock_ceiling is None or seconds <= period_clock_ceiling)
            ]

        # Search the canonical football-minute window, with a brief margin at
        # either edge for trajectories that cross a minute boundary. The
        # bounded margin prevents a 13' event from consuming 13:10 coordinates.
        time_candidates = [
            (point, seconds)
            for point, seconds in same_period
            if support_start <= seconds <= support_end
        ]
        if not time_candidates:
            return []

        # Collapse repeated stationary samples but preserve provider order.
        compact_rows: list[tuple[dict[str, Any], int]] = []
        for point, seconds in time_candidates:
            if compact_rows:
                previous = compact_rows[-1][0]
                if (
                    abs(float(point["x"]) - float(previous["x"])) < 0.01
                    and abs(float(point["y"]) - float(previous["y"])) < 0.01
                ):
                    continue
            compact_rows.append((point, seconds))

        if not compact_rows:
            return []

        def time_score(seconds: int) -> float:
            best = float("inf")
            for start, end in target_windows:
                if start <= seconds <= end:
                    return 0.0
                best = min(best, abs(seconds - start), abs(seconds - end))
            return best

        def build_approach_segment(
            *,
            on_target: bool,
            max_goal_distance: float,
        ) -> list[tuple[dict[str, Any], int]]:
            """Return the shot flight, starting at the shot-taking point.

            The selected event represents the shot action itself. The stored
            traversal must therefore begin at the launch coordinate and move
            forward in provider time until the terminal save/miss/goal point.
            Do not render the possession/build-up before the shot.
            """
            if len(compact_rows) < 2:
                return []

            # Build candidate forward runs. A shot launch is the point directly
            # before a meaningful goalward movement. From there, keep following
            # provider samples while the ball continues toward the correct goal
            # and stop at the local closest approach (save/miss/goal).
            candidates: list[tuple[float, int, int]] = []

            for launch_index in range(0, len(compact_rows) - 1):
                launch_point, launch_second = compact_rows[launch_index]
                next_point, next_second = compact_rows[launch_index + 1]

                if next_second - launch_second > 16:
                    continue

                launch_distance = distance_to_target_goal(launch_point)
                next_distance = distance_to_target_goal(next_point)
                first_progress = launch_distance - next_distance

                # Require a decisive initial movement toward goal. This keeps
                # the pre-shot possession phase out of the rendered path.
                if first_progress < 3.0:
                    continue

                end_index = launch_index + 1
                previous_distance = next_distance

                for current_index in range(launch_index + 2, len(compact_rows)):
                    point, seconds = compact_rows[current_index]
                    previous_seconds = compact_rows[current_index - 1][1]
                    if seconds - previous_seconds > 16:
                        break

                    current_distance = distance_to_target_goal(point)

                    # Once the ball clearly moves away from goal, the save /
                    # rebound / clearance phase has begun. Stop before it.
                    if current_distance > previous_distance + 3.0:
                        break

                    end_index = current_index
                    previous_distance = current_distance

                end_point, end_second = compact_rows[end_index]
                end_distance = distance_to_target_goal(end_point)

                # For a shot/goal, the event minute is the outcome minute. A
                # candidate whose terminal point is outside that minute can
                # support buildup context but cannot be the event trajectory.
                if not any(start <= end_second <= end for start, end in target_windows):
                    continue

                # Endpoint must plausibly reach the goal zone for the event.
                if end_distance > max_goal_distance:
                    continue

                if on_target:
                    center_distance = goal_center_distance(end_point)
                    if center_distance > GOAL_HALF_WIDTH_PERCENT + 8.0:
                        continue
                else:
                    center_distance = 0.0

                total_progress = launch_distance - end_distance
                if total_progress < 6.0:
                    continue

                # Favor a strong, compact shot movement whose terminal sample
                # is near the correct goal and temporally close to the event.
                duration = max(1, end_second - launch_second)
                launch_semantic_distance = 0.0
                if semantic_launch is not None:
                    launch_semantic_distance = (
                        (float(launch_point["x"]) - float(semantic_launch["x"])) ** 2
                        + (float(launch_point["y"]) - float(semantic_launch["y"])) ** 2
                    ) ** 0.5
                score = (
                    end_distance * 4.0
                    + center_distance * (1.7 if on_target else 0.0)
                    + time_score(end_second) * 0.2
                    + duration * 0.08
                    + launch_semantic_distance * (1.15 if semantic_launch is not None else 0.0)
                    - total_progress * 0.45
                )
                candidates.append((score, launch_index, end_index))

            if candidates:
                _, launch_index, end_index = min(candidates, key=lambda row: row[0])
                return compact_rows[launch_index : end_index + 1]

            # Sparse provider fallback: choose the closest forward pair that
            # still clearly moves toward the correct goal. The first point is
            # always the shot-taking point; never return a pre-shot run.
            if kind in ATTEMPT_KINDS:
                sparse: list[tuple[float, int, int]] = []
                for launch_index in range(0, len(compact_rows) - 1):
                    launch_point, launch_second = compact_rows[launch_index]
                    for end_index in range(launch_index + 1, min(len(compact_rows), launch_index + 4)):
                        end_point, end_second = compact_rows[end_index]
                        if end_second - launch_second > 24:
                            break
                        end_distance = distance_to_target_goal(end_point)
                        progress = distance_to_target_goal(launch_point) - end_distance
                        if progress < 8.0 or end_distance > max_goal_distance:
                            continue
                        if on_target and goal_center_distance(end_point) > GOAL_HALF_WIDTH_PERCENT + 8.0:
                            continue
                        launch_semantic_distance = 0.0
                        if semantic_launch is not None:
                            launch_semantic_distance = (
                                (float(launch_point["x"]) - float(semantic_launch["x"])) ** 2
                                + (float(launch_point["y"]) - float(semantic_launch["y"])) ** 2
                            ) ** 0.5
                        sparse.append((
                            end_distance * 4.0
                            + time_score(end_second) * 0.2
                            + launch_semantic_distance * (1.15 if semantic_launch is not None else 0.0)
                            - progress * 0.4,
                            launch_index,
                            end_index,
                        ))
                if sparse:
                    _, launch_index, end_index = min(sparse, key=lambda row: row[0])
                    return compact_rows[launch_index : end_index + 1]

            return []

        if kind == "corner":
            # A corner origin is both near a goal line and touchline. Prefer the
            # corner at this team's attacking end, then keep the path in that end.
            corner_candidates = [
                (index, point, seconds)
                for index, (point, seconds) in enumerate(compact_rows)
                if distance_to_target_goal(point) <= 10.0
                and touchline_distance(point) <= 12.0
            ]
            if not corner_candidates:
                return []

            start_index, _, _ = min(
                corner_candidates,
                key=lambda row: (
                    distance_to_target_goal(row[1]) * 3.0
                    + touchline_distance(row[1]) * 3.0
                    + time_score(row[2]) * 0.3
                ),
            )
            selected = compact_rows[start_index : start_index + 5]
            if not selected:
                return []

            first_point, first_second = selected[0]
            target_is_left = target_goal_x < 50.0
            same_end: list[tuple[dict[str, Any], int]] = [selected[0]]
            previous_point = first_point
            previous_second = first_second

            for point, seconds in selected[1:]:
                # A corner flight is short and continuous. Stop as soon as the
                # provider stream jumps to a later possession phase.
                if seconds - previous_second > 12 or seconds - first_second > 18:
                    break

                point_x = float(point["x"])
                point_y = float(point["y"])
                previous_x = float(previous_point["x"])
                previous_y = float(previous_point["y"])

                if target_is_left and point_x > 30.0:
                    break
                if not target_is_left and point_x < 70.0:
                    break

                step_distance = ((point_x - previous_x) ** 2 + (point_y - previous_y) ** 2) ** 0.5
                if step_distance > 34.0:
                    break

                # The ball should leave the corner/touchline and enter the
                # penalty-area side of the pitch, not hop between unrelated
                # touchline samples.
                if touchline_distance(point) + 2.0 < touchline_distance(previous_point):
                    break

                same_end.append((point, seconds))
                previous_point = point
                previous_second = seconds

            selected = same_end if len(same_end) >= 2 else []

        elif kind in {"goal", "shot_on_target", "woodwork", "penalty"}:
            selected = build_approach_segment(
                on_target=True,
                max_goal_distance=28.0,
            )

        elif kind in {"shot", "shot_off_target", "blocked_shot"}:
            # Off-target/blocked attempts may terminate before or beside the
            # frame. Require meaningful goalward motion, not goal-line arrival.
            selected = build_approach_segment(
                on_target=False,
                max_goal_distance=32.0,
            )

        else:  # offside
            selected = [
                min(
                    compact_rows,
                    key=lambda row: (
                        time_score(row[1]),
                        min(
                            abs(row[1] - (start + 30))
                            for start, _ in target_windows
                        ),
                    ),
                )
            ]

        result = [provider_point(point) for point, _ in selected]
        if kind != "offside" and len(result) < 2:
            return []
        return result

    def extend_shot_track_with_assist(
        item: dict[str, Any],
        shot_track: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Prepend the most plausible stored assist pass/cross to a shot track.

        The goal event minute does not carry an event second. The shot segment is
        first located from provider ball-coordinate timers. If the event has a
        related player/assist, walk backwards from the shot launch through the
        same period and keep only a short, continuous sequence ending at the
        scorer's launch point.
        """
        if len(shot_track) < 2:
            return shot_track, 0
        if not (item.get("related_player_id") or item.get("related_player_name")):
            return shot_track, 0

        shot_start_seconds = timer_seconds(shot_track[0].get("timer"))
        if shot_start_seconds is None:
            return shot_track, 0

        period_id = item.get("period_id")
        shot_start = shot_track[0]
        previous_rows = [
            (point, seconds)
            for point, seconds in coordinate_stream
            if seconds < shot_start_seconds
            and seconds >= shot_start_seconds - 20
            and (period_id is None or point.get("period_id") == period_id)
        ]
        if not previous_rows:
            return shot_track, 0

        compact: list[tuple[dict[str, Any], int]] = []
        for point, seconds in previous_rows:
            if compact:
                prev = compact[-1][0]
                if (
                    abs(float(point["x"]) - float(prev["x"])) < 0.01
                    and abs(float(point["y"]) - float(prev["y"])) < 0.01
                ):
                    continue
            compact.append((point, seconds))

        selected_reversed: list[tuple[dict[str, Any], int]] = []
        next_point = shot_start
        next_seconds = shot_start_seconds

        for point, seconds in reversed(compact):
            gap = next_seconds - seconds
            if gap > 10:
                break
            step = (
                (float(next_point["x"]) - float(point["x"])) ** 2
                + (float(next_point["y"]) - float(point["y"])) ** 2
            ) ** 0.5
            # Final passes/crosses can span a large portion of the pitch.
            # Time continuity + same-period constraints keep this from joining
            # unrelated possessions.
            if step > 62.0:
                break
            selected_reversed.append((point, seconds))
            next_point = point
            next_seconds = seconds
            if shot_start_seconds - seconds >= 15 or len(selected_reversed) >= 3:
                break

        if not selected_reversed:
            return shot_track, 0

        prefix = list(reversed(selected_reversed))
        first = prefix[0][0]
        progress = (
            (float(shot_start["x"]) - float(first["x"])) ** 2
            + (float(shot_start["y"]) - float(first["y"])) ** 2
        ) ** 0.5
        if progress < 2.0:
            return shot_track, 0

        normalized_prefix = [
            {
                "x": round(float(point["x"]), 3),
                "y": round(float(point["y"]), 3),
                "timer": point.get("timer"),
                "period_id": point.get("period_id"),
            }
            for point, _ in prefix
        ]
        return normalized_prefix + shot_track, len(normalized_prefix)

    def split_assisted_shot_track(
        item: dict[str, Any],
        track: list[dict[str, Any]],
        kind: str,
        context: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], int]:
        """Split a stored sequence into assist/pass and shot phases.

        Some provider coordinate windows include the final pass/cross before the
        attempt. Commentary tells us where the shooter received/took the shot.
        Use that semantic origin to find the phase boundary rather than treating
        the whole traversal as one shot.
        """
        if kind not in {"shot", "shot_on_target", "shot_off_target", "penalty"}:
            return track, 0
        if len(track) < 2:
            return track, 0
        has_assist = bool(
            item.get("related_player_id")
            or item.get("related_player_name")
            or context.get("assist_type")
        )
        if not has_assist:
            return track, 0

        semantic_launch = semantic_shot_start(item, side(item), context)
        if semantic_launch is None:
            return track, 0

        def distance(point: dict[str, Any]) -> float:
            return (
                (float(point["x"]) - float(semantic_launch["x"])) ** 2
                + (float(point["y"]) - float(semantic_launch["y"])) ** 2
            ) ** 0.5

        distances = [distance(point) for point in track]
        best_index = min(range(len(track)), key=lambda index: distances[index])

        # Only split when a later coordinate is materially closer to the
        # commentary-described shooting position than the first coordinate.
        if best_index <= 0 or distances[0] - distances[best_index] < 7.0:
            return track, 0

        normalized = list(track)

        # If the selected shooting coordinate is currently the final point, the
        # stored segment represents the assist/cross ending at the shooter.
        # Append a commentary-guided shot terminal so the actual attempt is
        # visible (especially blocked and saved shots).
        if best_index == len(normalized) - 1:
            end = semantic_shot_end(item, side(item), context, kind)
            normalized.append({
                "x": round(float(end["x"]), 3),
                "y": round(float(end["y"]), 3),
                "timer": None,
                "period_id": item.get("period_id"),
            })

        return normalized, best_index

    def outcome_marker_for_shot(
        item: dict[str, Any],
        context: dict[str, Any],
        terminal: dict[str, Any] | None,
        kind: str,
    ) -> dict[str, Any] | None:
        hint = str(context.get("shot_outcome_hint") or "").casefold()
        if hint not in {"saved", "blocked"}:
            return None

        fallback = semantic_shot_end(item, side(item), context, kind)
        point = terminal if isinstance(terminal, dict) else fallback
        try:
            x = float(point.get("x", fallback["x"]))
            y = float(point.get("y", fallback["y"]))
        except (TypeError, ValueError):
            x = float(fallback["x"])
            y = float(fallback["y"])

        # For a block, do not trust a terminal point sitting on the goal line:
        # the comment explicitly says the ball was stopped before reaching it.
        target_x = attacking_x(item, side(item), 100.0, 0.0)
        if hint == "blocked" and abs(x - target_x) < 4.0:
            x = float(fallback["x"])
            y = float(fallback["y"])

        return {
            "kind": "save" if hint == "saved" else "block",
            "x": round(x, 3),
            "y": round(y, 3),
            "label": "Save" if hint == "saved" else "Blocked",
        }

    def spatial(item: dict[str, Any], kind: str) -> dict[str, Any]:
        team_side = side(item)
        context = item.get("detail") if isinstance(item.get("detail"), dict) else {}
        player = player_for(item)
        player_anchor = (
            {"x": float(player["x"]), "y": float(player["y"])}
            if player is not None else None
        )
        if kind in {"penalty_disallowed", "goal_disallowed"}:
            # Referee reviews have NO ball traversal. Put the review-area
            # highlight at the end the event team was attacking, not at a
            # defender's starting formation position (which can be in the
            # entirely opposite half). Exact incident coordinates are not
            # present, so this is an explicitly illustrative zone.
            review_x = attacking_x(item, team_side, 84.0, 16.0)
            review_anchor = {"x": review_x, "y": 50.0}
            return {
                "kind": kind,
                "source": "decision_only",
                "anchor": review_anchor,
                "ball_path": None,
                "ball_track": [],
                "highlight_player_id": item.get("player_id"),
                "review_anchor_source": "illustrative_attacking_area",
                "reconstruction_note": (
                    "Illustrative referee-review area in the attacking end; "
                    "no incident tracking or ball traversal is available."
                ),
            }
        if kind == "woodwork":
            # The timeline establishes that the ball hit the goal frame, but
            # does not establish its flight, height, or which part was struck.
            # This replay is deliberately marked illustrative, even when a
            # matched commentary row identifies the post/crossbar.
            contact_text = " ".join(str(
                context.get("commentary") or item.get("commentary_text") or ""
            ).casefold().split())
            contact_kind = "crossbar"
            contact_source = "illustrative"
            if re.search(r"\b(?:crossbar|(?:the |goal )?bar)\b", contact_text) and re.search(
                r"\b(?:hits?|strikes?|clips?|off|against)\b", contact_text
            ):
                contact_kind = "crossbar"
                contact_source = "commentary"
            elif re.search(r"\b(?:post|upright)\b", contact_text) and re.search(
                r"\b(?:hits?|strikes?|clips?|off|against)\b", contact_text
            ):
                contact_kind = (
                    "left_post" if re.search(r"\bleft\s+(?:hand\s+)?(?:post|upright)\b", contact_text)
                    else "right_post" if re.search(r"\bright\s+(?:hand\s+)?(?:post|upright)\b", contact_text)
                    else "post"
                )
                contact_source = "commentary"

            target_x = attacking_x(item, team_side, 100.0, 0.0)
            # Without team ownership, don't guess which goal was attacked.
            if target_x == 50.0:
                return {
                    "kind": "woodwork",
                    "source": "outcome_only",
                    "anchor": player_anchor,
                    "ball_path": None,
                    "highlight_player_id": item.get("player_id"),
                    "contact_location": "unknown",
                }

            direction = 1.0 if target_x > 50.0 else -1.0
            launch = (
                semantic_shot_start(item, team_side, context)
                or player_position_anchor(item, item.get("player_id"))
                or fixture_role_anchor(item, item.get("player_id"), "shooter")
            )
            if launch is None:
                launch = {
                    "x": target_x - direction * 24.0,
                    "y": 50.0,
                }
            # Real posts are at ±(7.32m/2) on a 68m-wide field; leave
            # enough clearance for the animated ball's radius.
            half_goal_width = GOAL_HALF_WIDTH_PERCENT
            # Left/right post are named from the attacking player's view.
            # Mirror the lateral side when attacking toward the left goal.
            if contact_kind == "left_post":
                contact_y = 50.0 - direction * (half_goal_width - 0.6)
            elif contact_kind == "right_post":
                contact_y = 50.0 + direction * (half_goal_width - 0.6)
            elif contact_kind == "post":
                # A post is confirmed, but its side is not: draw a neutral
                # illustrative choice rather than asserting a factual side.
                contact_y = 50.0 + half_goal_width - 0.6
            else:
                contact_y = 50.0

            impact = {
                "x": round(target_x - direction * 0.8, 3),
                "y": round(contact_y, 3),
            }
            lateral = -1.0 if contact_y > 50.0 else 1.0
            if abs(contact_y - 50.0) < 0.5:
                lateral = 1.0
            rebound = {
                "x": round(target_x - direction * 12.0, 3),
                "y": round(max(2.0, min(98.0, contact_y + lateral * 5.0)), 3),
            }
            landing = {
                "x": round(target_x - direction * 20.0, 3),
                "y": round(max(2.0, min(98.0, rebound["y"] + lateral * 5.0)), 3),
            }
            start = {
                "x": round(float(launch["x"]), 3),
                "y": round(float(launch["y"]), 3),
            }
            track = [start, impact, rebound, landing]
            return {
                "kind": "woodwork",
                "source": "illustrative_reconstruction",
                "anchor": start,
                "ball_track": track,
                "ball_path": {"start": start, "end": landing},
                "shot_start_index": 0,
                "phases": [
                    {"kind": "shot", "start_index": 0, "end_index": 1},
                    {"kind": "rebound", "start_index": 1, "end_index": 3},
                ],
                "highlight_player_id": item.get("player_id"),
                "shot_actor_anchor": start,
                "contact_location": contact_kind if contact_source == "commentary" else "unknown",
                "woodwork_contact": {
                    "kind": contact_kind,
                    "index": 1,
                    "source": contact_source,
                },
                "reconstruction_note": (
                    "Illustrative rebound - exact contact point unknown"
                    if contact_source != "commentary"
                    else "Illustrative trajectory - frame contact described in commentary"
                ),
                "target_goal_x": target_x,
            }
        stored_path = item.get("ball_path") if isinstance(item.get("ball_path"), dict) else None
        source = "stored" if stored_path else "inferred"

        if stored_path:
            start = stored_path.get("start")
            end = stored_path.get("end")
            start_point = start if isinstance(start, dict) else player_anchor

            # A real event coordinate is authoritative. If the provider gives
            # only that point, infer only the missing destination for ball
            # events; do not invent a trajectory for cards/offsides.
            if kind in {"card", "offside"}:
                return {
                    "kind": kind,
                    "source": "stored",
                    "anchor": start_point,
                    "ball_path": None,
                    "highlight_player_id": None,
                }

            if isinstance(start_point, dict) and not isinstance(end, dict):
                seed = (
                    int(item.get("id") or 0)
                    + int(item.get("minute") or 0)
                    + int(item.get("sort_order") or 0)
                )
                if kind == "goal":
                    end = semantic_goal_end(item, team_side, context)
                elif kind == "corner":
                    start_x = float(start_point.get("x") or 50.0)
                    start_y = float(start_point.get("y") or 50.0)
                    box_y = 43.0 if start_y < 50.0 else 57.0
                    # Corner destination is determined by the corner's actual
                    # goal-line end, not by team/home/half assumptions.
                    end_x = 13.0 if start_x < 50.0 else 87.0
                    end = {"x": end_x, "y": box_y}
                elif kind in SHOT_LIKE_KINDS:
                    end = semantic_shot_end(item, team_side, context, kind)

            normalized_path = (
                {"start": start_point, "end": end if isinstance(end, dict) else None}
                if isinstance(start_point, dict)
                else None
            )
            return {
                "kind": kind,
                "source": "stored",
                "anchor": start_point,
                "ball_path": normalized_path,
                "highlight_player_id": item.get("player_id") if kind == "goal" else None,
            }

        if kind == "goal":
            # When no event-attached coordinate exists, use commentary semantics
            # (shot origin/goal side) before falling back to the penalty spot.
            start = semantic_shot_start(item, team_side, context) or {
                "x": attacking_x(item, team_side, PENALTY_SPOT_RIGHT_X, PENALTY_SPOT_LEFT_X),
                "y": 50.0,
            }
            end = semantic_goal_end(item, team_side, context)
            return {
                "kind": kind,
                "source": "commentary_inferred" if context.get("commentary") else "inferred",
                "anchor": player_anchor or start,
                "ball_path": {"start": start, "end": end},
                "highlight_player_id": item.get("player_id"),
            }

        if kind == "corner":
            seed = (
                int(item.get("id") or 0)
                + int(item.get("minute") or 0)
                + int(item.get("sort_order") or 0)
            )
            if player_anchor:
                corner_y = 2.0 if player_anchor["y"] < 50.0 else 98.0
            else:
                corner_y = 2.0 if seed % 2 == 0 else 98.0

            # Use the event half to choose the attacking end. Teams exchange
            # ends after half-time, so home/away alone is not enough.
            # Once start_x is chosen, keep the entire corner in that same end.
            start_x = attacking_x(item, team_side, 99.0, 1.0)
            box_y = 43.0 if corner_y < 50.0 else 57.0
            end_x = 13.0 if start_x < 50.0 else 87.0
            start = {"x": start_x, "y": corner_y}
            end = {"x": end_x, "y": box_y}
            return {
                "kind": kind,
                "source": "commentary_inferred" if context.get("commentary") else "inferred",
                "anchor": start,
                "ball_path": {"start": start, "end": end},
                "highlight_player_id": None,
            }

        if kind in SHOT_LIKE_KINDS:
            start_x = PENALTY_SPOT_RIGHT_X if kind == "penalty" else 78.0
            start = semantic_shot_start(item, team_side, context) or {
                "x": attacking_x(item, team_side, start_x, 100.0 - start_x),
                "y": player_anchor["y"] if player_anchor else 50.0,
            }
            end = semantic_shot_end(item, team_side, context, kind)
            return {
                "kind": kind,
                "source": "commentary_inferred" if context.get("commentary") else "inferred",
                "anchor": start,
                "ball_path": {"start": start, "end": end},
                "highlight_player_id": None,
            }

        if kind == "offside":
            anchor = {
                "x": attacking_x(item, team_side, 82.0, 18.0),
                "y": player_anchor["y"] if player_anchor else 50.0,
            }
        elif player_anchor:
            anchor = player_anchor
        else:
            anchor = {
                "x": 66.0 if team_side == "home" else 34.0 if team_side == "away" else 50.0,
                "y": 50.0,
            }

        return {
            "kind": kind,
            "source": "inferred",
            "anchor": anchor,
            "ball_path": None,
            "highlight_player_id": None,
        }

    # Prefer richer fixture events when timeline contains the same occurrence.
    merged: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for source_kind in ("events", "timeline"):
        for raw in game.get(source_kind, []) or []:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            kind = category(item)
            if kind == "substitution":
                continue

            # Minute/team/type alone is NOT an attempt identifier: two
            # shots by the same team can occur in the same minute. Only
            # suppress repeated copies of an identical provider row here.
            row_id = item.get("id")
            dedupe_key = (
                (source_kind, str(row_id))
                if row_id is not None
                else (
                    source_kind,
                    item.get("minute"),
                    item.get("extra_minute"),
                    kind,
                    item.get("team_id"),
                    item.get("player_id"),
                    item.get("text"),
                    item.get("sort_order"),
                )
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            item["source_kind"] = "event" if source_kind == "events" else "timeline"

            # Normalize ownership once so every consumer (Spatial, timeline
            # crest, filters, goal/shot/corner rendering) sees the same team.
            team_side = side(item)
            if team_side == "home":
                item["is_home"] = True
            elif team_side == "away":
                item["is_home"] = False

            # Enrich the structured event with the closest play-by-play text.
            # Event/subtype remains authoritative for scorer/assist identity;
            # commentary adds body-part, shot-zone, assist-style and goal-target
            # semantics that are not present in the basic event row.
            matched_commentary = commentary_for_event(item, kind)
            detail = dict(item.get("detail") or {})
            if matched_commentary:
                comment_text = str(matched_commentary.get("comment") or "")
                comment_context = shot_context_from_comment(comment_text)
                for key, value in comment_context.items():
                    if key in {"body_part", "situation"}:
                        detail.setdefault(key, value)
                    else:
                        detail[key] = value

                if kind in ATTEMPT_KINDS:
                    shooter = commentary_player_for_role(comment_text, "shooter")
                    outcome_hint = str(comment_context.get("shot_outcome_hint") or "").casefold()
                    defensive_actor = (
                        defensive_actor_from_comment(
                            item,
                            comment_text,
                            "save" if outcome_hint == "saved" else "block",
                            attacker_side=(
                                shooter.get("team_location")
                                if shooter is not None
                                else None
                            ),
                        )
                        if outcome_hint in {"saved", "blocked"}
                        else None
                    )
                    structured_actor = player_for(item)
                    structured_is_goalkeeper = bool(
                        structured_actor
                        and str(structured_actor.get("role") or "").casefold() == "goalkeeper"
                    )
                    structured_is_defensive_actor = bool(
                        defensive_actor
                        and item.get("player_id") is not None
                        and str(defensive_actor.get("player_id")) == str(item.get("player_id"))
                    )

                    should_replace_shooter = bool(
                        shooter
                        and (
                            not item.get("player")
                            or item.get("player_id") is None
                            or structured_is_defensive_actor
                            or (
                                structured_is_goalkeeper
                                and str(shooter.get("player_id")) != str(item.get("player_id"))
                            )
                        )
                    )
                    if should_replace_shooter and shooter is not None:
                        if item.get("player_id") is not None or item.get("player"):
                            detail["provider_actor_player_id"] = item.get("player_id")
                            detail["provider_actor_player_name"] = item.get("player")
                        item["player_id"] = shooter.get("player_id")
                        item["player"] = shooter.get("name")
                        if shooter.get("team_id") is not None:
                            item["team_id"] = shooter.get("team_id")
                        if shooter.get("team_location") == "home":
                            item["is_home"] = True
                        elif shooter.get("team_location") == "away":
                            item["is_home"] = False

                    if defensive_actor is not None:
                        detail["outcome_player_id"] = defensive_actor.get("player_id")
                        detail["outcome_player_name"] = defensive_actor.get("name")
                        detail["outcome_player_role"] = (
                            "Goalkeeper"
                            if int(defensive_actor.get("position_id") or 0) == 24
                            else "Defender"
                        )

                    if comment_context.get("assist_type") or "assist" in comment_text.casefold():
                        assister = commentary_player_for_role(
                            comment_text,
                            "assist",
                            exclude_player_id=item.get("player_id"),
                        )
                        if assister is not None:
                            if (
                                item.get("related_player_id") is not None
                                and str(item.get("related_player_id")) != str(assister.get("player_id"))
                            ):
                                detail["provider_related_player_id"] = item.get("related_player_id")
                                detail["provider_related_player_name"] = item.get("related_player_name")
                            item["related_player_id"] = assister.get("player_id")
                            item["related_player_name"] = assister.get("name")

                item["commentary_id"] = matched_commentary.get("id")
                item["commentary_text"] = comment_text
                detail["commentary_provenance"] = {
                    "commentary_id": matched_commentary.get("id"),
                    "minute": matched_commentary.get("minute"),
                    "extra_minute": matched_commentary.get("extra_minute"),
                    "sort_order": matched_commentary.get(
                        "sort_order", matched_commentary.get("order")
                    ),
                }
                # A statistical timeline row may lack stoppage-time fields.
                # If the text is matched confidently, preserve its clock
                # for sorting, display and subsequent event reconciliation.
                if item.get("extra_minute") is None and matched_commentary.get("extra_minute") is not None:
                    item["extra_minute"] = matched_commentary["extra_minute"]
                    detail["clock_source"] = "matched_commentary"
                if item.get("sort_order") is None and matched_commentary.get("sort_order") is not None:
                    item["sort_order"] = matched_commentary["sort_order"]
            item["detail"] = detail

            team_side = side(item)
            if team_side == "home":
                item["is_home"] = True
            elif team_side == "away":
                item["is_home"] = False

            semantic_kind = semantic_kind_from_comment(
                kind,
                matched_commentary,
                detail,
            )
            if semantic_kind != kind:
                item["original_spatial_kind"] = kind
                kind = semantic_kind

            trend_context = trend_context_for_event(item)
            if trend_context:
                item["trend_context"] = trend_context

            spatial_data = spatial(item, kind)
            # Ball-coordinate samples sometimes coincide with referee actions
            # in the same displayed minute. Do not overwrite a VAR decision's
            # attacking-end anchor with an unrelated ball sample.
            decision_only = kind in {"penalty_disallowed", "goal_disallowed", "card"}
            coordinate_track = (
                [] if decision_only
                else event_coordinate_track(item, spatial_data, kind)
            )
            coordinate_evidence_track = list(coordinate_track)
            shot_start_index = 0

            if coordinate_track and kind == "goal":
                coordinate_track, shot_start_index = extend_shot_track_with_assist(
                    item,
                    coordinate_track,
                )
            elif coordinate_track and kind in SHOT_LIKE_KINDS:
                coordinate_track, shot_start_index = split_assisted_shot_track(
                    item,
                    coordinate_track,
                    kind,
                    detail,
                )
                if shot_start_index == 0 and (
                    item.get("related_player_id")
                    or item.get("related_player_name")
                    or detail.get("assist_type")
                ):
                    coordinate_track, shot_start_index = extend_shot_track_with_assist(
                        item,
                        coordinate_track,
                    )

            if coordinate_track:
                has_assist_phase = shot_start_index > 0
                if kind == "goal" and has_assist_phase:
                    spatial_data["source"] = "stored_assist_goal"
                elif kind in SHOT_LIKE_KINDS and has_assist_phase:
                    spatial_data["source"] = "stored_assist_shot"
                else:
                    spatial_data["source"] = "stored"

                spatial_data["ball_track"] = coordinate_track
                spatial_data["anchor"] = coordinate_track[0]
                spatial_data["ball_path"] = {
                    "start": coordinate_track[0],
                    "end": coordinate_track[-1],
                }

                if kind in ATTEMPT_KINDS:
                    # Player markers are not tied to ball-path endpoints.
                    # Position them only when comments/facts/player_positions
                    # give us evidence for an actor location.
                    semantic_actor_anchor = semantic_shot_start(
                        item,
                        team_side,
                        detail,
                    )
                    stored_actor_anchor = player_position_anchor(
                        item,
                        item.get("player_id"),
                    )
                    actor_anchor = semantic_actor_anchor or stored_actor_anchor
                    if actor_anchor is not None:
                        spatial_data["shot_actor_anchor"] = actor_anchor
                    spatial_data["shot_start_index"] = shot_start_index

                    if has_assist_phase:
                        stored_assist_anchor = player_position_anchor(
                            item,
                            item.get("related_player_id"),
                        )
                        inferred_assist_anchor = semantic_assist_anchor(
                            item,
                            team_side,
                            detail,
                        )
                        assist_anchor = stored_assist_anchor or inferred_assist_anchor
                        if assist_anchor is not None:
                            spatial_data["assist_actor_anchor"] = assist_anchor

                    spatial_data["phases"] = (
                        [
                            {
                                "kind": "assist",
                                "start_index": 0,
                                "end_index": shot_start_index,
                            },
                            {
                                "kind": "shot",
                                "start_index": shot_start_index,
                                "end_index": len(coordinate_track) - 1,
                            },
                        ]
                        if has_assist_phase
                        else [
                            {
                                "kind": "shot",
                                "start_index": 0,
                                "end_index": len(coordinate_track) - 1,
                            }
                        ]
                    )

                    outcome_marker = outcome_marker_for_shot(
                        item,
                        detail,
                        coordinate_track[-1],
                        kind,
                    )
                    if outcome_marker:
                        spatial_data["outcome_marker"] = outcome_marker

                item["ball_track"] = coordinate_track
                item["ball_path"] = spatial_data["ball_path"]
            if not coordinate_track and kind in ATTEMPT_KINDS:
                semantic_actor_anchor = semantic_shot_start(item, team_side, detail)
                stored_actor_anchor = player_position_anchor(item, item.get("player_id"))
                path_end = (
                    spatial_data.get("ball_path", {}).get("end")
                    if isinstance(spatial_data.get("ball_path"), dict)
                    else None
                )
                actor_anchor = semantic_actor_anchor or stored_actor_anchor
                if actor_anchor is not None:
                    spatial_data["shot_actor_anchor"] = actor_anchor

                stored_assist_anchor = player_position_anchor(
                    item,
                    item.get("related_player_id"),
                )
                inferred_assist_anchor = semantic_assist_anchor(
                    item,
                    team_side,
                    detail,
                )
                assist_anchor = stored_assist_anchor or inferred_assist_anchor
                if assist_anchor is not None:
                    spatial_data["assist_actor_anchor"] = assist_anchor

                outcome_marker = outcome_marker_for_shot(item, detail, path_end, kind)
                if outcome_marker:
                    spatial_data["outcome_marker"] = outcome_marker
            if kind in ATTEMPT_KINDS and kind != "woodwork":
                spatial_data = semantic_attempt_spatial(
                    item,
                    kind,
                    detail,
                    coordinate_evidence_track,
                    spatial_data,
                )
                semantic_track = list(spatial_data.get("ball_track") or [])
                if semantic_track:
                    item["ball_track"] = semantic_track
                    item["ball_path"] = spatial_data.get("ball_path")
                else:
                    item.pop("ball_track", None)
                    item["ball_path"] = spatial_data.get("ball_path")

            if kind in {
                "shot",
                "shot_on_target",
                "shot_off_target",
                "blocked_shot",
                "penalty",
            }:
                defensive_actor_spatial(item, spatial_data, detail)
            item["spatial"] = spatial_data
            if not item.get("player") and item.get("player_id") is not None:
                current = player_for(item)
                if current is not None:
                    item["player"] = current.get("name")

            if not item.get("related_player_name") and item.get("related_player_id") is not None:
                item["related_player_name"] = player_name_for_id(item.get("related_player_id"))

            item["semantic_type"] = kind
            if kind == "goal":
                # Normalize the semantic event so UI never presents a scored
                # goal as merely a corner/shot.
                item["display_type"] = "Goal"
                item["text"] = "Goal"
                scorer = item.get("player")
                assist = item.get("related_player_name")
                if scorer:
                    item["scorer"] = scorer
                if assist and assist != scorer:
                    item["assist"] = assist
            elif kind == "shot_on_target":
                item["display_type"] = "Shot On Target"
            elif kind == "blocked_shot":
                item["display_type"] = "Blocked Shot"
            elif kind == "woodwork":
                item["display_type"] = "Woodwork"
            elif kind == "shot_off_target":
                item["display_type"] = "Shot Off Target"
            elif kind == "shot":
                item["display_type"] = "Shot"
            elif kind == "woodwork":
                item["display_type"] = "Woodwork"
            elif kind == "corner":
                item["display_type"] = "Corner"
            else:
                item["display_type"] = item.get("text") or item.get("type") or kind

            merged.append(item)

    def _video_name_side(team_name: Any) -> str | None:
        normalized = str(team_name or "").strip().casefold()
        if not normalized:
            return None
        home_name = str(game.get("home_team", {}).get("name") or "").strip().casefold()
        away_name = str(game.get("away_team", {}).get("name") or "").strip().casefold()
        if normalized == home_name or normalized in home_name or home_name in normalized:
            return "home"
        if normalized == away_name or normalized in away_name or away_name in normalized:
            return "away"
        return None

    def _video_team_side(team_id: Any) -> str | None:
        try:
            normalized = int(team_id)
            home_id = int(home_team_id) if home_team_id is not None else None
            away_id = int(away_team_id) if away_team_id is not None else None
        except (TypeError, ValueError):
            return None
        if normalized == home_id:
            return "home"
        if normalized == away_id:
            return "away"
        return None

    def _video_track(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        result: list[dict[str, Any]] = []
        for point in value:
            if not isinstance(point, dict):
                continue
            try:
                x = float(point.get("x"))
                y = float(point.get("y"))
            except (TypeError, ValueError):
                continue
            result.append({
                "x": max(0.0, min(100.0, x)),
                "y": max(0.0, min(100.0, y)),
                "timer": point.get("timer"),
                "period_id": point.get("period_id"),
            })
        return result

    def _video_positions(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        result: list[dict[str, Any]] = []
        for position in value:
            if not isinstance(position, dict):
                continue
            player_id = position.get("player_id")
            try:
                x = float(position.get("x"))
                y = float(position.get("y"))
            except (TypeError, ValueError):
                continue
            current: dict[str, Any] = {
                "x": max(0.0, min(100.0, x)),
                "y": max(0.0, min(100.0, y)),
            }
            if player_id is not None:
                try:
                    current["player_id"] = int(player_id)
                except (TypeError, ValueError):
                    pass
            if position.get("player_name"):
                current["player_name"] = position.get("player_name")
            if position.get("team"):
                current["team"] = position.get("team")
            result.append(current)
        return result

    def _video_event_meta(video: dict[str, Any]) -> dict[str, Any]:
        return {
            "provider": video.get("provider"),
            "video_id": video.get("video_id"),
            "video_event_key": (
                video.get("video_event_key")
                or video.get("video_event_id")
                or video.get("id")
            ),
            "start_seconds": video.get("video_start_seconds"),
            "end_seconds": video.get("video_end_seconds"),
            "confidence": video.get("confidence"),
            "analysis": video.get("analysis"),
            "source": video.get("source"),
            "transcript_text": video.get("transcript_text"),
        }

    for video in game.get("video_events", []) or []:
        if not isinstance(video, dict):
            continue

        minute = video.get("match_minute")
        player_id = video.get("player_id")
        player_name = str(video.get("player_name") or player_name_for_id(player_id) or "").strip()
        event_label = video.get("display_label") or video.get("event_label") or video.get("transcript_text")
        kind = category({
            "type": video.get("event_type"),
            "text": event_label,
        })
        video_side = _video_name_side(video.get("team_name")) or _video_team_side(video.get("team_id"))
        video_event_id = video.get("video_event_key") or video.get("video_event_id") or video.get("id")
        track = _video_track(video.get("ball_track"))
        positions = _video_positions(video.get("player_positions"))

        candidates: list[tuple[float, dict[str, Any]]] = []
        for existing in merged:
            existing_kind = (existing.get("spatial") or {}).get("kind") or category(existing)
            if existing_kind != kind:
                continue

            existing_minute = existing.get("minute")
            if minute is not None and existing_minute is not None:
                try:
                    minute_delta = abs(int(existing_minute) - int(minute))
                except (TypeError, ValueError):
                    minute_delta = 99
                if minute_delta > 1:
                    continue
            else:
                minute_delta = 2

            score = float(minute_delta)
            if (
                video.get("match_event_id") is not None
                and str(existing.get("id")) == str(video.get("match_event_id"))
            ):
                score -= 10.0
            existing_side = side(existing)
            if video_side and existing_side and video_side != existing_side:
                score += 6.0

            if player_id is not None and existing.get("player_id") is not None:
                if str(player_id) == str(existing.get("player_id")):
                    score -= 0.5
                else:
                    score += 2.0
            existing_player = str(existing.get("player") or "").strip().casefold()
            if player_name and existing_player:
                if player_name.casefold() == existing_player:
                    score -= 0.5
                else:
                    score += 2.0
            candidates.append((score, existing))

        matched = min(candidates, key=lambda row: row[0])[1] if candidates and min(candidates, key=lambda row: row[0])[0] < 5.0 else None

        if matched is None:
            item: dict[str, Any] = {
                "id": f"video:{video_event_id}",
                "minute": minute,
                "extra_minute": video.get("extra_minute", video.get("match_extra_minute")),
                "type": video.get("event_type") or kind,
                "text": event_label or video.get("event_type") or kind,
                "player": player_name or None,
                "player_id": player_id,
                "related_player_name": video.get("related_player_name"),
                "source_kind": "video",
                "video_analysis": _video_event_meta(video),
                "video_start_seconds": video.get("video_start_seconds"),
                "video_end_seconds": video.get("video_end_seconds"),
                "video_confidence": video.get("confidence"),
                "detail": (
                    video.get("analysis")
                    if isinstance(video.get("analysis"), dict)
                    else {"transcript_text": video.get("transcript_text")}
                    if video.get("transcript_text")
                    else {}
                ),
            }
            if video_side == "home":
                item["is_home"] = True
                item["team_id"] = home_team_id
            elif video_side == "away":
                item["is_home"] = False
                item["team_id"] = away_team_id

            spatial_data = spatial(item, kind)
            if track:
                spatial_data["source"] = "video"
                spatial_data["anchor"] = track[0]
                spatial_data["ball_track"] = track
                spatial_data["ball_path"] = {"start": track[0], "end": track[-1]}
                item["ball_track"] = track
                item["ball_path"] = spatial_data["ball_path"]
            if positions:
                item["player_positions"] = positions
            item["spatial"] = spatial_data
            item["display_type"] = item["text"]
            merged.append(item)
            continue

        matched["video_analysis"] = _video_event_meta(video)
        matched["video_start_seconds"] = video.get("video_start_seconds")
        matched["video_end_seconds"] = video.get("video_end_seconds")
        matched["video_confidence"] = video.get("confidence")
        if player_id is not None and matched.get("player_id") is None:
            matched["player_id"] = player_id
        if player_name and not matched.get("player"):
            matched["player"] = player_name

        if positions and not matched.get("player_positions"):
            matched["player_positions"] = positions

        matched_spatial = matched.get("spatial") or spatial(matched, kind)
        existing_track = list(matched_spatial.get("ball_track") or [])
        if track and not existing_track:
            matched_spatial["source"] = "video"
            matched_spatial["anchor"] = track[0]
            matched_spatial["ball_track"] = track
            matched_spatial["ball_path"] = {"start": track[0], "end": track[-1]}
            matched["ball_track"] = track
            matched["ball_path"] = matched_spatial["ball_path"]
            matched["spatial"] = matched_spatial

    def semantic_event_kind(event: dict[str, Any]) -> str:
        return str(
            (event.get("spatial") or {}).get("kind")
            or event.get("semantic_type")
            or category(event)
        )

    # Collapse duplicate timeline/stat rows that describe the same attempt.
    # The real fixture payload can expose a saved shot simultaneously as raw
    # Shot On Target and Shot Off Target rows; both then attach to the same
    # commentary. One real-world attempt must produce one selectable event.
    attempt_kinds = ATTEMPT_KINDS
    semantic_priority = {
        "goal": 7,
        "penalty": 6,
        "shot_on_target": 5,
        "woodwork": 4,
        "blocked_shot": 3,
        "shot_off_target": 2,
        "shot": 1,
    }

    grouped_attempts: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for event in merged:
        current_kind = semantic_event_kind(event)
        if current_kind not in attempt_kinds:
            continue
        commentary_id = event.get("commentary_id")
        commentary_text = " ".join(str(event.get("commentary_text") or "").split()).casefold()
        if commentary_id is None and not commentary_text:
            continue
        actor_key = event.get("player_id") or str(event.get("player") or "").strip().casefold()
        evidence_key = (
            ("commentary", event.get("team_id"), str(commentary_id))
            if commentary_id is not None
            else ("text", event.get("team_id"), actor_key, commentary_text)
        )
        grouped_attempts.setdefault(evidence_key, []).append(event)

    duplicate_object_ids: set[int] = set()
    for group in grouped_attempts.values():
        if len(group) < 2:
            continue

        def canonical_score(event: dict[str, Any]) -> tuple[int, int, int, int, int]:
            current_kind = semantic_event_kind(event)
            raw_agreement = 0 if event.get("original_spatial_kind") else 1
            source_score = (
                3 if event.get("source_kind") == "event"
                else 2 if event.get("source_kind") == "timeline"
                else 1
            )
            actor_score = 1 if event.get("player_id") is not None or event.get("player") else 0
            assist_score = 1 if event.get("related_player_id") is not None or event.get("related_player_name") else 0
            return (
                semantic_priority.get(current_kind, 0),
                raw_agreement,
                source_score,
                actor_score,
                assist_score,
            )

        canonical = max(group, key=canonical_score)
        canonical_detail = dict(canonical.get("detail") or {})
        for duplicate in group:
            if duplicate is canonical:
                continue
            duplicate_object_ids.add(id(duplicate))
            for key in (
                "player_id",
                "player",
                "related_player_id",
                "related_player_name",
                "assist",
                "scorer",
            ):
                if not canonical.get(key) and duplicate.get(key):
                    canonical[key] = duplicate.get(key)
            for key, value in (duplicate.get("detail") or {}).items():
                canonical_detail.setdefault(key, value)
        canonical["detail"] = canonical_detail

    if duplicate_object_ids:
        merged = [
            event for event in merged
            if id(event) not in duplicate_object_ids
        ]

    # Woodwork can be an aggregate statistic for a shot already represented
    # by a commentary-backed attempt. An unannotated Woodwork milestone
    # must not create an extra selectable event when the SAME shooter,
    # team, period and minute identify exactly one corresponding shot.
    # Never merge a separately described frame strike, a different actor,
    # or an ambiguous choice between two possible attempts.
    redundant_woodwork_ids: set[int] = set()
    for woodwork in merged:
        if semantic_event_kind(woodwork) != "woodwork":
            continue
        if woodwork.get("commentary_id") is not None:
            continue

        woodwork_actor = woodwork.get("player_id")
        woodwork_name = str(woodwork.get("player") or "").strip().casefold()
        if woodwork_actor is None and not woodwork_name:
            continue

        candidates: list[dict[str, Any]] = []
        for attempt in merged:
            if semantic_event_kind(attempt) not in {
                "shot", "shot_on_target", "shot_off_target", "blocked_shot", "penalty",
            }:
                continue
            if attempt.get("commentary_id") is None:
                continue
            if attempt.get("team_id") != woodwork.get("team_id"):
                continue
            if attempt.get("minute") != woodwork.get("minute"):
                continue
            if attempt.get("extra_minute") != woodwork.get("extra_minute"):
                continue
            if (
                attempt.get("period_id") is not None
                and woodwork.get("period_id") is not None
                and attempt.get("period_id") != woodwork.get("period_id")
            ):
                continue
            attempt_actor = attempt.get("player_id")
            attempt_name = str(attempt.get("player") or "").strip().casefold()
            actor_matches = (
                str(attempt_actor) == str(woodwork_actor)
                if attempt_actor is not None and woodwork_actor is not None
                else bool(woodwork_name and attempt_name and woodwork_name == attempt_name)
            )
            if actor_matches:
                candidates.append(attempt)

        if len(candidates) != 1:
            continue
        attempt = candidates[0]
        detail = dict(attempt.get("detail") or {})
        flags = list(detail.get("secondary_flags") or [])
        if "woodwork" not in flags:
            flags.append("woodwork")
        detail["secondary_flags"] = flags
        ids = list(detail.get("woodwork_stat_ids") or [])
        if woodwork.get("id") is not None and woodwork["id"] not in ids:
            ids.append(woodwork["id"])
        detail["woodwork_stat_ids"] = ids
        detail["outcome_evidence_note"] = (
            "Woodwork was reported as a statistic on this attempt; "
            "the exact frame contact is unverified."
        )
        attempt["detail"] = detail
        # Keep the attempt's actual primary outcome (saved/blocked/missed)
        # and its existing trajectory. Never add an invented post/crossbar
        # bounce to a save merely because of an aggregate Woodwork statistic.
        redundant_woodwork_ids.add(id(woodwork))

    if redundant_woodwork_ids:
        merged = [
            event for event in merged
            if id(event) not in redundant_woodwork_ids
        ]

    # Administrative VAR decisions describe refereeing, not a shot. Do not
    # merge them into an unrelated attempt merely because they share the
    # displayed minute: multiple possessions occur during stoppage time.
    # Keep a decision selectable, linked to a restart only with team and
    # same-period support, and never infer a blocker from its named player.
    # A corner and the shot taken FROM it are distinct football actions:
    # retain both selectable rows. Link the restart to the following attempt
    # when commentary explicitly states "after a corner", and only when the
    # team, period, clock, and candidate match unambiguously.
    corners = [
        e for e in merged if semantic_event_kind(e) == "corner"
    ]
    for attempt in merged:
        if semantic_event_kind(attempt) not in attempt_kinds:
            continue
        detail = dict(attempt.get("detail") or {})
        if str(detail.get("situation") or "").casefold() != "corner":
            continue
        if attempt.get("commentary_id") is None:
            continue
        possible_corners = []
        for corner in corners:
            if side(corner) != side(attempt) or side(corner) not in {"home", "away"}:
                continue
            if (
                corner.get("period_id") is not None
                and attempt.get("period_id") is not None
                and corner.get("period_id") != attempt.get("period_id")
            ):
                continue
            try:
                minutes_apart = int(attempt["minute"]) - int(corner["minute"])
            except (KeyError, TypeError, ValueError):
                continue
            if minutes_apart in (0, 1):
                possible_corners.append(corner)
        if len(possible_corners) != 1:
            continue
        corner = possible_corners[0]
        if corner.get("id") is None or attempt.get("id") is None:
            continue
        detail["preceded_by_corner_event_id"] = corner["id"]
        attempt["detail"] = detail
        corner_detail = dict(corner.get("detail") or {})
        corner_detail["follow_up_shot_event_id"] = attempt["id"]
        corner["detail"] = corner_detail

    # A penalty review can be followed by a corner awarded to the SAME
    # side. Link the actions without converting a referee decision into a
    # shot or merging unrelated attempts by clock minute.
    for decision in merged:
        if semantic_event_kind(decision) != "penalty_disallowed":
            continue
        matches = []
        for corner in corners:
            if side(corner) != side(decision) or side(corner) not in {"home", "away"}:
                continue
            if (
                corner.get("period_id") is not None
                and decision.get("period_id") is not None
                and corner.get("period_id") != decision.get("period_id")
            ):
                continue
            try:
                delta = int(corner["minute"]) - int(decision["minute"])
            except (KeyError, TypeError, ValueError):
                continue
            if delta in (0, 1):
                matches.append(corner)
        if len(matches) != 1:
            continue
        corner = matches[0]
        if corner.get("id") is None or decision.get("id") is None:
            continue
        decision_detail = dict(decision.get("detail") or {})
        decision_detail["follow_up_corner_event_id"] = corner["id"]
        decision_detail["follow_up_corner_team"] = (
            game.get("home_team", {}).get("name")
            if side(corner) == "home"
            else game.get("away_team", {}).get("name")
        )
        decision_detail["restart_link_source"] = "same_team_period_clock"
        decision["detail"] = decision_detail
        corner_detail = dict(corner.get("detail") or {})
        corner_detail["preceded_by_penalty_decision_event_id"] = decision["id"]
        corner["detail"] = corner_detail

    # Provider may expose the scored attempt as both a goal event and a
    # shot-on-target event. Keep the Goal as the canonical selectable event
    # when minute/team/scorer identify the same action.
    goals = [event for event in merged if event.get("spatial", {}).get("kind") == "goal"]
    shots_on_target = [
        event for event in merged
        if event.get("spatial", {}).get("kind") == "shot_on_target"
    ]

    def same_actor(a: dict[str, Any], b: dict[str, Any]) -> bool:
        if a.get("player_id") is not None and b.get("player_id") is not None:
            return str(a.get("player_id")) == str(b.get("player_id"))
        a_name = str(a.get("player") or "").strip().casefold()
        b_name = str(b.get("player") or "").strip().casefold()
        return bool(a_name and b_name and a_name == b_name)

    # When Provider exposes a goal plus its scored shot as separate
    # events, the shot-on-target entry may be the one that resolves cleanly to
    # the coordinate stream. Transfer that stored traversal onto the Goal
    # before removing the duplicate shot event.
    for goal in goals:
        goal_spatial = goal.get("spatial") or {}
        if goal_spatial.get("source") == "stored" and goal_spatial.get("ball_track"):
            continue

        candidates = [
            shot for shot in shots_on_target
            if shot.get("minute") == goal.get("minute")
            and shot.get("extra_minute") == goal.get("extra_minute")
            and shot.get("team_id") == goal.get("team_id")
            and (
                same_actor(goal, shot)
                or goal.get("player_id") is None
                or shot.get("player_id") is None
            )
            and (shot.get("spatial") or {}).get("source") == "stored"
            and (shot.get("spatial") or {}).get("ball_track")
        ]
        if not candidates:
            continue

        shot = candidates[0]
        shot_spatial = shot["spatial"]
        track = list(shot_spatial.get("ball_track") or [])
        if not track:
            continue

        goal_spatial["source"] = "stored"
        goal_spatial["anchor"] = track[0]
        goal_spatial["ball_track"] = track
        goal_spatial["ball_path"] = {
            "start": track[0],
            "end": track[-1],
        }
        goal["spatial"] = goal_spatial
        goal["ball_track"] = track
        goal["ball_path"] = goal_spatial["ball_path"]

    cleaned: list[dict[str, Any]] = []
    for event in merged:
        if event.get("spatial", {}).get("kind") == "shot_on_target":
            duplicate_goal = any(
                goal.get("minute") == event.get("minute")
                and goal.get("extra_minute") == event.get("extra_minute")
                and goal.get("team_id") == event.get("team_id")
                and (
                    same_actor(goal, event)
                    or goal.get("player_id") is None
                    or event.get("player_id") is None
                )
                for goal in goals
            )
            if duplicate_goal:
                continue
        cleaned.append(event)
    merged = cleaned

    # CV is a geometry source, never an event-semantics source. The event id
    # is established by provider/timeline/commentary first; video tracks can
    # then replace its spatial path when the synchronized event has sufficient
    # visual evidence.
    cv_by_event: dict[str, list[dict[str, Any]]] = {}
    for sample in game.get("video_cv_tracks", []) or []:
        if not isinstance(sample, dict) or sample.get("match_event_id") is None:
            continue
        cv_by_event.setdefault(str(sample["match_event_id"]), []).append(sample)

    for event in merged:
        event_id = event.get("id")
        if event_id is None:
            continue
        samples = cv_by_event.get(str(event_id), [])
        if not samples:
            continue

        ball_samples = [
            sample for sample in samples
            if str(sample.get("object_kind") or "").casefold() == "ball"
            and sample.get("x") is not None
            and sample.get("y") is not None
            and float(sample.get("confidence") or 0.0) >= 0.20
        ]
        ball_samples.sort(
            key=lambda sample: (
                float(sample.get("video_time_seconds") or 0.0),
                int(sample.get("frame_index") or 0),
            )
        )

        player_samples: dict[int, list[dict[str, Any]]] = {}
        visual_tracks: dict[str, list[dict[str, Any]]] = {}
        for sample in samples:
            if str(sample.get("object_kind") or "").casefold() != "person":
                continue
            if sample.get("x") is None or sample.get("y") is None:
                continue

            track_key = (
                f"track:{sample.get('track_id')}"
                if sample.get("track_id") is not None
                else f"player:{sample.get('player_id')}"
                if sample.get("player_id") is not None
                else None
            )
            if track_key is not None:
                visual_tracks.setdefault(track_key, []).append(sample)

            if sample.get("player_id") is None:
                continue
            try:
                player_id = int(sample["player_id"])
            except (TypeError, ValueError):
                continue
            player_samples.setdefault(player_id, []).append(sample)

        for track in player_samples.values():
            track.sort(key=lambda sample: float(sample.get("video_time_seconds") or 0.0))
        for track in visual_tracks.values():
            track.sort(key=lambda sample: float(sample.get("video_time_seconds") or 0.0))

        if len(ball_samples) >= 2:
            track = [
                {
                    "x": round(float(sample["x"]), 3),
                    "y": round(float(sample["y"]), 3),
                    "timer": round(float(sample.get("video_time_seconds") or 0.0), 3),
                    "period_id": event.get("period_id"),
                }
                for sample in ball_samples
            ]
            spatial = dict(event.get("spatial") or {})
            spatial.update({
                "source": "video_cv",
                "ball_track": track,
                "anchor": track[0],
                "ball_path": {"start": track[0], "end": track[-1]},
                "cv_confidence": round(
                    sum(float(sample.get("confidence") or 0.0) for sample in ball_samples)
                    / len(ball_samples),
                    4,
                ),
            })

            shooter_id = event.get("player_id")
            if shooter_id is not None:
                try:
                    shooter_track = player_samples.get(int(shooter_id), [])
                except (TypeError, ValueError):
                    shooter_track = []
                if shooter_track:
                    sample = shooter_track[-1]
                    spatial["shot_actor_anchor"] = {
                        "x": round(float(sample["x"]), 3),
                        "y": round(float(sample["y"]), 3),
                    }

            assist_id = event.get("related_player_id")
            if assist_id is not None:
                try:
                    assist_track = player_samples.get(int(assist_id), [])
                except (TypeError, ValueError):
                    assist_track = []
                if assist_track:
                    sample = assist_track[0]
                    spatial["assist_actor_anchor"] = {
                        "x": round(float(sample["x"]), 3),
                        "y": round(float(sample["y"]), 3),
                    }

            if visual_tracks:
                spatial["cv_player_tracks"] = [
                    {
                        "track_id": track_rows[0].get("track_id") if track_rows else None,
                        "player_id": track_rows[0].get("player_id") if track_rows else None,
                        "team_id": track_rows[0].get("team_id") if track_rows else None,
                        "points": [
                            {
                                "x": round(float(sample["x"]), 3),
                                "y": round(float(sample["y"]), 3),
                                "video_time_seconds": round(
                                    float(sample.get("video_time_seconds") or 0.0),
                                    3,
                                ),
                                "confidence": sample.get("confidence"),
                            }
                            for sample in track_rows
                        ],
                    }
                    for _, track_rows in sorted(visual_tracks.items())
                ]

            if player_samples:
                event["player_positions"] = [
                    {
                        "player_id": player_id,
                        "player_name": player_name_for_id(player_id),
                        "team": (
                            "home"
                            if track_rows[-1].get("team_id") is not None
                            and home_team_id is not None
                            and int(track_rows[-1]["team_id"]) == int(home_team_id)
                            else "away"
                            if track_rows[-1].get("team_id") is not None
                            and away_team_id is not None
                            and int(track_rows[-1]["team_id"]) == int(away_team_id)
                            else None
                        ),
                        "x": round(float(track_rows[-1]["x"]), 3),
                        "y": round(float(track_rows[-1]["y"]), 3),
                    }
                    for player_id, track_rows in sorted(player_samples.items())
                ]

            event["spatial"] = spatial
            event["ball_track"] = track
            event["ball_path"] = spatial["ball_path"]

    # Every selectable event needs a visible pitch movement. Prefer real
    # ball tracks and semantic action paths above; for non-ball events such
    # as cards or fouls, show a clearly disclosed contextual reconstruction
    # rather than claiming the card itself has a measured ball flight.
    for event in merged:
        spatial_data = dict(event.get("spatial") or {})
        # VAR checks, disallowed penalties, and cards are administrative
        # outcomes, not measurable ball traversals. A synthetic shot-like
        # path here would be actively misleading.
        if semantic_event_kind(event) in {
            "penalty_disallowed", "goal_disallowed", "card",
        }:
            spatial_data.update({
                "source": "decision_only",
                "ball_track": [],
                "ball_path": None,
                "reconstruction_note": (
                    spatial_data.get("reconstruction_note")
                    or "Referee or disciplinary decision; no ball trajectory is implied."
                ),
            })
            event["spatial"] = spatial_data
            event["ball_track"] = []
            event["ball_path"] = None
            continue
        track = list(spatial_data.get("ball_track") or event.get("ball_track") or [])
        path = spatial_data.get("ball_path") or event.get("ball_path")
        if len(track) >= 2:
            continue
        if isinstance(path, dict):
            path_start, path_end = path.get("start"), path.get("end")
            if (
                isinstance(path_start, dict)
                and isinstance(path_end, dict)
                and path_start.get("x") is not None
                and path_start.get("y") is not None
                and path_end.get("x") is not None
                and path_end.get("y") is not None
                and (
                    abs(float(path_start["x"]) - float(path_end["x"])) > 0.05
                    or abs(float(path_start["y"]) - float(path_end["y"])) > 0.05
                )
            ):
                spatial_data["ball_track"] = [path_start, path_end]
                event["spatial"] = spatial_data
                event["ball_track"] = [path_start, path_end]
                continue

        anchor = spatial_data.get("anchor")
        if not isinstance(anchor, dict) or anchor.get("x") is None or anchor.get("y") is None:
            player_id = event.get("player_id")
            positioned = players_by_id.get(int(player_id)) if player_id is not None and str(player_id).isdigit() else None
            if positioned is not None:
                anchor = {"x": positioned["x"], "y": positioned["y"]}
        team_side = side(event)
        target = attacking_x(event, team_side, 82.0, 18.0)
        direction = 1.0 if target > 50.0 else -1.0
        if not isinstance(anchor, dict) or anchor.get("x") is None or anchor.get("y") is None:
            anchor = {"x": target, "y": 50.0}
        end = {
            "x": round(max(2.0, min(98.0, float(anchor["x"]))), 3),
            "y": round(max(2.0, min(98.0, float(anchor["y"]))), 3),
        }
        step = 12.0 if semantic_event_kind(event) == "offside" else 6.0
        start = {
            "x": round(max(2.0, min(98.0, end["x"] - direction * step)), 3),
            "y": round(max(2.0, min(98.0, end["y"] + (3.0 if end["y"] < 50.0 else -3.0))), 3),
        }
        spatial_data.update({
            "source": "context_inferred",
            "anchor": start,
            "ball_path": {"start": start, "end": end},
            "ball_track": [start, end],
            "shot_start_index": 0,
            "reconstruction_note": (
                "Illustrative contextual movement; no measured ball trajectory "
                "is available for this event."
            ),
        })
        event["spatial"] = spatial_data
        event["ball_path"] = spatial_data["ball_path"]
        event["ball_track"] = spatial_data["ball_track"]

    # Build referee sequences from the actual provider commentary. An
    # award at 45+3, concession at 45+5 and review at 45+7 are different
    # chronological facts, even though their regulation minute is the same.
    # Link only a unique decision for the beneficiary team in that minute.
    decisions_by_clock: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for event in merged:
        if semantic_event_kind(event) != "penalty_disallowed":
            continue
        beneficiary = side(event)
        if beneficiary in {"home", "away"}:
            key = (_clock_number(event.get("minute"), -1), beneficiary)
            decisions_by_clock.setdefault(key, []).append(event)

    for (minute, beneficiary), decisions in decisions_by_clock.items():
        if len(decisions) != 1:
            continue
        event = decisions[0]
        event_extra = event.get("extra_minute")
        related = [
            step for step in penalty_commentary_steps
            if step["team_side"] == beneficiary
            and _clock_number(step.get("minute"), -1) == minute
            and (
                event_extra is None
                or step.get("extra_minute") is None
                or _clock_number(step["extra_minute"]) <= _clock_number(event_extra)
            )
        ]
        if not related:
            continue
        detail = dict(event.get("detail") or {})
        detail["ordered_commentary_steps"] = related
        detail["commentary_step_ids"] = [
            step["commentary_id"] for step in related
            if step.get("commentary_id") is not None
        ]
        event["detail"] = detail

    # Ordered evidence for the whole event, not just the moving ball.
    # Referee review/decision steps happen after the on-pitch sequence and
    # must never be represented as a second pass, shot, or ball trajectory.
    for event in merged:
        detail = dict(event.get("detail") or {})
        spatial_data = event.get("spatial") or {}
        kind = semantic_event_kind(event)
        sequence: list[dict[str, Any]] = []

        def append_phase(
            phase_kind: str, label: str, actor: str | None = None,
            actor_id: Any = None, evidence: str = "event",
            note: str | None = None,
        ) -> None:
            phase: dict[str, Any] = {
                "kind": phase_kind,
                "label": label,
                "actor_name": actor,
                "actor_id": actor_id,
                "evidence": evidence,
            }
            if note:
                phase["note"] = note
            sequence.append(phase)

        if kind in ATTEMPT_KINDS:
            assister_name = (
                event.get("related_player_name") or event.get("assist")
            )
            if assister_name:
                append_phase(
                    "assist", "Pass / assist", str(assister_name),
                    event.get("related_player_id"), "event_and_commentary",
                )
            shooter_name = event.get("player") or event.get("scorer")
            append_phase(
                "shot", "Shot" if kind != "goal" else "Scoring attempt",
                str(shooter_name) if shooter_name else None,
                event.get("player_id"), "event_and_commentary",
            )
            outcome = spatial_data.get("outcome_kind")
            if outcome not in {"save", "block"}:
                outcome = (
                    "block" if kind == "blocked_shot"
                    else "save" if str(detail.get("shot_outcome_hint") or "").casefold() == "saved"
                    else None
                )
            if outcome:
                actor_name = (
                    spatial_data.get("outcome_actor_name")
                    or detail.get("outcome_player_name")
                )
                append_phase(
                    outcome,
                    "Shot blocked" if outcome == "block" else "Shot saved",
                    str(actor_name) if actor_name else None,
                    spatial_data.get("outcome_actor_id") or detail.get("outcome_player_id"),
                    str(spatial_data.get("outcome_actor_identification_source") or "commentary"),
                    (
                        "Contact location inferred; not player-tracking data."
                        if spatial_data.get("outcome_actor_anchor_source") == "inferred_contact_point"
                        else None
                    ),
                )
            elif kind == "goal":
                append_phase("goal", "Goal scored", str(shooter_name) if shooter_name else None)
            elif kind == "woodwork":
                append_phase("woodwork", "Goal frame struck", str(shooter_name) if shooter_name else None)

            if "woodwork" in detail.get("secondary_flags", []):
                append_phase(
                    "woodwork", "Woodwork also reported",
                    evidence="provider_statistic",
                    note="Frame contact cannot be independently located.",
                )
            if "penalty_disallowed" in detail.get("secondary_flags", []):
                append_phase(
                    "review", "Penalty reviewed",
                    evidence="inferred_from_cancelled_decision",
                    note="Review implied by the cancelled penalty annotation.",
                )
                append_phase(
                    "decision", "Penalty cancelled",
                    evidence="provider_referee_decision",
                )
        elif kind == "penalty_disallowed":
            ordered_steps = detail.get("ordered_commentary_steps") or []
            for step in ordered_steps:
                kind_label = step["kind"]
                append_phase(
                    kind_label, step["label"],
                    step.get("actor_name"),
                    evidence="provider_commentary",
                )
                sequence[-1].update({
                    "minute": step.get("minute"),
                    "extra_minute": step.get("extra_minute"),
                    "commentary_id": step.get("commentary_id"),
                    "sort_order": step.get("sort_order"),
                })
            if not any(step["kind"] == "review" for step in ordered_steps):
                append_phase(
                    "review", "Penalty decision reviewed",
                    evidence="inferred_from_cancelled_decision",
                    note="Review implied by the cancellation record; no ball tracking.",
                )
            append_phase(
                "decision", "Penalty cancelled",
                str(event.get("player") or "") or None,
                event.get("player_id"),
                "provider_referee_decision",
            )
            if detail.get("follow_up_corner_event_id") is not None:
                append_phase(
                    "restart", "Corner awarded",
                    str(detail.get("follow_up_corner_team") or "") or None,
                    evidence="linked_restart",
                    note="Next selectable event: corner kick.",
                )
        elif kind == "corner":
            append_phase(
                "corner", "Corner kick",
                evidence="provider_event",
            )
            if detail.get("follow_up_shot_event_id") is not None:
                append_phase(
                    "link", "Next: shot from corner",
                    evidence="linked_follow_up",
                    note="The header/shot is selectable separately.",
                )
        else:
            append_phase(
                kind, str(event.get("display_type") or event.get("type") or "Event"),
                str(event.get("player") or "") or None,
                event.get("player_id"),
                "provider_event",
            )
        detail["event_sequence"] = sequence
        event["detail"] = detail

    event_by_id = {
        str(event["id"]): event
        for event in merged if event.get("id") is not None
    }

    def _event_chronology_key(
        item: dict[str, Any], visited: frozenset[str] = frozenset(),
    ) -> tuple[int, int, int, int]:
        detail = item.get("detail") or {}
        commentary_steps = detail.get("ordered_commentary_steps") or []
        # Use the last known review clock as a lower bound for an undated
        # decision. Don't claim to know its exact cancellation time.
        latest_step = commentary_steps[-1] if commentary_steps else {}
        extra = item.get("extra_minute")
        order = item.get("sort_order")
        if extra is None and latest_step.get("extra_minute") is not None:
            extra = latest_step["extra_minute"]
            if latest_step.get("sort_order") is not None:
                order = _clock_number(latest_step["sort_order"]) + 1

        # An unclocked corner/header explicitly LINKED as a following action
        # cannot sort before its predecessor's documented VAR review. This
        # changes display order only, never the original event timestamp.
        item_id = str(item.get("id") or "")
        predecessor_id = (
            detail.get("preceded_by_penalty_decision_event_id")
            or detail.get("preceded_by_corner_event_id")
        )
        if extra is None and predecessor_id is not None and item_id not in visited:
            predecessor = event_by_id.get(str(predecessor_id))
            if predecessor is not None and predecessor.get("minute") == item.get("minute"):
                prev_key = _event_chronology_key(
                    predecessor, visited | {item_id},
                )
                extra = prev_key[1]
                order = max(
                    _clock_number(order, 0), prev_key[2] + 1,
                )

        return (
            _clock_number(item.get("minute"), 999),
            _clock_number(extra),
            _clock_number(order, 999999),
            0 if item.get("source_kind") == "event"
            else 1 if item.get("source_kind") == "timeline" else 2,
        )

    merged.sort(key=_event_chronology_key)
    return merged


def _spatial_flow(game: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconstruct ball movement from stored events + timeline.

    This is explicitly inferred unless a stored coordinate is present.
    Substitutions and cards do not participate in spatial playback.
    """
    visual_players = _visual_players(game)
    players_by_id = {
        int(player["player_id"]): player
        for player in visual_players
        if player.get("player_id") is not None
    }

    combined: list[dict[str, Any]] = []
    for source_name in ("timeline", "events"):
        for item in game.get(source_name, []) or []:
            if isinstance(item, dict):
                combined.append({**item, "_source_kind": source_name})

    combined.sort(
        key=lambda item: (
            item.get("minute") if item.get("minute") is not None else 999,
            item.get("extra_minute") if item.get("extra_minute") is not None else 0,
            0 if item.get("_source_kind") == "timeline" else 1,
            item.get("sort_order") if item.get("sort_order") is not None else 999,
            item.get("id") if item.get("id") is not None else 0,
        )
    )

    flow: list[dict[str, Any]] = [{
        "event_id": None,
        "minute": 0,
        "x": 50.0,
        "y": 50.0,
        "source": "inferred",
        "reason": "kickoff",
        "label": "Kickoff",
        "team": None,
        "player_id": None,
    }]

    def attacking_goal(is_home: bool | None) -> float:
        return 98.0 if is_home is not False else 2.0

    def attacking_zone(is_home: bool | None) -> float:
        return 74.0 if is_home is not False else 26.0

    for item in combined:
        item_type = str(item.get("type") or "").casefold()
        text = str(item.get("text") or item.get("addition") or item_type or "Event")
        searchable = f"{item_type} {text}".casefold()

        if "substitution" in searchable or "card" in searchable:
            continue

        useful = any(
            token in searchable
            for token in (
                "goal",
                "corner",
                "shot on target",
                "shot off target",
                "shot",
                "offside",
                "penalty",
                "kickoff",
                "kick off",
            )
        )
        if not useful and item.get("_source_kind") == "timeline":
            continue

        is_home = item.get("is_home")
        player_id = item.get("player_id")
        player = None
        if player_id is not None:
            try:
                player = players_by_id.get(int(player_id))
            except (TypeError, ValueError):
                player = None

        stored_path = item.get("ball_path") if isinstance(item.get("ball_path"), dict) else None
        stored_point = None
        if stored_path:
            end = stored_path.get("end")
            start = stored_path.get("start")
            stored_point = end if isinstance(end, dict) else start if isinstance(start, dict) else None

        if stored_point and stored_point.get("x") is not None and stored_point.get("y") is not None:
            x = float(stored_point["x"])
            y = float(stored_point["y"])
            source = "stored"
            reason = "provider_coordinate"
        elif "kickoff" in searchable or "kick off" in searchable:
            x, y = 50.0, 50.0
            source, reason = "inferred", "kickoff"
        elif "corner" in searchable:
            x = attacking_goal(is_home)
            previous_y = float(flow[-1].get("y") or 50.0)
            y = 2.0 if previous_y < 50.0 else 98.0
            source, reason = "inferred", "corner"
        elif "goal" in searchable:
            x, y = attacking_goal(is_home), 50.0
            source, reason = "inferred", "goal"
        elif "penalty" in searchable:
            x, y = ((88.0, 50.0) if is_home is not False else (12.0, 50.0))
            source, reason = "inferred", "penalty"
        elif "shot on target" in searchable:
            x = attacking_goal(is_home)
            y = 44.0 + (len(flow) % 4) * 4.0
            source, reason = "inferred", "shot_on_target"
        elif "shot off target" in searchable:
            x = attacking_goal(is_home)
            y = 8.0 if len(flow) % 2 == 0 else 92.0
            source, reason = "inferred", "shot_off_target"
        elif "shot" in searchable:
            x = attacking_zone(is_home)
            y = float(player.get("y") or 50.0) if player else 50.0
            source, reason = "inferred", "shot"
        elif "offside" in searchable:
            x = 82.0 if is_home is not False else 18.0
            y = float(player.get("y") or 50.0) if player else 50.0
            source, reason = "inferred", "offside"
        elif player is not None:
            x = float(player.get("x") or 50.0)
            y = float(player.get("y") or 50.0)
            source, reason = "inferred", "player_formation_area"
        else:
            continue

        flow.append({
            "event_id": item.get("id"),
            "minute": item.get("minute"),
            "extra_minute": item.get("extra_minute"),
            "x": round(max(0.0, min(100.0, x)), 3),
            "y": round(max(0.0, min(100.0, y)), 3),
            "source": source,
            "reason": reason,
            "label": text,
            "team": "home" if is_home is True else "away" if is_home is False else None,
            "player_id": player_id if reason == "goal" else None,
        })

        if reason == "goal":
            flow.append({
                "event_id": item.get("id"),
                "minute": item.get("minute"),
                "extra_minute": item.get("extra_minute"),
                "x": 50.0,
                "y": 50.0,
                "source": "inferred",
                "reason": "restart",
                "label": "Restart",
                "team": None,
                "player_id": None,
            })

    return flow


@app.get("/health")
@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/competitions")
def competitions() -> list[dict[str, Any]]:
    try:
        return _repository().list_competitions()
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/competitions/{competition_id}/seasons")
def seasons(competition_id: int) -> list[dict[str, Any]]:
    _positive(competition_id, "competition_id")
    try:
        return _repository().list_seasons(competition_id)
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/competitions/{competition_id}/seasons/{season_id}/matches")
def matches(competition_id: int, season_id: int) -> list[dict[str, Any]]:
    _positive(competition_id, "competition_id")
    _positive(season_id, "season_id")
    try:
        return _repository().list_matches(competition_id, season_id)
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/seasons/{season_id}/teams")
def season_teams(
    season_id: int,
    competition_id: int | None = Query(default=None, gt=0),
) -> list[dict[str, Any]]:
    _positive(season_id, "season_id")
    try:
        return _repository().list_teams(
            season_id=season_id,
            competition_id=competition_id,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/seasons/{season_id}/players")
def season_players(
    season_id: int,
    competition_id: int | None = Query(default=None, gt=0),
) -> list[dict[str, Any]]:
    _positive(season_id, "season_id")
    try:
        return _repository().list_players(
            season_id=season_id,
            competition_id=competition_id,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/search")
def global_search(
    q: str = Query(min_length=2, max_length=80),
    season_id: int | None = Query(default=None, gt=0),
    competition_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=12, ge=1, le=20),
) -> list[dict[str, Any]]:
    try:
        return _repository().search_entities(
            query=q,
            season_id=season_id,
            league_id=competition_id,
            limit=limit,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/games/{fixture_id}")
def game_view(fixture_id: int) -> dict[str, Any]:
    _positive(fixture_id, "fixture_id")
    try:
        game = _repository().get_game_view(fixture_id)
        from goodgame.commentary_replays import commentary_simulations

        normalized = _selectable_events(game)
        game["selectable_events"] = commentary_simulations(
            game, normalized, _selectable_events,
        )
        if game.get("video_reference"):
            # Keep the simulation's commentary-only filter independent of video
            # statistics. A fixture can have structured events without commentary.
            supplemental = [
                row for row in game["selectable_events"]
                if row.get("source_commentary_id") is not None
            ]
            game["video_player_stats"] = player_snapshots(normalized + supplemental)
        game["spatial_flow"] = _spatial_flow(game)
        return game
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/matches/{fixture_id}/visualization")
def match_visualization(fixture_id: int) -> dict[str, Any]:
    """Compatibility view for the current Figma frontend.

    This now derives from the same DATA_MODE-aware one-query game read model,
    rather than calling the legacy BigQuery provider directly.
    """

    _positive(fixture_id, "fixture_id")
    try:
        game = _repository().get_game_view(fixture_id)
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error

    home = game["home_team"]
    away = game["away_team"]
    fixture = game["fixture"]

    return {
        "match": {
            "id": fixture["id"],
            "home_team": {
                "id": home["id"],
                "name": home["name"],
                "short_code": home.get("short_code"),
                "logo": home.get("logo"),
                "color": "#32e58c",
                "kit_colors": ["#32e58c"],
            },
            "away_team": {
                "id": away["id"],
                "name": away["name"],
                "short_code": away.get("short_code"),
                "logo": away.get("logo"),
                "color": "#edf3f0",
                "kit_colors": ["#edf3f0"],
            },
            "home_score": home.get("goals"),
            "away_score": away.get("goals"),
            "status": str(fixture.get("result_info") or fixture.get("state_id") or "unknown"),
            "competition_name": fixture.get("competition_name"),
        },
        "players": _visual_players(game),
        "ball_coordinates": game.get("ball_coordinates") or [],
        "color_source": "fallback",
        "lineup_source": "bigquery_game_view",
    }


@app.get("/api/teams/{team_id}")
def team_view(
    team_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
) -> dict[str, Any]:
    _positive(team_id, "team_id")
    try:
        return _repository().get_team_view(
            team_id=team_id,
            season_id=season_id,
            league_id=competition_id,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/players/{player_id}")
def player_view(
    player_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
) -> dict[str, Any]:
    _positive(player_id, "player_id")
    try:
        return _repository().get_player_view(
            player_id=player_id,
            season_id=season_id,
            league_id=competition_id,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/players/{player_id}/similar")
def similar_players(
    player_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=6, ge=1, le=12),
) -> list[dict[str, Any]]:
    _positive(player_id, "player_id")
    try:
        return _repository().get_similar_players(
            player_id=player_id,
            season_id=season_id,
            league_id=competition_id,
            limit=limit,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


@app.get("/api/teams/{team_id}/similar")
def similar_teams(
    team_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=6, ge=1, le=12),
) -> list[dict[str, Any]]:
    _positive(team_id, "team_id")
    try:
        return _repository().get_similar_teams(
            team_id=team_id,
            season_id=season_id,
            league_id=competition_id,
            limit=limit,
        )
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error


# Backward-compatible aliases now use the same serving repository instead of
# bypassing DATA_MODE or issuing nested provider queries.
@app.get("/api/games/{fixture_id}/dashboard")
def game_dashboard_alias(fixture_id: int) -> dict[str, Any]:
    return game_view(fixture_id)


@app.get("/api/teams/{team_id}/dashboard")
def team_dashboard_alias(
    team_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
) -> dict[str, Any]:
    return team_view(team_id, season_id, competition_id)


@app.get("/api/players/{player_id}/dashboard")
def player_dashboard_alias(
    player_id: int,
    season_id: int = Query(gt=0),
    competition_id: int | None = Query(default=None, gt=0),
) -> dict[str, Any]:
    return player_view(player_id, season_id, competition_id)


@app.get("/api/games/{fixture_id}/players/{player_id}")
def game_player_alias(fixture_id: int, player_id: int) -> dict[str, Any]:
    _positive(fixture_id, "fixture_id")
    _positive(player_id, "player_id")
    try:
        game = _repository().get_game_view(fixture_id)
    except (LookupError, ValueError, GoogleAPIError, GoogleAuthError) as error:
        raise _service_error(error) from error

    player = next(
        (
            current
            for current in game.get("players", [])
            if current.get("player_id") == player_id
        ),
        None,
    )
    if player is None:
        raise HTTPException(status_code=404, detail="Player was not found in this fixture.")

    team = (
        game["home_team"]
        if player.get("team_location") == "home"
        else game["away_team"]
    )
    return {
        "fixture_id": fixture_id,
        "player": player,
        "team": team,
        "team_profile_url": team.get("profile_url"),
        "player_profile_url": player.get("profile_url"),
    }


@app.get("/api/matches/{match_id}/analysis")
def retired_analysis(match_id: int):
    _positive(match_id, "match_id")
    raise HTTPException(
        status_code=410,
        detail="Legacy analysis endpoint retired. Use /api/games/{fixture_id}.",
    )


_STATIC_DIR = Path(os.environ.get("GOODGAME_STATIC_DIR", "static")).resolve()
_STATIC_INDEX = _STATIC_DIR / "index.html"

if _STATIC_INDEX.is_file():
    assets_dir = _STATIC_DIR / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/", include_in_schema=False)
    def frontend_root():
        return FileResponse(_STATIC_INDEX)

    @app.get("/{full_path:path}", include_in_schema=False)
    def frontend_spa(full_path: str):
        candidate = (_STATIC_DIR / full_path).resolve()
        try:
            candidate.relative_to(_STATIC_DIR)
        except ValueError:
            raise HTTPException(status_code=404, detail="Not found.")

        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_STATIC_INDEX)
