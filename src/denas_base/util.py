# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import base64
import datetime as dt
import functools
import json
import random
import re
import time
import unicodedata
import uuid
from decimal import Decimal

from .const import (
    ACCOUNT_NAME_SK_PREFIX,
    MAX_ABS_AMOUNT,
    MAX_CREATOR_LEN,
    MAX_CURRENCY_LEN,
    MAX_DECIMALS,
    MAX_DESCRIPTION_LEN,
    MAX_LEDGER_ID_LEN,
    MAX_MEMO_LEN,
    MAX_NAME_LEN,
    MAX_PAYEE_LEN,
    MAX_TAG_LEN,
    MAX_TAGS,
    TRANSACT_RETRY_ATTEMPTS,
    TRANSACT_RETRY_BASE_DELAY,
    TRANSACT_RETRY_MAX_DELAY,
)
from .errors import DDBArgsError, DDBTransactionConflictError


class _Unset:
    """Marks an update argument the caller left alone, so None can mean
    "clear it"."""

    def __repr__(self):
        return "UNSET"


UNSET = _Unset()

# Characters a caller-supplied ledger_id may use. Excludes "#", the separator
# every key is built on.
LEDGER_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")

# Control characters, refused in names and labels that are printed back.
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# DynamoDB's limit on a sort key, in UTF-8 bytes.
MAX_SORT_KEY_BYTES = 1024


def isotime(when=None, timespec="milliseconds"):
    """An ISO-8601 UTC timestamp, e.g. 2026-12-05T13:55:11.592Z."""
    if when is None:
        when = dt.datetime.now(tz=dt.UTC)

    return when.isoformat(timespec=timespec).replace("+00:00", "Z")


def utc_today():
    """Today's date in UTC.

    Every date DENAS computes is UTC: an occurrence is due once its date has
    begun in UTC.
    """
    return dt.datetime.now(tz=dt.UTC).date()


def cleanup_decimals(d):
    """Replace every Decimal in a structure with an int or a float.

    boto3's TypeDeserializer hands back Decimal for every N attribute, which
    msgspec will not convert to an int field. Returns a new structure.
    """
    if isinstance(d, Decimal):
        int_d = int(d)
        return int_d if d == int_d else float(d)

    if isinstance(d, dict):
        return {k: cleanup_decimals(v) for k, v in d.items()}

    if isinstance(d, list):
        return [cleanup_decimals(le) for le in d]

    return d


def gen_id():
    """A new UUIDv7 id, for Accounts, Transactions and Recurring Rules.

    UUIDv7 leads with a millisecond timestamp, so ids sort roughly in the
    order they were minted, and created_at can be read back out of one.
    """
    return str(uuid.uuid7())


def is_uuid7(value):
    """Whether value is a canonical UUIDv7 string."""
    if not isinstance(value, str):
        return False

    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False

    # str() round trip rejects braces, urn: prefixes and upper case, so an id
    # always composes the same key.
    return parsed.version == 7 and str(parsed) == value


def validate_id(value, *, what):
    """Validate a DENAS-generated id (UUIDv7) before it reaches a key.

    Raises:
        DDBArgsError: if value is not a canonical UUIDv7
    """
    if not is_uuid7(value):
        raise DDBArgsError(f"Invalid {what} id: {value!r}")


def _check_text(value, *, what, max_len, allow_empty=False,
                allow_control=False):
    if not isinstance(value, str):
        raise DDBArgsError(f"{what} must be a string")

    if not value and not allow_empty:
        raise DDBArgsError(f"{what} is empty")

    if len(value) > max_len:
        raise DDBArgsError(f"{what} too long (max {max_len})")

    if not allow_control and CONTROL_CHARS.search(value):
        raise DDBArgsError(f"{what} has control characters")


