"""Value checks on the data inside an outside file: tables, totals, cut-off json and calendar times.

Pure functions, no I/O. The parser and the triage call them; each finding is a plain sentence that starts with
where it is ("row 4 ...", "$.items[2].year ..."), so the report can point at the row. Every check is bounded:
at most MAX_COLUMNS columns and MAX_CELLS values per table, whatever the file holds, and what a bound leaves out
is said in one line (skipped_note) that the report lists as not checked.

What is checked, on CSV rows and json arrays of records alike:
- time that goes backwards, within one id when there is an id column, else across the file (only in a file
  that is mostly in time order: one that is not ordered at all is not a time series);
- sentinel readings (9999, -99999 and the like) in a numeric column where the other values are far smaller;
- a percent or humidity column outside 0 to 100;
- a unit column whose value differs from the rest, and a value that only fits the rest in another unit;
- a letter inside a number field (a count typed 1l5, with the letter l for a one);
- an empty value in an id column, and (json) the same id twice, unless the rows have different times;
- a date implausibly far in the future (more than two years after today).
Totals: a closing total row against the rows above it, unit price times quantity against a line total, and a
stated subtotal plus tax against a stated total. A stated total is never taken as fact: both numbers are given.
"""
from __future__ import annotations

import json
import re
import statistics
from functools import lru_cache
from itertools import islice
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

MAX_RECORDS = 5000
MAX_NUMBERS = 500
MAX_FINDINGS = 40
MAX_COLUMNS = 60          # the json path caps its columns the same way
MAX_CELLS = 30_000        # values read per table for the column checks
FUTURE_DAYS = 730
TOLERANCE = 0.01
TODAY: Callable[[], date] = date.today  # the clock for "far in the future"; tests set their own

ID_COLUMN = re.compile(r"^(?:id|uuid|guid|key)$|[_\s-]id$|^id[_\s-]", re.I)
TIME_COLUMN = re.compile(r"(?:^|[_\s-])(?:time|timestamp|datetime|date|ts|when)(?:$|[_\s-])|_at$|^(?:date|time)", re.I)
YEAR_COLUMN = re.compile(r"(?:^|[_\s-])(?:year|yr)(?:$|[_\s-])", re.I)
PERCENT_COLUMN = re.compile(r"percent|pct|%|humidity|(?:^|[_\s-])rh(?:$|[_\s-])", re.I)
UNIT_COLUMN = re.compile(r"^(?:units?|uom|unit[_ ]of[_ ]measure|scale)$|[_\s-]units?$", re.I)
TEMP_COLUMN = re.compile(r"temp|celsius|fahrenheit|°", re.I)
UNIT_IN_HEADER = re.compile(r"(?:^|[_\s(\[-])(?:ms|millis\w*|secs?|seconds|kg|grams?|km|mm|cm|kb|mb|gb|bytes|kw|ml)"
                            r"(?:$|[_\s)\]-])", re.I)
FUTURE_OK = re.compile(r"due|expir|valid|until|end|deadline|renew|next|schedul|plan|matur|forecast|target", re.I)
SENTINEL = re.compile(r"^-?9{4,}(?:\.0+|\.9+)?$")
TOTAL_LABEL = re.compile(r"^(?:total|totals|sum|grand total)$", re.I)

PRICE_HEAD = re.compile(r"unit ?price|unit ?cost|^price|price per|^rate$|^each$|^cost$", re.I)
QTY_HEAD = re.compile(r"^qty\.?$|quantit|^units$|^count$|^no\.?$|^pcs$|^amount ordered$", re.I)
LINE_TOTAL_HEAD = re.compile(r"line ?total|^total|^amount$|^subtotal$|^sum$|^net$", re.I)


# ---- reading values -----------------------------------------------------------------------------------------
def number(v: Any) -> float | None:
    """A plain number, a json number, or a money amount ("$7.15", "-1,050.00", "10,50"); else None."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    s = re.sub(r"^[£$€¥]|^(?:gbp|usd|eur)\s*|\s*(?:gbp|usd|eur)$|[£$€¥]$", "", s, flags=re.I).strip()
    if re.fullmatch(r"-?\d+,\d{1,2}", s):
        s = s.replace(",", ".")
    s = s.replace(",", "")
    if not re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", s):
        return None
    return float(s)


def moment(v: Any) -> datetime | None:
    """A date or a date and time, as naive UTC; None when it is not one."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}|^\d{1,2}[./]\d{1,2}[./]\d{4}$", s):
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%d.%m.%Y", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None
    if d.tzinfo is not None:
        d = d.astimezone(timezone.utc).replace(tzinfo=None)
    return d


