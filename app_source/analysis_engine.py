"""Francis browser analysis: per-unit trial filters, original-order reductions.

Derived from stress_test/groupby_poc.py. Yielded checkpoints let stlite service
progress and Cancel. Trial filters are evaluated on each participant's (or
file's) own trials and their outcomes recorded per unit; other errors propagate
to app.py's per-participant calculation. This module never coerces or discards
incompatible filter operands.
Copyright (C) 2026 Jan Derrfuss. SPDX-License-Identifier: AGPL-3.0-or-later.
"""
import ast
from collections.abc import MutableMapping
import copy
import functools
import io
import re
import tokenize
import unicodedata

import numpy as np
import pandas as pd
from pandas.core.computation.parsing import clean_column_name  # pandas' own name cleaning

QUIET_ERRORS = (pd.errors.UndefinedVariableError, ValueError, SyntaxError)
# Dependent variable "(None)": Count the trials in each condition, whatever
# their values. Only Count is offered for it.
NO_DV = "(None)"

def _bounds(v, codes, method, thresh):
    """Lower/upper bounds per group, mirroring app.py's calculate_*_bounds."""
    g = v.groupby(codes)
    if method == "Standard Deviation (SD)":
        mean, sd = g.mean(), g.std()
        lower, upper = mean - thresh * sd, mean + thresh * sd
        zero = sd == 0
        lower[zero], upper[zero] = -np.inf, np.inf
    elif method == "Median Absolute Deviation (MAD)":
        med = g.median()
        mad = 1.4826 * (v - med.reindex(codes).to_numpy()).abs().groupby(codes).median()
        lower, upper = med - thresh * mad, med + thresh * mad
        zero = mad == 0
        lower[zero], upper[zero] = -np.inf, np.inf
    elif method == "Double MAD":
        med = g.median()
        med_row = med.reindex(codes).to_numpy()
        left = v <= med_row
        right = v >= med_row
        mad_l = 1.4826 * (v[left] - med_row[left.to_numpy()]).abs().groupby(codes[left.to_numpy()]).median()
        mad_r = 1.4826 * (v[right] - med_row[right.to_numpy()]).abs().groupby(codes[right.to_numpy()]).median()
        mad_l, mad_r = mad_l.reindex(med.index), mad_r.reindex(med.index)
        lower = (med - thresh * mad_l).where(mad_l != 0, -np.inf)
        upper = (med + thresh * mad_r).where(mad_r != 0, np.inf)
    else:  # Percentage Trimming
        lower, upper = g.quantile(thresh / 100.0), g.quantile(1 - thresh / 100.0)
    return lower, upper

def _bounds_exact(ns, v, codes, method, thresh):
    """Same as _bounds, but by calling app.py's own calculate_*_bounds on each
    participant's values (in the original row order), so every float is
    bit-identical to the original. Still one cheap call per participant."""
    f = {"Standard Deviation (SD)": ns["calculate_sd_bounds"],
         "Median Absolute Deviation (MAD)": ns["calculate_mad_bounds"],
         "Double MAD": ns["calculate_double_mad_bounds"]}.get(method, ns["calculate_trimmed_bounds"])
    lo, up = {}, {}
    grouped = v.groupby(codes, sort=False)
    for i, (code, s) in enumerate(grouped):
        if i % 32 == 0:
            yield i, grouped.ngroups, "Calculating participant statistics"
        lo[code], up[code] = f(s, thresh)
    return pd.Series(lo, dtype=float), pd.Series(up, dtype=float)

def _measure_exact(v, codes, measure, n_groups):
    # Preserve scalar types too: float arrays would turn integer sums into
    # decimal CSV values (and lose precision for sufficiently large integers).
    empty_value = v.iloc[:0].sum() if measure == "Sum" else np.nan
    out = [empty_value for _ in range(n_groups)]
    grouped = v.groupby(codes, sort=False)
    for i, (code, s) in enumerate(grouped):
        if i % 32 == 0:
            yield i, grouped.ngroups, "Calculating participant statistics"
        out[code] = s.mean() if measure == "Mean" else s.median() if measure == "Median" else s.sum()
    return out

def _count(codes, n_groups):
    return np.bincount(codes, minlength=n_groups) if len(codes) else np.zeros(n_groups, dtype=np.int64)


# ---------------------------------------------------------------------------
# Trial filters per analysis unit
# ---------------------------------------------------------------------------
# A trial filter is evaluated on each analysis unit's own trials (one file, or
# one participant when files are merged), never on the pooled data. Pandas
# expressions such as `rt > [0.3, 0.5]` or `choice in banned` give different
# answers, or fail, depending on which rows they see; evaluating them per unit
# keeps every result independent of the other participants in the upload.

# Status of one query for one unit. UNDECIDED: the expression did not give a
# plain true/false column (e.g. a text column of True and blanks), so only the
# full query of each condition can say what it selects.
NOT_REACHED, SELECTED, EMPTY, SKIPPED, FAILED, UNDECIDED = 0, 1, 2, 3, 4, 5
STATUS_NAMES = {NOT_REACHED: "not reached", SELECTED: "selected trials", EMPTY: "selected no trials",
                SKIPPED: "skipped", FAILED: "failed", UNDECIDED: "undecided"}
# Stages whose failure leaves a result blank. "pre-filter count" only feeds the
# optional count columns.
REQUIRED_STAGES = ("condition list", "trial filter", "outlier base", "denominator", "numerator")
DIAGNOSTIC_STAGES = ("pre-filter count",)
STAGE_LABELS = {
    "condition list": "trial filter (listing conditions)",
    "trial filter": "trial filter",
    "outlier base": "trial filter for the Global outlier bounds",
    "denominator": "trial filter (denominator)",
    "numerator": "numerator",
    "pre-filter count": "condition count before the filter",
}


class DisallowedExpression(ValueError):
    """An expression _check_expr_safety() rejects; never passed to pandas."""
    def __init__(self, expression):
        super().__init__(
            "Francis does not allow this expression. Only column names, numbers, text, "
            "comparisons, arithmetic and lists are allowed: no method calls (such as "
            "`.str.contains`) or attribute access.")
        self.expression = expression


class ExpressionError(ValueError):
    """A user expression that Francis stops with its own message (shown as it
    is): a name that isn't a column, text ordered as text, or a filter that
    gives numbers instead of True/False."""


def error_text(error):
    """pandas' error, as shown to the user: 'TypeError: message'."""
    if isinstance(error, (DisallowedExpression, ExpressionError)):
        return str(error)
    message = " ".join(str(error).split())
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


# ---------------------------------------------------------------------------
# What a user expression refers to
# ---------------------------------------------------------------------------
# pandas resolves a name in an expression to a column, but also to its own
# names: `index` and `ilevel_0` give the row labels (after collation, row
# numbers across all participants), `columns` the column names. A backticked
# name is looked up by its cleaned form, so `2back` can give a column called
# BACKTICK_QUOTED_STRING_2back and a fullwidth `ｉｎｄｅｘ` header the row labels.
# Every name in a filter, Custom Formula or Recode rule must therefore be the
# column of exactly that name; only bare `inf` / `Inf` (infinity) are allowed
# besides, as pandas always reads them as infinity.

# Backtick-quoted column names (e.g. `2back`), quote-aware like pandas' own
# tokenizer: a backtick inside a quoted text value (label == "`go`") is part
# of the text, not the start of a column name.
BACKTICK_RE = re.compile(r"""('(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")|`[^`]*`""")
INFINITY_NAMES = ('inf', 'Inf')


