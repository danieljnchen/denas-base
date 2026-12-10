# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Ledgers, dumps and the operator-only delete_ledger."""

import datetime as dt
import time

import pytest

from denas_base.errors import (
    DDBArgsError,
    DDBExistsError,
    DDBInternalError,
    DDBMissingError,
    DDBVersionConflictError,
)
from denas_base.types import (
    Account,
    AccountNameMarker,
    AccountType,
    LedgerInfo,
    RecurringRule,
    Transaction,
    decode_history,
)
from denas_base.util import isotime


def new_ledger(mgr, ledger_id, **kwargs):
    fields = {"name": "Home", "description": "d", "currency": "USD",
              "decimals": 2, "creator": "tester"}
    fields.update(kwargs)
    return mgr.create_ledger(ledger_id=ledger_id, **fields)


def spend(mgr, ledger_id, amount=8000, date="2026-01-05"):
    return mgr.create_transaction(
        ledger_id=ledger_id, txn_date=date, creator="tester",
        lines=[{"account": "Expenses:Groceries", "amount": amount},
               {"account": "Liabilities:Visa", "amount": amount}])


class TestCreateLedger:
    def test_returns_ledger_and_top_level_accounts(self, ctv, mgr):
        info, accounts = new_ledger(mgr, ctv.ledger_id)
        assert info.ledger_id == ctv.ledger_id
        assert (info.currency, info.decimals) == ("USD", 2)
        assert [a.name for a in accounts] == [
            "Assets", "Liabilities", "Equity", "Income", "Expenses"]
        assert [a.account_type for a in accounts] == list(AccountType)
        assert all(a.parent_id is None and a.path == a.name
                   for a in accounts)

    def test_writes_ledger_accounts_and_root_markers(self, ctv, mgr,
                                                     scan_all):
        new_ledger(mgr, ctv.ledger_id)
        types = sorted(row["type"]["S"] for row in scan_all())
        assert types == sorted(["LedgerInfo"] + ["Account"] * 5
                               + ["AccountNameMarker"] * 5)

    def test_markers_hang_off_root(self, ctv, mgr, get_raw):
        _, accounts = new_ledger(mgr, ctv.ledger_id)
        row = get_raw(f"LEDGER#{ctv.ledger_id}",
                      "300#ACCOUNTNAME#ROOT#assets")
        assert row["account_id"] == {"S": accounts[0].account_id}

    def test_every_row_has_the_common_fields(self, ctv, mgr, scan_all):
        new_ledger(mgr, ctv.ledger_id)
        for row in scan_all():
            for attr in ("type", "type_version", "created_at", "updated_at",
                         "version", "creator"):
                assert attr in row

    def test_round_trips(self, ctv, mgr):
        info, _ = new_ledger(mgr, ctv.ledger_id)
        assert mgr.get_ledger(ledger_id=ctv.ledger_id) == info

    def test_duplicate_id_is_refused_and_untouched(self, ctv, mgr, scan_all):
        new_ledger(mgr, ctv.ledger_id)
        before = scan_all()
        with pytest.raises(DDBExistsError):
            new_ledger(mgr, ctv.ledger_id, name="Other")
        assert scan_all() == before

    @pytest.mark.parametrize("kwargs", [
        {"ledger_id": "has#hash"}, {"name": ""}, {"name": "x" * 129},
        {"currency": ""}, {"decimals": 1.5}, {"creator": ""},
        {"description": None},
    ])
    def test_invalid_arguments(self, mgr, kwargs):
        fields = {"ledger_id": "home"}
        fields.update(kwargs)
        ledger_id = fields.pop("ledger_id")
        with pytest.raises(DDBArgsError):
            new_ledger(mgr, ledger_id, **fields)


