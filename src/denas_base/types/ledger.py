# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from types import MappingProxyType
from typing import ClassVar

from ..const import LEDGER_SK
from .base import BaseObject


class LedgerInfo(BaseObject):
    """A Ledger: one complete set of books, in one currency.

    ledger_id is caller-supplied, so create_ledger conditions on the key being
    free and reports a clash rather than retrying into a new id;
    util.validate_ledger_id keeps a "#" out of it. Its row sorts first in the
    Ledger's partition (100#INFO), and goes last when the Ledger is deleted,
    so the id stays taken until everything in it is gone.

    currency and decimals never change after creation: changing decimals would
    change what every stored amount means.

    Indexed into GSI1 under one constant partition so every Ledger is
    enumerable with one query.
    """
    KEY_ATTRS: ClassVar[MappingProxyType] = MappingProxyType({
        "PK": "LEDGER#{ledger_id}",
        "SK": LEDGER_SK,
        "GSI1PK": "LEDGERS",
        "GSI1SK": "LEDGER#{ledger_id}",
    })

    PK: str | None = None
    SK: str | None = None
    GSI1PK: str | None = None
    GSI1SK: str | None = None
    type_version: str = "0.0.1"

    ledger_id: str
    name: str
    description: str
    currency: str
    decimals: int