def _pandas_booleans(text):
    """text with `&` / `|` written `and` / `or`, as pandas' parser rewrites
    them before parsing: `rt > limit & trial > 0` is (rt > limit) and
    (trial > 0) to pandas, not rt > (limit & trial) > 0 as in Python."""
    if '&' not in text and '|' not in text:
        return text
    try:
        tokens = [(tokenize.NAME, {'&': 'and', '|': 'or'}[tok.string])
                  if tok.type == tokenize.OP and tok.string in ('&', '|') else (tok.type, tok.string)
                  for tok in tokenize.generate_tokens(io.StringIO(text).readline)]
        return tokenize.untokenize(tokens)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return text   # unreadable: ast.parse reports it


@functools.lru_cache(maxsize=512)
def parse_expression(expression):
    """(parsed expression, {placeholder: backticked column name}), read as
    pandas reads it (`&` / `|` as `and` / `or`). Each backticked name becomes
    an identifier that occurs nowhere in the text, even after Python's NFKC
    normalisation of names. Raises SyntaxError / ValueError for text that
    doesn't parse. Callers must not change the tree."""
    backticked = []
    prefix, text = '_fg_col_', unicodedata.normalize('NFKC', expression)
    while prefix in text:
        prefix += 'x'

    def placeholder(match):
        if match.group(1):
            return match.group(1)
        backticked.append(match.group(0)[1:-1])
        return f"{prefix}{len(backticked) - 1}_"
    tree = ast.parse(_pandas_booleans(BACKTICK_RE.sub(placeholder, expression)), mode='eval')
    return tree, {f"{prefix}{i}_": name for i, name in enumerate(backticked)}


def expression_names(tree, placeholders):
    """(Name node, column name, backticked) for each name used as a value
    (not the maths functions a formula calls)."""
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and id(node) not in called:
            if node.id in placeholders:
                yield node, placeholders[node.id], True
            else:
                yield node, node.id, False


def is_infinity(name, backticked):
    return not backticked and name in INFINITY_NAMES


@functools.lru_cache(maxsize=16)
def _pandas_columns(labels):
    """The column pandas gives for each name it looks up (DataFrame.eval's
    cleaned column resolvers: integer labels skipped, later columns win)."""
    return {clean_column_name(k): k for k in labels if not isinstance(k, int)}


def name_issue(columns, expression):
    """Why the expression can't be evaluated on columns, or None: a name that
    isn't a column, or a column that pandas would not give for its name."""
    try:
        tree, placeholders = parse_expression(expression)
    except (SyntaxError, ValueError):
        return None   # pandas reports it
    pandas_columns = None
    for _, name, backticked in expression_names(tree, placeholders):
        if is_infinity(name, backticked):
            continue
        if name not in columns:
            return f"there is no column `{name}`."
        if pandas_columns is None:
            pandas_columns = _pandas_columns(tuple(columns))
        key = unicodedata.normalize('NFKC', clean_column_name(name)) if backticked else name
        # pandas reads `inf` as infinity even when backticked and a column has that name.
        given = None if key in INFINITY_NAMES else pandas_columns.get(key)
        if not (isinstance(given, str) and given == name):
            other = ("infinity. Rename the column" if key in INFINITY_NAMES
                     else f"the column `{given}`. Rename one of the two columns" if given is not None
                     else "something other than this column. Rename the column (letters, digits and "
                          "underscores are safe)")
            return f"the column `{name}` can't be used in an expression: pandas would read `{name}` as {other}."
    return None


# Ordering text: Python compares text alphabetically, so on a column read as
# text (some trials hold text instead of a number) `rt > limit` compares
# '1000' > '250' (False) and `participant >= '10'` selects '9'. Ordering is
# stopped where both sides are text and either looks like a number (also
# with one decimal comma or thousands grouping: '9,5', '10,000',
# '1.234.567'); words, ISO dates and version labels ('2025.2.1') still order
# alphabetically. Checked on the rows the expression is evaluated on: after
# timeout trials are excluded, a column read as text may hold only numbers,
# and ordering them is correct.
_ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_NUMBER_TEXT = re.compile(r'\s*[+-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d{1,3}(?:\.\d{3})+(?:,\d*)?'
                          r'|\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?\s*')
NOT_TEXT, TEXT, NUMBER_TEXT = 0, 1, 2


def is_text_dtype(dtype):
    """object (text as Francis reads it) or a pandas text extension dtype."""
    return getattr(dtype, 'kind', None) in ('O', 'S', 'U')


