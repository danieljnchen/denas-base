# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import datetime as dt

import msgspec
from botocore.exceptions import BotoCoreError, ClientError

from ..const import (
    ACCOUNT_NAME_SK_PREFIX,
    ACCOUNT_SK_PREFIX,
    DELETE_LEDGER_MAX_PASSES,
    GSI1_INDEX_NAME,
    LEDGER_SK,
    ROOT_PARENT_ID,
    RULE_SK_PREFIX,
    TXN_SK_PREFIX,
)
from ..errors import (
    ConditionFailed,
    DDBArgsError,
    DDBExistsError,
    DDBInternalError,
    DDBMissingError,
    DDBVersionConflictError,
)
from ..types import (
    TOP_LEVEL_ACCOUNTS,
    Account,
    AccountNameMarker,
    LedgerInfo,
)
from ..util import (
    account_name_key,
    gen_id,
    isotime,
    retry_on_transaction_conflict,
    validate_creator,
    validate_currency,
    validate_decimals,
    validate_description,
    validate_ledger_id,
    validate_name,
)


class DeleteLedgerResult(msgspec.Struct, kw_only=True):
    """What delete_ledger removed, per row kind, across every pass."""

    ledger_id: str
    rules: int = 0
    transactions: int = 0
    name_markers: int = 0
    accounts: int = 0
    ledger: int = 0
    passes: int = 0


# delete_ledger's order, by sort key group. Rules go first so the daily job
# can't create a Transaction while the delete runs; the Ledger row goes last
# (separately) so an interrupted delete leaves the id taken.
_DELETE_ORDER = (
    ("rules", RULE_SK_PREFIX),
    ("transactions", TXN_SK_PREFIX),
    ("name_markers", ACCOUNT_NAME_SK_PREFIX),
    ("accounts", ACCOUNT_SK_PREFIX),
)