def show(v: Any, limit: int = 40) -> str:
    s = re.sub(r"\s+", " ", str(v)).strip()
    return s if len(s) <= limit else s[: limit - 3] + "..."


def fmt(x: float) -> str:
    return f"{x:.2f}"


# ---- tables -------------------------------------------------------------------------------------------------
Record = tuple[str, dict]   # (label, {column: value}); label is "row 4" or "$.items[3]"


def _where(label: str, col: str, json_style: bool) -> str:
    """Where a value is: "$.items[3].year" in json, "row 4 temp" in a CSV (the report finds the row by its start)."""
    return f"{label}.{col}" if json_style else f"{label} {show(col)}"


def _id_column(columns: list[str]) -> str | None:
    """The table's own id: a column named id (or uuid, guid, key), else the first column when it is id-like.
    A foreign key further along (order_id in a list of payments) is not the row's id."""
    exact = next((c for c in columns if re.fullmatch(r"id|uuid|guid|key", c.strip(), re.I)), None)
    if exact:
        return exact
    return columns[0] if columns and ID_COLUMN.search(columns[0].strip()) else None


def _time_column(columns: list[str], records: list[Record]) -> str | None:
    for c in columns:
        if not TIME_COLUMN.search(c.strip()):
            continue
        vals = [r[c] for _, r in records if str(r.get(c, "")).strip()]
        if vals and sum(1 for v in vals if moment(v)) >= 0.8 * len(vals):
            return c
    return None


