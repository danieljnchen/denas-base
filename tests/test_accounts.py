# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Accounts: the tree, names and paths, Status, balances and totals."""

import pytest

from denas_base.const import MAX_ACCOUNT_DEPTH
from denas_base.errors import (
    ConditionFailed,
    DDBAccountMoveError,
    DDBAccountNotEmptyError,
    DDBAccountStatusError,
    DDBArgsError,
    DDBCorruptedError,
    DDBExistsError,
    DDBMissingError,
    DDBTopLevelAccountError,
    DDBTransactionConflictError,
    DDBVersionConflictError,
)
from denas_base.types import AccountNameMarker, AccountStatus, AccountType
from denas_base.util import gen_id


@pytest.fixture
def L(ctv):
    return ctv.ledger_id


def create(mgr, L, path, **kwargs):
    parent, _, name = path.rpartition(":")
    return mgr.create_account(ledger_id=L, parent=parent, name=name,
                              creator="tester", **kwargs)


def txn(mgr, L, *lines, date="2026-01-05"):
    return mgr.create_transaction(
        ledger_id=L, txn_date=date, creator="tester",
        lines=[{"account": a, "amount": n} for a, n in lines])


def marker_sks(scan_all):
    return sorted(r["SK"]["S"] for r in scan_all()
                  if r["type"]["S"] == "AccountNameMarker")


class TestCreate:
    def test_inherits_type_and_returns_path(self, mgr, L, ledger):
        account = create(mgr, L, "Expenses:Groceries", description="food")
        assert account.account_type == AccountType.EXPENSE
        assert account.parent_id == ledger.Expenses.account_id
        assert account.path == "Expenses:Groceries"
        assert account.status == AccountStatus.OPEN
        assert account.description == "food"
        assert (account.balance, account.num_lines, account.num_children,
                account.num_open_children) == (0, 0, 0, 0)

    def test_parent_by_id(self, mgr, L, ledger):
        account = mgr.create_account(ledger_id=L,
                                     parent=ledger.Assets.account_id,
                                     name="Checking", creator="tester")
        assert account.path == "Assets:Checking"

    def test_counts_on_the_parent_without_bumping_its_version(
            self, mgr, L, ledger, account):
        create(mgr, L, "Assets:Checking")
        create(mgr, L, "Assets:Savings")
        parent = account("Assets")
        assert (parent.num_children, parent.num_open_children) == (2, 2)
        assert parent.version == 1
        assert parent.updated_at > ledger.Assets.updated_at

    def test_writes_a_name_marker(self, mgr, L, ledger, scan_all):
        account = create(mgr, L, "Assets:Checking")
        assert (f"300#ACCOUNTNAME#{ledger.Assets.account_id}#checking"
                in marker_sks(scan_all))
        assert account.account_id

    def test_sibling_names_are_unique_ignoring_case(self, mgr, L, ledger):
        create(mgr, L, "Assets:Checking")
        with pytest.raises(DDBExistsError):
            create(mgr, L, "Assets:CHECKING")

    def test_same_name_under_different_parents(self, mgr, L, ledger):
        create(mgr, L, "Assets:Misc")
        create(mgr, L, "Expenses:Misc")

    def test_missing_parent(self, mgr, L, ledger):
        with pytest.raises(DDBMissingError):
            create(mgr, L, "Assets:Nope:Child")
        with pytest.raises(DDBMissingError):
            mgr.create_account(ledger_id=L, parent=gen_id(), name="x",
                               creator="tester")

    def test_not_under_a_closed_parent(self, mgr, L, ledger):
        create(mgr, L, "Expenses:Old")
        mgr.close_account(ledger_id=L, account="Expenses:Old")
        with pytest.raises(DDBAccountStatusError):
            create(mgr, L, "Expenses:Old:New")

    def test_closed_parent_is_also_a_write_condition(self, mgr, L, ledger,
                                                     monkeypatch):
        # A stale read that saw the parent OPEN still can't create under it.
        parent = create(mgr, L, "Expenses:Old")
        stale = mgr.get_account_row(L, parent.account_id)
        mgr.close_account(ledger_id=L, account="Expenses:Old")
        monkeypatch.setattr(mgr, "get_account_row",
                            lambda *a, **k: stale)
        monkeypatch.setattr(mgr, "account_ancestors", lambda *a, **k: [])
        with pytest.raises(DDBAccountStatusError):
            create(mgr, L, "Expenses:Old:New")

    def test_depth_limit(self, mgr, L, ledger):
        path = "Assets"
        for i in range(MAX_ACCOUNT_DEPTH - 1):
            path = create(mgr, L, f"{path}:L{i}").path
        with pytest.raises(DDBArgsError):
            create(mgr, L, f"{path}:TooDeep")

    @pytest.mark.parametrize("name", ["", "a:b", "a#b", " padded", "x" * 129])
    def test_invalid_names(self, mgr, L, ledger, name):
        with pytest.raises(DDBArgsError):
            mgr.create_account(ledger_id=L, parent="Assets", name=name,
                               creator="tester")

    def test_accounts_are_per_ledger(self, ctv, mgr, L, ledger):
        mgr.create_ledger(ledger_id=ctv.other_ledger_id, name="Biz",
                          description="", currency="USD", decimals=2,
                          creator="tester")
        mine = create(mgr, L, "Assets:Checking")
        with pytest.raises(DDBMissingError):
            mgr.get_account(ledger_id=ctv.other_ledger_id,
                            account=mine.account_id)