def validate_ledger_id(ledger_id):
    """Validate a caller-supplied ledger id: 1-64 of [A-Za-z0-9_-].

    It composes LEDGER#{ledger_id}, the partition key of everything in the
    Ledger, so a "#" would make keys ambiguous.

    Raises:
        DDBArgsError: if the id is invalid
    """
    if not isinstance(ledger_id, str):
        raise DDBArgsError("Ledger ID must be a string")

    if not ledger_id:
        raise DDBArgsError("Ledger ID is empty")

    if len(ledger_id) > MAX_LEDGER_ID_LEN:
        raise DDBArgsError("Ledger ID too long")

    # fullmatch, not a "$" anchored search: "$" also matches before a trailing
    # newline.
    if not LEDGER_ID_PATTERN.fullmatch(ledger_id):
        raise DDBArgsError("Ledger ID has invalid characters")


def validate_creator(creator):
    """Validate a caller-supplied creator.

    A creator is a label recording who or what made an entity or a
    Transaction write. DENAS has no user model, so it is never checked against
    the invoking IAM principal, and nothing is allowed or refused on the
    basis of it. Validation only keeps a sane value in the row. It never
    composes a key, so its characters are unconstrained.

    Raises:
        DDBArgsError: if the creator is not a string, is empty, or is longer
            than 256 characters
    """
    _check_text(creator, what="Creator", max_len=MAX_CREATOR_LEN,
                allow_control=True)


def validate_name(name, *, what="Name"):
    """Validate a Ledger or Recurring Rule name: 1-128 characters.

    Control characters are refused (not in the docs): names are printed back
    by the CLI.
    """
    _check_text(name, what=what, max_len=MAX_NAME_LEN)


def validate_description(description):
    """Validate a description: a string of at most 4,096 characters.

    May be empty. Newlines and tabs are allowed; it is free text.
    """
    _check_text(description, what="Description", max_len=MAX_DESCRIPTION_LEN,
                allow_empty=True, allow_control=True)


def account_name_key(name):
    """The form of an Account name that sibling uniqueness compares.

    Names are unique among siblings ignoring case. This uses Unicode case
    folding (str.casefold) rather than str.lower, on the NFC-normalized name:
    casefold is what Unicode defines for caseless matching, so "STRASSE" and
    "straße" collide, and NFC makes a precomposed "é" and "e" + combining
    accent collide too. Both make uniqueness stricter than lower() would,
    which is the conservative direction: a name that looks the same can't be
    claimed twice. The marker SK and path resolution both use this key, so a
    path resolves whatever case the caller types.
    """
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name)
                                 .casefold())


def validate_account_name(name):
    """Validate an Account name.

    Non-empty, at most 128 characters, and no ":" (the path separator) or "#"
    (the key separator). Also refused, as conservative choices the docs don't
    make: control characters, and leading or trailing whitespace, which would
    make two names that print the same differ.

    Raises:
        DDBArgsError: if the name is invalid
    """
    _check_text(name, what="Account name", max_len=MAX_NAME_LEN)

    if ":" in name or "#" in name:
        raise DDBArgsError("Account name must not contain ':' or '#'")

    if name != name.strip():
        raise DDBArgsError(
            "Account name must not start or end with whitespace")

    # The marker SK carries the folded name. Folding can lengthen a name, so
    # make sure the worst case still fits a sort key.
    sk = f"{ACCOUNT_NAME_SK_PREFIX}{'0' * 36}#{account_name_key(name)}"
    if len(sk.encode()) > MAX_SORT_KEY_BYTES:
        raise DDBArgsError("Account name too long")


def validate_currency(currency):
    """Validate a currency label, e.g. "USD": 1-16 characters, no spaces."""
    _check_text(currency, what="Currency", max_len=MAX_CURRENCY_LEN)

    if any(c.isspace() for c in currency):
        raise DDBArgsError("Currency must not contain whitespace")


def validate_decimals(decimals):
    """Validate a Ledger's decimals: an integer from 0 to 18."""
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise DDBArgsError("Decimals must be an integer")

    if not 0 <= decimals <= MAX_DECIMALS:
        raise DDBArgsError(f"Decimals must be between 0 and {MAX_DECIMALS}")


