# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Transactions: validation, balances, edits, deletes, history, listings."""

import datetime as dt
import gzip
import json

import msgspec
import pytest

from denas_base.const import MAX_TXN_LINES
from denas_base.errors import (
    DDBAccountStatusError,
    DDBArgsError,
    DDBInternalError,
    DDBMissingError,
    DDBTransactionConflictError,
    DDBTransactionStatusError,
    DDBVersionConflictError,
)
from denas_base.types import TxnLine, TxnSource, TxnStatus
from denas_base.util import gen_id


@pytest.fixture
def L(ctv):
    return ctv.ledger_id


def lines(*pairs):
    return [{"account": a, "amount": n} for a, n in pairs]


GROCERIES = lines(("Expenses:Groceries", 8000), ("Liabilities:Visa", 8000))


@pytest.fixture
def new_txn(mgr, L, books):
    def _new(pairs=None, date="2026-01-05", **kwargs):
        return mgr.create_transaction(
            ledger_id=L, txn_date=date, creator="tester",
            lines=GROCERIES if pairs is None else lines(*pairs), **kwargs)
    return _new


def balances(account, *paths):
    return [account(p).balance for p in paths]


class TestCreate:
    def test_applies_to_balances(self, new_txn, account):
        txn = new_txn()
        assert txn.status == TxnStatus.ACTIVE
        assert txn.source == TxnSource.MANUAL and txn.rule_id is None
        assert txn.version == 1
        assert balances(account, "Expenses:Groceries", "Liabilities:Visa") \
            == [8000, 8000]
        assert account("Liabilities:Visa").num_lines == 1

    def test_returned_matches_stored(self, mgr, L, new_txn):
        txn = new_txn(payee="Costco", memo="weekly", tags=["food"])
        assert mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id) == txn

    def test_payoff(self, new_txn, account):
        new_txn()
        new_txn([("Liabilities:Visa", -5000), ("Assets:Checking", -5000)])
        assert balances(account, "Liabilities:Visa", "Assets:Checking") == \
            [3000, -5000]

    def test_transfer_between_assets(self, new_txn, account):
        new_txn([("Assets:Checking", -100), ("Assets:Savings", 100)])
        assert account("Assets").total == 0

    def test_several_lines_on_one_account_merge(self, new_txn, account,
                                                monkeypatch, mgr):
        seen = []
        real = mgr.transact
        monkeypatch.setattr(mgr, "transact",
                            lambda items, **k: (seen.append(items),
                                                real(items, **k))[1])
        new_txn([("Expenses:Groceries", 100), ("Expenses:Groceries", 200),
                 ("Liabilities:Visa", 300)])
        assert len(seen[0]) == 3  # the row + 2 accounts
        groceries = account("Expenses:Groceries")
        assert (groceries.balance, groceries.num_lines) == (300, 2)

    def test_lines_by_id_or_txnline(self, mgr, L, books):
        txn = mgr.create_transaction(
            ledger_id=L, txn_date=dt.date(2026, 1, 5), creator="tester",
            lines=[TxnLine(account_id=books.id("Expenses:Groceries"),
                           amount=5),
                   {"account_id": books.id("Assets:Checking"), "amount": -5,
                    "cleared": True}])
        assert txn.lines[1].cleared is True
        assert txn.txn_date == "2026-01-05"

    def test_history_starts_with_the_create(self, mgr, L, new_txn):
        txn = new_txn()
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True).history
        assert len(history) == 1
        assert history[0].version == 1 and history[0].creator == "tester"
        assert history[0].transaction["lines"][0]["amount"] == 8000
        assert "history" not in history[0].transaction

    def test_writes_one_row_and_no_line_rows(self, new_txn, scan_all):
        before = len(scan_all())
        new_txn()
        assert len(scan_all()) == before + 1


