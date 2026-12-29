"""What a server does differently depending on its type and version.

Every comparison with a server version belongs here, under a name that says what changed. To support a new release, add
the features it brings, or give an existing feature the version in which another server type got it.
"""

from __future__ import annotations

from functools import cached_property
from typing import get_args

from fakeredis._typing import ServerType, VersionType

ALWAYS: VersionType = ()  # Every version is at least this one
NEVER = None


def _since(default: VersionType | None = NEVER, **by_type: VersionType | None) -> cached_property[bool]:
    """A feature that a server has from some version on.

    :param default: The first version with the feature, for the server types that are not in `by_type`.
    :param by_type: The first version with the feature for a server type, e.g. `valkey=(9, 1)`.
    """
    unknown_types = by_type.keys() - set(get_args(ServerType))
    if unknown_types:
        raise TypeError(f"Unknown server types: {unknown_types}")

    def supported(features: ServerFeatures) -> bool:
        first_version = by_type.get(features.server_type, default)
        return first_version is not None and features.version >= first_version

    return cached_property(supported)


class ServerFeatures:
    """The features of one server, each worked out once, when it is first asked for.

    `version` is Valkey's own version for Valkey, and the Redis version emulated for every other server type.
    """

    def __init__(self, server_type: ServerType, version: VersionType) -> None:
        self.server_type = server_type
        self.version = version

    # Commands
    has_sintercard = _since((7,))
    # Functions, and the read-only variants of EVAL
    has_functions = _since((7,))
    has_digest = _since((8, 4))
    has_delex = _since((8, 4), valkey=(9, 2))
    # KiviDB reports redis_version 7.0.15 but ships INCREX and XNACK
    has_increx = _since((8, 8), valkey=(9, 2), kividb=ALWAYS)
    has_xnack = _since((8, 8), kividb=ALWAYS)
    # XDELEX and XACKDEL
    has_xdelex = _since(ALWAYS, valkey=(9, 2))

    # EXEC followed by conditions the transaction depends on
    exec_takes_conditions = _since(valkey=(9, 2))

    # INFO, CONFIG and notifications
    info_takes_several_sections = _since(ALWAYS, redis=(7,))
    # INFO SERVER: Valkey renamed redis_mode to server_mode
    info_has_server_mode = _since(valkey=(8,))
    # INFO KEYSPACE: how many hashes have fields that expire, under a different name in each server
    info_has_subexpiry = _since(redis=(7, 4))
    info_has_volatile_items = _since(valkey=(9,))
    config_get_takes_several_names = _since((7,), dragonfly=NEVER)
    # CONFIG GET looks a plain name up as it is, and spells it in the reply the way it was asked for
    config_get_keeps_spelling = _since(redis=(7,), valkey=(7,))
    has_busy_reply_threshold = _since((7,))
    # The *-ziplist-* settings became aliases of *-listpack-*
    has_listpack_settings = _since((7,))
    has_set_listpack_settings = _since((7, 2))
    has_subkey_notifications = _since(redis=(8, 8))

    # Error and help texts
    # An unknown subcommand of FUNCTION is reported as such, rather than as a wrong number of arguments
    reports_unknown_function_subcommand = _since(redis=(7,), valkey=(7,))
    # The error for an unknown subcommand no longer mentions a wrong number of arguments
    has_short_unknown_subcommand_error = _since((7,), dragonfly=NEVER, kividb=ALWAYS)
    # HELP says "Print this help" rather than "Prints", and FUNCTION HELP no longer lists the library description
    has_reworded_help = _since((7, 1))
    pubsub_help_lists_shard_commands = _since((7,))

    # Numbers
    # Adding 0 turns -0.0 into 0.0
    normalizes_negative_zero = _since((7,))

    # Strings, bitmaps and expiry
    set_takes_nx_with_get = _since((7,))
    # The BYTE and BIT units of BITCOUNT and BITPOS
    has_bitmap_range_unit = _since((7,), dragonfly=ALWAYS)
    # BITCOUNT and BITPOS validate the range arguments even when the key is missing
    validates_bitmap_range_of_missing_key = _since((7, 4))
    # The NX, XX, GT and LT options of EXPIRE
    has_expire_options = _since((7,))
    has_quoted_expire_error = _since((7,))

    # Geo
    # The error for STORE with a WITH* option says WITHCOORD, rather than WITHCOORDS
    has_reworded_georadius_store_error = _since((7,))
    # The error for a missing shape lists BYPOLYGON, which fakeredis does not implement
    geosearch_error_lists_polygon = _since(valkey=(9,))
    geosearch_error_names_member = _since(valkey=(9,))

    # Sorted sets
    # AGGREGATE COUNT
    has_aggregate_count = _since(redis=(8, 8))
    # ZINTER and ZINTERSTORE take an infinite score times a zero weight as 0, as ZUNION always does
    zinter_zeroes_nan_products = _since(valkey=(9, 1, 3), dragonfly=ALWAYS)

    # Arrays
    # ARLASTITEMS counts empty indexes up to the length of the array, rather than up to its number of elements
    arlastitems_reaches_array_length = _since((8, 12))

    # Streams
    # An XADD ID of the form `ms-*`
    xadd_generates_sequence = _since((7,))
    # KEEPREF, DELREF and ACKED in XADD and XTRIM
    has_stream_ref_policies = _since(redis=(8, 2))
    # Idempotent producers: IDMP and IDMPAUTO in XADD
    has_idempotent_xadd = _since(redis=(8, 6))
    # Approximate trimming used to stop short of any node it could not drop whole, which only KEEPREF ever does
    approx_trim_follows_ref_policy = _since((8, 6))
    # MAXCOUNT and MAXSIZE, which cap the whole reply of XREAD and XREADGROUP
    has_stream_read_caps = _since(redis=(8, 10))
    # XREAD takes `+` for the last entry of the stream
    xread_takes_plus = _since((7, 4), valkey=(8,), dragonfly=NEVER)
    # ENTRIESREAD is capped at the number of entries the stream has ever taken in
    clamps_entries_read = _since(redis=(8, 2, 3))
    # XINFO works out a group's lag with shortcuts that know of trimmed entries. See `StreamGroup.lag`
    has_trim_aware_lag = _since(redis=(7, 4), valkey=(9, 1, 4))
    xautoclaim_lists_deleted_ids = _since((7,))

    # Scripts and functions
    # Errors raised in a script name the script and the line they come from
    locates_script_errors = _since((7,), dragonfly=NEVER)
    # Errors of a command called in a script are returned as they are, without naming the script
    returns_command_errors_unwrapped = _since((7,))
    # The error for a bad argument says "redis lib" rather than `redis()`
    lua_argument_error_names_lib = _since((7,), dragonfly=NEVER)
    # Script errors no longer include the SHA1, but keep the word before it
    script_errors_omit_sha = _since(valkey=(9, 1))
    function_errors_omit_name = _since(valkey=(9,))
    script_exists_requires_sha = _since((7,))
    replaces_duplicate_functions = _since((8, 12), valkey=NEVER)

    # JSON
    # JSON.SET FPHA
    has_json_fpha = _since(redis=(8, 8))
    # Trailing arguments used to be ignored
    json_numpowby_rejects_extra_args = _since((8, 6))
    json_numpowby_error_omits_path = _since((8, 2))
    # Integers that do not fit 64 bits are an error; the result used to wrap around
    json_numpowby_checks_overflow = _since((8, 8))

    # Time series and t-digest
    ts_blocks_duplicates_by_default = _since((8,))
    ts_range_takes_several_aggregators = _since(redis=(8, 8))
    has_reworded_ts_timestamp_error = _since((7,))
    tdigest_has_quantiles_of_single_value = _since(redis=(8, 10))
