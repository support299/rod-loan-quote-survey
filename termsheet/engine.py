"""
Excel-style formula engine for the term sheet calculators.

Formulas are plain text an admin can edit, e.g. ``=MAX(orig_points * loan_amount / 100, 2500)``.
Names refer to other rows of the same product (inputs or formulas). Evaluation is lazy:
a row is computed the first time something asks for it, so rows can be in any order.

Semantics follow Excel / Google Sheets where the calculators rely on them:
- a blank input is 0 in arithmetic and "" in text;
- text comparison ignores case;
- MAX / MIN skip text (the DSCR sheets put " " in the payment row they do not use);
- an IFS with no true condition is #N/A, and errors flow into every row that uses them
  until ISERROR / IFERROR catches them.
"""
import calendar
import datetime
import decimal
import math
import re
import statistics


class FormulaError(Exception):
    """Excel error value (#N/A, #DIV/0!, #NAME?, #VALUE!, #CYCLE!)."""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class ParseError(Exception):
    pass


# ------------------------------------------------------------------ tokenizer

_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<number>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)
  | (?P<string>"(?:[^"]|"")*")
  | (?P<op><>|<=|>=|[-+*/^&=<>%(),])
  | (?P<name>[A-Za-z_][A-Za-z0-9_.]*)
    """,
    re.VERBOSE,
)


def tokenize(text):
    tokens = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise ParseError(f"Unexpected character {text[pos]!r} at position {pos + 1}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        value = m.group(kind)
        if kind == "number":
            value = float(value)
        elif kind == "string":
            value = value[1:-1].replace('""', '"')
        tokens.append((kind, value))
    tokens.append(("end", None))
    return tokens


# ------------------------------------------------------------------ parser
# AST nodes are tuples: ("num", v) ("str", v) ("bool", v) ("name", n) ("call", fn, [args])
# ("bin", op, a, b) ("neg", a) ("pct", a)

_BINARY = {
    "=": 1, "<>": 1, "<": 1, ">": 1, "<=": 1, ">=": 1,
    "&": 2,
    "+": 3, "-": 3,
    "*": 4, "/": 4,
    "^": 5,
}


class _Parser:
    def __init__(self, text):
        self.tokens = tokenize(text)
        self.i = 0

    def peek(self):
        return self.tokens[self.i]

    def take(self):
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def expect(self, value):
        kind, v = self.take()
        if v != value:
            raise ParseError(f"Expected {value!r} but found {v if v is not None else 'end of formula'!r}")

    def parse(self):
        node = self.expr(0)
        if self.peek()[0] != "end":
            raise ParseError(f"Unexpected {self.peek()[1]!r}")
        return node

    def expr(self, min_prec):
        left = self.unary()
        while True:
            kind, op = self.peek()
            if kind != "op" or op not in _BINARY or _BINARY[op] < min_prec:
                return left
            self.take()
            prec = _BINARY[op]
            # ^ is right-associative, the rest left-associative
            right = self.expr(prec if op == "^" else prec + 1)
            left = ("bin", op, left, right)

    def unary(self):
        kind, v = self.peek()
        if kind == "op" and v in ("-", "+"):
            self.take()
            node = self.unary()
            return ("neg", node) if v == "-" else node
        return self.postfix()

    def postfix(self):
        node = self.primary()
        while self.peek() == ("op", "%"):
            self.take()
            node = ("pct", node)
        return node

    def primary(self):
        kind, v = self.take()
        if kind == "number":
            return ("num", v)
        if kind == "string":
            return ("str", v)
        if kind == "op" and v == "(":
            node = self.expr(0)
            self.expect(")")
            return node
        if kind == "name":
            if self.peek() == ("op", "("):
                self.take()
                args = []
                if self.peek() != ("op", ")"):
                    while True:
                        args.append(self.expr(0))
                        if self.peek() == ("op", ","):
                            self.take()
                            continue
                        break
                self.expect(")")
                return ("call", v.upper(), args)
            up = v.upper()
            if up in ("TRUE", "FALSE"):
                return ("bool", up == "TRUE")
            return ("name", v)
        raise ParseError(f"Unexpected {v if v is not None else 'end of formula'!r}")


_parse_cache = {}


def parse(text):
    """Parse a formula ("=..." or bare expression). Cached by text."""
    src = (text or "").strip()
    if src.startswith("="):
        src = src[1:]
    if not src:
        raise ParseError("Empty formula")
    node = _parse_cache.get(src)
    if node is None:
        node = _Parser(src).parse()
        if len(_parse_cache) > 5000:
            _parse_cache.clear()
        _parse_cache[src] = node
    return node


def names_in(node, found=None):
    """Every variable name a parsed formula refers to."""
    found = set() if found is None else found
    tag = node[0]
    if tag == "name":
        found.add(node[1])
    elif tag == "call":
        for a in node[2]:
            names_in(a, found)
    elif tag == "bin":
        names_in(node[2], found)
        names_in(node[3], found)
    elif tag in ("neg", "pct"):
        names_in(node[1], found)
    return found


def is_formula(value):
    return isinstance(value, str) and value.strip().startswith("=")


# ------------------------------------------------------------------ values

def to_number(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        if not math.isfinite(v):
            raise FormulaError("#NUM!", "Number too large")
        return float(v)
    if isinstance(v, str):
        s = v.strip().replace(",", "").replace("$", "")
        if s == "":
            return 0.0
        pct = s.endswith("%")
        try:
            n = float(s[:-1] if pct else s)
        except ValueError:
            raise FormulaError("#VALUE!", f"{v!r} is not a number")
        if not math.isfinite(n):  # "inf" / "nan" parse as floats but are not numbers here
            raise FormulaError("#VALUE!", f"{v!r} is not a number")
        return n / 100 if pct else n
    raise FormulaError("#VALUE!", f"{v!r} is not a number")


def to_text(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def to_bool(v):
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return False
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v).strip().upper()
    if s == "TRUE":
        return True
    if s == "FALSE":
        return False
    raise FormulaError("#VALUE!", f"{v!r} is not TRUE/FALSE")


def _compare(op, a, b):
    # Blank equals 0 and "" (Excel). Numbers < text < booleans when types differ.
    if a is None:
        a = "" if isinstance(b, str) else 0.0
    if b is None:
        b = "" if isinstance(a, str) else 0.0
    if isinstance(a, bool) or isinstance(b, bool):
        a, b = (to_bool(a) if isinstance(a, bool) else a), (to_bool(b) if isinstance(b, bool) else b)
    if isinstance(a, str) and isinstance(b, str):
        a, b = a.lower(), b.lower()
    elif isinstance(a, str) != isinstance(b, str):
        if op == "=":
            return False
        if op == "<>":
            return True
        # number < text in Excel ordering
        a, b = (1, 0) if isinstance(a, str) else (0, 1)
    if op == "=":
        return a == b
    if op == "<>":
        return a != b
    if op == "<":
        return a < b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    return a >= b


# ------------------------------------------------------------------ evaluator

class Evaluator:
    """
    Evaluates the rows of one product.

    rows:    {name: formula text or literal value}; inputs are passed as their values.
    tables:  {table_key: {"columns": [...], "rows": [{"key": .., col: value}]}}
    """

    def __init__(self, rows, tables=None, today=None):
        self.rows = rows
        self.tables = tables or {}
        self.today = today or datetime.date.today()
        self.values = {}
        self.errors = {}
        self._stack = []

    # public ---------------------------------------------------------------
    def get(self, name):
        if name in self.values:
            return self.values[name]
        if name in self.errors:
            raise self.errors[name]
        if name not in self.rows:
            raise FormulaError("#NAME?", f"Unknown name '{name}'")
        if name in self._stack:
            raise FormulaError("#CYCLE!", "Circular reference: " + " -> ".join(self._stack + [name]))
        raw = self.rows[name]
        self._stack.append(name)
        try:
            value = self.eval_text(raw) if is_formula(raw) else raw
        except FormulaError as e:
            self.errors[name] = e
            raise
        except (ParseError, ZeroDivisionError, OverflowError, ValueError, TypeError, RecursionError) as e:
            err = _as_error(e)
            self.errors[name] = err
            raise err
        finally:
            self._stack.pop()
        if isinstance(value, float) and not math.isfinite(value):
            err = FormulaError("#NUM!", "Number too large")
            self.errors[name] = err
            raise err
        self.values[name] = value
        return value

    def eval_text(self, text):
        try:
            node = parse(text)
        except ParseError as e:
            raise FormulaError("#ERROR!", f"Formula error: {e}")
        return self.ev(node)

    def safe(self, name):
        """(value, error message) without raising."""
        try:
            return self.get(name), None
        except FormulaError as e:
            return None, f"{e.code} {e.message}" if e.message != e.code else e.code

    # core -----------------------------------------------------------------
    def ev(self, node):
        tag = node[0]
        if tag == "num":
            return node[1]
        if tag == "str":
            return node[1]
        if tag == "bool":
            return node[1]
        if tag == "name":
            return self.get(node[1])
        if tag == "neg":
            return -to_number(self.ev(node[1]))
        if tag == "pct":
            return to_number(self.ev(node[1])) / 100
        if tag == "bin":
            op = node[1]
            a = self.ev(node[2])
            b = self.ev(node[3])
            if op == "&":
                return to_text(a) + to_text(b)
            if op in ("=", "<>", "<", ">", "<=", ">="):
                return _compare(op, a, b)
            x, y = to_number(a), to_number(b)
            if op == "+":
                return x + y
            if op == "-":
                return x - y
            if op == "*":
                return x * y
            if op == "/":
                if y == 0:
                    raise FormulaError("#DIV/0!", "Division by zero")
                return x / y
            return x ** y
        if tag == "call":
            fn = FUNCTIONS.get(node[1])
            if fn is None:
                raise FormulaError("#NAME?", f"Unknown function {node[1]}()")
            return fn(self, node[2])
        raise FormulaError("#ERROR!", f"Bad node {tag}")


def _as_error(e):
    if isinstance(e, ZeroDivisionError):
        return FormulaError("#DIV/0!", "Division by zero")
    if isinstance(e, ParseError):
        return FormulaError("#ERROR!", f"Formula error: {e}")
    return FormulaError("#VALUE!", str(e))


# ------------------------------------------------------------------ functions
# Each takes (evaluator, arg nodes) so IF/IFS/IFERROR can evaluate lazily.

def _args(ev, nodes):
    return [ev.ev(n) for n in nodes]


def _need(nodes, lo, hi=None, name=""):
    if len(nodes) < lo or (hi is not None and len(nodes) > hi):
        raise FormulaError("#N/A", f"{name}() has the wrong number of arguments")


def f_if(ev, nodes):
    _need(nodes, 2, 3, "IF")
    if to_bool(ev.ev(nodes[0])):
        return ev.ev(nodes[1])
    return ev.ev(nodes[2]) if len(nodes) == 3 else False


def f_ifs(ev, nodes):
    if len(nodes) < 2 or len(nodes) % 2:
        raise FormulaError("#N/A", "IFS() needs condition, value pairs")
    for i in range(0, len(nodes), 2):
        if to_bool(ev.ev(nodes[i])):
            return ev.ev(nodes[i + 1])
    raise FormulaError("#N/A", "IFS(): no condition was true")


def f_and(ev, nodes):
    vals = [to_bool(v) for v in _args(ev, nodes)]
    return all(vals)


def f_or(ev, nodes):
    vals = [to_bool(v) for v in _args(ev, nodes)]
    return any(vals)


def f_not(ev, nodes):
    _need(nodes, 1, 1, "NOT")
    return not to_bool(ev.ev(nodes[0]))


def _numbers(vals):
    # Like Excel with cell references: text and blanks are skipped.
    return [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]


def f_max(ev, nodes):
    nums = _numbers(_args(ev, nodes))
    return max(nums) if nums else 0.0


def f_min(ev, nodes):
    nums = _numbers(_args(ev, nodes))
    return min(nums) if nums else 0.0


def f_sum(ev, nodes):
    return sum(to_number(v) for v in _args(ev, nodes) if not isinstance(v, str) or v.strip())


def f_abs(ev, nodes):
    _need(nodes, 1, 1, "ABS")
    return abs(to_number(ev.ev(nodes[0])))


def _round(nodes, ev, name, mode):
    """ROUND / ROUNDUP / ROUNDDOWN on the shortest decimal form, so ROUND(1.005, 2) = 1.01 as in Excel."""
    _need(nodes, 1, 2, name)
    x = to_number(ev.ev(nodes[0]))
    digits = int(to_number(ev.ev(nodes[1]))) if len(nodes) > 1 else 0
    q = decimal.Decimal(1).scaleb(-digits)
    try:
        return float(decimal.Decimal(repr(x)).quantize(q, rounding=mode))
    except decimal.InvalidOperation:  # more digits than decimal precision: already exact enough
        return x


def f_round(ev, nodes):
    return _round(nodes, ev, "ROUND", decimal.ROUND_HALF_UP)


def f_roundup(ev, nodes):
    return _round(nodes, ev, "ROUNDUP", decimal.ROUND_UP)  # away from zero


def f_rounddown(ev, nodes):
    return _round(nodes, ev, "ROUNDDOWN", decimal.ROUND_DOWN)  # toward zero


def f_pmt(ev, nodes):
    _need(nodes, 3, 5, "PMT")
    a = [to_number(v) for v in _args(ev, nodes)]
    rate, nper, pv = a[0], a[1], a[2]
    fv = a[3] if len(a) > 3 else 0.0
    when = a[4] if len(a) > 4 else 0.0
    if nper == 0:
        raise FormulaError("#NUM!", "PMT(): number of periods is 0")
    if rate == 0:
        return -(pv + fv) / nper
    g = (1 + rate) ** nper
    return -(rate * (fv + pv * g)) / ((1 + rate * when) * (g - 1))


def f_iserror(ev, nodes):
    _need(nodes, 1, 1, "ISERROR")
    try:
        ev.ev(nodes[0])
        return False
    except FormulaError:
        return True


def f_iferror(ev, nodes):
    _need(nodes, 2, 2, "IFERROR")
    try:
        return ev.ev(nodes[0])
    except FormulaError:
        return ev.ev(nodes[1])


def f_isnumber(ev, nodes):
    _need(nodes, 1, 1, "ISNUMBER")
    try:
        v = ev.ev(nodes[0])
    except FormulaError:
        return False
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def f_isblank(ev, nodes):
    _need(nodes, 1, 1, "ISBLANK")
    v = ev.ev(nodes[0])
    return v is None or v == ""


def f_search(ev, nodes):
    """SEARCH(find, within): 1-based position, case-insensitive; #VALUE! when not found."""
    _need(nodes, 2, 3, "SEARCH")
    find, within = to_text(ev.ev(nodes[0])).lower(), to_text(ev.ev(nodes[1])).lower()
    pos = within.find(find)
    if pos < 0:
        raise FormulaError("#VALUE!", "SEARCH(): text not found")
    return float(pos + 1)


