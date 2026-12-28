from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Callable

from fakeredis import _msgs as msgs
from fakeredis._commands import command
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import SimpleError

from .helpers import NoResponse, compile_pattern

# Dragonfly only serves the sharded pub/sub introspection subcommands in cluster mode.
DRAGONFLY_NON_CLUSTER_MSG = "ERR PUBSUB {} is not supported in non cluster mode"


class PubSubCommandsMixin(CommandsMixinBase):
    put_push: Callable[[list[Any]], None]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pubsub = 0  # Count of subscriptions, of every kind
        self._shard_pubsub = 0  # How many of those are in the server's separate registry of shard channels

    def _count_subscription(self, subscribers: dict[bytes, Any], change: int) -> None:
        self._pubsub += change
        if subscribers is self._server.ssubscribers:
            self._shard_pubsub += change

    def _confirm(self, mtype: bytes, channel: bytes | None, subscribers: dict[bytes, Any]) -> None:
        """Confirm a change of subscription, with the number left: of shard channels, or of channels and patterns."""
        is_shard = subscribers is self._server.ssubscribers
        count = self._shard_pubsub if is_shard else self._pubsub - self._shard_pubsub
        if channel is None and self._server.server_type == "dragonfly":
            count = 0  # whatever other subscriptions there are
        self.put_push([mtype, channel, count])

    def _subscribe(self, channels: Iterable[bytes], subscribers: dict[bytes, Any], mtype: bytes) -> NoResponse:
        for channel in channels:
            subs = subscribers[channel]
            if self not in subs:
                subs.add(self)
                self._count_subscription(subscribers, 1)
            self._confirm(mtype, channel, subscribers)
        return NoResponse()

    def _unsubscribe(self, channels: Iterable[bytes], subscribers: dict[bytes, Any], mtype: bytes) -> NoResponse:
        if not channels:
            channels = []
            for channel, subs in subscribers.items():
                if self in subs:
                    channels.append(channel)
            if not channels:
                # There is a confirmation even if there was nothing to unsubscribe from.
                self._confirm(mtype, None, subscribers)
        for channel in channels:
            subs = subscribers.get(channel, set())
            if self in subs:
                subs.remove(self)
                if not subs:
                    del subscribers[channel]
                self._count_subscription(subscribers, -1)
            self._confirm(mtype, channel, subscribers)
        return NoResponse()

    def _numsub(self, subscribers: dict[bytes, Any], *channels: bytes) -> list[Any]:
        tuples_list = [(ch, len(subscribers.get(ch, []))) for ch in channels]
        return [item for sublist in tuples_list for item in sublist]

    @property
    def _shard_subscribers(self) -> dict[bytes, Any]:
        """The registry SSUBSCRIBE/SPUBLISH work against.

        Outside cluster mode dragonfly keeps a single channel namespace, so a sharded subscription lands in the same
        place as a plain one: SPUBLISH then reaches plain subscribers and PUBLISH reaches sharded ones. Only the message
        type differs, and that is decided by the publishing command.
        """
        if self._server.server_type == "dragonfly":
            return self._server.subscribers
        return self._server.ssubscribers

    @command((bytes,), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def psubscribe(self, *patterns: bytes) -> NoResponse:
        return self._subscribe(patterns, self._server.psubscribers, b"psubscribe")

    @command((bytes,), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def subscribe(self, *channels: bytes) -> NoResponse:
        return self._subscribe(channels, self._server.subscribers, b"subscribe")

    @command((bytes,), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def ssubscribe(self, *channels: bytes) -> NoResponse:
        return self._subscribe(channels, self._shard_subscribers, b"ssubscribe")

    @command((), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def punsubscribe(self, *patterns: bytes) -> NoResponse:
        return self._unsubscribe(patterns, self._server.psubscribers, b"punsubscribe")

    @command((), (bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def unsubscribe(self, *channels: bytes) -> NoResponse:
        return self._unsubscribe(channels, self._server.subscribers, b"unsubscribe")

    @command(fixed=(), repeat=(bytes,), flags=msgs.FLAG_NO_SCRIPT)
    def sunsubscribe(self, *channels: bytes) -> NoResponse:
        # Dragonfly confirms SUNSUBSCRIBE with a plain "unsubscribe" message, even though it answers SSUBSCRIBE with
        # "ssubscribe".
        reply = b"unsubscribe" if self._server.server_type == "dragonfly" else b"sunsubscribe"
        return self._unsubscribe(channels, self._shard_subscribers, reply)

    @command((bytes, bytes))
    def publish(self, channel: bytes, message: bytes) -> int:
        receivers = 0
        msg = [b"message", channel, message]
        subs: Iterable[Any] = self._server.subscribers.get(channel, set())
        for sock in subs:
            sock.put_push(msg)
            receivers += 1
        for pattern, socks in self._server.psubscribers.items():
            regex = compile_pattern(pattern)
            if regex.match(channel):
                msg = [b"pmessage", pattern, channel, message]
                for sock in socks:
                    sock.put_push(msg)
                    receivers += 1
        return receivers

    @command((bytes, bytes))
    def spublish(self, channel: bytes, message: bytes) -> int:
        receivers = 0
        msg = [b"smessage", channel, message]
        subs: Iterable[Any] = self._shard_subscribers.get(channel, set())
        for sock in subs:
            sock.put_push(msg)
            receivers += 1
        for pattern, socks in self._server.psubscribers.items():
            regex = compile_pattern(pattern)
            if regex.match(channel):
                msg = [b"pmessage", pattern, channel, message]
                for sock in socks:
                    sock.put_push(msg)
                    receivers += 1
        return receivers

    @command(name="PUBSUB NUMPAT", fixed=(), repeat=())
    def pubsub_numpat(self, *_: Any) -> int:
        return len(self._server.psubscribers)

    def _check_shard_introspection_supported(self, subcommand: str) -> None:
        """Dragonfly rejects the sharded pub/sub introspection subcommands outside cluster mode.

        SSUBSCRIBE/SPUBLISH themselves work, only PUBSUB SHARDCHANNELS/SHARDNUMSUB are refused.
        """
        if self._server.server_type == "dragonfly":
            raise SimpleError(DRAGONFLY_NON_CLUSTER_MSG.format(subcommand))

    def _channels(self, subscribers_dict: dict[bytes, Any], *patterns: bytes) -> list[bytes]:
        channels = list(subscribers_dict.keys())
        if len(patterns) > 0:
            regex = compile_pattern(patterns[0])
            channels = [ch for ch in channels if regex.match(ch)]
        return channels

    @command(name="PUBSUB CHANNELS", fixed=(), repeat=(bytes,))
    def pubsub_channels(self, *args: bytes) -> list[bytes]:
        return self._channels(self._server.subscribers, *args)

    @command(name="PUBSUB SHARDCHANNELS", fixed=(), repeat=(bytes,))
    def pubsub_shardchannels(self, *args: bytes) -> list[bytes]:
        self._check_shard_introspection_supported("SHARDCHANNELS")
        return self._channels(self._shard_subscribers, *args)

    @command(name="PUBSUB NUMSUB", fixed=(), repeat=(bytes,))
    def pubsub_numsub(self, *args: bytes) -> list[Any]:
        return self._numsub(self._server.subscribers, *args)

    @command(name="PUBSUB SHARDNUMSUB", fixed=(), repeat=(bytes,))
    def pubsub_shardnumsub(self, *args: bytes) -> list[Any]:
        self._check_shard_introspection_supported("SHARDNUMSUB")
        return self._numsub(self._shard_subscribers, *args)

    @command(name="PUBSUB", fixed=())
    def pubsub(self, *args: Any) -> None:
        raise SimpleError(msgs.WRONG_ARGS_MSG6.format("pubsub"))

    @command(name="PUBSUB HELP", fixed=())
    def pubsub_help(self, *args: Any) -> list[bytes]:
        if self._server.server_type == "dragonfly":
            # Dragonfly ships its own help text, indented with tabs rather than spaces.
            help_strings = [
                "PUBSUB <subcommand> [<arg> [value] [opt] ...]. Subcommands are:",
                "CHANNELS [<pattern>]",
                "\tReturn the currently active channels matching a <pattern> (default: '*').",
                "NUMPAT",
                "\tReturn number of subscriptions to patterns.",
                "NUMSUB [<channel> <channel...>]",
                "\tReturns the number of subscribers for the specified channels, excluding",
                "\tpattern subscriptions.",
                "SHARDCHANNELS [pattern]",
                "\tReturns a list of active shard channels, optionally matching the specified pattern ",
                "(default: '*').",
                "SHARDNUMSUB [<channel> <channel...>]",
                "\tReturns the number of subscribers for the specified shard channels, excluding",
                "\tpattern subscriptions.",
                "HELP",
                "\tPrints this help.",
            ]
        elif self.version >= (7,):
            help_strings = [
                "PUBSUB <subcommand> [<arg> [value] [opt] ...]. Subcommands are:",
                "CHANNELS [<pattern>]",
                "    Return the currently active channels matching a <pattern> (default: '*').",
                "NUMPAT",
                "    Return number of subscriptions to patterns.",
                "NUMSUB [<channel> ...]",
                "    Return the number of subscribers for the specified channels, excluding",
                "    pattern subscriptions(default: no channels).",
                "SHARDCHANNELS [<pattern>]",
                "    Return the currently active shard level channels matching a <pattern> (default: '*').",
                "SHARDNUMSUB [<shardchannel> ...]",
                "    Return the number of subscribers for the specified shard level channel(s)",
                "HELP",
                ("    Prints this help." if self.version < (7, 1) else "    Print this help."),
            ]
        else:
            help_strings = [
                "PUBSUB <subcommand> [<arg> [value] [opt] ...]. Subcommands are:",
                "CHANNELS [<pattern>]",
                "    Return the currently active channels matching a <pattern> (default: '*').",
                "NUMPAT",
                "    Return number of subscriptions to patterns.",
                "NUMSUB [<channel> ...]",
                "    Return the number of subscribers for the specified channels, excluding",
                "    pattern subscriptions(default: no channels).",
                "HELP",
                "    Prints this help.",
            ]
        return [s.encode() for s in help_strings]
