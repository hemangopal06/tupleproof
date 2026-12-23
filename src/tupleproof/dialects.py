"""Where SQL dialects disagree, in one table.

``7 / 2`` is 3 in PostgreSQL and 3.5 in MySQL and DuckDB. NULL sorts last in one and first in
another. A checker that ignores this proves things about a language nobody runs.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from .errors import InvalidInput

#: Which arguments these read as text. MySQL and SQLite take numbers and dates there as well, and 1.5 and 1.50, equal
#: as numbers, are different texts.
READS_TEXT: dict[type[exp.Expression], tuple[str, ...]] = {
    exp.Length: ("this",),
    exp.StrPosition: ("this", "substr"),
    exp.Substring: ("this",),
    exp.SubstringIndex: ("this", "delimiter"),
    exp.Trim: ("this", "expression"),
    exp.Replace: ("this", "expression", "replacement"),
    exp.Left: ("this",),
    exp.Right: ("this",),
    exp.Reverse: ("this",),
    exp.Initcap: ("this",),
    exp.SplitPart: ("this", "delimiter"),
    exp.Pad: ("this", "fill_pattern"),
    exp.MD5: ("this",),
    exp.Unicode: ("this",),
    exp.StartsWith: ("this", "expression"),
    exp.EndsWith: ("this", "expression"),
    exp.Contains: ("this", "expression"),
    exp.RegexpLike: ("this", "expression"),
    exp.RegexpReplace: ("this", "expression", "replacement"),
    exp.RegexpSubstr: ("this", "expression"),
    exp.RegexpExtract: ("this", "expression"),
    exp.Repeat: ("this",),
    exp.Translate: ("this", "from_", "to"),
    exp.FindInSet: ("this", "expression"),
    exp.GroupConcat: ("this",),
}

#: In microseconds since 1970. PostgreSQL counts time from here, and rounds a half away from it.
YEAR_2000 = 946_684_800_000_000


@dataclass(frozen=True, slots=True)
class Dialect:
    name: str
    label: str
    #: ``INT / INT`` discards the remainder.
    integer_division: bool
    #: Dividing by zero gives NULL instead of failing (or, in DuckDB, giving infinity).
    zero_division_is_null: bool
    #: ``NULL`` counts as the largest value in ORDER BY (first when descending).
    nulls_are_large: bool
    #: ``NULL`` always sorts last, in both directions.
    nulls_always_last: bool = False
    #: One NULL argument makes GREATEST, LEAST and CONCAT return NULL.
    null_poisons_functions: bool = False
    #: CONCAT leaves NULLs out even so.
    concat_skips_null: bool = False
    #: One NULL makes CONCAT return NULL, although GREATEST and LEAST skip it.
    concat_is_poisoned: bool = False
    #: ``SELECT a, b ... GROUP BY a`` is accepted and picks an arbitrary ``b``.
    loose_group_by: bool = False
    #: HAVING without GROUP BY or an aggregate filters rows, like a WHERE that can see output names.
    having_filters_rows: bool = False
    #: A GROUP BY with no aggregate inside ``IN (SELECT ...)`` is dropped, so every row counts.
    drops_idle_group_by: bool = False
    #: The default collation treats ``'Paid'`` and ``'paid'`` as equal.
    ignores_case: bool = False
    #: ``LIKE`` ignores letter case even though ``=`` does not.
    like_ignores_case: bool = False
    #: ``order_date + 1`` turns 31 January into the number 20240131 and adds one, which is no date.
    dates_are_numbers: bool = False
    #: A date plus a number means that many days later.
    dates_add_days: bool = True
    #: A date moved by days or months is still a date, not a timestamp at midnight.
    dates_stay_dates: bool = False
    #: Values keep the type they were stored with, so ``COUNT(*) = '1'`` is false and a date never
    #: equals a timestamp. Mixed comparisons are refused rather than guessed at.
    keeps_stored_types: bool = False
    #: ROUND takes a floating-point number halfway between two others to the even one. Decimals always
    #: round away from zero.
    floats_round_to_even: bool = False
    #: The same for CAST(x AS INTEGER).
    float_casts_round_to_even: bool = False
    #: CAST(x AS INTEGER) drops the fraction instead of rounding.
    casts_truncate: bool = False
    #: SUM of an 8-byte integer is a decimal, so ``SUM(COUNT(*)) / 2`` keeps its fraction.
    sums_of_bigint_are_decimals: bool = False
    #: AVG of integers is an integer.
    whole_averages: bool = False
    #: COALESCE(price, 0.000), a UNION and the like give every value the most decimal places of any part, so 1.5
    #: is written 1.500. Otherwise each value keeps its own.
    decimals_widen: bool = False
    #: CASE does the same.
    case_widens: bool = False
    #: ``/`` and AVG give a floating-point number even when they are given decimals.
    divides_into_floats: bool = False
    #: Functions that turn a whole number into a floating-point one, so that ``ROUND(7) / 2`` is 3.5.
    floats_from: frozenset[str] = frozenset()
    #: SQRT and POWER of a decimal stay decimal instead of becoming floating-point.
    decimal_functions: bool = False
    #: MySQL rounds ``CAST(x AS SIGNED)`` by what is written inside it, not only by the value. An average
    #: of 2.5 cast directly gives 2, and 3 once it has come out of a subquery. A cast to DOUBLE cast again
    #: loses its fraction.
    casts_look_inside: bool = False
    #: ``NULLIF(7, 1.5)`` is a decimal, not an integer, because the comparison made it one.
    nullif_takes_common_type: bool = False
    #: ``(NULL, 1) = (2, 1)`` is false instead of unknown when both rows are written out.
    rows_treat_null_as_value: bool = False
    #: The character that takes away the meaning of % and _ in LIKE when no ESCAPE is given.
    like_escape: str = ""
    #: CAST(x AS CHAR(5)) adds spaces up to five characters, and CAST(x AS CHAR) keeps one.
    pads_char: bool = False
    #: ANY_VALUE takes any row, also one that holds NULL. None when the manual leaves it open.
    any_value_may_be_null: bool | None = False
    #: SQRT(-1), LN(0) and a text that is no date give NULL instead of an error.
    bad_input_is_null: bool = False
    #: LN(0) is minus infinity, and SQRT(-1) is "not a number".
    has_infinity: bool = False
    #: ``'1.5'`` next to a whole number is 1.5. Elsewhere it has to be a whole number as well, or is made one.
    text_is_any_number: bool = False
    #: CAST('12abc' AS INTEGER) is 12.
    casts_read_leading_digits: bool = False
    #: CAST('1.5' AS INTEGER) is 2 instead of an error.
    casts_round_text: bool = False
    #: CAST(-1 AS UNSIGNED) is 18446744073709551615.
    unsigned_wraps_around: bool = False
    #: EXTRACT gives a decimal, so ``EXTRACT(MONTH FROM day) / 3`` keeps its fraction.
    parts_are_decimals: bool = False
    #: NOW() has no fraction of a second.
    clock_ticks_in_seconds: bool = False
    #: A BOOLEAN column is a small number, and may hold 2.
    booleans_are_numbers: bool = False
    #: ``active = 1`` and SUM(active) are errors when ``active`` is a boolean.
    booleans_are_no_numbers: bool = False
    #: A PRIMARY KEY that is not declared INTEGER may hold NULL.
    keys_may_be_null: bool = False
    #: A subquery used as a value takes its first row when there are several, instead of failing.
    values_take_first_row: bool = False
    #: How far AVG and ``/`` may be from the exact result, because they round it.
    tolerance: float = 1e-9
    #: Keys and foreign keys are declared for information and never enforced.
    keys_are_promises: bool = False
    #: Foreign keys are enforced only by connections that ask for it.
    references_are_optional: bool = False
    #: EXTRACT(DAYOFWEEK ...) gives Sunday this number.
    sunday: int = 0
    #: Whether the rules above were tested against the engine itself, or only read in its manual.
    tested: bool = True

    @property
    def for_resolving(self) -> str:
        """How to ask sqlglot to tie down names. They are already in one case, so it must not change them."""
        return f"{self.name}, normalization_strategy = case_sensitive"


DIALECTS = {
    d.name: d
    for d in (
        Dialect(
            "postgres",
            "PostgreSQL",
            True,
            False,
            True,
            floats_round_to_even=True,
            float_casts_round_to_even=True,
            floats_from=frozenset({"round", "floor", "ceil", "trunc", "sign"}),
            decimal_functions=True,
            nullif_takes_common_type=True,
            parts_are_decimals=True,
            sums_of_bigint_are_decimals=True,
            booleans_are_no_numbers=True,
            like_escape="\\",
            pads_char=True,
        ),
        Dialect(
            "duckdb",
            "DuckDB",
            False,
            False,
            True,
            nulls_always_last=True,
            float_casts_round_to_even=True,
            divides_into_floats=True,
            floats_from=frozenset({"floor", "ceil"}),
            rows_treat_null_as_value=True,
            has_infinity=True,
            casts_round_text=True,
            decimals_widen=True,
            case_widens=True,
        ),
        Dialect(
            "mysql",
            "MySQL",
            False,
            True,
            False,
            null_poisons_functions=True,
            loose_group_by=True,
            having_filters_rows=True,
            drops_idle_group_by=True,
            ignores_case=True,
            dates_are_numbers=True,
            floats_round_to_even=True,
            float_casts_round_to_even=True,
            casts_look_inside=True,
            bad_input_is_null=True,
            casts_read_leading_digits=True,
            text_is_any_number=True,
            unsigned_wraps_around=True,
            clock_ticks_in_seconds=True,
            booleans_are_numbers=True,
            dates_stay_dates=True,
            decimals_widen=True,
            like_escape="\\",
            any_value_may_be_null=True,
            tolerance=1e-4,
        ),
        Dialect(
            "snowflake",
            "Snowflake",
            False,
            False,
            True,
            null_poisons_functions=True,
            casts_round_text=True,
            keys_are_promises=True,
            pads_char=True,
            any_value_may_be_null=None,
            tested=False,
        ),
        Dialect(
            "bigquery",
            "BigQuery",
            False,
            False,
            False,
            null_poisons_functions=True,
            dates_add_days=False,
            keys_are_promises=True,
            like_escape="\\",
            sunday=1,
            tested=False,
        ),
        Dialect(
            "redshift",
            "Redshift",
            True,
            False,
            True,
            floats_round_to_even=True,
            float_casts_round_to_even=True,
            decimal_functions=True,
            nullif_takes_common_type=True,
            keys_are_promises=True,
            concat_is_poisoned=True,
            sums_of_bigint_are_decimals=True,
            whole_averages=True,
            like_escape="\\",
            pads_char=True,
            any_value_may_be_null=None,
            tested=False,
        ),
        Dialect(
            "sqlite",
            "SQLite",
            True,
            True,
            False,
            null_poisons_functions=True,
            concat_skips_null=True,
            loose_group_by=True,
            like_ignores_case=True,
            dates_add_days=False,
            keeps_stored_types=True,
            casts_truncate=True,
            divides_into_floats=True,
            floats_from=frozenset({"round"}),
            bad_input_is_null=True,
            casts_read_leading_digits=True,
            text_is_any_number=True,
            clock_ticks_in_seconds=True,
            booleans_are_numbers=True,
            keys_may_be_null=True,
            values_take_first_row=True,
            references_are_optional=True,
        ),
    )
}


def get_dialect(name: str) -> Dialect:
    try:
        return DIALECTS[name.lower()]
    except KeyError:
        known = ", ".join(sorted(DIALECTS))
        raise InvalidInput(f"Unknown dialect {name!r}. Choose one of: {known}.") from None