class TestValidation:
    @pytest.mark.parametrize("pairs", [
        [("Expenses:Groceries", 100), ("Liabilities:Visa", 99)],
        [("Expenses:Groceries", 100), ("Assets:Checking", 100)],
        [("Income:Salary", 100), ("Assets:Checking", -100)],
    ])
    def test_equation(self, new_txn, pairs):
        with pytest.raises(DDBArgsError, match="balance"):
            new_txn(pairs)

    def test_two_distinct_accounts(self, new_txn):
        with pytest.raises(DDBArgsError):
            new_txn([("Assets:Checking", 100), ("Assets:Checking", -100)])
        with pytest.raises(DDBArgsError):
            new_txn([("Assets:Checking", 100)])

    @pytest.mark.parametrize("amount", [0, 1.0, "5", True, None])
    def test_amounts(self, new_txn, amount):
        with pytest.raises(DDBArgsError):
            new_txn([("Assets:Checking", amount), ("Assets:Savings", 5)])

    def test_line_limit(self, new_txn):
        ok = [("Assets:Checking", 1)] * (MAX_TXN_LINES - 1) + [
            ("Assets:Savings", -(MAX_TXN_LINES - 1))]
        new_txn(ok)
        too_many = [("Assets:Checking", 1)] * MAX_TXN_LINES + [
            ("Assets:Savings", -MAX_TXN_LINES)]
        with pytest.raises(DDBArgsError):
            new_txn(too_many)

    def test_callers_cannot_create_recurring(self, new_txn):
        with pytest.raises(DDBArgsError):
            new_txn(source=TxnSource.RECURRING)
        with pytest.raises(DDBArgsError):
            new_txn(source="BANK")

    @pytest.mark.parametrize("kwargs", [
        {"payee": "x" * 257}, {"memo": "x" * 4097}, {"tags": ["x"] * 21},
        {"tags": ["x" * 65]}, {"date": "2026-13-01"}, {"needs_review": 1},
    ])
    def test_field_limits(self, new_txn, kwargs):
        with pytest.raises(DDBArgsError):
            new_txn(**kwargs)

    @pytest.mark.parametrize("line", [{"amount": 5}, {"account": "Assets",
                                                      "account_id": "x",
                                                      "amount": 5},
                                      {"account": "Assets", "amount": 5,
                                       "memo": "no"}, "Assets"])
    def test_malformed_lines(self, mgr, L, books, line):
        with pytest.raises(DDBArgsError):
            mgr.create_transaction(ledger_id=L, txn_date="2026-01-01",
                                   creator="t",
                                   lines=[line, {"account": "Assets",
                                                 "amount": -5}])

    def test_closed_account(self, mgr, L, new_txn):
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        with pytest.raises(DDBAccountStatusError):
            new_txn([("Expenses:Groceries:Costco", 1),
                     ("Liabilities:Visa", 1)])

    def test_closed_account_is_a_write_condition(self, mgr, L, books,
                                                 new_txn, monkeypatch,
                                                 account):
        # A stale read that saw the Account OPEN still can't write to it.
        real = mgr._load_accounts
        stale = real(L, [books.id("Expenses:Groceries:Costco"),
                         books.id("Liabilities:Visa")])
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        monkeypatch.setattr(mgr, "_load_accounts", lambda *a: stale)
        with pytest.raises(DDBAccountStatusError):
            new_txn([("Expenses:Groceries:Costco", 1),
                     ("Liabilities:Visa", 1)])
        assert account("Liabilities:Visa").balance == 0

    def test_deleted_account(self, mgr, L, books, new_txn):
        account_id = books.id("Assets:Savings")
        mgr.delete_account(ledger_id=L, account=account_id)
        with pytest.raises(DDBAccountStatusError):
            new_txn([(account_id, 1), ("Assets:Checking", -1)])

    def test_account_in_another_ledger(self, ctv, mgr, L, new_txn):
        _, tops = mgr.create_ledger(ledger_id=ctv.other_ledger_id, name="B",
                                    description="", currency="USD",
                                    decimals=2, creator="t")
        with pytest.raises(DDBMissingError):
            new_txn([(tops[0].account_id, 1), ("Assets:Checking", -1)])

    def test_unknown_path(self, new_txn):
        with pytest.raises(DDBMissingError):
            new_txn([("Assets:Nope", 1), ("Assets:Checking", -1)])


class TestNeedsReview:
    def test_defaults_false(self, new_txn):
        assert new_txn().needs_review is False

    def test_defaults_true_on_a_top_level_account(self, new_txn):
        assert new_txn([("Expenses:Groceries", 5),
                        ("Liabilities", 5)]).needs_review is True

    def test_defaults_true_for_plaid(self, new_txn):
        assert new_txn(source="PLAID").needs_review is True

    def test_explicit_overrides_default(self, new_txn):
        assert new_txn(source="PLAID", needs_review=False).needs_review is \
            False
        assert new_txn(needs_review=True).needs_review is True

    def test_review_queue(self, mgr, L, new_txn):
        flagged = new_txn(needs_review=True, date="2026-02-01")
        new_txn(date="2026-01-01")
        early = new_txn(needs_review=True, date="2026-01-15")
        page, _ = mgr.list_review_queue(ledger_id=L)
        assert [t.txn_id for t in page] == [early.txn_id, flagged.txn_id]

    def test_clearing_leaves_the_queue(self, mgr, L, new_txn):
        txn = new_txn(needs_review=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             needs_review=False)
        assert mgr.list_review_queue(ledger_id=L)[0] == []

    def test_not_recomputed_on_edit(self, mgr, L, new_txn):
        # An edit that moves a top-level line to a child leaves the flag;
        # only an explicit needs_review changes it.
        txn = new_txn([("Expenses:Groceries", 5), ("Liabilities", 5)])
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t",
            lines=lines(("Expenses:Groceries", 5), ("Liabilities:Visa", 5)))
        assert edited.needs_review is True