class TestListAndUpdateLedgers:
    def test_lists_every_ledger_by_id(self, mgr):
        for ledger_id in ("b", "a", "c"):
            new_ledger(mgr, ledger_id)
        page, cursor = mgr.list_ledgers()
        assert [ledger.ledger_id for ledger in page] == ["a", "b", "c"]
        assert cursor is None

    def test_pages(self, mgr):
        for ledger_id in ("a", "b", "c"):
            new_ledger(mgr, ledger_id)
        first, cursor = mgr.list_ledgers(limit=2)
        second, _ = mgr.list_ledgers(limit=2, cursor=cursor)
        assert [x.ledger_id for x in first + second] == ["a", "b", "c"]

    def test_get_missing(self, mgr):
        with pytest.raises(DDBMissingError):
            mgr.get_ledger(ledger_id="nope")

    def test_update_bumps_version(self, ctv, mgr):
        new_ledger(mgr, ctv.ledger_id)
        updated = mgr.update_ledger(ledger_id=ctv.ledger_id, name="New",
                                    version=1)
        assert (updated.name, updated.version) == ("New", 2)
        assert updated.currency == "USD"

    def test_update_version_conflict(self, ctv, mgr):
        new_ledger(mgr, ctv.ledger_id)
        mgr.update_ledger(ledger_id=ctv.ledger_id, description="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.update_ledger(ledger_id=ctv.ledger_id, name="New", version=1)

    def test_update_missing(self, mgr):
        with pytest.raises(DDBMissingError):
            mgr.update_ledger(ledger_id="nope", name="x")

    def test_update_needs_something(self, ctv, mgr):
        new_ledger(mgr, ctv.ledger_id)
        with pytest.raises(DDBArgsError):
            mgr.update_ledger(ledger_id=ctv.ledger_id)

    def test_currency_and_decimals_cannot_be_updated(self, ctv, mgr):
        new_ledger(mgr, ctv.ledger_id)
        with pytest.raises(TypeError):
            mgr.update_ledger(ledger_id=ctv.ledger_id, decimals=0)


def drain_dump(mgr, ledger_id, **kwargs):
    rows, cursor = [], None
    while True:
        page, cursor = mgr.dump_ledger(ledger_id=ledger_id, cursor=cursor,
                                       **kwargs)
        rows.extend(page)
        if cursor is None:
            return rows


@pytest.fixture
def query_responses(mgr, monkeypatch):
    """Record the raw DynamoDB response of every query, so a test sees what
    crossed the wire rather than what dump_ledger returned."""
    real = mgr.dynamodb_client.query
    responses = []

    def _query(**kwargs):
        resp = real(**kwargs)
        responses.append(resp)
        return resp

    monkeypatch.setattr(mgr.dynamodb_client, "query", _query)
    return responses


class TestDump:
    def test_dumps_every_row_ledger_first(self, ctv, mgr, books):
        spend(mgr, ctv.ledger_id)
        rows = drain_dump(mgr, ctv.ledger_id)
        assert isinstance(rows[0], LedgerInfo)
        kinds = [type(r) for r in rows]
        assert kinds.index(Transaction) > kinds.index(Account)
        assert kinds.count(Account) == len(books.ids)
        assert kinds.count(Transaction) == 1

    def test_name_markers_are_left_out(self, ctv, mgr, books, scan_all,
                                       query_responses):
        # The table has a marker per live Account; the dump has none.
        stored = [r["type"]["S"] for r in scan_all()]
        assert stored.count("AccountNameMarker") == len(books.ids)
        rows = drain_dump(mgr, ctv.ledger_id)
        assert not any(isinstance(r, AccountNameMarker) for r in rows)
        assert len(rows) == len(stored) - len(books.ids)
        # DynamoDB's filter dropped them: none came back from the query.
        returned = [item["type"]["S"] for resp in query_responses
                    for item in resp["Items"]]
        assert len(returned) == len(rows)
        assert "AccountNameMarker" not in returned
        assert sum(resp["ScannedCount"] for resp in query_responses) == len(
            stored)

    def test_since_after_rename_has_the_account_only(self, ctv, mgr, books,
                                                     query_responses):
        time.sleep(0.01)
        cut = isotime()
        time.sleep(0.01)
        mgr.update_account(ledger_id=ctv.ledger_id,
                           account="Assets:Checking", name="Current",
                           creator="tester")
        rows = drain_dump(mgr, ctv.ledger_id, since=cut)
        # The rename wrote a new marker too, but markers are never dumped:
        # the since filter and the marker filter combine in the query.
        assert [(type(r), r.account_id, r.name) for r in rows] == [
            (Account, books.id("Assets:Checking"), "Current")]
        returned = [item["type"]["S"] for resp in query_responses
                    for item in resp["Items"]]
        assert returned == ["Account"]

    def test_page_of_only_markers_is_empty_with_a_cursor(self, ctv, mgr,
                                                         books,
                                                         query_responses):
        # Sort keys group the rows: the Ledger, then the Accounts, then the
        # markers. A page that reads only markers returns nothing.
        first, cursor = mgr.dump_ledger(ledger_id=ctv.ledger_id,
                                        limit=1 + len(books.ids))
        assert isinstance(first[0], LedgerInfo)
        assert all(isinstance(r, Account) for r in first[1:])
        page, cursor = mgr.dump_ledger(ledger_id=ctv.ledger_id, limit=3,
                                       cursor=cursor)
        assert page == []
        assert cursor is not None
        # The query read three markers and its filter returned none.
        resp = query_responses[-1]
        assert (resp["ScannedCount"], resp["Count"]) == (3, 0)
        assert resp["Items"] == []

    def test_since_filters_on_updated_at(self, ctv, mgr, books):
        time.sleep(0.01)
        cut = isotime()
        time.sleep(0.01)
        txn = spend(mgr, ctv.ledger_id)
        rows = drain_dump(mgr, ctv.ledger_id, since=cut)
        # The Transaction, and the two Accounts whose balances it moved:
        # side-effect writes move updated_at too.
        assert {type(r).__name__ for r in rows} == {"Transaction", "Account"}
        assert {getattr(r, "txn_id", None) for r in rows} >= {txn.txn_id}
        assert len([r for r in rows if isinstance(r, Account)]) == 2

    def test_tombstones_are_dumped(self, ctv, mgr, books):
        txn = spend(mgr, ctv.ledger_id)
        cut = isotime()
        time.sleep(0.01)
        mgr.delete_transaction(ledger_id=ctv.ledger_id, txn_id=txn.txn_id,
                               creator="tester")
        rows = drain_dump(mgr, ctv.ledger_id, since=cut)
        tomb = next(r for r in rows if isinstance(r, Transaction))
        assert tomb.status == "DELETED"

    def test_history_stays_gzipped(self, ctv, mgr, books):
        spend(mgr, ctv.ledger_id)
        txn = next(r for r in drain_dump(mgr, ctv.ledger_id)
                   if isinstance(r, Transaction))
        assert isinstance(txn.history, bytes)
        assert decode_history(txn.history)[0].version == 1

    def test_since_accepts_datetimes(self, ctv, mgr, ledger):
        later = dt.datetime.now(tz=dt.UTC) + dt.timedelta(days=1)
        assert drain_dump(mgr, ctv.ledger_id, since=later) == []

    @pytest.mark.parametrize("since", ["yesterday", "2026-01-01T00:00:00",
                                       dt.datetime(2026, 1, 1)])  # noqa: DTZ001
    def test_since_needs_a_zone(self, ctv, mgr, ledger, since):
        with pytest.raises(DDBArgsError):
            mgr.dump_ledger(ledger_id=ctv.ledger_id, since=since)

    def test_pages(self, ctv, mgr, books):
        all_rows = drain_dump(mgr, ctv.ledger_id)
        paged = drain_dump(mgr, ctv.ledger_id, limit=3)
        assert paged == all_rows

    def test_other_ledgers_are_not_dumped(self, ctv, mgr, books):
        new_ledger(mgr, ctv.other_ledger_id)
        rows = drain_dump(mgr, ctv.ledger_id)
        assert {r.ledger_id for r in rows} == {ctv.ledger_id}


class TestDeleteLedger:
    def fill(self, ctv, mgr):
        spend(mgr, ctv.ledger_id)
        mgr.create_rule(ledger_id=ctv.ledger_id, name="rent",
                        rrule="FREQ=MONTHLY", start_date="2026-01-01",
                        lines=[{"account": "Expenses:Groceries",
                                "amount": 1},
                               {"account": "Assets:Checking", "amount": -1}],
                        creator="tester", today=dt.date(2026, 2, 1))

    def test_deletes_everything(self, ctv, mgr, books, scan_all):
        self.fill(ctv, mgr)
        new_ledger(mgr, ctv.other_ledger_id)
        other_rows = [r for r in scan_all()
                      if r["PK"]["S"] == f"LEDGER#{ctv.other_ledger_id}"]

        result = mgr.delete_ledger(ledger_id=ctv.ledger_id)

        assert scan_all() == other_rows
        assert result.ledger == 1
        assert result.rules == 1
        assert result.transactions == 3
        assert result.accounts == 12
        assert result.name_markers == 12

    def test_deletes_in_order(self, ctv, mgr, books, monkeypatch):
        self.fill(ctv, mgr)
        order = []
        real = mgr._batch_delete

        def record(keys):
            order.extend(sk.split("#")[0] for _, sk in keys)
            real(keys)

        monkeypatch.setattr(mgr, "_batch_delete", record)
        mgr.delete_ledger(ledger_id=ctv.ledger_id)
        groups = list(dict.fromkeys(order))
        assert groups == ["400", "500", "300", "200", "100"]

    def test_ledger_row_goes_last_so_an_interrupted_delete_reruns(
            self, ctv, mgr, books, monkeypatch, scan_all):
        self.fill(ctv, mgr)
        real = mgr._batch_delete
        calls = []

        def interrupted(keys):
            calls.append(1)
            if len(calls) == 3:
                raise DDBInternalError("network")
            real(keys)

        monkeypatch.setattr(mgr, "_batch_delete", interrupted)
        with pytest.raises(DDBInternalError):
            mgr.delete_ledger(ledger_id=ctv.ledger_id)

        # Still listed and its id still taken.
        assert mgr.get_ledger(ledger_id=ctv.ledger_id)
        with pytest.raises(DDBExistsError):
            new_ledger(mgr, ctv.ledger_id)

        monkeypatch.setattr(mgr, "_batch_delete", real)
        mgr.delete_ledger(ledger_id=ctv.ledger_id)
        assert scan_all() == []

    def test_repeats_until_only_the_ledger_row_is_left(self, ctv, mgr, books,
                                                       monkeypatch):
        # A Transaction written mid-delete (after the 500# group was read) is
        # caught by the re-read.
        real = mgr._partition_keys
        wrote = []

        def racing(pk, prefix):
            keys = real(pk, prefix)
            if prefix == "300#ACCOUNTNAME#" and not wrote:
                wrote.append(spend(mgr, ctv.ledger_id))
            return keys

        monkeypatch.setattr(mgr, "_partition_keys", racing)
        result = mgr.delete_ledger(ledger_id=ctv.ledger_id)
        assert result.passes == 2
        assert result.transactions == 1

    def test_gives_up_if_rows_keep_appearing(self, ctv, mgr, ledger,
                                             monkeypatch):
        real = mgr._partition_keys

        def never_empty(pk, prefix):
            keys = real(pk, prefix)
            if prefix is None:
                keys.append((pk, "500#TXN#ghost"))
            return keys

        monkeypatch.setattr(mgr, "_partition_keys", never_empty)
        with pytest.raises(DDBInternalError):
            mgr.delete_ledger(ledger_id=ctv.ledger_id)
        assert mgr.get_ledger(ledger_id=ctv.ledger_id)

    def test_missing(self, mgr):
        with pytest.raises(DDBMissingError):
            mgr.delete_ledger(ledger_id="nope")

    def test_rerun_after_success_reports_missing(self, ctv, mgr, ledger):
        mgr.delete_ledger(ledger_id=ctv.ledger_id)
        with pytest.raises(DDBMissingError):
            mgr.delete_ledger(ledger_id=ctv.ledger_id)

    def test_id_is_reusable_afterwards(self, ctv, mgr, ledger):
        mgr.delete_ledger(ledger_id=ctv.ledger_id)
        new_ledger(mgr, ctv.ledger_id)

    def test_deleted_rules_stop_running(self, ctv, mgr, books):
        self.fill(ctv, mgr)
        mgr.delete_ledger(ledger_id=ctv.ledger_id)
        assert mgr.run_due_rules(today=dt.date(2027, 1, 1)).rules_seen == 0

    def test_sort_key_groups_put_ledger_first_and_rules_before_txns(self):
        assert LedgerInfo.KEY_ATTRS["SK"] < "200#"
        assert RecurringRule.KEY_ATTRS["SK"] < Transaction.KEY_ATTRS["SK"]