class TestPaths:
    def test_resolves_ignoring_case(self, mgr, L, books):
        assert mgr.resolve_account_id(L, "expenses:GROCERIES:costco") == \
            books.id("Expenses:Groceries:Costco")

    def test_id_is_passed_through(self, mgr, L, books):
        account_id = books.id("Assets:Checking")
        assert mgr.resolve_account_id(L, account_id) == account_id

    @pytest.mark.parametrize("path", ["", "Assets:", ":Assets", "Assets::x"])
    def test_malformed(self, mgr, L, books, path):
        with pytest.raises(DDBArgsError):
            mgr.resolve_account_id(L, path)

    def test_unknown(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.resolve_account_id(L, "Assets:Nope")

    def test_get_by_path_or_id_returns_both(self, mgr, L, books, account):
        by_path = account("Expenses:Groceries:Costco")
        by_id = account(by_path.account_id)
        assert by_path == by_id
        assert by_id.path == "Expenses:Groceries:Costco"

    def test_list_accounts(self, mgr, L, books):
        paths = [a.path for a in mgr.list_accounts(ledger_id=L)]
        assert paths == sorted(paths, key=str.casefold)
        assert "Expenses:Groceries:Costco" in paths
        assert len(paths) == 12


class TestBalanceAndTotal:
    def test_balance_is_own_lines_and_total_rolls_up(self, mgr, L, books,
                                                     account):
        txn(mgr, L, ("Expenses:Groceries:Costco", 8000),
            ("Liabilities:Visa", 8000))
        txn(mgr, L, ("Expenses:Groceries", 500), ("Assets:Checking", -500))

        groceries = account("Expenses:Groceries")
        assert groceries.balance == 500
        assert groceries.total == 8500
        expenses = account("Expenses")
        assert (expenses.balance, expenses.total) == (0, 8500)
        assert account("Expenses:Groceries:Costco").total == 8000

    def test_negative_balances(self, mgr, L, books, account):
        txn(mgr, L, ("Expenses:Groceries", 500), ("Assets:Checking", -500))
        assert account("Assets:Checking").balance == -500
        assert account("Assets").total == -500

    def test_closed_children_count_toward_totals(self, mgr, L, books,
                                                 account):
        txn(mgr, L, ("Expenses:Groceries:Costco", 300),
            ("Liabilities:Visa", 300))
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        assert account("Expenses").total == 300

    def test_balance_changes_never_bump_version(self, mgr, L, books, account):
        before = account("Assets:Checking")
        txn(mgr, L, ("Expenses:Groceries", 500), ("Assets:Checking", -500))
        after = account("Assets:Checking")
        assert after.version == before.version
        assert after.updated_at > before.updated_at
        assert after.num_lines == 1


class TestRename:
    def test_swaps_markers(self, mgr, L, books, scan_all, account):
        renamed = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     name="Chase", creator="tester")
        assert renamed.path == "Assets:Chase"
        assert renamed.version == 2
        sks = marker_sks(scan_all)
        parent = books.id("Assets")
        assert f"300#ACCOUNTNAME#{parent}#chase" in sks
        assert f"300#ACCOUNTNAME#{parent}#checking" not in sks
        with pytest.raises(DDBMissingError):
            account("Assets:Checking")
        # The old name is free again.
        create(mgr, L, "Assets:Checking")

    def test_descendant_paths_follow(self, mgr, L, books, account):
        mgr.update_account(ledger_id=L, account="Expenses:Groceries",
                           name="Food", creator="tester")
        assert account(books.id("Expenses:Groceries:Costco")).path == \
            "Expenses:Food:Costco"

    def test_case_only_change_keeps_the_marker(self, mgr, L, books,
                                               scan_all):
        before = marker_sks(scan_all)
        renamed = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     name="CHECKING", creator="tester")
        assert renamed.name == "CHECKING"
        assert marker_sks(scan_all) == before

    def test_same_name_is_a_no_op(self, mgr, L, books):
        same = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                  name="Checking", creator="tester")
        assert same.version == 1

    def test_name_taken(self, mgr, L, books):
        with pytest.raises(DDBExistsError):
            mgr.update_account(ledger_id=L, account="Assets:Checking",
                               name="savings", creator="tester")

    def test_top_level_refused(self, mgr, L, books):
        with pytest.raises(DDBTopLevelAccountError):
            mgr.update_account(ledger_id=L, account="Assets", name="Stuff",
                               creator="tester")

    def test_closed_accounts_can_be_renamed(self, mgr, L, books):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        assert mgr.update_account(ledger_id=L, account="Assets:Savings",
                                  name="Old Savings",
                                  creator="tester").status == "CLOSED"

    def test_version_conflict(self, mgr, L, books):
        mgr.update_account(ledger_id=L, account="Assets:Checking",
                           description="x", creator="tester")
        with pytest.raises(DDBVersionConflictError):
            mgr.update_account(ledger_id=L, account="Assets:Checking",
                               name="Chase", creator="tester", version=1)

    def test_stale_read_is_retried(self, mgr, L, books, monkeypatch, account):
        # DENAS read version 1, but the Account moved on before the write:
        # the fence fails, DENAS re-reads consistently and succeeds.
        account_id = books.id("Assets:Checking")
        stale = mgr.get_account_row(L, account_id)
        mgr.update_account(ledger_id=L, account=account_id, description="x", creator="tester")
        real = mgr.get_account_row
        reads = []

        def first_stale(ledger_id, aid, *, consistent=False):
            reads.append(consistent)
            if aid == account_id and len(reads) == 1:
                return stale
            return real(ledger_id, aid, consistent=consistent)

        monkeypatch.setattr(mgr, "get_account_row", first_stale)
        renamed = mgr.update_account(ledger_id=L, account=account_id,
                                     name="Chase", creator="tester")
        assert renamed.version == 3
        assert reads[1] is True

    def test_gives_up_if_it_keeps_changing(self, mgr, L, books, monkeypatch,
                                           account):
        # Every read is stale, so every fenced write loses. Without a caller
        # version that is contention: DDBTransactionConflictError, safe to
        # retry unchanged.
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        account_id = books.id("Assets:Checking")
        stale = mgr.get_account_row(L, account_id)
        mgr.update_account(ledger_id=L, account=account_id, description="x",
                           creator="tester")
        real = mgr.get_account_row
        monkeypatch.setattr(
            mgr, "get_account_row",
            lambda ledger_id, aid, *, consistent=False: (
                stale if aid == account_id
                else real(ledger_id, aid, consistent=consistent)))
        with pytest.raises(DDBTransactionConflictError):
            mgr.update_account(ledger_id=L, account=account_id,
                               name="Chase", creator="tester")
        with pytest.raises(DDBTransactionConflictError):
            mgr.close_account(ledger_id=L, account=account_id)
        monkeypatch.undo()
        checking = account(account_id)
        assert (checking.name, checking.version) == ("Checking", 2)
        # A caller's version that doesn't match is still a version conflict.
        with pytest.raises(DDBVersionConflictError):
            mgr.update_account(ledger_id=L, account=account_id,
                               name="Chase", creator="tester", version=1)


