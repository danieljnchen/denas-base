# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Recurring Rules: schedules, catch-up, exactly-once, FAILED/ENDED."""

import datetime as dt

import pytest
from botocore.exceptions import ClientError

from denas_base.const import (
    INTERFACE_CATCH_UP_LIMIT,
    RECURRING_JOB_CREATOR,
    TXN_SK_PREFIX,
)
from denas_base.errors import (
    DDBAccountStatusError,
    DDBArgsError,
    DDBInternalError,
    DDBMissingError,
    DDBRuleStatusError,
    DDBVersionConflictError,
)
from denas_base.mixins import Schedule
from denas_base.mixins.rule import _RuleMoved
from denas_base.types import RuleStatus, TxnSource
from denas_base.util import gen_id

D = dt.date


@pytest.fixture
def L(ctv):
    return ctv.ledger_id


# Before every default start date, so a new rule creates nothing yet.
BEFORE_START = D(2025, 12, 1)

PAYCHECK = [{"account": "Assets:Checking", "amount": 300000},
            {"account": "Income:Salary", "amount": 300000}]


@pytest.fixture
def new_rule(mgr, L, books):
    def _new(rrule="FREQ=MONTHLY;BYMONTHDAY=1", start="2026-01-01",
             today=BEFORE_START, lines=None, name="Paycheck", **kwargs):
        return mgr.create_rule(ledger_id=L, name=name, rrule=rrule,
                               start_date=start,
                               lines=PAYCHECK if lines is None else lines,
                               creator="caller", today=today, **kwargs)
    return _new


def txns(mgr, L):
    return mgr.list_transactions(ledger_id=L, limit=1000)[0]


class TestSchedule:
    def test_monthly(self):
        s = Schedule(rrule="FREQ=MONTHLY;BYMONTHDAY=1",
                     start_date="2026-01-15")
        assert s.first() == D(2026, 2, 1)
        assert s.next_after(D(2026, 2, 1)) == D(2026, 3, 1)

    def test_biweekly_friday(self):
        s = Schedule(rrule="FREQ=WEEKLY;INTERVAL=2;BYDAY=FR",
                     start_date="2026-01-02")
        assert s.first() == D(2026, 1, 2)
        assert s.next_after(D(2026, 1, 2)) == D(2026, 1, 16)

    def test_count(self):
        s = Schedule(rrule="FREQ=DAILY", start_date="2026-01-01", count=2)
        assert s.next_after(D(2026, 1, 1)) == D(2026, 1, 2)
        assert s.next_after(D(2026, 1, 2)) is None

    def test_end_date_is_inclusive(self):
        s = Schedule(rrule="FREQ=DAILY", start_date="2026-01-01",
                     end_date="2026-01-02")
        assert s.next_after(D(2026, 1, 1)) == D(2026, 1, 2)
        assert s.next_after(D(2026, 1, 2)) is None

    def test_accepts_rrule_prefix(self):
        assert Schedule(rrule="RRULE:FREQ=YEARLY",
                        start_date="2026-03-01").first() == D(2026, 3, 1)

    @pytest.mark.parametrize("kwargs", [
        {"rrule": "FREQ=MONTHLY;COUNT=3"},
        {"rrule": "FREQ=MONTHLY;UNTIL=20270101"},
        {"rrule": "DTSTART=20260101;FREQ=MONTHLY"},
        {"rrule": "FREQ=HOURLY"},
        {"rrule": "FREQ=DAILY;BYHOUR=9"},
        {"rrule": "INTERVAL=2"},
        {"rrule": "FREQ=MONTHLY;FREQ=DAILY"},
        {"rrule": "FREQ=MONTHLY;BYMONTHDAY=x"},
        {"rrule": ""},
        {"rrule": "FREQ=DAILY", "end_date": "2026-02-01", "count": 3},
        {"rrule": "FREQ=DAILY", "count": 0},
        {"rrule": "FREQ=DAILY", "end_date": "2025-01-01"},
    ])
    def test_invalid(self, kwargs):
        with pytest.raises(DDBArgsError):
            Schedule(start_date="2026-01-01", **kwargs)


