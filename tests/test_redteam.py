# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Red-team tests: adversarial inputs, stale reads, contention and boundary
values."""

import datetime as dt
import random
import time
from collections import Counter

import pytest
from botocore.exceptions import ClientError

from denas_base.const import (
    ACCOUNT_NAME_SK_PREFIX,
    MAX_ABS_AMOUNT,
    MAX_ACCOUNT_DEPTH,
)
from denas_base.errors import (
    DDBAccountMoveError,
    DDBAccountNotEmptyError,
    DDBAccountStatusError,
    DDBArgsError,
    DDBCorruptedError,
    DDBError,
    DDBExistsError,
    DDBInternalError,
    DDBMissingError,
    DDBRuleStatusError,
    DDBTopLevelAccountError,
    DDBTransactionConflictError,
    DDBTransactionStatusError,
    DDBVersionConflictError,
)
from denas_base.mixins import Schedule
from denas_base.types import (
    AccountStatus,
    AccountType,
    RuleStatus,
    TxnStatus,
    decode_history,
)
from denas_base.types.transaction import drop_line_paths
from denas_base.util import (
    account_name_key,
    encode_pagination_cursor,
    gen_id,
)

D = dt.date


@pytest.fixture
def L(ctv):
    return ctv.ledger_id


def lines(*pairs):
    return [{"account": a, "amount": n} for a, n in pairs]


def txn(mgr, L, *pairs, date="2026-01-05", **kw):
    return mgr.create_transaction(ledger_id=L, txn_date=date, creator="rt",
                                  lines=lines(*pairs), **kw)


# ----------------------------------------------------------------------
# Whole-ledger invariant checker
# ----------------------------------------------------------------------

def name_markers(mgr, L):
    return mgr.query_all({
        "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :sk)",
        "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
        "ExpressionAttributeValues": {
            ":pk": mgr.ts.serialize(mgr.ledger_pk(L)),
            ":sk": mgr.ts.serialize(ACCOUNT_NAME_SK_PREFIX),
        },
    })


def check_invariants(mgr, L):
    """Recompute every derived value from the rows and compare."""
    rows, cursor = [], None
    while True:
        page, cursor = mgr.dump_ledger(ledger_id=L, cursor=cursor)
        rows.extend(page)
        if cursor is None:
            break
    accounts = {r.account_id: r for r in rows if type(r).__name__ == "Account"}
    txns = [r for r in rows if type(r).__name__ == "Transaction"]
    # Dumps leave the name markers out; read them from the table.
    assert not any(type(r).__name__ == "AccountNameMarker" for r in rows)
    markers = name_markers(mgr, L)

    bal, nlines = Counter(), Counter()
    for t in txns:
        sig = 0
        for ln in t.lines:
            sig += accounts[ln.account_id].account_type.equation_sign * \
                ln.amount
        assert sig == 0, f"txn {t.txn_id} breaks the equation"
        assert len({ln.account_id for ln in t.lines}) >= 2
        if t.status == TxnStatus.ACTIVE:
            for ln in t.lines:
                bal[ln.account_id] += ln.amount
                nlines[ln.account_id] += 1
            assert t.GSI1PK is not None
            assert (t.GSI2PK is not None) == t.needs_review
        else:
            assert t.GSI1PK is None and t.GSI2PK is None
        hist = decode_history(t.history)
        assert [h.version for h in hist] == list(range(1, t.version + 1))
        # Every entry carries a whole snapshot, and the last one is the row.
        assert all(h.transaction for h in hist), t.txn_id
        public = {k: v for k, v in t.public_dict().items() if k != "history"}
        public["lines"] = [{k: v for k, v in ln.items() if k != "path"}
                           for ln in public["lines"]]
        assert hist[-1].transaction == public, t.txn_id

    children, open_children = Counter(), Counter()
    for a in accounts.values():
        if a.parent_id is not None and a.status != AccountStatus.DELETED:
            children[a.parent_id] += 1
            if a.status == AccountStatus.OPEN:
                open_children[a.parent_id] += 1
    for a in accounts.values():
        assert a.balance == bal[a.account_id], a.name
        assert a.num_lines == nlines[a.account_id], a.name
        assert a.num_children == children[a.account_id], a.name
        assert a.num_open_children == open_children[a.account_id], a.name
        if a.status == AccountStatus.CLOSED:
            assert open_children[a.account_id] == 0
        # no cycles, type inherited
        seen, p = {a.account_id}, a.parent_id
        top = a
        while p is not None:
            assert p not in seen, "cycle"
            seen.add(p)
            top = accounts[p]
            p = top.parent_id
        assert top.account_type == a.account_type

    live = {a.account_id for a in accounts.values()
            if a.status != AccountStatus.DELETED}
    by_account = Counter(m.account_id for m in markers)
    assert set(by_account) == live
    assert all(n == 1 for n in by_account.values())
    for m in markers:
        a = accounts[m.account_id]
        assert m.parent_id == (a.parent_id or "ROOT")
        assert m.name_key == account_name_key(a.name)
    return accounts, txns


# ----------------------------------------------------------------------
# Equation, amounts, lines
# ----------------------------------------------------------------------

class TestEquationAndAmounts:
    @pytest.mark.parametrize("pairs,ok", [
        ((("Income:Salary", 100), ("Expenses:Groceries", 100)), True),
        ((("Assets:Checking", 100), ("Expenses:Groceries", 100)), False),
        ((("Assets:Checking", 100), ("Assets:Savings", -100)), True),
        ((("Liabilities:Visa", -5), ("Equity:Opening Balances", 5)), True),
        ((("Liabilities:Visa", 5), ("Equity:Opening Balances", 5)), False),
        ((("Assets:Checking", 1), ("Assets:Checking", -1)), False),
        ((("Assets:Checking", 3), ("Assets:Checking", -3),
          ("Assets:Savings", 2), ("Assets:Savings", -2)), True),
    ])
    def test_equation(self, mgr, L, books, pairs, ok):
        if ok:
            txn(mgr, L, *pairs)
        else:
            with pytest.raises(DDBArgsError):
                txn(mgr, L, *pairs)
        check_invariants(mgr, L)

    @pytest.mark.parametrize("amount", [MAX_ABS_AMOUNT, -MAX_ABS_AMOUNT])
    def test_amount_limits_accepted(self, mgr, L, books, amount):
        txn(mgr, L, ("Assets:Checking", amount), ("Assets:Savings", -amount))
        a = mgr.get_account(ledger_id=L, account="Assets:Checking")
        assert a.balance == amount and isinstance(a.balance, int)

    @pytest.mark.parametrize("amount", [MAX_ABS_AMOUNT + 1, True, 1.0, "1",
                                        0, -0, None])
    def test_amount_limits_refused(self, mgr, L, books, amount):
        with pytest.raises(DDBArgsError):
            mgr.create_transaction(
                ledger_id=L, txn_date="2026-01-01", creator="rt",
                lines=[{"account": "Assets:Checking", "amount": amount},
                       {"account": "Assets:Savings", "amount": 1}])

    def test_balance_beyond_2_53_is_exact(self, mgr, L, books):
        # Many max lines on one account: the balance passes 2**53 and must
        # stay exact through DynamoDB Decimals.
        big = MAX_ABS_AMOUNT
        txn(mgr, L, *[("Assets:Checking", big)] * 10,
            ("Assets:Savings", -big * 10 // 10), *[("Assets:Savings", -big)]
            * 9)
        a = mgr.get_account(ledger_id=L, account="Assets:Checking")
        assert a.balance == big * 10
        check_invariants(mgr, L)

    def test_49_lines_ok_50_refused(self, mgr, L, books):
        ok = [("Assets:Checking", 1)] * 48 + [("Assets:Savings", -48)]
        txn(mgr, L, *ok)
        with pytest.raises(DDBArgsError):
            txn(mgr, L, *([("Assets:Checking", 1)] * 49
                         + [("Assets:Savings", -49)]))
        # edits obey the same cap
        t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        with pytest.raises(DDBArgsError):
            mgr.edit_transaction(
                ledger_id=L, txn_id=t.txn_id, creator="rt",
                lines=lines(*([("Assets:Checking", 1)] * 49
                              + [("Assets:Savings", -49)])))
        check_invariants(mgr, L)

    def test_line_ref_both_or_neither(self, mgr, L, books):
        aid = books.id("Assets:Checking")
        for bad in ({"account": aid, "account_id": aid, "amount": 1},
                    {"amount": 1}, {"account": None, "amount": 1},
                    {"account": "", "amount": 1}):
            with pytest.raises(DDBArgsError):
                mgr.create_transaction(
                    ledger_id=L, txn_date="2026-01-01", creator="rt",
                    lines=[bad, {"account": "Assets:Savings", "amount": -1}])


# ----------------------------------------------------------------------
# Paths, names, ids
# ----------------------------------------------------------------------

class TestPathsAndNames:
    @pytest.mark.parametrize("path", [
        "assets:checking", "ASSETS:CHECKING", "Assets:Checking:",
        ":Assets", "Assets::Checking", " Assets:Checking",
        "Assets : Checking"])
    def test_path_variants(self, mgr, L, books, path):
        if path.lower() == "assets:checking":
            assert mgr.resolve_account_id(L, path) == books.id(
                "Assets:Checking")
        else:
            with pytest.raises((DDBArgsError, DDBMissingError)):
                mgr.resolve_account_id(L, path)

    def test_uppercase_uuid_is_not_an_id(self, mgr, L, books):
        aid = books.id("Assets:Checking")
        with pytest.raises(DDBMissingError):
            mgr.get_account(ledger_id=L, account=aid.upper())

    def test_uuid_shaped_account_name(self, mgr, L, books):
        # A child named like another Account's id resolves only by path.
        other = books.id("Assets:Savings")
        a = mgr.create_account(ledger_id=L, parent="Assets:Checking",
                               name=other, creator="rt")
        assert mgr.resolve_account_id(L, f"Assets:Checking:{other}") == \
            a.account_id
        assert mgr.resolve_account_id(L, other) == other

    def test_hash_in_path_segment_cannot_reach_another_marker(
            self, mgr, L, books):
        checking = books.id("Assets:Checking")
        # Try to forge the marker SK of a child of Checking from ROOT.
        with pytest.raises(DDBMissingError):
            mgr.resolve_account_id(L, f"x#{checking}#savings")

    @pytest.mark.parametrize("a,b", [("Straße", "STRASSE"),
                                     ("é", "é"),
                                     ("Café", "CAFÉ"),
                                     ("ﬁle", "FILE")])
    def test_case_and_normalisation_collide(self, mgr, L, ledger, a, b):
        mgr.create_account(ledger_id=L, parent="Assets", name=a, creator="rt")
        with pytest.raises(DDBExistsError):
            mgr.create_account(ledger_id=L, parent="Assets", name=b,
                               creator="rt")
        assert mgr.resolve_account_id(L, f"Assets:{b}")

    @pytest.mark.parametrize("name", ["a:b", "a#b", " a", "a ", "a\n", "",
                                      "x" * 129, "\u0085a"])
    def test_bad_names(self, mgr, L, ledger, name):
        with pytest.raises(DDBArgsError):
            mgr.create_account(ledger_id=L, parent="Assets", name=name,
                               creator="rt")

    def test_name_128_ok(self, mgr, L, ledger):
        mgr.create_account(ledger_id=L, parent="Assets", name="ß" * 128,
                           creator="rt")
        mgr.create_account(ledger_id=L, parent="Assets", name="😀" * 128,
                           creator="rt")
        check_invariants(mgr, L)

    def test_overlong_path_segment_is_a_caller_error(self, mgr, L, books):
        """MOTO LIMITATION: moto doesn't enforce the 1,024-byte sort key
        limit on GetItem, so this passes here; on DynamoDB the marker read
        raises ValidationException -> DDBInternalError, since
        resolve_account_id never length-checks path segments."""
        with pytest.raises((DDBArgsError, DDBMissingError)):
            mgr.get_account(ledger_id=L, account="Assets:" + "x" * 1100)

    def test_rename_case_only_and_back(self, mgr, L, books):
        mgr.update_account(ledger_id=L, account="Assets:Checking",
                           name="CHECKING", creator="rt")
        mgr.update_account(ledger_id=L, account="assets:checking",
                           name="Chequing", creator="rt")
        with pytest.raises(DDBMissingError):
            mgr.resolve_account_id(L, "Assets:Checking")
        check_invariants(mgr, L)

    def test_deleted_name_is_free_and_old_id_unusable(self, mgr, L, books):
        old = mgr.create_account(ledger_id=L, parent="Assets", name="Tmp",
                                 creator="rt")
        mgr.delete_account(ledger_id=L, account="Assets:Tmp")
        new = mgr.create_account(ledger_id=L, parent="Assets", name="tmp",
                                 creator="rt")
        assert new.account_id != old.account_id
        with pytest.raises(DDBAccountStatusError):
            txn(mgr, L, (old.account_id, 1), ("Assets:Checking", -1))
        for op in (lambda: mgr.reopen_account(ledger_id=L,
                                              account=old.account_id),
                   lambda: mgr.update_account(ledger_id=L,
                                              account=old.account_id,
                                              name="Z", creator="rt"),
                   lambda: mgr.move_account(ledger_id=L,
                                            account=old.account_id,
                                            new_parent="Assets:Checking",
                                            creator="rt"),
                   lambda: mgr.delete_account(ledger_id=L,
                                              account=old.account_id),
                   lambda: mgr.close_account(ledger_id=L,
                                             account=old.account_id),
                   lambda: mgr.update_account(ledger_id=L,
                                              account=old.account_id,
                                              description="x", creator="tester"),
                   lambda: mgr.create_account(ledger_id=L,
                                              parent=old.account_id,
                                              name="kid", creator="rt")):
            with pytest.raises(DDBAccountStatusError):
                op()
        check_invariants(mgr, L)


class TestCrossLedger:
    @pytest.fixture
    def other(self, ctv, mgr, books):
        _, accts = mgr.create_ledger(ledger_id=ctv.other_ledger_id,
                                     name="Biz", description="",
                                     currency="USD", decimals=2,
                                     creator="rt")
        o = mgr.create_account(ledger_id=ctv.other_ledger_id,
                               parent="Assets", name="Bank", creator="rt")
        t = mgr.create_transaction(
            ledger_id=ctv.other_ledger_id, txn_date="2026-01-01",
            creator="rt", lines=lines((o.account_id, 5),
                                      ("Equity", 5)))
        return {"bank": o.account_id, "txn": t.txn_id,
                "assets": accts[0].account_id}

    def test_foreign_ids_are_missing(self, mgr, L, books, other):
        with pytest.raises(DDBMissingError):
            txn(mgr, L, (other["bank"], 1), ("Assets:Checking", -1))
        with pytest.raises(DDBMissingError):
            mgr.get_transaction(ledger_id=L, txn_id=other["txn"])
        with pytest.raises(DDBMissingError):
            mgr.edit_transaction(ledger_id=L, txn_id=other["txn"],
                                 creator="rt", payee="x")
        with pytest.raises(DDBMissingError):
            mgr.delete_transaction(ledger_id=L, txn_id=other["txn"],
                                   creator="rt")
        with pytest.raises(DDBMissingError):
            mgr.create_account(ledger_id=L, parent=other["bank"], name="x",
                               creator="rt")
        with pytest.raises(DDBMissingError):
            mgr.move_account(ledger_id=L, account="Assets:Checking",
                             new_parent=other["assets"], creator="rt")
        with pytest.raises(DDBMissingError):
            mgr.close_account(ledger_id=L, account=other["bank"])
        with pytest.raises(DDBMissingError):
            mgr.create_rule(ledger_id=L, name="r", rrule="FREQ=DAILY",
                            start_date="2026-01-01", creator="rt",
                            lines=lines((other["bank"], 1),
                                        ("Assets:Checking", -1)),
                            today=D(2025, 1, 1))
        check_invariants(mgr, L)

    def test_cross_ledger_cursor_does_not_leak(self, ctv, mgr, L, books,
                                               other):
        for i in range(3):
            txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                date=f"2026-01-0{i + 1}")
        for i in range(3):
            mgr.create_transaction(
                ledger_id=ctv.other_ledger_id, txn_date=f"2026-01-0{i + 1}",
                creator="rt", lines=lines((other["bank"], 1), ("Equity", 1)))
        _, cur = mgr.list_transactions(ledger_id=ctv.other_ledger_id, limit=1)
        try:
            page, _ = mgr.list_transactions(ledger_id=L, cursor=cur)
        except (DDBArgsError, DDBInternalError):
            return
        assert all(t.ledger_id == L for t in page)


# ----------------------------------------------------------------------
# Cursors and listing arguments
# ----------------------------------------------------------------------

class TestCursors:
    @pytest.mark.parametrize("cursor", ["", "!!!", "W10",
                                        "eyJhIjogMX0", 12, "€"])
    def test_garbage_cursors(self, mgr, L, books, cursor):
        # "e30" is {} (empty dict), which DynamoDB rejects; "W10" is [].
        with pytest.raises(DDBArgsError):
            mgr.list_transactions(ledger_id=L, cursor=cursor)

    @pytest.mark.parametrize("esk", [{}, {"PK": {"S": "LEDGER#x"}},
                                     {"PK": {"S": "LEDGER#biz"},
                                      "SK": {"S": "100#INFO"}}])
    def test_wrong_key_cursor(self, mgr, L, books, esk):
        """MOTO LIMITATION: moto accepts these ExclusiveStartKeys; real
        DynamoDB rejects them with ValidationException, which run_query
        maps to DDBInternalError rather than the documented DDBArgsError.
        What must hold everywhere: nothing outside the Ledger leaks."""
        cur = encode_pagination_cursor(esk)
        try:
            rows, _ = mgr.dump_ledger(ledger_id=L, cursor=cur)
        except (DDBArgsError, DDBInternalError):
            return
        except TypeError:
            # moto itself crashes on ExclusiveStartKey={} (decode accepts {})
            assert esk == {}
            return
        assert all(r.ledger_id == L for r in rows)

    @pytest.mark.parametrize("limit", [0, -1])
    def test_bad_limit_is_args_error(self, mgr, L, books, limit):
        with pytest.raises(DDBArgsError):
            mgr.list_transactions(ledger_id=L, limit=limit)

    def test_date_range_inclusive_and_inverted(self, mgr, L, books):
        for d in ("2026-01-01", "2026-01-31", "2026-02-01"):
            txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                date=d)
        got = mgr.list_transactions(ledger_id=L, start_date="2026-01-01",
                                    end_date="2026-01-31")[0]
        assert [t.txn_date for t in got] == ["2026-01-01", "2026-01-31"]
        assert mgr.list_transactions(ledger_id=L, start_date="2026-02-02",
                                     end_date="2026-01-01")[0] == []
        got = mgr.list_transactions(ledger_id=L, end_date=D(2026, 1, 1))[0]
        assert [t.txn_date for t in got] == ["2026-01-01"]

    def test_pagination_complete_both_directions(self, mgr, L, books):
        for d in range(1, 8):
            txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                date=f"2026-01-{d:02d}")
        for newest in (False, True):
            seen, cur = [], None
            while True:
                page, cur = mgr.list_transactions(ledger_id=L, limit=2,
                                                  cursor=cur,
                                                  newest_first=newest)
                seen.extend(t.txn_date for t in page)
                assert all(t.history is None for t in page)
                if cur is None:
                    break
            assert seen == sorted(seen, reverse=newest) and len(seen) == 7


# ----------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------

class TestDates:
    @pytest.mark.parametrize("bad", ["2026-02-29", "2026-13-01", "2026-1-1",
                                     "20260101", "2026-01-01T00:00",
                                     dt.datetime(2026, 1, 1, tzinfo=dt.UTC), 20260101])
    def test_bad_dates(self, mgr, L, books, bad):
        with pytest.raises(DDBArgsError):
            txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                date=bad)

    def test_leap_day_ok(self, mgr, L, books):
        t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                date="2024-02-29")
        assert t.txn_date == "2024-02-29"

    def test_iso_week_date_is_normalised(self, mgr, L, books):
        # Python 3.11+ fromisoformat accepts a 10-char ISO week date. It is
        # normalised, so keys stay YYYY-MM-DD.
        try:
            t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1),
                    date="2026-W01-1")
        except DDBArgsError:
            return
        assert t.txn_date == "2025-12-29"


# ----------------------------------------------------------------------
# Transaction edits, deletes and stale reads
# ----------------------------------------------------------------------

class TestTxnConcurrency:
    def test_edit_racing_delete(self, mgr, L, books, monkeypatch):
        t = txn(mgr, L, ("Assets:Checking", 100), ("Income:Salary", 100))
        stale = mgr._get_txn(L, t.txn_id, consistent=True)
        mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id, creator="rt")
        real = mgr._get_txn
        calls = []

        def first_stale(ledger_id, txn_id, *, consistent):
            calls.append(consistent)
            return stale if len(calls) == 1 else real(
                ledger_id, txn_id, consistent=consistent)

        monkeypatch.setattr(mgr, "_get_txn", first_stale)
        with pytest.raises(DDBTransactionStatusError):
            mgr.edit_transaction(ledger_id=L, txn_id=t.txn_id, creator="rt",
                                 lines=lines(("Assets:Checking", 7),
                                             ("Income:Salary", 7)))
        assert calls[1] is True
        check_invariants(mgr, L)

    def test_double_delete_with_stale_reads(self, mgr, L, books,
                                            monkeypatch):
        t = txn(mgr, L, ("Assets:Checking", 100), ("Income:Salary", 100))
        stale = mgr._get_txn(L, t.txn_id, consistent=True)
        mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id, creator="a")
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        monkeypatch.setattr(mgr, "_get_txn", lambda *a, **k: stale)
        with pytest.raises((DDBTransactionConflictError,
                            DDBTransactionStatusError)):
            mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id, creator="b")
        monkeypatch.undo()
        assert mgr.get_account(ledger_id=L,
                               account="Assets:Checking").balance == 0
        check_invariants(mgr, L)

    def test_two_stale_edits_apply_exactly_once_each(self, mgr, L, books,
                                                     monkeypatch):
        t = txn(mgr, L, ("Assets:Checking", 100), ("Income:Salary", 100))
        stale = mgr._get_txn(L, t.txn_id, consistent=True)
        mgr.edit_transaction(ledger_id=L, txn_id=t.txn_id, creator="a",
                             lines=lines(("Assets:Savings", 50),
                                         ("Income:Salary", 50)))
        real = mgr._get_txn
        n = []

        def stale_once(ledger_id, txn_id, *, consistent):
            n.append(1)
            return stale if len(n) == 1 else real(ledger_id, txn_id,
                                                  consistent=consistent)

        monkeypatch.setattr(mgr, "_get_txn", stale_once)
        mgr.edit_transaction(ledger_id=L, txn_id=t.txn_id, creator="b",
                             lines=lines(("Assets:Checking", 30),
                                         ("Income:Salary", 30)))
        monkeypatch.undo()
        accts, _ = check_invariants(mgr, L)
        assert accts[books.id("Assets:Checking")].balance == 30
        assert accts[books.id("Assets:Savings")].balance == 0
        h = mgr.get_transaction(ledger_id=L, txn_id=t.txn_id, history=True).history
        assert [e.creator for e in h] == ["rt", "a", "b"]

    def test_stale_closed_account_on_delete(self, mgr, L, books,
                                            monkeypatch):
        t = txn(mgr, L, ("Expenses:Groceries", 100), ("Income:Salary", 100))
        stale = mgr._load_accounts(L, [ln.account_id for ln in t.lines])
        mgr.close_account(ledger_id=L, account="Income:Salary")
        monkeypatch.setattr(mgr, "_load_accounts", lambda *a: stale)
        with pytest.raises(DDBAccountStatusError):
            mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id,
                                   creator="rt")
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_edit_cannot_re_split_a_closed_line(self, mgr, L, books):
        t = txn(mgr, L, ("Expenses:Groceries", 100), ("Income:Salary", 100))
        mgr.close_account(ledger_id=L, account="Income:Salary")
        # Same total on the CLOSED account, but split: refused.
        with pytest.raises(DDBAccountStatusError):
            mgr.edit_transaction(
                ledger_id=L, txn_id=t.txn_id, creator="rt",
                lines=lines(("Expenses:Groceries", 100),
                            ("Income:Salary", 60), ("Income:Salary", 40)))
        # Reordering lines on the closed account and toggling cleared is ok.
        sal = books.id("Income:Salary")
        mgr.edit_transaction(
            ledger_id=L, txn_id=t.txn_id, creator="rt",
            lines=[{"account_id": sal, "amount": 100, "cleared": True},
                   {"account": "Expenses:Groceries", "amount": 100}])
        check_invariants(mgr, L)

    def test_edit_cannot_target_deleted_account(self, mgr, L, books):
        t = txn(mgr, L, ("Expenses:Groceries", 100), ("Income:Salary", 100))
        gone = mgr.create_account(ledger_id=L, parent="Expenses",
                                  name="Gone", creator="rt")
        mgr.delete_account(ledger_id=L, account=gone.account_id)
        with pytest.raises(DDBAccountStatusError):
            mgr.edit_transaction(
                ledger_id=L, txn_id=t.txn_id, creator="rt",
                lines=lines((gone.account_id, 100), ("Income:Salary", 100)))
        check_invariants(mgr, L)

    def test_needs_review_never_recomputed(self, mgr, L, books):
        t = txn(mgr, L, ("Expenses", 100), ("Liabilities:Visa", 100))
        assert t.needs_review
        e = mgr.edit_transaction(
            ledger_id=L, txn_id=t.txn_id, creator="rt",
            lines=lines(("Expenses:Groceries", 100),
                        ("Liabilities:Visa", 100)))
        assert e.needs_review
        u = txn(mgr, L, ("Expenses:Groceries", 1), ("Liabilities:Visa", 1))
        e = mgr.edit_transaction(ledger_id=L, txn_id=u.txn_id, creator="rt",
                                 lines=lines(("Expenses", 1),
                                             ("Liabilities:Visa", 1)))
        assert not e.needs_review
        p = txn(mgr, L, ("Expenses:Groceries", 1), ("Liabilities:Visa", 1),
                source="PLAID", needs_review=False)
        assert not p.needs_review
        check_invariants(mgr, L)

    def test_history_contents(self, mgr, L, books):
        t = txn(mgr, L, ("Expenses:Groceries", 100), ("Income:Salary", 100),
                payee="A")
        e = mgr.edit_transaction(ledger_id=L, txn_id=t.txn_id, creator="ed",
                                 payee=None, memo="m")
        d = mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id,
                                   creator="del")
        h = mgr.get_transaction(ledger_id=L, txn_id=t.txn_id,
                                history=True).history
        assert [x.version for x in h] == [1, 2, 3]
        assert h[0].transaction["payee"] == "A"
        assert h[1].transaction["payee"] is None
        assert h[1].transaction["memo"] == "m"
        assert h[1].transaction["version"] == 2
        # History read back names paths; the snapshot stored has ids only.
        assert {**h[1].transaction,
                "lines": drop_line_paths(h[1].transaction["lines"])} == \
            e.snapshot()
        # The delete's entry is a whole snapshot too, of the tombstone.
        assert h[2].transaction["status"] == TxnStatus.DELETED
        assert h[2].transaction["version"] == 3
        assert {**h[2].transaction,
                "lines": drop_line_paths(h[2].transaction["lines"])} == \
            d.snapshot()
        assert all("path" in ln for ln in h[2].transaction["lines"])
        assert h[2].creator == "del"
        assert d.creator == "rt"  # the Transaction's own creator stays
        assert "history" not in h[1].transaction
        assert "PK" not in h[1].transaction

    def test_ambiguous_commit_is_not_idempotent(self, mgr, L, books,
                                                monkeypatch):
        """Observation: a create whose commit succeeded but whose response
        was lost surfaces as DDBInternalError; no ClientRequestToken, so a
        caller retry duplicates it. Not a spec violation."""
        real = mgr.dynamodb_client.transact_write_items

        def commit_then_fail(**kw):
            real(**kw)
            raise ClientError({"Error": {"Code": "InternalServerError"}},
                              "TransactWriteItems")

        monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                            commit_then_fail)
        with pytest.raises(DDBInternalError):
            txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        monkeypatch.undo()
        assert len(mgr.list_transactions(ledger_id=L)[0]) == 1
        check_invariants(mgr, L)


# ----------------------------------------------------------------------
# Account rules under stale reads
# ----------------------------------------------------------------------

def stale_rows(mgr, monkeypatch, overrides):
    """Make get_account_row return a stale copy of some rows (once each)."""
    real = mgr.get_account_row
    used = set()

    def fake(ledger_id, account_id, *, consistent=False):
        if account_id in overrides and account_id not in used:
            used.add(account_id)
            return overrides[account_id]
        return real(ledger_id, account_id, consistent=consistent)

    monkeypatch.setattr(mgr, "get_account_row", fake)


class TestAccountRulesStale:
    def test_close_asset_with_balance_stale_zero(self, mgr, L, books,
                                                 monkeypatch):
        sid = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, sid, consistent=True)
        txn(mgr, L, ("Assets:Savings", 5), ("Income:Salary", 5))
        stale_rows(mgr, monkeypatch, {sid: stale})
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account=sid)
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_close_with_open_child_stale(self, mgr, L, books, monkeypatch):
        aid = books.id("Assets:Checking")
        stale = mgr.get_account_row(L, aid, consistent=True)
        mgr.create_account(ledger_id=L, parent=aid, name="Sub", creator="rt")
        stale_rows(mgr, monkeypatch, {aid: stale})
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.close_account(ledger_id=L, account=aid)
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_delete_with_lines_stale(self, mgr, L, books, monkeypatch):
        aid = books.id("Expenses:Groceries:Costco")
        stale = mgr.get_account_row(L, aid, consistent=True)
        txn(mgr, L, ("Expenses:Groceries:Costco", 5), ("Income:Salary", 5))
        stale_rows(mgr, monkeypatch, {aid: stale})
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.delete_account(ledger_id=L, account=aid)
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_delete_with_child_stale(self, mgr, L, books, monkeypatch):
        aid = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, aid, consistent=True)
        mgr.create_account(ledger_id=L, parent=aid, name="Sub", creator="rt")
        stale_rows(mgr, monkeypatch, {aid: stale})
        with pytest.raises(DDBAccountNotEmptyError):
            mgr.delete_account(ledger_id=L, account=aid)
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_delete_racing_close_counts_once(self, mgr, L, books,
                                             monkeypatch):
        # Read OPEN, then someone closes it; delete must not decrement
        # num_open_children a second time.
        aid = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, aid, consistent=True)
        mgr.close_account(ledger_id=L, account=aid)
        stale_rows(mgr, monkeypatch, {aid: stale})
        mgr.delete_account(ledger_id=L, account=aid)
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_move_racing_close_counts_once(self, mgr, L, books, monkeypatch):
        aid = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, aid, consistent=True)
        mgr.close_account(ledger_id=L, account=aid)
        stale_rows(mgr, monkeypatch, {aid: stale})
        mgr.move_account(ledger_id=L, account=aid,
                         new_parent="Assets:Checking", creator="rt")
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_reopen_under_stale_open_parent(self, mgr, L, books,
                                            monkeypatch):
        sub = mgr.create_account(ledger_id=L, parent="Assets:Checking",
                                 name="Sub", creator="rt")
        mgr.close_account(ledger_id=L, account=sub.account_id)
        mgr.close_account(ledger_id=L, account="Assets:Checking")
        with pytest.raises(DDBAccountStatusError):
            mgr.reopen_account(ledger_id=L, account=sub.account_id)
        check_invariants(mgr, L)

    def test_move_under_stale_open_parent(self, mgr, L, books, monkeypatch):
        pid = books.id("Assets:Savings")
        stale = mgr.get_account_row(L, pid, consistent=True)
        mgr.close_account(ledger_id=L, account=pid)
        stale_rows(mgr, monkeypatch, {pid: stale})
        with pytest.raises(DDBAccountStatusError):
            mgr.move_account(ledger_id=L, account="Assets:Checking",
                             new_parent=pid, creator="rt")
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_three_way_cycle_with_stale_chains(self, mgr, L, ledger,
                                               monkeypatch):
        a = mgr.create_account(ledger_id=L, parent="Assets", name="A",
                               creator="rt")
        b = mgr.create_account(ledger_id=L, parent="Assets", name="B",
                               creator="rt")
        c = mgr.create_account(ledger_id=L, parent="Assets", name="C",
                               creator="rt")
        snap = {x.account_id: mgr.get_account_row(L, x.account_id,
                                                  consistent=True)
                for x in (a, b, c)}
        mgr.move_account(ledger_id=L, account=a.account_id,
                         new_parent=b.account_id, creator="rt")
        mgr.move_account(ledger_id=L, account=b.account_id,
                         new_parent=c.account_id, creator="rt")
        # Third move planned from the pre-move snapshot: C under A, where
        # A's chain is read as [Assets].
        stale_rows(mgr, monkeypatch, {a.account_id: snap[a.account_id],
                                      c.account_id: snap[c.account_id]})
        real_anc = mgr.account_ancestors
        first = []

        def anc(ledger_id, acct):
            if not first and acct.account_id == a.account_id:
                first.append(1)
                return [mgr.get_account_row(L, ledger.Assets.account_id)]
            return real_anc(ledger_id, acct)

        monkeypatch.setattr(mgr, "account_ancestors", anc)
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account=c.account_id,
                             new_parent=a.account_id, creator="rt")
        monkeypatch.undo()
        check_invariants(mgr, L)

    def test_top_level_rules(self, mgr, L, books):
        for ref in ("Assets", "assets", books.id("Assets")):
            with pytest.raises(DDBTopLevelAccountError):
                mgr.update_account(ledger_id=L, account=ref, name="X",
                                   creator="rt")
            with pytest.raises(DDBTopLevelAccountError):
                mgr.move_account(ledger_id=L, account=ref,
                                 new_parent="Liabilities", creator="rt")
            with pytest.raises(DDBTopLevelAccountError):
                mgr.close_account(ledger_id=L, account=ref)
            with pytest.raises(DDBTopLevelAccountError):
                mgr.delete_account(ledger_id=L, account=ref)
        mgr.update_account(ledger_id=L, account="Assets", description="ok", creator="tester")
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Assets:Checking",
                             new_parent="Liabilities", creator="rt")
        check_invariants(mgr, L)

    def test_move_under_self_by_path_and_descendant(self, mgr, L, books):
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Expenses:Groceries",
                             new_parent="expenses:groceries", creator="rt")
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account="Expenses:Groceries",
                             new_parent="Expenses:Groceries:Costco",
                             creator="rt")

    def test_depth_limit_on_create_and_move(self, mgr, L, ledger):
        parent = "Assets"
        for i in range(MAX_ACCOUNT_DEPTH - 1):
            parent = mgr.create_account(ledger_id=L, parent=parent,
                                        name=f"d{i}", creator="rt"
                                        ).account_id
        with pytest.raises(DDBArgsError):
            mgr.create_account(ledger_id=L, parent=parent, name="deep",
                               creator="rt")
        x = mgr.create_account(ledger_id=L, parent="Assets", name="x",
                               creator="rt")
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account=x.account_id,
                             new_parent=parent, creator="rt")

    def test_stacked_moves_keep_tree_readable(self, mgr, L, ledger):
        def chain(prefix, n):
            ids, parent = [], "Assets"
            for i in range(n):
                parent = mgr.create_account(ledger_id=L, parent=parent,
                                            name=f"{prefix}{i}",
                                            creator="rt").account_id
                ids.append(parent)
            return ids

        a = chain("a", 31)   # a30 at depth 32
        b = chain("b", 30)   # b29 at depth 31: 29 levels below b0
        f = chain("f", 30)   # f29 at depth 31
        # A move counts the moved subtree's height, so subtrees can't be
        # stacked past MAX_ACCOUNT_DEPTH.
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account=b[0], new_parent=a[1],
                             creator="rt")
        with pytest.raises(DDBAccountMoveError):
            mgr.move_account(ledger_id=L, account=a[0], new_parent=f[29],
                             creator="rt")
        # Exactly at the limit is fine: b29 ends up MAX_ACCOUNT_DEPTH deep.
        mgr.move_account(ledger_id=L, account=b[0], new_parent=a[0],
                         creator="rt")
        got = mgr.update_account(ledger_id=L, account=b[29], name="zz",
                                 creator="rt")
        assert len(got.path.split(":")) == MAX_ACCOUNT_DEPTH
        assert got.path.endswith(":b28:zz")
        check_invariants(mgr, L)

    def test_committed_write_never_reports_a_bad_tree(self, mgr, L, ledger,
                                                      monkeypatch):
        acct = mgr.create_account(ledger_id=L, parent="Assets", name="x",
                                  creator="rt")

        def corrupted(*_, **__):
            raise DDBCorruptedError("Account tree loops")

        monkeypatch.setattr(mgr, "account_ancestors", corrupted)
        got = mgr.update_account(ledger_id=L, account=acct.account_id,
                                 name="y", creator="rt")
        assert got.name == "y" and got.path is None
        assert mgr.get_account_row(L, acct.account_id).name == "y"


# ----------------------------------------------------------------------
# Randomised invariant fuzz
# ----------------------------------------------------------------------

class TestFuzz:
    def test_random_operations_keep_invariants(self, mgr, L, books):
        rng = random.Random(1234)
        txn_ids = []
        made = 0
        for step in range(220):
            accts = [a for a in mgr.list_accounts(ledger_id=L)]
            live = [a for a in accts if a.status != AccountStatus.DELETED]
            nontop = [a for a in live if a.parent_id is not None]
            op = rng.choice(["txn", "txn", "edit", "del", "acct", "close",
                             "reopen", "move", "rename", "delacct"])
            try:
                if op == "txn":
                    x, y = rng.sample(live, 2)
                    amt = rng.randint(1, 1000)
                    sx = x.account_type.equation_sign
                    sy = y.account_type.equation_sign
                    t = mgr.create_transaction(
                        ledger_id=L, txn_date="2026-01-01", creator="f",
                        lines=lines((x.account_id, amt),
                                    (y.account_id, -amt * sx * sy)))
                    txn_ids.append(t.txn_id)
                elif op == "edit" and txn_ids:
                    x, y = rng.sample(live, 2)
                    amt = rng.randint(1, 1000)
                    sx = x.account_type.equation_sign
                    sy = y.account_type.equation_sign
                    mgr.edit_transaction(
                        ledger_id=L, txn_id=rng.choice(txn_ids), creator="f",
                        lines=lines((x.account_id, amt),
                                    (y.account_id, -amt * sx * sy)))
                elif op == "del" and txn_ids:
                    mgr.delete_transaction(ledger_id=L,
                                           txn_id=rng.choice(txn_ids),
                                           creator="f")
                elif op == "acct":
                    made += 1
                    mgr.create_account(ledger_id=L,
                                       parent=rng.choice(live).account_id,
                                       name=f"n{made}", creator="f")
                elif op == "close" and nontop:
                    mgr.close_account(ledger_id=L,
                                      account=rng.choice(nontop).account_id)
                elif op == "reopen" and nontop:
                    mgr.reopen_account(ledger_id=L,
                                       account=rng.choice(nontop).account_id)
                elif op == "move" and nontop:
                    mgr.move_account(ledger_id=L,
                                     account=rng.choice(nontop).account_id,
                                     new_parent=rng.choice(live).account_id,
                                     creator="f")
                elif op == "rename" and nontop:
                    mgr.update_account(ledger_id=L,
                                       account=rng.choice(nontop).account_id,
                                       name=rng.choice(["p", "P", "q", "Q"]),
                                       creator="f")
                elif op == "delacct" and nontop:
                    mgr.delete_account(ledger_id=L,
                                       account=rng.choice(nontop).account_id)
            except (DDBArgsError, DDBAccountStatusError,
                    DDBAccountNotEmptyError, DDBAccountMoveError,
                    DDBExistsError, DDBTransactionStatusError,
                    DDBTopLevelAccountError):
                pass
            if step % 20 == 0:
                check_invariants(mgr, L)
        check_invariants(mgr, L)


# ----------------------------------------------------------------------
# Recurring Rules
# ----------------------------------------------------------------------

PAY = [{"account": "Assets:Checking", "amount": 100},
       {"account": "Income:Salary", "amount": 100}]


BEFORE = D(2025, 12, 1)


def rule(mgr, L, rrule="FREQ=MONTHLY;BYMONTHDAY=1", start="2026-01-01",
         today=BEFORE, lns=None, **kw):
    return mgr.create_rule(ledger_id=L, name="r", rrule=rrule,
                           start_date=start, lines=PAY if lns is None else lns,
                           creator="rt", today=today, **kw)


def dates(mgr, L):
    return sorted(t.txn_date for t in
                  mgr.list_transactions(ledger_id=L, limit=1000)[0])


class TestRruleEdges:
    def test_feb29_yearly_only_leap_years(self):
        s = Schedule(rrule="FREQ=YEARLY", start_date="2024-02-29")
        assert s.first() == D(2024, 2, 29)
        assert s.next_after(D(2024, 2, 29)) == D(2028, 2, 29)

    def test_bymonthday_31_skips_short_months(self):
        # RFC 5545 semantics; BYMONTHDAY=-1 is month-end.
        s = Schedule(rrule="FREQ=MONTHLY;BYMONTHDAY=31",
                     start_date="2026-01-31")
        assert s.next_after(D(2026, 1, 31)) == D(2026, 3, 31)
        e = Schedule(rrule="FREQ=MONTHLY;BYMONTHDAY=-1",
                     start_date="2026-01-01")
        assert e.next_after(D(2026, 1, 31)) == D(2026, 2, 28)

    def test_start_not_on_schedule_not_counted(self):
        s = Schedule(rrule="FREQ=WEEKLY;BYDAY=MO", start_date="2026-01-01",
                     count=2)
        assert s.first() == D(2026, 1, 5)
        assert s.next_after(D(2026, 1, 5)) == D(2026, 1, 12)
        assert s.next_after(D(2026, 1, 12)) is None

    def test_end_date_on_start(self):
        s = Schedule(rrule="FREQ=DAILY", start_date="2026-01-01",
                     end_date="2026-01-01")
        assert s.first() == D(2026, 1, 1)
        assert s.next_after(D(2026, 1, 1)) is None

    @pytest.mark.parametrize("kw", [
        {"rrule": "FREQ=DAILY;COUNT=3"}, {"rrule": "FREQ=DAILY;count=3"},
        {"rrule": "FREQ=DAILY; UNTIL=20270101"},
        {"rrule": "FREQ=HOURLY"}, {"rrule": "FREQ=DAILY;BYHOUR=1"},
        {"rrule": "FREQ=DAILY;FREQ=WEEKLY"}, {"rrule": "INTERVAL=2"},
        {"rrule": "FREQ=DAILY", "count": 0},
        {"rrule": "FREQ=DAILY", "count": True},
        {"rrule": "FREQ=DAILY", "count": 2, "end_date": "2026-02-01"},
        {"rrule": "FREQ=DAILY", "end_date": "2025-12-31"},
        {"rrule": "FREQ=DAILY;DTSTART=20200101"},
    ])
    def test_invalid(self, kw):
        kw.setdefault("start_date", "2026-01-01")
        with pytest.raises(DDBArgsError):
            Schedule(**kw)

    @pytest.mark.parametrize("rr", [
        "FREQ=DAILY;BYDAY=MO EXDATE:20260105",
        "FREQ=DAILY;INTERVAL=1 RRULE:FREQ=WEEKLY"])
    def test_multiline_rrule_is_args_error(self, rr):
        with pytest.raises(DDBArgsError):
            Schedule(rrule=rr, start_date="2026-01-01")

    @pytest.mark.parametrize("rr", ["FREQ=DAILY;INTERVAL=-1",
                                    "FREQ=MONTHLY;INTERVAL=-2"])
    def test_negative_interval(self, mgr, L, books, rr):
        with pytest.raises(DDBArgsError):
            rule(mgr, L, rrule=rr)

    def test_zero_interval_does_not_hang(self):
        import signal

        def boom(*_):
            raise TimeoutError("hung")

        old = signal.signal(signal.SIGALRM, boom)
        signal.alarm(3)
        try:
            with pytest.raises(DDBArgsError):
                Schedule(rrule="FREQ=DAILY;INTERVAL=0",
                         start_date="2026-01-01").first()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_bymonthday_zero_is_silently_daily(self):
        """Spec/validation gap: RFC 5545 forbids BYMONTHDAY=0; dateutil
        ignores it and the Rule runs every day."""
        s = Schedule(rrule="FREQ=DAILY;BYMONTHDAY=0", start_date="2026-01-01")
        assert s.next_after(D(2026, 1, 1)) == D(2026, 1, 2)

    def test_impossible_rrule_ends_quickly(self):
        t0 = time.monotonic()
        s = Schedule(rrule="FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
                     start_date="2026-01-01")
        assert s.first() is None
        assert time.monotonic() - t0 < 5

    def test_impossible_daily_rrule_cost(self):
        """Observation: FREQ=DAILY with an impossible BY* combination makes
        dateutil walk to year 9999 (seconds of CPU in create_rule)."""
        t0 = time.monotonic()
        s = Schedule(rrule="FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
                     start_date="2026-01-01")
        assert s.first() is None
        elapsed = time.monotonic() - t0
        assert elapsed < 60, elapsed


class TestRuleCatchUp:
    def test_cap_exactly_100(self, mgr, L, books):
        r = rule(mgr, L, rrule="FREQ=DAILY", start="2026-01-01",
                 today=D(2026, 4, 10))  # 100 due
        assert len(r.txn_ids) == 100 and not r.more_due
        r = rule(mgr, L, rrule="FREQ=DAILY", start="2026-01-01",
                 today=D(2026, 4, 11))  # 101 due
        assert len(r.txn_ids) == 100 and r.more_due
        assert r.rule.next_date == "2026-04-11"
        run = mgr.run_due_rules(today=D(2026, 4, 11))
        assert run.txns_created == 2  # one for each rule
        check_invariants(mgr, L)

    def test_count_and_end_date_end_the_rule(self, mgr, L, books):
        r = rule(mgr, L, rrule="FREQ=DAILY", count=3, today=D(2026, 6, 1))
        assert len(r.txn_ids) == 3 and r.rule.status == RuleStatus.ENDED
        assert r.rule.GSI1PK is None
        r2 = rule(mgr, L, rrule="FREQ=DAILY", end_date="2026-01-02",
                  today=D(2026, 6, 1))
        assert len(r2.txn_ids) == 2 and r2.rule.status == RuleStatus.ENDED
        stored = mgr.get_rule(ledger_id=L, rule_id=r2.rule.rule_id)
        assert stored.status == RuleStatus.ENDED and stored.next_date is None
        assert mgr.run_due_rules(today=D(2027, 1, 1)).txns_created == 0

    def test_concurrent_job_and_retry_exactly_once(self, mgr, L, books,
                                                   monkeypatch):
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        stale = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        mgr.run_due_rules(today=D(2026, 1, 5))
        # A second catch-up holding the stale rule creates nothing extra.
        res = mgr._catch_up(stale, creator="x", today=D(2026, 1, 5))
        assert res.txn_ids == []
        assert dates(mgr, L) == [f"2026-01-0{d}" for d in range(1, 6)]
        check_invariants(mgr, L)

    def test_fail_retry_end_semantics(self, mgr, L, books):
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        run = mgr.run_due_rules(today=D(2026, 1, 3))
        assert run.failed_rule_ids == [r.rule_id]
        f = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        assert f.status == RuleStatus.FAILED and f.next_date == "2026-01-02"
        assert f.GSI1PK is None and f.last_error
        # Not in the due index: the daily job leaves it alone.
        assert mgr.run_due_rules(today=D(2026, 1, 3)).rules_seen == 0
        with pytest.raises(DDBMissingError):
            mgr.retry_rule(ledger_id=L, rule_id=gen_id(), creator="x")
        with pytest.raises(DDBVersionConflictError):
            mgr.retry_rule(ledger_id=L, rule_id=r.rule_id, creator="x",
                           version=99)
        mgr.reopen_account(ledger_id=L, account="Income:Salary")
        res = mgr.retry_rule(ledger_id=L, rule_id=r.rule_id, creator="x",
                             today=D(2026, 1, 3))
        assert len(res.txn_ids) == 2
        assert dates(mgr, L) == ["2026-01-01", "2026-01-02", "2026-01-03"]
        with pytest.raises(DDBRuleStatusError):
            mgr.retry_rule(ledger_id=L, rule_id=r.rule_id, creator="x")
        mgr.end_rule(ledger_id=L, rule_id=r.rule_id)
        with pytest.raises(DDBRuleStatusError):
            mgr.end_rule(ledger_id=L, rule_id=r.rule_id)
        with pytest.raises(DDBRuleStatusError):
            mgr.retry_rule(ledger_id=L, rule_id=r.rule_id, creator="x")
        assert mgr.run_due_rules(today=D(2026, 2, 1)).txns_created == 0
        check_invariants(mgr, L)

    def test_rename_does_not_disturb_schedule(self, mgr, L, books):
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        mgr.rename_rule(ledger_id=L, rule_id=r.rule_id, name="new")
        mgr.run_due_rules(today=D(2026, 1, 3))
        g = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        assert g.name == "new" and g.next_date == "2026-01-04"
        assert g.version == 2

    def test_rule_template_on_top_level_needs_review(self, mgr, L, books):
        r = rule(mgr, L, lns=[{"account": "Assets", "amount": 1},
                              {"account": "Income:Salary", "amount": 1}],
                 today=D(2026, 1, 1))
        t = mgr.get_transaction(ledger_id=L, txn_id=r.txn_ids[0])
        assert t.needs_review and t.source == "RECURRING"
        assert t.rule_id == r.rule.rule_id

    def test_contention_on_one_rule_does_not_stop_the_job(
            self, mgr, L, books, monkeypatch):
        first = rule(mgr, L, rrule="FREQ=DAILY").rule
        second = rule(mgr, L, rrule="FREQ=DAILY").rule
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        real = mgr.dynamodb_client.transact_write_items

        def contend(**kw):
            keys = [i.get("Update", {}).get("Key", {}).get("SK", {}).get("S")
                    for i in kw["TransactItems"]]
            if f"400#RULE#{first.rule_id}" in keys:
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException"},
                     "CancellationReasons": [{"Code": "TransactionConflict"}]},
                    "TransactWriteItems")
            return real(**kw)

        monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                            contend)
        run = mgr.run_due_rules(today=D(2026, 1, 1))
        assert run.errored_rule_ids == [first.rule_id]
        assert not run.stopped_early
        g = mgr.get_rule(ledger_id=L, rule_id=second.rule_id)
        assert g.next_date == "2026-01-02"

    def test_should_stop_stops_cleanly(self, mgr, L, books):
        rule(mgr, L, rrule="FREQ=DAILY")
        n = []

        def stop():
            n.append(1)
            return len(n) > 4

        run = mgr.run_due_rules(today=D(2026, 1, 20), should_stop=stop)
        assert run.stopped_early
        mgr.run_due_rules(today=D(2026, 1, 20))
        assert dates(mgr, L) == [f"2026-01-{d:02d}" for d in range(1, 21)]
        check_invariants(mgr, L)

    def test_rule_ended_mid_catch_up(self, mgr, L, books, monkeypatch):
        r = rule(mgr, L, rrule="FREQ=DAILY").rule
        real = mgr._write_occurrence
        n = []

        def write(rl, occ, fol, **kw):
            n.append(1)
            if len(n) == 3:
                mgr.end_rule(ledger_id=L, rule_id=rl.rule_id)
            return real(rl, occ, fol, **kw)

        monkeypatch.setattr(mgr, "_write_occurrence", write)
        res = mgr.catch_up_rule(ledger_id=L, rule_id=r.rule_id, creator="x",
                                today=D(2026, 1, 10))
        assert len(res.txn_ids) == 2
        assert res.rule.status == RuleStatus.ENDED
        assert dates(mgr, L) == ["2026-01-01", "2026-01-02"]


# ----------------------------------------------------------------------
# Dumps and delete_ledger
# ----------------------------------------------------------------------

class TestDumpsAndDeletion:
    def test_dump_since_includes_side_effect_writes(self, mgr, L, books):
        time.sleep(0.01)
        since = dt.datetime.now(tz=dt.UTC)
        time.sleep(0.01)
        txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        rows = mgr.dump_ledger(ledger_id=L, since=since)[0]
        kinds = Counter(type(r).__name__ for r in rows)
        assert kinds["Transaction"] == 1 and kinds["Account"] == 2

    def test_dump_has_tombstones_and_gzip(self, mgr, L, books):
        t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        mgr.delete_transaction(ledger_id=L, txn_id=t.txn_id, creator="rt")
        mgr.delete_account(ledger_id=L, account="Assets:Savings")
        rows = mgr.dump_ledger(ledger_id=L)[0]
        dt_ = next(r for r in rows if getattr(r, "txn_id", None) == t.txn_id)
        assert dt_.status == TxnStatus.DELETED
        assert dt_.history[:2] == b"\x1f\x8b"
        assert any(getattr(r, "status", None) == AccountStatus.DELETED
                   for r in rows if type(r).__name__ == "Account")

    def test_interrupted_delete_at_each_group_reruns(self, ctv, mgr, L,
                                                     books, monkeypatch,
                                                     scan_all):
        rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 3))
        real = mgr._batch_delete
        n = []

        def flaky(keys):
            n.append(1)
            if len(n) == 3:
                raise DDBInternalError("boom")
            return real(keys)

        monkeypatch.setattr(mgr, "_batch_delete", flaky)
        with pytest.raises(DDBInternalError):
            mgr.delete_ledger(ledger_id=L)
        monkeypatch.undo()
        with pytest.raises(DDBExistsError):
            mgr.create_ledger(ledger_id=L, name="x", description="",
                              currency="USD", decimals=2, creator="rt")
        assert mgr.get_ledger(ledger_id=L)
        mgr.delete_ledger(ledger_id=L)
        assert scan_all() == []
        with pytest.raises(DDBMissingError):
            mgr.delete_ledger(ledger_id=L)
        mgr.create_ledger(ledger_id=L, name="x", description="",
                          currency="USD", decimals=2, creator="rt")

    def test_occurrence_after_ledger_delete_does_not_resurrect(
            self, mgr, L, books, scan_all):
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        stale = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        mgr.delete_ledger(ledger_id=L)
        try:
            mgr._catch_up(stale, creator="x", today=D(2026, 1, 5))
        except DDBError:
            pass
        assert scan_all() == []

    def test_dump_does_not_leak_types(self, mgr, L, books):
        for r in mgr.dump_ledger(ledger_id=L)[0]:
            assert r.ledger_id == L
            if type(r).__name__ == "Account":
                assert r.account_type in set(AccountType)


# ----------------------------------------------------------------------
# Killers for mutants the existing suite lets survive
# ----------------------------------------------------------------------

class TestMutantKillers:
    def test_stale_active_rule_cannot_write_after_failure(self, mgr, L,
                                                          books):
        # Kills M69: a FAILED Rule keeps next_date, so only the ACTIVE
        # condition stops a catch-up holding the old ACTIVE copy.
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        stale = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.run_due_rules(today=D(2026, 1, 2))
        mgr.reopen_account(ledger_id=L, account="Income:Salary")
        res = mgr._catch_up(stale, creator="x", today=D(2026, 1, 3))
        assert res.txn_ids == []
        assert dates(mgr, L) == ["2026-01-01"]

    def test_fail_rule_with_stale_next_date_is_refused(self, mgr, L,
                                                       books):
        # Kills M74.
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        stale = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        mgr.run_due_rules(today=D(2026, 1, 3))
        out = mgr._fail_rule(stale, "boom")
        assert out.status == RuleStatus.ACTIVE
        assert mgr.get_rule(ledger_id=L,
                            rule_id=r.rule_id).status == RuleStatus.ACTIVE

    def test_retry_with_stale_failed_read_is_refused(self, mgr, L, books,
                                                     monkeypatch):
        # Kills M75: the read saw FAILED, but the Rule is ACTIVE by now.
        r = rule(mgr, L, rrule="FREQ=DAILY", today=D(2026, 1, 1)).rule
        stale = mgr.get_rule(ledger_id=L, rule_id=r.rule_id)
        stale.status = RuleStatus.FAILED
        monkeypatch.setattr(mgr, "_get_rule", lambda *a, **k: stale)
        with pytest.raises(DDBRuleStatusError):
            mgr._retry_rule_update(ledger_id=L, rule_id=r.rule_id,
                                   version=None)
        monkeypatch.undo()
        assert mgr.get_rule(ledger_id=L, rule_id=r.rule_id).version == 1

    def test_catch_up_continues_after_partial_race(self, mgr, L, books,
                                                   monkeypatch):
        # Kills M82: another writer created only the first occurrence.
        r = rule(mgr, L, rrule="FREQ=DAILY").rule
        real = mgr._write_occurrence
        raced = []

        def racing(rl, occ, fol, **kw):
            if not raced:
                raced.append(1)
                real(rl, occ, fol, **kw)
            return real(rl, occ, fol, **kw)

        monkeypatch.setattr(mgr, "_write_occurrence", racing)
        res = mgr._catch_up(r, creator="x", today=D(2026, 1, 3))
        assert len(res.txn_ids) == 2
        assert dates(mgr, L) == ["2026-01-01", "2026-01-02", "2026-01-03"]

    def test_dump_since_is_inclusive(self, mgr, L, books):
        # Kills M88.
        t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        rows = mgr.dump_ledger(ledger_id=L, since=t.updated_at)[0]
        assert any(getattr(x, "txn_id", None) == t.txn_id for x in rows)

    def test_dump_since_other_zone(self, mgr, L, books):
        # Kills M89: 10:00+05:00 is 05:00Z, not 10:00Z.
        t = txn(mgr, L, ("Assets:Checking", 1), ("Assets:Savings", -1))
        at = dt.datetime.fromisoformat(t.updated_at)
        plus5 = (at - dt.timedelta(seconds=1)).astimezone(
            dt.timezone(dt.timedelta(hours=5)))
        rows = mgr.dump_ledger(ledger_id=L, since=plus5)[0]
        assert any(getattr(x, "txn_id", None) == t.txn_id for x in rows)
