# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import gzip
from types import MappingProxyType
from typing import ClassVar

import msgspec

from ..const import TXN_SK_PREFIX
from ..errors import DDBInternalError
from .base import BaseObject
from .enums import TxnSource, TxnStatus


class TxnLine(msgspec.Struct, kw_only=True):
    """One line of a Transaction: an amount on one Account.

    amount is an integer in the Ledger's smallest unit, in the Account's
    natural sign. cleared means the bank agrees with it. There is no per-line
    memo.

    path is transient, like Account.path: the Account's current path, filled
    in by the reads and writes that return the line, and None if the Account
    is DELETED. It is UNSET (and so left out of every encoding) until filled
    in, and never stored: the rows holding lines drop it in
    storage_builtins(), and history snapshots drop it too, so a later rename
    or move can't leave a stale path behind. The account is always
    account_id.
    """

    account_id: str
    path: str | None | msgspec.UnsetType = msgspec.UNSET
    amount: int
    cleared: bool = False


def drop_line_paths(lines):
    """Builtin lines (dicts) without their transient path, as stored."""
    return [{k: v for k, v in line.items() if k != "path"} for line in lines]


class HistoryEntry(msgspec.Struct, kw_only=True, omit_defaults=True):
    """One write in a Transaction's history.

    transaction is the whole Transaction after the write (public fields, no
    history and no keys), so any past version reads whole with no diffing.
    The first entry is the create. A delete's entry has deleted=True and no
    transaction, since nothing in it changed but its Status.
    """

    at: str
    creator: str
    version: int
    transaction: dict | None = None
    deleted: bool = False


_HISTORY_ENCODER = msgspec.json.Encoder()
_HISTORY_DECODER = msgspec.json.Decoder(list[HistoryEntry])


def encode_history(entries):
    """Gzipped JSON of a list of HistoryEntry."""
    return gzip.compress(_HISTORY_ENCODER.encode(entries))


def decode_history(blob):
    """The list of HistoryEntry a gzipped history blob holds."""
    return _HISTORY_DECODER.decode(gzip.decompress(blob))


class Transaction(BaseObject):
    """A Transaction: one financial event, and the source of truth for its
    lines.

    txn_id is a UUIDv7 DENAS generates; a caller never supplies one.
    txn_date is a plain calendar date, "YYYY-MM-DD", with no time or zone.

    rule_id is set if and only if source is RECURRING.

    Indexed while ACTIVE into GSI1 by date (the Ledger's listing), and while
    ACTIVE and needs_review into GSI2 (the review queue). A DELETED
    Transaction carries neither, so it drops out of both.

    history is gzipped JSON (see HistoryEntry), stored binary on the row and
    left compressed in dumps; history_entries() decodes it. The indexes
    project every attribute, but listings drop history, so a Transaction
    read from a listing has history None. get_transaction(history=True)
    returns it decoded, a list of HistoryEntry, so it reads as a list; that
    form is for callers only and is refused by storage_builtins. DynamoDB's 400 KB item cap means a Transaction
    edited thousands of times would be refused; that is accepted.
    """
    KEY_ATTRS: ClassVar[MappingProxyType] = MappingProxyType({
        "PK": "LEDGER#{ledger_id}",
        "SK": TXN_SK_PREFIX + "{txn_id}",
        "GSI1PK": "LEDGERTXNDATE#{ledger_id}",
        "GSI1SK": "TXNDATE#{txn_date}#TXN#{txn_id}",
        "GSI2PK": "LEDGERREVIEW#{ledger_id}",
        "GSI2SK": "TXNDATE#{txn_date}#TXN#{txn_id}",
    })

    PK: str | None = None
    SK: str | None = None
    GSI1PK: str | None = None
    GSI1SK: str | None = None
    GSI2PK: str | None = None
    GSI2SK: str | None = None
    type_version: str = "0.0.1"

    ledger_id: str
    txn_id: str
    txn_date: str
    lines: list[TxnLine]
    source: TxnSource = TxnSource.MANUAL
    rule_id: str | None = None
    status: TxnStatus = TxnStatus.ACTIVE
    needs_review: bool = False
    payee: str | None = None
    memo: str | None = None
    tags: list[str] = msgspec.field(default_factory=list)
    history: bytes | list[HistoryEntry] | None = None

    def index_membership(self):
        if self.status != TxnStatus.ACTIVE:
            return set()
        if self.needs_review:
            return {"GSI1", "GSI2"}
        return {"GSI1"}

    @property
    def is_active(self):
        return self.status == TxnStatus.ACTIVE

    def storage_builtins(self):
        if isinstance(self.history, list):
            # Decoded for a caller, with paths in it; never written back.
            raise DDBInternalError(
                "A Transaction with decoded history can't be stored")
        builtins = super().storage_builtins()
        builtins["lines"] = drop_line_paths(builtins["lines"])
        return builtins

    def history_entries(self):
        """The decoded history, oldest first, or None if not loaded."""
        if self.history is None or isinstance(self.history, list):
            return self.history
        return decode_history(self.history)

    def snapshot(self):
        """The whole Transaction as a history entry records it, without the
        lines' transient paths."""
        snap = {k: v for k, v in self.public_dict().items() if k != "history"}
        snap["lines"] = drop_line_paths(snap["lines"])
        return snap