class TestMove:
    def test_moves_and_updates_both_parents(self, mgr, L, books, account):
        moved = mgr.move_account(ledger_id=L,
                                 account="Expenses:Groceries:Costco",
                                 new_parent="Expenses", creator="tester")
        assert moved.path == "Expenses:Costco"
        assert moved.version == 2
        groceries = account("Expenses:Groceries")
        assert (groceries.num_children, groceries.num_open_children) == (0, 0)
        expenses = account("Expenses")
        assert (expenses.num_children, expenses.num_open_children) == (2, 2)
        assert groceries.version == 1

    def test_closed_account_moves_without_touching_open_counts(
            self, mgr, L, books, account):
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        mgr.move_account(ledger_id=L, account="Expenses:Groceries:Costco",
                         new_parent="Expenses", creator="tester")
        expenses = account("Expenses")
        assert (expenses.num_children, expenses.num_open_children) == (2, 1)

    def test_moves_the_subtree(self, mgr, L, books, account):
        create(mgr, L, "Expenses:Food")
        mgr.move_account(ledger_id=L, account="Expenses:Groceries",
                         new_parent="Expenses:Food", creator="tester")
        assert account(books.id("Expenses:Groceries:Costco")).path == \
            "Expenses:Food:Groceries:Costco"

    def test_move_down_its_own_parents_subtree(self, mgr, L, books, account):
        # The old parent is also an ancestor of the new parent.
        create(mgr, L, "Expenses:Groceries:Bulk")
        mgr.move_account(ledger_id=L, account="Expenses:Groceries:Costco",
                         new_parent="Expenses:Groceries:Bulk",
                         creator="tester")
        assert account(books.id("Expenses:Groceries:Costco")).path == \
            "Expenses:Groceries:Bulk:Costco"
        groceries = account("Expenses:Groceries")
        assert groceries.num_children == 1

    def test_not_under_itself_or_a_descendant(self, mgr, L, books):
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Expenses:Groceries",
                             new_parent="Expenses:Groceries:Costco",
                             creator="tester")
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Expenses:Groceries",
                             new_parent="Expenses:Groceries",
                             creator="tester")

    def test_not_across_types(self, mgr, L, books):
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Assets:Checking",
                             new_parent="Liabilities", creator="tester")

    def test_not_under_a_closed_parent(self, mgr, L, books):
        create(mgr, L, "Assets:Old")
        mgr.close_account(ledger_id=L, account="Assets:Old")
        with pytest.raises(DDBAccountStatusError):
            mgr.move_account(ledger_id=L, account="Assets:Checking",
                             new_parent="Assets:Old", creator="tester")

    def test_name_taken_under_new_parent(self, mgr, L, books):
        create(mgr, L, "Expenses:Costco")
        with pytest.raises(DDBExistsError):
            mgr.move_account(ledger_id=L,
                             account="Expenses:Groceries:Costco",
                             new_parent="Expenses", creator="tester")

    def test_top_level_refused(self, mgr, L, books):
        with pytest.raises(DDBTopLevelAccountError):
            mgr.move_account(ledger_id=L, account="Expenses",
                             new_parent="Expenses:Groceries",
                             creator="tester")

    def test_to_the_current_parent_is_a_no_op(self, mgr, L, books):
        same = mgr.move_account(ledger_id=L, account="Assets:Checking",
                                new_parent="Assets", creator="tester")
        assert same.version == 1

    def test_crossing_moves_conflict_instead_of_looping(
            self, mgr, L, ledger, monkeypatch, account):
        # A and B are siblings. Move A under B, while (stale) DENAS thinks B
        # is still a direct child of Expenses when moving B under A's child.
        a = create(mgr, L, "Expenses:A")
        create(mgr, L, "Expenses:A:A1")
        b = create(mgr, L, "Expenses:B")
        create(mgr, L, "Expenses:B:B1")
        stale_a = mgr.get_account_row(L, a.account_id)

        # Move A under B:B1.
        mgr.move_account(ledger_id=L, account="Expenses:A",
                         new_parent="Expenses:B:B1", creator="tester")

        # Now move B under A:A1, with the ancestor chain of A1 read stale
        # (as if read before the first move committed): [A, Expenses].
        real_ancestors = mgr.account_ancestors
        calls = []

        def stale_chain(ledger_id, acct):
            calls.append(1)
            if len(calls) == 1:
                return [stale_a,
                        mgr.get_account_row(L, stale_a.parent_id)]
            return real_ancestors(ledger_id, acct)

        monkeypatch.setattr(mgr, "account_ancestors", stale_chain)
        # The condition check on A's parent_id fails; DENAS re-reads, sees B
        # in the chain and refuses.
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account=b.account_id,
                             new_parent="Expenses:B:B1:A:A1",
                             creator="tester")
        assert len(calls) == 2
        assert account(b.account_id).path == "Expenses:B"


