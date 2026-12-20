"""Deterministic everyday math, units, dates, and time zones (HEA-79 / HEA-144).

Ported from ``hearth_daemon.everyday`` (frozen); keep behavior aligned with
``tests/test_everyday.py`` and ``evals/reliability-everyday.yaml``.

The model is not called for these intents, so it cannot invent a number.
No new function tool is registered (HEA-44 tool budget).

Libraries (all permissive; no GPL/AGPL):

- ``simpleeval`` 1.0.8 (MIT) evaluates arithmetic. Operators are limited to
  arithmetic, functions and names are empty, and literals become
  ``decimal.Decimal``. This is not a computer-algebra system.
- ``Pint`` 0.24.4 (BSD-3-Clause) converts units. The registry is created with
  ``cache_folder=None`` so a conversion does not write a disk cache.
  Temperature offsets are applied with ``Decimal`` after Pint names the scale,
  because Pint's offset converter mixes in binary floats.
- ``dateparser`` 1.2.2 (BSD-3-Clause), already required by reminders, parses
  relative phrases and month-name dates. Numeric dates where both parts could
  be a month are not given to dateparser, because it would guess month-first.
- ``zoneinfo`` (stdlib) converts civil times. DST gaps and folds are reported
  with the IANA name instead of a shifted clock.

``EVERYDAY_MODEL_TEMPERATURE`` is ``None``: this path does not sample a model.
"""

from __future__ import annotations

import ast
import logging
import operator
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import (
    ROUND_HALF_EVEN,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    localcontext,
)
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hearth_nb.turn_policy import (
    user_message_needs_mac_tools,
    user_message_requests_preference_save,
    user_message_requests_stub_capability,
    user_message_requests_web_research,
)

logger = logging.getLogger(__name__)

# HEA-66: fixed code path. The model is not called, so there is no sampling temperature.
EVERYDAY_MODEL_TEMPERATURE: float | None = None
EVERYDAY_PATH_MARKER = "everyday"

_MAX_EXPR_LEN = 200
_MAX_EXPONENT = 1000
_MAX_RESULT_DIGITS = 2000
_SIG_FIGS = 6

_decimal_eval_cls: type[Any] | None = None
_parse_errors_cache: tuple[type[BaseException], ...] | None = None


def _parse_errors() -> tuple[type[BaseException], ...]:
    global _parse_errors_cache
    if _parse_errors_cache is None:
        from simpleeval import (
            FeatureNotAvailable,
            FunctionNotDefined,
            InvalidExpression,
            NameNotDefined,
            OperatorNotDefined,
        )

        _parse_errors_cache = (
            SyntaxError,
            InvalidExpression,
            FeatureNotAvailable,
            NameNotDefined,
            FunctionNotDefined,
            OperatorNotDefined,
        )
    return _parse_errors_cache


def _decimal_eval_class() -> type[Any]:
    global _decimal_eval_cls
    if _decimal_eval_cls is not None:
        return _decimal_eval_cls
    from simpleeval import FeatureNotAvailable, SimpleEval

    class _DecimalEval(SimpleEval):
        """simpleeval with Decimal literals and no names or functions."""

        def _eval_constant(self, node: ast.AST) -> Decimal:
            value = getattr(node, "value", None)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise FeatureNotAvailable("only numbers")
            segment = ast.get_source_segment(self.expr, node)
            if segment is None or not re.fullmatch(r"\d+(?:\.\d+)?", segment):
                raise FeatureNotAvailable("only numbers")
            return Decimal(segment)

    _decimal_eval_cls = _DecimalEval
    return _decimal_eval_cls


