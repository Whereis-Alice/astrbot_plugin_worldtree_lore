"""APScheduler integration for standard five-field cron lore entries."""

from __future__ import annotations

from typing import TYPE_CHECKING

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

if TYPE_CHECKING:
    from .library import WorldTreeLibrary
    from .models import WorldTreeEntry

_WEEKDAY_NAMES = {"sun", "mon", "tue", "wed", "thu", "fri", "sat"}


def _normalise_weekday_field(field: str) -> str:
    """Translate crontab numeric weekdays (0/7=Sunday) for APScheduler.

    APScheduler numbers Monday=0..Sunday=6 and rejects numeric ranges where
    ``start > end`` (such as ``6-4`` produced by naively converting ``0-5``).
    Wrapping numeric ranges are therefore split or expanded into valid
    ascending expressions while preserving standard crontab semantics.
    """

    def to_apscheduler_num(token: str) -> int:
        value = int(token)
        if not 0 <= value <= 7:
            raise ValueError(f"invalid weekday: {token}")
        return 6 if value in {0, 7} else value - 1

    def parse_step(step_parts: list[str]) -> int | None:
        if not step_parts:
            return None
        raw_step = step_parts[0].strip()
        if not raw_step.isdigit() or int(raw_step) <= 0:
            raise ValueError(f"invalid weekday step: {raw_step}")
        return int(raw_step)

    def one(token: str) -> str:
        token = token.strip().casefold()
        if token in _WEEKDAY_NAMES or token == "*":
            return token
        if token.isdigit():
            return str(to_apscheduler_num(token))
        raise ValueError(f"invalid weekday: {token}")

    def part(source: str) -> str:
        base, *step_parts = source.split("/", 1)
        step = parse_step(step_parts)
        step_suffix = f"/{step}" if step is not None else ""
        base = base.strip()
        if "-" in base:
            start_raw, end_raw = (item.strip() for item in base.split("-", 1))
            if start_raw.isdigit() and end_raw.isdigit():
                start_num = to_apscheduler_num(start_raw)
                end_num = to_apscheduler_num(end_raw)
                if start_num <= end_num:
                    return f"{start_num}-{end_num}{step_suffix}"
                # Wrap across Sunday (6) -> Monday (0) .. end_num.
                sequence = [6, *range(0, end_num + 1)] if start_num == 6 else [
                    *range(start_num, 7),
                    *range(0, end_num + 1),
                ]
                if step is not None:
                    picked = sequence[::step]
                    return ",".join(str(day) for day in picked)
                if start_num == 6:
                    tail = "0" if end_num == 0 else f"0-{end_num}"
                    return f"6,{tail}"
                head = "6" if start_num == 6 else f"{start_num}-6"
                tail = "0" if end_num == 0 else f"0-{end_num}"
                return f"{head},{tail}"
            return f"{one(start_raw)}-{one(end_raw)}{step_suffix}"
        return f"{one(base)}{step_suffix}"

    return ",".join(part(item) for item in field.split(","))


def build_trigger(expression: str) -> CronTrigger:
    """Build a trigger using documented standard crontab weekday semantics."""

    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须是标准的 5 段格式：分 时 日 月 周")
    minute, hour, day, month, weekday = parts
    return CronTrigger(
        minute=minute,
        hour=hour,
        day=day,
        month=month,
        day_of_week=_normalise_weekday_field(weekday),
    )


def validate_cron_expression(expression: str) -> None:
    """Validate a five-field cron expression eagerly before saving."""

    build_trigger(expression)


class WorldTreeCronScheduler:
    """Reloadable scheduler which only signals entries; it never injects itself."""

    def __init__(self, library: WorldTreeLibrary, log) -> None:
        self._library = library
        self._log = log
        self._scheduler = AsyncIOScheduler()
        self._started = False
        self.invalid_entries: dict[str, str] = {}
        self._library.on_changed.append(self.reload)

    def start(self) -> None:
        if self._started:
            return
        self._register_all()
        self._scheduler.start()
        self._started = True
        self._log.info("[worldtree] cron scheduler started")

    def shutdown(self) -> None:
        if not self._started:
            return
        self._scheduler.shutdown(wait=False)
        self._started = False
        self._log.info("[worldtree] cron scheduler stopped")

    def reload(self) -> None:
        if not self._started:
            return
        self._scheduler.remove_all_jobs()
        self._register_all()

    def _register_all(self) -> None:
        self.invalid_entries.clear()
        for entry in self._library.entries:
            if entry.enabled and entry.has_cron:
                self._register(entry)

    def _register(self, entry: WorldTreeEntry) -> None:
        try:
            trigger = build_trigger(entry.cron)
        except (TypeError, ValueError) as exc:
            self.invalid_entries[entry.id] = str(exc)
            self._log.warning(
                "[worldtree] invalid cron for %s: %s (%s)", entry.name, entry.cron, exc
            )
            return
        self._scheduler.add_job(
            self._on_trigger,
            trigger=trigger,
            args=[entry.id],
            id=f"worldtree:{entry.id}",
            replace_existing=True,
            misfire_grace_time=60,
            coalesce=True,
        )

    def _on_trigger(self, entry_id: str) -> None:
        if self._library.mark_cron_fired(entry_id):
            self._log.debug("[worldtree] cron signal opened for entry %s", entry_id)