class TestCreate:
    def test_future_start_creates_nothing_yet(self, mgr, L, new_rule,
                                              get_raw):
        result = new_rule()
        rule = result.rule
        assert result.txn_ids == [] and result.error is None
        assert rule.status == RuleStatus.ACTIVE
        assert rule.next_date == "2026-01-01"
        assert rule.version == 1
        raw = get_raw(rule.PK, rule.SK)
        assert raw["GSI1PK"] == {"S": "RULESDUE"}
        assert mgr.get_rule(ledger_id=L, rule_id=rule.rule_id) == rule

    def test_past_start_backfills(self, mgr, L, new_rule, account):
        result = new_rule(today=D(2026, 4, 15))
        assert len(result.txn_ids) == 4
        assert result.rule.next_date == "2026-05-01"
        made = txns(mgr, L)
        assert [t.txn_date for t in made] == [
            "2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01"]
        assert account("Assets:Checking").balance == 4 * 300000

    def test_occurrence_on_today_is_due(self, new_rule):
        assert len(new_rule(today=D(2026, 1, 1)).txn_ids) == 1

    def test_occurrence_fields(self, mgr, L, new_rule):
        result = new_rule(today=D(2026, 1, 1), payee="Acme", memo="pay",
                          tags=["salary"])
        txn = mgr.get_transaction(ledger_id=L, txn_id=result.txn_ids[0],
                                  history=True)
        assert txn.source == TxnSource.RECURRING
        assert txn.rule_id == result.rule.rule_id
        assert txn.txn_date == "2026-01-01"
        assert (txn.payee, txn.memo, txn.tags) == ("Acme", "pay", ["salary"])
        assert txn.creator == "caller"
        assert txn.needs_review is False
        history = txn.history_entries()
        assert history[0].creator == "caller"

    def test_needs_review_default_applies(self, mgr, L, new_rule):
        result = new_rule(today=D(2026, 1, 1),
                          lines=[{"account": "Assets:Checking", "amount": 1},
                                 {"account": "Income", "amount": 1}])
        txn = mgr.get_transaction(ledger_id=L, txn_id=result.txn_ids[0])
        assert txn.needs_review is True

    def test_capped_per_call(self, new_rule):
        result = new_rule(rrule="FREQ=DAILY", start="2025-01-01",
                          today=D(2026, 1, 1))
        assert len(result.txn_ids) == INTERFACE_CATCH_UP_LIMIT
        assert result.more_due is True
        assert result.rule.next_date == "2025-04-11"

    def test_daily_job_finishes_the_rest(self, mgr, L, new_rule):
        new_rule(rrule="FREQ=DAILY", start="2025-12-01", today=D(2026, 1, 1),
                 catch_up_limit=10)
        run = mgr.run_due_rules(today=D(2026, 1, 1))
        assert run.txns_created == 22
        made = txns(mgr, L)
        assert len(made) == 32
        assert len({t.txn_date for t in made}) == 32
        assert sum(t.creator == RECURRING_JOB_CREATOR for t in made) == 22

    def test_ended_when_no_occurrence(self, new_rule, get_raw):
        result = new_rule(rrule="FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=29",
                          start="2026-01-01", end_date="2027-12-31")
        assert result.rule.status == RuleStatus.ENDED
        assert result.rule.next_date is None
        raw = get_raw(result.rule.PK, result.rule.SK)
        assert "GSI1PK" not in raw

    def test_ends_when_schedule_runs_out(self, new_rule, get_raw):
        result = new_rule(count=3, today=D(2026, 12, 1))
        assert len(result.txn_ids) == 3
        assert result.rule.status == RuleStatus.ENDED
        assert result.rule.next_date is None
        raw = get_raw(result.rule.PK, result.rule.SK)
        assert "GSI1PK" not in raw and "next_date" not in raw
        # A DENAS side effect: version unchanged.
        assert result.rule.version == 1

    def test_template_validated_like_a_transaction(self, new_rule):
        with pytest.raises(DDBArgsError):
            new_rule(lines=[{"account": "Assets:Checking", "amount": 1},
                            {"account": "Income:Salary", "amount": 2}])
        with pytest.raises(DDBArgsError):
            new_rule(lines=[{"account": "Assets:Checking", "amount": 1}])

    def test_template_needs_open_accounts(self, mgr, L, new_rule, scan_all):
        mgr.close_account(ledger_id=L, account="Income:Salary")
        before = len(scan_all())
        with pytest.raises(DDBAccountStatusError):
            new_rule()
        assert len(scan_all()) == before

    def test_open_template_accounts_are_a_write_condition(
            self, mgr, L, books, new_rule, monkeypatch):
        real = mgr._load_accounts
        stale = real(L, [books.id("Assets:Checking"),
                         books.id("Income:Salary")])
        mgr.close_account(ledger_id=L, account="Income:Salary")
        monkeypatch.setattr(mgr, "_load_accounts", lambda *a: stale)
        with pytest.raises(DDBAccountStatusError):
            new_rule()
        assert mgr.list_rules(ledger_id=L)[0] == []

    def test_name_is_validated(self, new_rule):
        with pytest.raises(DDBArgsError):
            new_rule(rrule="FREQ=MONTHLY", name="x" * 129)


