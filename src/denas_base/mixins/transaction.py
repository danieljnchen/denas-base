# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from collections import Counter

import msgspec

from ..const import (
    GSI1_INDEX_NAME,
    GSI2_INDEX_NAME,
    MAX_TXN_LINES,
    MIN_TXN_LINES,
    STALE_READ_RETRY_ATTEMPTS,
    TXN_SK_PREFIX,
)
from ..errors import (
    ConditionFailed,
    DDBAccountStatusError,
    DDBArgsError,
    DDBInternalError,
    DDBMissingError,
    DDBTransactionConflictError,
    DDBTransactionStatusError,
    DDBVersionConflictError,
)
from ..types import (
    AccountStatus,
    HistoryEntry,
    Transaction,
    TxnLine,
    TxnSource,
    TxnStatus,
    decode_history,
    encode_history,
)
from ..util import (
    UNSET,
    gen_id,
    isotime,
    parse_date,
    retry_on_transaction_conflict,
    validate_amount,
    validate_creator,
    validate_id,
    validate_ledger_id,
    validate_memo,
    validate_payee,
    validate_tags,
)


class TransactionMixin:
    """Transaction operations.

    Every Transaction write is one DynamoDB transaction: the Transaction row,
    plus one update per Account whose lines change, which ADDs the change to
    its balance and num_lines and is conditional on the Account being OPEN.
    Lines on one Account are merged into one update, since a DynamoDB
    transaction can't touch an item twice. An Account whose (account, amount)
    lines are unchanged gets no update at all, which is what lets an edit
    leave a line on a CLOSED Account alone while changing everything else.
    The worst case is 49 old + 49 new Accounts + the row = 99 items, under
    DynamoDB's 100.

    Edit and delete are ALWAYS conditional on the version DENAS read, even
    when the caller named none: the change to each balance is computed from
    the old lines, so applying it against a newer Transaction would lose an
    update. On a failed fence DENAS re-reads with ConsistentRead, recomputes
    and retries; a caller that named a version gets DDBVersionConflictError
    instead. If every retry loses, the write raises
    DDBTransactionConflictError, which the caller may retry unchanged: it is
    contention, not a stale view of the caller's.

    Every Transaction returned has each line's path filled in from one read
    of the Ledger's Accounts per call (AccountMixin.fill_line_paths); so do
    the snapshots in get_transaction(history=True). After a write, a failed
    read leaves the paths None rather than failing the write that committed
    (fill_written_line_paths). Paths are never stored: a rename or move
    rewrites nothing that refers to the Account, so a stored path would go
    stale.

    A Transaction returned carries its history only from
    get_transaction(history=True), decoded; everything else returns it with
    history None, as a listing does.
    """

    def txn_sk(self, txn_id):
        return f"{TXN_SK_PREFIX}{txn_id}"

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _resolve_lines(self, ledger_id, lines):
        """Coerce caller lines to TxnLines, resolving account paths to ids.

        Each line is a TxnLine or a dict with "account" (an id or a path) or
        "account_id", "amount", and optionally "cleared" (default False).

        At most one line may leave amount out (an explicit None is still
        refused, as a likely bug in the caller); its TxnLine has
        amount None until fill_balancing_amount sets it, which needs the
        Accounts' types.

        Raises:
            DDBArgsError: if a line is malformed, an amount invalid, or more
                than one line has no amount
            DDBMissingError: if an account path does not resolve
        """
        if not isinstance(lines, list):
            raise DDBArgsError("Lines must be a list")

        resolved = {}
        out = []
        for line in lines:
            if isinstance(line, TxnLine):
                line = {"account_id": line.account_id, "amount": line.amount,
                        "cleared": line.cleared}
            if not isinstance(line, dict):
                raise DDBArgsError("Each line must be a dict")

            unknown = set(line) - {"account", "account_id", "amount",
                                   "cleared"}
            if unknown:
                raise DDBArgsError(f"Unknown line fields: {sorted(unknown)}")

            ref = line.get("account_id", line.get("account"))
            if ("account" in line) == ("account_id" in line):
                raise DDBArgsError(
                    "Each line needs exactly one of account or account_id")
            if ref not in resolved:
                resolved[ref] = self.resolve_account_id(ledger_id, ref)

            amount = line.get("amount")
            if "amount" in line:
                validate_amount(amount)
            elif any(ln.amount is None for ln in out):
                raise DDBArgsError("At most one line may leave out its amount")
            cleared = line.get("cleared", False)
            if not isinstance(cleared, bool):
                raise DDBArgsError("cleared must be a boolean")

            out.append(TxnLine(account_id=resolved[ref], amount=amount,
                               cleared=cleared))
        return out

    def _resolve_account_refs(self, ledger_id, refs, *, what):
        """The ids a list of Account refs (ids or paths) name.

        Returns:
            dict: account_id -> the ref as given, for messages

        Raises:
            DDBArgsError: if refs is not a list, or a ref is malformed
            DDBMissingError: if a path does not resolve
        """
        if not isinstance(refs, list):
            raise DDBArgsError(f"{what} must be a list of accounts")
        return {self.resolve_account_id(ledger_id, ref): ref for ref in refs}

    def _load_accounts(self, ledger_id, account_ids):
        """The Account rows lines name, read with ConsistentRead.

        Types never change, so these are authoritative for the accounting
        equation; Status is only used for early, friendlier errors, since the
        write's conditions enforce it.

        Raises:
            DDBMissingError: if an Account is not in this Ledger
        """
        pk = self.ledger_pk(ledger_id)
        ids = sorted(set(account_ids))
        rows = self.batch_get_rows([(pk, self.account_sk(i)) for i in ids],
                                   consistent=True)
        accounts = {}
        for account_id in ids:
            row = rows.get((pk, self.account_sk(account_id)))
            if row is None:
                raise DDBMissingError(
                    f"Account not found in this ledger: {account_id}")
            accounts[account_id] = row
        return accounts

    def validate_lines(self, lines, accounts):
        """Validate lines as a new Transaction's, except Account Status.

        * between 2 and 49 lines, naming at least 2 DISTINCT Accounts
          (several lines may share an Account)
        * no zero amounts, every amount an integer (see util.validate_amount)
        * no line on a DELETED Account
        * the accounting equation: amounts on ASSET and EXPENSE Accounts
          minus those on LIABILITY, EQUITY and INCOME Accounts sum to zero

        Raises:
            DDBArgsError: if a rule is broken
            DDBAccountStatusError: if a line names a DELETED Account
        """
        if len(lines) < MIN_TXN_LINES:
            raise DDBArgsError(f"A transaction needs at least {MIN_TXN_LINES} "
                               "lines")
        if len(lines) > MAX_TXN_LINES:
            raise DDBArgsError(f"A transaction may have at most "
                               f"{MAX_TXN_LINES} lines")
        if len({line.account_id for line in lines}) < 2:
            raise DDBArgsError(
                "A transaction must name at least two different accounts")

        imbalance = 0
        for line in lines:
            validate_amount(line.amount)
            account = accounts[line.account_id]
            if account.status == AccountStatus.DELETED:
                raise DDBAccountStatusError(
                    f"Account {line.account_id} is DELETED")
            imbalance += account.account_type.equation_sign * line.amount

        if imbalance != 0:
            raise DDBArgsError(
                "Transaction doesn't balance: ASSET + EXPENSE - LIABILITY - "
                f"EQUITY - INCOME = {imbalance}, not 0")

    def fill_balancing_amount(self, lines, accounts):
        """Give the line without an amount, if any, the amount that makes
        lines balance under the accounting equation (see validate_lines).

        Raises:
            DDBArgsError: if that amount is 0 or out of range
        """
        missing = [line for line in lines if line.amount is None]
        if not missing:
            return
        line = missing[0]
        imbalance = sum(
            accounts[other.account_id].account_type.equation_sign
            * other.amount for other in lines if other is not line)
        # equation_sign is +1 or -1, so it is its own inverse.
        amount = (-imbalance
                  * accounts[line.account_id].account_type.equation_sign)
        if amount == 0:
            raise DDBArgsError(
                "The lines already balance, so the line without an amount "
                "would be 0")
        validate_amount(amount)
        line.amount = amount

    def _balance_entries(self, ledger_id, old_lines, new_lines):
        """Update entries for every Account whose lines change.

        Returns:
            list[tuple[str, dict]]: (account_id, update dict), sorted by
                account id so positions are stable
        """
        old = _lines_by_account(old_lines)
        new = _lines_by_account(new_lines)
        entries = []
        for account_id in sorted(set(old) | set(new)):
            before = old.get(account_id, Counter())
            after = new.get(account_id, Counter())
            if before == after:
                continue

            balance_delta = (sum(a * n for a, n in after.items())
                             - sum(a * n for a, n in before.items()))
            lines_delta = after.total() - before.total()
            entries.append((account_id, self.update_entry(
                PK=self.ledger_pk(ledger_id), SK=self.account_sk(account_id),
                add={"balance": balance_delta, "num_lines": lines_delta},
                conditions=["#status = :open"],
                values={":open": AccountStatus.OPEN})))
        return entries

    def _raise_for_account_failure(self, failed, account_ids, offset):
        """Map a failed Account update onto an error."""
        for index, account_id in enumerate(account_ids, start=offset):
            if index not in failed:
                continue
            old = failed[index]
            if old is None:
                raise DDBMissingError(
                    f"Account not found in this ledger: {account_id}")
            raise DDBAccountStatusError(
                f"Account {old.path or old.name} ({account_id}) is "
                f"{old.status}; its balance can't change")

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    def _new_transaction(self, *, ledger_id, txn_date, lines, accounts,
                         source, rule_id, needs_review, payee, memo, tags,
                         creator):
        if needs_review is None:
            needs_review = (source == TxnSource.PLAID or any(
                accounts[line.account_id].is_top_level for line in lines))

        txn = Transaction(ledger_id=ledger_id, txn_id=gen_id(),
                          txn_date=txn_date, lines=lines, source=source,
                          rule_id=rule_id, needs_review=needs_review,
                          payee=payee, memo=memo, tags=list(tags),
                          creator=creator)
        txn.history = encode_history([HistoryEntry(
            at=txn.created_at, creator=creator, version=txn.version,
            transaction=txn.snapshot())])
        return txn

    def _create_items(self, txn):
        entries = self._balance_entries(txn.ledger_id, [], txn.lines)
        items = [{"Put": self.put_entry(txn)}]
        items.extend({"Update": update} for _, update in entries)
        return items, [account_id for account_id, _ in entries]

    @retry_on_transaction_conflict()
    def create_transaction(self, *, ledger_id, txn_date, lines, creator,
                           source=TxnSource.MANUAL, payee=None, memo=None,
                           tags=None, needs_review=None,
                           cleared_accounts=None):
        """Create a Transaction and apply it to the Account balances.

        Every Account it names must be OPEN (a condition on each balance
        update). The id is a UUIDv7 DENAS generates.

        needs_review defaults to True for a PLAID Transaction or one with a
        line on a top-level Account ("a credit card" before saying which),
        else False; passing it overrides the default.

        Args:
            ledger_id (str): the Ledger
            txn_date (str or date): "YYYY-MM-DD"
            lines (list): see _resolve_lines. One line may leave out its
                amount, and gets the one that makes the Transaction balance.
            creator (str): who or what is creating it
            source (str or TxnSource): MANUAL or PLAID. Only a Recurring Rule
                creates RECURRING.
            payee (str or None): at most 256 characters
            memo (str or None): at most 4,096 characters
            tags (list[str] or None): at most 20, each at most 64 characters
            needs_review (bool or None): None for the default
            cleared_accounts (list or None): Accounts (ids or paths) whose
                lines are written cleared, whatever the lines say; each must
                have a line

        Returns:
            Transaction: without history

        Raises:
            DDBArgsError: if an argument is invalid or the lines don't
                balance
            DDBMissingError: if an Account doesn't exist in this Ledger
            DDBAccountStatusError: if an Account is not OPEN
        """
        validate_ledger_id(ledger_id)
        validate_creator(creator)
        try:
            source = TxnSource(source)
        except ValueError as exc:
            raise DDBArgsError(f"Invalid source: {source!r}") from exc
        if source == TxnSource.RECURRING:
            raise DDBArgsError(
                "Only a recurring rule creates RECURRING transactions")
        txn_date = parse_date(txn_date, what="Transaction date").isoformat()
        validate_payee(payee)
        validate_memo(memo)
        tags = [] if tags is None else tags
        validate_tags(tags)
        if needs_review is not None and not isinstance(needs_review, bool):
            raise DDBArgsError("needs_review must be a boolean")

        lines = self._resolve_lines(ledger_id, lines)
        if cleared_accounts is not None:
            _mark_cleared(lines, self._resolve_account_refs(
                ledger_id, cleared_accounts, what="cleared_accounts"), True)
        accounts = self._load_accounts(ledger_id,
                                       [line.account_id for line in lines])
        self.fill_balancing_amount(lines, accounts)
        self.validate_lines(lines, accounts)
        _refuse_unopen(lines, accounts)

        txn = self._new_transaction(
            ledger_id=ledger_id, txn_date=txn_date, lines=lines,
            accounts=accounts, source=source, rule_id=None,
            needs_review=needs_review, payee=payee, memo=memo, tags=tags,
            creator=creator)
        items, account_ids = self._create_items(txn)

        try:
            self.transact(items, what="transaction")
        except ConditionFailed as exc:
            self._raise_for_account_failure(exc.failed, account_ids, 1)
            raise DDBInternalError("Transaction id collision") from exc

        return self._written_result(txn)

    def _written_result(self, txn):
        """A Transaction just written, as returned: without history, and
        with paths as fill_written_line_paths gives them."""
        txn.history = None
        self.fill_written_line_paths(txn.ledger_id, txn.lines)
        return txn

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_transaction(self, *, ledger_id, txn_id, history=False):
        """One Transaction, ACTIVE or DELETED.

        Without history, history is None, as in a listing. With it, history
        is the decoded list of HistoryEntry, oldest first, so it reads as a
        list rather than a compressed blob; such a Transaction can't be
        stored again (see Transaction.storage_builtins). Each entry's
        transaction has each line's path added next to its account_id: the
        Account's path now, not when the entry was written, and None if it
        has since been DELETED. One read of the Accounts serves the lines and
        every entry.

        Raises:
            DDBArgsError: if an argument is invalid
            DDBMissingError: if it does not exist
        """
        validate_ledger_id(ledger_id)
        validate_id(txn_id, what="transaction")
        if not isinstance(history, bool):
            raise DDBArgsError("history must be a boolean")
        txn = self._get_txn(ledger_id, txn_id, consistent=False)
        if not history:
            txn.history = None
            self.fill_line_paths(ledger_id, txn.lines)
            return txn

        entries = txn.history_entries()
        snapshots = [e.transaction for e in entries]
        paths = self.account_paths(
            ledger_id, [line.account_id for line in txn.lines]
            + [line["account_id"] for snap in snapshots
               for line in snap["lines"]])
        for line in txn.lines:
            line.path = paths.get(line.account_id)
        for snap in snapshots:
            snap["lines"] = [_with_path(line, paths) for line in snap["lines"]]
        txn.history = entries
        return txn

    def _get_txn(self, ledger_id, txn_id, *, consistent):
        try:
            return self.get_row(PK=self.ledger_pk(ledger_id),
                                SK=self.txn_sk(txn_id), consistent=consistent)
        except DDBMissingError as exc:
            raise DDBMissingError(f"Transaction not found: {txn_id}") from exc

    def list_transactions(self, *, ledger_id, start_date=None, end_date=None,
                          newest_first=False, limit=50, cursor=None):
        """One page of a Ledger's ACTIVE Transactions by date (inclusive
        range), without history. DELETED ones aren't indexed.

        Returns:
            tuple: (list[Transaction], str or None)
        """
        return self._list_by_date(
            index=GSI1_INDEX_NAME, pk_attr="GSI1PK", sk_attr="GSI1SK",
            pk=Transaction.KEY_ATTRS["GSI1PK"].format(ledger_id=ledger_id),
            ledger_id=ledger_id, start_date=start_date, end_date=end_date,
            newest_first=newest_first, limit=limit, cursor=cursor)

    def list_review_queue(self, *, ledger_id, start_date=None, end_date=None,
                          newest_first=False, limit=50, cursor=None):
        """One page of the ACTIVE Transactions that need review, by date,
        without history.

        Returns:
            tuple: (list[Transaction], str or None)
        """
        return self._list_by_date(
            index=GSI2_INDEX_NAME, pk_attr="GSI2PK", sk_attr="GSI2SK",
            pk=Transaction.KEY_ATTRS["GSI2PK"].format(ledger_id=ledger_id),
            ledger_id=ledger_id, start_date=start_date, end_date=end_date,
            newest_first=newest_first, limit=limit, cursor=cursor)

    def _list_by_date(self, *, index, pk_attr, sk_attr, pk, ledger_id,
                      start_date, end_date, newest_first, limit, cursor):
        validate_ledger_id(ledger_id)
        low = "TXNDATE#"
        high = "TXNDATE#~"
        if start_date is not None:
            low += parse_date(start_date, what="start_date").isoformat()
        if end_date is not None:
            # "~" sorts after "#TXN#<uuid>", so the whole end date is in.
            high = (f"TXNDATE#{parse_date(end_date, what='end_date')}"
                    "#~")

        txns, next_cursor = self.run_query({
            "IndexName": index,
            "KeyConditionExpression": "#pk = :pk AND #sk BETWEEN :low AND "
                                      ":high",
            "ExpressionAttributeNames": {"#pk": pk_attr, "#sk": sk_attr},
            "ExpressionAttributeValues": {
                ":pk": self.ts.serialize(pk),
                ":low": self.ts.serialize(low),
                ":high": self.ts.serialize(high),
            },
            "ScanIndexForward": not newest_first,
        }, cursor=cursor, limit=limit)
        # The indexes project ALL attributes; listings leave history out.
        for txn in txns:
            txn.history = None
        self.fill_line_paths(ledger_id,
                             [line for txn in txns for line in txn.lines])
        return txns, next_cursor

    # ------------------------------------------------------------------
    # Edit and delete
    # ------------------------------------------------------------------

    def _fenced_txn_write(self, *, ledger_id, txn_id, version, plan, what):
        """Read a Transaction, plan a write, and apply it fenced on the
        version read. plan(txn) returns (new_txn_row, old_lines, new_lines),
        or a Transaction to return without writing (a no-op).

        See the class docstring for why the fence is unconditional.
        """
        validate_ledger_id(ledger_id)
        validate_id(txn_id, what="transaction")

        for attempt in range(STALE_READ_RETRY_ATTEMPTS):
            txn = self._get_txn(ledger_id, txn_id,
                                consistent=version is not None or attempt > 0)
            if version is not None and txn.version != version:
                raise DDBVersionConflictError(
                    f"Transaction {txn_id} changed since it was read")
            if txn.status != TxnStatus.ACTIVE:
                raise DDBTransactionStatusError(
                    f"Transaction {txn_id} is DELETED")

            planned = plan(txn)
            if isinstance(planned, Transaction):
                return planned
            new_row, old_lines, new_lines = planned
            entries = self._balance_entries(ledger_id, old_lines, new_lines)
            items = [{"Put": self.put_entry(
                new_row, conditions=["#version = :fence"],
                values={":fence": txn.version})}]
            items.extend({"Update": update} for _, update in entries)

            try:
                self.transact(items, what=what)
            except ConditionFailed as exc:
                if 0 in exc.failed:
                    old = exc.failed[0]
                    if old is None:
                        raise DDBMissingError(
                            f"Transaction not found: {txn_id}") from exc
                    if version is not None:
                        raise DDBVersionConflictError(
                            f"Transaction {txn_id} changed since it was "
                            "read") from exc
                    continue
                self._raise_for_account_failure(
                    exc.failed, [a for a, _ in entries], 1)
                raise DDBInternalError(f"Error writing {what}") from exc

            return new_row

        # A caller's version either mismatched (raised above) or fenced the
        # first attempt, so only a caller without one gets here: every
        # attempt lost to other writes, which is contention.
        raise DDBTransactionConflictError(
            f"Transaction {txn_id} kept changing; try again")

    @retry_on_transaction_conflict()
    def edit_transaction(self, *, ledger_id, txn_id, creator, version=None,
                         txn_date=UNSET, lines=UNSET, payee=UNSET,
                         memo=UNSET, tags=UNSET, needs_review=UNSET,
                         cleared_accounts=None):
        """Edit an ACTIVE Transaction. Arguments left UNSET are unchanged;
        payee and memo may be set to None to clear them.

        The result is validated like a new Transaction, and each Account
        balance changes by the difference. Lines on CLOSED Accounts must keep
        their Account and amount: the multiset of (account, amount) pairs on
        CLOSED Accounts must be equal before and after, so no adding, moving
        onto or off, removing, or re-amounting. cleared may change on any
        line, including on a CLOSED Account. One new line may leave out its
        amount, as for create_transaction.

        needs_review is NOT recomputed from the new lines: only an explicit
        needs_review changes it. (An open question for Daniel; see the PR.)

        source and rule_id can't be edited.

        Appends {at, creator, version, transaction} to the history, where
        transaction is the whole Transaction after the edit.

        Args:
            creator (str): who or what is making this edit; recorded in the
                history entry. The Transaction's own creator never changes.
            version (int or None): fence on this version; see the class
                docstring
            cleared_accounts (list or None): as for create_transaction,
                applied to the new lines, so only with lines. To clear the
                lines a Transaction already has, use clear_transaction.

        Returns:
            Transaction: as written, without history

        Raises:
            DDBArgsError: if an argument is invalid or nothing changes
                ...as for create_transaction
            DDBTransactionStatusError: if it is DELETED
            DDBAccountStatusError: if a changed line touches an Account that
                is not OPEN
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
        """
        validate_creator(creator)
        changes = {}
        if txn_date is not UNSET:
            changes["txn_date"] = parse_date(
                txn_date, what="Transaction date").isoformat()
        if payee is not UNSET:
            validate_payee(payee)
            changes["payee"] = payee
        if memo is not UNSET:
            validate_memo(memo)
            changes["memo"] = memo
        if tags is not UNSET:
            tags = [] if tags is None else tags
            validate_tags(tags)
            changes["tags"] = list(tags)
        if needs_review is not UNSET:
            if not isinstance(needs_review, bool):
                raise DDBArgsError("needs_review must be a boolean")
            changes["needs_review"] = needs_review
        if lines is not UNSET:
            changes["lines"] = self._resolve_lines(ledger_id, lines)
        if cleared_accounts is not None:
            if lines is UNSET:
                raise DDBArgsError(
                    "cleared_accounts goes with lines; use clear_transaction "
                    "to clear a Transaction's lines")
            _mark_cleared(changes["lines"], self._resolve_account_refs(
                ledger_id, cleared_accounts, what="cleared_accounts"), True)
        if not changes:
            raise DDBArgsError("Nothing to change")

        def plan(txn):
            # Copies, since a stale read plans again from the same lines.
            new_lines = [msgspec.structs.replace(ln)
                         for ln in changes.get("lines", txn.lines)]
            accounts = self._load_accounts(
                ledger_id, [ln.account_id for ln in txn.lines + new_lines])
            self.fill_balancing_amount(new_lines, accounts)
            self.validate_lines(new_lines, accounts)
            _refuse_closed_changes(txn.lines, new_lines, accounts)

            planned = dict(changes)
            if "lines" in planned:
                planned["lines"] = new_lines
            return (self._edited_row(txn, planned, creator), txn.lines,
                    new_lines)

        return self._written_result(self._fenced_txn_write(
            ledger_id=ledger_id, txn_id=txn_id, version=version, plan=plan,
            what="transaction edit"))

    @retry_on_transaction_conflict()
    def clear_transaction(self, *, ledger_id, txn_id, creator, account=None,
                          cleared=True, version=None):
        """Mark an ACTIVE Transaction's lines on one Account cleared (the
        bank agrees with them), or uncleared with cleared=False; every line
        without an account.

        An edit of the cleared flags only, through the same fenced write as
        edit_transaction, with a history entry. No Account or amount changes,
        so no balance is touched, which is what lets it clear lines on CLOSED
        Accounts. If every line named is already as asked, nothing is
        written and the Transaction is returned as it is.

        Without a version, a Transaction changed meanwhile is re-read and
        cleared again, a few times, before DDBTransactionConflictError; with
        one, the write is fenced on it.

        Args:
            creator (str): who or what is clearing; recorded in the history
            account (str or None): an id or path; None for every line
            cleared (bool): True to clear, False to unclear

        Returns:
            Transaction: as written, without history

        Raises:
            DDBArgsError: if an argument is invalid, or the Transaction has no
                line on account
            DDBMissingError: if it or account does not exist
            DDBTransactionStatusError: if it is DELETED
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
        """
        validate_creator(creator)
        if not isinstance(cleared, bool):
            raise DDBArgsError("cleared must be a boolean")
        refs = (None if account is None
                else self._resolve_account_refs(ledger_id, [account],
                                                what="account"))

        def plan(txn):
            new_lines = [msgspec.structs.replace(ln) for ln in txn.lines]
            _mark_cleared(new_lines, refs, cleared)
            if new_lines == txn.lines:
                return txn
            return (self._edited_row(txn, {"lines": new_lines}, creator),
                    txn.lines, new_lines)

        return self._written_result(self._fenced_txn_write(
            ledger_id=ledger_id, txn_id=txn_id, version=version, plan=plan,
            what="transaction clear"))

    def _edited_row(self, txn, changes, creator):
        """The row an edit, clear or delete writes: txn with changes applied,
        the next version, and a history entry holding the whole result."""
        row = Transaction.from_item(txn.serialize(ts=self.ts), td=self.td)
        for attr, value in changes.items():
            setattr(row, attr, value)
        row.version = txn.version + 1
        row.updated_at = isotime()
        row.render_keys()
        row.history = encode_history([
            *decode_history(txn.history),
            HistoryEntry(at=row.updated_at, creator=creator,
                         version=row.version, transaction=row.snapshot())])
        return row

    @retry_on_transaction_conflict()
    def delete_transaction(self, *, ledger_id, txn_id, creator, version=None):
        """Delete a Transaction, leaving a tombstone.

        Reverses its lines out of the balances (ADDs the negatives) and sets
        Status DELETED in one transaction. Refused if any line is on a CLOSED
        Account (reopen it first), since that Account's balance would change.
        The tombstone drops out of the date listing and the review queue,
        can't be edited, and still appears in dumps. Its history gets an entry
        like an edit's, holding the whole tombstone (status DELETED).

        Args:
            creator (str): who or what is deleting it; recorded in the history

        Returns:
            Transaction: the tombstone, without history

        Raises:
            DDBTransactionStatusError: if it is already DELETED
            DDBAccountStatusError: if a line is on an Account that is not OPEN
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
        """
        validate_creator(creator)

        def plan(txn):
            accounts = self._load_accounts(
                ledger_id, [ln.account_id for ln in txn.lines])
            _refuse_unopen(txn.lines, accounts)

            return (self._edited_row(txn, {"status": TxnStatus.DELETED},
                                     creator), txn.lines, [])

        return self._written_result(self._fenced_txn_write(
            ledger_id=ledger_id, txn_id=txn_id, version=version, plan=plan,
            what="transaction delete"))