def f_today(ev, nodes):
    return ev.today.isoformat()


def f_text(ev, nodes):
    _need(nodes, 1, 2, "TEXT")
    return to_text(ev.ev(nodes[0]))


def f_concat(ev, nodes):
    return "".join(to_text(v) for v in _args(ev, nodes))


def f_table(ev, nodes):
    """TABLE("table key", "row key", "column key") -> value from an admin-edited pricing table."""
    _need(nodes, 3, 3, "TABLE")
    table_key, row_key, col = (to_text(v) for v in _args(ev, nodes))
    table = ev.tables.get(table_key)
    if table is None:
        raise FormulaError("#REF!", f"No table '{table_key}'")
    want = row_key.strip().lower()
    for row in table.get("rows", []):
        if str(row.get("key", "")).strip().lower() == want:
            if col not in row:
                if col in [c["key"] for c in table.get("columns", [])]:
                    return None  # blank cell
                raise FormulaError("#REF!", f"Table '{table_key}' has no column '{col}'")
            return row[col]
    raise FormulaError("#N/A", f"Table '{table_key}' has no row '{row_key}'")


# ---- rate-table functions (the app's version of Excel range functions)

def _table(ev, key):
    table = ev.tables.get(to_text(key))
    if table is None:
        raise FormulaError("#REF!", f"No table '{to_text(key)}'")
    return table


