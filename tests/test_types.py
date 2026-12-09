# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Row types: keys, sparse index membership and serialization."""

import gzip
import json

import msgspec
import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

import denas_base.types as types_module
from denas_base.types import (
    CLASS_MAP,
    TOP_LEVEL_ACCOUNTS,
    Account,
    AccountNameMarker,
    AccountStatus,
    AccountType,
    HistoryEntry,
    LedgerInfo,
    RecurringRule,
    RuleStatus,
    RuleTemplate,
    Transaction,
    TxnLine,
    TxnSource,
    TxnStatus,
    decode_history,
    encode_history,
)
from denas_base.util import gen_id


@pytest.fixture
def ts():
    return TypeSerializer()


@pytest.fixture
def td():
    return TypeDeserializer()


def make_txn(**kwargs):
    fields = {"ledger_id": "home", "txn_id": gen_id(),
              "txn_date": "2026-03-01", "creator": "tester",
              "lines": [TxnLine(account_id="a", amount=5),
                        TxnLine(account_id="b", amount=5)]}
    fields.update(kwargs)
    return Transaction(**fields)


def make_rule(**kwargs):
    fields = {"ledger_id": "home", "rule_id": gen_id(), "name": "rent",
              "rrule": "FREQ=MONTHLY", "start_date": "2026-01-01",
              "next_date": "2026-01-01", "creator": "tester",
              "template": RuleTemplate(lines=[])}
    fields.update(kwargs)
    return RecurringRule(**fields)


class TestExports:
    def test_all_matches_class_map(self):
        for name in CLASS_MAP:
            assert name in types_module.__all__

    def test_class_map_keys_are_class_names(self):
        for name, cls in CLASS_MAP.items():
            assert cls.__name__ == name


class TestEnums:
    def test_equation_signs(self):
        assert AccountType.ASSET.equation_sign == 1
        assert AccountType.EXPENSE.equation_sign == 1
        assert AccountType.LIABILITY.equation_sign == -1
        assert AccountType.EQUITY.equation_sign == -1
        assert AccountType.INCOME.equation_sign == -1

    def test_only_asset_and_liability_must_be_zero_to_close(self):
        assert {t for t in AccountType if t.must_be_zero_to_close} == {
            AccountType.ASSET, AccountType.LIABILITY}

    def test_top_level_accounts(self):
        assert list(TOP_LEVEL_ACCOUNTS.values()) == [
            "Assets", "Liabilities", "Equity", "Income", "Expenses"]
        assert set(TOP_LEVEL_ACCOUNTS) == set(AccountType)

    def test_rule_statuses_have_no_pause_or_delete(self):
        assert set(RuleStatus) == {"ACTIVE", "FAILED", "ENDED"}

    def test_account_statuses(self):
        assert set(AccountStatus) == {"OPEN", "CLOSED", "DELETED"}

    def test_txn_sources_and_statuses(self):
        assert set(TxnSource) == {"MANUAL", "RECURRING", "PLAID"}
        assert set(TxnStatus) == {"ACTIVE", "DELETED"}