class TestExactlyOnce:
    def test_a_stale_occurrence_write_is_refused(self, mgr, L, new_rule,
                                                 account):
        rule = new_rule().rule
        accounts = mgr._load_accounts(L, [ln.account_id
                                          for ln in rule.template.lines])
        mgr._write_occurrence(rule, D(2026, 1, 1), D(2026, 2, 1),
                              accounts=accounts, creator="a")
        with pytest.raises(_RuleMoved):
            mgr._write_occurrence(rule, D(2026, 1, 1), D(2026, 2, 1),
                                  accounts=accounts, creator="b")
        assert len(txns(mgr, L)) == 1
        assert account("Assets:Checking").balance == 300000

    def test_concurrent_catch_ups_create_each_occurrence_once(
            self, mgr, L, new_rule, monkeypatch):
        rule = new_rule().rule
        # Interleave: the daily job writes the first occurrence while the
        # interface's catch-up still holds the stale rule.
        real = mgr._write_occurrence
        interfered = []

        def racing(r, occurrence, following, **kwargs):
            if not interfered:
                interfered.append(1)
                mgr.catch_up_rule(ledger_id=L, rule_id=r.rule_id,
                                  creator="job", today=D(2026, 3, 1))
            return real(r, occurrence, following, **kwargs)

        monkeypatch.setattr(mgr, "_write_occurrence", racing)
        result = mgr._catch_up(rule, creator="caller", today=D(2026, 3, 1))
        made = txns(mgr, L)
        assert sorted(t.txn_date for t in made) == [
            "2026-01-01", "2026-02-01", "2026-03-01"]
        assert result.txn_ids == []
        assert result.rule.next_date == "2026-04-01"

    def test_ended_rule_creates_nothing_more(self, mgr, L, new_rule):
        rule = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        # A catch-up still holding the ACTIVE rule is refused.
        result = mgr._catch_up(rule, creator="x", today=D(2026, 6, 1))
        assert result.txn_ids == []
        assert result.rule.status == RuleStatus.ENDED
        assert txns(mgr, L) == []


class TestContention:
    def test_create_retries_the_put_only(self, mgr, L, new_rule,
                                         hold_by_transaction):
        hold_by_transaction(times=2)
        result = new_rule(today=D(2026, 1, 1))
        assert len(result.txn_ids) == 1
        assert len(mgr.list_rules(ledger_id=L)[0]) == 1

    def test_lasting_contention_during_catch_up_never_duplicates_the_rule(
            self, mgr, L, new_rule, monkeypatch):
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        real = mgr.dynamodb_client.transact_write_items

        def contend_on_occurrences(**kwargs):
            if any("Update" in item for item in kwargs["TransactItems"]):
                raise ClientError(
                    {"Error": {"Code": "TransactionCanceledException"},
                     "CancellationReasons": [
                         {"Code": "TransactionConflict"}]},
                    "TransactWriteItems")
            return real(**kwargs)

        monkeypatch.setattr(mgr.dynamodb_client, "transact_write_items",
                            contend_on_occurrences)
        result = new_rule(today=D(2026, 3, 1))
        assert result.txn_ids == [] and result.more_due is True
        assert result.rule.next_date == "2026-01-01"
        assert len(mgr.list_rules(ledger_id=L)[0]) == 1


