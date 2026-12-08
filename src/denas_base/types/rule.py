# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

from types import MappingProxyType
from typing import ClassVar

import msgspec

from ..const import RULE_SK_PREFIX
from .base import BaseObject
from .enums import RuleStatus
from .transaction import TxnLine, drop_line_paths


class RuleTemplate(msgspec.Struct, kw_only=True):
    """The Transaction a Recurring Rule creates on each occurrence.

    Validated when the Rule is created by the same rules as a new
    Transaction. Immutable, like the schedule. Its lines' paths are transient,
    as on a Transaction's (see TxnLine).
    """

    lines: list[TxnLine]
    payee: str | None = None
    memo: str | None = None
    tags: list[str] = msgspec.field(default_factory=list)


class RecurringRule(BaseObject):
    """A Recurring Rule: the same Transaction on a schedule.

    The schedule is an RFC 5545 RRULE (without DTSTART, COUNT or UNTIL), a
    start_date, and at most one of end_date (inclusive) or count. Schedule
    and template never change: to change either, end the Rule and create a
    new one starting at the old next_date. name is the only editable field.

    next_date is the oldest occurrence not yet created; present while ACTIVE
    or FAILED. last_error is present only while FAILED.

    Indexed into GSI1 under the constant RULESDUE partition, sorted by
    next_date, only while ACTIVE, so the daily job finds every due Rule in
    every Ledger with one query. FAILED and ENDED Rules are not indexed.

    next_date and status changes made by DENAS (advancing, ENDED when the
    schedule runs out, FAILED) are side effects and don't bump version;
    rename, retry and end by a caller do.
    """
    KEY_ATTRS: ClassVar[MappingProxyType] = MappingProxyType({
        "PK": "LEDGER#{ledger_id}",
        "SK": RULE_SK_PREFIX + "{rule_id}",
        "GSI1PK": "RULESDUE",
        "GSI1SK": "NEXTDATE#{next_date}#LEDGER#{ledger_id}#RULE#{rule_id}",
    })

    PK: str | None = None
    SK: str | None = None
    GSI1PK: str | None = None
    GSI1SK: str | None = None
    type_version: str = "0.0.1"

    ledger_id: str
    rule_id: str
    name: str
    rrule: str
    start_date: str
    template: RuleTemplate
    end_date: str | None = None
    count: int | None = None
    status: RuleStatus = RuleStatus.ACTIVE
    next_date: str | None = None
    last_error: str | None = None

    def storage_builtins(self):
        builtins = super().storage_builtins()
        template = builtins["template"]
        template["lines"] = drop_line_paths(template["lines"])
        return builtins

    def index_membership(self):
        if self.status == RuleStatus.ACTIVE and self.next_date is not None:
            return {"GSI1"}
        return set()
