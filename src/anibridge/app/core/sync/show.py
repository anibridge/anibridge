"""Sync client for episodic shows using provider abstractions."""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime

import msgspec
from anibridge.library import HistoryEntry, LibraryEpisode, LibrarySeason, LibraryShow
from anibridge.list import ListEntry, ListMediaType, ListStatus
from anibridge.utils.cache import lru_cache
from anibridge.utils.mappings import (
    AnibridgeDescriptorMapping,
    AnibridgeMapping,
    descriptor_key,
)
from anibridge.utils.types import MappingDescriptor

from anibridge.app.config.settings import ShowProgressMode
from anibridge.app.core.sync.base import BaseSyncClient
from anibridge.app.core.sync.episode_index import EpisodeIndexMap
from anibridge.app.core.sync.stats import ItemIdentifier
from anibridge.app.core.sync.targeting import (
    ResolvedListTarget,
    SyncTarget,
    find_best_search_result,
    resolve_list_targets_batch,
)

__all__ = ["ShowSyncClient"]


class _SeasonGroup(msgspec.Struct):
    child_item: LibrarySeason
    first_index: int
    episodes: list[LibraryEpisode]
    entry: ListEntry
    media_key: str
    mappings: dict[
        tuple[str, str, tuple[tuple[str, str], ...]],
        AnibridgeDescriptorMapping,
    ]


class _SeasonPayload(msgspec.Struct, frozen=True):
    season: LibrarySeason
    episodes: tuple[LibraryEpisode, ...]
    descriptors: tuple[MappingDescriptor, ...]


class _ResolvedSeasonTargets(msgspec.Struct):
    payload: _SeasonPayload
    targets: dict[str, ResolvedListTarget]


