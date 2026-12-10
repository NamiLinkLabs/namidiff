"Useful AST classes that don't quite fall within the scope of regular SQL"

from typing import Callable, Sequence
from runtype import dataclass

from ..abcs.database_types import ColType, Native_UUID
from ..utils import join_iter

from .compiler import Compiler, md
from .ast_classes import Expr, ExprNode, Concat, Code, LazyOps


@dataclass(eq=False, order=False)
class CollatedKey(ExprNode, LazyOps):
    """A key column, compiled through the dialect's ``collate_key()``, so that the database compares and
    orders it the way namidiff orders the key's Python values (binary order for strings).

    Wrap key columns in it wherever their order matters: range predicates, and ``min()``/``max()``.
    """

    expr: ExprNode

    @property
    def type(self):
        return self.expr.type




@dataclass
class NormalizeAsString(ExprNode):
    expr: ExprNode
    expr_type: ColType = None
    type = str


@dataclass
class Md5AsString(ExprNode):
    """MD5-hash the expression and return as a normalized string. Used to avoid concatenation length errors."""
    expr: ExprNode
    type = str


# Characters per chunk in ChunkedMd5AsString. Oracle counts a CLOB in UTF-16 code units, which take at most
# 3 bytes each in UTF-8, so a chunk is at most 3000 bytes: under the 4000-byte VARCHAR2 limit.
HASH_CHUNK_CHARS = 1000
# Hashes combined per MD5 when combining many of them (each up to 19 digits + separator)
HASH_GROUP_SIZE = 100


@dataclass
class ChunkedMd5AsString(ExprNode):
    """MD5-hash a long string in SQL, in chunks of HASH_CHUNK_CHARS characters, then hash the chunk hashes.

    For values longer than the database can hash in one expression (Oracle: 4000 bytes, and no LOBs).
    Both sides of a diff must use the same number of chunks. A last one-character chunk past them makes
    a longer value hash differently.
    """

    expr: ExprNode
    chunks: int
    type = str


def combine_hashes(dialect, items: Sequence[str]) -> str:
    "SQL: hash a list of hash strings into one, HASH_GROUP_SIZE at a time, so that no concatenation gets too long"
    while True:
        groups = [items[i : i + HASH_GROUP_SIZE] for i in range(0, len(items), HASH_GROUP_SIZE)]
        items = [
            dialect.to_string(dialect.md5_as_int(dialect.concat(list(join_iter("'|'", g))) if len(g) > 1 else g[0]))
            for g in groups
        ]
        if len(items) == 1:
            return items[0]


@dataclass
class ApplyFuncAndNormalizeAsString(ExprNode):
    expr: ExprNode
    apply_func: Callable = None


@dataclass
class Checksum(ExprNode):
    exprs: Sequence[Expr]


class Compiler(Compiler):
    @md
    def compile_node(c: Compiler, n: CollatedKey) -> str:
        return c.dialect.collate_key(c.compile(n.expr), n.expr.type)

    @md
    def compile_node(c: Compiler, n: NormalizeAsString) -> str:
        expr = c.compile(n.expr)
        return c.dialect.normalize_value_by_type(expr, n.expr_type or n.expr.type)


    @md
    def compile_node(c: Compiler, n: ApplyFuncAndNormalizeAsString) -> str:
        expr = n.expr
        expr_type = expr.type

        if isinstance(expr_type, Native_UUID):
            # Normalize first, apply template after (for uuids)
            # Needed because min/max(uuid) fails in postgresql
            expr = NormalizeAsString(expr, expr_type)
            if n.apply_func is not None:
                expr = n.apply_func(expr)  # Apply template using Python's string formatting

        else:
            # Apply template before normalizing (for ints)
            if n.apply_func is not None:
                expr = n.apply_func(expr)  # Apply template using Python's string formatting
            expr = NormalizeAsString(expr, expr_type)

        return c.compile(expr)


    @md
    def compile_node(c: Compiler, n: Md5AsString) -> str:
        expr = c.compile(n.expr)
        str_expr = c.dialect.to_string(expr)
        coalesced = f"coalesce({str_expr}, '<null>')"
        return c.dialect.to_string(c.dialect.md5_as_int(coalesced))

    @md
    def compile_node(c: Compiler, n: ChunkedMd5AsString) -> str:
        d = c.dialect
        value = c.compile(n.expr)

        def chunk_hash(start, length):
            # '#' prefix: Oracle returns NULL for an empty substr, other databases ''
            piece = d.to_string(f"substr({value}, {start}, {length})")
            return d.to_string(d.md5_as_int(d.concat(["'#'", piece])))

        size = HASH_CHUNK_CHARS
        items = [chunk_hash(1 + i * size, size) for i in range(n.chunks)] + [chunk_hash(1 + n.chunks * size, 1)]
        # Not coalesce(value, '<null>'): Oracle can't mix a CLOB or NVARCHAR2 with a VARCHAR2 there
        return f"CASE WHEN {value} IS NULL THEN '<null>' ELSE {combine_hashes(d, items)} END"

    @md
    def compile_node(c: Compiler, n: Checksum) -> str:
        if len(n.exprs) > 1:
            compiled = []
            for expr in n.exprs:
                compiled_expr = c.compile(expr)
                # NormalizeAsString and Md5AsString already guarantee non-NULL string output,
                # so skip the redundant coalesce wrapper for them.
                if isinstance(expr, (NormalizeAsString, Md5AsString, ChunkedMd5AsString)):
                    compiled.append(Code(compiled_expr))
                else:
                    compiled.append(Code(f"coalesce({compiled_expr}, '<null>')"))
            expr = Concat(compiled, "|")
        else:
            # No need to coalesce - safe to assume that key cannot be null
            (expr,) = n.exprs
        expr = c.compile(expr)
        md5 = c.dialect.md5_as_int(expr)
        return f"sum({md5})"