def _may_be_text(node, frame, placeholders, infinity):
    """Whether an operand can give text on frame (cheap, from the dtypes)."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        name = placeholders.get(node.id, node.id)
        if (infinity and is_infinity(name, node.id in placeholders)) or name not in frame.columns:
            return False
        column = frame[name]
        return isinstance(column, pd.Series) and is_text_dtype(column.dtype)
    if isinstance(node, ast.BinOp):
        return (_may_be_text(node.left, frame, placeholders, infinity)
                or _may_be_text(node.right, frame, placeholders, infinity))
    if isinstance(node, (ast.List, ast.Tuple)):   # per-trial values, e.g. rt > ['250', '300']
        return any(_may_be_text(elt, frame, placeholders, infinity) for elt in node.elts)
    return False   # comparisons, and/or/not, maths functions


def _operand_values(frame, node, placeholders, infinity):
    """An operand's values on frame, each name bound to exactly its column
    (bare inf / Inf the constant if infinity); None if it can't be evaluated
    (the expression's own evaluation reports why)."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple)):
        if not all(isinstance(elt, ast.Constant) for elt in node.elts):
            return None
        values = np.empty(len(node.elts), dtype=object)
        values[:] = [elt.value for elt in node.elts]
        return values
    if not frame.columns.is_unique:
        return None
    if isinstance(node, ast.Name):
        return frame[placeholders.get(node.id, node.id)]
    node = copy.deepcopy(node)
    internal = {}
    for name_node, name, backticked in expression_names(node, placeholders):
        if not (infinity and is_infinity(name, backticked)):
            if name not in frame.columns:
                return None
            name_node.id = internal.setdefault(name, f"_fg_value_{len(internal)}_")
    columns = frame.loc[:, list(internal)].set_axis(list(internal.values()), axis=1)
    try:
        return columns.eval(ast.unparse(node), engine='python', local_dict={}, global_dict={}, target=None)
    except Exception:
        return None


_TEXT_KINDS = {}   # text -> TEXT / NUMBER_TEXT, shared across participants and filters


def _text_kind(value):
    if not isinstance(value, str):
        return NOT_TEXT
    kind = _TEXT_KINDS.get(value)
    if kind is None:
        if len(_TEXT_KINDS) >= 100_000:
            _TEXT_KINDS.clear()
        kind = _TEXT_KINDS[value] = NUMBER_TEXT if _NUMBER_TEXT.fullmatch(value) else TEXT
    return kind


def _objects(values):
    """An operand's values as an object array, or None for a single value."""
    if isinstance(values, pd.Series):
        return values.to_numpy(dtype=object)
    if isinstance(values, np.ndarray):
        return values.astype(object, copy=False)
    return None


def _distinct_kinds(objects):
    """The kinds of an array's distinct values (each text matched once)."""
    try:
        distinct = pd.unique(objects)
    except TypeError:   # unhashable values
        distinct = objects
    return {_text_kind(value) for value in distinct}


def _orders_number_text(left, right):
    """True if some row compares two texts and either looks like a number
    (rows paired as pandas pairs them; lengths that differ fail in pandas).
    Decided from the distinct values where possible (a column against one
    value, or no number-like text on either side)."""
    left_objects, right_objects = _objects(left), _objects(right)
    if left_objects is None and right_objects is None:
        kinds = (_text_kind(left), _text_kind(right))
        return NOT_TEXT not in kinds and NUMBER_TEXT in kinds
    if left_objects is None or right_objects is None:
        value = left if left_objects is None else right
        objects = right_objects if left_objects is None else left_objects
        kind = _text_kind(value)
        if kind == NOT_TEXT:
            return False
        kinds = _distinct_kinds(objects)
        return NUMBER_TEXT in kinds if kind == TEXT else bool(kinds & {TEXT, NUMBER_TEXT})
    if len(left_objects) != len(right_objects):
        return False
    left_kinds, right_kinds = _distinct_kinds(left_objects), _distinct_kinds(right_objects)
    if NOT_TEXT in left_kinds and len(left_kinds) == 1 or NOT_TEXT in right_kinds and len(right_kinds) == 1:
        return False
    if NUMBER_TEXT not in left_kinds | right_kinds:
        return False
    return any(_text_kind(a) != NOT_TEXT and _text_kind(b) != NOT_TEXT
               and NUMBER_TEXT in (_text_kind(a), _text_kind(b))
               for a, b in zip(left_objects, right_objects))


def text_columns_listed(names):
    quoted = [f"`{name}`" for name in names]
    listed = quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"
    return f"{listed} {'is' if len(names) == 1 else 'are'} read as text because some trials hold text rather than a number"


def text_ordering_issue(frame, expression, infinity=True):
    """Why an ordering in the expression would compare numbers as text on
    frame's rows, or None. infinity: bare inf / Inf is the constant (as pandas
    reads it in filters and Custom Formula), not a column (Recode outputs)."""
    try:
        tree, placeholders = parse_expression(expression)
    except (SyntaxError, ValueError):
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        for op, a, b in zip(node.ops, operands, operands[1:]):
            if not (isinstance(op, _ORDERING) and _may_be_text(a, frame, placeholders, infinity)
                    and _may_be_text(b, frame, placeholders, infinity)):
                continue
            left = _operand_values(frame, a, placeholders, infinity)
            right = _operand_values(frame, b, placeholders, infinity)
            if left is None or right is None or not _orders_number_text(left, right):
                continue
            names = list(dict.fromkeys(
                name for side in (a, b) for _, name, backticked in expression_names(side, placeholders)
                if not (infinity and is_infinity(name, backticked)) and is_text_dtype(frame[name].dtype)))
            start = (f"{text_columns_listed(names)}, and on text" if names
                     else "Quoted numbers are text, and on text")
            return (f"{start} `<` and `>` compare alphabetically ('1000' comes before '250'). To compare "
                    "numbers, write them without quotes and compare numeric columns: a New Column — Arithmetic "
                    "block reads the numbers and leaves the text blank (e.g. Difference (A − B), then filter "
                    "the new column with `> 0`; for one column of positive numbers such as RTs, "
                    "Absolute Value (|A|)).")
    return None


def check_expression(frame, expression):
    """Raise ExpressionError if the expression can't be evaluated on frame as
    written (see name_issue and text_ordering_issue)."""
    issue = name_issue(frame.columns, expression) or text_ordering_issue(frame, expression)
    if issue:
        raise ExpressionError(issue)


NUMBERS_NOT_TRUE_FALSE = ("This gives numbers, not True or False for each trial. Compare with a value instead, "
                          "e.g. `corr == 1` rather than `corr`.")


def _all_numbers(values):
    values = [v for v in values if not (v is None or (isinstance(v, float) and v != v))]
    return len(values) > 0 and all(
        isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, (bool, np.bool_))
        for v in values)


def gives_numbers(result):
    """True for a number, a column of numbers or a list of numbers (not
    True/False): pandas' query would read them as row labels."""
    if isinstance(result, (list, tuple)):
        return _all_numbers(result)
    if isinstance(result, np.ndarray):
        return result.dtype.kind in 'iufc' or (result.dtype == object and _all_numbers(result))
    if isinstance(result, pd.Series):
        if result.dtype.kind in 'iufc':
            return True
        if result.dtype == object:
            values = result.dropna()
            return len(values) > 0 and all(
                isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, (bool, np.bool_))
                for v in values)
        return False
    return (isinstance(result, (int, float, np.integer, np.floating))
            and not isinstance(result, (bool, np.bool_)))


def query_frame(frame, expression, engine=None):
    """frame.query(expression) with an isolated scope (no @variables), after
    check_expression, refusing a result of numbers (row labels to pandas)."""
    check_expression(frame, expression)
    result = frame.eval(expression, engine=engine, local_dict={}, global_dict={}, target=None)
    if gives_numbers(result):
        raise ExpressionError(NUMBERS_NOT_TRUE_FALSE)
    try:   # as DataFrame.query selects the rows
        return frame.loc[result]
    except ValueError:
        return frame[result]


def query_unit(frame, expression, is_safe):
    """frame.query with an isolated scope (no @variables), as the original."""
    if not is_safe(expression):
        raise DisallowedExpression(expression)
    return query_frame(frame, expression)


class AnalysisUnits:
    """The results rows of a frame: groupby(group_col) order, rows per unit.

    Rows without a unit (missing participant ID) belong to no unit, exactly as
    in the per-participant calculation."""

    def __init__(self, df, group_col):
        grouped = df.groupby(group_col)
        self.sizes = grouped.size()          # same order as iterating the groupby
        self.ids = list(self.sizes.index)
        self.n = len(self.ids)
        # pandas 2.3 gives NaN for rows without a group key.
        self.codes = grouped.ngroup().fillna(-1).astype(np.int64).to_numpy()
        order = np.argsort(self.codes, kind='stable')
        bounds = np.searchsorted(self.codes[order], np.arange(self.n + 1))
        self._positions = [order[bounds[i]:bounds[i + 1]] for i in range(self.n)]
        self.n_rows = len(df)
        # The names DataFrame.eval gives the columns (later columns win, as in
        # its dict), or None when labels repeat (then the frame's own eval).
        self.column_names = None
        if df.columns.is_unique:
            self.column_names = {clean_column_name(k): i for i, k in enumerate(df.columns)
                                 if not isinstance(k, int)}

    def positions(self, i, base=None):
        """Row positions of unit i in original order, optionally only base rows."""
        pos = self._positions[i]
        return pos if base is None else pos[base[pos]]

    def count(self, mask):
        """Rows per unit where mask is true."""
        return _count(self.codes[mask & (self.codes >= 0)], self.n)


def unit_keep_values(df, units, group_col, keep_cols, name_col):
    """Each unit's value of the identity and metadata columns (keep_cols), in
    the units' order: the unit's file names joined with ' | ' (several files
    per participant), otherwise the value in the unit's first row. df must
    have a unique index."""
    pids = units.ids
    keep_vals = {}
    for k in keep_cols:
        if k not in df.columns:
            continue
        if k == name_col and k == group_col:
            keep_vals[k] = [str(p) for p in pids]
        elif k == name_col:
            sub = df[[group_col, k]].dropna(subset=[k]).drop_duplicates()
            joined = sub.groupby(group_col)[k].agg(lambda s: ' | '.join(str(f) for f in s))
            keep_vals[k] = [joined.get(p, '') for p in pids]
        else:
            first = df.loc[units.codes >= 0].drop_duplicates(subset=[group_col])   # first row of each group
            fmap = dict(zip(first[group_col], first[k]))
            keep_vals[k] = [fmap[p] for p in pids]
    return keep_vals