class TestCloseAndReopen:
    def test_close(self, mgr, L, books, account):
        closed = mgr.close_account(ledger_id=L, account="Assets:Savings")
        assert closed.status == AccountStatus.CLOSED
        assert closed.version == 2
        parent = account("Assets")
        assert (parent.num_children, parent.num_open_children) == (2, 1)

    def test_asset_with_a_balance_cannot_close(self, mgr, L, books):
        txn(mgr, L, ("Assets:Savings", 100), ("Income:Salary", 100))
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account="Assets:Savings")

    def test_liability_with_a_balance_cannot_close(self, mgr, L, books):
        txn(mgr, L, ("Expenses:Groceries", 100), ("Liabilities:Visa", 100))
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account="Liabilities:Visa")

    @pytest.mark.parametrize("path", ["Expenses:Groceries:Costco",
                                      "Income:Salary",
                                      "Equity:Opening Balances"])
    def test_income_equity_expense_close_with_any_balance(self, mgr, L, books,
                                                          path):
        txn(mgr, L, ("Expenses:Groceries:Costco", 100),
            ("Liabilities:Visa", 100))
        txn(mgr, L, ("Assets:Checking", 100), ("Income:Salary", 100))
        txn(mgr, L, ("Assets:Checking", 100),
            ("Equity:Opening Balances", 100))
        assert mgr.close_account(ledger_id=L, account=path).status == "CLOSED"

    def test_asset_back_to_zero_can_close(self, mgr, L, books):
        txn(mgr, L, ("Assets:Savings", 100), ("Income:Salary", 100))
        txn(mgr, L, ("Assets:Savings", -100), ("Assets:Checking", 100))
        mgr.close_account(ledger_id=L, account="Assets:Savings")

    def test_not_with_an_open_child(self, mgr, L, books):
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account="Expenses:Groceries")
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        mgr.close_account(ledger_id=L, account="Expenses:Groceries")

    def test_balance_condition_is_atomic(self, mgr, L, books, monkeypatch):
        # A stale read showing zero still can't close a nonzero ASSET.
        account_id = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, account_id)
        txn(mgr, L, ("Assets:Savings", 100), ("Income:Salary", 100))
        monkeypatch.setattr(mgr, "get_account_row", lambda *a, **k: stale)
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account=account_id)

    def test_top_level_refused(self, mgr, L, books):
        with pytest.raises(DDBTopLevelAccountError):
            mgr.close_account(ledger_id=L, account="Income")

    def test_close_twice(self, mgr, L, books):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        with pytest.raises(DDBAccountStatusError):
            mgr.close_account(ledger_id=L, account="Assets:Savings")

    def test_reopen(self, mgr, L, books, account):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        reopened = mgr.reopen_account(ledger_id=L, account="Assets:Savings")
        assert reopened.status == AccountStatus.OPEN
        assert account("Assets").num_open_children == 2

    def test_reopen_needs_an_open_parent(self, mgr, L, books):
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        mgr.close_account(ledger_id=L, account="Expenses:Groceries")
        with pytest.raises(DDBAccountStatusError):
            mgr.reopen_account(ledger_id=L,
                               account="Expenses:Groceries:Costco")

    def test_reopen_only_closed(self, mgr, L, books):
        with pytest.raises(DDBAccountStatusError):
            mgr.reopen_account(ledger_id=L, account="Assets:Savings")