class TestListing:
    def test_by_date(self, mgr, L, new_txn):
        b = new_txn(date="2026-02-01")
        a = new_txn(date="2026-01-01")
        c = new_txn(date="2026-03-01")
        page, _ = mgr.list_transactions(ledger_id=L)
        assert [t.txn_id for t in page] == [a.txn_id, b.txn_id, c.txn_id]
        page, _ = mgr.list_transactions(ledger_id=L, newest_first=True)
        assert [t.txn_id for t in page] == [c.txn_id, b.txn_id, a.txn_id]

    def test_inclusive_date_range(self, mgr, L, new_txn):
        new_txn(date="2026-01-01")
        b = new_txn(date="2026-02-01")
        c = new_txn(date="2026-02-28")
        new_txn(date="2026-03-01")
        page, _ = mgr.list_transactions(ledger_id=L, start_date="2026-02-01",
                                        end_date=dt.date(2026, 2, 28))
        assert [t.txn_id for t in page] == [b.txn_id, c.txn_id]

    def test_listings_carry_no_history(self, mgr, L, new_txn):
        new_txn(needs_review=True)
        assert mgr.list_transactions(ledger_id=L)[0][0].history is None
        assert mgr.list_review_queue(ledger_id=L)[0][0].history is None

    def test_pages(self, mgr, L, new_txn):
        made = [new_txn(date=f"2026-01-{d:02d}").txn_id for d in range(1, 6)]
        first, cursor = mgr.list_transactions(ledger_id=L, limit=3)
        second, _ = mgr.list_transactions(ledger_id=L, limit=3, cursor=cursor)
        assert [t.txn_id for t in first + second] == made

    def test_get_missing(self, mgr, L, books):
        from denas_base.util import gen_id
        with pytest.raises(DDBMissingError):
            mgr.get_transaction(ledger_id=L, txn_id=gen_id())

    def test_get_bad_id(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.get_transaction(ledger_id=L, txn_id="500#TXN#x")


class TestEdit:
    def test_moves_a_line_and_applies_the_difference(self, mgr, L, new_txn,
                                                     account):
        txn = new_txn()
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="reconciler",
            lines=lines(("Expenses:Groceries:Costco", 8000),
                        ("Liabilities:Visa", 8000)))
        assert edited.version == 2
        assert balances(account, "Expenses:Groceries",
                        "Expenses:Groceries:Costco", "Liabilities:Visa") == \
            [0, 8000, 8000]
        assert account("Expenses:Groceries").num_lines == 0

    def test_re_amounting(self, mgr, L, new_txn, account):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             lines=lines(("Expenses:Groceries", 7500),
                                         ("Liabilities:Visa", 7500)))
        assert balances(account, "Expenses:Groceries", "Liabilities:Visa") \
            == [7500, 7500]

    def test_unchanged_accounts_get_no_update(self, mgr, L, new_txn,
                                              monkeypatch):
        txn = new_txn()
        seen = []
        real = mgr.transact
        monkeypatch.setattr(mgr, "transact",
                            lambda items, **k: (seen.append(items),
                                                real(items, **k))[1])
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="Costco", txn_date="2026-01-06")
        assert len(seen[0]) == 1

    def test_date_change_moves_the_listing(self, mgr, L, new_txn):
        txn = new_txn(date="2026-01-05")
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             txn_date="2026-03-01")
        page, _ = mgr.list_transactions(ledger_id=L, end_date="2026-02-01")
        assert page == []

    def test_clear_payee_and_memo(self, mgr, L, new_txn):
        txn = new_txn(payee="Costco", memo="m", tags=["a"])
        edited = mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="t", payee=None, memo=None,
                                      tags=None)
        assert (edited.payee, edited.memo, edited.tags) == (None, None, [])

    def test_history_records_each_edit_whole(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="Costco")
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="b",
                             memo="weekly")
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True).history
        assert [(h.version, h.creator) for h in history] == [
            (1, "tester"), (2, "a"), (3, "b")]
        assert history[2].transaction["payee"] == "Costco"
        assert history[2].transaction["memo"] == "weekly"
        assert history[2].transaction["creator"] == "tester"

    def test_validated_like_a_new_transaction(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBArgsError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 lines=lines(("Expenses:Groceries", 1),
                                             ("Liabilities:Visa", 2)))

    def test_nothing_to_change(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBArgsError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")

    def test_source_cannot_be_edited(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(TypeError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 source="PLAID")

    def test_caller_version_conflict(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 payee="y", version=1)

    def test_always_fenced_and_retried_from_a_consistent_read(
            self, mgr, L, new_txn, monkeypatch, account):
        # Without a caller version, an edit based on a stale read must not
        # double-apply a balance change: the fence fails, DENAS re-reads
        # consistently and recomputes the difference.
        txn = new_txn()
        stale = mgr._get_txn(L, txn.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             lines=lines(("Expenses:Groceries", 9000),
                                         ("Liabilities:Visa", 9000)))
        real = mgr._get_txn
        reads = []

        def first_stale(ledger_id, txn_id, *, consistent):
            reads.append(consistent)
            if len(reads) == 1:
                return stale
            return real(ledger_id, txn_id, consistent=consistent)

        monkeypatch.setattr(mgr, "_get_txn", first_stale)
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="b",
            lines=lines(("Expenses:Groceries", 7000),
                        ("Liabilities:Visa", 7000)))
        assert reads == [False, True]
        assert edited.version == 3
        assert balances(account, "Expenses:Groceries", "Liabilities:Visa") \
            == [7000, 7000]

    def test_gives_up_if_it_keeps_changing(self, mgr, L, new_txn,
                                           monkeypatch):
        # Without a caller version, losing every retry is contention: safe
        # to retry unchanged, so DDBTransactionConflictError.
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        txn = new_txn()
        stale = mgr._get_txn(L, txn.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="x")
        monkeypatch.setattr(mgr, "_get_txn", lambda *a, **k: stale)
        with pytest.raises(DDBTransactionConflictError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="b",
                                 payee="y")
        with pytest.raises(DDBTransactionConflictError):
            mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                   creator="b")
        monkeypatch.undo()
        assert mgr.get_transaction(ledger_id=L,
                                   txn_id=txn.txn_id).payee == "x"

    def test_stale_caller_version_is_a_version_conflict(self, mgr, L,
                                                        new_txn):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                   creator="b", version=1)

    def test_worst_case_fits_one_dynamodb_transaction(self, mgr, L, ledger,
                                                      account):
        # 49 lines on 49 Accounts, all moved to 49 others: 99 items.
        old = [mgr.create_account(ledger_id=L, parent="Expenses",
                                  name=f"Old{i}", creator="t").account_id
               for i in range(48)]
        new = [mgr.create_account(ledger_id=L, parent="Expenses",
                                  name=f"New{i}", creator="t").account_id
               for i in range(48)]
        cash = mgr.create_account(ledger_id=L, parent="Assets",
                                  name="Cash", creator="t").account_id
        cash2 = mgr.create_account(ledger_id=L, parent="Assets",
                                   name="Cash2", creator="t").account_id
        txn = mgr.create_transaction(
            ledger_id=L, txn_date="2026-01-01", creator="t",
            lines=lines(*[(a, 1) for a in old], (cash, -48)))
        mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t",
            lines=lines(*[(a, 1) for a in new], (cash2, -48)))
        assert account(new[0]).balance == 1 and account(old[0]).balance == 0
        assert account("Expenses").total == 48

    def test_contention_is_retried(self, mgr, L, new_txn, hold_by_transaction,
                                   account):
        txn = new_txn()
        calls = hold_by_transaction(times=2)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             lines=lines(("Expenses:Groceries", 1),
                                         ("Liabilities:Visa", 1)))
        assert len(calls) == 3
        assert account("Liabilities:Visa").balance == 1

    def test_contention_gives_up(self, mgr, L, new_txn, hold_by_transaction):
        txn = new_txn()
        hold_by_transaction(times=100)
        with pytest.raises(DDBTransactionConflictError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 payee="x")