def unit_frame(df, positions):
    """The unit's rows as the per-participant calculation sees them."""
    if len(positions) and positions[-1] - positions[0] + 1 == len(positions):
        return df.iloc[positions[0]:positions[-1] + 1]
    return df.iloc[positions]


class _UnitColumns(MutableMapping):
    """The column resolvers DataFrame.eval builds for a frame (a dict of
    cleaned name -> column), but each column is made only when the expression
    asks for it. DataFrame.eval builds one Series per column on every call
    (about 17 ms for a 92-column PsychoPy file), which dominated the
    per-participant evaluation. Like that dict, it accepts the values pandas
    writes back while resolving names."""
    __slots__ = ('frame', 'names', 'made')

    def __init__(self, frame, names):
        self.frame, self.names, self.made = frame, names, {}

    def __getitem__(self, key):
        if key not in self.made:
            self.made[key] = self.frame.iloc[:, self.names[key]]   # KeyError: not a column
        return self.made[key]

    def __setitem__(self, key, value):
        self.made[key] = value

    def __delitem__(self, key):
        if key not in self:
            raise KeyError(key)
        self.made[key] = None
        self.names = {k: v for k, v in self.names.items() if k != key}
        del self.made[key]

    def __iter__(self):
        yield from self.names
        yield from (k for k in self.made if k not in self.names)

    def __len__(self):
        return len(self.names) + sum(k not in self.names for k in self.made)

    def __contains__(self, key):
        return key in self.names or key in self.made


def eval_unit(sub, expression, column_names):
    """sub.eval(expression) exactly as DataFrame.query evaluates it (isolated
    scope, no target): the same resolvers in the same order, from pandas' own
    eval, with the column resolvers made on demand."""
    if column_names is None:
        return sub.eval(expression, local_dict={}, global_dict={}, target=None)
    return pd.eval(expression, resolvers=(_UnitColumns(sub, column_names), sub._get_index_resolvers()),
                   local_dict={}, global_dict={}, target=None)


class UnitSelection:
    """One expression evaluated on each unit's own rows.

    mask: rows selected by units whose evaluation gave a true/false column.
    status: per unit SELECTED, EMPTY, FAILED, UNDECIDED (or NOT_REACHED).
    errors: unit index -> pandas' error text."""
    __slots__ = ('expression', 'mask', 'status', 'errors')

    def __init__(self, expression, mask, status, errors):
        self.expression, self.mask, self.status, self.errors = expression, mask, status, errors

    def failed(self):
        return self.status == FAILED

    def first_error(self, indices=None):
        for i in (sorted(self.errors) if indices is None else indices):
            if i in self.errors:
                return self.errors[i]
        return ''


SELECTION_CACHE_SIZE = 32


def select_units_steps(df, units, expression, *, is_safe, base=None, cache=None, key=None, only=None):
    """Evaluate expression on every unit's rows (restricted to base rows).

    Yields progress. A cached selection is reused only for the same frame,
    expression and row population (key names the population). only: units to
    evaluate; the others are NOT_REACHED (never cached)."""
    cache_key = (expression, key)
    if cache is not None and only is None and cache_key in cache:
        return cache[cache_key]
    mask = np.zeros(units.n_rows, dtype=bool)
    status = np.full(units.n, NOT_REACHED, dtype=np.int8)
    errors = {}
    targets = range(units.n) if only is None else np.flatnonzero(only)
    unusable = (error_text(DisallowedExpression(expression)) if not is_safe(expression)
                else name_issue(df.columns, expression))
    if unusable:
        for i in targets:
            status[i], errors[i] = FAILED, unusable
    else:
        for step, i in enumerate(targets):
            if step % 32 == 0:
                yield step, len(targets), "Applying trial filters"
            pos = units.positions(i, base)
            sub = unit_frame(df, pos)
            try:
                if issue := text_ordering_issue(sub, expression):
                    raise ExpressionError(issue)
                # What DataFrame.query evaluates before selecting the rows.
                result = eval_unit(sub, expression, units.column_names)
                if gives_numbers(result):
                    raise ExpressionError(NUMBERS_NOT_TRUE_FALSE)
            except MemoryError:
                raise
            except Exception as error:
                status[i], errors[i] = FAILED, error_text(error)
                continue
            if (isinstance(result, pd.Series) and result.dtype == np.bool_
                    and len(result) == len(sub) and result.index.equals(sub.index)):
                values = result.to_numpy()
                mask[pos] = values
                status[i] = SELECTED if values.any() else EMPTY
            else:
                status[i] = UNDECIDED
    selection = UnitSelection(expression, mask, status, errors)
    if cache is not None and only is None:
        while len([k for k in cache if isinstance(k, tuple)]) >= SELECTION_CACHE_SIZE:
            cache.pop(next(k for k in cache if isinstance(k, tuple)))
        cache[cache_key] = selection
    return selection


def generated_group_logic(row, fmt):
    """The condition part Francis generates from the grouping values, or None."""
    cols, values = row.get('group_cols'), row.get('row_values')
    if not isinstance(cols, list) or not cols or not isinstance(values, dict):
        return None
    try:
        return " and ".join(f"`{col}` == {fmt(values[col])}" for col in cols)
    except KeyError:
        return None


def generated_values_logic(target, values_text, fmt, parse):
    """`target` in [values], as the Proportions tab generates it, or None."""
    if not isinstance(target, str) or not isinstance(values_text, str):
        return None
    try:
        values = parse(values_text)
    except Exception:
        return None
    return f"`{target}` in [" + ", ".join(fmt(v) for v in values) + "]"


def condition_rows(frame, row):
    """Rows holding the condition's grouping values (all rows if ungrouped).

    A unit is *applicable* to a condition when it has such rows: only those
    units decide whether a condition's filter failed for everyone."""
    mask = np.ones(len(frame), dtype=bool)
    cols, values = row.get('group_cols'), row.get('row_values')
    if isinstance(cols, list) and cols and isinstance(values, dict):
        for col in cols:
            if col not in frame.columns or col not in values:
                return np.zeros(len(frame), dtype=bool)
            mask &= (frame[col] == values[col]).to_numpy(dtype=bool)
    return mask


def text_of(value):
    return value.strip() if isinstance(value, str) else ''


def user_filter_text(row, mode):
    """What the user asked for: their filter text and Exclude error trials."""
    if mode == "RT":
        text = row.get('Text_Filter')
        text = text.strip() if isinstance(text, str) else text_of(row.get('Extra_Logic'))
        errors = text_of(row.get('Error_Filter'))
        return text, errors
    return text_of(row.get('Extra_Logic')), ''


