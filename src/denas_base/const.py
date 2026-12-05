# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

# Bounded because ledger_id is caller-supplied and composes every key in the
# Ledger's partition. 64 leaves the composite keys far inside DynamoDB's
# limits.
MAX_LEDGER_ID_LEN = 64

# Bounded only to keep a row small. A creator never composes a key, so its
# characters are unconstrained; see util.validate_creator.
MAX_CREATOR_LEN = 256

# Display names: Ledgers, Accounts and Recurring Rules.
MAX_NAME_LEN = 128

# Free text bounds. MAX_DESCRIPTION_LEN is not in the checklist; it is the
# same bound as a memo, chosen so a Ledger or Account row stays small.
MAX_DESCRIPTION_LEN = 4096
MAX_PAYEE_LEN = 256
MAX_MEMO_LEN = 4096
MAX_TAGS = 20
MAX_TAG_LEN = 64

# A currency is a free-form label such as "USD". The bound is not in the
# docs; 16 is generous for any ISO 4217 code or ticker.
MAX_CURRENCY_LEN = 16

# decimals only says how to display and parse amounts. The bound is not in
# the docs; 18 covers every fiat currency and the common crypto ones.
MAX_DECIMALS = 18

# The largest absolute amount on one line. Not in the docs: chosen so every
# amount, and every balance a realistic Ledger reaches, is exactly
# representable as a JSON number by any consumer (2**53 - 1). DynamoDB would
# accept up to 38 digits.
MAX_ABS_AMOUNT = 2**53 - 1

# A Transaction's lines. 49 keeps an edit that moves every line to a
# different Account inside DynamoDB's 100-item transaction cap: 49 old
# Accounts + 49 new Accounts + the Transaction row = 99.
MIN_TXN_LINES = 2
MAX_TXN_LINES = 49

# Deepest an Account may sit, counting a top-level Account as depth 1. Not in
# the docs. A move condition-checks every ancestor of the new parent in one
# DynamoDB transaction, alongside up to five other items, so the chain must
# stay well inside the 100-item cap.
MAX_ACCOUNT_DEPTH = 32

# Interface catch-up cap per create_rule / retry_rule call; the daily job
# finishes the rest.
INTERFACE_CATCH_UP_LIMIT = 100

# The creator recorded on occurrences the daily job creates.
RECURRING_JOB_CREATOR = "denas-recurring"

# How many times a write that is fenced on what DENAS itself read (not on a
# caller's version) re-reads and retries before giving up with
# DDBVersionConflictError.
STALE_READ_RETRY_ATTEMPTS = 5

# How many passes delete_ledger makes over a partition before giving up
# because something keeps writing to it.
DELETE_LEDGER_MAX_PASSES = 10

# Full-jitter exponential backoff for TransactionConflict retries
TRANSACT_RETRY_ATTEMPTS = 5
TRANSACT_RETRY_BASE_DELAY = 0.05
TRANSACT_RETRY_MAX_DELAY = 1.0

# CancellationReasons code marking a transient transaction conflict
TRANSACT_CONFLICT_REASON = "TransactionConflict"
# Error code a single-item write raises when a transaction holds its item
TRANSACT_CONFLICT_CODE = "TransactionConflictException"
# CancellationReasons code marking a failed ConditionExpression
CONDITION_FAILED_REASON = "ConditionalCheckFailed"
# Error code a failed ConditionExpression raises outside a transaction
CONDITION_FAILED_CODE = "ConditionalCheckFailedException"

GSI1_INDEX_NAME = "GSI1"
GSI2_INDEX_NAME = "GSI2"

# The parent id top-level Accounts use in their name markers.
ROOT_PARENT_ID = "ROOT"

# Sort key prefixes, one three-digit group per row kind, so a partition query
# returns the Ledger first and then each kind together. See denas-docs
# backend/table.md.
LEDGER_SK = "100#INFO"
ACCOUNT_SK_PREFIX = "200#ACCOUNT#"
ACCOUNT_NAME_SK_PREFIX = "300#ACCOUNTNAME#"
RULE_SK_PREFIX = "400#RULE#"
TXN_SK_PREFIX = "500#TXN#"

# The attributes GSI1 and GSI2 project besides their keys. The indexes
# deliberately do not project a Transaction's history, which is the bulk of
# its row; see Transaction. denas-services defines the indexes with an
# INCLUDE projection of exactly these. A row read from an index therefore
# comes back without history, which Transaction allows.
INDEX_PROJECTED_ATTRS = (
    "type", "type_version", "created_at", "updated_at", "version", "creator",
    # Ledger
    "ledger_id", "name", "description", "currency", "decimals",
    # RecurringRule
    "rule_id", "rrule", "start_date", "end_date", "count", "template",
    "status", "next_date", "last_error",
    # Transaction
    "txn_id", "txn_date", "lines", "payee", "memo", "tags", "source",
    "needs_review",
)
