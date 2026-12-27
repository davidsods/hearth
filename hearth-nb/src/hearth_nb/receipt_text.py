"""Read the shop, item, price, date, warranty and return days out of a receipt's text (HEA-540).

Code does this, not the model, and the text is untrusted: it only ever fills in fields the person sees before saying yes.
Anything unclear is left out rather than guessed.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from hearth_nb.bills_ledger import _NUMBERS
from hearth_nb.everyday import _MONTHS

_MONTH = r"(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\b\.?"
DATE = (
    rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?:,?\s+\d{{4}}\b)?|\d{{1,2}}(?:st|nd|rd|th)?[\s-]+(?:of\s+)?{_MONTH}(?:,?[\s-]+\d{{4}}\b)?"
    r"|(?<![\d/.-])\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})(?![\d/])|(?<![\d/.-])\d{1,2}(?P<mark>[.-])\d{1,2}(?P=mark)\d{4}(?!\d))"
)
_DATE_RE = re.compile(DATE, re.I)
_COUNT = r"(?P<count>\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|twelve)"
_UNIT = r"(?P<unit>year|yr|month|mo|day)s?\b"
_WARRANTY_WORD = r"(?:warrant(?:y|ies)|guarantee|coverage)"
_LENGTH = (
    re.compile(rf"\b{_COUNT}[\s-]*{_UNIT}['’]?\.?[\s-]+(?:(?:of|limited|full|parts|and|labor|manufacturer['’]?s?|extended|standard|international)\s+)*{_WARRANTY_WORD}\b", re.I),
    re.compile(rf"\b{_WARRANTY_WORD}\s*(?:period|length|term|lasts?|is|of|for|to|:|-|\()*\s*{_COUNT}[\s-]*{_UNIT}", re.I),
)
_COVERED_UNTIL = re.compile(rf"\b{_WARRANTY_WORD}\b[^\n;]{{0,20}}?\b(?:until|through|thru|to|expires?|expiry|ends?|valid\s+(?:until|through))\b(?:\s+(?:date|on))?\s*:?\s*(?P<date>{DATE})", re.I)
_RETURN_DAYS = (
    re.compile(rf"\b{_COUNT}[\s-]*{_UNIT}['’]?\s+(?:(?:free|easy|money[\s-]back)\s+)*(?:returns?|refunds?|exchanges?|to\s+return)\b", re.I),
    re.compile(rf"\b(?:returns?|refunds?|returned|returnable|exchanges?)\b[^.\n;]{{0,60}}?\b(?:within|in|for|up\s+to|window|:)\s*(?:the\s+first\s+)?{_COUNT}[\s-]*{_UNIT}", re.I),
    re.compile(rf"\bwithin\s+{_COUNT}[\s-]*{_UNIT}[^.\n;]{{0,60}}?\b(?:returns?|refunds?|exchanges?)\b", re.I),
)
_RETURN_BY = re.compile(rf"\breturn(?:s|ed|able)?\b[^\n;]{{0,30}}?\b(?:by|until|through|thru|before|ends?|closes?)\b(?:\s+on)?\s*:?\s*(?P<date>{DATE})", re.I)

_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP"}
_CODES = r"USD|EUR|GBP|CAD|AUD"
_AMOUNT = re.compile(rf"(?<![\w.,/-])(?P<minus>-\s?)?(?P<symbol>US\$|[$€£])?\s?(?P<number>\d{{1,3}}(?:,\d{{3}})+\.\d{{2}}|\d{{1,7}}\.\d{{2}})(?![\d.,]*\d|\s*%)(?:\s?(?P<code>{_CODES})\b)?", re.I)
_TOTAL = re.compile(r"^\W*(?:grand\s+total|order\s+total|total\s+(?:amount|paid|charged|due)|total|amount\s+(?:paid|charged|due)|you\s+paid)\b", re.I)
_NOT_AN_ITEM = re.compile(
    r"\b(?:sub\s*-?total|total|tax|lax|vat|gst|hst|shipping|delivery|handling|discount|coupon|savings?|saved|promo\w*|tip|gratuity|cash|change|balance|tendered|amount|paid|payment|visa|master\s?card|amex|debit|credit"
    r"|card|deposit|refund|warranty|guarantee|returns?|receipt|fee|points|rewards|unit\s+price|price|qty|quantity|description)\b", re.I)
_CASH = re.compile(r"\b(?:cash|change|tendered)\b", re.I)
_SUBTOTAL = re.compile(r"\bsub\s*-?total\b", re.I)
_NO_PRICE = re.compile(r"\b(?:warrant(?:y|ies)|guarantee|returns?|refunds?|exchanges?|receipt|invoice|thank|visit|welcome|www|http|tel|phone|cashier|policy)\b|@|\.com\b", re.I)
_NOT_THE_DAY = re.compile(r"\b(?:deliver\w*|ship\w*|arriv\w*|return\w*|warranty|guarantee|expir\w*|due|valid|until|exp|estimated|birth)\b", re.I)
_THE_DAY = re.compile(r"\b(?:purchased?|order(?:ed)?|invoice|transaction|sale|receipt|issued|bought|paid)\b", re.I)
_SHOP = re.compile(r"^\W*(?:sold\s+by|seller|merchant|store|vendor|retailer|shop)\s*:\s*(?P<name>\S.{1,58})$", re.I)
_NOT_A_SHOP = re.compile(
    r"\b(?:receipt|invoice|order|thank|welcome|date|page|customer|bill\s+to|ship\s+to|sold\s+to|tel|phone|fax|street|avenue|cashier|register|www|http|summary|confirmation|details|tax|copy|hello|hi|dear)\b|^store\s*#?\d*$|@|\d{3}", re.I)
_WORD = re.compile(r"[^\W\d_]{2,}")


@dataclass
class Receipt:
    shop: str = ""
    items: list[tuple[str, Decimal]] = field(default_factory=list)
    total: Decimal | None = None
    currency: str = ""
    bought_on: date | None = None
    warranty: tuple[int, str] | None = None  # (2, "year")
    covered_until: date | None = None
    return_days: tuple[int, str] | None = None
    return_by: date | None = None
    unclear: list[str] = field(default_factory=list)


def later(start: date, count: int, unit: str) -> date:
    """The day this long after ``start``; the 31st becomes the last day of a shorter month."""
    if unit == "day":
        return start + timedelta(days=count)
    months = start.month - 1 + count * (12 if unit == "year" else 1)
    year, month = start.year + months // 12, months % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def clean(text: str, limit: int = 60) -> str:
    """One plain line, safe to show and to store."""
    text = " ".join("".join(char if char.isprintable() else " " for char in text).split()).strip(" .,;:*|_-–—·•#`\"“”")
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")


def read_day(words: str, *, day_first: bool, today: date, future: bool = False) -> date | None:
    """The day these words mean. Without a year, the nearest one in the past (or the future)."""
    words = words.strip().casefold()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", words):
            return date.fromisoformat(words)
        if match := re.fullmatch(r"(\d{1,2})([/.-])(\d{1,2})\2(\d{2,4})", words):
            first, second, year = int(match[1]), int(match[3]), int(match[4])
            swap = first > 12 or (second <= 12 and (day_first or match[2] == "."))
            return date(year + (2000 if year < 100 else 0), *((second, first) if swap else (first, second)))
        month = next(_MONTHS[word] for word in re.findall(r"[a-z]+", words) if word in _MONTHS)
        numbers = [int(number) for number in re.findall(r"\d+", words)]
        if len(numbers) > 1:
            return date(numbers[1], month, numbers[0])
        for year in range(today.year, today.year + (9 if future else -9), 1 if future else -1):  # February 29 can be years away
            if numbers[0] <= calendar.monthrange(year, month)[1] and (date(year, month, numbers[0]) >= today if future else date(year, month, numbers[0]) <= today):
                return date(year, month, numbers[0])
    except (ValueError, StopIteration, IndexError):
        pass
    return None


def _length(match: re.Match[str]) -> tuple[int, str] | None:
    count = _NUMBERS.get(match["count"].casefold()) or int(match["count"])
    unit = {"yr": "year", "mo": "month"}.get(match["unit"].casefold(), match["unit"].casefold())
    if not count:
        return None
    return (count // 12, "year") if unit == "month" and count % 12 == 0 else (count, unit) if count <= (99 if unit == "year" else 999) else None


def _lengths(patterns: tuple[re.Pattern[str], ...], text: str) -> set[tuple[int, str]]:
    return {length for pattern in patterns for match in pattern.finditer(text) if (length := _length(match))}


def cover(text: str, *, day_first: bool, today: date) -> dict[str, object]:
    """Warranty and return days, from a receipt or from the person's own words."""
    found: dict[str, object] = {}
    unclear: list[str] = []
    for label, until, patterns, until_key, length_key in (("warranty", _COVERED_UNTIL, _LENGTH, "covered_until", "warranty"), ("return window", _RETURN_BY, _RETURN_DAYS, "return_by", "return_days")):
        days = {day for match in until.finditer(text) if (day := read_day(match["date"], day_first=day_first, today=today, future=True))}
        lengths = _lengths(patterns, text)
        if len(days) == 1:
            found[until_key] = days.pop()
        elif len(days) > 1 or len(lengths) > 1:
            unclear.append(f"It names more than one {label}, so I left that out.")
        elif lengths:
            found[length_key] = lengths.pop()
    return {**found, "unclear": unclear}


