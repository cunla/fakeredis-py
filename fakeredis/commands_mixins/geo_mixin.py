from __future__ import annotations

import sys
from collections import namedtuple
from dataclasses import dataclass
from typing import Any

from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Float, Int, extract_args
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem
from fakeredis._helpers import SimpleError
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.geo import distance, geo_decode_score, geo_encode, geo_encode_score
from fakeredis.model import ZSet

GEO_UNSUPPORTED_UNIT = "ERR unsupported unit provided. please use M, KM, FT, MI"
GEO_INVALID_COORDINATE_MSG = "ERR invalid longitude,latitude pair {},{}"
GEO_MEMBER_NOT_FOUND_MSG = "ERR could not decode requested zset member"
GEO_MEMBER_DOES_NOT_EXIST_MSG = "ERR member {} does not exist"
GEO_NEED_NUMERIC_MSG = "ERR need numeric {}"
GEO_NEGATIVE_RADIUS_MSG = "ERR radius cannot be negative"
GEO_NEGATIVE_BOX_MSG = "ERR height or width cannot be negative"
GEO_COUNT_MUST_BE_POSITIVE_MSG = "ERR COUNT must be > 0"
GEO_ANY_REQUIRES_COUNT_MSG = "ERR the ANY argument requires COUNT argument"
GEO_SEARCH_FROM_MSG = "ERR exactly one of FROMMEMBER or FROMLONLAT can be specified for {}"
GEO_SEARCH_BY_MSG = "ERR exactly one of {} can be specified for {}"
GEORADIUS_STORE_WITH_MSG = (
    "ERR STORE option in GEORADIUS is not compatible with WITHDIST, WITHHASH and WITHCOORD options"
)
# The wording of Redis 6 and Dragonfly, which also names the command that was sent
GEORADIUS_STORE_WITH_MSG6 = "ERR STORE option in {} is not compatible with WITHDIST, WITHHASH and WITHCOORDS options"
GEOSEARCHSTORE_WITH_MSG = "ERR GEOSEARCHSTORE is not compatible with WITHDIST, WITHHASH and WITHCOORD options"

_UNIT_TO_M = {b"km": 0.001, b"mi": 0.000621371, b"ft": 3.28084, b"m": 1}
_GEO_LONGTITUDE_MIN, _GEO_LONGTITUDE_MAX = -180, 180
_GEO_LATITUDE_MIN, _GEO_LATITUDE_MAX = -85.05112878, 85.05112878


def translate_meters_to_unit(unit_arg: bytes) -> float:
    """number of meters in a unit.
    :param unit_arg: unit name (km, mi, ft, m)
    :returns: number of meters in unit
    """
    unit = _UNIT_TO_M.get(unit_arg.lower())
    if unit is None:
        raise SimpleError(GEO_UNSUPPORTED_UNIT)
    return unit


GeoResult = namedtuple("GeoResult", "name long lat hash distance")


def _parse_results(items: list[GeoResult], withcoord: bool, withdist: bool, withhash: bool = False) -> list[Any]:
    """Parse list of GeoResults to redis response
    :param withcoord: include coordinates in response
    :param withdist: include distance in response
    :param withhash: include the 52-bit geohash score in response
    :returns: Parsed list
    """
    res = []
    for item in items:
        new_item = [item.name]
        if withdist:
            new_item.append(Float.encode(item.distance, False))
        if withhash:
            new_item.append(item.hash)
        if withcoord:
            new_item.append([Float.encode(item.long, False), Float.encode(item.lat, False)])
        if len(new_item) == 1:
            new_item = new_item[0]
        res.append(new_item)
    return res


