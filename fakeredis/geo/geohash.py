# Note: the alphabet in geohash differs from the common base32 alphabet described in IETF's RFC 4648
# (http://tools.ietf.org/html/rfc4648)

from __future__ import annotations

import math

from .haversine import EARTH_RADIUS

_BASE32_HASH = "0123456789bcdefghjkmnpqrstuvwxyz"
# Redis stores a GEO member's score as the 52-bit interleaved geohash over the *Web Mercator* latitude range, not over
# the -90..90 range the base32 string above uses. The two encodings are different: the string is for humans and GEOHASH
# output, the integer is what every sorted-set command sees as the score.
_GEO_SCORE_LAT_MIN, _GEO_SCORE_LAT_MAX = -85.05112878, 85.05112878
_GEO_SCORE_LON_MIN, _GEO_SCORE_LON_MAX = -180.0, 180.0
_GEO_SCORE_STEP = 26


def geo_encode(latitude: float, longitude: float, precision: int = 12) -> str:
    """
    Encode a position given in float arguments latitude, longitude to a geohash which will have the character count
    precision.
    """
    lat_interval, lon_interval = (-90.0, 90.0), (-180.0, 180.0)
    geohash, bits = [], [16, 8, 4, 2, 1]  # type: ignore
    bit, ch = 0, 0
    is_longitude = True

    def next_interval(curr: float, interval: tuple[float, float], ch: int) -> tuple[tuple[float, float], int]:
        mid = (interval[0] + interval[1]) / 2
        if curr > mid:
            ch |= bits[bit]
            return (mid, interval[1]), ch
        else:
            return (interval[0], mid), ch

    while len(geohash) < precision:
        if is_longitude:
            lon_interval, ch = next_interval(longitude, lon_interval, ch)
        else:
            lat_interval, ch = next_interval(latitude, lat_interval, ch)
        is_longitude = not is_longitude
        if bit < 4:
            bit += 1
        else:
            geohash += _BASE32_HASH[ch]
            bit = 0
            ch = 0
    return "".join(geohash)


def _spread_bits(value: int) -> int:
    """Spread the low 32 bits of value so each one lands in an even bit position."""
    value &= 0xFFFFFFFF
    value = (value | (value << 16)) & 0x0000FFFF0000FFFF
    value = (value | (value << 8)) & 0x00FF00FF00FF00FF
    value = (value | (value << 4)) & 0x0F0F0F0F0F0F0F0F
    value = (value | (value << 2)) & 0x3333333333333333
    value = (value | (value << 1)) & 0x5555555555555555
    return value


def _compact_bits(value: int) -> int:
    """Undo _spread_bits: keep the even bits and pack them back down."""
    value &= 0x5555555555555555
    value = (value | (value >> 1)) & 0x3333333333333333
    value = (value | (value >> 2)) & 0x0F0F0F0F0F0F0F0F
    value = (value | (value >> 4)) & 0x00FF00FF00FF00FF
    value = (value | (value >> 8)) & 0x0000FFFF0000FFFF
    value = (value | (value >> 16)) & 0x00000000FFFFFFFF
    return value


def _latitude_offset(latitude: float) -> int:
    return int((latitude - _GEO_SCORE_LAT_MIN) / (_GEO_SCORE_LAT_MAX - _GEO_SCORE_LAT_MIN) * (1 << _GEO_SCORE_STEP))


def _longitude_offset(longitude: float) -> int:
    return int((longitude - _GEO_SCORE_LON_MIN) / (_GEO_SCORE_LON_MAX - _GEO_SCORE_LON_MIN) * (1 << _GEO_SCORE_STEP))


def geo_encode_score(latitude: float, longitude: float) -> int:
    """The 52-bit integer Redis uses as a GEO member's score (what ZSCORE returns)."""
    return _spread_bits(_latitude_offset(latitude)) | (_spread_bits(_longitude_offset(longitude)) << 1)


def geo_decode_score(bits: int) -> tuple[float, float]:
    """The centre of the cell a GEO score names, as (latitude, longitude)."""
    lat_offset = _compact_bits(bits)
    lon_offset = _compact_bits(bits >> 1)
    lat_step = (_GEO_SCORE_LAT_MAX - _GEO_SCORE_LAT_MIN) / (1 << _GEO_SCORE_STEP)
    lon_step = (_GEO_SCORE_LON_MAX - _GEO_SCORE_LON_MIN) / (1 << _GEO_SCORE_STEP)
    return (
        _GEO_SCORE_LAT_MIN + (lat_offset + 0.5) * lat_step,
        _GEO_SCORE_LON_MIN + (lon_offset + 0.5) * lon_step,
    )


def geo_score_ranges(latitude: float, longitude: float, height: float, width: float) -> list[tuple[int, int]]:
    """Ranges of scores that hold every point within `height` meters north or south of a position, and within `width`
    meters east or west of it.

    The ranges are half-open, ascending and disjoint. They also hold points further away, so a caller still has to
    check the distance. A circle fits in the area whose height and width are its radius.
    """
    everything = [(0, 1 << (2 * _GEO_SCORE_STEP))]
    height_degrees = math.degrees(height / EARTH_RADIUS)
    furthest_latitude = abs(latitude) + height_degrees
    if furthest_latitude >= 90 or width / EARTH_RADIUS >= math.pi:
        return everything
    # A degree of longitude is shortest at the latitude furthest from the equator, so that is where it takes the most
    # of them to cover the width.
    sine = math.sin(width / EARTH_RADIUS / 2) / math.cos(math.radians(furthest_latitude))
    if sine >= 1:
        return everything
    width_degrees = math.degrees(2 * math.asin(sine))
    west, east = longitude - width_degrees, longitude + width_degrees
    if west < _GEO_SCORE_LON_MIN or east > _GEO_SCORE_LON_MAX:  # The area crosses the antimeridian
        return everything

    # Allow for rounding with one step on each side.
    last = (1 << _GEO_SCORE_STEP) - 1
    south_offset = max(_latitude_offset(latitude - height_degrees) - 1, 0)
    north_offset = min(_latitude_offset(latitude + height_degrees) + 1, last)
    west_offset = max(_longitude_offset(west) - 1, 0)
    east_offset = min(_longitude_offset(east) + 1, last)
    # Scores that share their leading bits are the points of one cell of a grid. Take the finest grid on which the area
    # touches at most two rows and two columns, which makes four cells at most.
    shift = 0
    while (north_offset >> shift) - (south_offset >> shift) > 1 or (east_offset >> shift) - (west_offset >> shift) > 1:
        shift += 1
    rows = {south_offset >> shift, north_offset >> shift}
    columns = {west_offset >> shift, east_offset >> shift}
    cells = sorted(_spread_bits(row) | (_spread_bits(column) << 1) for row in rows for column in columns)
    return [(cell << (2 * shift), (cell + 1) << (2 * shift)) for cell in cells]
