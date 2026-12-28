from __future__ import annotations

import fnmatch
import hashlib
from typing import TYPE_CHECKING

from fakeredis import _msgs as msgs

from .._helpers import SimpleError, current_time
from ._client_info import ClientInfo
from ._command_info import CommandInfo, get_command_info, get_commands_by_category

if TYPE_CHECKING:
    from fakeredis._commands import Signature

# The commands whose channels are checked. Leaving a channel, or asking about it, takes no permission.
_CHANNEL_COMMANDS = frozenset(("publish", "spublish", "subscribe", "ssubscribe", "psubscribe"))


class Selector:
    def __init__(self, command: bytes, allowed: bool, keys: bytes, channels: bytes) -> None:
        self.command: bytes = command
        self.allowed: bool = allowed
        self.keys: bytes = keys
        self.channels: bytes = channels

    def as_array(self) -> list[bytes]:
        return [b"+" if self.allowed else b"-", self.command, b"keys", self.keys, b"channels", self.channels]

    @classmethod
    def from_bytes(cls, data: bytes) -> Selector:
        keys = b""
        channels = b""
        command = b""
        allowed = False
        data_parts = data.split(b" ")
        for item in data_parts:
            if item.startswith(b"&"):  # channels
                channels = item
                continue
            if item.startswith(b"%RW"):  # keys
                item = item[3:]
            key = item
            if key.startswith(b"%"):
                key = key[2:]
            if key.startswith(b"~"):
                keys = item
                continue
            # command
            if item[0] == ord("+") or item[0] == ord("-"):
                command = item[1:]
                allowed = item[0] == ord("+")

        return cls(command, allowed, keys, channels)


