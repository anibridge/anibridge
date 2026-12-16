"""Project season-local episode indexes into target numbering."""

from collections import defaultdict
from collections.abc import Collection, Sequence

from anibridge.utils.mappings import AnibridgeDescriptorMapping, AnibridgeMapping
from anibridge.utils.types import MappingDescriptor

__all__ = ["EpisodeIndexMap"]


class EpisodeIndexMap:
    """Select an explicit rule and project through its target segments."""

    def __init__(
        self,
        descriptors: Sequence[MappingDescriptor],
        mappings: Sequence[AnibridgeDescriptorMapping],
        *,
        ambiguous_sources: Collection[MappingDescriptor] = (),
    ) -> None:
        """Prefer descriptor order, shorter ranges, and later starts."""
        by_source: dict[MappingDescriptor, list[AnibridgeMapping]] = defaultdict(list)
        for mapping in mappings:
            by_source[mapping.source].extend(mapping.mappings)
        self._rules = tuple(
            (rule, descriptor in ambiguous_sources)
            for descriptor in dict.fromkeys(descriptors)
            for rule in sorted(
                by_source.get(descriptor, ()),
                key=lambda rule: (
                    rule.source_range.length or float("inf"),
                    -rule.source_range.start,
                    rule.target_ratio != 0,
                    rule.target_value,
                ),
            )
        )

    @property
    def has_inclusions(self) -> bool:
        """Return whether any rule can map an episode to this target."""
        return any(rule.target_ratio != 0 for rule, _ in self._rules)

    def includes(self, index: int) -> bool:
        """Return whether the source index belongs to this target."""
        match = self._rule_for(index)
        return match is not None and match[0].target_ratio != 0

    def project(self, index: int) -> int | None:
        """Return inferred progress, or None when the target index is unknown."""
        match = self._rule_for(index)
        if match is None:
            return None
        rule, ambiguous = match
        if ambiguous:
            return None
        offset = index - rule.source_range.start
        ratio = 1 if rule.target_ratio is None else rule.target_ratio
        if ratio == 0:
            return 0
        if ratio > 1:
            first = last = (offset + 1) // ratio - 1
            if last < 0:
                return max(0, rule.target_ranges[0].start - 1)
        else:
            span = max(1, -ratio)
            first, last = offset * span, (offset + 1) * span - 1

        highest = None
        for segment in rule.target_ranges:
            length = segment.length
            if length is None or first < length:
                end = segment.start + (
                    last if length is None else min(last, length - 1)
                )
                highest = end if highest is None else max(highest, end)
            if length is None or last < length:
                break
            first -= length
            last -= length
        return highest

    def _rule_for(self, index: int) -> tuple[AnibridgeMapping, bool] | None:
        return next(
            (match for match in self._rules if match[0].source_range.contains(index)),
            None,
        )