class TestDelete:
    def test_tombstone_frees_the_name(self, mgr, L, books, account,
                                      scan_all):
        account_id = books.id("Assets:Savings")
        deleted = mgr.delete_account(ledger_id=L, account="Assets:Savings")
        assert deleted.status == AccountStatus.DELETED
        assert account(account_id).status == AccountStatus.DELETED
        with pytest.raises(DDBMissingError):
            account("Assets:Savings")
        assert not any(sk.endswith("#savings")
                       for sk in marker_sks(scan_all))
        create(mgr, L, "Assets:Savings")
        parent = account("Assets")
        assert (parent.num_children, parent.num_open_children) == (2, 2)

    def test_counts_on_parent(self, mgr, L, books, account):
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        parent = account("Assets")
        assert (parent.num_children, parent.num_open_children) == (1, 1)

    def test_closed_account_delete_leaves_open_count(self, mgr, L, books,
                                                     account):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        parent = account("Assets")
        assert (parent.num_children, parent.num_open_children) == (1, 1)

    def test_not_with_lines(self, mgr, L, books):
        t = txn(mgr, L, ("Assets:Savings", 100), ("Assets:Checking", -100))
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.delete_account(ledger_id=L, account="Assets:Savings")
        # Deleting the Transaction removes its lines.
        mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id, creator="t")
        mgr.delete_account(ledger_id=L, account="Assets:Savings")

    def test_not_with_children(self, mgr, L, books):
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.delete_account(ledger_id=L, account="Expenses:Groceries")

    def test_deleted_children_do_not_count(self, mgr, L, books):
        mgr.delete_account(ledger_id=L, account="Expenses:Groceries:Costco")
        mgr.delete_account(ledger_id=L, account="Expenses:Groceries")

    def test_top_level_refused(self, mgr, L, books):
        with pytest.raises(DDBTopLevelAccountError):
            mgr.delete_account(ledger_id=L, account="Assets")

    def test_deleted_is_final(self, mgr, L, books):
        account_id = books.id("Assets:Savings")
        mgr.delete_account(ledger_id=L, account=account_id)
        for op in (
            lambda: mgr.reopen_account(ledger_id=L, account=account_id),
            lambda: mgr.close_account(ledger_id=L, account=account_id),
            lambda: mgr.delete_account(ledger_id=L, account=account_id),
            lambda: mgr.update_account(ledger_id=L, account=account_id,
                                       name="x", creator="t"),
            lambda: mgr.move_account(ledger_id=L, account=account_id,
                                     new_parent="Assets:Checking",
                                     creator="t"),
            lambda: mgr.update_account(ledger_id=L, account=account_id,
                                       description="x", creator="tester"),
        ):
            with pytest.raises(DDBAccountStatusError):
                op()

    def test_deleted_account_is_listed_only_on_request(self, mgr, L, books):
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        assert "Assets:Savings" not in [
            a.path for a in mgr.list_accounts(ledger_id=L)]
        assert "Assets:Savings" in [
            a.path for a in mgr.list_accounts(ledger_id=L,
                                              include_deleted=True)]