def _with_path(line, paths):
    """A history snapshot's line (a dict) with path after account_id."""
    out = {}
    for key, value in line.items():
        out[key] = value
        if key == "account_id":
            out["path"] = paths.get(value)
    return out


def _mark_cleared(lines, refs, cleared):
    """Set cleared on the lines on the Accounts refs names (account_id ->
    ref, from _resolve_account_refs), or on every line if refs is None.

    Raises:
        DDBArgsError: if an Account has no line
    """
    for account_id, ref in (refs or {}).items():
        if not any(line.account_id == account_id for line in lines):
            raise DDBArgsError(f"The transaction has no line on {ref}")
    for line in lines:
        if refs is None or line.account_id in refs:
            line.cleared = cleared


def _lines_by_account(lines):
    """account_id -> Counter of amounts."""
    out = {}
    for line in lines:
        out.setdefault(line.account_id, Counter())[line.amount] += 1
    return out


def _refuse_unopen(lines, accounts):
    for line in lines:
        account = accounts[line.account_id]
        if account.status != AccountStatus.OPEN:
            raise DDBAccountStatusError(
                f"Account {account.name} ({account.account_id}) is "
                f"{account.status}")


def _refuse_closed_changes(old_lines, new_lines, accounts):
    """An edit must leave the (account, amount) pairs on CLOSED Accounts
    exactly as they were. The write's conditions enforce this too (any
    changed Account must be OPEN); this gives the clearer error early."""
    old = _lines_by_account(old_lines)
    new = _lines_by_account(new_lines)
    for account_id in set(old) | set(new):
        account = accounts[account_id]
        if account.status == AccountStatus.OPEN:
            continue
        if old.get(account_id, Counter()) != new.get(account_id, Counter()):
            raise DDBAccountStatusError(
                f"Account {account.name} ({account_id}) is {account.status}: "
                "lines on it must keep their account and amount")