class TestKeys:
    def test_ledger(self):
        ledger = LedgerInfo(ledger_id="home", name="n", description="d",
                            currency="USD", decimals=2, creator="c")
        assert (ledger.PK, ledger.SK, ledger.GSI1PK, ledger.GSI1SK) == (
            "LEDGER#home", "100#INFO", "LEDGERS", "LEDGER#home")

    def test_account(self):
        account_id = gen_id()
        account = Account(ledger_id="home", account_id=account_id,
                          parent_id=None, name="Assets",
                          account_type=AccountType.ASSET, creator="c")
        assert (account.PK, account.SK) == ("LEDGER#home",
                                            f"200#ACCOUNT#{account_id}")

    def test_name_marker(self):
        marker = AccountNameMarker(ledger_id="home", parent_id="ROOT",
                                   name_key="assets", account_id="x",
                                   creator="c")
        assert marker.SK == "300#ACCOUNTNAME#ROOT#assets"

    def test_active_rule_is_indexed_by_next_date(self):
        rule = make_rule()
        assert rule.SK == f"400#RULE#{rule.rule_id}"
        assert rule.GSI1PK == "RULESDUE"
        assert rule.GSI1SK == (f"NEXTDATE#2026-01-01#LEDGER#home#RULE#"
                               f"{rule.rule_id}")

    @pytest.mark.parametrize("status", [RuleStatus.FAILED, RuleStatus.ENDED])
    def test_inactive_rule_is_not_indexed(self, status):
        rule = make_rule(status=status)
        assert rule.GSI1PK is None and rule.GSI1SK is None

    def test_active_txn_is_listed_by_date(self):
        txn = make_txn()
        assert txn.SK == f"500#TXN#{txn.txn_id}"
        assert txn.GSI1PK == "LEDGERTXNDATE#home"
        assert txn.GSI1SK == f"TXNDATE#2026-03-01#TXN#{txn.txn_id}"
        assert txn.GSI2PK is None

    def test_needs_review_txn_is_in_the_review_queue(self):
        txn = make_txn(needs_review=True)
        assert txn.GSI2PK == "LEDGERREVIEW#home"
        assert txn.GSI2SK == f"TXNDATE#2026-03-01#TXN#{txn.txn_id}"

    def test_deleted_txn_is_in_no_index(self):
        txn = make_txn(needs_review=True, status=TxnStatus.DELETED)
        assert (txn.GSI1PK, txn.GSI1SK, txn.GSI2PK, txn.GSI2SK) == (
            None, None, None, None)

    def test_render_keys_follows_field_changes(self):
        txn = make_txn(needs_review=True)
        txn.txn_date = "2026-04-01"
        txn.needs_review = False
        txn.render_keys()
        assert txn.GSI1SK.startswith("TXNDATE#2026-04-01#")
        assert txn.GSI2PK is None

    def test_dates_in_keys_sort_as_strings(self):
        early = make_txn(txn_date="2025-12-31")
        late = make_txn(txn_date="2026-01-01")
        assert early.GSI1SK < late.GSI1SK


class TestCommonFields:
    def test_defaults(self):
        txn = make_txn()
        assert txn.version == 1
        assert txn.created_at and txn.updated_at == txn.created_at
        assert txn.created_at.endswith("Z")

    def test_creator_is_required(self):
        with pytest.raises(TypeError):
            LedgerInfo(ledger_id="home", name="n", description="d",
                       currency="USD", decimals=2)

    def test_kw_only(self):
        with pytest.raises(TypeError):
            TxnLine("a", 5)