def _column(table, key, col):
    col = to_text(col)
    if col != "key" and col not in [c["key"] for c in table.get("columns", [])]:
        raise FormulaError("#REF!", f"Table '{key}' has no column '{col}'")
    return col


_CRITERIA_RE = re.compile(r"^\s*(<>|<=|>=|=|<|>)(.*)$", re.S)


def _criteria(crit):
    """Excel-style criteria (5, "Closing", ">=700", "<>DQ") -> test(cell) -> bool."""
    if isinstance(crit, str):
        m = _CRITERIA_RE.match(crit)
        op, rest = (m.group(1), m.group(2).strip()) if m else ("=", crit.strip())
        try:
            # "700" and ">=700" compare as numbers, like Excel; anything else compares as text.
            target = to_number(rest) if rest else ""
        except FormulaError:
            target = rest
    else:
        op, target = "=", crit

    def test(cell):
        if cell is None or cell == "":
            # Excel: a blank cell only matches "=" with an empty target, or "<>" with a value.
            return (op == "=" and target in ("", None)) or (op == "<>" and target not in ("", None))
        if isinstance(target, (int, float)) and not isinstance(target, bool):
            if not isinstance(cell, (int, float)) or isinstance(cell, bool):
                return op == "<>"
        return _compare(op, cell, target)

    return test