def _find_near(
    zset: ZSet,
    lat: float,
    long: float,
    radius: float,
    conv: float,
    count: int,
    count_any: bool,
    desc: bool,
    sort: bool = True,
    box: tuple[float, float] | None = None,
) -> list[GeoResult]:
    """Find items within area (lat,long)+radius, or within a width x height box centred on (lat,long)
    :param zset: list of items to check
    :param lat: latitude
    :param long: longitude
    :param radius: radius in whatever units, ignored when `box` is given
    :param conv: conversion of radius to meters
    :param count: number of results to give
    :param count_any: should we return any results that match? (vs. sorted)
    :param desc: should results be sorted descending order?
    :param sort: should results be ordered by distance at all? Dragonfly only orders them
        when ASC/DESC is given explicitly, otherwise it answers in geohash (score) order.
    :param box: (width, height) of a box to search instead of the radius, in the same units as `radius`
    :returns: List of GeoResults
    """
    results = []
    # Iterating the sorted set itself walks it in score (geohash) order, which is the order an unsorted reply has to
    # come back in. `items()` would give insertion order instead.
    scores = dict(zset.items())
    for name in zset:
        _hash = scores[name]
        p_lat, p_long = geo_decode_score(_hash)
        if box is not None and not _in_box(lat, long, p_lat, p_long, box, conv):
            continue
        dist = distance((p_lat, p_long), (lat, long)) * conv
        if box is not None or dist < radius:
            results.append(GeoResult(name, p_long, p_lat, _hash, dist))
            if count_any and len(results) >= count:
                break
    if sort:
        results = sorted(results, key=lambda x: x.distance, reverse=desc)
    if count:
        results = results[:count]
    return results


def _in_box(lat: float, long: float, p_lat: float, p_long: float, box: tuple[float, float], conv: float) -> bool:
    """Whether a point is inside a width x height box centred on (lat, long), as redis'
    `geohashGetDistanceIfInRectangle` decides it: the north-south offset is measured along the centre's meridian, the
    east-west one along the point's own parallel, both inclusive.
    """
    width, height = box
    if distance((p_lat, long), (lat, long)) * conv > height / 2:
        return False
    return distance((p_lat, p_long), (p_lat, long)) * conv <= width / 2


@dataclass
class _GeoSearchArgs:
    """The parsed arguments of GEOSEARCH / GEOSEARCHSTORE."""

    lat: float = 0.0
    long: float = 0.0
    conv: float = 1.0
    radius: float | None = None
    box: tuple[float, float] | None = None
    count: int = 0
    count_any: bool = False
    asc: bool = False
    desc: bool = False
    withcoord: bool = False
    withdist: bool = False
    withhash: bool = False
    storedist: bool = False


