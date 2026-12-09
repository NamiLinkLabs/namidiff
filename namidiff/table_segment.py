import hashlib
import re
import time
from typing import List, Tuple
import logging
from itertools import product

from runtype import dataclass

from .utils import safezip, Vector
from namidiff.sqeleton.utils import ArithString, split_space
from namidiff.sqeleton.databases import Database, DbPath, DbKey, DbTime
from namidiff.sqeleton.databases.base import CHECKSUM_HEXDIGITS
from namidiff.sqeleton.abcs.database_types import String_UUID
from namidiff.sqeleton.schema import Schema, create_schema
from namidiff.sqeleton.queries import Count, Checksum, SKIP, table, this, Expr, min_, max_, Code
from namidiff.sqeleton.queries.extras import ApplyFuncAndNormalizeAsString, NormalizeAsString, Md5AsString, CollatedKey

logger = logging.getLogger("table_segment")

RECOMMENDED_CHECKSUM_DURATION = 20

# Patterns for concatenation-too-long errors from various databases
_CONCAT_TOO_LONG_PATTERNS = [
    re.compile(r"ORA-01489", re.IGNORECASE),  # Oracle: result of string concatenation is too long
    re.compile(r"too long and would be truncated", re.IGNORECASE),  # Snowflake
]


def _is_concat_too_long_error(e: Exception) -> bool:
    """Check if the exception is a concatenation-too-long error from the database."""
    msg = str(e)
    return any(p.search(msg) for p in _CONCAT_TOO_LONG_PATTERNS)


def _md5_as_int(s: str) -> int:
    "Python version of the dialects' md5_as_int(): the last CHECKSUM_HEXDIGITS hex digits of the MD5 of the UTF-8 text"
    return int(hashlib.md5(s.encode("utf-8")).hexdigest()[-CHECKSUM_HEXDIGITS:], 16)


class EmptyTable(ValueError):
    pass


def split_key_space(min_key: DbKey, max_key: DbKey, count: int) -> List[DbKey]:
    assert min_key < max_key

    if max_key - min_key <= count:
        count = 1

    if isinstance(min_key, ArithString):
        assert type(min_key) is type(max_key)
        checkpoints = min_key.range(max_key, count)
    else:
        checkpoints = split_space(min_key, max_key, count)

    assert all(min_key < x < max_key for x in checkpoints)
    return [min_key] + checkpoints + [max_key]


def int_product(nums: List[int]) -> int:
    p = 1
    for n in nums:
        p *= n
    return p


def split_compound_key_space(mn: Vector, mx: Vector, count: int) -> List[List[DbKey]]:
    """Returns a list of split-points for each key dimension, essentially returning an N-dimensional grid of split points."""
    return [split_key_space(mn_k, mx_k, count) for mn_k, mx_k in safezip(mn, mx)]


def create_mesh_from_points(*values_per_dim: list) -> List[Tuple[Vector, Vector]]:
    """Given a list of values along each axis of N dimensional space,
    return an array of boxes whose start-points & end-points align with the given values,
    and together consitute a mesh filling that space entirely (within the bounds of the given values).

    Assumes given values are already ordered ascending.

    len(boxes) == ∏i( len(i)-1 )

    Example:
        ::
            >>> d1 = 'a', 'b', 'c'
            >>> d2 = 1, 2, 3
            >>> d3 = 'X', 'Y'
            >>> create_mesh_from_points(d1, d2, d3)
            [
                [('a', 1, 'X'), ('b', 2, 'Y')],
                [('a', 2, 'X'), ('b', 3, 'Y')],
                [('b', 1, 'X'), ('c', 2, 'Y')],
                [('b', 2, 'X'), ('c', 3, 'Y')]
            ]
    """
    assert all(len(v) >= 2 for v in values_per_dim), values_per_dim

    # Create tuples of (v1, v2) for each pair of adjacent values
    ranges = [list(zip(values[:-1], values[1:])) for values in values_per_dim]

    assert all(a <= b for r in ranges for a, b in r)

    # Create a product of all the ranges
    res = [tuple(Vector(a) for a in safezip(*r)) for r in product(*ranges)]

    expected_len = int_product(len(v) - 1 for v in values_per_dim)
    assert len(res) == expected_len, (len(res), expected_len)
    return res


