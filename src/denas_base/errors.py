# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

class DDBError(Exception):
    """Base class for DDB Issues"""


class DDBInternalError(DDBError):
    """Raised for general service errors"""


class DDBCorruptedError(DDBInternalError):
    """Raised if data read from database is corrupted"""


class DDBMissingError(DDBError):
    """Raised when a requested item does not exist"""


class DDBExistsError(DDBError):
    """Raised when an item already exists.

    Also raised when an Account name is already taken among its siblings.
    """


class DDBArgsError(DDBError):
    """Raised on invalid arguments passed in.

    Covers every validation a request can fail before it is written: lengths,
    characters, amounts, the accounting equation, and the like.
    """


class DDBTransactionConflictError(DDBError):
    """Raised on transaction conflict.

    Transient contention. The same request may be retried unchanged; see
    util.retry_on_transaction_conflict.
    """


class DDBVersionConflictError(DDBError):
    """Raised when a write's version condition fails.

    The caller's view of the item is stale, so retrying the same request will
    fail again. The caller must re-read and reapply its change.
    """


class DDBTopLevelAccountError(DDBError):
    """Raised when an operation would rename, move, close or delete one of a
    Ledger's five top-level Accounts.
    """


class DDBAccountStatusError(DDBError):
    """Raised when an Account is not in the Status the operation needs.

    For example: a line on a CLOSED or DELETED Account, a new Account under a
    CLOSED parent, reopening an Account that is not CLOSED, or changing a
    line on a CLOSED Account in an edit.
    """


class DDBAccountNotEmptyError(DDBError):
    """Raised when an Account cannot be closed or deleted because of what it
    still holds.

    Closing: an open child, or for ASSET and LIABILITY a nonzero balance.
    Deleting: any lines or any non-DELETED children.
    """


class DDBAccountMoveError(DDBError):
    """Raised when a move would put an Account under itself or one of its
    descendants, into another top-level type, or too deep.
    """


class DDBTransactionStatusError(DDBError):
    """Raised when a Transaction is DELETED and the operation needs it ACTIVE.

    A delete that finds the Transaction already DELETED raises this too. A
    caller deleting only to make sure it is gone may treat that as success.
    """


class DDBRuleStatusError(DDBError):
    """Raised when a Recurring Rule is not in the Status the operation needs,
    such as retrying a Rule that is not FAILED or ending one that is ENDED.
    """


class ConditionFailed(Exception):
    """A cancelled DynamoDB transaction whose cancellation was one or more
    failed conditions, not contention.

    Internal: every public method maps it onto a DDBError. failed maps each
    failed entry's position in TransactItems to its pre-write item (None when
    the row did not exist), which is how a write tells "missing" from "in the
    wrong state". Positions are what DynamoDB reports, so callers keep their
    item order stable.
    """

    def __init__(self, failed):
        super().__init__(f"Condition failed at {sorted(failed)}")
        self.failed = failed
