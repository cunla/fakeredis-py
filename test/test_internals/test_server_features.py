from __future__ import annotations

import pytest

from fakeredis import FakeServer
from fakeredis._core import ServerFeatures
from fakeredis._core._features import _since
from fakeredis._typing import ServerType, VersionType


@pytest.mark.parametrize(
    "feature,server_type,version,expected",
    [
        # One version for every server type
        ("has_expire_options", "redis", (6, 2), False),
        ("has_expire_options", "redis", (7,), True),
        ("has_expire_options", "valkey", (8, 1), True),
        # A version of its own for Valkey
        ("xread_takes_plus", "redis", (7, 2), False),
        ("xread_takes_plus", "redis", (7, 4), True),
        ("xread_takes_plus", "valkey", (7, 4), False),
        ("xread_takes_plus", "valkey", (8,), True),
        # Only in one server type
        ("has_aggregate_count", "redis", (8, 8), True),
        ("has_aggregate_count", "valkey", (9, 2), False),
        ("clamps_entries_read", "redis", (8, 2), False),
        ("clamps_entries_read", "redis", (8, 2, 3), True),
        # In a server type whatever version it reports, or not at all
        ("has_bitmap_range_unit", "redis", (6, 2), False),
        ("has_bitmap_range_unit", "dragonfly", (6, 2), True),
        ("xread_takes_plus", "dragonfly", (7, 4), False),
    ],
)
def test_feature_by_server_type_and_version(
    feature: str, server_type: ServerType, version: VersionType, expected: bool
) -> None:
    assert getattr(ServerFeatures(server_type, version), feature) is expected


def test_server_features_follow_its_type_and_version() -> None:
    assert not FakeServer(version="9.1", server_type="valkey").features.exec_takes_conditions
    assert FakeServer(version="9.2", server_type="valkey").features.exec_takes_conditions


def test_misspelled_server_type_is_refused() -> None:
    with pytest.raises(TypeError, match="valky"):
        _since((8, 4), valky=(9, 2))