@pytest.fixture
def count_transacts(mgr, monkeypatch):
    """Count transact_write_items calls; retry backoff is skipped."""
    monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
    real = mgr.dynamodb_client.transact_write_items
    calls = []

    def _counted(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                        _counted)
    return calls


class TestMissingNameMarker:
    """A marker missing, or naming another Account, is corruption: the write
    fails at once with DDBCorruptedError instead of retrying until it gives
    up with DDBTransactionConflictError."""

    def lose_marker(self, mgr, L, ctv, path):
        acct = mgr.get_account(ledger_id=L, account=path)
        mgr.dynamodb_client.delete_item(
            TableName=ctv.table_name,
            Key={"PK": {"S": f"LEDGER#{L}"},
                 "SK": {"S": mgr.marker_sk(acct.parent_id, acct.name)}})
        return acct

    def test_delete(self, mgr, L, ctv, books, account, count_transacts):
        acct = self.lose_marker(mgr, L, ctv, "Assets:Savings")
        with pytest.raises(DDBCorruptedError,
                           match=rf"{acct.account_id}.*'Savings'.*missing"):
            mgr.delete_account(ledger_id=L, account=acct.account_id)
        assert len(count_transacts) == 1
        assert account(acct.account_id).status == AccountStatus.OPEN

    def test_rename(self, mgr, L, ctv, books, account, count_transacts):
        acct = self.lose_marker(mgr, L, ctv, "Assets:Savings")
        with pytest.raises(DDBCorruptedError, match="missing"):
            mgr.update_account(ledger_id=L, account=acct.account_id,
                               name="Rainy Day", creator="tester")
        assert len(count_transacts) == 1
        assert account(acct.account_id).name == "Savings"

    def test_move(self, mgr, L, ctv, books, account, count_transacts):
        acct = self.lose_marker(mgr, L, ctv, "Expenses:Groceries:Costco")
        with pytest.raises(DDBCorruptedError, match="missing"):
            mgr.move_account(ledger_id=L, account=acct.account_id,
                             new_parent="Expenses", creator="tester")
        assert len(count_transacts) == 1
        assert account(acct.account_id).parent_id == acct.parent_id

    def test_marker_naming_another_account(self, mgr, L, ctv, books,
                                           put_raw, count_transacts):
        acct = mgr.get_account(ledger_id=L, account="Assets:Savings")
        other = books.id("Assets:Checking")
        put_raw(AccountNameMarker(ledger_id=L, parent_id=acct.parent_id,
                                  name_key="savings", account_id=other,
                                  creator="tester").serialize())
        with pytest.raises(DDBCorruptedError,
                           match=f"names Account {other}"):
            mgr.delete_account(ledger_id=L, account=acct.account_id)
        assert len(count_transacts) == 1

    def test_own_marker_failing_is_retried(self, mgr, L, books, account,
                                           monkeypatch):
        # A marker that is present and names this Account isn't corruption,
        # so a failure on it re-reads and tries again.
        acct = mgr.get_account(ledger_id=L, account="Assets:Savings")
        marker = AccountNameMarker(ledger_id=L, parent_id=acct.parent_id,
                                   name_key="savings",
                                   account_id=acct.account_id,
                                   creator="tester")
        real = mgr.transact
        calls = []

        def _first_fails(items, *, what):
            calls.append(what)
            if len(calls) == 1:
                raise ConditionFailed({1: marker})
            return real(items, what=what)

        monkeypatch.setattr(mgr, "transact", _first_fails)
        mgr.delete_account(ledger_id=L, account=acct.account_id)
        assert len(calls) == 2
        assert account(acct.account_id).status == AccountStatus.DELETED

    def test_normal_paths_write_once(self, mgr, L, books, account,
                                     count_transacts):
        mgr.update_account(ledger_id=L, account="Assets:Savings",
                           name="Rainy Day", creator="tester")
        mgr.move_account(ledger_id=L, account="Expenses:Groceries:Costco",
                         new_parent="Expenses", creator="tester")
        mgr.delete_account(ledger_id=L, account="Assets:Rainy Day")
        assert len(count_transacts) == 3
        assert account("Expenses:Costco").parent_id == books.id("Expenses")


