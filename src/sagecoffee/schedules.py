"""Read and edit complete appliance wake schedule lists."""

import re
from typing import Any

Schedule = list[dict[str, Any]]


def _cron_key(cron: str) -> tuple[str, ...]:
    """Match simple Sage weekday schedules and leave other syntax literal."""
    if not isinstance(cron, str) or len(fields := cron.split()) != 5:
        raise ValueError("Expected a five-field wake schedule cron")
    minute, hour, day, month, weekdays = fields
    if day != "*" or month != "*" or not re.fullmatch(r"[0-9]{1,2} [0-9]{1,2}", f"{minute} {hour}"):
        return tuple(fields)
    days: set[int] = set()
    for part in ("1-7" if weekdays == "*" else weekdays).split(","):
        match = re.fullmatch(r"0?([1-7])(?:-0?([1-7]))?", part)
        if not match:
            return tuple(fields)
        start, end = int(match[1]), int(match[2] or match[1])
        if start > end:
            return tuple(fields)
        days.update(range(start, end + 1))
    return str(int(minute)), str(int(hour)), "*", "*", ",".join(map(str, sorted(days)))


def validate_schedule(value: Any) -> Schedule:
    """Reject the entire list if any entry would be lost or misinterpreted."""
    if not isinstance(value, list):
        raise ValueError("No complete wake schedule list available")
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get("on"), bool):
            raise ValueError("Invalid wake schedule entry")
        _cron_key(entry.get("cron", ""))
    return value


def edit_schedule(existing: Schedule, cron: str | None, enabled: bool, *, append: bool) -> Schedule:
    """Copy every field, toggling matches or appending one new entry if requested."""
    target = _cron_key(cron) if cron is not None else None
    updated = [dict(entry) for entry in validate_schedule(existing)]
    matched = False
    for entry in updated:
        if target is None or _cron_key(entry["cron"]) == target:
            entry["on"] = enabled
            matched = True
    if append and not matched:
        updated.append({"cron": cron, "on": enabled})
    return updated


def remove_one(existing: Schedule, cron: str) -> Schedule:
    """Only an unambiguous, complete schedule is safe to rewrite."""
    target = _cron_key(cron)
    if not (
        target[2:4] == ("*", "*")
        and re.fullmatch("[1-7](,[1-7])*", target[4])
        and target[0].isdecimal()
        and target[1].isdecimal()
        and int(target[0]) < 60
        and int(target[1]) < 24
    ):
        raise ValueError("Invalid schedule target")
    kept = [dict(item) for item in validate_schedule(existing) if _cron_key(item["cron"]) != target]
    if len(existing) - len(kept) != 1:
        raise ValueError("Select exactly one existing time and day combination")
    if not kept:
        raise ValueError("Disable the last schedule or remove it in the vendor app")
    return kept