class EverydayError(Exception):
    def __init__(self, reason: str, user_message: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.user_message = user_message


class EverydayParseError(EverydayError):
    """The text looked like this intent but the first interpretation failed."""


class EverydayComputeError(EverydayError):
    """Parsed, but the operation has no numeric or civil-time result."""


@dataclass(frozen=True)
class EverydayResult:
    reply: str
    kind: str
    ok: bool
    reason: str
    number_only: bool = False


def _ok(kind: str, reply: str) -> EverydayResult:
    return EverydayResult(reply=reply, kind=kind, ok=True, reason="ok")


def _fail(kind: str, reason: str, user_message: str) -> EverydayResult:
    text = user_message.strip()
    if not text.endswith((".", "?")):
        text += "."
    return EverydayResult(reply=text, kind=kind, ok=False, reason=reason)


def format_number(value: Decimal) -> str:
    """Integers exact; other values to 6 significant figures."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    if not value.is_finite():
        raise EverydayComputeError("not_finite", "That did not produce a finite number.")
    integral = value.to_integral_value()
    if value == integral:
        text = format(integral, "f")
        if len(text.lstrip("-")) > 100:
            raise EverydayComputeError("result_too_large", "The result is too large to show.")
        return text
    with localcontext() as ctx:
        ctx.prec = _SIG_FIGS
        ctx.rounding = ROUND_HALF_EVEN
        rounded = +value
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _guard_decimal(value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise EverydayComputeError("not_finite", "That did not produce a finite number.")
    sign, digits, exponent = value.as_tuple()
    _ = sign
    if len(digits) > _MAX_RESULT_DIGITS or abs(int(exponent)) > _MAX_RESULT_DIGITS:
        raise EverydayComputeError("result_too_large", "The result is too large to show.")
    return value


def _safe_power(left: Decimal, right: Decimal) -> Decimal:
    from simpleeval import NumberTooHigh

    if not isinstance(left, Decimal) or not isinstance(right, Decimal):
        raise EverydayParseError("not_number", "I don't know how to evaluate that expression.")
    if right != right.to_integral_value():
        raise NumberTooHigh("fractional exponent")
    exponent = int(right)
    if abs(exponent) > _MAX_EXPONENT:
        raise NumberTooHigh("exponent")
    if left == 0 and exponent < 0:
        raise EverydayComputeError("division_by_zero", "Division by zero.")
    try:
        return _guard_decimal(left ** exponent)
    except (InvalidOperation, OverflowError, MemoryError) as exc:
        raise EverydayComputeError("result_too_large", "The result is too large to show.") from exc


def _math_operators() -> dict[type, Any]:
    return {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
        ast.Pow: _safe_power,
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _unicode_ops(expr: str) -> str:
    expr = expr.replace("×", "*").replace("÷", "/").replace("−", "-")
    return re.sub(r"(?<!\*)\^(?!\*)", "**", expr)


def _word_ops(expr: str) -> str:
    replacements = (
        (r"\bto the power of\b", "**"),
        (r"\bmultiplied by\b", "*"),
        (r"\bdivided by\b", "/"),
        (r"\btimes\b", "*"),
        (r"\bplus\b", "+"),
        (r"\bminus\b", "-"),
        (r"\bmodulo\b", "%"),
        (r"\bmod\b", "%"),
    )
    out = expr
    for pattern, repl in replacements:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    out = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", out)
    return out


_PERCENT_OF = re.compile(
    r"^(-?\d+(?:\.\d+)?)\s*(?:%|percent)\s+of\s+(-?\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)
_MATH_PREFIX = re.compile(
    r"^\s*(?:please\s+)?(?:what(?:'s| is|s)|calculate|compute|evaluate|how much is)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
)
_NUMBER_ONLY_SUFFIX = re.compile(
    r"[?.!]\s+(?:reply|respond|answer)\s+with\s+(?:just|only)\s+the number[.!]?\s*$",
    re.IGNORECASE,
)
_LOOKS_MATH = re.compile(
    r"%|percent|\b(?:plus|minus|times|divided|multiplied|modulo|mod|power)\b|[+\-*/^×÷]",
    re.IGNORECASE,
)
_BARE_MATH = re.compile(r"^[\d\s.+\-*/%()^×÷]+$")
_PHONE_LIKE = (
    re.compile(r"^\(\d{3}\)\s*\d{3}-\d{4}$"),
    re.compile(r"^\d{3}-\d{3}-\d{4}$"),
    re.compile(r"^\d{3}\.\d{3}\.\d{4}$"),
)
_TRANSLATION_TAIL = re.compile(
    r"\b(?:in|into)\s+(?:[a-z]{2,}(?:\s+[a-z]{2,})?)\s*\??\s*$",
    re.IGNORECASE,
)
_SAY_IN_LANGUAGE = re.compile(r"\bsay\s+(?:it\s+)?in\s+[a-z]", re.IGNORECASE)


def _looks_like_phone_number(text: str) -> bool:
    candidate = text.strip().rstrip("?").strip()
    return any(pattern.fullmatch(candidate) for pattern in _PHONE_LIKE)


def _eval_arithmetic(expr: str) -> Decimal:
    from simpleeval import NumberTooHigh

    cleaned = expr.strip()
    if not cleaned or len(cleaned) > _MAX_EXPR_LEN:
        raise EverydayParseError("incomplete_expression", "The expression is incomplete.")
    if any(ch in cleaned for ch in "=;\n") or re.search(r"[A-Za-z_]", cleaned):
        raise EverydayParseError(
            "unsupported_expression",
            "I don't know how to evaluate that expression.",
        )
    evaluator_cls = _decimal_eval_class()
    evaluator = evaluator_cls(operators=_math_operators(), functions={}, names={})
    try:
        value = evaluator.eval(cleaned)
    except NumberTooHigh as exc:
        raise EverydayComputeError("exponent_too_large", "That exponent is too large.") from exc
    except _parse_errors() as exc:
        raise EverydayParseError("incomplete_expression", "The expression is incomplete.") from exc
    except (DivisionByZero, ZeroDivisionError) as exc:
        raise EverydayComputeError("division_by_zero", "Division by zero.") from exc
    except InvalidOperation as exc:
        raise EverydayComputeError("not_finite", "That did not produce a finite number.") from exc
    if not isinstance(value, Decimal):
        raise EverydayParseError(
            "unsupported_expression",
            "I don't know how to evaluate that expression.",
        )
    return _guard_decimal(value)


def _math_reply(expression: str, value: Decimal, *, number_only: bool) -> EverydayResult:
    number = format_number(value)
    reply = number if number_only else f"{_collapse(expression)} = {number}"
    return EverydayResult(reply=reply, kind="math", ok=True, reason="ok", number_only=number_only)


def _try_math(text: str, now: datetime) -> EverydayResult | None:
    _ = now
    stripped = text.strip()
    format_suffix = _NUMBER_ONLY_SUFFIX.search(stripped)
    if format_suffix:
        stripped = stripped[:format_suffix.start()]
    if _looks_like_phone_number(stripped):
        return None
    prefix = _MATH_PREFIX.match(stripped)
    if prefix:
        body = prefix.group(1).strip()
        if _looks_like_phone_number(body):
            return None
        owns = bool(
            re.search(r"\d", body)
            and (_LOOKS_MATH.search(body) or re.search(r"[()]", body))
        )
        if not owns:
            return None
    else:
        bare = stripped.rstrip("?").strip()
        if not (_BARE_MATH.fullmatch(bare) and re.search(r"[+\-*/%^×÷]", bare)):
            return None
        body = bare
        owns = True

    percent = _PERCENT_OF.fullmatch(_collapse(body))
    if percent:
        part = Decimal(percent.group(1)) / Decimal(100) * Decimal(percent.group(2))
        return _math_reply(body, _guard_decimal(part), number_only=format_suffix is not None)

    attempts = [_unicode_ops(body)]
    rewritten = _word_ops(attempts[0])
    if rewritten != attempts[0]:
        attempts.append(rewritten)

    last_message = "The expression is incomplete."
    last_reason = "incomplete_expression"
    for index, attempt in enumerate(attempts[:2]):
        try:
            value = _eval_arithmetic(attempt)
        except EverydayParseError as exc:
            last_message = exc.user_message
            last_reason = exc.reason
            if index == 0 and len(attempts) > 1:
                continue
            break
        except EverydayComputeError as exc:
            return _fail("math", exc.reason, f"I can't compute that. {exc.user_message}")
        return _math_reply(attempt, value, number_only=format_suffix is not None)
    if owns:
        return _fail("math", last_reason, f"I can't compute that. {last_message}")
    return None


# --- units (Pint, cache disabled) ------------------------------------------------

_ureg: Any = None


def _registry() -> Any:
    global _ureg
    if _ureg is None:
        from pint import UnitRegistry

        _ureg = UnitRegistry(cache_folder=None)
    return _ureg


_TEMP_ALIASES = {
    "c": "degC",
    "f": "degF",
    "k": "kelvin",
    "celsius": "degC",
    "centigrade": "degC",
    "fahrenheit": "degF",
    "kelvin": "kelvin",
    "degc": "degC",
    "degf": "degF",
    "deg c": "degC",
    "deg f": "degF",
    "degree c": "degC",
    "degree f": "degF",
    "fl oz": "fluid_ounce",
    "fluid ounce": "fluid_ounce",
    "fluid ounces": "fluid_ounce",
    "floz": "fluid_ounce",
}
_TEMP_SCALES = frozenset({"degC", "degF", "kelvin"})
_UNIT_DISPLAY = {
    "degree_Celsius": "°C",
    "degree_Fahrenheit": "°F",
    "kelvin": "K",
    "cup": "cup",
    "milliliter": "mL",
    "liter": "L",
    "fluid_ounce": "fl oz",
}

_UNIT_CONVERT = re.compile(
    r"^(?:convert\s+)?(?P<num>-?\d+(?:\.\d+)?)\s*(?P<src>.+?)\s+(?:to|into|in)\s+(?P<dst>.+)$",
    re.IGNORECASE,
)
_UNIT_HOW = re.compile(
    r"^how many\s+(?P<dst>.+?)\s+(?:are\s+)?(?:in|is)\s+(?P<num>-?\d+(?:\.\d+)?)\s*(?P<src>.+)$",
    re.IGNORECASE,
)
_UNIT_PREFIX = re.compile(
    r"^\s*(?:please\s+)?(?:what(?:'s| is)|how much is|convert)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _normalize_unit(phrase: str) -> str:
    text = phrase.strip().lower().replace("°", "")
    text = re.sub(r"\bdegrees?\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return _TEMP_ALIASES.get(text, text)


def _display_unit(unit_expr: str) -> str:
    unit = _registry().parse_units(unit_expr)
    name = str(unit)
    if name in _UNIT_DISPLAY:
        return _UNIT_DISPLAY[name]
    compact = f"{unit:~P}"
    return compact or name


def _to_kelvin(value: Decimal, scale: str) -> Decimal:
    if scale == "kelvin":
        return value
    if scale == "degC":
        return value + Decimal("273.15")
    if scale == "degF":
        return (value - Decimal(32)) * Decimal(5) / Decimal(9) + Decimal("273.15")
    raise EverydayComputeError("unknown_unit", "I don't know one of those units.")


def _from_kelvin(kelvin: Decimal, scale: str) -> Decimal:
    if scale == "kelvin":
        return kelvin
    if scale == "degC":
        return kelvin - Decimal("273.15")
    if scale == "degF":
        return (kelvin - Decimal("273.15")) * Decimal(9) / Decimal(5) + Decimal(32)
    raise EverydayComputeError("unknown_unit", "I don't know one of those units.")


def _convert_units(value: Decimal, src: str, dst: str) -> tuple[Decimal, str, str]:
    src_n = _normalize_unit(src)
    dst_n = _normalize_unit(dst)
    if not src_n or not dst_n or len(src_n) > 40 or len(dst_n) > 40:
        raise EverydayComputeError("unknown_unit", "I don't know one of those units.")
    if src_n in _TEMP_SCALES or dst_n in _TEMP_SCALES:
        if src_n not in _TEMP_SCALES or dst_n not in _TEMP_SCALES:
            raise EverydayComputeError(
                "dimensionality",
                "Those units aren't the same kind of measurement.",
            )
        result = _from_kelvin(_to_kelvin(value, src_n), dst_n)
        return result, _display_unit(src_n), _display_unit(dst_n)

    from pint.errors import DimensionalityError, OffsetUnitCalculusError, UndefinedUnitError

    try:
        quantity = _registry().Quantity(value, src_n).to(dst_n)
    except UndefinedUnitError as exc:
        raise EverydayComputeError("unknown_unit", "I don't know one of those units.") from exc
    except (DimensionalityError, OffsetUnitCalculusError) as exc:
        raise EverydayComputeError(
            "dimensionality",
            "Those units aren't the same kind of measurement.",
        ) from exc
    magnitude = quantity.magnitude
    if not isinstance(magnitude, Decimal):
        magnitude = Decimal(str(magnitude))
    return _guard_decimal(magnitude), _display_unit(src_n), _display_unit(dst_n)


def _unit_match(text: str) -> tuple[Decimal, str, str] | None:
    stripped = text.strip().rstrip("?").strip()
    prefixed = _UNIT_PREFIX.match(stripped)
    candidate = prefixed.group(1).strip() if prefixed else stripped
    match = _UNIT_HOW.match(candidate) or _UNIT_CONVERT.match(candidate)
    if match is None:
        return None
    # A clock ("3pm") is a time-zone question, not a unit amount.
    if re.search(r"\d\s*(?:a\.?m\.?|p\.?m\.?)\b", candidate, re.IGNORECASE):
        return None
    if re.match(r"^\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)\b", match.group("src"), re.I):
        return None
    if re.search(r"[+\-*/]", match.group("src")):
        return None
    return Decimal(match.group("num")), match.group("src"), match.group("dst")


def _try_unit(text: str, now: datetime) -> EverydayResult | None:
    _ = now
    parsed = _unit_match(text)
    if parsed is None:
        return None
    value, src, dst = parsed
    owns = text.strip().lower().startswith("convert") or text.strip().lower().startswith("how many")
    try:
        result, src_disp, dst_disp = _convert_units(value, src, dst)
    except EverydayError as exc:
        if owns or text.lower().startswith("what"):
            return _fail("unit", exc.reason, f"I can't compute that. {exc.user_message}")
        return None
    return _ok("unit", f"{format_number(value)} {src_disp} = {format_number(result)} {dst_disp}")


# --- dates (dateparser for phrases it does not guess; stdlib for numeric) ------

_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_RELATIVE_DATE = re.compile(
    r"^(?:today|tomorrow|yesterday|day after tomorrow|in \d+ days?)$",
    re.IGNORECASE,
)
_WEEKDAY_DATE = re.compile(
    r"^(?:(next|this)\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)$",
    re.IGNORECASE,
)
_SLASH_DATE = re.compile(r"^(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?$")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATE_QUESTION = re.compile(
    r"^\s*(?:what day is(?: it)?|what(?:'s| is) today(?:'s date)?|what(?:'s| is) the date(?: today)?|"
    r"what date is|what(?:'s| is) the day of)\s*(.*?)\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DAYS_UNTIL = re.compile(
    r"^\s*how many days (?:until|until the|before|to)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)
_DAYS_BETWEEN = re.compile(
    r"^\s*how many days (?:between|from)\s+(.+?)\s+and\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)


def _month_in_text(text: str) -> int | None:
    for token in re.findall(r"[A-Za-z]+", text.lower()):
        if token in _MONTHS:
            return _MONTHS[token]
    return None


def _day_number_in_text(text: str) -> int | None:
    for match in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", text, re.IGNORECASE):
        number = int(match.group(1))
        if 1 <= number <= 31:
            return number
    return None


def _year_in_text(text: str) -> int | None:
    match = re.search(r"\b(\d{4})\b", text)
    if match is None:
        return None
    year = int(match.group(1))
    if 1 <= year <= 9999:
        return year
    return None


def _format_civil(day: date) -> str:
    return f"{day.day} {_MONTH_NAMES[day.month]} {day.year}"


_MONTH_NAMES = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _date_sentence(day: date, *, year_assumed: bool) -> str:
    sentence = f"{day.day} {_MONTH_NAMES[day.month]} {day.year} is a {day.strftime('%A')}."
    if year_assumed:
        sentence += f" I used {day.year} because no year was given."
    return sentence


def _parse_relative(text: str, now: datetime) -> date | None:
    if _RELATIVE_DATE.fullmatch(text.strip()) is None:
        return None
    import dateparser

    parsed = dateparser.parse(
        text.strip(),
        settings={
            "RELATIVE_BASE": now.replace(tzinfo=None),
            "RETURN_AS_TIMEZONE_AWARE": False,
            "PREFER_DATES_FROM": "current_period",
            "STRICT_PARSING": False,
        },
    )
    if parsed is None:
        return None
    return parsed.date()


def _parse_named(text: str, now: datetime) -> tuple[date, bool] | EverydayResult | None:
    month = _month_in_text(text)
    day_num = _day_number_in_text(text)
    if month is None or day_num is None:
        return None
    import dateparser

    parsed = dateparser.parse(
        text.strip(),
        settings={
            "RELATIVE_BASE": now.replace(tzinfo=None),
            "RETURN_AS_TIMEZONE_AWARE": False,
            "PREFER_DATES_FROM": "current_period",
            "STRICT_PARSING": False,
        },
    )
    if parsed is None or parsed.month != month or parsed.day != day_num:
        return _fail("date", "invalid_date", "I can't compute that. That isn't a real calendar date.")
    year_assumed = _year_in_text(text) is None
    return parsed.date(), year_assumed


def _expand_year(raw: str | None, *, default: int) -> tuple[int, bool]:
    if raw is None:
        return default, True
    year = int(raw)
    if year < 100:
        return 2000 + year, True
    return year, False


def _parse_slash(text: str, now: datetime) -> tuple[date, bool] | EverydayResult | None:
    match = _SLASH_DATE.fullmatch(text.strip())
    if match is None:
        return None
    first = int(match.group(1))
    second = int(match.group(2))
    year, year_assumed = _expand_year(match.group(3), default=now.year)
    if first > 12 and second > 12:
        return _fail("date", "invalid_date", "I can't compute that. That isn't a real calendar date.")
    if first <= 12 and second <= 12:
        shown_year = f" {year}" if match.group(3) or year_assumed else ""
        left = f"{first} { _MONTH_NAMES[second]}{shown_year}"
        right = f"{second} {_MONTH_NAMES[first]}{shown_year}"
        label = text.strip()
        return _fail(
            "date",
            "ambiguous_date",
            f"I can't tell whether {label} means {right} or {left}. Which date did you mean?",
        )
    if first > 12:
        month, day = second, first
    else:
        month, day = first, second
    try:
        return date(year, month, day), year_assumed
    except ValueError:
        return _fail("date", "invalid_date", "I can't compute that. That isn't a real calendar date.")


def _parse_iso(text: str) -> date | EverydayResult | None:
    match = _ISO_DATE.fullmatch(text.strip())
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return _fail("date", "invalid_date", "I can't compute that. That isn't a real calendar date.")


def _parse_weekday(text: str, today: date) -> date | None:
    match = _WEEKDAY_DATE.fullmatch(text.strip())
    if match is None:
        return None
    which = (match.group(1) or "").lower()
    target = _WEEKDAYS[match.group(2).lower()]
    delta = (target - today.weekday()) % 7
    if which == "next":
        delta = delta or 7
    return today + timedelta(days=delta)


def parse_date_phrase(text: str, now: datetime) -> tuple[date, bool] | EverydayResult | None:
    """Return (date, year_was_assumed), a clarify/refuse result, or None."""
    cleaned = text.strip().rstrip("?").strip()
    if not cleaned:
        return None
    iso = _parse_iso(cleaned)
    if isinstance(iso, date):
        return iso, False
    if isinstance(iso, EverydayResult):
        return iso
    slash = _parse_slash(cleaned, now)
    if slash is not None:
        return slash
    relative = _parse_relative(cleaned, now)
    if relative is not None:
        return relative, False
    weekday = _parse_weekday(cleaned, now.date())
    if weekday is not None:
        return weekday, False
    named = _parse_named(cleaned, now)
    return named


def _date_like(text: str) -> bool:
    lowered = text.strip().lower()
    if _RELATIVE_DATE.fullmatch(lowered) or _WEEKDAY_DATE.fullmatch(lowered):
        return True
    if _SLASH_DATE.fullmatch(lowered) or _ISO_DATE.fullmatch(lowered):
        return True
    return _month_in_text(lowered) is not None and _day_number_in_text(lowered) is not None


def _try_date(text: str, now: datetime) -> EverydayResult | None:
    between = _DAYS_BETWEEN.match(text.strip())
    if between:
        left = parse_date_phrase(between.group(1), now)
        right = parse_date_phrase(between.group(2), now)
        if isinstance(left, EverydayResult):
            return left
        if isinstance(right, EverydayResult):
            return right
        if left is None or right is None:
            return _fail("date", "unparsable_date", "I can't compute that. I couldn't read both dates.")
        days = (right[0] - left[0]).days
        return _ok(
            "date",
            f"There are {days} days between {_format_civil(left[0])} and {_format_civil(right[0])}.",
        )

    until = _DAYS_UNTIL.match(text.strip())
    question = _DATE_QUESTION.match(text.strip())
    if until:
        phrase = until.group(1)
    elif question:
        phrase = question.group(1).strip()
        if not phrase or phrase.lower() in {"it", "today"}:
            today = now.date()
            zone = getattr(now.tzinfo, "key", None) or "the local time zone"
            return _ok(
                "date",
                f"Today is {today.strftime('%A')}, {_format_civil(today)} ({zone}).",
            )
    else:
        return None

    parsed = parse_date_phrase(phrase, now)
    if isinstance(parsed, EverydayResult):
        return parsed
    if parsed is None:
        if _date_like(phrase) or until:
            return _fail("date", "unparsable_date", "I can't compute that. I couldn't read that date.")
        return None
    day, year_assumed = parsed
    if until:
        delta = (day - now.date()).days
        if delta > 0:
            return _ok("date", f"{_format_civil(day)} is in {delta} days.")
        if delta < 0:
            return _ok("date", f"{_format_civil(day)} was {-delta} days ago.")
        return _ok("date", f"{_format_civil(day)} is today.")
    if _WEEKDAY_DATE.fullmatch(phrase.strip()):
        return _ok("date", f"{day.strftime('%A')} is {_format_civil(day)}.")
    return _ok("date", _date_sentence(day, year_assumed=year_assumed))


# --- time zones (zoneinfo) ------------------------------------------------------

_ZONE_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            ("pacific time", "America/Los_Angeles"),
            ("pacific", "America/Los_Angeles"),
            ("pt", "America/Los_Angeles"),
            ("pst", "America/Los_Angeles"),
            ("pdt", "America/Los_Angeles"),
            ("los angeles", "America/Los_Angeles"),
            ("mountain time", "America/Denver"),
            ("mountain", "America/Denver"),
            ("mt", "America/Denver"),
            ("mst", "America/Denver"),
            ("mdt", "America/Denver"),
            ("denver", "America/Denver"),
            ("central time", "America/Chicago"),
            ("central", "America/Chicago"),
            ("ct", "America/Chicago"),
            ("cdt", "America/Chicago"),
            ("chicago", "America/Chicago"),
            ("eastern time", "America/New_York"),
            ("eastern", "America/New_York"),
            ("et", "America/New_York"),
            ("est", "America/New_York"),
            ("edt", "America/New_York"),
            ("new york", "America/New_York"),
            ("nyc", "America/New_York"),
            ("london", "Europe/London"),
            ("uk", "Europe/London"),
            ("britain", "Europe/London"),
            ("england", "Europe/London"),
            ("paris", "Europe/Paris"),
            ("berlin", "Europe/Berlin"),
            ("tokyo", "Asia/Tokyo"),
            ("japan", "Asia/Tokyo"),
            ("sydney", "Australia/Sydney"),
            ("melbourne", "Australia/Melbourne"),
            ("auckland", "Pacific/Auckland"),
            ("dubai", "Asia/Dubai"),
            ("singapore", "Asia/Singapore"),
            ("hong kong", "Asia/Hong_Kong"),
            ("shanghai", "Asia/Shanghai"),
            ("beijing", "Asia/Shanghai"),
            ("china", "Asia/Shanghai"),
            ("seoul", "Asia/Seoul"),
            ("korea", "Asia/Seoul"),
            ("mumbai", "Asia/Kolkata"),
            ("kolkata", "Asia/Kolkata"),
            ("india", "Asia/Kolkata"),
            ("utc", "UTC"),
            ("gmt", "UTC"),
            ("hawaii", "Pacific/Honolulu"),
            ("hst", "Pacific/Honolulu"),
            ("alaska", "America/Anchorage"),
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)
_AMBIGUOUS_ZONES = {
    "ist": "IST can mean Asia/Kolkata (India), Asia/Jerusalem (Israel), or Europe/Dublin (Ireland).",
    "cst": "CST can mean America/Chicago (US Central) or Asia/Shanghai (China).",
    "bst": "BST can mean Europe/London (British Summer Time) or Asia/Dhaka (Bangladesh).",
}
_CURRENT_TIME = re.compile(
    r"^\s*(?:what(?:'s| is) the time|what time is it)(?: right now| now)?"
    r"(?:\s+in\s+(?P<zone>.+?))?\s*\??\s*$",
    re.IGNORECASE,
)
_TIME_CONVERT = re.compile(
    r"^\s*(?:what time is|convert)\s+(?P<body>.+?)\s*\??\s*$",
    re.IGNORECASE | re.DOTALL,
)
_CLOCK = re.compile(
    r"^(\d{1,2})(?::(\d{2}))?(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?\b",
    re.IGNORECASE,
)


def _zone_key(zone: ZoneInfo) -> str:
    return getattr(zone, "key", None) or str(zone)


def _boundary(text: str, end: int) -> bool:
    return end >= len(text) or not text[end].isalpha()


def resolve_zone_label(label: str) -> ZoneInfo | EverydayResult | None:
    """Map a zone phrase to an IANA zone, or ask when the abbreviation is ambiguous."""
    text = label.strip().rstrip("?.!").strip()
    if not text or len(text) > 80:
        return None
    lowered = text.lower()
    if lowered in _AMBIGUOUS_ZONES and _boundary(lowered, len(lowered)):
        return _fail(
            "timezone",
            "ambiguous_zone",
            f"{_AMBIGUOUS_ZONES[lowered]} Which time zone did you mean?",
        )
    for alias, iana in _ZONE_ALIASES:
        if lowered == alias or (lowered.startswith(alias) and _boundary(lowered, len(alias)) and lowered[len(alias):].strip() == ""):
            try:
                return ZoneInfo(iana)
            except ZoneInfoNotFoundError:
                return None
    if re.fullmatch(r"[A-Za-z]+(?:/[A-Za-z0-9_+\-]+)+", text):
        try:
            return ZoneInfo(text)
        except ZoneInfoNotFoundError:
            return None
    return None


def _consume_zone(text: str) -> tuple[ZoneInfo | EverydayResult, str] | None:
    stripped = text.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    for key, message in _AMBIGUOUS_ZONES.items():
        if lowered == key or lowered.startswith(key + " ") or lowered.startswith(key + ","):
            return (
                _fail(
                    "timezone",
                    "ambiguous_zone",
                    f"{message} Which time zone did you mean?",
                ),
                "",
            )
    for alias, iana in _ZONE_ALIASES:
        if lowered.startswith(alias) and _boundary(lowered, len(alias)):
            rest = stripped[len(alias):]
            if rest[:1].isalpha():
                continue
            try:
                return ZoneInfo(iana), rest
            except ZoneInfoNotFoundError:
                return None
    match = re.match(r"([A-Za-z]+(?:/[A-Za-z0-9_+\-]+)+)", stripped)
    if match:
        try:
            zone = ZoneInfo(match.group(1))
        except ZoneInfoNotFoundError:
            return None
        return zone, stripped[match.end():]
    return None


def _parse_zone_phrase(text: str) -> ZoneInfo | EverydayResult | None:
    consumed = _consume_zone(text)
    if consumed is None:
        return None
    zone, rest = consumed
    if rest.strip():
        return None
    return zone


def system_local_zone() -> ZoneInfo:
    tzinfo = datetime.now().astimezone().tzinfo
    key = getattr(tzinfo, "key", None)
    if isinstance(key, str):
        try:
            return ZoneInfo(key)
        except ZoneInfoNotFoundError:
            pass
    return ZoneInfo("UTC")


def local_zone_for(memory: Any | None) -> ZoneInfo:
    """Preference ``timezone`` when it is an IANA name or a known alias, else the system zone."""
    if memory is not None:
        fact = memory.get_preference("timezone")
        if fact is not None:
            resolved = resolve_zone_label(str(fact.value))
            if isinstance(resolved, ZoneInfo):
                return resolved
    return system_local_zone()


def _format_offset(delta: timedelta | None) -> str:
    total = int((delta or timedelta(0)).total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def _format_clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    suffix = "AM" if moment.hour < 12 else "PM"
    return f"{hour}:{moment.minute:02d} {suffix}"


def _format_zoned(moment: datetime) -> str:
    name = _zone_key(moment.tzinfo) if isinstance(moment.tzinfo, ZoneInfo) else str(moment.tzinfo)
    abbrev = moment.tzname() or ""
    offset = _format_offset(moment.utcoffset())
    detail = f"{abbrev}, {offset}" if abbrev else offset
    return f"{_format_clock(moment)} {name} ({detail})"


def _wall(moment: datetime) -> tuple[int, int, int, int, int, int]:
    return (moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second)


def _localize(naive: datetime, zone: ZoneInfo) -> datetime | EverydayResult:
    first = naive.replace(tzinfo=zone, fold=0)
    second = naive.replace(tzinfo=zone, fold=1)
    back = first.astimezone(ZoneInfo("UTC")).astimezone(zone)
    if _wall(back) != _wall(naive):
        return _fail(
            "timezone",
            "nonexistent_local_time",
            (
                f"I can't compute that. {_format_clock(naive)} does not exist in {_zone_key(zone)} "
                f"on {_format_civil(naive.date())} (clocks spring forward)."
            ),
        )
    if first.utcoffset() != second.utcoffset():
        return _fail(
            "timezone",
            "ambiguous_local_time",
            (
                f"{_format_clock(naive)} on {_format_civil(naive.date())} happens twice in "
                f"{_zone_key(zone)} ({first.tzname()}, {_format_offset(first.utcoffset())} and "
                f"{second.tzname()}, {_format_offset(second.utcoffset())}). Which did you mean?"
            ),
        )
    return first


def _parse_clock(
    text: str, *, allow_bare_hour: bool = False
) -> tuple[datetime, str] | EverydayResult | None:
    match = _CLOCK.match(text.strip())
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    second = int(match.group(3) or 0)
    ampm = (match.group(4) or "").lower().replace(".", "")
    if not ampm and match.group(2) is None and not allow_bare_hour:
        return None
    if minute > 59 or second > 59 or hour > 23:
        return _fail("timezone", "invalid_time", "I can't compute that. That isn't a real time of day.")
    if ampm in {"am", "pm"}:
        if hour < 1 or hour > 12:
            return _fail("timezone", "invalid_time", "I can't compute that. That isn't a real time of day.")
        if ampm == "pm" and hour != 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
    elif hour <= 12 and not (hour == 0 or (match.group(2) and hour > 12)):
        if hour == 0:
            pass
        elif match.group(2) and hour > 12:
            pass
        else:
            # 24-hour times above 12 are unambiguous. 3 and 3:00 are not.
            if hour > 12:
                pass
            else:
                return _fail(
                    "timezone",
                    "ambiguous_clock",
                    f"Did you mean {hour}:{minute:02d} AM or {hour}:{minute:02d} PM?",
                )
    try:
        clock = datetime(2000, 1, 1, hour, minute, second)
    except ValueError:
        return _fail("timezone", "invalid_time", "I can't compute that. That isn't a real time of day.")
    return clock, text.strip()[match.end():]


def _find_destination(rest: str) -> tuple[str, ZoneInfo | EverydayResult, str] | None:
    """Split 'PT on 2 July in London' or 'Pacific to London on 2 July'."""
    lowered = rest.lower()
    for sep in ("in ", "to "):
        if lowered.startswith(sep):
            consumed = _consume_zone(rest[len(sep):])
            if consumed is not None:
                zone, tail = consumed
                return "", zone, tail.strip()
    for sep in (" in ", " to "):
        start = 0
        while True:
            index = lowered.find(sep, start)
            if index < 0:
                break
            consumed = _consume_zone(rest[index + len(sep):])
            if consumed is not None:
                zone, tail = consumed
                return rest[:index].strip(), zone, tail.strip()
            start = index + len(sep)
    return None


def _finish_conversion(
    clock: datetime,
    day: date,
    source: ZoneInfo,
    dest: ZoneInfo,
) -> EverydayResult:
    placed = _localize(datetime.combine(day, clock.time()), source)
    if isinstance(placed, EverydayResult):
        return placed
    converted = placed.astimezone(dest)
    return _ok(
        "timezone",
        (
            f"{_format_zoned(placed)} on {placed.strftime('%A')}, {_format_civil(placed.date())} "
            f"is {_format_zoned(converted)}."
        ),
    )


def _try_timezone(text: str, now: datetime) -> EverydayResult | None:
    current = _CURRENT_TIME.match(text)
    if current:
        zone_text = (current.group("zone") or "").strip()
        if not zone_text:
            zone = now.tzinfo if isinstance(now.tzinfo, ZoneInfo) else system_local_zone()
        else:
            parsed = _parse_zone_phrase(zone_text)
            if isinstance(parsed, EverydayResult):
                return parsed
            if not isinstance(parsed, ZoneInfo):
                return _fail(
                    "timezone",
                    "unknown_zone",
                    f"I can't compute that. I don't know the time zone {zone_text!r}.",
                )
            zone = parsed
        moment = now.astimezone(zone)
        return _ok("timezone", f"It is {_format_zoned(moment)} on {moment.strftime('%A')}, {_format_civil(moment.date())}.")

    convert = _TIME_CONVERT.match(text)
    if convert is None:
        return None
    body = convert.group("body").strip()
    lead = re.match(r"^(?:it|now|right now)\b", body, re.IGNORECASE)
    if lead:
        return _try_timezone(f"what time is it{body[lead.end():]}", now)

    allow_bare = text.lstrip().lower().startswith("what time")
    clock_parsed = _parse_clock(body, allow_bare_hour=allow_bare)
    if clock_parsed is None:
        return None
    if isinstance(clock_parsed, EverydayResult):
        return clock_parsed
    clock, rest = clock_parsed
    found = _find_destination(rest.strip())
    if found is None:
        return None
    left, dest, tail = found
    if isinstance(dest, EverydayResult):
        return dest
    if tail.lower().startswith("on "):
        extra = tail[3:].strip()
        left = f"{left} on {extra}".strip() if left else f"on {extra}"
    rest = left.strip()
    source: ZoneInfo | None = None
    day = now.date()
    year_note = ""
    if re.search(r"\bon\b", rest, re.IGNORECASE):
        before, after = re.split(r"\bon\b", rest, maxsplit=1, flags=re.IGNORECASE)
        before = before.strip()
        after = after.strip()
        if before:
            source_parsed = _parse_zone_phrase(before)
            if isinstance(source_parsed, EverydayResult):
                return source_parsed
            if not isinstance(source_parsed, ZoneInfo):
                return _fail(
                    "timezone",
                    "unknown_zone",
                    f"I can't compute that. I don't know the time zone {before!r}.",
                )
            source = source_parsed
        date_parsed = parse_date_phrase(after, now)
        if isinstance(date_parsed, EverydayResult):
            return date_parsed
        if date_parsed is None:
            # Zone may follow the date: "2 July 2026 PT"
            consumed = _consume_trailing_zone(after)
            if consumed is None:
                return _fail("timezone", "unparsable_date", "I can't compute that. I couldn't read that date.")
            date_text, trailing = consumed
            if isinstance(trailing, EverydayResult):
                return trailing
            date_parsed = parse_date_phrase(date_text, now)
            if isinstance(date_parsed, EverydayResult):
                return date_parsed
            if date_parsed is None:
                return _fail("timezone", "unparsable_date", "I can't compute that. I couldn't read that date.")
            source = trailing
        day, year_assumed = date_parsed
        if year_assumed:
            year_note = f" I used {day.year} because no year was given."
    elif rest:
        source_parsed = _parse_zone_phrase(rest)
        if isinstance(source_parsed, EverydayResult):
            return source_parsed
        if not isinstance(source_parsed, ZoneInfo):
            return _fail(
                "timezone",
                "unknown_zone",
                f"I can't compute that. I don't know the time zone {rest!r}.",
            )
        source = source_parsed
        year_note = f" I used {day.year} because no date was given."
    else:
        year_note = f" I used {day.year} because no date was given."

    if source is None:
        source = now.tzinfo if isinstance(now.tzinfo, ZoneInfo) else system_local_zone()
    result = _finish_conversion(clock, day, source, dest)
    if result.ok and year_note:
        return EverydayResult(reply=result.reply + year_note, kind=result.kind, ok=True, reason=result.reason)
    return result


def _consume_trailing_zone(text: str) -> tuple[str, ZoneInfo | EverydayResult] | None:
    words = text.split()
    for size in range(1, min(4, len(words)) + 1):
        tail = " ".join(words[-size:])
        parsed = _parse_zone_phrase(tail)
        if parsed is None:
            continue
        head = " ".join(words[:-size]).strip()
        if head:
            return head, parsed
    return None


def _leave_to_agent(text: str) -> bool:
    from hearth_nb.turn_policy import (
        _EXACT_REPLY,
        _GREETING_ONLY,
        _MODEL_IDENTITY,
    )

    stripped = text.strip()
    if _EXACT_REPLY.match(stripped) or _MODEL_IDENTITY.match(stripped) or _GREETING_ONLY.match(stripped):
        return True
    if user_message_requests_preference_save(stripped):
        return True
    if user_message_requests_web_research(stripped):
        return True
    if user_message_requests_stub_capability(stripped):
        return True
    if user_message_needs_mac_tools(stripped):
        return True
    if _SAY_IN_LANGUAGE.search(stripped):
        return True
    tail = _TRANSLATION_TAIL.search(stripped)
    if tail:
        # In an explicit clock conversion, "in London" is a destination, not
        # a requested reply language. Preserve every other translation guard.
        phrase = tail.group().strip().rstrip("?").strip()
        preposition, destination = phrase.split(maxsplit=1)
        conversion = _TIME_CONVERT.match(stripped)
        if not (
            preposition.lower() == "in"
            and conversion is not None
            and _CLOCK.match(conversion.group("body"))
            and _parse_zone_phrase(destination) is not None
        ):
            return True
    return False


def resolve_everyday(text: str, *, now: datetime) -> EverydayResult | None:
    """Return a computed reply, a clarify/refuse reply, or None when this is not an everyday intent.

    The function is pure: it does not read or write the database, the network, or the disk.
    """
    stripped = text.strip()
    if not stripped or _leave_to_agent(stripped):
        return None
    if now.tzinfo is None or not isinstance(now.tzinfo, ZoneInfo):
        now = now.replace(tzinfo=ZoneInfo("UTC"))
    for handler in (_try_timezone, _try_unit, _try_date, _try_math):
        result = handler(stripped, now)
        if result is not None:
            return result
    return None