class TestSerialization:
    def test_tags_the_class_name(self, ts):
        assert make_txn().serialize(ts=ts)["type"] == {"S": "Transaction"}

    def test_sparse_keys_are_omitted(self, ts):
        item = make_txn().serialize(ts=ts)
        assert "GSI2PK" not in item and "GSI2SK" not in item
        assert "GSI1PK" in item

    def test_round_trip(self, ts, td):
        txn = make_txn(payee="Costco", tags=["food"], needs_review=True)
        assert Transaction.from_item(txn.serialize(ts=ts), td=td) == txn

    def test_round_trip_restores_ints_and_enums(self, ts, td):
        rule = make_rule(template=RuleTemplate(
            lines=[TxnLine(account_id="a", amount=-12345)]))
        back = RecurringRule.from_item(rule.serialize(ts=ts), td=td)
        assert back.template.lines[0].amount == -12345
        assert type(back.template.lines[0].amount) is int
        assert back.status is RuleStatus.ACTIVE

    def test_amounts_serialize_as_numbers(self, ts):
        item = make_txn().serialize(ts=ts)
        assert item["lines"]["L"][0]["M"]["amount"] == {"N": "5"}

    def test_account_type_is_stored_as_account_type(self, ts):
        account = Account(ledger_id="home", account_id=gen_id(),
                          parent_id=None, name="Assets",
                          account_type=AccountType.ASSET, creator="c")
        item = account.serialize(ts=ts)
        assert item["type"] == {"S": "Account"}
        assert item["account_type"] == {"S": "ASSET"}

    def test_transient_attrs_are_not_stored(self, ts):
        account = Account(ledger_id="home", account_id=gen_id(),
                          parent_id=None, name="Assets",
                          account_type=AccountType.ASSET, creator="c",
                          path="Assets", total=10)
        item = account.serialize(ts=ts)
        assert "path" not in item and "total" not in item
        assert account.public_dict()["path"] == "Assets"

    def test_line_paths_are_not_stored(self, ts):
        txn = make_txn()
        txn.lines[0].path = "Assets"
        txn.lines[1].path = None
        item = txn.serialize(ts=ts)
        for line in item["lines"]["L"]:
            assert set(line["M"]) == {"account_id", "amount", "cleared"}
        assert [line["path"] for line in txn.public_dict()["lines"]] == [
            "Assets", None]

    def test_unfilled_line_path_is_left_out(self, ts):
        txn = make_txn()
        assert "path" not in txn.public_dict()["lines"][0]
        assert "path" not in msgspec.json.decode(
            msgspec.json.encode(txn.lines[0]))

    def test_rule_template_paths_are_not_stored(self, ts, td):
        rule = make_rule(template=RuleTemplate(
            lines=[TxnLine(account_id="a", amount=5, path="Assets")]))
        item = rule.serialize(ts=ts)
        line = item["template"]["M"]["lines"]["L"][0]["M"]
        assert set(line) == {"account_id", "amount", "cleared"}
        back = RecurringRule.from_item(item, td=td)
        assert back.template.lines[0].path is msgspec.UNSET

    def test_public_dict_has_no_keys(self):
        public = make_txn(needs_review=True).public_dict()
        for key in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK"):
            assert key not in public

    def test_history_is_stored_binary_and_gzipped(self, ts, td):
        txn = make_txn()
        txn.history = encode_history([HistoryEntry(
            at="t", creator="c", version=1, transaction=txn.snapshot())])
        item = txn.serialize(ts=ts)
        assert set(item["history"]) == {"B"}
        decoded = json.loads(gzip.decompress(item["history"]["B"]))
        assert decoded[0]["version"] == 1
        back = Transaction.from_item(item, td=td)
        assert back.history_entries()[0].transaction["txn_id"] == txn.txn_id

    def test_history_is_base64_in_public_dict(self):
        txn = make_txn()
        txn.history = encode_history([])
        assert isinstance(txn.public_dict()["history"], str)


class TestHistory:
    def test_round_trip(self):
        entries = [HistoryEntry(at="a", creator="c", version=1,
                                transaction={"x": 1}),
                   HistoryEntry(at="b", creator="d", version=2,
                                transaction={"status": "DELETED"})]
        assert decode_history(encode_history(entries)) == entries

    def test_every_entry_has_a_transaction(self):
        with pytest.raises(TypeError):
            HistoryEntry(at="b", creator="d", version=2)
        with pytest.raises(msgspec.ValidationError):
            msgspec.json.decode(b'[{"at":"b","creator":"d","version":2}]',
                                type=list[HistoryEntry])

    def test_no_deleted_flag(self):
        entry = HistoryEntry(at="b", creator="d", version=2,
                             transaction={"status": "DELETED"})
        assert set(msgspec.json.decode(msgspec.json.encode(entry))) == {
            "at", "creator", "version", "transaction"}

    def test_snapshot_has_no_history_or_keys(self):
        txn = make_txn()
        txn.history = encode_history([])
        snap = txn.snapshot()
        assert "history" not in snap and "PK" not in snap
        assert snap["lines"][0] == {"account_id": "a", "amount": 5,
                                    "cleared": False}

    def test_snapshot_has_no_line_paths(self):
        txn = make_txn()
        txn.lines[0].path = "Assets"
        assert "path" not in txn.snapshot()["lines"][0]
