"""Sparse, per-player snapshots for a seekable highlights companion."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

_ATTEMPTS = {"goal", "shot", "shot_on_target", "shot_off_target", "woodwork", "blocked_shot"}
_EXCLUDE = re.compile(
    r"\b(own[ _-]?goal|disallowed|cancelled|canceled|overturned|ruled out)\b",
    re.IGNORECASE,
)


def _clock(event: dict) -> tuple[int, int] | None:
    minute = event.get("minute")
    extra = event.get("extra_minute") or 0
    if type(minute) is not int or not 1 <= minute <= 90:
        return None
    if type(extra) is not int or not 0 <= extra <= 30 or (extra and minute not in (45, 90)):
        return None
    # A 63' action could happen anywhere in 62:00–62:59. Publish it only
    # when that minute closes. A half keeps 45+2 distinct from 47'.
    return (1 if minute <= 45 else 2, (minute + extra) * 60)


def _xg(event: dict) -> float | None:
    try:
        value = float((event.get("detail") or {}).get("xg"))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and 0 <= value <= 1 else None


def player_snapshots(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count supported actions once, independently of video cuts and playback order."""
    actions = []
    for event in events:
        clock = _clock(event)
        kind = event.get("semantic_type") or (event.get("spatial") or {}).get("kind")
        player = event.get("player_id")
        if (not clock or kind not in _ATTEMPTS or type(player) is not int or player <= 0
                or event.get("source_kind") == "video"):
            continue
        if kind == "goal" and re.search(r"goal[ _-]?kick|goalkeeper", str(
            event.get("original_type") or event.get("type")
        ), re.IGNORECASE):
            continue
        if any(_EXCLUDE.search(str(event.get(k) or "")) for k in (
            "original_type", "type", "text", "commentary_text",
        )):
            continue
        actions.append((clock, player, kind, event))

    # Prefer fixture events over corresponding timeline rows without collapsing
    # distinct attempts by the same player within a minute.
    primary = {(clock, player, kind) for clock, player, kind, event in actions
               if event.get("source_kind") == "event" and event.get("commentary_id") is None}
    seen = set()
    totals = defaultdict(lambda: {
        "shots": 0, "on_target": 0, "goals": 0, "assists": 0, "xg": 0.0,
        "saves": 0, "blocks": 0,
    })
    snapshots = {}
    for (half, seconds), player, kind, event in sorted(actions, key=lambda a: a[0]):
        source = event.get("source_kind")
        comment = event.get("commentary_id")
        if (source == "timeline" and comment is None
                and ((half, seconds), player, kind) in primary):
            continue
        key = ("comment", comment) if comment is not None else (source, event.get("id"))
        if key[1] is not None:
            if key in seen:
                continue
            seen.add(key)

        stats = totals[player]
        stats["shots"] += 1
        stats["goals"] += int(kind == "goal")
        if kind == "shot":
            stats["on_target"] = None
        elif stats["on_target"] is not None:
            stats["on_target"] += int(kind in {"goal", "shot_on_target"})
        xg = _xg(event)
        stats["xg"] = (round(stats["xg"] + xg, 5)
                       if stats["xg"] is not None and xg is not None else None)
        changed = [player]
        assist = event.get("related_player_id")
        if kind == "goal" and type(assist) is int and assist > 0 and assist != player:
            totals[assist]["assists"] += 1
            changed.append(assist)
        spatial = event.get("spatial") or {}
        defender = spatial.get("outcome_actor_id")
        result = spatial.get("outcome_kind")
        if (kind != "goal" and result in ("save", "block")
                and type(defender) is int and defender > 0 and defender != player):
            totals[defender]["saves" if result == "save" else "blocks"] += 1
            changed.append(defender)
        for actor in changed:
            snapshots[half, seconds, actor] = {
                "half": half, "match_seconds": seconds, "player_id": actor, **totals[actor],
            }
    return list(snapshots.values())