class TestClosedAccountsOnEdit:
    @pytest.fixture
    def on_closed(self, mgr, L, new_txn):
        """A Transaction with lines on Costco, which is then closed."""
        txn = new_txn([("Expenses:Groceries:Costco", 100),
                       ("Expenses:Groceries:Costco", 50),
                       ("Liabilities:Visa", 150)])
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        return txn

    def test_other_fields_and_lines_may_change(self, mgr, L, on_closed,
                                               account):
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=on_closed.txn_id, creator="t",
            payee="Costco", txn_date="2026-01-09",
            lines=lines(("Expenses:Groceries:Costco", 50),
                        ("Expenses:Groceries:Costco", 100),
                        ("Assets:Checking", -150)))
        assert edited.payee == "Costco"
        assert balances(account, "Liabilities:Visa", "Assets:Checking",
                        "Expenses:Groceries:Costco") == [0, -150, 150]

    def test_cleared_may_change_on_a_closed_line(self, mgr, L, on_closed):
        new_lines = [dict(line, cleared=True) for line in lines(
            ("Expenses:Groceries:Costco", 100),
            ("Expenses:Groceries:Costco", 50), ("Liabilities:Visa", 150))]
        edited = mgr.edit_transaction(ledger_id=L, txn_id=on_closed.txn_id,
                                      creator="t", lines=new_lines)
        assert all(line.cleared for line in edited.lines)

    @pytest.mark.parametrize("pairs", [
        # re-amount
        [("Expenses:Groceries:Costco", 100), ("Expenses:Groceries:Costco", 60),
         ("Liabilities:Visa", 160)],
        # same total, different multiset
        [("Expenses:Groceries:Costco", 150), ("Liabilities:Visa", 150)],
        # move off
        [("Expenses:Groceries:Costco", 100), ("Expenses:Groceries", 50),
         ("Liabilities:Visa", 150)],
        # add another
        [("Expenses:Groceries:Costco", 100), ("Expenses:Groceries:Costco", 50),
         ("Expenses:Groceries:Costco", 1), ("Liabilities:Visa", 151)],
    ])
    def test_closed_lines_must_keep_account_and_amount(self, mgr, L,
                                                       on_closed, pairs,
                                                       account):
        with pytest.raises(DDBAccountStatusError):
            mgr.edit_transaction(ledger_id=L, txn_id=on_closed.txn_id,
                                 creator="t", lines=lines(*pairs))
        assert account("Expenses:Groceries:Costco").balance == 150

    def test_moving_onto_a_closed_account(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        with pytest.raises(DDBAccountStatusError):
            mgr.edit_transaction(
                ledger_id=L, txn_id=txn.txn_id, creator="t",
                lines=lines(("Expenses:Groceries:Costco", 8000),
                            ("Liabilities:Visa", 8000)))

    def test_closed_rule_is_a_write_condition(self, mgr, L, on_closed,
                                              monkeypatch, books):
        # Even if DENAS read the Account as OPEN, the write refuses it.
        stale = {books.id("Expenses:Groceries:Costco"): mgr.get_account_row(
            L, books.id("Expenses:Groceries:Costco"), consistent=True)}
        stale[books.id("Expenses:Groceries:Costco")].status = "OPEN"
        real = mgr._load_accounts
        monkeypatch.setattr(mgr, "_load_accounts",
                            lambda lid, ids: {**real(lid, ids), **stale})
        with pytest.raises(DDBAccountStatusError):
            mgr.edit_transaction(
                ledger_id=L, txn_id=on_closed.txn_id, creator="t",
                lines=lines(("Expenses:Groceries:Costco", 150),
                            ("Liabilities:Visa", 150)))

    def test_delete_refused_until_reopened(self, mgr, L, on_closed, account):
        with pytest.raises(DDBAccountStatusError):
            mgr.delete_transaction(ledger_id=L, txn_id=on_closed.txn_id,
                                   creator="t")
        mgr.reopen_account(ledger_id=L, account="Expenses:Groceries:Costco")
        mgr.delete_transaction(ledger_id=L, txn_id=on_closed.txn_id,
                               creator="t")
        assert account("Expenses:Groceries:Costco").balance == 0


class TestDelete:
    def test_reverses_and_tombstones(self, mgr, L, new_txn, account,
                                     get_raw):
        txn = new_txn(needs_review=True)
        tomb = mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="remover")
        assert tomb.status == TxnStatus.DELETED
        assert tomb.version == 2
        assert balances(account, "Expenses:Groceries", "Liabilities:Visa") \
            == [0, 0]
        assert account("Liabilities:Visa").num_lines == 0
        raw = get_raw(tomb.PK, tomb.SK)
        for key in ("GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK"):
            assert key not in raw

    def test_drops_out_of_listings(self, mgr, L, new_txn):
        txn = new_txn(needs_review=True)
        mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")
        assert mgr.list_transactions(ledger_id=L)[0] == []
        assert mgr.list_review_queue(ledger_id=L)[0] == []

    def test_history_entry_is_the_whole_tombstone(self, mgr, L, new_txn):
        txn = new_txn()
        tomb = mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="remover")
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      history=True).history
        entry = history[-1]
        assert entry.creator == "remover"
        assert entry.version == 2
        assert entry.transaction["status"] == TxnStatus.DELETED
        assert entry.transaction["version"] == 2
        assert entry.transaction["txn_id"] == txn.txn_id
        # Its lines get paths like any other entry's.
        assert [(ln["path"], ln["amount"])
                for ln in entry.transaction["lines"]] == [
            (ln.path, ln.amount) for ln in tomb.lines]
        assert tomb.lines[0].path is not None

    def test_deleted_cannot_be_edited_or_redeleted(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")
        with pytest.raises(DDBTransactionStatusError):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 payee="x")
        with pytest.raises(DDBTransactionStatusError):
            mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                   creator="t")

    def test_version_conflict(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                   creator="t", version=1)

    def test_missing(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.delete_transaction(ledger_id=L, txn_id=gen_id(), creator="t")


def line_paths(txn):
    return [(line.path, line.amount) for line in txn.lines]


GROCERY_PATHS = [("Expenses:Groceries", 8000), ("Liabilities:Visa", 8000)]


class TestLinePaths:
    def test_every_result_names_paths(self, mgr, L, new_txn):
        txn = new_txn(needs_review=True)
        assert line_paths(txn) == GROCERY_PATHS
        assert line_paths(mgr.get_transaction(
            ledger_id=L, txn_id=txn.txn_id)) == GROCERY_PATHS
        assert line_paths(mgr.list_transactions(
            ledger_id=L)[0][0]) == GROCERY_PATHS
        assert line_paths(mgr.list_review_queue(
            ledger_id=L)[0][0]) == GROCERY_PATHS
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t",
            lines=lines(("Expenses:Groceries:Costco", 8000),
                        ("Liabilities:Visa", 8000)))
        assert line_paths(edited) == [("Expenses:Groceries:Costco", 8000),
                                      ("Liabilities:Visa", 8000)]
        deleted = mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                         creator="t")
        assert line_paths(deleted)[1] == ("Liabilities:Visa", 8000)

    def test_public_json_puts_path_next_to_account_id(self, new_txn, books):
        txn = new_txn()
        line = msgspec.to_builtins(txn.public_dict())["lines"][0]
        assert list(line.items()) == [
            ("account_id", books.id("Expenses:Groceries")),
            ("path", "Expenses:Groceries"), ("amount", 8000),
            ("cleared", False)]

    def test_paths_are_current(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.update_account(ledger_id=L, account="Expenses:Groceries",
                           name="Food", creator="t")
        assert line_paths(mgr.get_transaction(
            ledger_id=L, txn_id=txn.txn_id))[0] == ("Expenses:Food", 8000)

    def test_deleted_account_has_no_path(self, mgr, L, new_txn):
        txn = new_txn([("Assets:Savings", 100), ("Assets:Checking", -100)])
        mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        tombstone = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id)
        assert line_paths(tombstone) == [(None, 100),
                                         ("Assets:Checking", -100)]
        line = msgspec.to_builtins(tombstone.public_dict())["lines"][0]
        assert line["path"] is None

    def test_one_account_read_per_call(self, mgr, L, new_txn, monkeypatch):
        for _ in range(3):
            new_txn()
        reads = []
        real = mgr._account_rows
        monkeypatch.setattr(mgr, "_account_rows",
                            lambda *a, **k: (reads.append(a), real(*a, **k))[1])
        mgr.list_transactions(ledger_id=L)
        assert len(reads) == 1

    def test_empty_page_reads_no_accounts(self, mgr, L, books, monkeypatch):
        monkeypatch.setattr(mgr, "_account_rows", None)
        assert mgr.list_transactions(ledger_id=L) == ([], None)

    def test_returned_lines_can_be_passed_back(self, mgr, L, new_txn):
        txn = new_txn()
        edited = mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="t", lines=txn.lines,
                                      payee="x")
        assert line_paths(edited) == GROCERY_PATHS

    def test_paths_are_never_stored(self, mgr, L, new_txn, get_raw):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             lines=txn.lines, payee="x")
        raw = get_raw(txn.PK, txn.SK)
        for line in raw["lines"]["L"]:
            assert set(line["M"]) == {"account_id", "amount", "cleared"}
        history = json.loads(gzip.decompress(raw["history"]["B"]))
        for entry in history:
            for line in entry["transaction"]["lines"]:
                assert set(line) == {"account_id", "amount", "cleared"}

    def test_dump_has_ids_only(self, mgr, L, new_txn):
        txn = new_txn()
        dumped = [r for r in mgr.dump_ledger(ledger_id=L)[0]
                  if r.SK == txn.SK]
        assert dumped[0].lines[0].path is msgspec.UNSET
        assert "path" not in msgspec.to_builtins(
            dumped[0].public_dict())["lines"][0]


