# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from .account import Account, AccountNameMarker
from .enums import (
    TOP_LEVEL_ACCOUNTS,
    AccountStatus,
    AccountType,
    RuleStatus,
    TxnSource,
    TxnStatus,
)
from .ledger import LedgerInfo
from .rule import RecurringRule, RuleTemplate
from .transaction import (
    HistoryEntry,
    Transaction,
    TxnLine,
    decode_history,
    encode_history,
)

# Every row type, by the class name stored in its `type` attribute.
CLASS_MAP = {
    "Account": Account,
    "AccountNameMarker": AccountNameMarker,
    "LedgerInfo": LedgerInfo,
    "RecurringRule": RecurringRule,
    "Transaction": Transaction,
}

# Spelled out so type checkers and editors can resolve what this package
# exports. The test suite asserts it agrees with CLASS_MAP.
__all__ = [
    "CLASS_MAP",
    "TOP_LEVEL_ACCOUNTS",
    "Account",
    "AccountNameMarker",
    "AccountStatus",
    "AccountType",
    "HistoryEntry",
    "LedgerInfo",
    "RecurringRule",
    "RuleStatus",
    "RuleTemplate",
    "Transaction",
    "TxnLine",
    "TxnSource",
    "TxnStatus",
    "decode_history",
    "encode_history",
]