def f_lookup_table(ev, nodes):
    """
    LOOKUP_TABLE(table, search column, value, return column, [match])
      match 0 (default): exact match (text ignores case) – like XLOOKUP / VLOOKUP(..., FALSE)
      match 1: the row with the largest search value <= value – tiers, like VLOOKUP(..., TRUE)
      match -1: the row with the smallest search value >= value
    """
    _need(nodes, 4, 5, "LOOKUP_TABLE")
    args = _args(ev, nodes)
    table = _table(ev, args[0])
    search = _column(table, args[0], args[1])
    ret = _column(table, args[0], args[3])
    value = args[2]
    mode = int(to_number(args[4])) if len(args) > 4 else 0
    if mode not in (-1, 0, 1):
        raise FormulaError("#VALUE!", "LOOKUP_TABLE(): match must be 0, 1 or -1")
    best = None
    for row in table.get("rows", []):
        cell = row.get(search)
        if mode == 0:
            if cell is not None and cell != "" and _compare("=", cell, value):
                best = row
                break
            continue
        if not isinstance(cell, (int, float)) or isinstance(cell, bool):
            continue
        x = to_number(value)
        if mode == 1 and cell <= x and (best is None or cell > best[search]):
            best = row
        if mode == -1 and cell >= x and (best is None or cell < best[search]):
            best = row
    if best is None:
        raise FormulaError("#N/A", f"LOOKUP_TABLE(): no row in '{to_text(args[0])}' matches {to_text(value)}")
    return best.get(ret)