@dataclass
class TableSegment:
    """Signifies a segment of rows (and selected columns) within a table

    Parameters:
        database (Database): Database instance. See :meth:`connect`
        table_path (:data:`DbPath`): Path to table in form of a tuple. e.g. `('my_dataset', 'table_name')`
        key_columns (Tuple[str]): Name of the key column, which uniquely identifies each row (usually id)
        update_column (str, optional): Name of updated column, which signals that rows changed.
                                       Usually updated_at or last_update. Used by `min_update` and `max_update`.
        extra_columns (Tuple[str, ...], optional): Extra columns to compare
        min_key (:data:`Vector`, optional): Lowest key value, used to restrict the segment
        max_key (:data:`Vector`, optional): Highest key value, used to restrict the segment
        min_update (:data:`DbTime`, optional): Lowest update_column value, used to restrict the segment
        max_update (:data:`DbTime`, optional): Highest update_column value, used to restrict the segment
        where (str, optional): An additional 'where' expression to restrict the search space.

        case_sensitive (bool): If false, the case of column names will adjust according to the schema. Default is true.

    """

    # Location of table
    database: Database
    table_path: DbPath

    # Columns
    key_columns: Tuple[str, ...]
    update_column: str = None
    extra_columns: Tuple[str, ...] = ()

    # Restrict the segment
    min_key: Vector = None
    max_key: Vector = None
    min_update: DbTime = None
    max_update: DbTime = None
    where: str = None

    case_sensitive: bool = True
    _schema: Schema = None
    _md5_text_columns: bool = False

    def __post_init__(self):
        if not self.update_column and (self.min_update or self.max_update):
            raise ValueError("Error: the min_update/max_update feature requires 'update_column' to be set.")

        if self.min_key is not None and self.max_key is not None and self.min_key >= self.max_key:
            raise ValueError(f"Error: min_key expected to be smaller than max_key! ({self.min_key} >= {self.max_key})")

        if self.min_update is not None and self.max_update is not None and self.min_update >= self.max_update:
            raise ValueError(
                f"Error: min_update expected to be smaller than max_update! ({self.min_update} >= {self.max_update})"
            )

    def _where(self):
        return f"({self.where})" if self.where else None

    def _with_raw_schema(self, raw_schema: dict, refine: bool = True, allow_empty_table=False) -> "TableSegment":
        # TODO validate all relevant columns are in the schema?
        cols = {c.lower() for c in self.relevant_columns}
        # We use v[0] to get the actual name (with correct case)
        raw_schema = {v[0]: v for k, v in raw_schema.items() if k.lower() in cols}
        schema, samples = self.database.process_query_table_schema(
            self.table_path, raw_schema, refine=refine, refine_where=self._where()
        )
        assert refine or samples is None
        is_empty_table = samples is not None and not samples
        if is_empty_table and not allow_empty_table:
            raise EmptyTable(f"Table {self.table_path} is empty. Use --allow-empty-tables to disable this protection.", self)

        res = self.new(_schema=create_schema(self.database, self.table_path, schema, self.case_sensitive))

        return EmptyTableSegment(res) if is_empty_table else res

    def with_schema(self, refine: bool = True, allow_empty_table: bool = False) -> "TableSegment":
        "Queries the table schema from the database, and returns a new instance of TableSegment, with a schema."
        if self._schema:
            return self

        return self._with_raw_schema(
            self.database.query_table_schema(self.table_path), refine=refine, allow_empty_table=allow_empty_table
        )
    
    def _cast_col_value(self, col, value):
        """Cast the value to the right type, based on the type of the column

        Currently only used to support native vs string UUID values.
        """
        assert self._schema
        t = self._schema[col]
        if isinstance(t, String_UUID):
            return str(value)
        return value

    def _key_expr(self, k: str) -> CollatedKey:
        """The key column, ordered by the database the way Python orders its values (see Dialect.collate_key)."""
        return CollatedKey(this[k])

    def _make_key_range(self):
        if self.min_key is not None:
            for mn, k in safezip(self.min_key, self.key_columns):
                mn = self._cast_col_value(k, mn)
                yield mn <= self._key_expr(k)
        if self.max_key is not None:
            for k, mx in safezip(self.key_columns, self.max_key):
                mx = self._cast_col_value(k, mx)
                yield self._key_expr(k) < mx

    def _make_update_range(self):
        if self.min_update is not None:
            yield self.min_update <= this[self.update_column]
        if self.max_update is not None:
            yield this[self.update_column] < self.max_update

    @property
    def source_table(self):
        return table(*self.table_path, schema=self._schema)

    def make_select(self):
        return self.source_table.where(
            *self._make_key_range(), *self._make_update_range(), Code(self._where()) if self.where else SKIP
        )

    def get_values(self) -> list:
        "Download all the relevant values of the segment from the database"
        # get_values() downloads each column individually (no concatenation),
        # so always use plain NormalizeAsString to get actual values.
        plain_repr = [NormalizeAsString(this[c]) for c in self.relevant_columns]
        select = self.make_select().select(*plain_repr)
        return self.database.query(select, List[Tuple])

    def choose_checkpoints(self, count: int) -> List[List[DbKey]]:
        "Suggests a bunch of evenly-spaced checkpoints to split by, including start, end."

        assert self.is_bounded

        # Take Nth root of count, to approximate the appropriate box size
        count = int(count ** (1 / len(self.key_columns))) or 1

        return split_compound_key_space(self.min_key, self.max_key, count)

    def segment_by_checkpoints(self, checkpoints: List[List[DbKey]]) -> List["TableSegment"]:
        "Split the current TableSegment to a bunch of smaller ones, separated by the given checkpoints"

        return [self.new_key_bounds(min_key=s, max_key=e) for s, e in create_mesh_from_points(*checkpoints)]

    def new(self, **kwargs) -> "TableSegment":
        """Creates a copy of the instance using 'replace()'"""
        return self.replace(**kwargs)

    def new_key_bounds(self, min_key: Vector, max_key: Vector) -> "TableSegment":
        if self.min_key is not None:
            assert self.min_key <= min_key, (self.min_key, min_key)
            assert self.min_key < max_key

        if self.max_key is not None:
            assert min_key < self.max_key
            assert max_key <= self.max_key

        return self.replace(min_key=min_key, max_key=max_key)

    @property
    def relevant_columns(self) -> List[str]:
        extras = list(self.extra_columns)

        if self.update_column and self.update_column not in extras:
            extras = [self.update_column] + extras

        return list(self.key_columns) + extras

    @property
    def _relevant_columns_repr(self) -> List[Expr]:
        if self._md5_text_columns:
            # Hash every non-key column, whatever its type, so that both sides hash the same columns
            # even when their types were refined differently (e.g. Text on one side, String_VaryingAlphanum on the other).
            return [
                NormalizeAsString(this[c]) if c in self.key_columns else Md5AsString(NormalizeAsString(this[c]))
                for c in self.relevant_columns
            ]
        return [NormalizeAsString(this[c]) for c in self.relevant_columns]

    def with_md5_text_columns(self) -> "TableSegment":
        """Return a copy of this segment that MD5-hashes its non-key columns to avoid concatenation length errors."""
        return self.new(_md5_text_columns=True)

    def count(self) -> int:
        """Count how many rows are in the segment, in one pass."""
        return self.database.query(self.make_select().select(Count()), int)

    def count_and_checksum(self) -> Tuple[int, int]:
        """Count and checksum the rows in the segment, in one pass."""
        start = time.monotonic()
        if self._schema and not all(self._schema[c].checksum_in_db for c in self.relevant_columns):
            count, checksum = self._count_and_checksum_in_python()
        else:
            q = self.make_select().select(Count(), Checksum(self._relevant_columns_repr))
            try:
                count, checksum = self.database.query(q, tuple)
            except Exception as e:
                # Without MD5 mode, let HashDiffer retry both sides in MD5 mode, which is much shorter
                if not (self._md5_text_columns and _is_concat_too_long_error(e)):
                    raise
                logger.warning(
                    "[%s] Row too long to checksum in the database even with MD5-hashed columns. "
                    "Checksumming in Python, which downloads the segment.",
                    self.database.name,
                )
                count, checksum = self._count_and_checksum_in_python()
        duration = time.monotonic() - start
        if duration > RECOMMENDED_CHECKSUM_DURATION:
            logger.warning(
                "Checksum is taking longer than expected (%.2f). "
                "We recommend increasing --bisection-factor or decreasing --threads.",
                duration,
            )

        if count:
            assert checksum, (count, checksum)
        return count or 0, int(checksum) if count else None

    def _count_and_checksum_in_python(self) -> Tuple[int, int]:
        """Same result as the Checksum() query, computed in Python from the normalized values.

        Used when the database can't hash the row in SQL (e.g. Oracle CLOBs, or rows over 4000 bytes).
        """
        exprs = self._relevant_columns_repr
        hashed = [isinstance(e, Md5AsString) for e in exprs]
        values = [e.expr if h else e for e, h in zip(exprs, hashed)]
        rows = self.database.query(self.make_select().select(*values), list)

        def item(value, md5):
            # Like Concat (coalesce) and Md5AsString (to_string(md5_as_int(coalesce(...))))
            s = "<null>" if value is None else value
            return str(_md5_as_int(s)) if md5 else s

        checksum = 0
        for row in rows:
            if len(row) == 1:
                (s,) = row  # Checksum() of a single key column: no coalesce, no separator
            else:
                s = "|".join(item(v, h) for v, h in zip(row, hashed))
            checksum += _md5_as_int(s)
        return len(rows), checksum if rows else None

    def query_key_range(self) -> Tuple[tuple, tuple]:
        """Query database for minimum and maximum key. This is used for setting the initial bounds."""
        # Normalizes the result (needed for UUIDs) after the min/max computation
        select = self.make_select().select(
            ApplyFuncAndNormalizeAsString(self._key_expr(k), f) for k in self.key_columns for f in (min_, max_)
        )
        result = tuple(self.database.query(select, tuple))

        if any(i is None for i in result):
            # We return EmptyTable instead of raising it, so that we can consume
            # the key_ranges as an iterator.
            # _parse_key_range_result() will raise the error we return.
            return EmptyTable(f"Table {self.table_path} appears to be empty.", self)

        # Min/max keys are interleaved
        min_key, max_key = result[::2], result[1::2]
        assert len(min_key) == len(max_key)

        return min_key, max_key

    @property
    def is_bounded(self):
        return self.min_key is not None and self.max_key is not None

    def approximate_size(self):
        if not self.is_bounded:
            raise RuntimeError("Cannot approximate the size of an unbounded segment. Must have min_key and max_key.")
        diff = self.max_key - self.min_key
        assert all(d > 0 for d in diff)
        if not all(isinstance(d, int) for d in diff):
            # A fractional key range says nothing about the row count, so count the rows
            return self.count()
        return int_product(diff)

    @property
    def key_types(self):
        return [self._schema[i] for i in self.key_columns]