def validate_amount(amount):
    """Validate one line amount.

    An integer number of the Ledger's smallest unit, nonzero, and at most
    2**53 - 1 either way. Floats, Decimals and numeric strings are refused
    rather than rounded, even when integral: an amount that arrived as 12.0
    came from code that was doing float arithmetic on money.

    Raises:
        DDBArgsError: if amount is not a nonzero integer in range
    """
    # bool is an int subclass, and True would otherwise be an amount of 1.
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise DDBArgsError(f"Amount must be an integer: {amount!r}")

    if amount == 0:
        raise DDBArgsError("Amount must not be zero")

    if abs(amount) > MAX_ABS_AMOUNT:
        raise DDBArgsError("Amount too large")


def parse_date(value, *, what="Date"):
    """Coerce a calendar date to a datetime.date.

    Accepts a datetime.date (but not a datetime, which carries a time) or a
    "YYYY-MM-DD" string.

    Raises:
        DDBArgsError: if value is not a date
    """
    if isinstance(value, dt.datetime):
        raise DDBArgsError(f"{what} must be a date, not a datetime")

    if isinstance(value, dt.date):
        return value

    if isinstance(value, str) and len(value) == 10:
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            pass

    raise DDBArgsError(f"{what} must be a YYYY-MM-DD date: {value!r}")


def validate_payee(payee):
    if payee is not None:
        _check_text(payee, what="Payee", max_len=MAX_PAYEE_LEN)


def validate_memo(memo):
    if memo is not None:
        _check_text(memo, what="Memo", max_len=MAX_MEMO_LEN,
                    allow_empty=True, allow_control=True)


def validate_tags(tags):
    """Validate tags: a list of at most 20 non-empty strings of at most 64
    characters each. Duplicates are allowed and kept as given."""
    if not isinstance(tags, list):
        raise DDBArgsError("Tags must be a list")

    if len(tags) > MAX_TAGS:
        raise DDBArgsError(f"Too many tags (max {MAX_TAGS})")

    for tag in tags:
        _check_text(tag, what="Tag", max_len=MAX_TAG_LEN)


def validate_limit(limit):
    """Validate a page size: a positive integer."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise DDBArgsError("Limit must be a positive integer")


def encode_pagination_cursor(exclusive_start_key):
    """Encode a pagination cursor from a DynamoDB ExclusiveStartKey."""
    try:
        json_bytes = json.dumps(exclusive_start_key).encode()
        return base64.urlsafe_b64encode(json_bytes).decode().rstrip("=")
    except (TypeError, ValueError):
        raise DDBArgsError("Invalid exclusive start key")


def decode_pagination_cursor(cursor):
    """Decode a pagination cursor to a DynamoDB ExclusiveStartKey.

    A cursor round-trips through whatever client is paging, so it is
    untrusted: everything it can fail on is one DDBArgsError.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded).decode())
    except (TypeError, ValueError):
        raise DDBArgsError("Invalid pagination cursor")

    if not isinstance(decoded, dict) or not all(
            isinstance(k, str) and isinstance(v, dict)
            for k, v in decoded.items()):
        raise DDBArgsError("Invalid pagination cursor")

    return decoded


def retry_on_transaction_conflict(*, attempts=TRANSACT_RETRY_ATTEMPTS,
                                  base_delay=TRANSACT_RETRY_BASE_DELAY,
                                  max_delay=TRANSACT_RETRY_MAX_DELAY):
    """Retry the decorated call on DDBTransactionConflictError.

    Full-jitter exponential backoff. Only DDBTransactionConflictError is
    retried: DDBVersionConflictError means the caller's view is stale, so the
    same request would keep failing.
    """
    if attempts < 1:
        raise DDBArgsError("attempts must be at least 1")

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(attempts):
                try:
                    return func(*args, **kwargs)
                except DDBTransactionConflictError:
                    if attempt == attempts - 1:
                        raise

                    interval = min(max_delay, base_delay * (2 ** attempt))
                    time.sleep(random.uniform(0, interval))

        return wrapper

    return decorator