class TestHistoryPaths:
    def test_each_snapshot_names_current_paths(self, mgr, L, new_txn, books):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="x")
        mgr.update_account(ledger_id=L, account="Liabilities:Visa",
                           name="Amex", creator="t")
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True).history
        for entry in history:
            assert [list(line.items()) for line in
                    entry.transaction["lines"]] == [
                [("account_id", books.id("Expenses:Groceries")),
                 ("path", "Expenses:Groceries"), ("amount", 8000),
                 ("cleared", False)],
                [("account_id", books.id("Liabilities:Visa")),
                 ("path", "Liabilities:Amex"), ("amount", 8000),
                 ("cleared", False)]]

    def test_account_deleted_since(self, mgr, L, new_txn):
        txn = new_txn([("Assets:Savings", 100), ("Assets:Checking", -100)])
        mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t",
            lines=lines(("Assets:Checking", -100),
                        ("Expenses:Groceries", 100)))
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True).history
        assert [line["path"] for line in history[0].transaction["lines"]] == [
            None, "Assets:Checking"]

    def test_delete_entry_gets_paths_too(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True).history
        assert [e.transaction["lines"][0]["path"] for e in history] == [
            "Expenses:Groceries", "Expenses:Groceries"]


class TestPathsAfterAWriteFailSoft:
    @pytest.fixture
    def paths_read_fails(self, mgr, monkeypatch):
        def _fail(*args, **kwargs):
            raise DDBInternalError("paths read failed")
        monkeypatch.setattr(mgr, "account_paths", _fail)

    def test_create_still_returns(self, mgr, L, new_txn, get_raw,
                                  paths_read_fails):
        txn = new_txn()
        assert [line.path for line in txn.lines] == [None, None]
        assert get_raw(txn.PK, txn.SK)["txn_id"] == {"S": txn.txn_id}

    def test_edit_and_delete_still_return(self, mgr, L, new_txn, monkeypatch,
                                          get_raw):
        txn = new_txn()
        monkeypatch.setattr(mgr, "account_paths",
                            lambda *a, **k: 1 / 0)
        edited = mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="t", payee="x")
        assert [line.path for line in edited.lines] == [None, None]
        deleted = mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                         creator="t")
        assert deleted.status == TxnStatus.DELETED
        assert get_raw(txn.PK, txn.SK)["status"] == {"S": "DELETED"}

    def test_reads_still_raise(self, mgr, L, new_txn, paths_read_fails):
        txn = new_txn()
        with pytest.raises(DDBInternalError):
            mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id)
        with pytest.raises(DDBInternalError):
            mgr.list_transactions(ledger_id=L)