class FilterOutcomes:
    """What happened to each condition's queries, per unit and stage.

    Distinguishes successful selections, successful empty selections, skipped
    stages and failed evaluations; never inferred from blank or zero results.
    Filled by one calculation engine; a calculation that is abandoned for the
    compatibility path leaves no trace here."""

    def __init__(self, mode):
        self.mode = mode
        self.tab = None
        self.units = []
        self.conditions = {}      # name -> {'block', 'filter', 'errors_filter', 'stages'}
        self.discovery = []       # failures while listing conditions (before naming)

    def set_units(self, units):
        self.units = list(units)
        self.conditions = {}

    def _stage(self, row, stage, expression):
        name = row['Condition_Name']
        entry = self.conditions.get(name)
        if entry is None:
            text, errors = user_filter_text(row, self.mode)
            block = row.get('block_num')
            entry = self.conditions[name] = {
                'block': int(block) if isinstance(block, (int, np.integer, float)) and block == block else None,
                'filter': text, 'errors_filter': errors, 'stages': {}, 'row': row}
        stages = entry['stages']
        if stage not in stages:
            n = len(self.units)
            # applicable stays None (deferred) unless a query of the condition
            # failed: only then does it decide anything (resolve_applicability).
            stages[stage] = {'status': np.zeros(n, dtype=np.int8), 'applicable': None,
                             'errors': {}, 'expression': expression}
        return stages[stage]

    def record(self, row, stage, expression, unit, status, error=None):
        s = self._stage(row, stage, expression)
        s['status'][unit] = status
        if error is not None:
            s['errors'][unit] = error

    def record_all(self, row, stage, expression, status, errors=None):
        if not np.any(np.asarray(status) != NOT_REACHED):
            return   # no unit reached this stage (as in the per-participant engine)
        s = self._stage(row, stage, expression)
        s['status'][:] = status
        s['errors'].update(errors or {})

    def resolve_applicability(self, df, units):
        """Which units each stage applies to, for conditions with a failed
        query; the same rule for both engines, on the frame they analysed.

        A unit is applicable to a condition if its rows (its eligible rows,
        for Proportions with no-response exclusion) hold the condition's
        grouping values; to the outlier base if, in addition, its condition
        selection succeeded; to the numerator if it reached it (denominator
        at least the minimum)."""
        eligible_masks = {}
        for entry in self.conditions.values():
            stages = entry['stages']
            if not any((s['status'] == FAILED).any() for s in stages.values()):
                continue
            row = entry['row']
            rows = condition_rows(df, row) & (units.codes >= 0)
            rt_col = row.get('rt_col_for_timeouts') if self.mode == "Error" else None
            if isinstance(rt_col, str) and rt_col and rt_col in df.columns:
                if rt_col not in eligible_masks:
                    eligible_masks[rt_col] = pd.to_numeric(df[rt_col], errors='coerce').notna().to_numpy()
                rows &= eligible_masks[rt_col]
            has_rows = units.count(rows) > 0
            primary = stages.get("trial filter" if self.mode == "RT" else "denominator")
            selected_ok = (primary['status'] != FAILED) if primary is not None else np.ones(len(has_rows), bool)
            for stage, s in stages.items():
                if stage == "numerator":
                    s['applicable'] = (s['status'] != NOT_REACHED) & (s['status'] != SKIPPED)
                elif stage == "outlier base":
                    s['applicable'] = has_rows & selected_ok
                else:
                    s['applicable'] = has_rows.copy()

    def add_discovery(self, notes):
        self.discovery.extend(notes)

    # --- summaries -------------------------------------------------------
    def blocking(self):
        """(condition, stage) pairs whose required query failed for every
        applicable unit that reached the stage (at least one failure)."""
        found = []
        for name, entry in self.conditions.items():
            for stage, s in entry['stages'].items():
                if stage not in REQUIRED_STAGES:
                    continue
                if s['applicable'] is None:
                    continue           # nothing failed in this condition
                reached = s['applicable'] & (s['status'] != NOT_REACHED) & (s['status'] != SKIPPED)
                failed = reached & (s['status'] == FAILED)
                if failed.any() and failed.sum() == reached.sum():
                    found.append(self._item(name, entry, stage, s, failed, reached))
        return found

    def failures(self):
        """Every failed query that did not block, grouped per condition and stage."""
        blocked = {(b['condition'], b['stage']) for b in self.blocking()}
        found = []
        for name, entry in self.conditions.items():
            for stage, s in entry['stages'].items():
                failed = s['status'] == FAILED
                if failed.any() and (name, stage) not in blocked:
                    applicable = s['applicable'] if s['applicable'] is not None else np.zeros(len(failed), bool)
                    reached = applicable & (s['status'] != NOT_REACHED) & (s['status'] != SKIPPED)
                    found.append(self._item(name, entry, stage, s, failed, reached))
        return found

    def _item(self, name, entry, stage, s, failed, reached):
        idx = list(np.flatnonzero(failed))
        return {'tab': self.tab, 'mode': self.mode, 'block': entry['block'], 'condition': name,
                'stage': stage, 'expression': s['expression'], 'filter': entry['filter'],
                'errors_filter': entry['errors_filter'],
                'units': [(self.units[i], s['errors'].get(i, '')) for i in idx],
                'applicable': [bool(s['applicable'][i]) if s['applicable'] is not None else False
                               for i in idx],
                'n_reached': int(reached.sum()), 'n_failed': len(idx)}

class NeedsPerUnitQueries(Exception):
    """A filter gave no plain true/false column for some unit: only the full
    query of each condition, run per participant, can say what it selects."""


