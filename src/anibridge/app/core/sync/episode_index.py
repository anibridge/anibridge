"""Translate season-local episode indexes through ordered mapping ranges."""

from collections import defaultdict
from collections.abc import Sequence

from anibridge.utils.mappings import AnibridgeDescriptorMapping, AnibridgeMapping
from anibridge.utils.types import MappingDescriptor

__all__ = ["EpisodeIndexMap"]


class EpisodeIndexMap:
    """Select and interpret the mapping ranges applicable to a season and target."""

    def __init__(
        self,
        descriptors: Sequence[MappingDescriptor],
        mappings: Sequence[AnibridgeDescriptorMapping],
    ) -> None:
        """Order rules by descriptor preference, then by range specificity."""
        by_source: dict[MappingDescriptor, list[AnibridgeMapping]] = defaultdict(list)
        for mapping in mappings:
            by_source[mapping.source].extend(mapping.mappings)

        self._rules = tuple(
            rule
            for descriptor in descriptors
            for rule in sorted(
                by_source.get(descriptor, ()),
                key=lambda entry: (
                    entry.source_range.length or float("inf"),
                    entry.target_ratio != 0,
                ),
            )
        )

    def __bool__(self) -> bool:
        """Return whether any mapping applies to the season."""
        return bool(self._rules)

    def includes(self, index: int) -> bool:
        """Return whether the index is covered by a non-excluded range."""
        rule = self._rule_for(index)
        return rule is not None and rule.target_ratio != 0

    def project(self, index: int) -> int | None:
        """Return the highest target index, zero if unearned, or None if unmapped."""
        rule = self._rule_for(index)
        if rule is None:
            return None

        offset = index - rule.source_range.start
        ratio = 1 if rule.target_ratio is None else rule.target_ratio
        if ratio == 0:
            return 0
        if ratio > 1:
            first = last = (offset + 1) // ratio - 1
            if last < 0:
                return 0
        elif ratio < 0:
            span = -ratio
            first = offset * span
            last = first + span - 1
        else:
            first = last = offset

        highest: int | None = None
        for segment in rule.target_ranges:
            length = segment.length
            if length is None or first < length:
                reached = segment.start + (
                    last if length is None else min(last, length - 1)
                )
                highest = reached if highest is None else max(highest, reached)
            if length is None or last < length:
                break
            first -= length
            last -= length
        return highest

    def _rule_for(self, index: int) -> AnibridgeMapping | None:
        return next(
            (rule for rule in self._rules if rule.source_range.contains(index)), None
        )