def no_amount(account):
    return {"account": account}


class TestBalancingAmount:
    @pytest.mark.parametrize("given, missing, expected", [
        (("Expenses:Groceries", 8000), "Liabilities:Visa", 8000),
        (("Assets:Checking", 250000), "Equity:Opening Balances", 250000),
        (("Expenses:Groceries", 100), "Assets:Checking", -100),
        (("Assets:Checking", -100), "Assets:Savings", 100),
        (("Income:Salary", 300000), "Assets:Checking", 300000),
    ])
    def test_fills_the_amount_that_balances(self, mgr, L, books, get_raw,
                                            given, missing, expected):
        txn = mgr.create_transaction(
            ledger_id=L, txn_date="2026-01-05", creator="tester",
            lines=[*lines(given), no_amount(missing)])
        assert line_paths(txn) == [given, (missing, expected)]
        raw = get_raw(txn.PK, txn.SK)
        assert raw["lines"]["L"][1]["M"]["amount"] == {"N": str(expected)}

    def test_any_line_may_be_the_one(self, mgr, L, books):
        txn = mgr.create_transaction(
            ledger_id=L, txn_date="2026-01-05", creator="tester",
            lines=[no_amount("Liabilities:Visa"),
                   *lines(("Expenses:Groceries", 50),
                          ("Expenses:Groceries:Costco", 25))])
        assert txn.lines[0].amount == 75

    def test_at_most_one_line_without_an_amount(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=[*lines(("Expenses:Groceries", 50)),
                       no_amount("Liabilities:Visa"),
                       no_amount("Assets:Checking")])

    def test_a_zero_amount_is_refused(self, mgr, L, books):
        with pytest.raises(DDBArgsError, match="would be 0"):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=[*lines(("Assets:Checking", -100),
                              ("Assets:Savings", 100)),
                       no_amount("Liabilities:Visa")])

    def test_explicit_none_is_still_refused(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=[*lines(("Expenses:Groceries", 50)),
                       {"account": "Liabilities:Visa", "amount": None}])

    def test_edit(self, mgr, L, new_txn, account):
        txn = new_txn()
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t",
            lines=[*lines(("Expenses:Groceries", 9000)),
                   no_amount("Liabilities:Visa")])
        assert line_paths(edited)[1] == ("Liabilities:Visa", 9000)
        assert account("Liabilities:Visa").balance == 9000

    def test_edit_retried_from_a_stale_read_fills_it_again(
            self, mgr, L, new_txn, monkeypatch, account):
        txn = new_txn()
        stale = mgr._get_txn(L, txn.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="x")
        real = mgr._get_txn
        reads = []

        def first_stale(ledger_id, txn_id, *, consistent):
            reads.append(consistent)
            if len(reads) == 1:
                return stale
            return real(ledger_id, txn_id, consistent=consistent)

        monkeypatch.setattr(mgr, "_get_txn", first_stale)
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="b",
            lines=[*lines(("Expenses:Groceries", 7000)),
                   no_amount("Liabilities:Visa")])
        assert reads == [False, True]
        assert line_paths(edited)[1] == ("Liabilities:Visa", 7000)
        assert account("Liabilities:Visa").balance == 7000