def _if_values(ev, nodes, name, with_sum=True):
    _need(nodes, 3 + with_sum, 3 + with_sum, name)
    args = _args(ev, nodes)
    table = _table(ev, args[0])
    col = _column(table, args[0], args[1])
    test = _criteria(args[2])
    rows = [r for r in table.get("rows", []) if test(r.get(col))]
    if not with_sum:
        return rows, None
    return rows, _column(table, args[0], args[3])


def f_sumif_table(ev, nodes):
    """SUMIF_TABLE(table, criteria column, criteria, sum column) – like SUMIF."""
    rows, col = _if_values(ev, nodes, "SUMIF_TABLE")
    return float(sum(_numbers(r.get(col) for r in rows)))


def f_countif_table(ev, nodes):
    """COUNTIF_TABLE(table, column, criteria) – like COUNTIF."""
    rows, _ = _if_values(ev, nodes, "COUNTIF_TABLE", with_sum=False)
    return float(len(rows))


def f_averageif_table(ev, nodes):
    """AVERAGEIF_TABLE(table, criteria column, criteria, average column) – like AVERAGEIF."""
    rows, col = _if_values(ev, nodes, "AVERAGEIF_TABLE")
    nums = _numbers(r.get(col) for r in rows)
    if not nums:
        raise FormulaError("#DIV/0!", "AVERAGEIF_TABLE(): no matching numbers")
    return sum(nums) / len(nums)


# ---- simple math

def f_average(ev, nodes):
    nums = _numbers(_args(ev, nodes))
    if not nums:
        raise FormulaError("#DIV/0!", "AVERAGE(): no numbers")
    return sum(nums) / len(nums)


def f_median(ev, nodes):
    nums = _numbers(_args(ev, nodes))
    if not nums:
        raise FormulaError("#NUM!", "MEDIAN(): no numbers")
    return float(statistics.median(nums))


def f_count(ev, nodes):
    return float(len(_numbers(_args(ev, nodes))))


def f_int(ev, nodes):
    _need(nodes, 1, 1, "INT")
    return float(math.floor(to_number(ev.ev(nodes[0]))))


def f_mod(ev, nodes):
    _need(nodes, 2, 2, "MOD")
    n, d = (to_number(v) for v in _args(ev, nodes))
    if d == 0:
        raise FormulaError("#DIV/0!", "MOD(): division by zero")
    return n - d * math.floor(n / d)  # result has the sign of the divisor, as in Excel


def f_power(ev, nodes):
    _need(nodes, 2, 2, "POWER")
    a, b = (to_number(v) for v in _args(ev, nodes))
    return a ** b


def f_sqrt(ev, nodes):
    _need(nodes, 1, 1, "SQRT")
    x = to_number(ev.ev(nodes[0]))
    if x < 0:
        raise FormulaError("#NUM!", "SQRT() of a negative number")
    return math.sqrt(x)


def _to_multiple(nodes, ev, name, fn):
    _need(nodes, 1, 2, name)
    x = to_number(ev.ev(nodes[0]))
    sig = to_number(ev.ev(nodes[1])) if len(nodes) > 1 else 1.0
    if sig == 0:
        return 0.0
    q = decimal.Decimal(repr(x)) / decimal.Decimal(repr(sig))
    return float(fn(q) * decimal.Decimal(repr(sig)))