class TestFailures:
    def test_closed_account_fails_the_rule(self, mgr, L, new_rule, get_raw):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        result = mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id,
                                   creator="x", today=D(2026, 3, 1))
        assert result.txn_ids == []
        assert "CLOSED" in result.error
        failed = result.rule
        assert failed.status == RuleStatus.FAILED
        assert failed.next_date == "2026-02-01"
        assert "CLOSED" in failed.last_error
        assert failed.version == 1
        raw = get_raw(failed.PK, failed.SK)
        assert "GSI1PK" not in raw
        assert mgr.run_due_rules(today=D(2026, 3, 1)).rules_seen == 0

    def test_deleted_template_account_fails_the_rule(self, mgr, L, books,
                                                     new_rule):
        rule = new_rule().rule
        mgr.delete_account(ledger_id=L, account="Income:Salary")
        run = mgr.run_due_rules(today=D(2026, 1, 1))
        assert run.failed_rule_ids == [rule.rule_id]
        assert mgr.get_rule(ledger_id=L,
                            rule_id=rule.rule_id).status == RuleStatus.FAILED

    def test_retry_after_fixing(self, mgr, L, new_rule, get_raw):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                          today=D(2026, 3, 1))
        mgr.reopen_account(ledger_id=L, account="Income:Salary")

        result = mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id,
                                creator="fixer", today=D(2026, 3, 1))
        assert len(result.txn_ids) == 2
        assert result.rule.status == RuleStatus.ACTIVE
        assert result.rule.last_error is None
        assert result.rule.next_date == "2026-04-01"
        assert result.rule.version == 2
        raw = get_raw(rule.PK, rule.SK)
        assert raw["GSI1SK"]["S"].startswith("NEXTDATE#2026-04-01#")
        assert "last_error" not in raw
        made = txns(mgr, L)
        assert sorted(t.txn_date for t in made) == [
            "2026-01-01", "2026-02-01", "2026-03-01"]
        assert [t.creator for t in made[1:]] == ["fixer", "fixer"]

    def test_retry_that_fails_again(self, mgr, L, new_rule):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                          today=D(2026, 3, 1))
        result = mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id,
                                creator="x", today=D(2026, 3, 1))
        assert result.error and result.rule.status == RuleStatus.FAILED
        assert result.rule.next_date == "2026-02-01"

    def test_retry_only_failed(self, mgr, L, new_rule):
        rule = new_rule().rule
        with pytest.raises(DDBRuleStatusError):
            mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id, creator="x")

    def test_retry_version(self, mgr, L, new_rule):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                          today=D(2026, 3, 1))
        mgr.rename_rule(ledger_id=L, rule_id=rule.rule_id, name="Pay")
        with pytest.raises(DDBVersionConflictError):
            mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                           version=1)


