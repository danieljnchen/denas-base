# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from ..const import (
    ACCOUNT_SK_PREFIX,
    MAX_ACCOUNT_DEPTH,
    ROOT_PARENT_ID,
    STALE_READ_RETRY_ATTEMPTS,
)
from ..errors import (
    ConditionFailed,
    DDBAccountMoveError,
    DDBAccountNotEmptyError,
    DDBAccountStatusError,
    DDBArgsError,
    DDBCorruptedError,
    DDBExistsError,
    DDBInternalError,
    DDBMissingError,
    DDBTopLevelAccountError,
    DDBTransactionConflictError,
    DDBVersionConflictError,
)
from ..types import Account, AccountNameMarker, AccountStatus
from ..util import (
    UNSET,
    account_name_key,
    gen_id,
    is_uuid7,
    retry_on_transaction_conflict,
    validate_account_name,
    validate_creator,
    validate_description,
    validate_ledger_id,
)

# Returned by a classify hook to ask the write loop to re-read and try again.
_RETRY = object()


class AccountMixin:
    """Account operations: the tree, names and paths, and Status.

    An Account is keyed by id. Its name under its parent is claimed by an
    AccountNameMarker, and every operation accepts either an id or a path
    (names from the top joined with ":"). A string that is a canonical UUIDv7
    is an id; anything else is a path. The two can't be confused: a
    one-segment path names a top-level Account, and those are always named
    Assets, Liabilities, Equity, Income or Expenses.

    Caller writes to an Account (update, move, close, reopen, delete) are fenced on the version DENAS read, so they never act on a
    stale view of its name, parent or Status: if the Account changed in
    between, DENAS re-reads it with ConsistentRead and tries again, or, if
    the caller named a version, raises DDBVersionConflictError. If every
    retry loses, the write raises DDBTransactionConflictError, which the
    caller may retry unchanged: it is contention, not a stale view of the
    caller's. Counter and balance changes don't move version, so they never
    cause that retry; rules that depend on them are explicit conditions
    instead. A rename, move or delete whose Account's name marker is missing
    or names another Account raises DDBCorruptedError at once, since no
    retry can fix that.

    Every update to a parent is conditional on the parent existing, so a
    write never upserts a stub of a row.
    """

    # ------------------------------------------------------------------
    # Keys and reads
    # ------------------------------------------------------------------

    def account_sk(self, account_id):
        return f"{ACCOUNT_SK_PREFIX}{account_id}"

    def marker_sk(self, parent_id, name):
        return AccountNameMarker.KEY_ATTRS["SK"].format(
            parent_id=parent_id or ROOT_PARENT_ID,
            name_key=account_name_key(name))

    def get_account_row(self, ledger_id, account_id, *, consistent=False):
        """The stored Account row, without path or total.

        Raises:
            DDBMissingError: if there is no such Account in this Ledger
        """
        try:
            return self.get_row(PK=self.ledger_pk(ledger_id),
                                SK=self.account_sk(account_id),
                                consistent=consistent)
        except DDBMissingError as exc:
            raise DDBMissingError(f"Account not found: {account_id}") from exc

    def resolve_account_id(self, ledger_id, account):
        """The id of the Account an id-or-path names.

        A path resolves one name marker at a time from ROOT, each read with
        ConsistentRead so a rename or move that has already succeeded is
        always seen. Name matching ignores case (util.account_name_key). A
        DELETED Account has no marker, so it never resolves by path.

        An id is returned as given; whatever uses it checks it exists.

        Raises:
            DDBArgsError: if account is not a string, or the path is malformed
            DDBMissingError: if a path does not resolve
        """
        if not isinstance(account, str) or not account:
            raise DDBArgsError("Account must be an id or a path")

        if is_uuid7(account):
            return account

        names = account.split(":")
        if any(not name for name in names):
            raise DDBArgsError(f"Invalid account path: {account!r}")

        pk = self.ledger_pk(ledger_id)
        parent_id = ROOT_PARENT_ID
        for name in names:
            try:
                marker = self.get_row(PK=pk,
                                      SK=self.marker_sk(parent_id, name),
                                      consistent=True)
            except DDBMissingError as exc:
                raise DDBMissingError(
                    f"Account not found: {account}") from exc
            parent_id = marker.account_id

        return parent_id

    def account_ancestors(self, ledger_id, account):
        """An Account's ancestors, parent first, up to its top-level Account,
        each read with ConsistentRead.

        Raises:
            DDBCorruptedError: if the chain loops or is impossibly deep
        """
        chain = []
        seen = {account.account_id}
        parent_id = account.parent_id
        while parent_id is not None:
            if parent_id in seen or len(chain) > 2 * MAX_ACCOUNT_DEPTH:
                raise DDBCorruptedError(
                    f"Account tree loops above {account.account_id}")
            seen.add(parent_id)
            try:
                parent = self.get_account_row(ledger_id, parent_id,
                                              consistent=True)
            except DDBMissingError as exc:
                raise DDBCorruptedError(
                    f"Account {account.account_id} has a missing ancestor "
                    f"{parent_id}") from exc
            chain.append(parent)
            parent_id = parent.parent_id
        return chain

    def _with_path(self, ledger_id, account, ancestors=None):
        """account, with path filled in from a consistent ancestor read."""
        if ancestors is None:
            ancestors = self.account_ancestors(ledger_id, account)
        account.path = ":".join(
            [a.name for a in reversed(ancestors)] + [account.name])
        return account

    def _reread_account(self, ledger_id, account_id):
        """The Account as just written, with its path.

        The write has already committed, so a path that can't be built is
        logged and left None rather than raised.
        """
        account = self.get_account_row(ledger_id, account_id, consistent=True)
        try:
            return self._with_path(ledger_id, account)
        except DDBCorruptedError:
            self.logger.exception("Can't build the path of a written account",
                                  ledger_id=ledger_id, account_id=account_id)
            return account

    def list_accounts(self, *, ledger_id, account=None, status=None,
                      include_deleted=False):
        """Every Account in a Ledger, or one subtree, each with its path and
        total.

        total is the Account's own balance plus all of its descendants',
        added up here from the Ledger's Account rows; nothing stored holds
        it. CLOSED Accounts count toward their parents' totals. Reads are
        eventually consistent, so a total can briefly miss a write that has
        just succeeded.

        The filters apply after totals are computed, so a total always
        includes every descendant, whatever the filters leave out.

        Sorted by path.

        Args:
            ledger_id (str): the Ledger
            account (str or None): an id or path; only that Account and its
                descendants are listed
            status (str or AccountStatus or None): only Accounts in this
                Status. DELETED Accounts are listed only with
                include_deleted, so status DELETED without it is refused
                rather than always listing nothing.
            include_deleted (bool): also list DELETED Accounts

        Returns:
            list[Account]

        Raises:
            DDBArgsError: if an argument is invalid
            DDBMissingError: if account does not exist
        """
        validate_ledger_id(ledger_id)
        if status is not None:
            try:
                status = AccountStatus(status)
            except ValueError as exc:
                raise DDBArgsError(f"Invalid status: {status!r}") from exc
            if status == AccountStatus.DELETED and not include_deleted:
                raise DDBArgsError(
                    "status DELETED needs include_deleted=True")
        account_id = (self.resolve_account_id(ledger_id, account)
                      if account is not None else None)

        rows = self._account_rows(ledger_id)
        if account_id is not None:
            self._add_missed_row(ledger_id, rows, account_id)
        _fill_paths_and_totals(rows)

        accounts = rows.values()
        if account_id is not None:
            subtree = _subtree_ids(rows, account_id)
            accounts = [a for a in accounts if a.account_id in subtree]
        accounts = [a for a in accounts
                    if (include_deleted or a.status != AccountStatus.DELETED)
                    and (status is None or a.status == status)]
        return sorted(accounts, key=lambda a: [n.casefold()
                                               for n in a.path.split(":")])

    def get_account(self, *, ledger_id, account):
        """One Account, by id or path, with its path and total.

        Raises:
            DDBArgsError: if an argument is invalid
            DDBMissingError: if the Account does not exist
        """
        validate_ledger_id(ledger_id)
        account_id = self.resolve_account_id(ledger_id, account)

        rows = self._account_rows(ledger_id)
        self._add_missed_row(ledger_id, rows, account_id)
        _fill_paths_and_totals(rows)
        return rows[account_id]

    def _add_missed_row(self, ledger_id, rows, account_id):
        """Add account_id to rows (id -> Account) if the eventually
        consistent query missed it (just created), read with ConsistentRead
        along with its ancestors, so its path can be built.

        Raises:
            DDBMissingError: if the Account does not exist
        """
        if account_id in rows:
            return
        row = self.get_account_row(ledger_id, account_id, consistent=True)
        rows[account_id] = row
        for ancestor in self.account_ancestors(ledger_id, row):
            rows.setdefault(ancestor.account_id, ancestor)

    def account_paths(self, ledger_id, account_ids=()):
        """The current path of every Account in a Ledger, by id.

        One read of the Ledger's Account rows, as list_accounts does. Any of
        account_ids it missed (just created) is read as get_account would.
        DELETED Accounts are left out, since they have no name of their own
        any more (their marker is gone), so a caller looking one up gets
        None; so does an id that isn't in the Ledger at all.

        Returns:
            dict: account_id -> path
        """
        rows = self._account_rows(ledger_id)
        for account_id in set(account_ids):
            try:
                self._add_missed_row(ledger_id, rows, account_id)
            except DDBMissingError:
                continue
        _fill_paths_and_totals(rows)
        return {a.account_id: a.path for a in rows.values()
                if a.status != AccountStatus.DELETED}

    def fill_line_paths(self, ledger_id, lines):
        """Set path on each TxnLine in lines from one account_paths read.

        Lines are only ever filled in on the value returned to a caller;
        nothing stored holds a path (see TxnLine). No read if there are no
        lines.

        Returns:
            list[TxnLine]: lines
        """
        if lines:
            paths = self.account_paths(
                ledger_id, [line.account_id for line in lines])
            for line in lines:
                line.path = paths.get(line.account_id)
        return lines

    def fill_written_line_paths(self, ledger_id, lines):
        """fill_line_paths for the result of a write that has committed.

        The write has already happened, so a failed read must not report it
        as failed: every path is left None and the failure is logged, as for
        _reread_account. Reads use fill_line_paths and let it raise, since
        nothing was written.

        Returns:
            list[TxnLine]: lines
        """
        try:
            return self.fill_line_paths(ledger_id, lines)
        except Exception:
            self.logger.warning("Can't fill in the paths of written lines",
                                ledger_id=ledger_id, exc_info=True)
            for line in lines:
                line.path = None
            return lines

    def _account_rows(self, ledger_id, *, consistent=False):
        items = self.query_all({
            "ConsistentRead": consistent,
            "KeyConditionExpression": "#pk = :pk AND begins_with(#sk, :sk)",
            "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
            "ExpressionAttributeValues": {
                ":pk": self.ts.serialize(self.ledger_pk(ledger_id)),
                ":sk": self.ts.serialize(ACCOUNT_SK_PREFIX),
            },
        })
        return {a.account_id: a for a in items}

    # ------------------------------------------------------------------
    # Entry builders
    # ------------------------------------------------------------------

    def _counter_entry(self, ledger_id, account_id, *, children=0,
                       open_children=0, require_open=False,
                       expect_parent_id=None):
        """Update entry adjusting a parent's child counters.

        A side effect, so it moves updated_at but not version.

        Args:
            require_open (bool): also require the row to be OPEN (a new or
                reopened child, or a move's new parent)
            expect_parent_id (str or None): also require the row's own
                parent_id to be this, so a concurrent move of it conflicts
        """
        add = {}
        if children:
            add["num_children"] = children
        if open_children:
            add["num_open_children"] = open_children

        conditions, values = [], {}
        if require_open:
            conditions.append("#status = :open")
            values[":open"] = AccountStatus.OPEN
        if expect_parent_id is not None:
            conditions.append("#parent_id = :expect_parent_id")
            values[":expect_parent_id"] = expect_parent_id

        return self.update_entry(PK=self.ledger_pk(ledger_id),
                                 SK=self.account_sk(account_id), add=add,
                                 conditions=conditions, values=values)

    def _fenced_account_entry(self, account, *, set_attrs, conditions=(),
                              values=None):
        """Update entry for a caller's change to an Account, fenced on the
        version that was read. A caller update, so it bumps version."""
        return self.update_entry(
            PK=account.PK, SK=account.SK, set_attrs=set_attrs,
            conditions=["#version = :fence", *conditions],
            values={":fence": account.version, **(values or {})},
            bump_version=True)

    def _marker_put(self, account, *, parent_id, name, creator):
        marker = AccountNameMarker(ledger_id=account.ledger_id,
                                   parent_id=parent_id or ROOT_PARENT_ID,
                                   name_key=account_name_key(name),
                                   account_id=account.account_id,
                                   creator=creator)
        return {"Put": self.put_entry(marker)}

    def _marker_delete(self, account):
        """Delete the Account's current marker, only if it is still this
        Account's."""
        return {"Delete": self.delete_entry(
            PK=account.PK, SK=self.marker_sk(account.parent_id, account.name),
            conditions=["#account_id = :marker_account_id"],
            values={":marker_account_id": account.account_id})}

    def _raise_if_marker_lost(self, acct, failed, index):
        """Raise DDBCorruptedError if the marker delete at index failed
        because the Account's marker is missing or names another Account.

        A marker changes only in the same transaction as its Account's
        version, so if the Account still has the version the write was
        planned from, re-reading and retrying can never bring the marker
        back: that is corruption, not contention. The failed delete returns
        the marker as it was (ALL_OLD, None if missing), and one consistent
        read of the Account rules out a write that changed it meanwhile but
        whose own failure DynamoDB didn't report. A marker that is present
        and names this Account returns, so the write retries.
        """
        if index not in failed:
            return
        marker = failed[index]
        if marker is not None and marker.account_id == acct.account_id:
            return
        current = self.get_account_row(acct.ledger_id, acct.account_id,
                                       consistent=True)
        if current.version != acct.version:
            return
        sk = self.marker_sk(acct.parent_id, acct.name)
        found = ("is missing" if marker is None
                 else f"names Account {marker.account_id}")
        raise DDBCorruptedError(
            f"Account {acct.account_id} ({acct.name!r}): its name marker "
            f"{sk} {found}; that is corruption, so retrying won't help")

    # ------------------------------------------------------------------
    # The fenced write loop
    # ------------------------------------------------------------------

    def _fenced_account_write(self, *, ledger_id, account, version, plan,
                              what):
        """Read an Account, plan a write from it, and apply it fenced on the
        version read; re-read and re-plan if the Account changed meanwhile.

        plan(acct) returns (items, classify), or an Account to return without
        writing (a no-op). items[0] must be the Account's own update from
        _fenced_account_entry. classify(acct, failed) is called when a
        condition failed for a reason other than the version fence; it
        raises the matching error, or returns _RETRY.

        With a caller version, the first read is already consistent and must
        match it; DENAS never plans from a view older than the caller's.
        """
        validate_ledger_id(ledger_id)
        account_id = self.resolve_account_id(ledger_id, account)

        for attempt in range(STALE_READ_RETRY_ATTEMPTS):
            acct = self.get_account_row(
                ledger_id, account_id,
                consistent=version is not None or attempt > 0)
            if version is not None and acct.version != version:
                raise DDBVersionConflictError(
                    f"Account {account_id} changed since it was read")

            planned = plan(acct)
            if isinstance(planned, Account):
                return planned
            items, classify = planned

            try:
                self.transact(items, what=what)
            except ConditionFailed as exc:
                old = exc.failed.get(0, acct)
                if 0 in exc.failed and old is None:
                    raise DDBMissingError(
                        f"Account not found: {account_id}") from exc
                if old.version != acct.version:
                    if version is not None:
                        raise DDBVersionConflictError(
                            f"Account {account_id} changed since it was "
                            "read") from exc
                    continue
                if classify(acct, exc.failed) is _RETRY:
                    continue
                self.logger.error(f"Unclassified condition failure: {what}",
                                  failed=sorted(exc.failed))
                raise DDBInternalError(f"Error writing {what}") from exc

            return self._reread_account(ledger_id, account_id)

        # A caller's version that didn't match raised above, so every
        # attempt lost to other writes: contention, which the caller may
        # retry unchanged.
        raise DDBTransactionConflictError(
            f"Account {account_id} kept changing; try again")

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    @retry_on_transaction_conflict()
    def create_account(self, *, ledger_id, parent, name, creator,
                       description=None):
        """Create an Account under a parent.

        One DynamoDB transaction: the Account, its name marker (conditional
        on not existing, which is what keeps sibling names unique), and the
        parent's num_children and num_open_children (conditional on the
        parent being OPEN). The new Account inherits the parent's type.

        Accounts may be at most MAX_ACCOUNT_DEPTH deep (top-level is 1).

        Args:
            ledger_id (str): the Ledger
            parent (str): the parent's id or path
            name (str): the new Account's name
            creator (str): who or what is creating it
            description (str or None): optional description

        Returns:
            Account: with its path

        Raises:
            DDBArgsError: if an argument is invalid or the tree is too deep
            DDBMissingError: if the parent does not exist
            DDBAccountStatusError: if the parent is not OPEN
            DDBExistsError: if a sibling already has the name (ignoring case)
        """
        validate_ledger_id(ledger_id)
        validate_account_name(name)
        validate_creator(creator)
        if description is not None:
            validate_description(description)

        parent_id = self.resolve_account_id(ledger_id, parent)
        parent_row = self.get_account_row(ledger_id, parent_id,
                                          consistent=True)
        ancestors = [parent_row, *self.account_ancestors(ledger_id,
                                                         parent_row)]
        if len(ancestors) + 1 > MAX_ACCOUNT_DEPTH:
            raise DDBArgsError(
                f"Accounts may be at most {MAX_ACCOUNT_DEPTH} levels deep")
        if parent_row.status != AccountStatus.OPEN:
            raise DDBAccountStatusError(
                f"Parent account is {parent_row.status}")

        account = Account(ledger_id=ledger_id, account_id=gen_id(),
                          parent_id=parent_id, name=name,
                          account_type=parent_row.account_type,
                          description=description, creator=creator)
        items = [
            {"Put": self.put_entry(account)},
            self._marker_put(account, parent_id=parent_id, name=name,
                             creator=creator),
            {"Update": self._counter_entry(ledger_id, parent_id, children=1,
                                           open_children=1,
                                           require_open=True)},
        ]

        try:
            self.transact(items, what="account")
        except ConditionFailed as exc:
            if 1 in exc.failed:
                raise DDBExistsError(
                    f"An account named {name!r} already exists there") from exc
            if 2 in exc.failed:
                old = exc.failed[2]
                if old is None:
                    raise DDBMissingError(
                        f"Account not found: {parent_id}") from exc
                raise DDBAccountStatusError(
                    f"Parent account is {old.status}") from exc
            raise DDBInternalError("Account id collision") from exc

        return self._with_path(ledger_id, account, ancestors)

    @retry_on_transaction_conflict()
    def update_account(self, *, ledger_id, account, creator, name=UNSET,
                       description=UNSET, version=None):
        """Rename an Account, set or clear its description, or both.

        Arguments left UNSET are unchanged; description may be None to clear
        it. Both changes are one DynamoDB transaction, so a refused rename
        leaves the description as it was too.

        A rename writes the new name marker (conditional on not existing) and
        deletes the old one in the same transaction. A change of case only
        keeps the same marker, since names compare ignoring case. Renaming to
        the current name is a no-op, so an update with only that name writes
        nothing.

        A description may be set on OPEN and CLOSED Accounts, including
        top-level ones; a top-level Account can't be renamed.

        Args:
            creator (str): who or what is making the update; recorded on a
                new name marker. Required even without a rename, as for
                edit_transaction, so a caller never has to know whether its
                update renames.
            name (str or UNSET): the new name
            description (str or None or UNSET): the new description, or None
                to clear it

        Returns:
            Account: with its path

        Raises:
            DDBArgsError: if neither name nor description is given, or an
                argument is invalid
            DDBTopLevelAccountError: if a name is given for a top-level
                Account
            DDBAccountStatusError: if the Account is DELETED
            DDBExistsError: if a sibling already has the name
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
            DDBCorruptedError: if its name marker is missing or names
                another Account; retrying can't help
        """
        validate_creator(creator)
        if name is UNSET and description is UNSET:
            raise DDBArgsError("Account update needs a name or a description")
        if name is not UNSET:
            validate_account_name(name)
        if description is not UNSET and description is not None:
            validate_description(description)

        def plan(acct):
            if name is not UNSET:
                _refuse_top_level(acct, "renamed")
            _refuse_deleted(acct)

            set_attrs = {}
            if description is not UNSET:
                set_attrs["description"] = description
            renaming = name is not UNSET and name != acct.name
            if renaming:
                set_attrs["name"] = name
            if not set_attrs:
                return self._with_path(ledger_id, acct)

            items = [{"Update": self._fenced_account_entry(
                acct, set_attrs=set_attrs)}]
            if renaming and account_name_key(name) != account_name_key(
                    acct.name):
                items.append(self._marker_put(acct, parent_id=acct.parent_id,
                                              name=name, creator=creator))
                items.append(self._marker_delete(acct))

            def classify(acct, failed):
                self._raise_if_marker_lost(acct, failed, 2)
                if 1 in failed:
                    raise DDBExistsError(
                        f"An account named {name!r} already exists there")
                return _RETRY

            return items, classify

        return self._fenced_account_write(ledger_id=ledger_id,
                                          account=account, version=version,
                                          plan=plan, what="account update")

    @retry_on_transaction_conflict()
    def move_account(self, *, ledger_id, account, new_parent, creator,
                     version=None):
        """Move an Account (and its subtree) under a new parent.

        Rules: same top-level type only; the new parent must be OPEN; not
        under itself or one of its descendants; the result, including its
        deepest descendant, at most MAX_ACCOUNT_DEPTH deep.

        DENAS reads the new parent's ancestor chain with ConsistentRead and
        refuses the move if the Account is in it. That read alone can't stop
        two crossing moves (A under B while B goes under A) from forming a
        loop, so the write also condition-checks that each ancestor's
        parent_id is still what was read: of two crossing moves, the second
        to commit fails and re-reads. The subtree's height comes from a
        consistent read of the Ledger's Accounts.

        One DynamoDB transaction: the Account (fenced on its version), the
        new marker and the old one's delete, both parents' counters, and the
        ancestor checks.

        Moving to the current parent is a no-op.

        Args:
            creator (str): recorded on the new name marker

        Raises:
            DDBTopLevelAccountError: for a top-level Account
            DDBAccountStatusError: if the Account is DELETED or the new parent
                is not OPEN
            DDBAccountMoveError: across types, into its own subtree, or too
                deep
            DDBExistsError: if the new parent already has a child of that name
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
            DDBCorruptedError: if its name marker is missing or names
                another Account; retrying can't help
        """
        validate_ledger_id(ledger_id)
        validate_creator(creator)
        new_parent_id = self.resolve_account_id(ledger_id, new_parent)

        def plan(acct):
            _refuse_top_level(acct, "moved")
            _refuse_deleted(acct)
            if new_parent_id == acct.parent_id:
                return self._with_path(ledger_id, acct)

            new_parent_row = self.get_account_row(ledger_id, new_parent_id,
                                                  consistent=True)
            chain = [new_parent_row,
                     *self.account_ancestors(ledger_id, new_parent_row)]
            if acct.account_id in {a.account_id for a in chain}:
                raise DDBAccountMoveError(
                    "An account can't move under itself or a descendant")
            if new_parent_row.account_type != acct.account_type:
                raise DDBAccountMoveError(
                    "An account can only move within its top-level account")
            # A create or move racing this one below it isn't seen here, so
            # racing writes can together go past the limit; account_ancestors
            # allows for twice it.
            height = _subtree_height(
                self._account_rows(ledger_id, consistent=True),
                acct.account_id)
            if len(chain) + 1 + height > MAX_ACCOUNT_DEPTH:
                raise DDBAccountMoveError(
                    f"Accounts may be at most {MAX_ACCOUNT_DEPTH} levels deep")
            if new_parent_row.status != AccountStatus.OPEN:
                raise DDBAccountStatusError(
                    f"New parent account is {new_parent_row.status}")

            is_open = acct.status == AccountStatus.OPEN
            old_parent_id = acct.parent_id

            # The old parent may itself be one of the new parent's ancestors
            # (a move down its own subtree). DynamoDB refuses two entries on
            # one item, so its ancestor check rides on its counter update.
            old_parent_in_chain = next(
                (a for a in chain[1:] if a.account_id == old_parent_id), None)

            items = [
                {"Update": self._fenced_account_entry(
                    acct, set_attrs={"parent_id": new_parent_id})},
                self._marker_put(acct, parent_id=new_parent_id,
                                 name=acct.name, creator=creator),
                self._marker_delete(acct),
                {"Update": self._counter_entry(
                    ledger_id, old_parent_id, children=-1,
                    open_children=-1 if is_open else 0,
                    expect_parent_id=(old_parent_in_chain.parent_id
                                      if old_parent_in_chain
                                      and old_parent_in_chain.parent_id
                                      else None))},
                {"Update": self._counter_entry(
                    ledger_id, new_parent_id, children=1,
                    open_children=1 if is_open else 0, require_open=True,
                    expect_parent_id=new_parent_row.parent_id)},
            ]
            # Top-level Accounts never move, so they need no check.
            for ancestor in chain[1:]:
                if ancestor.is_top_level or ancestor is old_parent_in_chain:
                    continue
                items.append({"ConditionCheck": self.condition_check_entry(
                    PK=ancestor.PK, SK=ancestor.SK,
                    conditions=["#parent_id = :ancestor_parent_id"],
                    values={":ancestor_parent_id": ancestor.parent_id})})

            def classify(acct, failed):
                self._raise_if_marker_lost(acct, failed, 2)
                if 1 in failed:
                    raise DDBExistsError(
                        f"An account named {acct.name!r} already exists "
                        "there")
                new_parent_old = failed.get(4)
                if 4 in failed and new_parent_old is None:
                    raise DDBMissingError(
                        f"Account not found: {new_parent_id}")
                if (new_parent_old is not None
                        and new_parent_old.status != AccountStatus.OPEN):
                    raise DDBAccountStatusError(
                        f"New parent account is {new_parent_old.status}")
                # An ancestor moved meanwhile: re-read the chain.
                return _RETRY

            return items, classify

        return self._fenced_account_write(ledger_id=ledger_id,
                                          account=account, version=version,
                                          plan=plan, what="account move")

    @retry_on_transaction_conflict()
    def close_account(self, *, ledger_id, account, version=None):
        """Close an Account: no new amounts may be recorded on it.

        Conditions: it is OPEN, none of its children is OPEN, and, for ASSET
        and LIABILITY, its balance is zero. INCOME, EQUITY and EXPENSE
        Accounts may close with any balance, since theirs are lifetime
        totals. Decrements the parent's num_open_children in the same
        transaction.

        Raises:
            DDBTopLevelAccountError: for a top-level Account
            DDBAccountStatusError: if it is not OPEN
            DDBAccountNotEmptyError: if a child is OPEN, or an ASSET or
                LIABILITY balance is not zero
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
        """
        def plan(acct):
            _refuse_top_level(acct, "closed")
            if acct.status != AccountStatus.OPEN:
                raise DDBAccountStatusError(f"Account is {acct.status}")

            conditions = ["#status = :open", "#num_open_children = :zero"]
            if acct.account_type.must_be_zero_to_close:
                conditions.append("#balance = :zero")

            items = [
                {"Update": self._fenced_account_entry(
                    acct, set_attrs={"status": AccountStatus.CLOSED},
                    conditions=conditions,
                    values={":open": AccountStatus.OPEN, ":zero": 0})},
                {"Update": self._counter_entry(ledger_id, acct.parent_id,
                                               open_children=-1)},
            ]

            def classify(acct, failed):
                old = failed.get(0)
                if old is None:
                    return _RETRY
                if old.status != AccountStatus.OPEN:
                    raise DDBAccountStatusError(f"Account is {old.status}")
                if old.num_open_children:
                    raise DDBAccountNotEmptyError(
                        f"Account has {old.num_open_children} open children")
                if old.balance:
                    raise DDBAccountNotEmptyError(
                        f"{old.account_type} account has a balance of "
                        f"{old.balance}; record the missing transaction "
                        "first")
                return _RETRY

            return items, classify

        return self._fenced_account_write(ledger_id=ledger_id,
                                          account=account, version=version,
                                          plan=plan, what="account close")

    @retry_on_transaction_conflict()
    def reopen_account(self, *, ledger_id, account, version=None):
        """Reopen a CLOSED Account, whatever its type or balance.

        The parent must be OPEN (a condition on its num_open_children
        increment).

        Raises:
            DDBAccountStatusError: if the Account is not CLOSED, or its
                parent is not OPEN
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
        """
        def plan(acct):
            if acct.status != AccountStatus.CLOSED:
                raise DDBAccountStatusError(f"Account is {acct.status}")

            items = [
                {"Update": self._fenced_account_entry(
                    acct, set_attrs={"status": AccountStatus.OPEN})},
                {"Update": self._counter_entry(ledger_id, acct.parent_id,
                                               open_children=1,
                                               require_open=True)},
            ]

            def classify(acct, failed):
                if 1 in failed and failed[1] is not None:
                    raise DDBAccountStatusError(
                        f"Parent account is {failed[1].status}")
                return _RETRY

            return items, classify

        return self._fenced_account_write(ledger_id=ledger_id,
                                          account=account, version=version,
                                          plan=plan, what="account reopen")

    @retry_on_transaction_conflict()
    def delete_account(self, *, ledger_id, account, version=None):
        """Delete an Account, leaving a tombstone.

        Refused while it has any lines (num_lines) or any children that
        aren't DELETED (num_children); close it instead. Sets Status DELETED,
        deletes its name marker so the name is free, and decrements the
        parent's num_children (and num_open_children if it was OPEN), in one
        transaction. A DELETED Account can't be reopened, renamed, moved or
        used on a line, and doesn't resolve by path. DELETED is final.

        Raises:
            DDBTopLevelAccountError: for a top-level Account
            DDBAccountStatusError: if it is already DELETED
            DDBAccountNotEmptyError: if it has lines or children
            DDBVersionConflictError: if version is set and did not match
            DDBTransactionConflictError: if it kept changing, or contention
                outlasted the retries; safe to retry unchanged
            DDBCorruptedError: if its name marker is missing or names
                another Account; retrying can't help
        """
        def plan(acct):
            _refuse_top_level(acct, "deleted")
            _refuse_deleted(acct)
            was_open = acct.status == AccountStatus.OPEN

            items = [
                {"Update": self._fenced_account_entry(
                    acct, set_attrs={"status": AccountStatus.DELETED},
                    conditions=["#num_lines = :zero",
                                "#num_children = :zero"],
                    values={":zero": 0})},
                self._marker_delete(acct),
                {"Update": self._counter_entry(
                    ledger_id, acct.parent_id, children=-1,
                    open_children=-1 if was_open else 0)},
            ]

            def classify(acct, failed):
                self._raise_if_marker_lost(acct, failed, 1)
                old = failed.get(0)
                if old is not None and old.num_lines:
                    raise DDBAccountNotEmptyError(
                        f"Account has {old.num_lines} lines; close it "
                        "instead")
                if old is not None and old.num_children:
                    raise DDBAccountNotEmptyError(
                        f"Account has {old.num_children} children")
                return _RETRY

            return items, classify

        return self._fenced_account_write(ledger_id=ledger_id,
                                          account=account, version=version,
                                          plan=plan, what="account delete")


