"""Persistent library operations, server-side search, and bulk entry changes."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Any

from .models import (
    ENTRY_TEMPLATES,
    EntryValidationError,
    WorldTreeEntry,
    legacy_keywords_to_modern,
    prepared_entry_payload,
)
from .storage import AtomicLibraryStorage

#: Bumped to 3 in v1.4.0, which folds legacy whole-list regex entries onto the
#: single re:<pattern> convention on first load.
DATA_VERSION = 3
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 30
MAX_IMPORT_ENTRIES = 2_000

DEFAULT_SORT = "priority"
# Page presentation must not change runtime activation/injection ordering.
DEFAULT_PAGE_SORT = "template"
#: Ordering modes offered by the management Page. Sorting stays on the backend
#: so a large library never has to be shipped to the browser just to be
#: re-ordered there.
SORT_MODES: tuple[str, ...] = (
    "priority",
    "priority_desc",
    "template",
    "name",
    "folder",
    "updated",
    "enabled",
)
STATUS_FILTERS: tuple[str, ...] = ("all", "enabled", "disabled", "scheduled", "scoped")

#: Template ordering follows the declaration order of ENTRY_TEMPLATES: the
#: persona-defining character template first, then the general templates, then
#: the narrowly scoped ones.
_TEMPLATE_ORDER: dict[str, int] = {key: index for index, key in enumerate(ENTRY_TEMPLATES)}


def entry_sort_key(entry: WorldTreeEntry, mode: str = DEFAULT_SORT) -> tuple:
    """Build a stable, type-homogeneous sort key for one ordering mode."""

    name = entry.name.casefold()
    folder = entry.folder.casefold()
    if mode == "priority_desc":
        return (-entry.priority, folder, name, entry.id)
    if mode == "template":
        order = _TEMPLATE_ORDER.get(entry.template, len(_TEMPLATE_ORDER))
        return (order, entry.priority, name, entry.id)
    if mode == "name":
        return (name, entry.id)
    if mode == "folder":
        # Entries without a folder belong at the end rather than sorting first
        # because of their empty string.
        return (1 if not folder else 0, folder, entry.priority, name)
    if mode == "updated":
        return (-int(entry.updated_at or 0), name, entry.id)
    if mode == "enabled":
        return (0 if entry.enabled else 1, entry.priority, name, entry.id)
    return (entry.priority, folder, name, entry.id)


def normalised_sort(value: Any) -> str:
    """Accept only known ordering modes so a stray query string cannot fail."""

    mode = str(value or DEFAULT_SORT).strip().lower()
    if mode not in SORT_MODES:
        raise EntryValidationError(
            f"未知的排序方式：{value!s}。可选：{', '.join(SORT_MODES)}"
        )
    return mode


def template_pages(
    entries: list[WorldTreeEntry], page_size: int
) -> list[list[WorldTreeEntry]]:
    """Keep a template together unless that template alone exceeds the cap.

    Input is already in template order. page_size is a hard upper bound rather
    than a promise to fill every page: a small group moves intact to the next
    page instead of being split to fill the preceding one.
    """

    pages: list[list[WorldTreeEntry]] = [[]]
    for _, grouped in groupby(entries, key=lambda entry: entry.template):
        group = list(grouped)
        if pages[-1] and len(pages[-1]) + len(group) > page_size:
            pages.append([])
        for start in range(0, len(group), page_size):
            if start:
                pages.append([])
            pages[-1].extend(group[start : start + page_size])
    return pages


class RevisionConflict(RuntimeError):
    """Raised when a page attempts to save an out-of-date library view."""


@dataclass(frozen=True)
class ImportReport:
    added: int
    replaced: int
    renamed: int
    skipped: int
    invalid: int
    messages: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "added": self.added,
            "replaced": self.replaced,
            "renamed": self.renamed,
            "skipped": self.skipped,
            "invalid": self.invalid,
            "messages": self.messages,
        }


class WorldTreeLibrary:
    """The single source of truth for persisted worldbook entries.

    The object is synchronous on purpose. AstrBot invokes hooks and plugin Page
    handlers on one event loop, and the plugin wraps all mutations in an async
    lock. Keeping this layer synchronous makes each mutation atomic with
    respect to an individual event-loop turn and keeps it straightforward to
    unit test.
    """

    def __init__(self, config: Any, *, storage_path: Path | None = None) -> None:
        self._config = config
        self._storage: AtomicLibraryStorage | None = (
            AtomicLibraryStorage(storage_path) if storage_path is not None else None
        )
        self._entries: dict[str, WorldTreeEntry] = {}
        self._revision = 0
        self._loaded = False
        self.on_changed: list[Callable[[], None]] = []

    def bind_storage(self, storage_path: Path) -> None:
        """Attach an atomic file backend before ``load()`` runs."""

        self._storage = AtomicLibraryStorage(storage_path)

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def entries(self) -> list[WorldTreeEntry]:
        return self.list_entries()

    def load(self) -> dict[str, Any]:
        """Load persisted data defensively so one bad imported row cannot break boot."""

        migrated_to_file = False
        repaired = False
        skipped: list[str] = []
        raw_entries: Any
        stored_version: int
        loaded_revision: int

        if self._storage is not None and self._storage.exists():
            try:
                file_data = self._storage.load() or {}
                raw_entries = file_data.get("entries", [])
                stored_version = int(file_data.get("data_version", DATA_VERSION) or 0)
                loaded_revision = max(0, int(file_data.get("library_revision", 0) or 0))
            except (OSError, TypeError, ValueError) as exc:
                repaired = True
                skipped.append(f"独立存储文件读取失败，已回退到插件配置：{exc}")
                raw_entries = self._config.get("entry_storage", [])
                stored_version = int(self._config.get("data_version", 0) or 0)
                loaded_revision = self._read_revision()
        else:
            raw_entries = self._config.get("entry_storage", [])
            stored_version = int(self._config.get("data_version", 0) or 0)
            loaded_revision = self._read_revision()
            if self._storage is not None:
                migrated_to_file = True

        # Entries imported before v1.4.0 kept the upstream "every keyword is a
        # regex" mode. Fold them onto the single re:<pattern> convention exactly
        # once, so changing an entry's keyword mode later can never silently
        # turn a bare pattern into a literal string.
        modernise = stored_version < 3
        modernised = 0
        if not isinstance(raw_entries, list):
            raw_entries = []
            repaired = True
            skipped.append("entry_storage 不是列表，已按空列表处理")

        entries: dict[str, WorldTreeEntry] = {}
        names: set[str] = set()
        for index, raw in enumerate(raw_entries, start=1):
            if not isinstance(raw, dict):
                repaired = True
                skipped.append(f"第 {index} 项不是对象，已跳过")
                continue
            if modernise and str(raw.get("keyword_mode") or "").strip().lower() == "legacy_regex":
                converted = legacy_keywords_to_modern(raw.get("keywords"))
                if converted is not None:
                    raw = {**raw, "keywords": converted, "keyword_mode": "modern"}
                    repaired = True
                    modernised += 1
            try:
                entry = WorldTreeEntry.from_dict(raw)
            except EntryValidationError as exc:
                repaired = True
                skipped.append(f"第 {index} 项无效：{exc}")
                continue

            if entry.id in entries:
                entry = WorldTreeEntry.from_dict({**entry.to_dict(), "id": ""})
                repaired = True
                skipped.append(f"条目“{entry.name}”的重复 ID 已自动修复")
            if entry.name.casefold() in names:
                new_name = self._unique_name(entry.name, names)
                entry = WorldTreeEntry.from_dict({**entry.to_dict(), "name": new_name})
                repaired = True
                skipped.append(f"重复名称已重命名为“{new_name}”")
            entries[entry.id] = entry
            names.add(entry.name.casefold())
            if entry.to_dict() != raw:
                repaired = True

        if modernised:
            skipped.append(
                f"{modernised} 个旧世界书条目的关键词已改写为 re: 形式，匹配结果不变"
            )
        if migrated_to_file and entries:
            skipped.append(
                f"已将 {len(entries)} 个条目迁移至独立原子存储文件 library.json"
            )

        self._entries = entries
        self._revision = loaded_revision
        self._loaded = True
        if repaired or migrated_to_file or stored_version != DATA_VERSION:
            self._persist(increment=False, flush_legacy_config=migrated_to_file)
        return {
            "loaded": len(entries),
            "repaired": repaired,
            "messages": skipped,
            "revision": self._revision,
        }

    def list_entries(self, sort: str = DEFAULT_SORT) -> list[WorldTreeEntry]:
        """Return every entry in a deterministic order.

        The default mode is also the persisted order, so callers that write the
        library back to disk must not pass a different mode.
        """

        return sorted(self._entries.values(), key=lambda item: entry_sort_key(item, sort))

    def get(self, entry_id: str) -> WorldTreeEntry | None:
        return self._entries.get(entry_id)

    def get_by_name(self, name: str) -> WorldTreeEntry | None:
        key = name.strip().casefold()
        return next((entry for entry in self._entries.values() if entry.name.casefold() == key), None)

    def templates(self) -> list[dict[str, Any]]:
        return [
            {"key": item.key, "label": item.label, "defaults": dict(item.defaults)}
            for item in ENTRY_TEMPLATES.values()
        ]

    def paged_entries(
        self,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        query: str = "",
        status: str = "all",
        folder: str = "",
        tag: str = "",
        template: str = "",
        sort: str = DEFAULT_PAGE_SORT,
    ) -> dict[str, Any]:
        """Search, sort and paginate on the backend instead of expanding every entry."""

        page = max(1, int(page))
        page_size = min(MAX_PAGE_SIZE, max(1, int(page_size)))
        query = query.strip()
        if len(query) > 200:
            raise EntryValidationError("搜索关键词不能超过 200 个字符")
        if status not in STATUS_FILTERS:
            raise EntryValidationError(
                f"状态筛选只能是 {'、'.join(STATUS_FILTERS)}"
            )
        sort = normalised_sort(sort or DEFAULT_PAGE_SORT)
        wanted_template = template.strip().lower()
        if wanted_template and wanted_template not in ENTRY_TEMPLATES:
            raise EntryValidationError(f"未知的条目模板：{template}")

        wanted_folder = folder.strip().casefold()
        wanted_tag = tag.strip().casefold()
        words = [word.casefold() for word in query.split()]

        def matches(entry: WorldTreeEntry) -> bool:
            if status == "enabled" and not entry.enabled:
                return False
            if status == "disabled" and entry.enabled:
                return False
            if status == "scheduled" and not entry.has_cron:
                return False
            if status == "scoped" and not entry.scope:
                return False
            if wanted_template and entry.template != wanted_template:
                return False
            if wanted_folder and entry.folder.casefold() != wanted_folder:
                return False
            if wanted_tag and wanted_tag not in {item.casefold() for item in entry.tags}:
                return False
            if not words:
                return True
            haystack = "\n".join(
                [
                    entry.name,
                    entry.content,
                    entry.folder,
                    " ".join(entry.tags),
                    " ".join(entry.keywords),
                    " ".join(entry.scope),
                ]
            ).casefold()
            return all(word in haystack for word in words)

        matching = [entry for entry in self.list_entries(sort) if matches(entry)]
        total = len(matching)
        group_totals: dict[str, int] = {}
        if sort == "template":
            pages = template_pages(matching, page_size)
            total_pages = len(pages)
            page = min(page, total_pages)
            items = pages[page - 1]
            for entry in matching:
                key = f"tpl:{entry.template}"
                group_totals[key] = group_totals.get(key, 0) + 1
        else:
            total_pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, total_pages)
            start = (page - 1) * page_size
            items = matching[start : start + page_size]
        folders = sorted(
            {entry.folder for entry in self._entries.values() if entry.folder},
            key=str.casefold,
        )
        tags = sorted(
            {tag for entry in self._entries.values() for tag in entry.tags}, key=str.casefold
        )
        return {
            "revision": self._revision,
            "entries": [entry.summary() for entry in items],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
                "group_totals": group_totals,
                # Echo the effective ordering so the Page can re-sync its
                # <select> after a stray or omitted query parameter.
                "sort": sort,
            },
            "facets": {"folders": folders, "tags": tags},
            "stats": self.stats(),
            "templates": self.templates(),
        }

    def stats(self) -> dict[str, int]:
        entries = list(self._entries.values())
        return {
            "total": len(entries),
            "enabled": sum(1 for item in entries if item.enabled),
            "disabled": sum(1 for item in entries if not item.enabled),
            "folders": len({item.folder for item in entries if item.folder}),
            "tags": len({tag.casefold() for item in entries for tag in item.tags}),
            "scheduled": sum(1 for item in entries if item.has_cron),
            "scoped": sum(1 for item in entries if item.scope),
        }

    def create(self, payload: dict[str, Any], *, expected_revision: int | None = None) -> WorldTreeEntry:
        self._check_revision(expected_revision)
        data = prepared_entry_payload(payload)
        data["id"] = ""
        data["created_at"] = int(time.time())
        data["updated_at"] = data["created_at"]
        entry = WorldTreeEntry.from_dict(data)
        self._ensure_name_available(entry.name)
        self._entries[entry.id] = entry
        self._persist()
        return entry

    def update(
        self,
        entry_id: str,
        payload: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> WorldTreeEntry:
        self._check_revision(expected_revision)
        existing = self._require_entry(entry_id)
        allowed = {
            "name",
            "content",
            "enabled",
            "priority",
            "keywords",
            "keyword_mode",
            "scope",
            "cron",
            "duration",
            "times",
            "probability",
            "folder",
            "tags",
            "template",
            "model",
            "provider",
        }
        data = existing.to_dict()
        for key in allowed:
            if key in payload:
                data[key] = payload[key]
        data["id"] = existing.id
        data["created_at"] = existing.created_at
        data["updated_at"] = int(time.time())
        data = prepared_entry_payload(data)
        entry = WorldTreeEntry.from_dict(data)
        self._ensure_name_available(entry.name, excluding_id=entry_id)
        self._entries[entry_id] = entry
        self._persist()
        return entry

    def duplicate(
        self, entry_id: str, *, expected_revision: int | None = None
    ) -> WorldTreeEntry:
        """Copy an entry under a free name so variants do not need retyping."""

        self._check_revision(expected_revision)
        source = self._require_entry(entry_id)
        names = {item.name.casefold() for item in self._entries.values()}
        data = source.to_dict()
        data["id"] = ""
        # Names are capped at 80 characters, so the stem is trimmed before the
        # suffix is appended.
        data["name"] = self._unique_name(f"{source.name[:76]} 副本", names)
        now = int(time.time())
        data["created_at"] = now
        data["updated_at"] = now
        entry = WorldTreeEntry.from_dict(prepared_entry_payload(data))
        self._entries[entry.id] = entry
        self._persist()
        return entry

    def delete(self, entry_id: str, *, expected_revision: int | None = None) -> WorldTreeEntry:
        self._check_revision(expected_revision)
        entry = self._require_entry(entry_id)
        self._entries.pop(entry_id, None)
        self._persist()
        return entry

    def bulk(
        self,
        entry_ids: Iterable[str],
        *,
        action: str,
        value: Any = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        unique_ids = list(dict.fromkeys(str(item) for item in entry_ids))
        if not unique_ids:
            raise EntryValidationError("请至少选择一个条目")
        selected = [self._entries[item] for item in unique_ids if item in self._entries]
        missing = [item for item in unique_ids if item not in self._entries]
        if not selected:
            raise EntryValidationError("没有找到所选条目")

        changed: list[str] = []
        staged_updates: dict[str, WorldTreeEntry] = {}
        staged_deletes: list[str] = []
        now = int(time.time())
        if action == "set_enabled":
            enabled = value if isinstance(value, bool) else None
            if enabled is None:
                raise EntryValidationError("批量开关需要布尔值")
            for entry in selected:
                if entry.enabled != enabled:
                    staged_updates[entry.id] = WorldTreeEntry.from_dict(
                        {**entry.to_dict(), "enabled": enabled, "updated_at": now}
                    )
                    changed.append(entry.id)
        elif action == "set_folder":
            if not isinstance(value, str):
                raise EntryValidationError("文件夹必须是文本")
            for entry in selected:
                if entry.folder != value.strip():
                    staged_updates[entry.id] = WorldTreeEntry.from_dict(
                        {**entry.to_dict(), "folder": value, "updated_at": now}
                    )
                    changed.append(entry.id)
        elif action in {"add_tag", "remove_tag"}:
            if not isinstance(value, str) or not value.strip():
                raise EntryValidationError("标签不能为空")
            tag = value.strip()
            for entry in selected:
                tags = list(entry.tags)
                existing = {item.casefold() for item in tags}
                if action == "add_tag" and tag.casefold() not in existing:
                    tags.append(tag)
                elif action == "remove_tag":
                    tags = [item for item in tags if item.casefold() != tag.casefold()]
                    if tags == entry.tags:
                        continue
                else:
                    continue
                staged_updates[entry.id] = WorldTreeEntry.from_dict(
                    {**entry.to_dict(), "tags": tags, "updated_at": now}
                )
                changed.append(entry.id)
        elif action == "modernise_keywords":
            # Rewrites legacy whole-list regex entries into re:<pattern> form.
            # Entries already on the modern convention are left untouched.
            for entry in selected:
                if entry.keyword_mode != "legacy_regex":
                    continue
                converted = legacy_keywords_to_modern(entry.keywords)
                if converted is None:
                    continue
                staged_updates[entry.id] = WorldTreeEntry.from_dict(
                    {
                        **entry.to_dict(),
                        "keywords": converted,
                        "keyword_mode": "modern",
                        "updated_at": now,
                    }
                )
                changed.append(entry.id)
        elif action == "delete":
            for entry in selected:
                staged_deletes.append(entry.id)
                changed.append(entry.id)
        else:
            raise EntryValidationError("不支持的批量操作")

        if changed:
            for entry_id, updated in staged_updates.items():
                self._entries[entry_id] = updated
            for entry_id in staged_deletes:
                self._entries.pop(entry_id, None)
            self._persist()
        return {"changed": changed, "missing": missing, "revision": self._revision}

    def import_entries(
        self,
        raw_entries: Iterable[dict[str, Any]],
        *,
        strategy: str = "skip",
        expected_revision: int | None = None,
    ) -> ImportReport:
        """Import a batch with explicit conflict handling and one atomic save."""

        self._check_revision(expected_revision)
        if strategy not in {"skip", "replace", "rename"}:
            raise EntryValidationError("导入冲突策略只能是 skip、replace 或 rename")
        raw_list = list(raw_entries)
        if len(raw_list) > MAX_IMPORT_ENTRIES:
            raise EntryValidationError(f"单次最多导入 {MAX_IMPORT_ENTRIES} 个条目")

        added = replaced = renamed = skipped = invalid = 0
        modernised = 0
        messages: list[str] = []
        changed = False
        staged: dict[str, WorldTreeEntry] = dict(self._entries)
        name_to_id: dict[str, str] = {
            item.name.casefold(): item.id for item in staged.values()
        }
        existing_ids = set(self._entries)
        for index, raw in enumerate(raw_list, start=1):
            try:
                if not isinstance(raw, dict):
                    raise EntryValidationError("不是对象")
                if raw.get("__modernised_keywords"):
                    modernised += 1
                data = prepared_entry_payload(raw)
                data["id"] = ""
                data.setdefault("created_at", int(time.time()))
                data["updated_at"] = int(time.time())
                entry = WorldTreeEntry.from_dict(data)
            except EntryValidationError as exc:
                invalid += 1
                messages.append(f"第 {index} 项未导入：{exc}")
                continue

            folded = entry.name.casefold()
            existing_id = name_to_id.get(folded)
            existing = staged.get(existing_id) if existing_id is not None else None
            if existing is not None:
                in_library = existing.id in existing_ids
                if strategy == "skip":
                    skipped += 1
                    label = "同名条目" if in_library else "同批次重名条目"
                    messages.append(f"已跳过{label}“{entry.name}”")
                    continue
                if strategy == "replace" and in_library:
                    entry = WorldTreeEntry.from_dict(
                        {
                            **entry.to_dict(),
                            "id": existing.id,
                            "created_at": existing.created_at,
                            "updated_at": int(time.time()),
                        }
                    )
                    staged[entry.id] = entry
                    replaced += 1
                    changed = True
                    continue
                new_name = self._unique_name(entry.name, set(name_to_id))
                entry = WorldTreeEntry.from_dict({**entry.to_dict(), "name": new_name})
                renamed += 1

            staged[entry.id] = entry
            name_to_id[entry.name.casefold()] = entry.id
            added += 1
            changed = True

        if changed:
            self._entries = staged
            self._persist()
        if modernised:
            # Lead with this note: the per-entry messages below are truncated.
            messages.insert(
                0,
                f"{modernised} 个上游条目的关键词已改写为 re: 形式，匹配结果不变",
            )
        return ImportReport(added, replaced, renamed, skipped, invalid, messages[:30])

    def mark_cron_fired(self, entry_id: str) -> bool:
        entry = self._entries.get(entry_id)
        if entry is None or not entry.enabled:
            return False
        entry.mark_cron_fired()
        return True

    def activation_candidates(
        self,
        ctx,
        text: str,
        *,
        consumed_cron: Mapping[str, float] | None = None,
    ) -> list[WorldTreeEntry]:
        consumed = consumed_cron or {}
        return [
            entry
            for entry in self.list_entries()
            if entry.try_activate(ctx, text, consumed_cron_at=consumed.get(entry.id))
        ]

    def _read_revision(self) -> int:
        try:
            value = int(self._config.get("library_revision", 0) or 0)
        except (TypeError, ValueError):
            return 0
        return max(0, value)

    def _persist(
        self, *, increment: bool = True, flush_legacy_config: bool = False
    ) -> None:
        if increment:
            self._revision += 1
        serialised_entries = [entry.to_dict() for entry in self.list_entries()]
        if self._storage is not None:
            self._storage.save(
                {
                    "format": "worldtree-lore-store/v1",
                    "data_version": DATA_VERSION,
                    "library_revision": self._revision,
                    "entries": serialised_entries,
                }
            )
            if flush_legacy_config and self._config.get("entry_storage"):
                self._config["entry_storage"] = []
                self._config["library_revision"] = self._revision
                self._config["data_version"] = DATA_VERSION
                self._config.save_config()
        else:
            self._config["entry_storage"] = serialised_entries
            self._config["library_revision"] = self._revision
            self._config["data_version"] = DATA_VERSION
            self._config.save_config()
        self._emit_changed()

    def _emit_changed(self) -> None:
        for callback in tuple(self.on_changed):
            callback()

    def _check_revision(self, expected_revision: int | None) -> None:
        if expected_revision is not None and expected_revision != self._revision:
            raise RevisionConflict(
                "条目库已被其他操作更新。请刷新列表后再保存，避免覆盖新修改。"
            )

    def _require_entry(self, entry_id: str) -> WorldTreeEntry:
        entry = self._entries.get(entry_id)
        if entry is None:
            raise EntryValidationError("找不到该条目")
        return entry

    def _ensure_name_available(self, name: str, *, excluding_id: str | None = None) -> None:
        existing = self.get_by_name(name)
        if existing is not None and existing.id != excluding_id:
            raise EntryValidationError(f"已存在同名条目“{name}”")

    @staticmethod
    def _unique_name(base: str, names: set[str]) -> str:
        stem = base.strip() or "未命名条目"
        number = 2
        candidate = stem
        while candidate.casefold() in names:
            suffix = f" ({number})"
            candidate = stem[: max(1, 80 - len(suffix))] + suffix
            number += 1
        return candidate
