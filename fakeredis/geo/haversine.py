from __future__ import annotations

import math

EARTH_RADIUS = 6372797.560856  # Earth's quadratic mean radius for WGS-84, in meters


def distance(origin: tuple[float, float], destination: tuple[float, float]) -> float:
    """Calculate the Haversine distance in meters."""
    lat1, lon1, lat2, lon2 = map(math.radians, [origin[0], origin[1], destination[0], destination[1]])

    dlon = lon2 - lon1
    dlat = lat2 - lat1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))

    return c * EARTH_RADIUS
