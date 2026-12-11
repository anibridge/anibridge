"""Tests for projection from season-local indexes to target episode indexes."""

import pytest
from anibridge.utils.mappings import AnibridgeDescriptorMapping

from anibridge.app.core.sync.episode_index import EpisodeIndexMap


@pytest.mark.parametrize(
    ("source", "target", "index", "expected"),
    [
        ("1-12", "1-12", 12, 12),
        ("13-24", "1-12", 15, 3),
        ("1-24", "1-12|2", 1, 0),
        ("1-24", "1-12|2", 4, 2),
        ("1-24", "1-12|2", 5, 2),
        ("1-3", "1-2,5", 3, 5),
        ("1-2", "1-4|-2", 2, 4),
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
    index_map = EpisodeIndexMap((mapping.source,), (mapping,))

    assert index_map.project(index) == expected
