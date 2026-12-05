# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

"""Validators and helpers."""

import datetime as dt
from decimal import Decimal

import pytest

from denas_base.const import MAX_ABS_AMOUNT, MAX_TAGS
from denas_base.errors import DDBArgsError, DDBTransactionConflictError
from denas_base.util import (
    account_name_key,
    decode_pagination_cursor,
    encode_pagination_cursor,
    gen_id,
    is_uuid7,
    parse_date,
    retry_on_transaction_conflict,
    validate_account_name,
    validate_amount,
    validate_creator,
    validate_currency,
    validate_decimals,
    validate_description,
    validate_ledger_id,
    validate_memo,
    validate_name,
    validate_payee,
    validate_tags,
)


class TestLedgerId:
    @pytest.mark.parametrize("value", ["a", "home", "my-ledger_2", "x" * 64])
    def test_valid(self, value):
        validate_ledger_id(value)

    @pytest.mark.parametrize("value", ["", "x" * 65, "a#b", "a:b", "a b",
                                       "home\n", None, 5])
    def test_invalid(self, value):
        with pytest.raises(DDBArgsError):
            validate_ledger_id(value)


class TestCreator:
    def test_valid(self):
        validate_creator("daniel-asst")
        validate_creator("x" * 256)
        validate_creator("has # and : in it")

    @pytest.mark.parametrize("value", ["", "x" * 257, None, 1])
    def test_invalid(self, value):
        with pytest.raises(DDBArgsError):
            validate_creator(value)


class TestNames:
    def test_name_bounds(self):
        validate_name("x" * 128)
        for bad in ("", "x" * 129, "a\nb", None):
            with pytest.raises(DDBArgsError):
                validate_name(bad)

    @pytest.mark.parametrize("name", ["Costco", "Opening Balances",
                                      "x" * 128, "Café"])
    def test_valid_account_names(self, name):
        validate_account_name(name)

    @pytest.mark.parametrize("name", ["", "x" * 129, "a:b", "a#b", " a",
                                      "a ", "a\tb", None])
    def test_invalid_account_names(self, name):
        with pytest.raises(DDBArgsError):
            validate_account_name(name)

    def test_name_key_ignores_case(self):
        assert account_name_key("Costco") == account_name_key("COSTCO")

    def test_name_key_uses_casefold(self):
        # casefold, not lower: "ß" folds to "ss".
        assert account_name_key("Straße") == account_name_key("STRASSE")

    def test_name_key_normalizes_composition(self):
        assert account_name_key("Café") == account_name_key("Café")

    def test_description(self):
        validate_description("")
        validate_description("line one\nline two")
        with pytest.raises(DDBArgsError):
            validate_description("x" * 4097)


class TestCurrency:
    def test_valid(self):
        validate_currency("USD")
        validate_decimals(0)
        validate_decimals(18)

    @pytest.mark.parametrize("value", ["", "U SD", "x" * 17, None])
    def test_invalid_currency(self, value):
        with pytest.raises(DDBArgsError):
            validate_currency(value)

    @pytest.mark.parametrize("value", [-1, 19, 2.0, True, "2"])
    def test_invalid_decimals(self, value):
        with pytest.raises(DDBArgsError):
            validate_decimals(value)


class TestAmount:
    @pytest.mark.parametrize("value", [1, -1, 8000, MAX_ABS_AMOUNT,
                                       -MAX_ABS_AMOUNT])
    def test_valid(self, value):
        validate_amount(value)

    @pytest.mark.parametrize("value", [0, 1.5, 12.0, Decimal(5), "5", True,
                                       None, MAX_ABS_AMOUNT + 1])
    def test_invalid(self, value):
        with pytest.raises(DDBArgsError):
            validate_amount(value)


class TestDates:
    def test_accepts_dates_and_iso_strings(self):
        assert parse_date("2026-02-28") == dt.date(2026, 2, 28)
        assert parse_date(dt.date(2026, 2, 28)) == dt.date(2026, 2, 28)

    @pytest.mark.parametrize("value", ["2026-02-30", "2026-2-1", "20260201",
                                       "2026-02-01T00:00", None,
                                       dt.datetime(2026, 2, 1, tzinfo=dt.UTC)])
    def test_rejects_non_dates(self, value):
        with pytest.raises(DDBArgsError):
            parse_date(value)


class TestTextFields:
    def test_payee(self):
        validate_payee(None)
        validate_payee("x" * 256)
        with pytest.raises(DDBArgsError):
            validate_payee("x" * 257)

    def test_memo(self):
        validate_memo(None)
        validate_memo("x" * 4096)
        with pytest.raises(DDBArgsError):
            validate_memo("x" * 4097)

    def test_tags(self):
        validate_tags([])
        validate_tags(["x" * 64] * MAX_TAGS)
        for bad in (["x"] * (MAX_TAGS + 1), ["x" * 65], [""], [1], "food"):
            with pytest.raises(DDBArgsError):
                validate_tags(bad)


class TestIds:
    def test_gen_id_is_uuid7(self):
        assert is_uuid7(gen_id())

    def test_ids_sort_in_mint_order(self):
        ids = [gen_id() for _ in range(50)]
        assert ids == sorted(ids)

    @pytest.mark.parametrize("value", ["", "Assets",
                                       "00000000-0000-4000-8000-000000000000",
                                       None])
    def test_non_uuid7(self, value):
        assert not is_uuid7(value)

    def test_upper_case_is_not_canonical(self):
        assert not is_uuid7(gen_id().upper())


class TestCursor:
    def test_round_trip(self):
        key = {"PK": {"S": "LEDGER#home"}, "SK": {"S": "500#TXN#x"}}
        assert decode_pagination_cursor(encode_pagination_cursor(key)) == key

    @pytest.mark.parametrize("value", ["!!!", "bm90IGpzb24", "WzFd", 5])
    def test_bad_cursor(self, value):
        with pytest.raises(DDBArgsError):
            decode_pagination_cursor(value)


class TestRetry:
    def test_retries_then_succeeds(self, monkeypatch):
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)
        calls = []

        @retry_on_transaction_conflict(attempts=3)
        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise DDBTransactionConflictError()
            return "ok"

        assert flaky() == "ok"
        assert len(calls) == 3

    def test_gives_up(self, monkeypatch):
        monkeypatch.setattr("denas_base.util.time.sleep", lambda _: None)

        @retry_on_transaction_conflict(attempts=2)
        def always():
            raise DDBTransactionConflictError()

        with pytest.raises(DDBTransactionConflictError):
            always()

    def test_attempts_must_be_positive(self):
        with pytest.raises(DDBArgsError):
            retry_on_transaction_conflict(attempts=0)