class TestClearedAccounts:
    def test_create(self, mgr, L, books):
        txn = mgr.create_transaction(
            ledger_id=L, txn_date="2026-01-05", creator="tester",
            lines=GROCERIES, cleared_accounts=[books.id("Liabilities:Visa")])
        assert [ln.cleared for ln in txn.lines] == [False, True]

    def test_marks_every_line_on_the_account(self, mgr, L, books):
        txn = mgr.create_transaction(
            ledger_id=L, txn_date="2026-01-05", creator="tester",
            lines=[*lines(("Expenses:Groceries", 50),
                          ("Expenses:Groceries", 25)),
                   no_amount("Liabilities:Visa")],
            cleared_accounts=["expenses:groceries"])
        assert [ln.cleared for ln in txn.lines] == [True, True, False]

    def test_account_without_a_line(self, mgr, L, books):
        with pytest.raises(DDBArgsError, match="no line on Assets:Checking"):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=GROCERIES, cleared_accounts=["Assets:Checking"])

    def test_must_be_a_list(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=GROCERIES, cleared_accounts="Liabilities:Visa")

    def test_unknown_account(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-05", creator="tester",
                lines=GROCERIES, cleared_accounts=["Assets:Nope"])

    def test_edit_with_lines(self, mgr, L, new_txn):
        txn = new_txn()
        edited = mgr.edit_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="t", lines=GROCERIES,
            cleared_accounts=["Expenses:Groceries"])
        assert [ln.cleared for ln in edited.lines] == [True, False]

    def test_edit_without_lines_is_refused(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBArgsError, match="clear_transaction"):
            mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                                 cleared_accounts=["Expenses:Groceries"])


def cleared(txn):
    return [ln.cleared for ln in txn.lines]