class LedgerMixin:
    """Ledger operations, dumps, and the operator-only delete_ledger."""

    def ledger_pk(self, ledger_id):
        return LedgerInfo.KEY_ATTRS["PK"].format(ledger_id=ledger_id)

    @retry_on_transaction_conflict()
    def create_ledger(self, *, ledger_id, name, description, currency,
                      decimals, creator):
        """Create a Ledger with its five top-level Accounts.

        One DynamoDB transaction: the Ledger row, the five top-level Accounts
        (Assets, Liabilities, Equity, Income, Expenses) and their ROOT name
        markers, each conditional on not existing. The id is the caller's, so
        a clash is reported rather than rerolled.

        Args:
            ledger_id (str): caller-supplied id, 1-64 of [A-Za-z0-9_-]
            name (str): display name, at most 128 characters
            description (str): description, may be empty
            currency (str): free-form label such as "USD"; immutable
            decimals (int): decimals used to display amounts; immutable
            creator (str): who or what is creating it

        Returns:
            tuple: (LedgerInfo, list[Account]) the Ledger and its top-level
                Accounts, in TOP_LEVEL_ACCOUNTS order

        Raises:
            DDBArgsError: if an argument is invalid
            DDBExistsError: if the ledger id is taken
            DDBTransactionConflictError: if every attempt conflicts
            DDBInternalError: internal database error
        """
        validate_ledger_id(ledger_id)
        validate_name(name)
        validate_description(description)
        validate_currency(currency)
        validate_decimals(decimals)
        validate_creator(creator)

        ledger = LedgerInfo(ledger_id=ledger_id, name=name,
                            description=description, currency=currency,
                            decimals=decimals, creator=creator)

        accounts = []
        items = [{"Put": self.put_entry(ledger)}]
        for account_type, account_name in TOP_LEVEL_ACCOUNTS.items():
            account = Account(ledger_id=ledger_id, account_id=gen_id(),
                              parent_id=None, name=account_name,
                              account_type=account_type, creator=creator,
                              created_at=ledger.created_at, path=account_name)
            marker = AccountNameMarker(ledger_id=ledger_id,
                                       parent_id=ROOT_PARENT_ID,
                                       name_key=account_name_key(account_name),
                                       account_id=account.account_id,
                                       creator=creator,
                                       created_at=ledger.created_at)
            accounts.append(account)
            items.append({"Put": self.put_entry(account)})
            items.append({"Put": self.put_entry(marker)})

        try:
            self.transact(items, what="ledger")
        except ConditionFailed as exc:
            # Every row shares the Ledger's partition, so any clash means the
            # id is in use (or still being deleted).
            raise DDBExistsError(f"Ledger exists: {ledger_id}") from exc

        for account in accounts:
            account.total = account.balance
        return ledger, accounts

    def get_ledger(self, *, ledger_id):
        """Load one Ledger.

        Raises:
            DDBArgsError: if ledger_id is invalid
            DDBMissingError: if the Ledger does not exist
        """
        validate_ledger_id(ledger_id)
        try:
            return self.get_row(PK=self.ledger_pk(ledger_id), SK=LEDGER_SK)
        except DDBMissingError as exc:
            raise DDBMissingError(f"Ledger not found: {ledger_id}") from exc

    def list_ledgers(self, *, limit=50, cursor=None):
        """One page of every Ledger, sorted by ledger_id.

        Returns:
            tuple: (list[LedgerInfo], str or None)
        """
        return self.run_query({
            "IndexName": GSI1_INDEX_NAME,
            "KeyConditionExpression": "#gsi1pk = :gsi1pk",
            "ExpressionAttributeNames": {"#gsi1pk": "GSI1PK"},
            "ExpressionAttributeValues": {
                ":gsi1pk": self.ts.serialize(LedgerInfo.KEY_ATTRS["GSI1PK"]),
            },
        }, cursor=cursor, limit=limit)

    @retry_on_transaction_conflict()
    def update_ledger(self, *, ledger_id, name=None, description=None,
                      version=None):
        """Update a Ledger's name, description, or both.

        currency and decimals can't be changed: changing decimals would change
        what every stored amount means.

        Raises:
            DDBArgsError: if nothing to update, or an argument is invalid
            DDBMissingError: if the Ledger does not exist
            DDBVersionConflictError: if version is set and did not match
        """
        validate_ledger_id(ledger_id)

        attrs = {}
        if name is not None:
            validate_name(name)
            attrs["name"] = name
        if description is not None:
            validate_description(description)
            attrs["description"] = description
        if not attrs:
            raise DDBArgsError("Ledger update needs a name or a description")

        conditions, values = [], {}
        if version is not None:
            conditions.append("#version = :expected_version")
            values[":expected_version"] = version

        update = self.update_entry(PK=self.ledger_pk(ledger_id), SK=LEDGER_SK,
                                   set_attrs=attrs, conditions=conditions,
                                   values=values, bump_version=True)
        try:
            return self.update_item(update, what="ledger")
        except ConditionFailed as exc:
            if exc.failed[0] is None:
                raise DDBMissingError(
                    f"Ledger not found: {ledger_id}") from exc
            raise DDBVersionConflictError(
                f"Ledger {ledger_id} changed since it was read") from exc

    # ------------------------------------------------------------------
    # Dumps
    # ------------------------------------------------------------------

    def dump_ledger(self, *, ledger_id, since=None, limit=None, cursor=None):
        """One page of everything in a Ledger changed at or after since,
        except Account name markers.

        Reads the Ledger's partition and filters on updated_at, so it returns
        every row except name markers, tombstones included (DELETED Accounts
        and Transactions keep their rows). Name markers are an index of the
        live Accounts: each Account that isn't DELETED has exactly one, under
        its parent (ROOT for a top-level Account) at its case-folded name, so
        a restore must rebuild them from the live Accounts.
        They are left out because a rename, move or delete removes the old
        marker outright, which a dump of changes since a time could never
        show. The query's filter drops them by their type attribute (a filter
        can't name a key attribute, but type isn't one), so they never leave
        DynamoDB.

        One DynamoDB query page per call, since a Lambda response is at most
        6 MB; a Transaction's history stays gzipped. DynamoDB applies the
        filter after the read, so a page can be short or empty while the
        cursor is not None: keep paging until it is.

        updated_at is stamped before a write commits, so a write stamped just
        before a dump began can commit just after it. Callers should ask for
        changes since a little before their last dump and keep the newest
        copy of each row by updated_at.

        Args:
            ledger_id (str): the Ledger
            since (str or datetime or None): ISO-8601 timestamp with a time
                zone, or an aware datetime; None dumps everything
            limit (int or None): DynamoDB page size (rows read, before the
                filter drops name markers and rows older than since)
            cursor (str or None): from the previous page

        Returns:
            tuple: (list[BaseObject], str or None)

        Raises:
            DDBArgsError: if ledger_id, since or cursor is invalid
        """
        validate_ledger_id(ledger_id)

        filters = ["#type <> :marker_type"]
        params = {
            "KeyConditionExpression": "#pk = :pk",
            # TYPE is a reserved word.
            "ExpressionAttributeNames": {"#pk": "PK", "#type": "type"},
            "ExpressionAttributeValues": {
                ":pk": self.ts.serialize(self.ledger_pk(ledger_id)),
                ":marker_type": self.ts.serialize(
                    AccountNameMarker.__struct_config__.tag),
            },
        }
        if since is not None:
            filters.append("#updated_at >= :since")
            params["ExpressionAttributeNames"]["#updated_at"] = "updated_at"
            params["ExpressionAttributeValues"][":since"] = self.ts.serialize(
                _normalize_since(since))
        params["FilterExpression"] = " AND ".join(filters)

        return self.run_query(params, cursor=cursor, limit=limit)

    # ------------------------------------------------------------------
    # Deletion (operator only)
    # ------------------------------------------------------------------

    def delete_ledger(self, *, ledger_id):
        """Permanently delete a Ledger and everything in it.

        OPERATOR ONLY. denas-interface must never call this; deleting a Ledger
        is deliberately not offered through the interface. An operator runs
        it from a denas-services script with direct table access, and IAM is
        the only guard.

        A Ledger is one partition, usually far bigger than one DynamoDB
        transaction, so rows go in batches by sort key group: Recurring Rules
        (400#) first, so the daily job can't create a Transaction meanwhile;
        then Transactions (500#), name markers (300#) and Accounts (200#).
        Then the whole partition is re-read with ConsistentRead, and the
        groups are repeated until only the Ledger row is left, which catches
        rows written while the delete ran. The Ledger row (100#INFO) goes last.

        Safe to re-run: an interrupted delete leaves the Ledger row, so the
        Ledger is still listed and its id still taken, and running this again
        finishes the job. The Ledger should not be in use meanwhile; nothing
        stops writes during a delete.

        Raises:
            DDBArgsError: if ledger_id is invalid
            DDBMissingError: if there was nothing to delete
            DDBInternalError: if rows keep appearing after
                DELETE_LEDGER_MAX_PASSES passes, or a database error
        """
        validate_ledger_id(ledger_id)
        pk = self.ledger_pk(ledger_id)
        result = DeleteLedgerResult(ledger_id=ledger_id)

        for _ in range(DELETE_LEDGER_MAX_PASSES):
            result.passes += 1
            for field, prefix in _DELETE_ORDER:
                keys = self._partition_keys(pk, prefix)
                self._batch_delete(keys)
                setattr(result, field, getattr(result, field) + len(keys))

            remaining = self._partition_keys(pk, None)
            if all(sk == LEDGER_SK for _, sk in remaining):
                break
        else:
            raise DDBInternalError(
                f"Ledger {ledger_id} still has rows after "
                f"{DELETE_LEDGER_MAX_PASSES} passes; is it in use?")

        if remaining:
            self._batch_delete(remaining)
            result.ledger = 1

        if not any((result.rules, result.transactions, result.name_markers,
                    result.accounts, result.ledger)):
            raise DDBMissingError(f"Ledger not found: {ledger_id}")

        self.logger.info("Deleted ledger", **msgspec.to_builtins(result))
        return result

    def _partition_keys(self, pk, sk_prefix):
        """Every (PK, SK) in a partition, or in one SK group, read with
        ConsistentRead so a just-written row is not missed."""
        names = {"#pk": "PK"}
        values = {":pk": self.ts.serialize(pk)}
        condition = "#pk = :pk"
        if sk_prefix is not None:
            names["#sk"] = "SK"
            values[":sk"] = self.ts.serialize(sk_prefix)
            condition += " AND begins_with(#sk, :sk)"

        params = {
            "TableName": self.table_name,
            "KeyConditionExpression": condition,
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": values,
            "ProjectionExpression": "#pk, #sk",
            "ConsistentRead": True,
        }
        names["#sk"] = "SK"

        keys = []
        while True:
            try:
                resp = self.dynamodb_client.query(**params)
            except (ClientError, BotoCoreError) as exc:
                self.log_aws_error(exc)
                raise DDBInternalError(f"Error reading ledger: {exc!s}") from exc
            keys.extend((i["PK"]["S"], i["SK"]["S"])
                        for i in resp.get("Items", []))
            if not resp.get("LastEvaluatedKey"):
                return keys
            params["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _batch_delete(self, keys):
        """Delete rows by key in batches of 25, retrying unprocessed ones.

        Unconditional: deleting a row that is already gone is a no-op, which
        is what makes delete_ledger re-runnable.
        """
        for start in range(0, len(keys), 25):
            request = {self.table_name: [
                {"DeleteRequest": {"Key": self.key(pk, sk)}}
                for pk, sk in keys[start:start + 25]]}
            while request:
                try:
                    resp = self.dynamodb_client.batch_write_item(
                        RequestItems=request)
                except (ClientError, BotoCoreError) as exc:
                    self.log_aws_error(exc)
                    raise DDBInternalError(
                        f"Error deleting ledger rows: {exc!s}") from exc
                request = resp.get("UnprocessedItems") or None


def _normalize_since(since):
    """Render a dump's since the way updated_at is stored, so the string
    comparison DynamoDB does is a time comparison."""
    if isinstance(since, str):
        try:
            since = dt.datetime.fromisoformat(since)
        except ValueError as exc:
            raise DDBArgsError(f"Invalid since: {since!r}") from exc

    if not isinstance(since, dt.datetime) or since.tzinfo is None:
        raise DDBArgsError("since must be a timestamp with a time zone")

    return isotime(since.astimezone(dt.UTC))
