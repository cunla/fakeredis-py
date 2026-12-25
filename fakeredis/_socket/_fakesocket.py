from __future__ import annotations

from typing import Any

from fakeredis._core import FakeServer
from fakeredis._socket._base import BaseFakeSocket
from fakeredis.commands_mixins import (
    AclCommandsMixin,
    ArrayCommandsMixin,
    BitmapCommandsMixin,
    ConnectionCommandsMixin,
    GenericCommandsMixin,
    GeoCommandsMixin,
    HashCommandsMixin,
    ListCommandsMixin,
    ObjectCommandsMixin,
    PubSubCommandsMixin,
    ScriptingCommandsMixin,
    ServerCommandsMixin,
    SetCommandsMixin,
    SortedSetCommandsMixin,
    StreamsCommandsMixin,
    StringCommandsMixin,
    TransactionsCommandsMixin,
)
from fakeredis.commands_mixins.server_specific_commands import DragonflyCommandsMixin
from fakeredis.commands_mixins.stack import (
    BFCommandsMixin,
    CFCommandsMixin,
    CMSCommandsMixin,
    JSONCommandsMixin,
    TDigestCommandsMixin,
    TimeSeriesCommandsMixin,
    TopkCommandsMixin,
    VectorSetCommandsMixin,
)


class FakeSocket(
    BaseFakeSocket,
    ArrayCommandsMixin,
    GenericCommandsMixin,
    ScriptingCommandsMixin,
    HashCommandsMixin,
    ConnectionCommandsMixin,
    ListCommandsMixin,
    ObjectCommandsMixin,
    ServerCommandsMixin,
    StringCommandsMixin,
    TransactionsCommandsMixin,
    PubSubCommandsMixin,
    SetCommandsMixin,
    BitmapCommandsMixin,
    SortedSetCommandsMixin,
    StreamsCommandsMixin,
    JSONCommandsMixin,
    GeoCommandsMixin,
    BFCommandsMixin,
    CFCommandsMixin,
    CMSCommandsMixin,
    TopkCommandsMixin,
    TDigestCommandsMixin,
    TimeSeriesCommandsMixin,
    DragonflyCommandsMixin,
    AclCommandsMixin,
    VectorSetCommandsMixin,
):
    def __init__(
        self,
        server: FakeServer,
        db: int,
        lua_modules: set[str] | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(server, db, *args, lua_modules=lua_modules, **kwargs)