class TestEndAndRename:
    def test_end_active(self, mgr, L, new_rule, get_raw):
        rule = new_rule().rule
        ended = mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        assert ended.status == RuleStatus.ENDED
        assert ended.next_date is None and ended.version == 2
        raw = get_raw(rule.PK, rule.SK)
        assert "GSI1PK" not in raw and "next_date" not in raw

    def test_end_failed_gives_up_missed_occurrences(self, mgr, L, new_rule):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                          today=D(2026, 3, 1))
        ended = mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        assert ended.status == RuleStatus.ENDED
        assert ended.last_error is None

    def test_ended_is_final(self, mgr, L, new_rule):
        rule = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        with pytest.raises(DDBRuleStatusError):
            mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        with pytest.raises(DDBRuleStatusError):
            mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id, creator="x")

    def test_ending_keeps_its_transactions(self, mgr, L, new_rule):
        result = new_rule(today=D(2026, 2, 1))
        mgr.end_rule(ledger_id=L, rule_id=result.rule.rule_id)
        assert len(txns(mgr, L)) == 2

    def test_rename(self, mgr, L, new_rule):
        rule = new_rule().rule
        renamed = mgr.rename_rule(ledger_id=L, rule_id=rule.rule_id,
                                  name="Salary", version=1)
        assert (renamed.name, renamed.version) == ("Salary", 2)
        assert renamed.rrule == rule.rrule and renamed.template == \
            rule.template
        with pytest.raises(DDBVersionConflictError):
            mgr.rename_rule(ledger_id=L, rule_id=rule.rule_id, name="x",
                            version=1)

    def test_rename_ended(self, mgr, L, new_rule):
        rule = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        mgr.rename_rule(ledger_id=L, rule_id=rule.rule_id, name="Old pay")

    def test_schedule_and_template_have_no_update(self, mgr):
        assert not hasattr(mgr, "update_rule")
        assert not hasattr(mgr, "delete_rule")
        assert not hasattr(mgr, "pause_rule")

    def test_missing(self, mgr, L, books):
        with pytest.raises(DDBMissingError):
            mgr.end_rule(ledger_id=L, rule_id=gen_id())
        with pytest.raises(DDBMissingError):
            mgr.get_rule(ledger_id=L, rule_id=gen_id())

    def test_list(self, mgr, L, new_rule):
        a = new_rule().rule
        b = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=a.rule_id)
        page, _ = mgr.list_rules(ledger_id=L)
        assert [r.rule_id for r in page] == [a.rule_id, b.rule_id]


class TestDailyJob:
    def test_catches_up_across_ledgers(self, ctv, mgr, L, new_rule):
        new_rule(start="2026-01-01")
        mgr.create_ledger(ledger_id=ctv.other_ledger_id, name="Biz",
                          description="", currency="USD", decimals=2,
                          creator="t")
        mgr.create_account(ledger_id=ctv.other_ledger_id, parent="Assets",
                           name="Bank", creator="t")
        mgr.create_account(ledger_id=ctv.other_ledger_id, parent="Income",
                           name="Sales", creator="t")
        mgr.create_rule(ledger_id=ctv.other_ledger_id, name="Sales",
                        rrule="FREQ=WEEKLY", start_date="2026-01-01",
                        lines=[{"account": "Assets:Bank", "amount": 1},
                               {"account": "Income:Sales", "amount": 1}],
                        creator="t", today=D(2025, 1, 1))
        run = mgr.run_due_rules(today=D(2026, 1, 31))
        assert run.rules_seen == 2
        assert run.txns_created == 1 + 5
        other = mgr.list_transactions(ledger_id=ctv.other_ledger_id)[0]
        assert all(t.creator == RECURRING_JOB_CREATOR for t in other)

    def test_only_due_rules(self, mgr, new_rule):
        new_rule(start="2026-02-01")
        assert mgr.run_due_rules(today=D(2026, 1, 31)).rules_seen == 0
        assert mgr.run_due_rules(today=D(2026, 2, 1)).rules_seen == 1

    def test_rerun_is_a_no_op(self, mgr, new_rule):
        new_rule()
        assert mgr.run_due_rules(today=D(2026, 3, 1)).txns_created == 3
        assert mgr.run_due_rules(today=D(2026, 3, 1)).txns_created == 0

    def test_stops_cleanly_and_resumes(self, mgr, L, new_rule):
        new_rule(rrule="FREQ=DAILY", start="2026-01-01")
        budget = iter(range(5))

        def should_stop():
            return next(budget, None) is None

        run = mgr.run_due_rules(today=D(2026, 1, 10), should_stop=should_stop)
        assert run.stopped_early is True
        created = len(txns(mgr, L))
        assert 0 < created < 10
        mgr.run_due_rules(today=D(2026, 1, 10))
        assert sorted(t.txn_date for t in txns(mgr, L)) == [
            f"2026-01-{d:02d}" for d in range(1, 11)]

    def test_one_rules_error_does_not_stop_others(self, mgr, L, new_rule,
                                                  monkeypatch):
        bad = new_rule().rule
        good = new_rule().rule
        real = mgr._catch_up

        def flaky(rule, **kwargs):
            if rule.rule_id == bad.rule_id:
                raise DDBMissingError("boom")
            return real(rule, **kwargs)

        monkeypatch.setattr(mgr, "_catch_up", flaky)
        run = mgr.run_due_rules(today=D(2026, 1, 1))
        assert run.errored_rule_ids == [bad.rule_id]
        assert mgr.get_rule(ledger_id=L,
                            rule_id=good.rule_id).next_date == "2026-02-01"

    def test_occurrence_writes_bump_updated_at_not_version(self, mgr, L,
                                                           new_rule):
        rule = new_rule().rule
        mgr.run_due_rules(today=D(2026, 1, 1))
        after = mgr.get_rule(ledger_id=L, rule_id=rule.rule_id)
        assert after.version == 1
        assert after.updated_at > rule.updated_at