def f_ceiling(ev, nodes):
    """CEILING(number, [multiple]) – round up to a multiple, e.g. CEILING(1234, 100) = 1300."""
    return _to_multiple(nodes, ev, "CEILING", lambda q: q.to_integral_value(decimal.ROUND_CEILING))


def f_floor(ev, nodes):
    """FLOOR(number, [multiple]) – round down to a multiple, e.g. FLOOR(1234, 100) = 1200."""
    return _to_multiple(nodes, ev, "FLOOR", lambda q: q.to_integral_value(decimal.ROUND_FLOOR))


# ---- text

def f_left(ev, nodes):
    _need(nodes, 1, 2, "LEFT")
    s = to_text(ev.ev(nodes[0]))
    n = int(to_number(ev.ev(nodes[1]))) if len(nodes) > 1 else 1
    return s[: max(n, 0)]


def f_right(ev, nodes):
    _need(nodes, 1, 2, "RIGHT")
    s = to_text(ev.ev(nodes[0]))
    n = int(to_number(ev.ev(nodes[1]))) if len(nodes) > 1 else 1
    return s[-n:] if n > 0 else ""


def f_mid(ev, nodes):
    _need(nodes, 3, 3, "MID")
    s = to_text(ev.ev(nodes[0]))
    start, n = int(to_number(ev.ev(nodes[1]))), int(to_number(ev.ev(nodes[2])))
    if start < 1:
        raise FormulaError("#VALUE!", "MID(): start must be 1 or more")
    return s[start - 1: start - 1 + max(n, 0)]


def f_len(ev, nodes):
    _need(nodes, 1, 1, "LEN")
    return float(len(to_text(ev.ev(nodes[0]))))


def f_upper(ev, nodes):
    _need(nodes, 1, 1, "UPPER")
    return to_text(ev.ev(nodes[0])).upper()


def f_lower(ev, nodes):
    _need(nodes, 1, 1, "LOWER")
    return to_text(ev.ev(nodes[0])).lower()


def f_proper(ev, nodes):
    _need(nodes, 1, 1, "PROPER")
    return to_text(ev.ev(nodes[0])).title()


def f_trim(ev, nodes):
    _need(nodes, 1, 1, "TRIM")
    return " ".join(to_text(ev.ev(nodes[0])).split())


def f_value(ev, nodes):
    _need(nodes, 1, 1, "VALUE")
    return to_number(ev.ev(nodes[0]))


def f_istext(ev, nodes):
    _need(nodes, 1, 1, "ISTEXT")
    try:
        v = ev.ev(nodes[0])
    except FormulaError:
        return False
    return isinstance(v, str) and v != ""


# ---- choosing

def f_choose(ev, nodes):
    """CHOOSE(index, value1, value2, ...) – the index-th value (only that one is calculated)."""
    if len(nodes) < 2:
        raise FormulaError("#N/A", "CHOOSE() needs an index and at least one value")
    i = int(to_number(ev.ev(nodes[0])))
    if i < 1 or i >= len(nodes):
        raise FormulaError("#VALUE!", f"CHOOSE(): index {i} is out of range")
    return ev.ev(nodes[i])


def f_switch(ev, nodes):
    """SWITCH(value, match1, result1, ..., [default]) – result of the first match."""
    if len(nodes) < 3:
        raise FormulaError("#N/A", "SWITCH() needs a value and at least one match, result pair")
    value = ev.ev(nodes[0])
    pairs = nodes[1:]
    for i in range(0, len(pairs) - 1, 2):
        if _compare("=", value, ev.ev(pairs[i])):
            return ev.ev(pairs[i + 1])
    if len(pairs) % 2:
        return ev.ev(pairs[-1])
    raise FormulaError("#N/A", "SWITCH(): no match and no default")


# ---- dates (dates are "YYYY-MM-DD" text, as TODAY() returns)

def _date(v):
    if isinstance(v, datetime.date):
        return v
    s = to_text(v).strip()
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        raise FormulaError("#VALUE!", f"{s!r} is not a date (use YYYY-MM-DD or DATE())")


def f_date(ev, nodes):
    """DATE(year, month, day) – months/days outside the range roll over like Excel."""
    _need(nodes, 3, 3, "DATE")
    y, m, d = (int(to_number(v)) for v in _args(ev, nodes))
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    try:
        return (datetime.date(y, m, 1) + datetime.timedelta(days=d - 1)).isoformat()
    except (ValueError, OverflowError):
        raise FormulaError("#NUM!", "DATE(): not a valid date")


def f_year(ev, nodes):
    _need(nodes, 1, 1, "YEAR")
    return float(_date(ev.ev(nodes[0])).year)