def _refuse_top_level(account, verb):
    if account.is_top_level:
        raise DDBTopLevelAccountError(
            f"A top-level account can't be {verb}")


def _refuse_deleted(account):
    if account.status == AccountStatus.DELETED:
        raise DDBAccountStatusError("Account is DELETED")


def _subtree_height(rows, account_id):
    """Levels below account_id among rows (id -> Account), not counting
    DELETED Accounts; 0 for a leaf."""
    children = {}
    for account in rows.values():
        if account.status != AccountStatus.DELETED:
            children.setdefault(account.parent_id, []).append(
                account.account_id)

    height, level, seen = 0, [account_id], {account_id}
    while True:
        level = [child for parent in level
                 for child in children.get(parent, []) if child not in seen]
        if not level:
            return height
        seen.update(level)
        height += 1


def _subtree_ids(rows, account_id):
    """account_id and the ids of all of its descendants among rows
    (id -> Account), DELETED ones included."""
    children = {}
    for account in rows.values():
        children.setdefault(account.parent_id, []).append(account.account_id)

    found, level = {account_id}, [account_id]
    while level:
        level = [child for parent in level
                 for child in children.get(parent, []) if child not in found]
        found.update(level)
    return found


def _fill_paths_and_totals(rows):
    """Set path and total on every Account in rows (id -> Account).

    total is own balance plus every descendant's. Rows whose ancestors are
    missing from rows (a racing read) get the path they can, rooted at the
    highest ancestor present.
    """
    children = {}
    for account in rows.values():
        children.setdefault(account.parent_id, []).append(account)

    def fill(account, prefix, depth):
        if depth > 4 * MAX_ACCOUNT_DEPTH:
            raise DDBCorruptedError("Account tree loops")
        account.path = f"{prefix}:{account.name}" if prefix else account.name
        total = account.balance
        for child in children.get(account.account_id, []):
            total += fill(child, account.path, depth + 1)
        account.total = total
        return total

    for account in rows.values():
        if account.parent_id is None or account.parent_id not in rows:
            fill(account, None, 0)
