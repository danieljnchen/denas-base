# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from enum import StrEnum


class AccountType(StrEnum):
    """The five Account types, one per top-level Account.

    An Account always has its top-level Account's type, so it is inherited at
    creation, never chosen, and never changes; a move stays within one type.
    """

    ASSET = "ASSET"
    LIABILITY = "LIABILITY"
    EQUITY = "EQUITY"
    INCOME = "INCOME"
    EXPENSE = "EXPENSE"

    @property
    def equation_sign(self):
        """+1 or -1: this type's side of the accounting equation.

        Every amount is in its Account's natural sign, so the equation

            change in assets = change in equity + change in income
                               + change in liabilities - change in expenses

        rearranges to: sum(ASSET, EXPENSE) - sum(LIABILITY, EQUITY, INCOME)
        = 0. A Transaction balances when the signed sum of its lines is 0.
        """
        if self in (AccountType.ASSET, AccountType.EXPENSE):
            return 1
        return -1

    @property
    def must_be_zero_to_close(self):
        """Whether an Account of this type needs a zero balance to close.

        ASSET and LIABILITY Accounts are real-world accounts, so a balance
        left on one means a transaction is missing. INCOME, EQUITY and EXPENSE
        balances are lifetime totals (there is no year-end close), so any
        balance is normal.
        """
        return self in (AccountType.ASSET, AccountType.LIABILITY)


# The five top-level Accounts every Ledger is created with, in display order.
TOP_LEVEL_ACCOUNTS = {
    AccountType.ASSET: "Assets",
    AccountType.LIABILITY: "Liabilities",
    AccountType.EQUITY: "Equity",
    AccountType.INCOME: "Income",
    AccountType.EXPENSE: "Expenses",
}


class AccountStatus(StrEnum):
    """Account states.

    OPEN accepts new lines. CLOSED keeps its balance and lines but its
    balance can no longer change; it may be reopened. DELETED is a tombstone:
    final, nameless (its name marker is gone) and unusable.
    """

    OPEN = "OPEN"
    CLOSED = "CLOSED"
    DELETED = "DELETED"


class TxnSource(StrEnum):
    """Where a Transaction came from. Callers may create MANUAL and PLAID;
    only a Recurring Rule creates RECURRING."""

    MANUAL = "MANUAL"
    RECURRING = "RECURRING"
    PLAID = "PLAID"


class TxnStatus(StrEnum):
    """ACTIVE, or DELETED: a tombstone whose lines have been reversed out of
    the balances and which drops out of every listing."""

    ACTIVE = "ACTIVE"
    DELETED = "DELETED"


class RuleStatus(StrEnum):
    """Recurring Rule states.

    ACTIVE creates Transactions on schedule. FAILED could not create an
    occurrence; only DENAS sets it, and a caller retries it. ENDED is final.
    There is no PAUSED and no DELETED: a Rule goes away only with its Ledger.
    """

    ACTIVE = "ACTIVE"
    FAILED = "FAILED"
    ENDED = "ENDED"