def analyze_vectorised_steps(ns, df, blocks, group_col, keep_cols, settings, mode="RT", name_col='file_name',
                       exact=True, outcomes=None, selection_cache=None):
    st = ns["st"]
    is_safe = ns["_check_expr_safety"]
    fmt = ns["fmt_query_value"]
    # No speculative warnings: the original path reports them if this fails.
    def safe_query(frame, expression):
        if not is_safe(expression):
            raise ValueError("Filter requires legacy error reporting")
        return query_frame(frame, expression)

    def generated_mask(expression):
        """A Francis-generated condition clause on the whole frame: equality
        and list membership work row by row, so pooling cannot change them."""
        result = safe_query_eval(expression)
        if not (isinstance(result, pd.Series) and result.dtype == np.bool_ and len(result) == len(df)):
            raise ValueError("Generated clause did not give a true/false column")
        return result.to_numpy()

    without_backticks = ns["_without_backticks"]

    def same_query(full, *parts):
        """True if full parses exactly as ({part}) and ({part}) ...: only then
        may the parts be evaluated separately (a comment or stray quote in a
        part could change how the assembled query is read)."""
        try:
            tree = ast.parse(without_backticks(full), mode='eval').body
            pieces = [ast.parse(without_backticks(p), mode='eval').body for p in parts]
        except (SyntaxError, ValueError):
            return False
        return ast.dump(tree) == ast.dump(ast.BoolOp(op=ast.And(), values=pieces))

    def safe_query_eval(expression):
        if not is_safe(expression):
            raise ValueError("Filter requires legacy error reporting")
        check_expression(df, expression)
        return df.eval(expression, local_dict={}, global_dict={}, target=None)

    if not blocks:
        return pd.DataFrame()

    # Condition names: identical to the original.
    final_configs, tracker = [], {}
    for row in blocks:
        row = dict(row)
        base = row['Condition_Name']
        if base in tracker:
            tracker[base] += 1
            row['Condition_Name'] = f"{base}_{tracker[base]}"
        else:
            tracker[base] = 1
        final_configs.append(row)
    # Read each condition's settings exactly as the original does: as rows of
    # one DataFrame, where a setting missing from some blocks becomes NaN
    # (which .get() returns, and which counts as true).
    final_configs = [r for _, r in pd.DataFrame(final_configs).iterrows()]

    source_df = df
    if not df.index.is_unique:
        df = df.reset_index(drop=True)
    units = AnalysisUnits(df, group_col)
    sizes = units.sizes                           # same order as iterating the groupby
    pids = units.ids
    G = units.n
    if outcomes is None:
        outcomes = FilterOutcomes(mode)
    outcomes.set_units(pids)
    # Selections cached by the page for this frame and grouping (positional
    # masks, so the index reset above does not affect them).
    # Otherwise a cache for this run: a block's conditions share its filter.
    cache = (selection_cache if isinstance(selection_cache, dict)
             and selection_cache.get('__frame__') is source_df
             and selection_cache.get('__group__') == group_col else {})
    # Group number per row; rows with no group key get -1.
    code_of = pd.Series(units.codes, index=df.index)

    def codes_for(frame):
        c = code_of.loc[frame.index].to_numpy()
        return c[c >= 0]

    # Filters see the frame as the user's data has it; selections are
    # positional. (Row labels are not available to filters: `index` must be a
    # column, see name_issue.)
    def per_unit(expression, base=None, key=None):
        selection = yield from select_units_steps(source_df, units, expression, is_safe=is_safe, base=base,
                                                  cache=cache, key=key)
        if (selection.status == UNDECIDED).any():
            raise NeedsPerUnitQueries(expression)
        return selection

    def per_unit_now(expression, base=None, key=None):
        selection = _finish(select_units_steps(source_df, units, expression, is_safe=is_safe, base=base,
                                               cache=cache, key=key))
        if (selection.status == UNDECIDED).any():
            raise NeedsPerUnitQueries(expression)
        return selection

    # Eligible rows for Proportions blocks that exclude no-response trials.
    eligible_masks = {}

    def eligible_rows(rt_col):
        if not (isinstance(rt_col, str) and rt_col and rt_col in df.columns):
            return None
        if rt_col not in eligible_masks:
            eligible_masks[rt_col] = pd.to_numeric(df[rt_col], errors='coerce').notna().to_numpy()
        return eligible_masks[rt_col]

    # Trial funnel: per-block, per-unit counts for the summary shown after a
    # preview. Purely informational; any failure here only drops the summary.
    unit_codes = units.codes
    funnel, funnel_ok = {}, True
    funnel_failed = {}   # block -> units with a failed filter (left out of the funnel)

    def funnel_block(row):
        key = int(row['block_num'])
        if key in funnel:
            return funnel[key]
        # Trials a block can use: a unit (participant/file) and, when grouped,
        # values in every grouping column (conditions skip missing values).
        gcols = row.get('group_cols')
        mask = unit_codes >= 0
        if isinstance(gcols, list) and gcols:
            mask = mask & df[gcols].notna().all(axis=1).to_numpy()
        extra = text_of(row.get('Extra_Logic'))
        # RT blocks record the user's filter and the error-trial exclusion
        # separately; Extra_Logic is their combination.
        text = row.get('Text_Filter')
        text = text.strip() if isinstance(text, str) else extra
        errors = text_of(row.get('Error_Filter'))
        zeros = np.zeros(G, dtype=np.int64)
        base = _count(unit_codes[mask], G)
        entry = {"base": base, "has_filter": bool(text)}
        failed = funnel_failed.setdefault(key, np.zeros(G, dtype=bool))
        if mode == "RT":
            after_errors = base
            if errors:
                sel = per_unit_now(errors)
                failed |= sel.failed()
                after_errors = units.count(mask & sel.mask)
            entry.update(post=zeros, kept_dv=zeros, final=zeros, outliers=False, exclude_zero=False,
                         error_step=bool(errors), after_errors=after_errors)
        else:
            # Same order as the calculation: no-response trials, then the filter.
            entry.update(no_response=False, no_resp=zeros, den=zeros)
            rt_col = row.get('rt_col_for_timeouts')
            eligible = eligible_rows(rt_col)
            if eligible is not None:
                entry.update(no_response=True, no_resp=units.count(mask & ~eligible))
                mask = mask & eligible
            if extra:
                sel = per_unit_now(extra, eligible, None if eligible is None else ('eligible', rt_col))
                failed |= sel.failed()
                entry["post"] = units.count(mask & sel.mask)
            else:
                entry["post"] = units.count(mask)
        funnel[key] = entry
        return entry

    # Per-participant keep-column values.
    keep_vals = unit_keep_values(df, units, group_col, keep_cols, name_col)

    # Text DVs are classified once per analysis, not once per condition.
    dv_kinds = {}

    def dv_kind_of(column):
        if column not in dv_kinds:
            dv_kinds[column] = ns['dv_kind'](df[column])
        return dv_kinds[column]

    def statuses(failed, counts):
        out = np.where(counts > 0, SELECTED, EMPTY).astype(np.int8)
        out[failed] = FAILED
        return out

    # Per-condition results, as plain per-participant lists.
    per_cond = []
    skipped_items_by_pid = [[] for _ in range(G)]
    for condition_i, row in enumerate(final_configs):
        yield condition_i, len(final_configs), "Analysing conditions"
        c_name = row['Condition_Name']
        # fail_stage per unit: -1 = no failure; otherwise how far the original
        # got before the failed query, so the output keeps exactly the count
        # columns it had written (RT: 0 = none, 2 = filter and DV counts;
        # Proportions: 0 = none, 1 = denominator count).
        r = {"row": row, "c_name": c_name, "fail_stage": np.full(G, -1, dtype=np.int8)}
        per_cond.append(r)
        fail_stage = r["fail_stage"]
        if mode == "RT":
            c_dv, c_meas = row['Dependent_Var'], row['Measure']
            no_dv = c_dv == NO_DV
            text_count = False
            if no_dv:
                c_meas = "Count"
            elif not pd.api.types.is_numeric_dtype(df[c_dv].dtype):
                # A Count only needs to know which trials have a value, so a
                # text DV runs here too (and gets the trial summary). Other
                # measures, and outlier bounds, keep the original path's
                # per-participant coercion and precision rules.
                if c_meas != "Count" or bool(row.get('enable_outliers', False)):
                    raise ValueError("Dependent variable requires per-participant coercion")
                text_count = True
            do_outlier = bool(row.get('enable_outliers', False)) and not no_dv
            o_scope = row.get('outlier_scope', 'Per Condition')
            o_method = row.get('outlier_method', 'Standard Deviation (SD)')
            o_thresh = row.get('outlier_thresh', 2.5)
            o_base_logic = row.get('Extra_Logic', '')
            excl_zero = c_meas in ["Mean", "Median"] and row.get('exclude_zero_dv', True)

            group_cols = row.get('group_cols')
            ungrouped = isinstance(group_cols, list) and not group_cols
            trial_filter = row['Filter_Logic']
            factor = text_of(row.get('Factor_Logic'))
            user = text_of(o_base_logic)
            generated = generated_group_logic(row, fmt)
            selection = None
            if ungrouped and not trial_filter:
                cond = df
                r["post"] = sizes.to_numpy()
            elif not user and factor and trial_filter == factor == generated:
                # Grouping values only: the whole-frame query is equivalent.
                cond = safe_query(df, trial_filter)
                r["post"] = _count(codes_for(cond), G)
            elif user and trial_filter == (f"({factor}) and ({user})" if factor else user) \
                    and (not factor or (factor == generated and same_query(trial_filter, factor, user))):
                # The user's filter on each unit's trials, combined with the
                # grouping values exactly as pandas combines the two parts.
                selection = yield from per_unit(user)
                keep = selection.mask & generated_mask(factor) if factor else selection.mask
                cond = df[keep]
                r["post"] = units.count(keep)
            else:
                selection = yield from per_unit(trial_filter)
                cond = df[selection.mask]
                r["post"] = units.count(selection.mask)
            failed = selection.failed() if selection is not None else np.zeros(G, dtype=bool)
            fail_stage[failed] = 0
            outcomes.record_all(row, "trial filter", trial_filter if isinstance(trial_filter, str) else '',
                                statuses(failed, r["post"]),
                                {i: selection.errors[i] for i in np.flatnonzero(failed)} if selection else None)
            r["pre"], r["pre_failed"] = None, np.zeros(G, dtype=bool)
            if settings['show_counts']:
                if ungrouped:
                    r["pre"] = sizes.to_numpy()
                elif row.get('Factor_Logic'):
                    if factor == generated:
                        r["pre"] = _count(codes_for(safe_query(df, row['Factor_Logic'])), G)
                    else:
                        fsel = yield from per_unit(row['Factor_Logic'])
                        r["pre"] = units.count(fsel.mask)
                        r["pre_failed"] = fsel.failed() & ~failed
                        if r["pre_failed"].any():
                            outcomes.record_all(
                                row, "pre-filter count", row['Factor_Logic'],
                                np.where(failed, NOT_REACHED, statuses(fsel.failed(), r["pre"])),
                                {i: fsel.errors[i] for i in np.flatnonzero(r["pre_failed"])})
            # No DV: every trial in the condition counts. Text Count: the
            # trials with a value, by the original path's rules (dv_kind,
            # dv_present); a column of numeric strings counts its numbers.
            if no_dv:
                v = pd.Series(1.0, index=cond.index)
            elif text_count and dv_kind_of(c_dv) in ('none', 'mixed'):
                v = pd.Series(1.0, index=cond.index).where(ns['dv_present'](cond[c_dv]))
            else:
                v = pd.to_numeric(cond[c_dv], errors='coerce')
            keep = v.notna()
            if excl_zero:
                keep &= v != 0
            v = v[keep]
            vc = codes_for(v)
            v = v[code_of.loc[v.index].to_numpy() >= 0]
            n_before = _count(vc, G)
            r["n_before"] = n_before

            has_bounds = np.zeros(G, dtype=bool)
            lower = np.full(G, np.nan)
            upper = np.full(G, np.nan)
            if do_outlier:
                if o_scope.startswith("Global"):
                    base_mask = None
                    if user:
                        # Never all trials: a unit whose base filter fails
                        # has no bounds and no result (the original rule).
                        bsel = selection if selection is not None and selection.expression == user \
                            else (yield from per_unit(user))
                        base_failed = bsel.failed() & ~failed
                        fail_stage[base_failed] = 2
                        base_mask = bsel.mask
                        base_counts = units.count(bsel.mask)
                        outcomes.record_all(
                            row, "outlier base", user,
                            np.where(failed, NOT_REACHED, statuses(bsel.failed(), base_counts)),
                            {i: bsel.errors[i] for i in np.flatnonzero(base_failed)})
                    base_df = df if base_mask is None else df[base_mask]
                    vb = pd.to_numeric(base_df[c_dv], errors='coerce').dropna()
                    if excl_zero:
                        vb = vb[vb != 0]
                    vb = vb[code_of.loc[vb.index].to_numpy() >= 0]
                    bc = codes_for(vb)
                    eligible = _count(bc, G) >= 4
                    if eligible.any():
                        sel = eligible[bc]
                        lo, up = ((yield from _bounds_exact(ns, vb[sel], bc[sel], o_method, o_thresh)) if exact
                                  else _bounds(vb[sel], bc[sel], o_method, o_thresh))
                        lower[lo.index], upper[up.index] = lo.to_numpy(), up.to_numpy()
                    tag = " (Global)"
                else:
                    eligible = n_before >= 4
                    if eligible.any():
                        sel = eligible[vc]
                        lo, up = ((yield from _bounds_exact(ns, v[sel], vc[sel], o_method, o_thresh)) if exact
                                  else _bounds(v[sel], vc[sel], o_method, o_thresh))
                        lower[lo.index], upper[up.index] = lo.to_numpy(), up.to_numpy()
                    tag = ""
                has_bounds = eligible
                for i in np.flatnonzero(~eligible & (fail_stage < 0)):
                    skipped_items_by_pid[i].append(f"{pids[i]}: {c_name}{tag}")
                # Apply bounds only where a participant has them.
                row_lo, row_up = lower[vc], upper[vc]
                inside = (v.to_numpy() >= row_lo) & (v.to_numpy() <= row_up)
                kept = np.where(has_bounds[vc], inside, True)
                v, vc = v[kept], vc[kept]
            r.update(has_bounds=has_bounds, lower=lower, upper=upper, do_outlier=do_outlier)

            n_final = _count(vc, G)
            r["n_final"] = n_final
            g = v.groupby(vc)
            if exact and c_meas in ("Mean", "Median", "Sum"):
                agg = pd.Series((yield from _measure_exact(v, vc, c_meas, G)))
            elif c_meas == "Mean":
                agg = g.mean().reindex(range(G))
            elif c_meas == "Median":
                agg = g.median().reindex(range(G))
            elif c_meas == "Sum":
                agg = g.sum().reindex(range(G), fill_value=0)
            else:
                agg = pd.Series(n_final, index=range(G))
            r["agg"] = agg.to_numpy()
            try:
                fb = funnel_block(row)
                fb["post"] = fb["post"] + r["post"]
                fb["kept_dv"] = fb["kept_dv"] + n_before
                fb["final"] = fb["final"] + n_final
                fb["outliers"] = fb["outliers"] or bool(do_outlier)
                fb["exclude_zero"] = fb["exclude_zero"] or bool(excl_zero)
                funnel_failed[int(row['block_num'])] |= fail_stage >= 0
            except Exception:
                funnel_ok = False
        else:  # Error
            rt_col = row.get('rt_col_for_timeouts', '')
            eligible = eligible_rows(rt_col) if rt_col else None
            base_key = None if eligible is None else ('eligible', rt_col)
            err_base = df if eligible is None else df[eligible]
            denominator = row['Filter_Logic_Denominator']
            user = text_of(row.get('Extra_Logic'))
            target = row.get('Target_Column')
            parse = ns['parse_values_string']
            den_logic = generated_values_logic(target, row.get('Denominator_Values'), fmt, parse)
            num_logic = generated_values_logic(target, row.get('Numerator_Values'), fmt, parse)
            grouped = isinstance(row.get('group_cols'), list) and bool(row.get('group_cols'))
            group_logic = generated_group_logic(row, fmt) if grouped else None
            verified = (den_logic is not None and row.get('Denominator_Logic') == den_logic
                        and (not grouped or row.get('Group_Logic') == group_logic))
            known = f"({group_logic}) and ({den_logic})" if grouped else den_logic
            selection = None
            if verified and not user and denominator == known:
                denom = safe_query(err_base, denominator)
                den_mask = None
            elif verified and user and denominator == f"({known}) and ({user})" \
                    and same_query(denominator, known, user):
                selection = yield from per_unit(user, eligible, base_key)
                den_mask = selection.mask & generated_mask(known)
                if eligible is not None:
                    den_mask &= eligible
                denom = df[den_mask]
            else:
                selection = yield from per_unit(denominator, eligible, base_key)
                den_mask = selection.mask
                denom = df[den_mask]
            r["den"] = _count(codes_for(denom), G)
            failed = selection.failed() if selection is not None else np.zeros(G, dtype=bool)
            fail_stage[failed] = 0
            outcomes.record_all(row, "denominator", denominator, statuses(failed, r["den"]),
                                {i: selection.errors[i] for i in np.flatnonzero(failed)} if selection else None)
            minimum = row.get('min_trials', 1)
            reached = (r["den"] >= minimum) & ~failed
            numerator = row['Numerator_Logic']
            if num_logic is not None and numerator == num_logic:
                # Generated list membership: row by row, so the pooled
                # denominator gives each unit's own count.
                r["num"] = _count(codes_for(safe_query(denom, numerator)), G)
                num_failed = np.zeros(G, dtype=bool)
                num_errors = {}
            else:
                if den_mask is None:
                    den_mask = np.zeros(len(df), dtype=bool)
                    den_mask[df.index.get_indexer(denom.index)] = True
                nsel = yield from select_units_steps(source_df, units, numerator, is_safe=is_safe,
                                                     base=den_mask, only=reached)
                if (nsel.status == UNDECIDED).any():
                    raise NeedsPerUnitQueries(numerator)
                r["num"] = units.count(nsel.mask)
                num_failed = nsel.failed()
                num_errors = {i: nsel.errors[i] for i in np.flatnonzero(num_failed)}
            fail_stage[num_failed] = 1
            num_status = np.where(failed, NOT_REACHED, SKIPPED).astype(np.int8)
            num_status[reached] = statuses(num_failed, r["num"])[reached]
            outcomes.record_all(row, "numerator", numerator, num_status, num_errors)
            try:
                fb = funnel_block(row)
                fb["den"] = fb["den"] + r["den"]
                funnel_failed[int(row['block_num'])] |= fail_stage >= 0
            except Exception:
                funnel_ok = False

    # Assemble rows with the original's exact keys, order, rounding and types.
    results, skipped_items = [], []
    pp_missing = st.session_state.get('_pp_missing_removed', {})
    pp_extreme = st.session_state.get('_pp_extreme_removed', {})
    pp_total = st.session_state.get('_pp_total_counts', {})
    for i, sub_id in enumerate(pids):
        if i % 32 == 0:
            yield i, G, "Assembling participant results"
        row_res = {group_col: sub_id}
        for k, vals in keep_vals.items():
            row_res[k] = vals[i]
        # setdefault: a participant ID or metadata column that happens to have
        # a global count's name keeps its values (the sidebar says so).
        if settings['show_counts']:
            row_res.setdefault("trls_missing", pp_missing.get(sub_id, 0))
            row_res.setdefault("trls_extreme_global", pp_extreme.get(sub_id, 0))
        if settings['show_counts']:   # all four counts in every tab
            row_res.setdefault("trls_total", pp_total.get(sub_id, int(sizes.iloc[i])))
            row_res.setdefault("trls_valid_global", int(sizes.iloc[i]))
        for r in per_cond:
            row, c_name = r["row"], r["c_name"]
            stage = r["fail_stage"][i]
            if mode == "RT":
                if stage == 0:
                    row_res[c_name] = np.nan   # the filter failed: nothing is known
                    continue
                n_post = int(r["post"][i])
                if settings['show_counts']:
                    if r["pre"] is not None:
                        if r["pre_failed"][i]:
                            row_res[f"{c_name}_trls_pre_filter"] = np.nan
                            row_res[f"{c_name}_trls_rejected_by_filter"] = np.nan
                        else:
                            n_pre = int(r["pre"][i])
                            row_res[f"{c_name}_trls_pre_filter"] = n_pre
                            row_res[f"{c_name}_trls_rejected_by_filter"] = n_pre - n_post
                    row_res[f"{c_name}_trls_post_filter"] = n_post
                n_before = int(r["n_before"][i])
                if settings['show_counts']:
                    row_res[f"{c_name}_trls_excluded_dv"] = n_post - n_before
                if stage == 2:
                    row_res[c_name] = np.nan   # the outlier base filter failed
                    continue
                if r["do_outlier"]:
                    L_disp, U_disp = np.nan, np.nan
                    if r["has_bounds"][i]:
                        L_disp, U_disp = r["lower"][i], r["upper"][i]
                        if settings['show_counts']:
                            row_res[f"{c_name}_trls_outlier"] = n_before - int(r["n_final"][i])
                    if settings['show_counts']:
                        if row.get('convert_to_ms', False):
                            if not np.isinf(L_disp) and not np.isnan(L_disp): L_disp = round(L_disp * 1000, 2)
                            if not np.isinf(U_disp) and not np.isnan(U_disp): U_disp = round(U_disp * 1000, 2)
                        else:
                            if not np.isinf(L_disp) and not np.isnan(L_disp): L_disp = round(L_disp, 3)
                            if not np.isinf(U_disp) and not np.isnan(U_disp): U_disp = round(U_disp, 3)
                        if np.isinf(L_disp): L_disp = np.nan
                        if np.isinf(U_disp): U_disp = np.nan
                        row_res[f"{c_name}_lower"] = L_disp
                        row_res[f"{c_name}_upper"] = U_disp
                n_final = int(r["n_final"][i])
                if settings['show_counts']:
                    row_res[f"{c_name}_trls_final"] = n_final
                try:
                    c_meas = "Count" if row['Dependent_Var'] == NO_DV else row['Measure']
                    # A count of 0 is a result, not too little data: the
                    # minimum applies to Mean, Median and Sum only.
                    if c_meas != "Count" and n_final < row.get('min_trials', 1):
                        val = np.nan
                    else:
                        val = n_final if c_meas not in ("Mean", "Median", "Sum") else r["agg"][i]
                        if row.get('convert_to_ms', False) and c_meas in ["Mean", "Median"]:
                            val *= 1000
                            val = round(val)   # ValueError for NaN (no trials, minimum 0)
                except QUIET_ERRORS:
                    val = np.nan               # as the original's except clause
                row_res[c_name] = val
            else:
                if stage == 0:
                    row_res[c_name] = np.nan   # the denominator query failed
                    continue
                den, num = int(r["den"][i]), int(r["num"][i])
                if den < row.get('min_trials', 1) or stage == 1:
                    # Too few trials, or the numerator query failed: the
                    # denominator is still known.
                    row_res[c_name] = np.nan
                    if settings['show_counts']:
                        row_res[f"{c_name}_denom"] = den
                        row_res[f"{c_name}_num"] = np.nan
                else:
                    ratio = num / den
                    row_res[c_name] = round(ratio * 100, 2) if row.get('Scale_To_Pct', True) else round(ratio, 5)
                    if settings['show_counts']:
                        row_res[f"{c_name}_denom"] = den
                        row_res[f"{c_name}_num"] = num
        results.append(row_res)
        skipped_items.extend(skipped_items_by_pid[i])

    if skipped_items:
        st.warning(f"⚠️ Outlier rejection skipped for {len(skipped_items)} condition(s) due to insufficient data (N < 4).")
        with st.expander("See affected conditions (Participant : Condition)"):
            st.dataframe(pd.DataFrame(skipped_items, columns=["Skipped Conditions"]), hide_index=True)
    if funnel_ok and funnel:
        # A unit whose filter failed in a block is left out of that block's
        # summary entirely, and the summary says how many were left out.
        for key, entry in funnel.items():
            out = funnel_failed.get(key, np.zeros(G, dtype=bool))
            entry["left_out"] = int(out.sum())
            if out.any():
                for name, values in entry.items():
                    if isinstance(values, np.ndarray):
                        entry[name] = np.where(out, 0, values)
        st.session_state[f"_trial_funnel_{mode}"] = {"units": list(pids), "blocks": funnel}
    outcomes.resolve_applicability(source_df, units)
    return pd.DataFrame(results)


def _finish(steps):
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value
