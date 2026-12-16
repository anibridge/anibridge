"""Tests for projections from season-local indexes to target episode indexes."""

import pytest
from anibridge.utils.mappings import AnibridgeDescriptorMapping

from anibridge.app.core.sync.episode_index import EpisodeIndexMap


@pytest.mark.parametrize(
    ("source", "target", "index", "expected"),
    [
        ("1-12", "13-24", 12, 24),
        ("13-24", "1-12", 15, 3),
        ("1-24", "1-12|2", 1, 0),
        ("1-24", "1-12|2", 4, 2),
        ("1-3", "1-2,5", 3, 5),
        ("1-2", "1-3,5|-2", 2, 5),
        ("1-", "1-5|-2", 3, 5),
        ("1-", "1-5|-2", 4, None),
        ("1-", "1001-", 3, 1003),
        ("1-18", "1-18|0", 5, 0),
        ("1-12", "1-12", 0, None),
    ],
)
def test_project_episode_index(
    source: str, target: str, index: int, expected: int | None
) -> None:
    mapping = AnibridgeDescriptorMapping.from_schema_map(
        "tvdb_show:1:s1", "anilist:1", {source: target}
    )
    assert EpisodeIndexMap((mapping.source,), (mapping,)).project(index) == expected
    assert (
        EpisodeIndexMap((("tvdb_show", "1", "s2"),), (mapping,)).project(index) is None
    )


@pytest.mark.parametrize(
    "ranges",
    [{"1-48": "1-24|2"}, {"1-24": "1-12|2", "25-48": "13-24|2"}],
)
def test_split_ratios_preserve_inferred_progress(ranges: dict[str, str]) -> None:
    mapping = AnibridgeDescriptorMapping.from_schema_map(
        "tvdb_show:1:s1", "anilist:1", ranges
    )
    index_map = EpisodeIndexMap((mapping.source,), (mapping,))
    assert [index_map.project(i) for i in range(1, 49)] == [
        i // 2 for i in range(1, 49)
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("ranges", "index", "expected"),
    [
        ([("1-", "1-"), ("13-", "1-")], 14, 2),
        ([("1-12", "1-12"), ("7-18", "1-12")], 8, 2),
        ([("1-12", "1-12"), ("1-12", "1-12|0")], 2, 0),
    ],
)
def test_overlapping_rules_are_order_independent(
    ranges: list[tuple[str, str]], index: int, expected: int, reverse: bool
) -> None:
    mapping = AnibridgeDescriptorMapping.from_strings("tvdb_show:1:s1", "anilist:1")
    for source, target in reversed(ranges) if reverse else ranges:
        mapping.add_mapping(source, target)
    index_map = EpisodeIndexMap((mapping.source,), (mapping,))

    assert index_map.project(index) == expected
    assert index_map.includes(index) == (expected != 0)
