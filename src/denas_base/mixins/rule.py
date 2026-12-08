# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import datetime as dt

import msgspec
from dateutil import rrule as dateutil_rrule

from ..const import (
    GSI1_INDEX_NAME,
    INTERFACE_CATCH_UP_LIMIT,
    RECURRING_JOB_CREATOR,
    RULE_SK_PREFIX,
)
from ..errors import (
    ConditionFailed,
    DDBAccountStatusError,
    DDBArgsError,
    DDBError,
    DDBInternalError,
    DDBMissingError,
    DDBRuleStatusError,
    DDBTransactionConflictError,
    DDBVersionConflictError,
)
from ..types import (
    AccountStatus,
    RecurringRule,
    RuleStatus,
    RuleTemplate,
    TxnSource,
)
from ..util import (
    gen_id,
    parse_date,
    retry_on_transaction_conflict,
    utc_today,
    validate_creator,
    validate_id,
    validate_ledger_id,
    validate_memo,
    validate_name,
    validate_payee,
    validate_tags,
)

# RRULE parts a rule may use. DTSTART is start_date, and COUNT/UNTIL are
# count/end_date, so each has one spelling. Sub-daily frequencies and
# BYHOUR/BYMINUTE/BYSECOND are refused: an occurrence is a date, so they
# would only produce the same date several times.
_ALLOWED_RRULE_PARTS = {"FREQ", "INTERVAL", "WKST", "BYSETPOS", "BYMONTH",
                        "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO", "BYDAY",
                        "BYEASTER"}
_ALLOWED_FREQS = {"YEARLY", "MONTHLY", "WEEKLY", "DAILY"}
_MAX_RRULE_LEN = 512


class Schedule:
    """A Rule's occurrences: an RFC 5545 RRULE from a start date, optionally
    bounded by an inclusive end date or a count. All dates are UTC calendar
    dates.
    """

    def __init__(self, *, rrule, start_date, end_date=None, count=None):
        if not isinstance(rrule, str) or not rrule:
            raise DDBArgsError("rrule must be a non-empty string")
        if len(rrule) > _MAX_RRULE_LEN:
            raise DDBArgsError("rrule too long")

        body = rrule.removeprefix("RRULE:")
        parts = {}
        for part in body.split(";"):
            key, sep, value = part.partition("=")
            key = key.strip().upper()
            if not sep or not value or key in parts:
                raise DDBArgsError(f"Invalid rrule: {rrule!r}")
            if key not in _ALLOWED_RRULE_PARTS:
                raise DDBArgsError(
                    f"rrule part {key} isn't allowed; use start_date, "
                    "end_date or count instead of DTSTART, UNTIL or COUNT"
                    if key in {"DTSTART", "UNTIL", "COUNT"}
                    else f"rrule part {key} isn't allowed")
            parts[key] = value
        # dateutil reads whitespace-separated text as several lines (an
        # rruleset), not one RRULE.
        if any(c.isspace() for c in body):
            raise DDBArgsError(f"Invalid rrule: {rrule!r}")
        if parts.get("FREQ", "").upper() not in _ALLOWED_FREQS:
            raise DDBArgsError(
                f"rrule FREQ must be one of {sorted(_ALLOWED_FREQS)}")
        # dateutil accepts INTERVAL=0, which never advances (after() never
        # returns), and negative intervals, which fail later in first().
        interval = parts.get("INTERVAL", "1")
        if not interval.isdecimal() or int(interval) < 1:
            raise DDBArgsError("rrule INTERVAL must be a positive integer")

        if end_date is not None and count is not None:
            raise DDBArgsError("A rule has an end_date or a count, not both")
        if count is not None and (isinstance(count, bool)
                                  or not isinstance(count, int) or count < 1):
            raise DDBArgsError("count must be a positive integer")

        self.start_date = parse_date(start_date, what="start_date")
        self.end_date = (parse_date(end_date, what="end_date")
                         if end_date is not None else None)
        if self.end_date is not None and self.end_date < self.start_date:
            raise DDBArgsError("end_date is before start_date")

        try:
            self._rrule = dateutil_rrule.rrulestr(
                body, dtstart=_midnight(self.start_date), ignoretz=True,
                forceset=False).replace(
                    count=count,
                    until=(_midnight(self.end_date)
                           if self.end_date is not None else None))
        except (ValueError, TypeError) as exc:
            raise DDBArgsError(f"Invalid rrule: {exc!s}") from exc

    def first(self):
        """The first occurrence on or after the start date, or None."""
        return self._after(self.start_date, inclusive=True)

    def next_after(self, date):
        """The first occurrence strictly after date, or None."""
        return self._after(date, inclusive=False)

    def _after(self, date, *, inclusive):
        found = self._rrule.after(_midnight(date), inc=inclusive)
        return None if found is None else found.date()