class TestClear:
    def test_one_account(self, mgr, L, new_txn, account):
        txn = new_txn()
        result = mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                       creator="rec",
                                       account="Liabilities:Visa")
        assert cleared(result) == [False, True]
        assert result.version == 2 and result.history is None
        assert line_paths(result) == GROCERY_PATHS
        assert balances(account, "Expenses:Groceries", "Liabilities:Visa") \
            == [8000, 8000]
        history = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      history=True).history
        assert history[-1].creator == "rec" and history[-1].version == 2
        assert history[-1].transaction["lines"][1]["cleared"] is True

    def test_every_line_and_undo(self, mgr, L, new_txn, books):
        txn = new_txn()
        assert cleared(mgr.clear_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="rec")) == [True, True]
        assert cleared(mgr.clear_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="rec",
            account=books.id("Expenses:Groceries"),
            cleared=False)) == [False, True]

    def test_already_so_is_a_no_op(self, mgr, L, new_txn):
        txn = new_txn()
        result = mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                       creator="rec", cleared=False)
        assert result.version == 1 and cleared(result) == [False, False]
        assert result.history is None
        assert line_paths(result) == GROCERY_PATHS

    def test_on_a_closed_account(self, mgr, L, new_txn, account):
        txn = new_txn([("Expenses:Groceries:Costco", 100),
                       ("Liabilities:Visa", 100)])
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        result = mgr.clear_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="rec",
            account="Expenses:Groceries:Costco")
        assert cleared(result) == [True, False]
        assert account("Expenses:Groceries:Costco").balance == 100

    def test_account_without_a_line(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBArgsError, match="no line"):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec", account="Assets:Checking")

    def test_unknown_account(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBMissingError):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec", account="Assets:Nope")

    @pytest.mark.parametrize("value", [None, 1, "yes"])
    def test_cleared_must_be_a_boolean(self, mgr, L, new_txn, value):
        txn = new_txn()
        with pytest.raises(DDBArgsError):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec", cleared=value)

    def test_deleted(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t")
        with pytest.raises(DDBTransactionStatusError):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec")

    def test_missing(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.clear_transaction(ledger_id=L, txn_id=gen_id(),
                                  creator="rec")

    def test_fenced_on_a_given_version(self, mgr, L, new_txn):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec", version=1)
        assert cleared(mgr.clear_transaction(
            ledger_id=L, txn_id=txn.txn_id, creator="rec",
            version=2)) == [True, True]

    def test_stale_read_is_retried(self, mgr, L, new_txn, monkeypatch):
        # Changed after DENAS read it: the fence fails, DENAS re-reads
        # consistently and clears the newer version, keeping its edit.
        txn = new_txn()
        stale = mgr._get_txn(L, txn.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="x")
        real = mgr._get_txn
        reads = []

        def first_stale(ledger_id, txn_id, *, consistent):
            reads.append(consistent)
            if len(reads) == 1:
                return stale
            return real(ledger_id, txn_id, consistent=consistent)

        monkeypatch.setattr(mgr, "_get_txn", first_stale)
        result = mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                       creator="rec")
        assert reads == [False, True]
        assert (result.version, result.payee) == (3, "x")
        assert cleared(result) == [True, True]

    def test_gives_up_if_it_keeps_changing(self, mgr, L, new_txn,
                                           monkeypatch):
        txn = new_txn()
        stale = mgr._get_txn(L, txn.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="a",
                             payee="x")
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        monkeypatch.setattr(mgr, "_get_txn", lambda *a, **k: stale)
        with pytest.raises(DDBTransactionConflictError):
            mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  creator="rec")

    def test_paths_fail_soft_after_the_write(self, mgr, L, new_txn,
                                             monkeypatch, get_raw):
        txn = new_txn()
        monkeypatch.setattr(mgr, "account_paths", lambda *a, **k: 1 / 0)
        result = mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id,
                                       creator="rec")
        assert [ln.path for ln in result.lines] == [None, None]
        assert get_raw(txn.PK, txn.SK)["version"] == {"N": "2"}


STORED_TXN_ATTRS = {"PK", "SK", "GSI1PK", "GSI1SK", "type", "type_version",
                    "creator", "created_at", "updated_at", "version",
                    "ledger_id", "txn_id", "txn_date", "lines", "source",
                    "rule_id", "status", "needs_review", "payee", "memo",
                    "tags", "history"}


class TestGetWithHistory:
    def test_no_history_by_default(self, mgr, L, new_txn):
        txn = new_txn()
        got = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id)
        assert got.history is None
        assert got.public_dict()["history"] is None
        assert line_paths(got) == GROCERY_PATHS

    def test_history_is_a_readable_list(self, mgr, L, new_txn, books):
        txn = new_txn()
        mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id, creator="rec")
        got = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  history=True)
        assert line_paths(got) == GROCERY_PATHS
        public = msgspec.to_builtins(got.public_dict())
        assert [h["version"] for h in public["history"]] == [1, 2]
        assert public["history"][1]["creator"] == "rec"
        assert public["history"][0]["transaction"]["lines"][0] == {
            "account_id": books.id("Expenses:Groceries"),
            "path": "Expenses:Groceries", "amount": 8000, "cleared": False}
        msgspec.json.encode(public)

    def test_one_account_read_for_lines_and_history(self, mgr, L, new_txn,
                                                    monkeypatch):
        txn = new_txn()
        mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id, creator="t",
                             payee="x")
        reads = []
        real = mgr._account_rows
        monkeypatch.setattr(mgr, "_account_rows",
                            lambda *a, **k: (reads.append(a), real(*a, **k))[1])
        mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True)
        assert len(reads) == 1

    def test_decoded_history_is_never_stored(self, mgr, L, new_txn):
        txn = new_txn()
        got = mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id,
                                  history=True)
        with pytest.raises(DDBInternalError):
            got.serialize()

    def test_history_must_be_a_boolean(self, mgr, L, new_txn):
        txn = new_txn()
        with pytest.raises(DDBArgsError):
            mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=1)

    def test_write_results_have_no_history(self, mgr, L, new_txn):
        txn = new_txn()
        assert txn.history is None
        assert mgr.edit_transaction(ledger_id=L, txn_id=txn.txn_id,
                                    creator="t", payee="x").history is None
        assert mgr.delete_transaction(ledger_id=L, txn_id=txn.txn_id,
                                      creator="t").history is None

    def test_get_transaction_history_is_gone(self, mgr):
        assert not hasattr(mgr, "get_transaction_history")

    def test_stored_row_keeps_its_shape(self, mgr, L, new_txn, get_raw):
        txn = new_txn()
        mgr.clear_transaction(ledger_id=L, txn_id=txn.txn_id, creator="rec")
        mgr.get_transaction(ledger_id=L, txn_id=txn.txn_id, history=True)
        raw = get_raw(txn.PK, txn.SK)
        assert set(raw) == STORED_TXN_ATTRS
        assert set(raw["history"]) == {"B"}
        for line in raw["lines"]["L"]:
            assert set(line["M"]) == {"account_id", "amount", "cleared"}
        for entry in json.loads(gzip.decompress(raw["history"]["B"])):
            for line in entry["transaction"]["lines"]:
                assert set(line) == {"account_id", "amount", "cleared"}
