# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Shared manager plumbing: parsing, error mapping, entry builders."""

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from denas_base.errors import (
    ConditionFailed,
    DDBCorruptedError,
    DDBInternalError,
    DDBMissingError,
    DDBTransactionConflictError,
)


class TestParseItem:
    def test_none(self, mgr):
        assert mgr.parse_item(None) is None

    def test_missing_type(self, mgr):
        with pytest.raises(DDBCorruptedError):
            mgr.parse_item({"PK": {"S": "x"}})

    def test_unknown_type(self, mgr):
        with pytest.raises(DDBCorruptedError):
            mgr.parse_item({"type": {"S": "Nope"}})

    def test_malformed(self, mgr):
        with pytest.raises(DDBCorruptedError):
            mgr.parse_item({"type": {"S": "LedgerInfo"},
                            "ledger_id": {"N": "5"}})

    def test_corrupted_row_surfaces_on_read(self, ctv, mgr, ledger, put_raw):
        put_raw({"PK": {"S": f"LEDGER#{ctv.ledger_id}"},
                 "SK": {"S": "500#TXN#bad"}, "type": {"S": "Transaction"}})
        with pytest.raises(DDBCorruptedError):
            mgr.dump_ledger(ledger_id=ctv.ledger_id)


class TestErrorMapping:
    def test_get_missing(self, mgr):
        with pytest.raises(DDBMissingError):
            mgr.get_row(PK="LEDGER#x", SK="100#INFO")

    def test_connection_errors_are_internal(self, mgr, monkeypatch):
        def broken(**kwargs):
            raise EndpointConnectionError(endpoint_url="http://x")

        monkeypatch.setattr(mgr.dynamodb_client, "get_item", broken)
        with pytest.raises(DDBInternalError):
            mgr.get_row(PK="LEDGER#x", SK="100#INFO")

    def test_transaction_conflict(self, mgr):
        exc = ClientError({"Error": {"Code": "TransactionCanceledException"},
                           "CancellationReasons": [
                               {"Code": "None"},
                               {"Code": "TransactionConflict"}]}, "op")
        with pytest.raises(DDBTransactionConflictError):
            mgr.raise_for_transaction_conflict(exc)

    def test_single_item_conflict(self, mgr):
        exc = ClientError({"Error": {"Code": "TransactionConflictException"}},
                          "op")
        with pytest.raises(DDBTransactionConflictError):
            mgr.raise_for_transaction_conflict(exc)

    def test_other_errors_pass_through(self, mgr):
        exc = ClientError({"Error": {"Code": "ValidationException"}}, "op")
        mgr.raise_for_transaction_conflict(exc)

    def test_condition_failures_carry_old_items(self, ctv, mgr, ledger):
        entry = mgr.update_entry(PK=ledger.info.PK, SK=ledger.info.SK,
                                 set_attrs={"name": "x"},
                                 conditions=["#version = :v"],
                                 values={":v": 99})
        missing = mgr.update_entry(PK="LEDGER#none", SK="100#INFO",
                                   set_attrs={"name": "x"})
        with pytest.raises(ConditionFailed) as info:
            mgr.transact([{"Update": entry}, {"Update": missing}],
                         what="test")
        assert info.value.failed[0].ledger_id == ctv.ledger_id
        assert info.value.failed[1] is None

    def test_other_transaction_errors_are_internal(self, mgr, monkeypatch):
        def broken(**kwargs):
            raise ClientError({"Error": {"Code": "ValidationException"}},
                              "TransactWriteItems")

        monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                            broken)
        with pytest.raises(DDBInternalError):
            mgr.transact([], what="test")


class TestUpdateEntry:
    def test_always_sets_updated_at_and_only_bumps_when_asked(self, mgr):
        entry = mgr.update_entry(PK="p", SK="s", add={"balance": 5})
        assert "#updated_at" in entry["UpdateExpression"]
        assert "#version" not in entry["UpdateExpression"]
        bumped = mgr.update_entry(PK="p", SK="s", set_attrs={"name": "n"},
                                  bump_version=True)
        assert "#version = #version + :one" in bumped["UpdateExpression"]

    def test_never_upserts(self, mgr):
        entry = mgr.update_entry(PK="p", SK="s", add={"balance": 5})
        assert entry["ConditionExpression"].startswith(
            "attribute_exists(#PK)")
