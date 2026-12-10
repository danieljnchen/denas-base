# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from types import MappingProxyType
from typing import ClassVar

from ..const import ACCOUNT_NAME_SK_PREFIX, ACCOUNT_SK_PREFIX
from .base import BaseObject
from .enums import AccountStatus, AccountType


class Account(BaseObject):
    """An Account: a place amounts are recorded.

    Keyed by its id, so renaming or moving it rewrites nothing that refers to
    it; Transactions and Recurring Rules hold account ids. Its name under its
    parent is claimed by an AccountNameMarker.

    parent_id is None for the five top-level Accounts, which can't be
    renamed, moved, closed or deleted.

    account_type is the Account's type (the docs' "type"; the row attribute
    "type" is already the row's class tag). It is inherited from the
    top-level Account and never changes.

    balance is the sum of this Account's own lines only, in its natural sign.
    A parent's stored balance never includes its children's; a reader adds
    them up (see total). It may be negative.

    The counters exist so that tree rules can be write conditions rather than
    reads:
    * num_lines: lines on ACTIVE Transactions naming this Account. Deleting
      needs it to be 0.
    * num_children: children that aren't DELETED. Deleting needs it to be 0.
    * num_open_children: children that are OPEN. Closing needs it to be 0.

    balance and the counters are maintained as side effects, so they move
    updated_at but never version.

    path and total are transient: computed when the Account is read, never
    stored. path is the names from the top joined with ":". total is balance
    plus every descendant's balance, added up from the Ledger's Account rows
    at read time. Both are None where a response doesn't compute them (total
    is only computed by reads).
    """
    KEY_ATTRS: ClassVar[MappingProxyType] = MappingProxyType({
        "PK": "LEDGER#{ledger_id}",
        "SK": ACCOUNT_SK_PREFIX + "{account_id}",
    })
    TRANSIENT_ATTRS: ClassVar[frozenset] = frozenset({"path", "total"})

    PK: str | None = None
    SK: str | None = None
    type_version: str = "0.0.1"

    ledger_id: str
    account_id: str
    parent_id: str | None
    name: str
    account_type: AccountType
    status: AccountStatus = AccountStatus.OPEN
    description: str | None = None
    balance: int = 0
    num_lines: int = 0
    num_children: int = 0
    num_open_children: int = 0

    path: str | None = None
    total: int | None = None

    @property
    def is_top_level(self):
        return self.parent_id is None


class AccountNameMarker(BaseObject):
    """Claims an Account's name under its parent.

    Writing a marker only if it doesn't exist is what keeps sibling names
    unique; a path resolves one marker at a time from ROOT. name_key is the
    case-folded name (util.account_name_key), so uniqueness and path lookups
    ignore case. Top-level Accounts use ROOT as parent_id here.

    A DELETED Account has no marker, so its name is free and it doesn't
    resolve by path. Rename and move swap markers in the same DynamoDB
    transaction as the Account write, so a name is never briefly unclaimed or
    claimed twice.

    Markers are an index of the live Accounts, so dumps leave them out and a
    restore must rebuild them from the live Accounts (see
    LedgerMixin.dump_ledger).
    """
    KEY_ATTRS: ClassVar[MappingProxyType] = MappingProxyType({
        "PK": "LEDGER#{ledger_id}",
        "SK": ACCOUNT_NAME_SK_PREFIX + "{parent_id}#{name_key}",
    })

    PK: str | None = None
    SK: str | None = None
    type_version: str = "0.0.1"

    ledger_id: str
    parent_id: str
    name_key: str
    account_id: str