class TestParentWritesNeverUpsert:
    def test_counter_update_on_missing_parent_fails(self, mgr, L, books,
                                                    get_raw):
        ghost = gen_id()
        entry = mgr._counter_entry(L, ghost, children=1)
        with pytest.raises(ConditionFailed):
            mgr.transact([{"Update": entry}], what="test")
        assert get_raw(f"LEDGER#{L}", f"200#ACCOUNT#{ghost}") is None


class TestUpdateAccount:
    def test_description(self, mgr, L, books):
        updated = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     description="Chase ...1234", creator="tester")
        assert updated.description == "Chase ...1234"
        cleared = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     description=None, version=2, creator="tester")
        assert cleared.description is None and cleared.version == 3

    def test_top_level_description_is_allowed(self, mgr, L, books):
        mgr.update_account(ledger_id=L, account="Assets", description="x", creator="tester")


class TestUpdateNameAndDescription:
    def test_both_in_one_write(self, mgr, L, books, monkeypatch, scan_all):
        writes = []
        real = mgr.transact
        monkeypatch.setattr(mgr, "transact",
                            lambda items, **k: (writes.append(items),
                                                real(items, **k))[1])
        updated = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     name="Chase", description="...1234",
                                     creator="tester")
        assert (updated.path, updated.description, updated.version) == (
            "Assets:Chase", "...1234", 2)
        assert len(writes) == 1
        assert f"300#ACCOUNTNAME#{books.id('Assets')}#chase" in marker_sks(
            scan_all)

    def test_failed_rename_leaves_the_description(self, mgr, L, books,
                                                  account):
        with pytest.raises(DDBExistsError):
            mgr.update_account(ledger_id=L, account="Assets:Checking",
                               name="savings", description="new",
                               creator="tester")
        checking = account("Assets:Checking")
        assert (checking.description, checking.version) == (None, 1)

    def test_same_name_writes_only_the_description(self, mgr, L, books,
                                                   scan_all):
        before = marker_sks(scan_all)
        updated = mgr.update_account(ledger_id=L, account="Assets:Checking",
                                     name="Checking", description="x",
                                     creator="tester")
        assert (updated.description, updated.version) == ("x", 2)
        assert marker_sks(scan_all) == before

    def test_needs_a_name_or_a_description(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.update_account(ledger_id=L, account="Assets:Checking",
                               creator="tester")

    def test_creator_is_validated(self, mgr, L, books):
        with pytest.raises(DDBArgsError):
            mgr.update_account(ledger_id=L, account="Assets:Checking",
                               description="x", creator="")

    def test_top_level_name_refused_with_its_description(self, mgr, L, books,
                                                         account):
        with pytest.raises(DDBTopLevelAccountError):
            mgr.update_account(ledger_id=L, account="Assets", name="Stuff",
                               description="x", creator="tester")
        assert account("Assets").description is None

    def test_rename_account_is_gone(self, mgr):
        assert not hasattr(mgr, "rename_account")


class TestListFilters:
    def test_subtree_by_path_or_id(self, mgr, L, books):
        by_path = [a.path for a in mgr.list_accounts(
            ledger_id=L, account="expenses:groceries")]
        assert by_path == ["Expenses:Groceries", "Expenses:Groceries:Costco"]
        by_id = [a.path for a in mgr.list_accounts(
            ledger_id=L, account=books.id("Expenses:Groceries"))]
        assert by_id == by_path

    def test_whole_tree_under_a_top_level_account(self, mgr, L, books):
        paths = [a.path for a in mgr.list_accounts(ledger_id=L,
                                                   account="Assets")]
        assert paths == ["Assets", "Assets:Checking", "Assets:Savings"]

    def test_status(self, mgr, L, books):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        assert [a.path for a in mgr.list_accounts(
            ledger_id=L, status="CLOSED")] == ["Assets:Savings"]
        open_paths = [a.path for a in mgr.list_accounts(
            ledger_id=L, status=AccountStatus.OPEN)]
        assert "Assets:Savings" not in open_paths
        assert len(open_paths) == 11

    def test_both_filters(self, mgr, L, books):
        mgr.close_account(ledger_id=L, account="Assets:Savings")
        assert [a.path for a in mgr.list_accounts(
            ledger_id=L, account="Assets", status="OPEN")] == [
                "Assets", "Assets:Checking"]

    def test_totals_include_what_the_filters_leave_out(self, mgr, L, books):
        txn(mgr, L, ("Expenses:Groceries:Costco", 500),
            ("Liabilities:Visa", 500))
        mgr.close_account(ledger_id=L, account="Expenses:Groceries:Costco")
        listed = mgr.list_accounts(ledger_id=L, account="Expenses:Groceries",
                                   status="OPEN")
        assert [(a.path, a.total) for a in listed] == [
            ("Expenses:Groceries", 500)]

    def test_deleted_needs_include_deleted(self, mgr, L, books):
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        with pytest.raises(DDBArgsError):
            mgr.list_accounts(ledger_id=L, status="DELETED")
        assert [a.path for a in mgr.list_accounts(
            ledger_id=L, status="DELETED", include_deleted=True)] == [
                "Assets:Savings"]

    def test_deleted_account_by_id(self, mgr, L, books):
        savings = books.id("Assets:Savings")
        mgr.delete_account(ledger_id=L, account=savings)
        assert mgr.list_accounts(ledger_id=L, account=savings) == []
        assert [a.account_id for a in mgr.list_accounts(
            ledger_id=L, account=savings, include_deleted=True)] == [savings]

    @pytest.mark.parametrize("status", ["open", "PAUSED", 3])
    def test_bad_status(self, mgr, L, books, status):
        with pytest.raises(DDBArgsError):
            mgr.list_accounts(ledger_id=L, status=status)

    def test_unknown_account(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.list_accounts(ledger_id=L, account="Assets:Nope")
        with pytest.raises(DDBMissingError):
            mgr.list_accounts(ledger_id=L, account=gen_id())

    def test_account_the_query_missed(self, mgr, L, books, monkeypatch):
        # Just created, so not yet in the eventually consistent query.
        new = create(mgr, L, "Assets:Checking:Joint")
        real = mgr._account_rows

        def stale(ledger_id, **kwargs):
            rows = real(ledger_id, **kwargs)
            rows.pop(new.account_id)
            return rows

        monkeypatch.setattr(mgr, "_account_rows", stale)
        assert [a.path for a in mgr.list_accounts(
            ledger_id=L, account=new.account_id)] == ["Assets:Checking:Joint"]


class TestAccountPaths:
    def test_every_account_by_id(self, mgr, L, books):
        paths = mgr.account_paths(L)
        assert paths == {i: p for p, i in books.ids.items()}

    def test_deleted_accounts_are_left_out(self, mgr, L, books):
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        paths = mgr.account_paths(L, [books.id("Assets:Savings")])
        assert books.id("Assets:Savings") not in paths

    def test_unknown_ids_are_left_out(self, mgr, L, books):
        ghost = gen_id()
        assert ghost not in mgr.account_paths(L, [ghost])