class ShowSyncClient(BaseSyncClient[LibraryShow, LibrarySeason, LibraryEpisode]):
    """Synchronize show items between a library provider and a list provider."""

    @property
    def _uses_episode_numbers(self) -> bool:
        return self.show_progress_mode is ShowProgressMode.BY_NUMBER

    async def clear_cache(self) -> None:
        """Clear all sync client caches."""
        await super().clear_cache()
        self.search_media.cache_clear()
        self._calculate_progress.cache_clear()
        self._wanted_season_payloads.cache_clear()
        self._resolve_season_targets.cache_clear()
        self.__get_wanted_episodes.cache_clear()
        self.__get_wanted_seasons.cache_clear()
        self._filter_history_by_episodes.cache_clear()

    async def resolve_mapping_targets(
        self, item: LibraryShow
    ) -> Sequence[tuple[LibrarySeason, Sequence[LibraryEpisode], SyncTarget]]:
        """Resolve deterministic mapping targets for a show."""
        groups: dict[str, _SeasonGroup] = {}

        resolved_seasons = await self._resolve_season_targets(item)
        for season_index, resolved in resolved_seasons.items():
            viable_targets = self._resolve_active_targets(item, resolved)
            self._untrack_skipped_episodes(
                season_episodes=resolved.payload.episodes,
                viable_targets=viable_targets,
                resolved_targets=resolved.targets,
            )

            for target, filtered in viable_targets:
                entry = await self._cache.get_entry(target.list_media_key)
                if entry is None:
                    continue
                media_key = entry.media().key
                if (group := groups.get(media_key)) is None:
                    groups[media_key] = _SeasonGroup(
                        child_item=resolved.payload.season,
                        first_index=season_index,
                        episodes=filtered,
                        entry=entry,
                        media_key=media_key,
                        mappings={
                            self._mapping_signature(mapping_rule): mapping_rule
                            for mapping_rule in target.mappings
                        },
                    )
                    continue

                if season_index < group.first_index:
                    group.child_item, group.first_index = (
                        resolved.payload.season,
                        season_index,
                    )
                group.episodes.extend(filtered)
                group.entry = entry
                for mapping_rule in target.mappings:
                    group.mappings.setdefault(
                        self._mapping_signature(mapping_rule),
                        mapping_rule,
                    )

        return self._grouped_targets(groups)

    async def resolve_search_targets(
        self, item: LibraryShow
    ) -> Sequence[tuple[LibrarySeason, Sequence[LibraryEpisode], SyncTarget]]:
        """Resolve explicit search fallback targets for a show."""
        groups: dict[str, _SeasonGroup] = {}
        resolved_by_season = (
            await self._resolve_season_targets(item)
            if self._uses_episode_numbers
            else {}
        )
        for payload in self._wanted_season_payloads(item):
            season = payload.season
            entry = await self.search_media(item, season)
            if entry is None:
                continue

            media_key = entry.media().key
            resolved = resolved_by_season.get(season.index)
            target = resolved.targets.get(media_key) if resolved is not None else None
            filtered = (
                self._episodes_for_target(item, payload, target)
                if target is not None
                else list(payload.episodes)
            )
            if not filtered:
                continue

            self._cache.cache_entry(entry)
            if (group := groups.get(media_key)) is None:
                group = groups[media_key] = _SeasonGroup(
                    child_item=season,
                    first_index=season.index,
                    episodes=[],
                    entry=entry,
                    media_key=media_key,
                    mappings={},
                )

            if season.index < group.first_index:
                group.child_item, group.first_index = season, season.index
            group.episodes.extend(filtered)
            if target is not None:
                for mapping in target.mappings:
                    group.mappings.setdefault(self._mapping_signature(mapping), mapping)

        return self._grouped_targets(groups)

    @staticmethod
    def _grouped_targets(
        groups: Mapping[str, _SeasonGroup],
    ) -> tuple[tuple[LibrarySeason, Sequence[LibraryEpisode], SyncTarget], ...]:
        return tuple(
            (
                group.child_item,
                tuple(
                    sorted(group.episodes, key=lambda ep: (ep.season_index, ep.index))
                ),
                SyncTarget(
                    list_media_key=group.media_key,
                    entry=group.entry,
                    mappings=tuple(group.mappings.values()),
                ),
            )
            for group in sorted(groups.values(), key=lambda g: g.first_index)
        )

    @lru_cache(maxsize=64)
    async def search_media(
        self, item: LibraryShow, child_item: LibrarySeason
    ) -> ListEntry | None:
        """Return the best search fallback target for a season."""
        if child_item.index == 0:
            return None

        episode_count = len(tuple(child_item.episodes()))
        results = await self.list_provider.search(item.title)
        tv_results: list[ListEntry] = []
        filtered: list[ListEntry] = []
        for entry in results:
            media = entry.media()
            if media.media_type != ListMediaType.TV:
                continue
            tv_results.append(entry)
            if media.total_units is None or media.total_units == episode_count:
                filtered.append(entry)

        return find_best_search_result(
            item.title,
            filtered or tv_results,
            self.search_fallback_threshold,
        )

    @staticmethod
    def _mapping_signature(
        mapping: AnibridgeDescriptorMapping,
    ) -> tuple[str, str, tuple[tuple[str, str], ...]]:
        """Return a stable key for deduplicating descriptor mappings."""
        return (
            descriptor_key(mapping.source),
            descriptor_key(mapping.target),
            tuple(
                (mapping_entry.source_key, mapping_entry.target_value)
                for mapping_entry in mapping.mappings
            ),
        )

    def _filter_episodes_by_ranges(
        self,
        episodes: Sequence[LibraryEpisode],
        mappings: Sequence[AnibridgeDescriptorMapping],
    ) -> list[LibraryEpisode]:
        """Filter episodes using source mapping ranges."""
        if not mappings:
            return list(episodes)

        all_source_ranges = [
            mapping_entry.source_range
            for descriptor_mapping in mappings
            for mapping_entry in descriptor_mapping.mappings
        ]
        if not all_source_ranges:
            return []
        return [
            episode
            for episode in episodes
            if any(
                source_range.contains(episode.index)
                for source_range in all_source_ranges
            )
        ]

    async def _get_all_trackable_items(
        self, item: LibraryShow
    ) -> Sequence[ItemIdentifier]:
        episodes = self.__get_wanted_episodes(item)
        if not episodes:
            return []
        return ItemIdentifier.from_items(episodes)

    async def _collect_prefetch_keys(self, item: LibraryShow) -> Sequence[str]:
        collected = {
            key
            for resolved in (await self._resolve_season_targets(item)).values()
            for key in resolved.targets
        }
        return tuple(sorted(collected))

    @lru_cache(maxsize=32)
    def _wanted_season_payloads(self, item: LibraryShow) -> tuple[_SeasonPayload, ...]:
        """Return eligible seasons with episodes and descriptor sets."""
        seasons = self.__get_wanted_seasons(item)
        if not seasons:
            return ()

        episodes_by_season: dict[int, list[LibraryEpisode]] = defaultdict(list)
        for episode in self.__get_wanted_episodes(item):
            if episode.season_index in seasons:
                episodes_by_season[episode.season_index].append(episode)

        show_descriptors = item.mapping_descriptors()
        return tuple(
            _SeasonPayload(
                season=season,
                episodes=tuple(episodes_by_season[season.index]),
                descriptors=tuple(
                    dict.fromkeys((*season.mapping_descriptors(), *show_descriptors))
                ),
            )
            for season in sorted(seasons.values(), key=lambda season: season.index)
            if episodes_by_season.get(season.index)
        )

    @lru_cache(maxsize=32)
    async def _resolve_season_targets(
        self, item: LibraryShow
    ) -> dict[int, _ResolvedSeasonTargets]:
        """Resolve mapping targets for each eligible season once per cache cycle."""
        season_payloads = self._wanted_season_payloads(item)
        if not season_payloads:
            return {}

        resolved_batches = await resolve_list_targets_batch(
            animap_client=self.animap_client,
            list_provider=self.list_provider,
            descriptor_sets=[payload.descriptors for payload in season_payloads],
            include_exclusions=self._uses_episode_numbers,
        )
        return {
            payload.season.index: _ResolvedSeasonTargets(
                payload=payload,
                targets={target.list_media_key: target for target in targets},
            )
            for payload, targets in zip(season_payloads, resolved_batches, strict=False)
        }

    def _resolve_active_targets(
        self,
        item: LibraryShow,
        resolved: _ResolvedSeasonTargets,
    ) -> list[tuple[ResolvedListTarget, list[LibraryEpisode]]]:
        """Return resolved targets whose mapped episodes should be considered."""
        active_targets = []
        for target in resolved.targets.values():
            filtered = self._episodes_for_target(item, resolved.payload, target)
            if filtered:
                active_targets.append((target, filtered))
        return active_targets

    def _untrack_skipped_episodes(
        self,
        *,
        season_episodes: Sequence[LibraryEpisode],
        viable_targets: Sequence[tuple[ResolvedListTarget, list[LibraryEpisode]]],
        resolved_targets: Mapping[str, ResolvedListTarget],
    ) -> None:
        """Remove mapped episodes from stats when they were excluded from sync."""
        if not resolved_targets:
            return

        included_keys = {
            episode.key for _target, episodes in viable_targets for episode in episodes
        }
        skipped = [
            episode for episode in season_episodes if episode.key not in included_keys
        ]
        if skipped:
            self.sync_stats.untrack_items(ItemIdentifier.from_items(skipped))

    def _episodes_for_target(
        self,
        item: LibraryShow,
        payload: _SeasonPayload,
        target: ResolvedListTarget,
    ) -> list[LibraryEpisode]:
        """Return episodes that should be considered for a resolved target."""
        if not self._uses_episode_numbers:
            filtered = self._filter_episodes_by_ranges(
                payload.episodes, target.mappings
            )
        elif target.mappings:
            index_map = EpisodeIndexMap(payload.descriptors, target.mappings)
            filtered = [
                episode
                for episode in payload.episodes
                if index_map.includes(episode.index)
            ]
        else:
            filtered = list(payload.episodes) if payload.season.index != 0 else []
        if not filtered:
            return []
        if self._should_skip_inactive_mapping_range(
            item, payload.season, filtered, target
        ):
            return []
        return filtered

    def _should_skip_inactive_mapping_range(
        self,
        item: LibraryShow,
        season: LibrarySeason,
        episodes: Sequence[LibraryEpisode],
        target: ResolvedListTarget,
    ) -> bool:
        """Skip mapped subranges that have no actionable activity."""
        if not target.mappings:
            return False
        if self.full_scan or self.destructive_sync or self.empty_sync:
            return False
        if item.on_watching:
            return False
        if item.on_watchlist or season.on_watchlist:
            return False
        if not self._sync_rule_engine.is_disabled("user_rating") and (
            item.user_rating is not None or season.user_rating is not None
        ):
            return False
        return not any(
            episode.view_count
            # or episode.on_watchlist
            # or episode.review is not None
            # or episode.user_rating is not None
            # ==========================================================================
            # It is highly unlikely for a provider to allow an episode to be on the
            # watchlist without the parent season/show also being on the watchlist.
            #
            # User ratings and reviews are gated by the completed status, so without
            # watch activity it's unlikely to be used.
            for episode in episodes
        )

    async def _calculate_status(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> ListStatus | None:
        watched_units = self._calculate_watched_units(
            item, grandchild_items, entry, mappings
        )
        watched_episode_count = sum(
            1 for episode in grandchild_items if episode.view_count
        )
        on_watching = item.on_watching and any(
            episode.on_watching for episode in grandchild_items
        )
        is_finished = len(grandchild_items) == watched_episode_count
        total_units = entry.media().total_units
        is_completed = total_units is not None and watched_units >= total_units

        if is_completed:
            if not on_watching:
                return ListStatus.COMPLETED
            rewatching = (
                any(ep.view_count and ep.on_watching for ep in grandchild_items)
                if self._uses_episode_numbers
                else bool(watched_episode_count)
            )
            return ListStatus.REPEATING if rewatching else ListStatus.COMPLETED

        # We're in the middle of the first watchthrough
        if on_watching:
            return ListStatus.CURRENT

        # We've stopped watching partway through or have no more available episodes
        if watched_units or (self._uses_episode_numbers and watched_episode_count):
            # Either the list or library has incomplete data; assume current
            if is_finished:  # and not is_completed
                return ListStatus.CURRENT
            # We've dropped the show but the user still wants to watch it later
            if item.on_watchlist or child_item.on_watchlist:
                return ListStatus.PAUSED
            return ListStatus.DROPPED

        # We've had no activity on this show yet but it's on the watchlist
        if item.on_watchlist or child_item.on_watchlist:
            return ListStatus.PLANNING

        if self.empty_sync and entry.status is None:
            return ListStatus.PLANNING

        # No activity; leave it untracked
        return None

    async def _calculate_user_rating(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> int | None:
        scores = [
            episode.user_rating for episode in grandchild_items if episode.user_rating
        ]
        # If more than half of the episodes have ratings, calculate an average.
        # Otherwise, defer to season/show rating.
        if len(scores) >= (len(grandchild_items) + 1) / 2:
            return round(sum(scores) / len(scores))
        if child_item.user_rating:
            return child_item.user_rating
        if item.user_rating:
            return item.user_rating
        return None

    @lru_cache(maxsize=1)
    async def _calculate_progress(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> int | None:
        watched = self._calculate_watched_units(item, grandchild_items, entry, mappings)
        total_units = entry.media().total_units
        if not total_units and not self._uses_episode_numbers:
            total_units = len(grandchild_items)
        if total_units:
            return min(watched, total_units)
        return watched or None

    async def _calculate_repeats(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> int | None:
        view_counts = [
            episode.view_count for episode in grandchild_items if episode.view_count
        ]
        repeats = min(view_counts) - 1 if view_counts else None
        if self._uses_episode_numbers and repeats != entry.repeats:
            total_units = entry.media().total_units
            if (
                total_units is None
                or total_units <= 0
                or not self._has_observed_watch_coverage(
                    item, grandchild_items, mappings, total_units
                )
            ):
                return entry.repeats
        return repeats

    async def _calculate_started_at(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> datetime | None:
        history = await self._filter_history_by_episodes(item, grandchild_items)
        if not history:
            return None
        return min(record.viewed_at for record in history)

    async def _calculate_finished_at(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> datetime | None:
        history = await self._filter_history_by_episodes(item, grandchild_items)
        if not history:
            return None
        return max(record.viewed_at for record in history)

    async def _calculate_review(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason,
        grandchild_items: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None = None,
    ) -> str | None:
        if entry.media().total_units == 1 and len(grandchild_items) == 1:
            review = await grandchild_items[0].review
            if review:
                return review
        return await child_item.review or await item.review

    def _calculate_watched_units(
        self,
        item: LibraryShow,
        episodes: Sequence[LibraryEpisode],
        entry: ListEntry,
        mappings: Sequence[AnibridgeDescriptorMapping] | None,
    ) -> int:
        """Calculate the number of watched units, taking mapping ratios into account."""
        if self._uses_episode_numbers:
            return self._calculate_index_watched_units(
                item, episodes, mappings, current_progress=entry.progress or 0
            )

        watched_episodes = [episode for episode in episodes if episode.view_count]
        watched_count = len(watched_episodes)
        if watched_count == 0:
            return 0
        if not mappings:
            return watched_count

        entries_by_source: dict[
            MappingDescriptor,
            list[AnibridgeMapping],
        ] = defaultdict(list)
        for descriptor_mapping in mappings:
            entries_by_source[descriptor_mapping.source].extend(
                descriptor_mapping.mappings
            )

        mapping_entries = [
            mapping_entry
            for entries in entries_by_source.values()
            for mapping_entry in entries
        ]
        if not mapping_entries:
            return watched_count

        if all(mapping_entry.source_weight == 1.0 for mapping_entry in mapping_entries):
            # Basic case where there's no ratio weight
            return watched_count

        watched_units = sum(
            self._mapping_weight_for_episode(
                episode,
                entries_by_source,
                mapping_entries,
            )
            for episode in watched_episodes
        )
        return int(watched_units + 1e-9)

    @staticmethod
    def _mapping_weight_for_episode(
        episode: LibraryEpisode,
        entries_by_source: Mapping[MappingDescriptor, Sequence[AnibridgeMapping]],
        fallback_entries: Sequence[AnibridgeMapping],
    ) -> float:
        """Return the most specific mapping weight for an episode."""
        source_entries = [
            entry
            for descriptor in dict.fromkeys(episode.mapping_descriptors())
            for entry in entries_by_source.get(descriptor, ())
        ]
        mapping = min(
            (
                entry
                for entry in (source_entries or fallback_entries)
                if entry.source_range.contains(episode.index)
            ),
            key=lambda entry: entry.source_range.length or float("inf"),
            default=None,
        )
        return 1.0 if mapping is None else mapping.source_weight

    def _calculate_index_watched_units(
        self,
        item: LibraryShow,
        episodes: Sequence[LibraryEpisode],
        mappings: Sequence[AnibridgeDescriptorMapping] | None,
        *,
        current_progress: int,
    ) -> int:
        """Project watched indexes without regressing on an ambiguous count fallback."""
        watched_by_season = self._watched_indexes_by_season(episodes)
        if not any(watched_by_season.values()):
            return 0

        index_maps = self._index_maps_by_season(
            item, watched_by_season.keys(), mappings
        )
        highest_index = unmapped_count = progress_floor = 0
        for season_index, watched in watched_by_season.items():
            if not watched:
                continue
            index_map = index_maps.get(season_index)
            if not index_map:
                if watched_by_season.keys() == {1}:
                    last_watched = max(watched)
                    return last_watched if last_watched > 0 else len(watched)
                if season_index != 0:
                    unmapped_count += len(watched)
                    progress_floor = current_progress
                continue

            for source_index in watched:
                target_index = index_map.project(source_index)
                if target_index is None:
                    unmapped_count += 1
                else:
                    highest_index = max(highest_index, target_index)
        return max(highest_index, unmapped_count, progress_floor)

    def _has_observed_watch_coverage(
        self,
        item: LibraryShow,
        episodes: Sequence[LibraryEpisode],
        mappings: Sequence[AnibridgeDescriptorMapping] | None,
        total_units: int,
    ) -> bool:
        """Check that observed watches cover every target episode."""
        watched_by_season = self._watched_indexes_by_season(episodes)
        index_maps = self._index_maps_by_season(
            item, watched_by_season.keys(), mappings
        )
        spans: list[tuple[int, int]] = []
        for season_index, watched in watched_by_season.items():
            if index_map := index_maps.get(season_index):
                spans.extend(index_map.observed_target_spans(set(watched)))
            elif watched_by_season.keys() == {1}:
                spans.extend((index, index) for index in watched)

        next_episode = 1
        for start, end in sorted(spans):
            if start > next_episode:
                break
            next_episode = max(next_episode, end + 1)
            if next_episode > total_units:
                return True
        return False

    @staticmethod
    def _watched_indexes_by_season(
        episodes: Sequence[LibraryEpisode],
    ) -> dict[int, list[int]]:
        watched_by_season: dict[int, list[int]] = defaultdict(list)
        for episode in episodes:
            indexes = watched_by_season[episode.season_index]
            if episode.view_count:
                indexes.append(episode.index)
        return watched_by_season

    def _index_maps_by_season(
        self,
        item: LibraryShow,
        season_indexes: Collection[int],
        mappings: Sequence[AnibridgeDescriptorMapping] | None,
    ) -> dict[int, EpisodeIndexMap]:
        if not mappings:
            return {}
        return {
            payload.season.index: EpisodeIndexMap(payload.descriptors, mappings)
            for payload in self._wanted_season_payloads(item)
            if payload.season.index in season_indexes
        }

    def _debug_log_title(
        self,
        item: LibraryShow,
        child_item: LibrarySeason | None = None,
    ) -> str:
        return (
            f"$$'{item.title}'$$"
            if child_item is None
            else f"$$'{item.title} (S{child_item.index})'$$"
        )

    def _debug_log_ids(
        self,
        *,
        item: LibraryShow,
        child_item: LibrarySeason | None,
        entry: ListEntry | None,
        media_key: str | None,
    ) -> str:
        formatted: list[str] = []
        if media_key:
            formatted.append(
                descriptor_key((self.list_provider.NAMESPACE, str(media_key), None))
            )
        formatted.extend(
            descriptor_key(descriptor) for descriptor in item.mapping_descriptors()
        )
        return f"$${{{', '.join(formatted)}}}$$"

    @lru_cache(maxsize=1)
    def __get_wanted_seasons(self, item: LibraryShow) -> dict[int, LibrarySeason]:
        """Return seasons that should participate in sync."""
        seasons: dict[int, LibrarySeason] = {}
        for season in item.seasons():
            episodes = season.episodes()
            if not episodes:
                continue
            if (
                self.full_scan
                or self.destructive_sync
                or any(episode.view_count for episode in episodes)
            ):
                seasons[season.index] = season
        return seasons

    @lru_cache(maxsize=1)
    def __get_wanted_episodes(self, item: LibraryShow) -> list[LibraryEpisode]:
        """Return episodes belonging to wanted seasons."""
        seasons = self.__get_wanted_seasons(item)
        if not seasons:
            return []
        return [
            episode for episode in item.episodes() if episode.season_index in seasons
        ]

    @lru_cache(maxsize=32)
    async def _filter_history_by_episodes(
        self, item: LibraryShow, episodes: Sequence[LibraryEpisode]
    ) -> list[HistoryEntry]:
        """Return history entries that belong to the supplied episodes."""
        episode_keys = {episode.key for episode in episodes}
        history = await item.history()
        filtered = [entry for entry in history if entry.library_key in episode_keys]
        filtered.sort(key=lambda record: record.viewed_at)
        return filtered