def rows_read(n_columns: int) -> int:
    """How many records the column checks read in a table this wide: about MAX_CELLS values in all."""
    return max(2, min(MAX_RECORDS, MAX_CELLS // max(1, min(n_columns, MAX_COLUMNS))))


def skipped_note(n_columns: int, n_rows: int) -> str | None:
    """One line on what the bounds left out of the value checks, or None when the whole table was read."""
    cols = min(n_columns, MAX_COLUMNS)
    rows = min(n_rows, rows_read(n_columns))
    parts = []
    if n_columns > cols:
        parts.append(f"the first {cols} of {n_columns} columns")
    if n_rows > rows:
        parts.append(f"the first {rows} of {n_rows} rows")
    return f"value checks read only {' and '.join(parts)}" if parts else None


def check_records(records: list[Record], columns: list[str], *, json_style: bool = False,
                  today: date | None = None, check_duplicates: bool = False) -> list[str]:
    """Every value check on one table. `records` are (label, {column: value}); CSV values are strings.
    At most MAX_COLUMNS columns and about MAX_CELLS values are read, so a wide table costs what a narrow one does;
    skipped_note says what that leaves out."""
    columns = columns[:MAX_COLUMNS]
    records = records[:rows_read(len(columns))]
    today = today or TODAY()
    out: list[str] = []
    if len(records) < 2:
        return out
    id_col = _id_column(columns)
    time_col = _time_column(columns, records)
    if id_col:
        out += _empty_ids(records, id_col, json_style)
        if check_duplicates:
            out += _duplicates(records, id_col, time_col, json_style)
    if time_col:
        out += _backwards(records, time_col, id_col, json_style)
    unit_col = next((c for c in columns if UNIT_COLUMN.search(c.strip())), None)
    if unit_col:
        out += _odd_units(records, unit_col, json_style)
    temp_units = unit_col is not None and {str(r.get(unit_col, "")).strip().casefold().lstrip("°")
                                           for _, r in records} <= {"c", "f", "celsius", "fahrenheit", ""}
    for k, c in enumerate(columns):
        if c in (id_col, time_col, unit_col):
            continue
        beside_unit = temp_units and k + 1 < len(columns) and columns[k + 1] == unit_col
        scale = "temperature" if beside_unit or TEMP_COLUMN.search(c) else "metric" if UNIT_IN_HEADER.search(c) else ""
        out += _numeric_column(records, c, json_style, scale)
    out += _future(records, columns, today, json_style)
    return out[:MAX_FINDINGS]


def _empty_ids(records: list[Record], col: str, js: bool) -> list[str]:
    """Rows with no value in the id column. A column that is empty in more than half of its rows is optional,
    not an id the rows depend on, and is left alone."""
    empty = [label for label, r in records if col in r and (r[col] is None or str(r[col]).strip() == "")
             and not _is_total_row(r)]
    present = sum(1 for _, r in records if col in r)
    if not present or len(empty) * 2 > present:
        return []
    return [f"{_where(label, col, js)} is empty: no value in an id column" for label in empty]


@lru_cache(maxsize=4096)
def _total_label(v: str) -> bool:
    return bool(TOTAL_LABEL.match(v.strip()))


def _is_total_row(r: dict) -> bool:
    """A closing row: its label ("Total", "Sum") sits in one of its first three cells."""
    return any(isinstance(v, str) and _total_label(v[:20]) for v in islice(r.values(), 3))


def _duplicates(records: list[Record], col: str, time_col: str | None, js: bool) -> list[str]:
    """The same id twice is a duplicate only when the rows also share their time (a time series repeats ids)."""
    seen: dict[tuple, str] = {}
    out = []
    for label, r in records:
        v = r.get(col)
        if v is None or str(v).strip() == "":
            continue
        key = (str(v).strip(), str(r.get(time_col, "")).strip() if time_col else "")
        if key in seen:
            out.append(f"{_where(label, col, js)} repeats id {show(v)} (first seen at {seen[key]})")
        else:
            seen[key] = label
    return out


def _backwards(records: list[Record], col: str, id_col: str | None, js: bool) -> list[str]:
    last: dict[str, tuple[datetime, str, Any]] = {}
    steps, back = 0, []
    for label, r in records:
        t = moment(r.get(col))
        if t is None:
            continue
        group = str(r.get(id_col, "")).strip() if id_col else ""
        if id_col and not group:
            continue  # no id: not part of any one series
        if group in last:
            steps += 1
            prev_t, prev_label, prev_v = last[group]
            if t < prev_t:
                same = f" (same {show(id_col)} {show(group)})" if id_col else ""
                back.append(f"{_where(label, col, js)} {show(r.get(col))} is earlier than {show(prev_v)} at "
                            f"{prev_label}{same}: time goes backwards")
        last[group] = (t, label, r.get(col))
    if steps < 3 or len(back) * 3 > steps:
        return []  # too short to tell, or not kept in time order at all
    return back


def _odd_units(records: list[Record], col: str, js: bool) -> list[str]:
    vals = [(label, str(r.get(col, "")).strip()) for label, r in records if str(r.get(col, "")).strip()]
    if len(vals) < 3:
        return []
    counts: dict[str, int] = {}
    for _, v in vals:
        counts[v.casefold()] = counts.get(v.casefold(), 0) + 1
    top = max(counts, key=lambda k: counts[k])
    if counts[top] < 0.6 * len(vals) or len(counts) == 1:
        return []
    shown = next(v for _, v in vals if v.casefold() == top)
    return [f"{_where(label, col, js)} {show(v)} differs from the rest of the column ({show(shown)} in "
            f"{counts[top]} of {len(vals)} rows)" for label, v in vals if v.casefold() != top]


def _numeric_column(records: list[Record], col: str, js: bool, scale: str) -> list[str]:
    """Checks on one column, each pass linear or one sort: sentinels, percent range, letters, another unit."""
    raw = [(label, r[col], _is_total_row(r)) for label, r in records
           if col in r and r[col] is not None and str(r[col]).strip() != ""]
    nums = [(label, v, number(v), total) for label, v, total in raw]  # bounded by the table's MAX_CELLS
    good = [(label, v, x) for label, v, x, total in nums if x is not None and not total]
    if len(good) < 2 or len(good) < 0.6 * len(nums):
        return []
    out = []
    plain = sorted(x for _, v, x in good if not SENTINEL.match(str(v).strip()))
    if not YEAR_COLUMN.search(col) and plain:
        typical = statistics.median(plain)
        size = statistics.median(sorted(abs(x) for x in plain))
        for label, v, x in good:
            if SENTINEL.match(str(v).strip()) and size * 10 < abs(x):
                out.append(f"{_where(label, col, js)} {show(v)} looks like a sentinel (a fill value for a missing "
                           f"or failed reading), not a reading: the rest of {show(col)} is around {typical:g}")
    if PERCENT_COLUMN.search(col):
        out += [f"{_where(label, col, js)} {show(v)} is outside 0 to 100 for a percent column"
                for label, v, x in good if not 0 <= x <= 100]
    for label, v, x, _total in nums:
        if x is None and isinstance(v, str) and re.search(r"\d", v) and re.search(r"[A-Za-z]", v) and len(v) <= 24:
            fixed = number(v.translate(str.maketrans("OoIl", "0011")))
            hint = f" (it reads as {fixed:g} with a letter typed for a digit)" if fixed is not None else ""
            out.append(f"{_where(label, col, js)} {show(v)!r} is not a number: a letter inside a number field{hint}")
    if scale:
        out += _other_unit(good, plain, col, js, scale)
    return out


def _other_unit(good: list, plain: list[float], col: str, js: bool, scale: str) -> list[str]:
    """A value far outside its column that fits the column once converted. Only for a column with a unit:
    temperature (Fahrenheit and Celsius) or a unit in its name (a thousand times or a thousandth)."""
    if len(plain) < 5:
        return []
    med = statistics.median(plain)
    out = []
    for label, v, x in good:
        if SENTINEL.match(str(v).strip()):
            continue
        lo = plain[1] if x == plain[0] else plain[0]      # the range of the column without this value
        hi = plain[-2] if x == plain[-1] else plain[-1]
        spread = max(hi - lo, abs(med) * 0.1, 1e-9)
        if lo - 3 * spread <= x <= hi + 3 * spread:
            continue
        if scale == "temperature":
            tries = [((x - 32) * 5 / 9, "as Fahrenheit it is {y:.1f} in Celsius"),
                     (x * 9 / 5 + 32, "as Celsius it is {y:.1f} in Fahrenheit")]
        else:
            tries = [(x / 1000, "a thousandth of it ({y:g}) fits, as if given in a smaller unit"),
                     (x * 1000, "a thousand times it ({y:g}) fits, as if given in a larger unit")]
        for y, words in tries:
            if lo - spread * 0.5 <= y <= hi + spread * 0.5:
                out.append(f"{_where(label, col, js)} {show(v)} is far from the rest of {show(col)} "
                           f"({lo:g} to {hi:g}) and only makes sense in another unit: {words.format(y=y)}")
                break
    return out


def _future(records: list[Record], columns: list[str], today: date, js: bool) -> list[str]:
    out = []
    limit = today + timedelta(days=FUTURE_DAYS)
    for c in columns:
        if FUTURE_OK.search(c):
            continue
        for label, r in records:
            v = r.get(c)
            if YEAR_COLUMN.search(c):
                y = number(v)
                if y is not None and y == int(y) and 1000 <= y <= 9999 and y > limit.year:
                    out.append(f"{_where(label, c, js)} {int(y)} is more than two years after today "
                               f"({today.isoformat()}): implausibly far in the future")
                continue
            m = moment(v)
            if m is not None and m.date() > limit:
                out.append(f"{_where(label, c, js)} {show(v)} is more than two years after today "
                           f"({today.isoformat()}): implausibly far in the future")
    return out


def json_tables(root: Any, limit: int = 20) -> list[tuple[str, list[Record], list[str]]]:
    """Arrays of objects anywhere in a plain json value (dicts and lists): (path, records, columns)."""
    found = []
    stack: list[tuple[Any, str]] = [(root, "$")]
    seen = 0
    while stack and len(found) < limit and seen < 100_000:
        node, path = stack.pop()
        seen += 1
        if isinstance(node, dict):
            for k, v in reversed(list(node.items())):
                stack.append((v, f"{path}.{k}"))
        elif isinstance(node, list):
            dicts = [x for x in node if isinstance(x, dict)]
            if len(dicts) >= 2 and len(dicts) >= 0.8 * len(node):
                recs = [(f"{path}[{i}]", x) for i, x in enumerate(node) if isinstance(x, dict)]
                cols: list[str] = []
                for _, x in recs[:MAX_RECORDS]:
                    cols += [str(k) for k in x if str(k) not in cols and not isinstance(x[k], (dict, list))]
                found.append((path, recs, cols[:60]))
            for i in range(len(node) - 1, -1, -1):
                stack.append((node[i], f"{path}[{i}]"))
    return found


# ---- totals -------------------------------------------------------------------------------------------------
def closing_total(header: list[str], rows: list[tuple[int, list[str]]], skip: Iterable[int] = ()) -> list[str]:
    """A row labelled total (in its first cell) against the sum of the rows above it, in every numeric column."""
    out: list[str] = []
    sums: dict[int, float] = {}
    left_out: dict[int, list[int]] = {}
    skip = set(skip)
    rows = rows[:MAX_RECORDS]
    numeric = {i for i in range(len(header)) if any(i < len(r) and number(r[i]) is not None for _, r in rows[:50])}
    for n, row in rows:
        first = row[0].strip() if row else ""
        if TOTAL_LABEL.match(first):
            for i, cell in enumerate(row[: len(header)]):
                v = number(cell)
                if i == 0 or i in skip or v is None or i not in sums:
                    continue
                if abs(v - sums[i]) > TOLERANCE + 1e-9:
                    miss = left_out.get(i, [])
                    note = (f"; row{'s' if len(miss) > 1 else ''} {', '.join(map(str, miss[:5]))} left out of the sum "
                            f"(no number there)") if miss else ""
                    out.append(f"row {n} total {cell.strip()} does not equal the sum {fmt(sums[i])} of the rows above "
                               f"in column {show(header[i])}: stated {cell.strip()}, recomputed {fmt(sums[i])}{note}")
            continue
        for i, cell in enumerate(header):
            v = number(row[i]) if i < len(row) else None
            if v is not None:
                sums[i] = sums.get(i, 0.0) + v
            elif i in numeric:
                left_out.setdefault(i, []).append(n)
    return out


def line_totals(header: list[str], rows: list[tuple[str, list[str]]]) -> list[str]:
    """Unit price times quantity against the line total, in a table with those three columns."""
    h = [c.strip() for c in header]
    total_i = next((i for i, c in enumerate(h) if LINE_TOTAL_HEAD.search(c)), None)
    price_i = next((i for i, c in enumerate(h) if PRICE_HEAD.search(c) and i != total_i), None)
    qty_i = next((i for i, c in enumerate(h) if QTY_HEAD.search(c) and i not in (total_i, price_i)), None)
    if None in (total_i, price_i, qty_i):
        return []
    out = []
    for label, row in rows[:MAX_RECORDS]:
        if max(total_i, price_i, qty_i) >= len(row):
            continue
        p, q, t = number(row[price_i]), number(row[qty_i]), number(row[total_i])
        if None in (p, q, t):
            continue
        if abs(p * q - t) > TOLERANCE + 1e-9:
            out.append(f"{label}: {show(h[price_i])} {show(row[price_i])} times {show(h[qty_i])} {show(row[qty_i])} "
                       f"is {fmt(p * q)}, but the {show(h[total_i])} says {show(row[total_i])}: stated "
                       f"{fmt(t)}, recomputed {fmt(p * q)}")
    return out


_AMOUNT = r"(-?\s?[£$€¥]?\s?-?\d[\d,]*(?:\.\d+)?)(?!\d|[.,]\d|\s?%)"
_SUBTOTAL = re.compile(r"\bsub-?\s?total\b[^\d\n£$€¥-]{0,60}" + _AMOUNT, re.I)
_ADDS = re.compile(r"\b(vat|tax|gst|hst|sales tax|delivery|shipping|postage|service charge|fees?|tip|surcharge)\b"
                   r"(?:[^\d\n£$€¥-]{0,40}\d+(?:\.\d+)?\s?%)?[^\d\n£$€¥-]{0,60}" + _AMOUNT, re.I)
_LESS = re.compile(r"\b(discount|credit|rebate|voucher)\b(?:[^\d\n£$€¥-]{0,40}\d+(?:\.\d+)?\s?%)?[^\d\n£$€¥-]{0,60}"
                   + _AMOUNT, re.I)
_TOTAL = re.compile(r"(?<!sub)(?<!sub-)(?<!sub )\b(?:grand total|total (?:due|amount|payable|to pay|incl\w*)|total"
                    r"|amount (?:due|payable))\b[^\d\n£$€¥-]{0,60}" + _AMOUNT, re.I)


_INCLUDED = re.compile(r"\bincl(?:\.|uded|uding|usive)?(?=\W|$)", re.I)


def _line_of(text: str, at: int) -> str:
    start = text.rfind("\n", 0, at) + 1
    end = text.find("\n", at)
    return text[start:end if end >= 0 else len(text)]


def text_totals(text: str) -> list[str]:
    """A stated subtotal, plus tax, fees or delivery, less a discount, against the stated total after it."""
    text = text[:200_000]
    sub = _SUBTOTAL.search(text)
    if not sub:
        return []
    s = number(sub.group(1).replace(" ", ""))
    tot = _TOTAL.search(text, sub.end())
    if s is None or not tot:
        return []
    t = number(tot.group(1).replace(" ", ""))
    if t is None:
        return []
    between = text[sub.end():tot.start()]
    # a tax line marked as included is already inside the subtotal: it is not added again
    adds = [(m.group(1), number(m.group(2).replace(" ", ""))) for m in islice(_ADDS.finditer(between), 20)
            if not _INCLUDED.search(_line_of(between, m.start()))]
    less = [(m.group(1), number(m.group(2).replace(" ", ""))) for m in islice(_LESS.finditer(between), 20)]
    expect = s + sum(v for _, v in adds if v is not None) - sum(abs(v) for _, v in less if v is not None)
    if abs(expect - t) <= TOLERANCE + 1e-9:
        return []
    parts = [f"subtotal {fmt(s)}"] + [f"plus {w.lower()} {fmt(v)}" for w, v in adds if v is not None] \
        + [f"less {w.lower()} {fmt(abs(v))}" for w, v in less if v is not None]
    return [f"the stated total {tot.group(1).strip()} does not add up: {', '.join(parts)} is {fmt(expect)}; "
            f"stated {fmt(t)}, recomputed {fmt(expect)}"]


class _Tables(HTMLParser):
    """The cells of every html table, row by row (text only)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._depth = 0
        self._cell: list[str] | None = None
        self._row: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._depth += 1
            self.tables.append([])
        elif tag == "tr" and self._depth:
            self._row = []
            self.tables[-1].append(self._row)
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
            self._row.append("")

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            self._cell = None
        elif tag == "table" and self._depth:
            self._depth -= 1

    def handle_data(self, data):
        if self._cell is not None and self._row:
            self._row[-1] = (self._row[-1] + " " + data).strip()


def html_tables(html: str) -> list[list[list[str]]]:
    p = _Tables()
    try:
        p.feed(html[:1_000_000])
        p.close()
    except Exception:
        pass
    return [t for t in p.tables[:50] if len(t) >= 2]


def md_tables(text: str) -> list[list[list[str]]]:
    """Pipe tables in markdown or plain text: a header row, a --- row, then rows."""
    out, cur = [], []
    for line in text.split("\n")[:20000] + [""]:
        s = line.strip()
        if s.startswith("|") and s.count("|") >= 3:
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                cur.append(cells)
            continue
        if len(cur) >= 2:
            out.append(cur)
        cur = []
    return out[:50]


_GAP = re.compile(r"[\s,]*")


# ---- json cut off mid-record --------------------------------------------------------------------------------
def recover_json_records(text: str) -> tuple[str, list[dict]] | None:
    """For json that stops part way: the complete objects of the array that was open at the break, and its path.
    None when no array of objects was open there. Linear in the text; strings and escapes are respected."""
    stack: list[list] = []   # [kind, path, count, start, last_key]
    in_str = esc = False
    key_start = -1
    last_str = ""
    i, n = 0, min(len(text), 2_000_000)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
                last_str = text[key_start + 1:i]
        elif ch == '"':
            in_str, key_start = True, i
        elif ch in "{[":
            path = "$"
            if stack:
                parent = stack[-1]
                path = f"{parent[1]}[{parent[2]}]" if parent[0] == "[" else f"{parent[1]}.{parent[4]}"
            stack.append([ch, path, 0, i, ""])
        elif ch in "}]":
            if stack:
                stack.pop()
        elif ch == ":" and stack and stack[-1][0] == "{":
            stack[-1][4] = last_str
        elif ch == "," and stack and stack[-1][0] == "[":
            stack[-1][2] += 1
        i += 1
    dec = json.JSONDecoder()
    for kind, path, _, start, _ in reversed(stack):
        if kind != "[":
            continue
        recs, j = [], start + 1
        while j < n and len(recs) < MAX_RECORDS:
            j = _GAP.match(text, j).end()
            try:
                v, j = dec.raw_decode(text, j)
            except ValueError:
                break
            if not isinstance(v, dict):
                recs = []
                break
            recs.append(v)
        if recs:
            return path, recs
    return None


# ---- calendar times against the text around them ------------------------------------------------------------
_ZONE_WORDS = {"utc": "UTC", "gmt": "UTC", "z": "UTC", "bst": "Europe/London", "cet": "Europe/Paris",
               "cest": "Europe/Paris", "eet": "Europe/Athens", "est": "America/New_York",
               "edt": "America/New_York", "et": "America/New_York", "cst": "America/Chicago",
               "cdt": "America/Chicago", "ct": "America/Chicago", "mst": "America/Denver", "mdt": "America/Denver",
               "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles", "pt": "America/Los_Angeles",
               "jst": "Asia/Tokyo", "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "nzst": "Pacific/Auckland"}
_STATED = re.compile(r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?(?:\s*(?:to|-|until|till)\s*\d{1,2}[:.]\d{2}\s*(?:am|pm)?)?"
                     r"\s*\(?\s*(?:([A-Z][a-z]+(?: [A-Z][a-z]+){0,2}) time\b|([A-Z]{1,4})\b|([A-Z][a-z]+/[A-Za-z_]+))",
                     re.M)


def _city_zones(names: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for z in names:
        city = z.rsplit("/", 1)[-1].replace("_", " ").casefold()
        if "/" in z and not z.startswith(("Etc/", "SystemV/", "US/")):
            out.setdefault(city, z)
    return out


def stated_times(text: str, zone_names: Iterable[str]) -> list[tuple[int, int, str, str]]:
    """Times given with a zone in prose: (hour, minute, zone name, the words). "14:30 Lisbon time", "07:15 UTC"."""
    cities = _city_zones(zone_names)
    out = []
    for m in _STATED.finditer(text[:200_000]):
        hour, minute = int(m.group(1)), int(m.group(2))
        if m.group(3):
            hour = hour % 12 + (12 if m.group(3).lower() == "pm" else 0)
        zone = None
        if m.group(4):
            zone = cities.get(m.group(4).casefold())
        elif m.group(5):
            zone = _ZONE_WORDS.get(m.group(5).lower())
        elif m.group(6):
            zone = m.group(6) if m.group(6) in set(zone_names) else None
        if zone and hour < 24 and minute < 60:
            out.append((hour, minute, zone, show(m.group(0), 60)))
        if len(out) >= 20:
            break
    return out


# Offsets for common zones (standard hours, daylight rule) for a host with no tz database, where ZoneInfo fails.
_FALLBACK_ZONES: dict[str, tuple[float, str]] = {
    "UTC": (0, ""), "GMT": (0, ""), "Etc/UTC": (0, ""), "Europe/London": (0, "eu"), "Europe/Dublin": (0, "eu"),
    "Europe/Lisbon": (0, "eu"), "Europe/Paris": (1, "eu"), "Europe/Berlin": (1, "eu"), "Europe/Madrid": (1, "eu"),
    "Europe/Rome": (1, "eu"), "Europe/Stockholm": (1, "eu"), "Europe/Amsterdam": (1, "eu"),
    "Europe/Vienna": (1, "eu"), "Europe/Warsaw": (1, "eu"), "Europe/Tallinn": (2, "eu"),
    "Europe/Helsinki": (2, "eu"), "Europe/Athens": (2, "eu"), "Europe/Istanbul": (3, ""), "Europe/Moscow": (3, ""),
    "America/New_York": (-5, "us"), "America/Toronto": (-5, "us"), "America/Chicago": (-6, "us"),
    "America/Denver": (-7, "us"), "America/Los_Angeles": (-8, "us"), "America/Vancouver": (-8, "us"),
    "America/Sao_Paulo": (-3, ""), "America/Mexico_City": (-6, ""), "America/Argentina/Buenos_Aires": (-3, ""),
    "Asia/Tokyo": (9, ""), "Asia/Shanghai": (8, ""), "Asia/Hong_Kong": (8, ""), "Asia/Singapore": (8, ""),
    "Asia/Kolkata": (5.5, ""), "Asia/Dubai": (4, ""), "Asia/Jerusalem": (2, "eu"), "Asia/Seoul": (9, ""),
    "Australia/Sydney": (10, "au"), "Australia/Melbourne": (10, "au"), "Pacific/Auckland": (12, "nz"),
    "Africa/Cairo": (2, ""), "Africa/Johannesburg": (2, ""), "Africa/Lagos": (1, ""),
}


def _sunday(year: int, month: int, nth: int) -> date:
    """The nth Sunday of the month (nth -1: the last one)."""
    if nth > 0:
        d = date(year, month, 1)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=nth - 1)
    d = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _daylight(rule: str, d: date) -> bool:
    y = d.year
    if rule == "eu":
        return _sunday(y, 3, -1) <= d < _sunday(y, 10, -1)
    if rule == "us":
        return _sunday(y, 3, 2) <= d < _sunday(y, 11, 1)
    if rule == "au":
        return not (_sunday(y, 4, 1) <= d < _sunday(y, 10, 1))
    if rule == "nz":
        return not (_sunday(y, 4, 1) <= d < _sunday(y, 9, -1))
    return False


def _offset(zone: str, on: datetime) -> timedelta | None:
    """The zone's UTC offset on that day: from the tz database, else from the table above, else None."""
    try:
        return on.replace(tzinfo=ZoneInfo(zone)).utcoffset()
    except Exception:
        pass
    if zone not in _FALLBACK_ZONES:
        return None
    hours, rule = _FALLBACK_ZONES[zone]
    return timedelta(hours=hours + (1 if rule and _daylight(rule, on.date()) else 0))


def calendar_conflicts(events: list[dict], body: str, zone_names: Iterable[str]) -> list[tuple[str, str]]:
    """(where, what) for an event whose time zone or time disagrees with a time stated with a zone in the text."""
    zone_names = list(zone_names)
    said = stated_times(body, zone_names)
    out = []
    for k, ev in enumerate(events[:20], 1):
        tz = str(ev.get("tzid") or "")
        raw = str(ev.get("dtstart") or "")
        m = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})", raw)
        if not m or not said:
            continue
        if raw.endswith("Z"):
            tz = "UTC"
        if not tz:
            continue
        y, mo, d, hh, mi = (int(x) for x in m.groups())
        if hh > 23 or mi > 59:  # an impossible time: unreadable here, no conflict from it (the parse warning stands)
            continue
        try:
            day = datetime(y, mo, d)
        except ValueError:
            try:
                day = datetime(y, mo, min(d, 28)) if 1 <= mo <= 12 else datetime(y, 1, 1)  # an impossible date: its month
            except ValueError:
                continue
        ev_off = _offset(tz, day.replace(hour=12))
        if ev_off is None:
            continue
        try:
            ev_utc = day.replace(hour=hh, minute=mi) - ev_off
            agree = False
            for h, mn, zone, words in said:
                off = _offset(zone, day.replace(hour=12))
                if off is not None and day.replace(hour=h, minute=mn) - off == ev_utc:
                    agree = True
        except (ValueError, OverflowError):
            continue  # this event's year with its zone offset runs past what a datetime holds: skip it
        if not agree:
            h, mn, zone, words = said[0]
            out.append((f"event {k}", f"event {k} starts {hh:02d}:{mi:02d} in time zone {show(tz)}, but the text "
                                      f"says {words} ({zone}): the times disagree"))
    return out


def raw_order_conflict(start: str, end: str) -> bool:
    """End before start, read from the values themselves, even when the date in them is impossible."""
    a, b = start.strip(), end.strip()
    if re.fullmatch(r"\d{8}(?:T\d{4,6}Z?)?", a) and re.fullmatch(r"\d{8}(?:T\d{4,6}Z?)?", b) \
            and len(a) == len(b) and a.endswith("Z") == b.endswith("Z"):
        return b < a
    return False