class UserAccessControlList:
    def __init__(self, enabled: bool = True, nopass: bool = False):
        self._passwords: set[bytes] = set()
        self.enabled: bool = enabled
        self._nopass: bool = nopass
        self._key_patterns: set[bytes] = set()
        self._channel_patterns: set[bytes] = set()
        self._commands: dict[bytes, bool] = {b"@all": False}
        self._selectors: dict[bytes, Selector] = {}

    def reset(self) -> None:
        self.enabled = False
        self._nopass = False
        self._commands = {b"@all": False}
        self._passwords.clear()
        self._key_patterns.clear()
        self._channel_patterns.clear()
        self._selectors.clear()

    def unrestricted(self) -> bool:
        """Whether no rule of this user can refuse a command: every command is granted and none is revoked, on every
        key and every channel. This is what the default user looks like, so it lets the per-command check skip the
        command lookup and the pattern matching.
        """
        return (
            self._commands.get(b"@all", False)
            and b"*" in self._key_patterns
            and b"*" in self._channel_patterns
            and all(self._commands.values())
        )

    def command_allowed(self, command_info: CommandInfo) -> bool:
        """Whether the rules grant the command: they apply in the order they were given, so the last match decides."""
        if b"no_auth" in command_info.flags:  # AUTH, HELLO and RESET
            return True
        container = command_info.name.partition(b"|")[0]
        matching = {b"@all", container, command_info.name, *command_info.acl_categories}
        allowed = False
        for rule, enabled in self._commands.items():
            if rule in matching:
                allowed = enabled
        return allowed

    def keys_not_allowed(self, keys: list[bytes]) -> list[bytes]:
        return self._not_matching(keys, self._key_patterns)

    def channels_not_allowed(self, channels: list[bytes]) -> list[bytes]:
        return self._not_matching(channels, self._channel_patterns)

    @staticmethod
    def _not_matching(names: list[bytes], patterns: set[bytes]) -> list[bytes]:
        if len(patterns) == 0:
            return []
        return [name for name in names if not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)]

    def set_nopass(self) -> None:
        self._nopass = True
        self._passwords.clear()

    def check_password(self, password: bytes | None) -> bool:
        if not self.enabled:
            return False
        if self._nopass:
            return True
        if not password:
            return False
        password_hex = hashlib.sha256(password).hexdigest().encode()
        return password_hex in self._passwords

    def add_password_hex(self, password_hex: bytes) -> None:
        self._nopass = False
        self._passwords.add(password_hex)

    def add_password(self, password: bytes) -> None:
        self._nopass = False
        password_hex = hashlib.sha256(password).hexdigest().encode()
        self.add_password_hex(password_hex)

    def remove_password_hex(self, password_hex: bytes) -> None:
        self._passwords.discard(password_hex)

    def remove_password(self, password: bytes) -> None:
        password_hex = hashlib.sha256(password).hexdigest().encode()
        self.remove_password_hex(password_hex)

    def add_command_or_category(self, selector: bytes) -> None:
        enabled, rule = selector[:1] == b"+", selector[1:].lower()
        # A rule replaces the earlier ones it covers. It goes last even if it was there: see command_allowed.
        if rule == b"@all":
            self._commands.clear()
        elif rule[:1] == b"@":
            for command in get_commands_by_category(rule[1:]):
                self._commands.pop(command.replace(b" ", b"|"), None)
        else:
            for command in [command for command in self._commands if command.startswith(rule + b"|")]:
                del self._commands[command]
        self._commands.pop(rule, None)
        self._commands[rule] = enabled

    def add_key_pattern(self, key_pattern: bytes) -> None:
        self._key_patterns.add(key_pattern)

    def reset_key_patterns(self) -> None:
        self._key_patterns.clear()

    def reset_channels_patterns(self) -> None:
        self._channel_patterns.clear()

    def add_channel_pattern(self, channel_pattern: bytes) -> None:
        self._channel_patterns.add(channel_pattern)

    def add_selector(self, selector: bytes) -> None:
        parsed_selector = Selector.from_bytes(selector)
        self._selectors[parsed_selector.command] = parsed_selector

    def _get_selectors(self) -> list[dict[str, bytes]]:
        results: list[dict[str, bytes]] = []
        for command, selector in self._selectors.items():
            s: dict[str, bytes] = {
                "commands": b"-@all " + (b"+" if selector.allowed else b"-") + command,
                "keys": selector.keys,
                "channels": selector.channels,
            }
            results.append(s)
        return results

    def _get_commands(self) -> list[bytes]:
        res = []
        for command, enabled in self._commands.items():
            inc = b"+" if enabled else b"-"
            res.append(inc + command)
        return res

    def _get_key_patterns(self) -> list[bytes]:
        return [b"~" + key_pattern for key_pattern in self._key_patterns]

    def _get_channel_patterns(self) -> list[bytes]:
        return [b"&" + channel_pattern for channel_pattern in self._channel_patterns]

    def _get_flags(self) -> list[bytes]:
        flags: list[bytes] = []
        flags.append(b"on" if self.enabled else b"off")
        if self._nopass:
            flags.append(b"nopass")
        if b"*" in self._key_patterns:
            flags.append(b"allkeys")
        if b"*" in self._channel_patterns:
            flags.append(b"allchannels")
        return flags

    def as_array(self) -> list[bytes | list[bytes] | list[dict[str, bytes]]]:
        results: list[bytes | list[bytes] | list[dict[str, bytes]]] = []
        results.extend(
            [
                b"flags",
                self._get_flags(),
                b"passwords",
                list(self._passwords),
                b"commands",
                b" ".join(self._get_commands()),
                b"keys",
                b" ".join(self._get_key_patterns()),
                b"channels",
                b" ".join(self._get_channel_patterns()),
                b"selectors",
                self._get_selectors(),
            ]
        )
        return results

    def _get_selectors_for_rule(self) -> list[bytes]:
        results: list[bytes] = []
        for command, selector in self._selectors.items():
            s = b"-@all " + (b"+" if selector.allowed else b"-") + command
            channels = b"resetchannels" + ((b" " + selector.channels) if selector.channels != b"" else b"")
            results.append(b"(" + b" ".join([selector.keys, channels, s]) + b")")
        return results

    def as_rule(self) -> bytes:
        selectors = self._get_selectors_for_rule()
        channels = self._get_channel_patterns()
        if channels != [b"&*"]:
            channels = [b"resetchannels"] + channels
        rule_parts: list[bytes] = (
            self._get_flags()
            + [b"#" + password for password in self._passwords]
            + self._get_commands()
            + self._get_key_patterns()
            + channels
            + selectors
        )
        return b" ".join(rule_parts)