def _amounts(line: str) -> list[re.Match[str]]:
    return list(_AMOUNT.finditer(line))


def _value(match: re.Match[str]) -> Decimal:
    return Decimal(match["number"].replace(",", ""))


def _is_price(line: str) -> bool:
    return len(_amounts(line)) == 1 and not _WORD.search(_AMOUNT.sub("", line))


def _matched(before: list[str], prices: list[str], after: list[str]) -> list[str]:
    """Names joined to the price or column of prices that came out below them, or nothing when they don't clearly line up."""
    def usable(names: list[str]) -> list[str]:
        return [name for name in names if _WORD.search(name) and not _NO_PRICE.search(name) and not _DATE_RE.search(name)]

    names, count = usable(before), len(prices)
    if count == 1:
        last = before[-1:]
        clear = last and usable(last) and (_TOTAL.match(last[0]) or not any(_TOTAL.match(name) for name in names))
        return [f"{last[0]} {prices[0]}"] if clear else []
    found = [_amounts(price)[0] for price in prices]
    values = [-_value(match) if match["minus"] else _value(match) for match in found]
    # Sometimes the last name comes out after the prices, so the sum is tried with those too.
    whole = names + usable(after)
    for start in range(len(whole) - count, -1, -1):
        block = whole[start:start + count]
        total = next((index for index, name in enumerate(block) if _TOTAL.match(name)), 0)
        if total and sum(value for name, value in zip(block[:total], values, strict=False) if not _SUBTOTAL.search(name)) == values[total]:
            return [f"{name} {price}" for name, price in zip(block, prices, strict=True)]
    if not any(_TOTAL.match(name) for name in whole):
        return [f"{name} {price}" for name, price in zip(names, prices, strict=True)] if len(names) == count else []
    # A tip or a discount keeps the sum from working out. The total is then the highest price, unless cash was handed over.
    if count < 3 or any(_CASH.search(name) for name in whole):
        return []
    starts = [start for start in range(len(names) - count + 1) if any(_TOTAL.match(name) and value == max(values) for name, value in zip(names[start:start + count], values, strict=True))]
    return [f"{name} {price}" for name, price in zip(names[starts[0]:], prices, strict=False)] if len(starts) == 1 else []


