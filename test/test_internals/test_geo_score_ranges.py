"""`geo_score_ranges`, which GEOSEARCH and GEORADIUS use to skip members that are too far away."""

import random

import pytest

from fakeredis.geo import distance, geo_decode_score, geo_encode_score, geo_score_ranges

EVERYTHING = [(0, 1 << 52)]


def _in_ranges(score: int, ranges: "list[tuple[int, int]]") -> bool:
    return any(start <= score < stop for start, stop in ranges)


@pytest.mark.parametrize("seed", range(5))
def test_ranges_hold_all_that_is_near(seed: int):
    rng = random.Random(seed)
    near = 0
    for _ in range(200):
        lat, long = rng.uniform(-85, 85), rng.uniform(-180, 180)
        spread = 10 ** rng.uniform(-4, 1.5)
        height, width = (10 ** rng.uniform(0, 7) for _ in range(2))
        ranges = geo_score_ranges(lat, long, height, width)
        assert ranges == sorted(ranges)
        assert all(stop <= start for (_, stop), (start, _) in zip(ranges, ranges[1:]))
        for _ in range(50):
            point = (
                min(max(rng.gauss(lat, spread), -85), 85),
                (rng.gauss(long, spread) + 180) % 360 - 180,
            )
            score = geo_encode_score(*point)
            p_lat, p_long = geo_decode_score(score)
            if distance((p_lat, long), (lat, long)) <= height and distance((p_lat, p_long), (p_lat, long)) <= width:
                near += 1
                assert _in_ranges(score, ranges)
    assert near > 100


def test_ranges_leave_out_what_is_far():
    ranges = geo_score_ranges(41.4, 2.19, 2000, 2000)
    assert 1 <= len(ranges) <= 4
    assert _in_ranges(geo_encode_score(41.41, 2.18), ranges)
    assert not _in_ranges(geo_encode_score(38.1, 13.4), ranges)


@pytest.mark.parametrize(
    "area",
    [
        (85.0, 10.0, 1_000_000, 1_000_000),  # over the pole
        (0.0, 179.9, 50_000, 50_000),  # across the antimeridian
        (10.0, 10.0, 1e9, 1e9),  # larger than the earth
    ],
)
def test_areas_that_no_grid_cell_holds(area: "tuple[float, float, float, float]"):
    assert geo_score_ranges(*area) == EVERYTHING
