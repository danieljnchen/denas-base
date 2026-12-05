# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Shared fixtures for the denas-base suite.

Tests run against moto's in-memory DynamoDB, as pl8-base's do. They arrange
their state through the real manager methods rather than writing rows
directly, so each one asserts against the rows the implementation actually
writes. put_raw is the deliberate exception, for states the API can't
produce.

The table mirrors what denas-services deploys: PK/SK, and two sparse GSIs
whose INCLUDE projection leaves out a Transaction's history
(const.INDEX_PROJECTED_ATTRS).
"""

from types import SimpleNamespace

import boto3
import pytest
from aws_lambda_powertools import Logger
from botocore.exceptions import ClientError
from moto import mock_aws

from denas_base.const import INDEX_PROJECTED_ATTRS
from denas_base.manager import BaseDENAS


@pytest.fixture
def aws_environment(monkeypatch):
    """Fake credentials so a misconfigured test cannot reach real AWS."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture
def mocked_aws(aws_environment):
    with mock_aws():
        yield


@pytest.fixture
def ctv():
    """Common test values."""
    return SimpleNamespace(
        table_name="test-denas-table",
        region="us-east-1",
        ledger_id="home",
        other_ledger_id="biz",
        creator="tester",
    )


def _gsi(name):
    return {
        "IndexName": name,
        "KeySchema": [
            {"AttributeName": f"{name}PK", "KeyType": "HASH"},
            {"AttributeName": f"{name}SK", "KeyType": "RANGE"},
        ],
        "Projection": {"ProjectionType": "INCLUDE",
                       "NonKeyAttributes": list(INDEX_PROJECTED_ATTRS)},
    }


@pytest.fixture
def dynamodb_client(ctv, mocked_aws):
    client = boto3.client("dynamodb", region_name=ctv.region)
    client.create_table(
        TableName=ctv.table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[
            {"AttributeName": attr, "AttributeType": "S"}
            for attr in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")
        ],
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        GlobalSecondaryIndexes=[_gsi("GSI1"), _gsi("GSI2")],
    )
    yield client


@pytest.fixture
def logger():
    """Powertools logger, not stdlib: the manager passes structured kwargs."""
    yield Logger(service="denas-base-test", level="DEBUG")


@pytest.fixture
def mgr(ctv, dynamodb_client, logger):
    yield BaseDENAS(dynamodb_client=dynamodb_client,
                    table_name=ctv.table_name, logger=logger)


@pytest.fixture
def ledger(ctv, mgr):
    """A USD Ledger, ctv.ledger_id, with its five top-level Accounts.

    Returns a namespace with the LedgerInfo and the top-level Accounts by
    name.
    """
    info, accounts = mgr.create_ledger(ledger_id=ctv.ledger_id, name="Home",
                                       description="household",
                                       currency="USD", decimals=2,
                                       creator=ctv.creator)
    return SimpleNamespace(info=info, **{a.name: a for a in accounts})


@pytest.fixture
def books(ctv, mgr, ledger):
    """A small tree of Accounts under ledger:

    Assets:Checking, Assets:Savings, Liabilities:Visa,
    Expenses:Groceries, Expenses:Groceries:Costco, Income:Salary,
    Equity:Opening Balances.

    Returns a function from path to the Account's id, plus the Accounts.
    """
    paths = ["Assets:Checking", "Assets:Savings", "Liabilities:Visa",
             "Expenses:Groceries", "Expenses:Groceries:Costco",
             "Income:Salary", "Equity:Opening Balances"]
    ids = {}
    for path in paths:
        parent, _, name = path.rpartition(":")
        account = mgr.create_account(ledger_id=ctv.ledger_id, parent=parent,
                                     name=name, creator=ctv.creator)
        ids[path] = account.account_id
    for name in ("Assets", "Liabilities", "Equity", "Income", "Expenses"):
        ids[name] = getattr(ledger, name).account_id
    return SimpleNamespace(id=ids.__getitem__, ids=ids)


@pytest.fixture
def account(ctv, mgr):
    """Read one Account (with path and total) by id or path."""
    def _account(ref):
        return mgr.get_account(ledger_id=ctv.ledger_id, account=ref)
    return _account


@pytest.fixture
def get_raw(ctv, dynamodb_client):
    """Read one row as raw DynamoDB AttributeValues, or None if absent."""
    def _get_raw(PK, SK):
        resp = dynamodb_client.get_item(
            TableName=ctv.table_name,
            Key={"PK": {"S": PK}, "SK": {"S": SK}},
        )
        return resp.get("Item")

    return _get_raw


@pytest.fixture
def put_raw(ctv, dynamodb_client):
    """Write one raw row, for states the API can't produce."""
    def _put_raw(item):
        dynamodb_client.put_item(TableName=ctv.table_name, Item=item)
    return _put_raw


@pytest.fixture
def scan_all(ctv, dynamodb_client):
    """Every row in the table."""
    def _scan_all():
        items = []
        params = {"TableName": ctv.table_name}
        while True:
            resp = dynamodb_client.scan(**params)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                return items
            params["ExclusiveStartKey"] = last_key

    return _scan_all


@pytest.fixture
def hold_by_transaction(mgr, monkeypatch):
    """Make transact_write_items fail with contention for its first `times`
    calls, then pass through. Retry backoff is skipped. Returns the list of
    calls made."""
    monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)

    def _hold(times=1):
        real = mgr.dynamodb_client.transact_write_items
        calls = []

        def _held(**kwargs):
            calls.append(kwargs)
            if len(calls) <= times:
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException",
                               "Message": "Transaction cancelled"},
                     "CancellationReasons": [
                         {"Code": "TransactionConflict"}]},
                    "TransactWriteItems",
                )
            return real(**kwargs)

        monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                            _held)
        return calls

    return _hold