def _midnight(date):
    return dt.datetime(date.year, date.month, date.day, tzinfo=dt.UTC)


def schedule_of(rule):
    return Schedule(rrule=rule.rrule, start_date=rule.start_date,
                    end_date=rule.end_date, count=rule.count)


class CatchUpResult(msgspec.Struct, kw_only=True):
    """What one catch-up of one Rule did.

    txn_ids are the Transactions created, oldest first. rule is the Rule
    afterwards. error is set when an occurrence couldn't be created and the
    Rule went FAILED. more_due is True when it stopped at its limit (or was
    told to stop) with occurrences still due; the daily job finishes those.
    contended is True when it stopped because contention on the Rule
    outlasted the retries; more_due is then True too.
    """

    rule: RecurringRule
    txn_ids: list[str] = msgspec.field(default_factory=list)
    error: str | None = None
    more_due: bool = False
    contended: bool = False


class RunDueResult(msgspec.Struct, kw_only=True):
    """What one run of the daily job did."""

    rules_seen: int = 0
    txns_created: int = 0
    failed_rule_ids: list[str] = msgspec.field(default_factory=list)
    errored_rule_ids: list[str] = msgspec.field(
        default_factory=list)
    stopped_early: bool = False


class _RuleMoved(Exception):
    """The Rule was no longer ACTIVE at the occurrence being written."""


class _OccurrenceFailed(Exception):
    """An occurrence can't be created for a reason retrying won't fix."""


