"""The calculator engine: numbers in both decimal styles, percentages, units, durations x rates,
dates in Hermes' zone, pad lines with labels, and clear errors (no eval)."""
import datetime as dt
import re

import pytest

from esb_fakes import BERLIN, sub

NOW = dt.datetime(2026, 11, 9, 10, 0, tzinfo=BERLIN)


@pytest.fixture
def calc():
    return sub("engines.calc")


@pytest.mark.parametrize("expr,shown", [
    ("16,90 * 12", "202,8"),
    ("3 * 4,50 + 19%", "16,065"),
    ("19% of 240", "45.6"),
    ("240 - 25%", "180"),
    ("1/3", "0.3333333333"),
    ("2^10", "1024"),
    ("(1 + 2) * 3", "9"),
    ("-4 + 10", "6"),
    ("0.1 + 0.2", "0.3"),
    ("1.234,56 + 1", "1235,56"),
    ("1,234.56 + 1", "1235.56"),
    ("12 x 3", "36"),
    ("2h 30m * 85 €/h", "212.50 €"),
    ("2h 30m", "2 h 30 min (2.5 h)"),
    ("90 min in h", "1.5 h"),
    ("5 km in mi", "3.1068559612 mi"),
    ("1.5 GiB to MB", "1610.612736 MB"),
    ("10 inch in cm", "25.4 cm"),
    ("1 km + 200 m", "1.2 km"),
    ("16,90 € * 12", "202,80 €"),
    ("$12.5 * 3", "$37.50"),
    ("100 km / 2 h", "50 km/h"),
    ("2026-11-09 + 30 days", "2026-12-09"),
    ("2026-01-31 + 1 month", "2026-02-28"),
    ("2026-12-24 - 2026-11-09", "45 days"),
    ("2026-12-24 - today", "45 days"),
    ("today + 2 weeks", "2026-11-23"),
    ("19%", "19%"),
])
def test_examples(calc, expr, shown):
    assert calc.evaluate(expr, NOW)["result"] == shown


@pytest.mark.parametrize("expr,needle", [
    ("1 / 0", "division by zero"),
    ("2 km + 3 kg", "different units"),
    ("__import__('os')", "unexpected"),
    ("(1 + 2", "not closed"),
    ("5 km in kg", "cannot show"),
    ("2^1.5", "whole number"),
    ("", "empty"),
    ("1 +", "ends too early"),
    ("2026-11-09 + 2026-11-10", "cannot be added"),
])
def test_errors(calc, expr, needle):
    with pytest.raises(calc.CalcError) as exc:
        calc.evaluate(expr, NOW)
    assert needle in str(exc.value)


DEEP = "(" * 200 + "1" + ")" * 200


@pytest.mark.parametrize("expr,needle", [
    ("2026-11-10 + 99999999 days", "years 1 to 9999"),
    ("2026-11-10 - 99999999 days", "years 1 to 9999"),
    ("9999-12-31 + 1 day", "years 1 to 9999"),
    ("2026-11-10 + 99999 years", "years 1 to 9999"),
    ("2026-11-10 - 3000 years", "years 1 to 9999"),
    ("(10^1000)^1000", "too large"),
    (DEEP, "nested too deep"),
    ("2^" * 249 + "2", "nested too deep"),
    ("-" * 300 + "1", "nested too deep"),
])
def test_out_of_range_and_deep_nesting_are_calc_errors(calc, expr, needle):
    """Anything else escaping evaluate() broke the pad line for good (500 on every read)."""
    with pytest.raises(calc.CalcError) as exc:
        calc.evaluate(expr, NOW)
    assert needle in str(exc.value)
    assert "error" in calc.evaluate_line(f"Due: {expr} =", NOW)


def test_nesting_below_the_cap_still_works(calc):
    assert calc.evaluate("(" * 30 + "2" + ")" * 30 + " * 3", NOW)["result"] == "6"
    assert calc.evaluate("2^2^3", NOW)["result"] == "256"
    assert calc.evaluate("--4", NOW)["result"] == "4"


def test_a_big_amount_shows_every_digit(calc):
    """Rounding a currency to cents needs more than 40 digits of precision for a big amount."""
    assert calc.evaluate("(10^100) €", NOW)["result"] == "1" + "0" * 100 + ".00 €"


def test_random_input_raises_only_calc_errors(calc):
    """Every string of calculator tokens either answers or raises CalcError, never anything else."""
    import random

    rng = random.Random(73)
    pieces = ["(", ")", "+", "-", "*", "/", "^", "%", " ", "1", "9", "999", "0", "0,5", "1.5", "10^999",
              "2026-11-10", "9999-12-31", "0001-01-01", "today", "now", "days", "years", "months", "h", "€",
              "km", "in", "to", "of", "x", "GiB", "=", ":"]
    for _ in range(3000):
        expr = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 40)))
        try:
            calc.evaluate(expr, NOW)
        except calc.CalcError:
            pass


def test_length_cap(calc):
    with pytest.raises(calc.CalcError):
        calc.evaluate("1+" * 300 + "1", NOW)


def test_pad_lines(calc):
    assert calc.evaluate_line("Hosting: 16,90 * 12 =", NOW)["result"] == "202,8"
    assert calc.evaluate_line("Server: 3 * 4,50 + 19% =", NOW)["result"] == "16,065"
    assert calc.evaluate_line("Call mom", NOW) is None
    assert "error" in calc.evaluate_line("what is love =", NOW)


def test_value_is_dot_decimal_for_machines(calc):
    out = calc.evaluate("16,90 * 12", NOW)
    assert out["value"] == "202.8" and out["kind"] == "number"