def template_paths(rule):
    return [line.path for line in rule.template.lines]


PAYCHECK_PATHS = ["Assets:Checking", "Income:Salary"]


class TestTemplatePaths:
    def test_every_result_names_paths(self, mgr, L, new_rule):
        created = new_rule()
        rule = created.rule
        assert template_paths(rule) == PAYCHECK_PATHS
        assert template_paths(mgr.get_rule(
            ledger_id=L, rule_id=rule.rule_id)) == PAYCHECK_PATHS
        assert template_paths(mgr.list_rules(
            ledger_id=L)[0][0]) == PAYCHECK_PATHS
        assert template_paths(mgr.rename_rule(
            ledger_id=L, rule_id=rule.rule_id, name="Pay")) == PAYCHECK_PATHS
        assert template_paths(mgr.end_rule(
            ledger_id=L, rule_id=rule.rule_id)) == PAYCHECK_PATHS

    def test_retry_result(self, mgr, L, new_rule):
        rule = new_rule(today=D(2026, 1, 1)).rule
        mgr.close_account(ledger_id=L, account="Income:Salary")
        mgr.catch_up_rule(ledger_id=L, rule_id=rule.rule_id, creator="x",
                          today=D(2026, 3, 1))
        mgr.reopen_account(ledger_id=L, account="Income:Salary")
        result = mgr.retry_rule(ledger_id=L, rule_id=rule.rule_id,
                                creator="fixer", today=D(2026, 3, 1))
        assert template_paths(result.rule) == PAYCHECK_PATHS

    def test_paths_are_current(self, mgr, L, new_rule):
        rule = new_rule().rule
        mgr.update_account(ledger_id=L, account="Income:Salary",
                           name="Wages", creator="t")
        assert template_paths(mgr.get_rule(
            ledger_id=L, rule_id=rule.rule_id)) == [
                "Assets:Checking", "Income:Wages"]

    def test_deleted_account_has_no_path(self, mgr, L, new_rule):
        rule = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        mgr.delete_account(ledger_id=L, account="Income:Salary")
        assert template_paths(mgr.get_rule(
            ledger_id=L, rule_id=rule.rule_id)) == ["Assets:Checking", None]

    def test_paths_are_never_stored(self, mgr, L, new_rule, get_raw):
        result = new_rule(today=D(2026, 2, 1))
        assert template_paths(result.rule) == PAYCHECK_PATHS
        raw = get_raw(result.rule.PK, result.rule.SK)
        for line in raw["template"]["M"]["lines"]["L"]:
            assert set(line["M"]) == {"account_id", "amount", "cleared"}
        assert len(result.txn_ids) == 2
        for txn_id in result.txn_ids:
            row = get_raw(f"LEDGER#{L}", f"{TXN_SK_PREFIX}{txn_id}")
            for line in row["lines"]["L"]:
                assert set(line["M"]) == {"account_id", "amount", "cleared"}