class RuleMixin:
    """Recurring Rule operations and occurrence generation.

    Occurrences are created by one catch-up routine, used both by the
    interface (on create and retry, capped at INTERFACE_CATCH_UP_LIMIT per
    call, recording the caller's creator) and by the daily job
    (run_due_rules, recording RECURRING_JOB_CREATOR).

    Each occurrence is one DynamoDB transaction: put the Transaction (source
    RECURRING, the Rule's id, dated the occurrence date), apply it to the
    Account balances as any create does, and advance the Rule's next_date or
    make it ENDED, conditional on the Rule still being ACTIVE with next_date
    equal to the occurrence date. That condition is what makes each
    occurrence happen exactly once even when the interface and the daily job
    catch up one Rule at the same time, and what stops a Rule just ended from
    creating anything more. A refused write applies nothing; the catch-up
    re-reads the Rule with ConsistentRead and carries on or stops.

    Since a Rule's schedule and template never change, an occurrence can
    never use an out-of-date template.

    Every Rule returned to a caller has each template line's path filled in
    (AccountMixin.fill_line_paths), including the Rule in a CatchUpResult
    from create_rule and retry_rule. catch_up_rule and run_due_rules, which
    only the daily job uses, don't spend the read. After a write, a failed
    read leaves the paths None rather than failing the write.
    """

    def rule_sk(self, rule_id):
        return f"{RULE_SK_PREFIX}{rule_id}"

    def _get_rule(self, ledger_id, rule_id, *, consistent):
        try:
            return self.get_row(PK=self.ledger_pk(ledger_id),
                                SK=self.rule_sk(rule_id),
                                consistent=consistent)
        except DDBMissingError as exc:
            raise DDBMissingError(f"Rule not found: {rule_id}") from exc

    def get_rule(self, *, ledger_id, rule_id):
        """One Recurring Rule.

        Raises:
            DDBMissingError: if it does not exist
        """
        validate_ledger_id(ledger_id)
        validate_id(rule_id, what="rule")
        rule = self._get_rule(ledger_id, rule_id, consistent=False)
        self.fill_line_paths(ledger_id, rule.template.lines)
        return rule

    def list_rules(self, *, ledger_id, status=None, limit=50, cursor=None):
        """One page of a Ledger's Recurring Rules, by id (creation order).

        status filters on the query (a FilterExpression), which DynamoDB
        applies after reading limit Rules, so a page may hold fewer than
        limit, or none, and still come with a cursor; keep reading until the
        cursor is None.

        Args:
            status (str or RuleStatus or None): only Rules in this Status;
                None for every Status

        Returns:
            tuple: (list[RecurringRule], str or None)

        Raises:
            DDBArgsError: if an argument is invalid
        """
        validate_ledger_id(ledger_id)
        params = {
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :sk)",
            "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
            "ExpressionAttributeValues": {
                ":pk": self.ts.serialize(self.ledger_pk(ledger_id)),
                ":sk": self.ts.serialize(RULE_SK_PREFIX),
            },
        }
        if status is not None:
            try:
                status = RuleStatus(status)
            except ValueError as exc:
                raise DDBArgsError(f"Invalid status: {status!r}") from exc
            params["FilterExpression"] = "#status = :status"
            params["ExpressionAttributeNames"]["#status"] = "status"
            params["ExpressionAttributeValues"][":status"] = (
                self.serialize_value(status))

        rules, next_cursor = self.run_query(params, cursor=cursor,
                                            limit=limit)
        self.fill_line_paths(ledger_id, [line for rule in rules
                                         for line in rule.template.lines])
        return rules, next_cursor

    def _with_written_paths(self, rule):
        """A Rule just written, with its template lines' paths filled in, or
        None if that read fails (see fill_written_line_paths)."""
        self.fill_written_line_paths(rule.ledger_id, rule.template.lines)
        return rule

    def _with_result_paths(self, result):
        """A CatchUpResult, with its Rule's template paths filled in as
        _with_written_paths does."""
        self._with_written_paths(result.rule)
        return result

    def create_rule(self, *, ledger_id, name, rrule, start_date, lines,
                    creator, end_date=None, count=None, payee=None,
                    memo=None, tags=None, today=None,
                    catch_up_limit=INTERFACE_CATCH_UP_LIMIT):
        """Create a Recurring Rule, then create the occurrences already due.

        The template (lines, payee, memo, tags) is validated like a new
        Transaction, including every Account being OPEN, which the Rule's Put
        condition-checks in the same DynamoDB transaction. The Rule is ACTIVE,
        or ENDED if its schedule has no occurrence on or after start_date.

        Then up to catch_up_limit due occurrences (dated today or earlier,
        UTC) are created straight away, recording this creator; the daily job
        creates the rest.

        Args:
            rrule (str): RFC 5545 RRULE value, e.g. "FREQ=MONTHLY;BYMONTHDAY=1".
                No DTSTART, COUNT or UNTIL.
            start_date (str or date): first possible occurrence
            lines (list): as for create_transaction, so one line may leave
                out its amount, except that no line may be cleared. An
                occurrence's lines are uncleared, since the bank can't have
                seen a Transaction that doesn't exist yet, so there is no
                cleared_accounts either.
            end_date (str or date or None): last possible occurrence
                (inclusive)
            count (int or None): number of occurrences
            today (date or None): override "today" (UTC), for tests
            catch_up_limit (int): occurrences to create in this call

        Returns:
            CatchUpResult

        Raises:
            DDBArgsError: if an argument or the template is invalid
            DDBMissingError: if a template Account doesn't exist
            DDBAccountStatusError: if a template Account is not OPEN
        """
        validate_ledger_id(ledger_id)
        validate_name(name)
        validate_creator(creator)
        schedule = Schedule(rrule=rrule, start_date=start_date,
                            end_date=end_date, count=count)
        validate_payee(payee)
        validate_memo(memo)
        tags = [] if tags is None else tags
        validate_tags(tags)

        txn_lines = self._resolve_lines(ledger_id, lines)
        if any(line.cleared for line in txn_lines):
            raise DDBArgsError("A rule's lines can't be cleared; each "
                               "occurrence starts uncleared")
        accounts = self._load_accounts(
            ledger_id, [line.account_id for line in txn_lines])
        self.fill_balancing_amount(txn_lines, accounts)
        self.validate_lines(txn_lines, accounts)
        for account in accounts.values():
            if account.status != AccountStatus.OPEN:
                raise DDBAccountStatusError(
                    f"Account {account.name} ({account.account_id}) is "
                    f"{account.status}")

        first = schedule.first()
        rule = RecurringRule(
            ledger_id=ledger_id, rule_id=gen_id(), name=name, rrule=rrule,
            start_date=schedule.start_date.isoformat(),
            end_date=(schedule.end_date.isoformat()
                      if schedule.end_date else None),
            count=count,
            template=RuleTemplate(lines=txn_lines, payee=payee, memo=memo,
                                  tags=list(tags)),
            status=RuleStatus.ACTIVE if first else RuleStatus.ENDED,
            next_date=first.isoformat() if first else None,
            creator=creator)

        self._put_rule(rule, sorted(accounts))
        return self._with_result_paths(self._catch_up(
            rule, creator=creator, today=today, limit=catch_up_limit))

    @retry_on_transaction_conflict()
    def _put_rule(self, rule, account_ids):
        """Put a new Rule, condition-checking its template Accounts are OPEN.

        Only this write is retried on contention, never create_rule as a
        whole: a retry that wrapped the catch-up too would put a second Rule.
        """
        items = [{"Put": self.put_entry(rule)}]
        for account_id in account_ids:
            items.append({"ConditionCheck": self.condition_check_entry(
                PK=rule.PK, SK=self.account_sk(account_id),
                conditions=["#status = :open"],
                values={":open": AccountStatus.OPEN})})

        try:
            self.transact(items, what="rule")
        except ConditionFailed as exc:
            self._raise_for_account_failure(exc.failed, account_ids, 1)
            raise DDBInternalError("Rule id collision") from exc

    @retry_on_transaction_conflict()
    def rename_rule(self, *, ledger_id, rule_id, name, version=None):
        """Rename a Rule; the only editable field. Allowed in any Status.

        Raises:
            DDBMissingError: if it does not exist
            DDBVersionConflictError: if version is set and did not match
        """
        validate_name(name)
        return self._with_written_paths(self._caller_rule_update(
            ledger_id=ledger_id, rule_id=rule_id, version=version,
            set_attrs={"name": name}, what="rule rename"))

    def retry_rule(self, *, ledger_id, rule_id, creator, version=None,
                   today=None, catch_up_limit=INTERFACE_CATCH_UP_LIMIT):
        """Retry a FAILED Rule: make it ACTIVE again (restoring its index
        entry and clearing last_error), then catch it up from the occurrence
        it failed on, with the same per-call cap as create. If an occurrence
        still can't be created, it goes back to FAILED and the result carries
        the error.

        Returns:
            CatchUpResult

        Raises:
            DDBRuleStatusError: if it is not FAILED
            DDBVersionConflictError: if version is set and did not match
        """
        validate_creator(creator)
        rule = self._retry_rule_update(ledger_id=ledger_id, rule_id=rule_id,
                                       version=version)
        return self._with_result_paths(self._catch_up(
            rule, creator=creator, today=today, limit=catch_up_limit))

    @retry_on_transaction_conflict()
    def _retry_rule_update(self, *, ledger_id, rule_id, version):
        validate_ledger_id(ledger_id)
        validate_id(rule_id, what="rule")
        # The index key needs next_date, which a FAILED Rule keeps and never
        # changes while FAILED, so reading it here and conditioning on the
        # Status is enough.
        current = self._get_rule(ledger_id, rule_id, consistent=True)
        if current.status != RuleStatus.FAILED:
            raise DDBRuleStatusError(f"Rule is {current.status}, not FAILED")
        active = RecurringRule.from_item(current.serialize(ts=self.ts),
                                         td=self.td)
        active.status = RuleStatus.ACTIVE
        active.render_keys()
        return self._caller_rule_update(
            ledger_id=ledger_id, rule_id=rule_id, version=version,
            set_attrs={"status": RuleStatus.ACTIVE, "GSI1PK": active.GSI1PK,
                       "GSI1SK": active.GSI1SK},
            remove=["last_error"],
            conditions=["#status = :failed", "#next_date = :next_date"],
            values={":failed": RuleStatus.FAILED,
                    ":next_date": current.next_date},
            what="rule retry")

    @retry_on_transaction_conflict()
    def end_rule(self, *, ledger_id, rule_id, version=None):
        """End an ACTIVE or FAILED Rule. It will never create another
        Transaction; ending a FAILED one gives up its missed occurrences.
        ENDED is final. Removes next_date, last_error and its index entry.

        Raises:
            DDBRuleStatusError: if it is already ENDED
            DDBVersionConflictError: if version is set and did not match
        """
        return self._with_written_paths(self._caller_rule_update(
            ledger_id=ledger_id, rule_id=rule_id, version=version,
            set_attrs={"status": RuleStatus.ENDED},
            remove=["next_date", "last_error", "GSI1PK", "GSI1SK"],
            conditions=["#status IN (:active, :failed)"],
            values={":active": RuleStatus.ACTIVE,
                    ":failed": RuleStatus.FAILED},
            what="rule end"))

    def _caller_rule_update(self, *, ledger_id, rule_id, version, set_attrs,
                            what, remove=None, conditions=(), values=None):
        validate_ledger_id(ledger_id)
        validate_id(rule_id, what="rule")
        conditions = list(conditions)
        values = dict(values or {})
        if version is not None:
            conditions.append("#version = :expected_version")
            values[":expected_version"] = version

        update = self.update_entry(
            PK=self.ledger_pk(ledger_id), SK=self.rule_sk(rule_id),
            set_attrs=set_attrs, remove=remove, conditions=conditions,
            values=values, bump_version=True)
        try:
            return self.update_item(update, what=what)
        except ConditionFailed as exc:
            old = exc.failed[0]
            if old is None:
                raise DDBMissingError(f"Rule not found: {rule_id}") from exc
            if version is not None and old.version != version:
                raise DDBVersionConflictError(
                    f"Rule {rule_id} changed since it was read") from exc
            raise DDBRuleStatusError(
                f"Rule is {old.status}; can't {what.removeprefix('rule ')} "
                "it") from exc

    # ------------------------------------------------------------------
    # Catch-up
    # ------------------------------------------------------------------

    def catch_up_rule(self, *, ledger_id, rule_id, creator, today=None,
                      limit=None, should_stop=None):
        """Create every due occurrence of one Rule, oldest first.

        Args:
            creator (str): recorded on the Transactions created
            today (date or None): override "today" (UTC)
            limit (int or None): stop after this many
            should_stop (callable or None): checked before each occurrence;
                returning True stops cleanly

        Returns:
            CatchUpResult
        """
        validate_ledger_id(ledger_id)
        validate_id(rule_id, what="rule")
        validate_creator(creator)
        rule = self._get_rule(ledger_id, rule_id, consistent=True)
        return self._catch_up(rule, creator=creator, today=today, limit=limit,
                              should_stop=should_stop)

    def _catch_up(self, rule, *, creator, today=None, limit=None,
                  should_stop=None):
        """Loop one occurrence at a time until next_date is after today.

        Stopping (at the limit, or when should_stop says so) never loses or
        repeats an occurrence, since each one advances next_date as it is
        written.
        """
        today = utc_today() if today is None else parse_date(today,
                                                             what="today")
        result = CatchUpResult(rule=rule)
        if rule.status != RuleStatus.ACTIVE:
            return result

        schedule = schedule_of(rule)
        # Read once per catch-up: needs_review only depends on whether a
        # template line is on a top-level Account, which never changes.
        try:
            accounts = self._load_accounts(
                rule.ledger_id,
                [line.account_id for line in rule.template.lines])
        except DDBMissingError as exc:
            result.rule = self._fail_rule(rule, str(exc))
            result.error = str(exc)
            return result

        while (result.rule.status == RuleStatus.ACTIVE
               and result.rule.next_date is not None
               and parse_date(result.rule.next_date) <= today):
            if (limit is not None and len(result.txn_ids) >= limit) or (
                    should_stop is not None and should_stop()):
                result.more_due = True
                break

            rule = result.rule
            occurrence = parse_date(rule.next_date)
            following = schedule.next_after(occurrence)
            try:
                txn = self._write_occurrence(rule, occurrence, following,
                                             accounts=accounts,
                                             creator=creator)
            except _RuleMoved:
                result.rule = self._get_rule(rule.ledger_id, rule.rule_id,
                                             consistent=True)
                continue
            except DDBTransactionConflictError:
                # Contention outlasted the retries. Nothing was written for
                # this occurrence, so stop here; the daily job (or the next
                # call) picks up from next_date.
                self.logger.warning("Contention catching up rule",
                                    ledger_id=rule.ledger_id,
                                    rule_id=rule.rule_id)
                result.more_due = True
                result.contended = True
                break
            except _OccurrenceFailed as exc:
                result.error = str(exc)
                result.rule = self._fail_rule(rule, str(exc))
                break

            result.txn_ids.append(txn.txn_id)
            result.rule = _advanced(rule, following, txn.updated_at)

        return result

    @retry_on_transaction_conflict()
    def _write_occurrence(self, rule, occurrence, following, *, accounts,
                          creator):
        """Write one occurrence, exactly once; see the class docstring."""
        txn = self._new_transaction(
            ledger_id=rule.ledger_id, txn_date=occurrence.isoformat(),
            lines=[msgspec.structs.replace(line)
                   for line in rule.template.lines],
            accounts=accounts, source=TxnSource.RECURRING,
            rule_id=rule.rule_id, needs_review=None,
            payee=rule.template.payee, memo=rule.template.memo,
            tags=rule.template.tags, creator=creator)
        txn_items, account_ids = self._create_items(txn)

        advanced = _advanced(rule, following, txn.updated_at)
        if advanced.status == RuleStatus.ACTIVE:
            set_attrs = {"next_date": advanced.next_date,
                         "GSI1SK": advanced.GSI1SK}
            remove = None
        else:
            set_attrs = {"status": RuleStatus.ENDED}
            remove = ["next_date", "GSI1PK", "GSI1SK"]
        rule_update = self.update_entry(
            PK=rule.PK, SK=rule.SK, set_attrs=set_attrs, remove=remove,
            conditions=["#status = :active", "#next_date = :occurrence"],
            values={":active": RuleStatus.ACTIVE,
                    ":occurrence": occurrence.isoformat()})

        items = [{"Update": rule_update}, *txn_items]
        try:
            self.transact(items, what="occurrence")
        except ConditionFailed as exc:
            if 0 in exc.failed:
                raise _RuleMoved() from exc
            # Position 1 is the Transaction Put; Accounts start at 2.
            try:
                self._raise_for_account_failure(exc.failed, account_ids, 2)
            except DDBError as account_exc:
                raise _OccurrenceFailed(str(account_exc)) from exc
            raise DDBInternalError("Transaction id collision") from exc

        return txn

    @retry_on_transaction_conflict()
    def _fail_rule(self, rule, error):
        """Set a Rule FAILED at its current occurrence with last_error.

        Keeps next_date (the occurrence that failed) and drops the index
        entry, so the daily job skips it until a person retries it. A side
        effect, so version is unchanged. Conditional on the Rule still being
        ACTIVE at that occurrence; if not, returns the Rule as it now is.
        """
        update = self.update_entry(
            PK=rule.PK, SK=rule.SK,
            set_attrs={"status": RuleStatus.FAILED,
                       "last_error": error[:1024]},
            remove=["GSI1PK", "GSI1SK"],
            conditions=["#status = :active", "#next_date = :next_date"],
            values={":active": RuleStatus.ACTIVE,
                    ":next_date": rule.next_date})
        try:
            failed = self.update_item(update, what="rule")
        except ConditionFailed:
            return self._get_rule(rule.ledger_id, rule.rule_id,
                                  consistent=True)
        self.logger.warning("Recurring rule failed", ledger_id=rule.ledger_id,
                            rule_id=rule.rule_id, error=error)
        return failed

    def run_due_rules(self, *, today=None, should_stop=None,
                      creator=RECURRING_JOB_CREATOR):
        """The daily job: catch up every due Rule in every Ledger.

        Queries GSI1 RULESDUE for every ACTIVE Rule whose next_date is today
        (UTC) or earlier, and catches each up until its next_date is after
        today. should_stop is checked before each occurrence; denas-recurring
        passes one that trips well before Lambda's 15-minute limit, and the
        next run carries on. The index is eventually consistent, so a Rule
        just ended or advanced may show up; the occurrence write re-checks
        both.

        One Rule's error, or lasting contention on it, is logged and doesn't
        stop the others.

        Returns:
            RunDueResult
        """
        today = utc_today() if today is None else parse_date(today,
                                                             what="today")
        upper = f"NEXTDATE#{(today + dt.timedelta(days=1)).isoformat()}"
        params = {
            "IndexName": GSI1_INDEX_NAME,
            "KeyConditionExpression": "#pk = :pk AND #sk < :upper",
            "ExpressionAttributeNames": {"#pk": "GSI1PK", "#sk": "GSI1SK"},
            "ExpressionAttributeValues": {
                ":pk": self.ts.serialize(RecurringRule.KEY_ATTRS["GSI1PK"]),
                ":upper": self.ts.serialize(upper),
            },
        }

        result = RunDueResult()
        cursor = None
        while True:
            if should_stop is not None and should_stop():
                result.stopped_early = True
                return result
            page, cursor = self.run_query(params, cursor=cursor)
            for rule in page:
                if should_stop is not None and should_stop():
                    result.stopped_early = True
                    return result
                result.rules_seen += 1
                try:
                    caught = self._catch_up(rule, creator=creator,
                                            today=today,
                                            should_stop=should_stop)
                except DDBError:
                    self.logger.exception("Error catching up rule",
                                          ledger_id=rule.ledger_id,
                                          rule_id=rule.rule_id)
                    result.errored_rule_ids.append(rule.rule_id)
                    continue
                result.txns_created += len(caught.txn_ids)
                if caught.error is not None:
                    result.failed_rule_ids.append(rule.rule_id)
                if caught.contended:
                    # Left due for the next run; the other Rules go on.
                    result.errored_rule_ids.append(rule.rule_id)
                elif caught.more_due:
                    result.stopped_early = True
                    return result
            if cursor is None:
                return result


def _advanced(rule, following, updated_at):
    """The Rule after an occurrence: next_date moved on, or ENDED."""
    out = msgspec.structs.replace(rule, updated_at=updated_at)
    if following is None:
        out.status = RuleStatus.ENDED
        out.next_date = None
    else:
        out.next_date = following.isoformat()
    out.render_keys()
    return out
