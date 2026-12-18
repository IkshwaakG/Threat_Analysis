"""Bind reviewed pitch coordinates to the fixture's own lineup without another query."""
from __future__ import annotations

import math

_POSITIONS = {24: "GK", 25: "Defender", 26: "Midfielder", 27: "Attacker"}


def _bounded(value, lo, hi):
    return type(value) in (int, float) and lo <= value <= hi and math.isfinite(value)


def _bind(raw, segment, roster, teams):
    if not isinstance(raw, dict):
        return None
    ids, frames = raw.get("player_ids"), raw.get("frames")
    start = segment.get("match_start_seconds")
    if not (isinstance(ids, list) and 2 <= len(ids) <= 22
            and all(isinstance(key, str) and key in roster for key in ids)
            and len(set(ids)) == len(ids) and _bounded(start, 0, 7200)
            and isinstance(frames, list) and 2 <= len(frames) <= 40000):
        return None
    previous = -1
    for i, row in enumerate(frames):
        if not (isinstance(row, list) and len(row) == 4 + len(ids) * 2
                and _bounded(row[0], 0, 7200) and (row[0] == 0 if not i else .001 <= row[0] - previous <= 1)
                and _bounded(row[3], 0, 60)
                and _bounded(row[1], -8, 113) and _bounded(row[2], -8, 76)
                and all(_bounded(x, -8, 76 if j % 2 else 113) for j, x in enumerate(row[4:]))):
            return None
        previous = row[0]
    begin, end = segment.get("video_start_seconds"), segment.get("video_end_seconds")
    if not (_bounded(begin, 0, 86400) and _bounded(end, begin, 86400) and previous <= end-begin+1e-7):
        return None
    people = []
    for key in ids:
        source = roster[key]
        side = source.get("team_location")
        if side not in ("home", "away"):
            return None
        number, height = source.get("jersey_number"), source.get("height")
        player = {
            "id": key, "name": str(source.get("name") or f"Player {key}")[:50],
            "team": int(side == "away"),
            "number": number if type(number) is int and 0 <= number <= 99 else 0,
            "position": _POSITIONS.get(source.get("position_id"), "Player"),
        }
        if _bounded(height, 120, 230):
            player["heightCm"] = height
        people.append(player)
    if any(sum(p["team"] == side for p in people) > 11 for side in (0, 1)):
        return None
    score, events = raw.get("score"), raw.get("events")
    if not (isinstance(score, list) and len(score) == 2 and
            all(type(n) is int and 0 <= n <= 99 for n in score)
            and isinstance(events, list) and len(events) <= 3000):
        return None
    last = 0
    for event in events:
        if not (isinstance(event, dict) and event.get("player") in ids
                and ("to" not in event or event["to"] in ids)
                and _bounded(event.get("t"), last, previous)):
            return None
        last = event["t"]
    # Each normal-speed clock interval is one independent play. An edit can
    # repeat the same moment, so never append it to the previous play.
    return {
        "title": f"{teams[0]} vs {teams[1]}"[:50], "teams": teams, "players": people,
        "score": score, "start": start, "frames": frames, "events": events,
        "attacks": [{"from": 0, "until": previous}] if events else [],
    }


def bind_replays(game: dict) -> None:
    """Replace each raw payload in place. Keep the clock usable if the roster has changed."""
    segments = (game.get("video_reference") or {}).get("clock_segments")
    if not isinstance(segments, list):
        return
    roster = {str(p["player_id"]): p for p in game.get("players", []) if p.get("player_id")}
    teams = [str((game.get(key) or {}).get("name") or label)[:30]
             for key, label in [("home_team", "Home"), ("away_team", "Away")]]
    # Demo snapshots and cached repositories may share nested dictionaries.
    segments = [dict(s) for s in segments if isinstance(s, dict)]
    game["video_reference"] = {**game["video_reference"], "clock_segments": segments}
    for segment in segments:
        if "replay" in segment:
            clip = _bind(segment.pop("replay"), segment, roster, teams)
            if clip:
                fixture = game.get("fixture") or {}
                for key, field in (("league", "competition_name"), ("season", "season_name"), ("country", "country")):
                    value = fixture.get(field)
                    if isinstance(value, str) and value.strip():
                        clip[key] = value.strip()[:80]
                segment["replay"] = clip