class AclLogRecord:
    def __init__(
        self,
        count: int,
        reason: bytes,
        context: bytes,
        _object: bytes,
        username: bytes,
        created_ts: int,
        updated_ts: int,
        client_info: bytes,
        entry_id: int,
    ):
        self.count: int = count
        self.reason: bytes = reason  # command, key, channel, or auth
        self.context: bytes = context  # toplevel, multi, lua, or module
        self.object: bytes = _object  # resource user couldn't access. AUTH when the reason is auth
        self.username: bytes = username
        self.created_ts: int = created_ts  # milliseconds
        self.updated_ts: int = updated_ts
        self.client_info: bytes = client_info
        self.entry_id: int = entry_id

    def as_dict(self) -> dict[str, bytes]:
        age_seconds = (current_time() - self.created_ts) / 1000
        res: dict[str, bytes] = {
            "count": str(self.count).encode(),
            "reason": self.reason,
            "context": self.context,
            "object": self.object,
            "username": self.username,
            "age-seconds": f"{age_seconds:.3f}".encode(),
            "client-info": self.client_info,
            "entry-id": str(self.entry_id).encode(),
            "timestamp-created": str(self.created_ts).encode(),
            "timestamp-last-updated": str(self.updated_ts).encode(),
        }
        return res


class AccessControlList:
    def __init__(self) -> None:
        default_user_acl = UserAccessControlList(nopass=True)
        default_user_acl.add_key_pattern(b"*")
        default_user_acl.add_channel_pattern(b"*")
        default_user_acl.add_command_or_category(b"+@all")
        self._user_acl: dict[bytes, UserAccessControlList] = {b"default": default_user_acl}
        self._log: list[AclLogRecord] = []

    def get_users(self) -> list[bytes]:
        return list(self._user_acl.keys())

    def get_user_acl(self, username: bytes) -> UserAccessControlList:
        return self._user_acl.setdefault(username, UserAccessControlList())

    def as_rules(self) -> list[bytes]:
        res: list[bytes] = []
        for username, user_acl in self._user_acl.items():
            rule_str = b"user " + username + b" " + user_acl.as_rule()
            res.append(rule_str)
        return res

    def del_user(self, username: bytes) -> bool:
        """Remove a user, and return whether there was one."""
        return self._user_acl.pop(username, None) is not None

    def reset_log(self) -> None:
        self._log.clear()

    def log(self, count: int) -> list[dict[str, bytes]]:
        if count > len(self._log) or count < 0:
            count = 0
        res = [x.as_dict() for x in self._log[-count:]]
        res.reverse()
        return res

    def add_log_record(
        self,
        reason: bytes,
        context: bytes,
        _object: bytes,
        username: bytes,
        client_info: bytes,
    ) -> None:
        if len(self._log) > 0:
            last_entry = self._log[-1]
            if (
                last_entry.reason == reason
                and last_entry.context == context
                and last_entry.object == _object
                and last_entry.username == username
            ):
                last_entry.count += 1
                last_entry.updated_ts = current_time()
                return
        entry = AclLogRecord(
            1, reason, context, _object, username, current_time(), current_time(), client_info, len(self._log) + 1
        )
        self._log.append(entry)

    def validate_command(self, username: bytes, client_info: ClientInfo, sig: Signature, args: list[bytes]) -> None:
        """Raise if `username` may not run the command `sig` with `args`.

        `client_info` is only rendered when a denial is logged: doing it for every command costs more than the check.
        """
        if username not in self._user_acl:
            return
        if sig.name == "auth":
            # auth command is always allowed
            return
        user_acl = self._user_acl[username]
        if not user_acl.enabled:
            raise SimpleError("User disabled")
        if user_acl.unrestricted():
            return
        command_info = get_command_info(sig.name.encode())
        if command_info is None:
            return
        if not user_acl.command_allowed(command_info):
            self.add_log_record(b"command", b"toplevel", command_info.name, username, client_info.as_bytes())
            raise SimpleError(msgs.NO_PERMISSION_ERROR.format(username.decode(), command_info.name.decode()))
        keys_not_allowed = user_acl.keys_not_allowed(sig.keys(args))
        if len(keys_not_allowed) > 0:
            self.add_log_record(b"key", b"toplevel", keys_not_allowed[0], username, client_info.as_bytes())
            raise SimpleError(msgs.NO_PERMISSION_KEY_ERROR)
        if sig.name in _CHANNEL_COMMANDS:
            channels = args[:1] if sig.name in ("publish", "spublish") else args
            channels_not_allowed = user_acl.channels_not_allowed(channels)
            if len(channels_not_allowed) > 0:
                self.add_log_record(b"channel", b"toplevel", channels_not_allowed[0], username, client_info.as_bytes())
                raise SimpleError(msgs.NO_PERMISSION_CHANNEL_ERROR)

    def check_password(self, username: bytes, password: bytes) -> bool:
        """Whether `username` exists and can log in with `password`."""
        user_acl = self._user_acl.get(username)
        return user_acl is not None and user_acl.check_password(password)
