import datetime as dt

import pytest

from app.extraction.normalize import (amounts_equal, name_similarity, norm_invoice_no, norm_name,
                                      normalize_currency_code, parse_amount, parse_date)


@pytest.mark.parametrize("raw,expected", [
    ("1,234.56", 1234.56), ("$1,234.56", 1234.56), ("BDT 1,552.00", 1552.0), ("1.234,56", 1234.56),
    ("€1.234,56", 1234.56), ("12,50", 12.5), ("1,234", 1234.0), ("(45.10)", -45.1), ("-3.00", -3.0),
    ("12.50-", -12.5), (99, 99.0), (12.345678, 12.3457), ("1.234.567", 1234567.0), (" 7 ", 7.0),
])
def test_parse_amount_valid(raw, expected):
    assert parse_amount(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", [None, "", "abc", "N/A", "--", True, float("nan"), float("inf"), "12abc"])
def test_parse_amount_invalid_returns_none(raw):
    assert parse_amount(raw) is None


@pytest.mark.parametrize("raw,iso,ambiguous", [
    ("2024-03-15", "2024-03-15", False), ("15 Mar 2024", "2024-03-15", False), ("March 15, 2024", "2024-03-15", False),
    ("15/03/2024", "2024-03-15", False), ("03/15/2024", "2024-03-15", False), ("03/04/2024", "2024-04-03", True),
    ("5th Jan 2023", "2023-01-05", False), ("31-12-23", "2023-12-31", False), ("2024-03-15T10:20:00", "2024-03-15", False),
])
def test_parse_date(raw, iso, ambiguous):
    assert parse_date(raw) == (iso, ambiguous)


@pytest.mark.parametrize("raw", ["", "32/01/2024", "2024-02-30", "not a date", None, "13/13/2024"])
def test_parse_date_invalid(raw):
    assert parse_date(raw)[0] is None


def test_parse_date_accepts_datetime_objects():
    assert parse_date(dt.datetime(2024, 5, 1, 12, 0)) == ("2024-05-01", False)
    assert parse_date(dt.date(2024, 5, 1)) == ("2024-05-01", False)


def test_invoice_number_and_name_normalisation():
    assert norm_invoice_no("inv-2024/0042") == "INV20240042"
    assert norm_invoice_no("#2024") == "2024"
    assert norm_invoice_no("  ") is None and norm_invoice_no(None) is None
    assert norm_name("Northwind Traders Ltd.") == norm_name("NORTHWIND TRADERS LIMITED")
    assert name_similarity("Acme Corp", "ACME Corporation") > 0.9
    assert name_similarity("Acme Corp", "Zenith Ltd") < 0.5


def test_currency_codes():
    assert normalize_currency_code("usd") == "USD" and normalize_currency_code("€") == "EUR"
    assert normalize_currency_code("Tk") == "BDT" and normalize_currency_code("XYZ") is None


def test_amounts_equal_tolerance():
    assert amounts_equal(10.0, 10.009, 0.01) and not amounts_equal(10.0, 10.02, 0.01)
    assert amounts_equal(None, None) and not amounts_equal(None, 1.0)