class TestListStatus:
    def test_filters(self, mgr, L, new_rule):
        a = new_rule().rule
        b = new_rule().rule
        mgr.end_rule(ledger_id=L, rule_id=a.rule_id)
        ended, _ = mgr.list_rules(ledger_id=L, status="ENDED")
        assert [r.rule_id for r in ended] == [a.rule_id]
        active, _ = mgr.list_rules(ledger_id=L, status=RuleStatus.ACTIVE)
        assert [r.rule_id for r in active] == [b.rule_id]
        assert mgr.list_rules(ledger_id=L, status="FAILED") == ([], None)

    def test_pages_may_be_short_or_empty(self, mgr, L, new_rule):
        rules = [new_rule().rule for _ in range(3)]
        mgr.end_rule(ledger_id=L, rule_id=rules[1].rule_id)
        pages, cursor = [], None
        while True:
            page, cursor = mgr.list_rules(ledger_id=L, status="ACTIVE",
                                          limit=1, cursor=cursor)
            pages.append([r.rule_id for r in page])
            if cursor is None:
                break
        assert [] in pages
        assert [i for page in pages for i in page] == [
            rules[0].rule_id, rules[2].rule_id]

    @pytest.mark.parametrize("status", ["active", "PAUSED", 1])
    def test_bad_status(self, mgr, L, books, status):
        with pytest.raises(DDBArgsError):
            mgr.list_rules(ledger_id=L, status=status)


class TestPathsAfterAWriteFailSoft:
    @pytest.fixture
    def paths_read_fails(self, mgr, monkeypatch):
        def _fail(*args, **kwargs):
            raise DDBInternalError("paths read failed")
        monkeypatch.setattr(mgr, "account_paths", _fail)

    def test_create_still_returns(self, mgr, L, new_rule, get_raw,
                                  paths_read_fails):
        result = new_rule(today=D(2026, 2, 1))
        assert template_paths(result.rule) == [None, None]
        assert len(result.txn_ids) == 2
        raw = get_raw(result.rule.PK, result.rule.SK)
        assert raw["rule_id"] == {"S": result.rule.rule_id}

    def test_end_still_returns(self, mgr, L, new_rule, monkeypatch):
        rule = new_rule().rule
        monkeypatch.setattr(mgr, "account_paths", lambda *a, **k: 1 / 0)
        ended = mgr.end_rule(ledger_id=L, rule_id=rule.rule_id)
        assert ended.status == RuleStatus.ENDED
        assert template_paths(ended) == [None, None]

    def test_reads_still_raise(self, mgr, L, new_rule, monkeypatch):
        rule = new_rule().rule
        monkeypatch.setattr(mgr, "account_paths", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            mgr.get_rule(ledger_id=L, rule_id=rule.rule_id)


class TestTemplateLines:
    def test_one_line_may_leave_out_its_amount(self, mgr, L, new_rule,
                                               get_raw):
        result = new_rule(today=D(2026, 1, 1),
                          lines=[{"account": "Liabilities:Visa",
                                  "amount": -50000},
                                 {"account": "Assets:Checking"}])
        assert [line.amount for line in result.rule.template.lines] == [
            -50000, -50000]
        raw = get_raw(result.rule.PK, result.rule.SK)
        assert raw["template"]["M"]["lines"]["L"][1]["M"]["amount"] == {
            "N": "-50000"}
        txn = mgr.get_transaction(ledger_id=L, txn_id=result.txn_ids[0])
        assert [line.amount for line in txn.lines] == [-50000, -50000]

    def test_a_zero_amount_is_refused(self, new_rule):
        with pytest.raises(DDBArgsError):
            new_rule(lines=[*PAYCHECK, {"account": "Liabilities:Visa"}])

    def test_no_line_may_be_cleared(self, mgr, L, new_rule):
        with pytest.raises(DDBArgsError, match="uncleared"):
            new_rule(lines=[{**PAYCHECK[0], "cleared": True}, PAYCHECK[1]])
        assert mgr.list_rules(ledger_id=L)[0] == []

    def test_no_cleared_accounts(self, new_rule):
        with pytest.raises(TypeError):
            new_rule(cleared_accounts=["Assets:Checking"])