@pytest.mark.parametrize("expr", ["0 ^ -1", "0 ^ -3 + 1", "(10^1000)^5 * 1 h", "(10^1000)^5 * 1 s", "(9^1000)^1000 h"])
def test_answers_without_a_finite_value_are_refused_as_calc_errors(calc, expr):
    with pytest.raises(calc.CalcError):
        calc.evaluate(expr, NOW)
    assert "error" in calc.evaluate_line(expr + " =", NOW)


def test_precision_is_the_same_on_every_thread(calc):
    import threading

    expr = "100000000000000000000000000000 € / 3"
    main = calc.evaluate(expr, NOW)["result"]
    seen = []
    worker = threading.Thread(target=lambda: seen.append(calc.evaluate(expr, NOW)["result"]))
    worker.start()
    worker.join()
    assert main == seen[0] == "33333333333333333333333333333.33 €"


# --- a number with one separator and three digits after it: thousands or a decimal ------------------

@pytest.mark.parametrize("expr,shown", [
    ("1,200 + 3.50", "1203.5"),
    ("1.200 € + 3,50 €", "1203,50 €"),
    ("€1,200 + €3.50", "1203.50 €"),
    ("$12,000 / 1.5", "$8000.00"),
    ("1,234.56 + 2,000", "3234.56"),
    ("1.234,56 € + 2.000 €", "3234,56 €"),
    ("1h * 1.200 €/h + 0,5 €", "1200,50 €"),
])
def test_beside_a_plain_decimal_the_other_separator_groups_thousands(calc, expr, shown):
    out = calc.evaluate(expr, NOW)
    assert out["result"] == shown and "decimal sign here" in out["note"]


@pytest.mark.parametrize("expr,offers", [
    ("1,200 * 3", ("1200", "1.2")),
    ("12,000 / 12", ("12000", "12")),
    ("$1,200 * 3", ("1200", "1.2")),
    ("1.200 €", ("1200", "1.2")),
    ("1.200 EUR * 2", ("1200", "1.2")),
    ("€ 1.200", ("1200", "1.2")),
    ("1.879 € * 40", ("1879", "1.8790")),
    ("1,125 * 2", ("1125", "1.1250")),
    ("1,200 € + 3,50 €", ("1200", "1,2")),
    ("1,200 + 1.200", ("1200", "1.2")),
    ("1,200 + 2,5 + 3.5", ("1200", "1.2")),
])
def test_an_unclear_thousands_group_is_refused_and_both_offered_spellings_work(calc, expr, offers):
    with pytest.raises(calc.CalcError) as exc:
        calc.evaluate(expr, NOW)
    assert f"can mean {offers[0]} or {offers[1]}." in str(exc.value)
    if expr.count(",") + expr.count(".") == 1:
        unclear = str(exc.value).split(" ")[0]
        for spelling in offers:
            assert "note" not in calc.evaluate(expr.replace(unclear, spelling), NOW)


@pytest.mark.parametrize("expr,shown,noted", [
    ("2.125 * 2", "4.25", True),
    ("2.125 h * 80 €/h", "170.00 €", True),
    ("1,125 * 3,5", "3,9375", True),
    ("0,125 * 8", "1", False),
    ("0.125 * 8", "1", False),
    ("0,126 €", "0,13 €", False),
    ("1200,125 * 2", "2400,25", False),
    ("1.5 * 2", "3", False),
])
def test_a_dot_with_three_digits_is_a_decimal_and_the_answer_says_so(calc, expr, shown, noted):
    out = calc.evaluate(expr, NOW)
    assert out["result"] == shown and ("read as a decimal" in out.get("note", "")) is noted, out


@pytest.mark.parametrize("expr,shown", [
    ("1,200,000 * 2", "2400000"),
    ("1.234.567 / 2", "617283,5"),
    ("1.200.000 €", "1200000,00 €"),
    ("$1,200,000 + $0.50", "$1200000.50"),
    ("1.200.000 € + 1.200 €", "1201200,00 €"),
    ("1.200.000 € + 3,50 €", "1200003,50 €"),
    ("1,200,000,000", "1200000000"),
    ("CHF 1'200.50 * 2", "2401.00 CHF"),
    ("EUR 85 * 2", "170.00 €"),
    ("2 * CHF 90", "180.00 CHF"),
])
def test_amounts_that_can_only_be_read_one_way_are_read(calc, expr, shown):
    assert calc.evaluate(expr, NOW)["result"] == shown


@pytest.mark.parametrize("expr,write", [("1 200 €", "1200"), ("1 200,50 € * 2", "1200,50"), ("3 * 1 200 000", "1200000"), ("€ 12 000", "12000")])
def test_a_thousands_space_is_refused_with_what_to_type(calc, expr, write):
    with pytest.raises(calc.CalcError, match=f"Write {re.escape(write)} without spaces"):
        calc.evaluate(expr, NOW)
    assert "not_math" not in calc.evaluate_line(expr + " =", NOW)


def test_numbers_that_are_no_groups_of_three_stay_refused(calc):
    for expr in ("1.23.456", "1,200,00", "0,200,000", "1,2000,000", "1 20", "1200 300", "12 0000"):
        with pytest.raises(calc.CalcError):
            calc.evaluate(expr, NOW)
    assert calc.evaluate("1 km 200 m", NOW)["result"] == "1.2 km"


def test_a_sentence_with_a_thousands_group_is_no_calculation(calc):
    for text in ("1 200 people came =", "1,200 people came =", "we sold 1,200 ="):
        assert calc.evaluate_line(text, NOW)["not_math"] is True
    assert "can mean 1200 or 1.2" in calc.evaluate_line("Hosting: 1,200 * 3 =", NOW)["error"]