class GeoCommandsMixin(CommandsMixinBase):
    def _store_geo_results(self, item_name: bytes, geo_results: list[GeoResult], scoredist: bool) -> int:
        db_item = CommandItem(item_name, self._db, item=self._db.get(item_name), default=ZSet())
        db_item.value = ZSet()
        for item in geo_results:
            val = item.distance if scoredist else item.hash
            db_item.value.add(item.name, val)
        db_item.writeback()
        return len(geo_results)

    def _georadius(
        self, cmd_name: str, key: CommandItem, long: float, lat: float, radius: float, *args: bytes
    ) -> list[bytes] | int:
        (withcoord, withdist, withhash, count, count_any, asc, desc, store, storedist), _left_args = extract_args(
            args,
            ("withcoord", "withdist", "withhash", "+count", "any", "asc", "desc", "*store", "*storedist"),
            error_on_unexpected=False,
            left_from_first_unexpected=False,
        )
        if (store or storedist) and (withcoord or withdist or withhash):
            if self.server_type == "dragonfly":
                raise SimpleError(GEORADIUS_STORE_WITH_MSG6.format(cmd_name))
            if self.version < (7,):
                raise SimpleError(GEORADIUS_STORE_WITH_MSG6.format("GEORADIUS"))
            raise SimpleError(GEORADIUS_STORE_WITH_MSG)
        count = count or sys.maxsize
        conv = translate_meters_to_unit(args[0]) if len(args) >= 1 else 1
        geo_results: list[GeoResult] = _find_near(
            key.value,
            lat,
            long,
            radius,
            conv,
            count,
            count_any,
            desc,
            # Dragonfly only orders by distance when ASC/DESC is explicit.
            sort=self.server_type != "dragonfly" or asc or desc,
        )

        if store:
            self._store_geo_results(store, geo_results, scoredist=False)
            return len(geo_results)
        if storedist:
            self._store_geo_results(storedist, geo_results, scoredist=True)
            return len(geo_results)
        return _parse_results(geo_results, withcoord, withdist, withhash)

    @command(name="GEOADD", fixed=(Key(ZSet),), repeat=(bytes,))
    def geoadd(self, key: CommandItem, *args: bytes) -> int:
        (xx, nx, ch), data = extract_args(
            args, ("nx", "xx", "ch"), error_on_unexpected=False, left_from_first_unexpected=True
        )
        if xx and nx:
            raise SimpleError(msgs.NX_XX_GT_LT_ERROR_MSG)
        if len(data) == 0 or len(data) % 3 != 0:
            raise SimpleError(msgs.SYNTAX_ERROR_MSG)
        zset = key.value
        old_len, changed_items = len(zset), 0
        for i in range(0, len(data), 3):
            long, lat, name = (Float.decode(data[i + 0]), Float.decode(data[i + 1]), data[i + 2])
            if not (
                _GEO_LONGTITUDE_MIN <= long <= _GEO_LONGTITUDE_MAX and _GEO_LATITUDE_MIN <= lat <= _GEO_LATITUDE_MAX
            ):
                raise SimpleError(GEO_INVALID_COORDINATE_MSG.format(f"{long:f}", f"{lat:f}"))
            should_add = (name in zset and not xx) or (name not in zset and not nx)
            if should_add and zset.add(name, geo_encode_score(lat, long)):
                changed_items += 1
        if changed_items:
            key.updated()
        if ch:
            return changed_items
        return len(zset) - old_len

    @command(name="GEOHASH", fixed=(Key(ZSet), bytes), repeat=(bytes,))
    def geohash(self, key: CommandItem, *members: bytes) -> list[bytes | None]:
        geohash_list: list[bytes | None] = []
        for member in members:
            score = key.value.get(member)
            if score is None:
                geohash_list.append(None)
                continue
            lat, long = geo_decode_score(score)
            # Redis answers an 11-character geohash: the 10-character string form plus a zero padding character.
            geohash_list.append((geo_encode(lat, long, 10) + "0").encode())
        return geohash_list

    @command(name="GEOPOS", fixed=(Key(ZSet), bytes), repeat=(bytes,))
    def geopos(self, key: CommandItem, *members: bytes) -> list[list[float] | None]:
        gospositions = (geo_decode_score(x) if x is not None else x for x in map(key.value.get, members))
        res = [([x[1], x[0]] if x is not None else None) for x in gospositions]
        return res

    @command(name="GEODIST", fixed=(Key(ZSet), bytes, bytes), repeat=(bytes,))
    def geodist(self, key: CommandItem, m1: bytes, m2: bytes, *args: bytes) -> float | None:
        geohashes = [key.value.get(m1), key.value.get(m2)]
        if any(elem is None for elem in geohashes):
            return None
        geo_locs = [geo_decode_score(x) for x in geohashes]
        res = distance((geo_locs[0][0], geo_locs[0][1]), (geo_locs[1][0], geo_locs[1][1]))
        unit = translate_meters_to_unit(args[0]) if len(args) == 1 else 1
        return res * unit

    @command(name="GEORADIUS_RO", fixed=(Key(ZSet), Float, Float, Float), repeat=(bytes,))
    def georadius_ro(self, key: CommandItem, long: float, lat: float, radius: float, *args: bytes) -> list[Any]:
        (withcoord, withdist, withhash, count, count_any, asc, desc), _left_args = extract_args(
            args,
            ("withcoord", "withdist", "withhash", "+count", "any", "asc", "desc"),
            error_on_unexpected=False,
            left_from_first_unexpected=False,
        )
        count = count or sys.maxsize
        conv: float = translate_meters_to_unit(args[0]) if len(args) >= 1 else 1.0
        geo_results = _find_near(
            key.value,
            lat,
            long,
            radius,
            conv,
            count,
            count_any,
            desc,
            # Dragonfly only orders by distance when ASC/DESC is explicit.
            sort=self.server_type != "dragonfly" or asc or desc,
        )

        ret = _parse_results(geo_results, withcoord, withdist, withhash)
        return ret

    @command(name="GEORADIUS", fixed=(Key(ZSet), Float, Float, Float), repeat=(bytes,))
    def georadius(self, key: CommandItem, long: float, lat: float, radius: float, *args: bytes) -> list[bytes] | int:
        return self._georadius("GEORADIUS", key, long, lat, radius, *args)

    def _member_position(self, key: CommandItem, member_name: bytes) -> tuple[float, float]:
        member_score = key.value.get(member_name)
        if member_score is None:
            if key.value:
                if self.server_type == "valkey" and self.version >= (9,):
                    raise SimpleError(GEO_MEMBER_DOES_NOT_EXIST_MSG.format(member_name.decode(errors="replace")))
                raise SimpleError(GEO_MEMBER_NOT_FOUND_MSG)
            # A missing key finds nothing, wherever the search is centred.
            return 0.0, 0.0
        lat, long = geo_decode_score(member_score)
        return lat, long

    @command(name="GEORADIUSBYMEMBER", fixed=(Key(ZSet), bytes, Float), repeat=(bytes,))
    def georadiusbymember(self, key: CommandItem, member_name: bytes, radius: float, *args: bytes) -> list[bytes] | int:
        lat, long = self._member_position(key, member_name)
        return self._georadius("GEORADIUSBYMEMBER", key, long, lat, radius, *args)

    @command(name="GEORADIUSBYMEMBER_RO", fixed=(Key(ZSet), bytes, Float), repeat=(bytes,))
    def georadiusbymember_ro(self, key: CommandItem, member_name: bytes, radius: float, *args: float) -> list[Any]:
        lat, long = self._member_position(key, member_name)
        return self.georadius_ro(key, long, lat, radius, *args)  # type: ignore[no-any-return]

    def _parse_geosearch_args(
        self, cmd_name: str, key: CommandItem, args: tuple[bytes, ...], store: bool
    ) -> _GeoSearchArgs:
        """Parse the GEOSEARCH / GEOSEARCHSTORE options the way redis' `georadiusGeneric` does: a repeated FROM* or BY*
        option overrides the earlier one, while mixing FROMMEMBER with FROMLONLAT or BYRADIUS with BYBOX is a syntax
        error.
        """
        parsed = _GeoSearchArgs()
        frommember = fromlonlat = False
        i = 0
        while i < len(args):
            arg, remaining = args[i].lower(), len(args) - i - 1
            if arg == b"withdist":
                parsed.withdist = True
            elif arg == b"withhash":
                parsed.withhash = True
            elif arg == b"withcoord":
                parsed.withcoord = True
            elif arg == b"any":
                parsed.count_any = True
            elif arg in (b"asc", b"desc"):
                parsed.asc, parsed.desc = arg == b"asc", arg == b"desc"
            elif arg == b"count" and remaining >= 1:
                parsed.count = Int.decode(args[i + 1])
                if parsed.count <= 0:
                    raise SimpleError(GEO_COUNT_MUST_BE_POSITIVE_MSG)
                i += 1
            elif arg == b"frommember" and remaining >= 1 and not fromlonlat:
                parsed.lat, parsed.long = self._member_position(key, args[i + 1])
                frommember = True
                i += 1
            elif arg == b"fromlonlat" and remaining >= 2 and not frommember:
                parsed.long, parsed.lat = Float.decode(args[i + 1]), Float.decode(args[i + 2])
                if not (
                    _GEO_LONGTITUDE_MIN <= parsed.long <= _GEO_LONGTITUDE_MAX
                    and _GEO_LATITUDE_MIN <= parsed.lat <= _GEO_LATITUDE_MAX
                ):
                    raise SimpleError(GEO_INVALID_COORDINATE_MSG.format(f"{parsed.long:f}", f"{parsed.lat:f}"))
                fromlonlat = True
                i += 2
            elif arg == b"byradius" and remaining >= 2 and parsed.box is None:
                radius = Float.decode(args[i + 1], decode_error=GEO_NEED_NUMERIC_MSG.format("radius"))
                if radius < 0:
                    raise SimpleError(GEO_NEGATIVE_RADIUS_MSG)
                parsed.conv, parsed.radius = translate_meters_to_unit(args[i + 2]), radius
                i += 2
            elif arg == b"bybox" and remaining >= 3 and parsed.radius is None:
                width = Float.decode(args[i + 1], decode_error=GEO_NEED_NUMERIC_MSG.format("width"))
                height = Float.decode(args[i + 2], decode_error=GEO_NEED_NUMERIC_MSG.format("height"))
                if width < 0 or height < 0:
                    raise SimpleError(GEO_NEGATIVE_BOX_MSG)
                parsed.conv, parsed.box = translate_meters_to_unit(args[i + 3]), (width, height)
                i += 3
            elif store and arg == b"storedist":
                parsed.storedist = True
            else:
                raise SimpleError(msgs.SYNTAX_ERROR_MSG)
            i += 1

        if store and (parsed.withdist or parsed.withhash or parsed.withcoord):
            raise SimpleError(GEOSEARCHSTORE_WITH_MSG)
        if not (frommember or fromlonlat):
            raise SimpleError(GEO_SEARCH_FROM_MSG.format(cmd_name))
        if parsed.radius is None and parsed.box is None:
            # Valkey 9 added BYPOLYGON, and names it in this error
            valkey9 = self.server_type == "valkey" and self.version >= (9,)
            shapes = "BYRADIUS, BYBOX and BYPOLYGON" if valkey9 else "BYRADIUS and BYBOX"
            raise SimpleError(GEO_SEARCH_BY_MSG.format(shapes, cmd_name))
        if parsed.count_any and not parsed.count:
            raise SimpleError(GEO_ANY_REQUIRES_COUNT_MSG)
        return parsed

    def _geosearch(self, key: CommandItem, parsed: _GeoSearchArgs) -> list[GeoResult]:
        return _find_near(
            key.value,
            parsed.lat,
            parsed.long,
            parsed.radius or 0.0,
            parsed.conv,
            parsed.count or sys.maxsize,
            parsed.count_any,
            parsed.desc,
            # Dragonfly only orders by distance when ASC/DESC is explicit.
            sort=self.server_type != "dragonfly" or parsed.asc or parsed.desc,
            box=parsed.box,
        )

    @command(name="GEOSEARCH", fixed=(Key(ZSet),), repeat=(bytes,))
    def geosearch(self, key: CommandItem, *args: bytes) -> list[Any]:
        parsed = self._parse_geosearch_args("GEOSEARCH", key, args, store=False)
        return _parse_results(self._geosearch(key, parsed), parsed.withcoord, parsed.withdist, parsed.withhash)

    @command(name="GEOSEARCHSTORE", fixed=(bytes, Key(ZSet)), repeat=(bytes,))
    def geosearchstore(self, dst: bytes, src: CommandItem, *args: bytes) -> int:
        parsed = self._parse_geosearch_args("GEOSEARCHSTORE", src, args, store=True)
        return self._store_geo_results(dst, self._geosearch(src, parsed), scoredist=parsed.storedist)
