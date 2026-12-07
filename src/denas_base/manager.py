# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import msgspec
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import BotoCoreError, ClientError

from .const import (
    CONDITION_FAILED_CODE,
    CONDITION_FAILED_REASON,
    TRANSACT_CONFLICT_CODE,
    TRANSACT_CONFLICT_REASON,
)
from .errors import (
    ConditionFailed,
    DDBCorruptedError,
    DDBInternalError,
    DDBMissingError,
    DDBTransactionConflictError,
)
from .mixins import AccountMixin, LedgerMixin, RuleMixin, TransactionMixin
from .types import CLASS_MAP
from .util import (
    decode_pagination_cursor,
    encode_pagination_cursor,
    isotime,
    validate_limit,
)


class DENASBase(LedgerMixin, AccountMixin, TransactionMixin, RuleMixin):
    """The DENAS data layer: every read and write of a DENAS table.

    Conventions shared by every mixin:

    * Every write that touches more than one row is one DynamoDB transaction.
      Every rule is enforced by conditions on those writes, never by reading
      first: a read only decides what to write, and a stale read makes the
      write fail cleanly rather than break a rule.
    * Reads are eventually consistent, DynamoDB's default, except for
      name-marker reads during path resolution, the ancestor-chain read for a
      move, and the re-read after a failed condition, which use
      ConsistentRead.
    * Public writes retry transient transaction contention with backoff
      (util.retry_on_transaction_conflict).
    """

    def __init__(self, *, dynamodb_client, table_name, logger):
        """Init manager.

        Args:
            dynamodb_client (boto3 DynamoDB client): client to use
            table_name (str): DynamoDB table name
            logger (aws_lambda_powertools.Logger): structured logger. Extra
                keyword args are merged into the emitted JSON log record.
        """
        self.dynamodb_client = dynamodb_client
        self.table_name = table_name
        self.logger = logger
        self.ts = TypeSerializer()
        self.td = TypeDeserializer()

    # ------------------------------------------------------------------
    # Logging and (de)serialization
    # ------------------------------------------------------------------

    def log_aws_error(self, exc):
        """Log a failed AWS call, from whichever botocore tree it came."""
        if isinstance(exc, ClientError):
            self.log_client_error(exc)
            return

        self.logger.exception(f"BotoCoreError ({type(exc).__name__})",
                              error=str(exc))

    def log_client_error(self, exc):
        error_code = exc.response["Error"]["Code"]
        self.logger.exception(f"ClientError (code: {error_code})",
                              response=exc.response)

    def parse_item(self, item):
        """Parse a raw DynamoDB item into its row type.

        Returns:
            BaseObject or None: None if item is None

        Raises:
            DDBCorruptedError: if the type is missing or unknown, or the item
                is malformed
        """
        if item is None:
            return None

        item_type = item.get("type")
        if item_type is None:
            self.logger.error("Malformed item without type", item=item)
            raise DDBCorruptedError("Malformed item without type")

        item_type = self.td.deserialize(item_type)
        type_class = CLASS_MAP.get(item_type)

        if type_class is None:
            self.logger.error("Retrieved item with unknown type",
                              item_type=item_type, item=item)
            raise DDBCorruptedError(f"Item with unknown type: {item_type}")

        try:
            return type_class.from_item(item, td=self.td)
        except Exception as exc:
            self.logger.exception("Malformed item", item_type=item_type,
                                  item=item)
            raise DDBCorruptedError(f"Malformed item: {exc!s}") from exc

    def serialize_value(self, value):
        """Serialize one Python value to a DynamoDB AttributeValue.

        Goes through msgspec first so enums and Structs arrive as builtins.
        bytes are kept binary.
        """
        return self.ts.serialize(
            msgspec.to_builtins(value, builtin_types=(bytes,)))

    def key(self, PK, SK):
        return {"PK": self.ts.serialize(PK), "SK": self.ts.serialize(SK)}

    # ------------------------------------------------------------------
    # Error classification
    # ------------------------------------------------------------------

    def cancellation_reasons(self, exc):
        return exc.response.get("CancellationReasons") or []

    def raise_for_transaction_conflict(self, exc):
        """Re-raise transaction contention as DDBTransactionConflictError.

        Returns without raising if the error was for another reason.
        """
        if exc.response["Error"]["Code"] == TRANSACT_CONFLICT_CODE:
            raise DDBTransactionConflictError("Transaction conflict") from exc

        for reason in self.cancellation_reasons(exc):
            if reason.get("Code") == TRANSACT_CONFLICT_REASON:
                raise DDBTransactionConflictError(
                    "Transaction conflict") from exc

    def is_condition_failure(self, exc):
        return exc.response["Error"]["Code"] == CONDITION_FAILED_CODE

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def transact(self, items, *, what):
        """Run one DynamoDB transaction.

        Args:
            items (list[dict]): TransactItems. Conditional entries should ask
                for ReturnValuesOnConditionCheckFailure=ALL_OLD so a failure
                can be classified.
            what (str): what is being written, for messages

        Raises:
            ConditionFailed: if any condition failed (and nothing conflicted)
            DDBTransactionConflictError: on contention
            DDBInternalError: anything else
        """
        try:
            self.dynamodb_client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            self.raise_for_transaction_conflict(exc)

            reasons = self.cancellation_reasons(exc)
            failed = {i: self.parse_item(r.get("Item"))
                      for i, r in enumerate(reasons)
                      if r.get("Code") == CONDITION_FAILED_REASON}
            if failed:
                raise ConditionFailed(failed) from exc

            self.log_client_error(exc)
            raise DDBInternalError(f"Error writing {what}: {exc!s}") from exc
        except BotoCoreError as exc:
            self.log_aws_error(exc)
            raise DDBInternalError(f"Error writing {what}: {exc!s}") from exc

    def update_entry(self, *, PK, SK, set_attrs=None, add=None, remove=None,
                     conditions=None, values=None, bump_version=False):
        """Build one Update entry for a transaction or update_item.

        Always sets updated_at, since every write must be visible to a dump.
        Bumps version only when asked: only caller updates move version.

        Every attribute goes through ExpressionAttributeNames ("status",
        "name", "count" and "version" are reserved words).

        Args:
            PK, SK (str): key of the row to update
            set_attrs (dict or None): attrs to SET
            add (dict or None): numeric attrs to ADD to; applied by DynamoDB,
                so concurrent writers never lose an update
            remove (iterable or None): attrs to REMOVE. Never also in
                set_attrs or add.
            conditions (list[str] or None): condition clauses, ANDed, written
                with "#attr" names and ":value" placeholders
            values (dict or None): values for the condition placeholders
            bump_version (bool): add 1 to version

        Returns:
            dict: update dict
        """
        names = {"#PK": "PK"}
        vals = {}
        set_clauses = []

        for attr, value in {"updated_at": isotime(), **(set_attrs or {})}.items():
            names[f"#{attr}"] = attr
            vals[f":set_{attr}"] = self.serialize_value(value)
            set_clauses.append(f"#{attr} = :set_{attr}")

        if bump_version:
            names["#version"] = "version"
            vals[":one"] = self.serialize_value(1)
            set_clauses.append("#version = #version + :one")

        add_clauses = []
        for attr, delta in (add or {}).items():
            names[f"#{attr}"] = attr
            vals[f":add_{attr}"] = self.serialize_value(delta)
            add_clauses.append(f"#{attr} :add_{attr}")

        expr = "SET " + ", ".join(set_clauses)
        if add_clauses:
            expr += " ADD " + ", ".join(add_clauses)
        if remove:
            for attr in remove:
                names[f"#{attr}"] = attr
            expr += " REMOVE " + ", ".join(f"#{attr}" for attr in remove)

        condition_clauses = ["attribute_exists(#PK)", *(conditions or [])]
        for name in _names_in(condition_clauses):
            names.setdefault(f"#{name}", name)
        for placeholder, value in (values or {}).items():
            vals[placeholder] = self.serialize_value(value)

        return {
            "TableName": self.table_name,
            "Key": self.key(PK, SK),
            "UpdateExpression": expr,
            "ConditionExpression": " AND ".join(condition_clauses),
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": vals,
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }

    def put_entry(self, item, *, conditions=None, values=None):
        """Build one Put entry. conditions as for update_entry; with none,
        the Put is conditional on the row not existing."""
        names = {"#PK": "PK"}
        if conditions:
            clauses = ["attribute_exists(#PK)", *conditions]
        else:
            clauses = ["attribute_not_exists(#PK)"]
        for name in _names_in(clauses):
            names.setdefault(f"#{name}", name)

        entry = {
            "TableName": self.table_name,
            "Item": item.serialize(ts=self.ts),
            "ConditionExpression": " AND ".join(clauses),
            "ExpressionAttributeNames": names,
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }
        if values:
            entry["ExpressionAttributeValues"] = {
                k: self.serialize_value(v) for k, v in values.items()}
        return entry

    def condition_check_entry(self, *, PK, SK, conditions, values=None):
        names = {"#PK": "PK"}
        clauses = ["attribute_exists(#PK)", *conditions]
        for name in _names_in(clauses):
            names.setdefault(f"#{name}", name)

        entry = {
            "TableName": self.table_name,
            "Key": self.key(PK, SK),
            "ConditionExpression": " AND ".join(clauses),
            "ExpressionAttributeNames": names,
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }
        if values:
            entry["ExpressionAttributeValues"] = {
                k: self.serialize_value(v) for k, v in values.items()}
        return entry

    def delete_entry(self, *, PK, SK, conditions=None, values=None):
        names = {"#PK": "PK"}
        clauses = ["attribute_exists(#PK)", *(conditions or [])]
        for name in _names_in(clauses):
            names.setdefault(f"#{name}", name)

        entry = {
            "TableName": self.table_name,
            "Key": self.key(PK, SK),
            "ConditionExpression": " AND ".join(clauses),
            "ExpressionAttributeNames": names,
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD",
        }
        if values:
            entry["ExpressionAttributeValues"] = {
                k: self.serialize_value(v) for k, v in values.items()}
        return entry

    def update_item(self, update, *, what):
        """Apply one update entry outside a transaction.

        Returns:
            BaseObject: the row after the write

        Raises:
            ConditionFailed: with the pre-write row at position 0
            DDBTransactionConflictError: if a transaction held the row
            DDBInternalError: anything else
        """
        try:
            resp = self.dynamodb_client.update_item(**update,
                                                    ReturnValues="ALL_NEW")
        except ClientError as exc:
            self.raise_for_transaction_conflict(exc)

            if self.is_condition_failure(exc):
                raise ConditionFailed(
                    {0: self.parse_item(exc.response.get("Item"))}) from exc

            self.log_client_error(exc)
            raise DDBInternalError(f"Error updating {what}: {exc!s}") from exc
        except BotoCoreError as exc:
            self.log_aws_error(exc)
            raise DDBInternalError(f"Error updating {what}: {exc!s}") from exc

        return self.parse_item(resp["Attributes"])

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_row(self, *, PK, SK, consistent=False):
        """Load one row by its key.

        Raises:
            DDBMissingError: if the row does not exist
            DDBCorruptedError: if the row cannot be parsed
            DDBInternalError: internal database error
        """
        try:
            resp = self.dynamodb_client.get_item(
                TableName=self.table_name,
                Key=self.key(PK, SK),
                ConsistentRead=consistent,
            )
        except (ClientError, BotoCoreError) as exc:
            self.log_aws_error(exc)
            raise DDBInternalError(f"Error loading item: {exc!s}") from exc

        item = resp.get("Item")
        if item is None:
            raise DDBMissingError(f"Item not found: PK={PK} SK={SK}")

        return self.parse_item(item)

    def batch_get_rows(self, keys, *, consistent=False):
        """Load several rows by key. Missing rows are simply absent.

        Args:
            keys (list[tuple[str, str]]): (PK, SK) pairs, distinct

        Returns:
            dict: (PK, SK) -> BaseObject
        """
        found = {}
        pending = [self.key(pk, sk) for pk, sk in keys]

        while pending:
            chunk, pending = pending[:100], pending[100:]
            request = {self.table_name: {"Keys": chunk,
                                         "ConsistentRead": consistent}}
            while request:
                try:
                    resp = self.dynamodb_client.batch_get_item(
                        RequestItems=request)
                except (ClientError, BotoCoreError) as exc:
                    self.log_aws_error(exc)
                    raise DDBInternalError(
                        f"Error loading items: {exc!s}") from exc

                for item in resp.get("Responses", {}).get(self.table_name, []):
                    row = self.parse_item(item)
                    found[(row.PK, row.SK)] = row
                request = resp.get("UnprocessedKeys") or None

        return found

    def run_query(self, params, cursor=None, limit=None):
        """Run a query and return one page plus a continuation cursor.

        Returns:
            tuple: (list[BaseObject], str or None)
        """
        params = dict(params, TableName=self.table_name)
        if limit is not None:
            validate_limit(limit)
            params["Limit"] = limit
        if cursor is not None:
            params["ExclusiveStartKey"] = decode_pagination_cursor(cursor)

        try:
            resp = self.dynamodb_client.query(**params)
        except (ClientError, BotoCoreError) as exc:
            self.log_aws_error(exc)
            raise DDBInternalError(f"Error running query: {exc!s}") from exc

        items = [self.parse_item(item) for item in resp.get("Items", [])]
        last_evaluated_key = resp.get("LastEvaluatedKey")
        next_cursor = (encode_pagination_cursor(last_evaluated_key)
                       if last_evaluated_key else None)

        return items, next_cursor

    def query_all(self, params):
        """Every item a query returns, across all pages."""
        items = []
        cursor = None
        while True:
            page, cursor = self.run_query(params, cursor=cursor)
            items.extend(page)
            if cursor is None:
                return items


def _names_in(clauses):
    """Attribute names referenced as #name in condition clauses."""
    names = set()
    for clause in clauses:
        for token in clause.replace("(", " ").replace(")", " ").replace(
                ",", " ").split():
            if token.startswith("#"):
                names.add(token[1:])
    return names