def f_month(ev, nodes):
    _need(nodes, 1, 1, "MONTH")
    return float(_date(ev.ev(nodes[0])).month)


def f_day(ev, nodes):
    _need(nodes, 1, 1, "DAY")
    return float(_date(ev.ev(nodes[0])).day)


def f_edate(ev, nodes):
    """EDATE(date, months) – same day n months later (end of month if that day does not exist)."""
    _need(nodes, 2, 2, "EDATE")
    start = _date(ev.ev(nodes[0]))
    months = int(to_number(ev.ev(nodes[1])))
    total = start.year * 12 + (start.month - 1) + months
    y, m = divmod(total, 12)
    m += 1
    try:
        return datetime.date(y, m, min(start.day, calendar.monthrange(y, m)[1])).isoformat()
    except ValueError:
        raise FormulaError("#NUM!", "EDATE(): not a valid date")


def f_days(ev, nodes):
    """DAYS(end date, start date) – number of days between two dates."""
    _need(nodes, 2, 2, "DAYS")
    end, start = (_date(v) for v in _args(ev, nodes))
    return float((end - start).days)


FUNCTIONS = {
    "LOOKUP_TABLE": f_lookup_table,
    "SUMIF_TABLE": f_sumif_table,
    "COUNTIF_TABLE": f_countif_table,
    "AVERAGEIF_TABLE": f_averageif_table,
    "AVERAGE": f_average,
    "MEDIAN": f_median,
    "COUNT": f_count,
    "ROUNDUP": f_roundup,
    "ROUNDDOWN": f_rounddown,
    "INT": f_int,
    "MOD": f_mod,
    "POWER": f_power,
    "SQRT": f_sqrt,
    "CEILING": f_ceiling,
    "FLOOR": f_floor,
    "LEFT": f_left,
    "RIGHT": f_right,
    "MID": f_mid,
    "LEN": f_len,
    "UPPER": f_upper,
    "LOWER": f_lower,
    "PROPER": f_proper,
    "TRIM": f_trim,
    "VALUE": f_value,
    "ISTEXT": f_istext,
    "CHOOSE": f_choose,
    "SWITCH": f_switch,
    "DATE": f_date,
    "YEAR": f_year,
    "MONTH": f_month,
    "DAY": f_day,
    "EDATE": f_edate,
    "DAYS": f_days,
    "IF": f_if,
    "IFS": f_ifs,
    "AND": f_and,
    "OR": f_or,
    "NOT": f_not,
    "MAX": f_max,
    "MIN": f_min,
    "SUM": f_sum,
    "ABS": f_abs,
    "ROUND": f_round,
    "PMT": f_pmt,
    "ISERROR": f_iserror,
    "IFERROR": f_iferror,
    "ISNUMBER": f_isnumber,
    "ISBLANK": f_isblank,
    "SEARCH": f_search,
    "TODAY": f_today,
    "NOW": f_today,
    "TEXT": f_text,
    "CONCAT": f_concat,
    "TABLE": f_table,
}


# ------------------------------------------------------------------ product level

def iter_rows(config):
    """Every row of every step of a product config, in display order."""
    for step in config.get("steps", []):
        for row in step.get("rows", []):
            yield step, row


def coerce_input(row, value):
    """Turn a submitted input into the type the formulas expect."""
    kind = row.get("type", "text")
    if value is None or value == "":
        return None
    if kind in ("number", "currency", "percent", "decimal"):
        try:
            return to_number(value)
        except FormulaError:
            return None
    if kind == "checkbox":
        return bool(value) if not isinstance(value, str) else value.strip().lower() in ("1", "true", "yes", "on")
    return str(value)