def _pair_up(lines: list[str]) -> list[str]:
    """Every line with a price, its name on the same line."""
    joined: list[str] = []
    names: list[str] = []
    index = 0
    while index < len(lines):
        if not _amounts(lines[index]):
            names.append(lines[index])
            index += 1
            continue
        end = index
        while end < len(lines) and _is_price(lines[end]):
            end += 1
        if end > index:
            after: list[str] = []
            while end + len(after) < len(lines) and len(after) < 6 and not _amounts(lines[end + len(after)]):
                after.append(lines[end + len(after)])
            joined += _matched(names[-60:], lines[index:end][:60], after)
        else:
            joined.append(lines[index])
            end = index + 1
        names, index = [], end
    return joined


def _is_shop(line: str) -> bool:
    return bool(len(re.findall(r"[^\W\d_]", line)) > 2 and not _NOT_A_SHOP.search(line) and not _NOT_AN_ITEM.search(line) and not _amounts(line) and not _DATE_RE.search(line))


def read(text: str, today: date) -> Receipt:
    """Every field the text states clearly."""
    lines = [line for raw in text.splitlines()[:400] if (line := " ".join(raw.split())[:200])]
    whole = "\n".join(lines)
    money = [match for line in lines for match in _amounts(line)]
    currencies = {_SYMBOLS.get((match["symbol"] or "").upper()) or (match["code"] or "").upper() for match in money} - {""}
    receipt = Receipt(currency=currencies.pop() if len(currencies) == 1 else "")
    day_first = receipt.currency in {"EUR", "GBP", "AUD"}

    totals: list[Decimal] = []
    named = next((match["name"] for line in lines if (match := _SHOP.match(line))), "")
    heading = next((index for index, line in enumerate(lines[:6]) if _is_shop(line) and not (index + 1 < len(lines) and _is_price(lines[index + 1]))), None)
    for line in _pair_up([line for index, line in enumerate(lines) if index != heading]):
        found = _amounts(line)
        if not found:
            continue
        if _TOTAL.match(line):
            totals.append(_value(found[-1]))
            continue
        name = clean(re.sub(r"(?i)^\W*(?:qty\W*\d{1,3}\s+|\d{1,3}\s*[x×]\s+|\d{1,2}\s+(?=[A-Za-z]))|\s[x×]?\d{1,2}\s*[@x×]?\s*$", "", line[: found[0].start()]))
        if name and _WORD.search(name) and not found[-1]["minus"] and not _NOT_AN_ITEM.search(name) and not _DATE_RE.search(name):
            receipt.items.append((name, _value(found[-1])))
    if totals:
        receipt.total = max(totals)

    labelled, plain = [], []
    for index, line in enumerate(lines):
        for match in _DATE_RE.finditer(line):
            around = line if _WORD.search(_DATE_RE.sub("", line)) or not index else f"{lines[index - 1]} {line}"
            day = read_day(match[0], day_first=day_first, today=today)
            if day and day <= today and day.year > 1990 and not _NOT_THE_DAY.search(around):
                (labelled if _THE_DAY.search(around) else plain).append(day)
    days = set(labelled) or set(plain)
    if len(days) == 1:
        receipt.bought_on = days.pop()

    receipt.shop = clean(named or (lines[heading] if heading is not None else ""), 40)
    for key, value in cover(whole, day_first=day_first, today=today).items():
        setattr(receipt, key, value)
    return receipt