@dataclass
class EmptyTableSegment:
    _table_segment: TableSegment

    def approximate_size(self):
        return 0

    @property
    def is_bounded(self):
        return True

    def query_key_range(self) -> Tuple[tuple, tuple]:
        return EmptyTable()

    def count(self) -> int:
        return 0

    def count_and_checksum(self) -> Tuple[int, int]:
        return (0, None)

    def __getattr__(self, attr):
        assert attr in ("database", "key_columns", "key_types", "relevant_columns", "_schema", "_md5_text_columns")
        return getattr(self._table_segment, attr)

    @property
    def min_key(self):
        return None

    @property
    def max_key(self):
        return None

    def with_schema(self, refine: bool = True, allow_empty_table: bool = False) -> "TableSegment":
        assert self._table_segment._schema
        return self

    def new_key_bounds(self, min_key: Vector, max_key: Vector) -> "TableSegment":
        return self

    def segment_by_checkpoints(self, checkpoints: List[List[DbKey]]) -> List["TableSegment"]:
        "Split the current TableSegment to a bunch of smaller ones, separated by the given checkpoints"
        mesh = create_mesh_from_points(*checkpoints)
        return [self for s, e in mesh]

    def make_select(self):
        # XXX shouldn't be called
        return self._table_segment.make_select()

    def with_md5_text_columns(self) -> "EmptyTableSegment":
        return self

    def get_values(self) -> list:
        return []