def calculate(config, inputs, today=None):
    """
    Run a product config against user inputs.

    Returns {"values": {key: value}, "labels": {key: label}, "notes": {key: note},
             "errors": {key: message}, "hidden": [keys]}.
    """
    inputs = inputs or {}
    rows = {}
    labels_src = {}
    notes_src = {}
    for _step, row in iter_rows(config):
        key = row.get("key")
        if not key or row.get("kind") == "section":
            continue
        if row.get("kind") == "input":
            raw = inputs.get(key, row.get("default"))
            rows[key] = coerce_input(row, raw)
        else:
            formula = row.get("formula")
            rows[key] = formula if formula not in (None, "") else None
        if is_formula(row.get("label")):
            labels_src[key] = row["label"]
        if is_formula(row.get("note")):
            notes_src[key] = row["note"]
    for name, value in (config.get("constants") or {}).items():
        rows.setdefault(name, value)

    ev = Evaluator(rows, config.get("tables"), today=today)
    values, errors, labels, notes = {}, {}, {}, {}
    for key in rows:
        v, err = ev.safe(key)
        if err:
            errors[key] = err
            values[key] = None
        else:
            values[key] = v
    for key, src in labels_src.items():
        try:
            labels[key] = to_text(ev.eval_text(src))
        except FormulaError as e:
            labels[key] = e.code
    for key, src in notes_src.items():
        try:
            notes[key] = to_text(ev.eval_text(src))
        except FormulaError as e:
            notes[key] = e.code  # like an Excel cell: the note shows #N/A etc.
    headings = {}
    for step in config.get("steps", []):
        heading = step.get("heading")
        if is_formula(heading):
            try:
                headings[step.get("key")] = to_text(ev.eval_text(heading))
            except FormulaError:
                headings[step.get("key")] = ""
        elif heading:
            headings[step.get("key")] = heading
    hidden = [k for k, lbl in labels.items() if not lbl.strip()]
    return {"values": values, "labels": labels, "notes": notes, "errors": errors, "hidden": hidden,
            "headings": headings}


def validate_config(config):
    """List of problems (unknown names, parse errors, duplicate keys) in a product config."""
    problems = []
    keys = set()
    for step, row in iter_rows(config):
        if row.get("kind") == "section":
            continue
        key = row.get("key")
        if not key:
            problems.append(f"{step.get('title', step.get('key'))}: a row has no key")
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            problems.append(f"'{key}': keys may only use letters, digits and _")
        if key in keys:
            problems.append(f"'{key}' is used twice")
        keys.add(key)
    renamed = config.get("renamed_keys") or {}
    if not isinstance(renamed, dict):
        problems.append("renamed_keys must map old key -> new key")
        renamed = {}
    for old, new in renamed.items():
        # Saved term sheets move the value of `old` to `new`; another row named `old` would lose it.
        if old in keys and old != new:
            problems.append(f"'{old}' was renamed to '{new}' and cannot be used for another row")
    known = keys | set((config.get("constants") or {}).keys())
    for step in config.get("steps", []):
        heading = step.get("heading")
        if is_formula(heading):
            try:
                for name in names_in(parse(heading)):
                    if name not in known:
                        problems.append(f"{step.get('title')} heading: unknown name '{name}'")
            except ParseError as e:
                problems.append(f"{step.get('title')} heading: {e}")
    for step, row in iter_rows(config):
        for field in ("formula", "label", "note"):
            text = row.get(field)
            if field == "formula" and row.get("kind") != "formula":
                continue
            if not is_formula(text):
                continue  # plain text / number: shown as typed
            try:
                node = parse(text)
            except ParseError as e:
                problems.append(f"'{row.get('key')}' {field}: {e}")
                continue
            for name in names_in(node):
                if name not in known:
                    problems.append(f"'{row.get('key')}' {field}: unknown name '{name}'")
            _check_functions(node, row.get("key"), field, problems)
    problems.extend(_table_problems(config.get("tables") or {}))
    return problems


def _table_problems(tables):
    """Pricing tables need a valid name, unique column keys and unique, non-empty row names."""
    problems = []
    for tkey, table in tables.items():
        name = table.get("label") or tkey
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tkey):
            problems.append(f"Table '{tkey}': its key may only use letters, digits and _")
        cols = [c.get("key", "") for c in table.get("columns", [])]
        for c in cols:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", c or ""):
                problems.append(f"Table '{name}': column key '{c}' may only use letters, digits and _")
            elif c == "key":
                problems.append(f"Table '{name}': 'key' is reserved for the row name, pick another column key")
        for c in {c for c in cols if cols.count(c) > 1}:
            problems.append(f"Table '{name}': column key '{c}' is used twice")
        seen = set()
        for row in table.get("rows", []):
            rk = str(row.get("key", "")).strip()
            if not rk:
                problems.append(f"Table '{name}': a row has no name")
            elif rk.lower() in seen:
                problems.append(f"Table '{name}': row '{rk}' appears twice")
            seen.add(rk.lower())
    return problems


def _check_functions(node, key, field, problems):
    tag = node[0]
    if tag == "call":
        if node[1] not in FUNCTIONS:
            problems.append(f"'{key}' {field}: unknown function {node[1]}()")
        for a in node[2]:
            _check_functions(a, key, field, problems)
    elif tag == "bin":
        _check_functions(node[2], key, field, problems)
        _check_functions(node[3], key, field, problems)
    elif tag in ("neg", "pct"):
        _check_functions(node[1], key, field, problems)
