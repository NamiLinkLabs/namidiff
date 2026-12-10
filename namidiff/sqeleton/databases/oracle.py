from dataclasses import field
from typing import Dict, List, Optional

from runtype import dataclass

from ..queries.compiler import CompiledCode
from ..utils import match_regexps
from ..abcs.database_types import (
    Decimal,
    Float,
    Text,
    DbPath,
    TemporalType,
    ColType,
    DbTime,
    ColType_UUID,
    Timestamp,
    TimestampTZ,
    FractionalType,
    StringType,
)
from ..queries.ast_classes import ForeignKey
from ..abcs.mixins import AbstractMixin_MD5, AbstractMixin_NormalizeValue, AbstractMixin_Schema
from ..abcs import Compilable
from ..queries import this, table, SKIP
from .base import (
    BaseDialect,
    Mixin_OptimizerHints,
    ThreadedDatabase,
    import_helper,
    ConnectError,
    QueryError,
    Mixin_RandomSample,
)
from .base import TIMESTAMP_PRECISION_POS

SESSION_TIME_ZONE = None  # Changed by the tests


@import_helper("oracle")
def import_oracle():
    import oracledb

    return oracledb


def init_thick_mode(oracledb, lib_dir: Optional[str] = None):
    """Switch python-oracledb to thick mode, which loads the Oracle Instant Client.

    Thick mode is process-wide and must be enabled before the first connection.
    """
    if not oracledb.is_thin_mode():
        return  # already enabled
    try:
        # lib_dir=None: use the platform search path (LD_LIBRARY_PATH on Linux, PATH on Windows)
        oracledb.init_oracle_client(lib_dir=lib_dir)
    except Exception as e:
        raise ConnectError(
            f"Could not enable Oracle thick mode (lib_dir={lib_dir!r}): {e}. "
            "Install the Oracle Instant Client and pass its directory as 'lib_dir'."
        ) from e


# Longest VARCHAR2 in a SQL expression, in bytes, with MAX_STRING_SIZE=STANDARD (the default)
MAX_SQL_STRING_BYTES = 4000


@dataclass
class LongText(StringType):
    """A string column whose values can be longer than MAX_SQL_STRING_BYTES in UTF-8: CLOB, NCLOB, NVARCHAR2 over
    1333 chars (3 bytes per char in UTF-8), or VARCHAR2 over 4000 bytes (MAX_STRING_SIZE=EXTENDED).

    Converting such a value to a VARCHAR2 fails (ORA-22835, ORA-01401) or truncates it, and STANDARD_HASH rejects LOBs,
    so it is hashed in chunks (ChunkedMd5AsString), and fetched whole (see Oracle.create_connection)."""

    hash_in_chunks = True
    # Most characters a value can have: the declared length, or None (CLOB, NCLOB)
    max_chars: Optional[int] = field(default=None, kw_only=True)


def _fetch_lobs_as_str(cursor, metadata):
    "python-oracledb output type handler: return CLOB/NCLOB values as str instead of LOB locators"
    oracledb = import_oracle()
    if metadata.type_code is oracledb.DB_TYPE_CLOB:
        return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
    if metadata.type_code is oracledb.DB_TYPE_NCLOB:
        return cursor.var(oracledb.DB_TYPE_LONG_NVARCHAR, arraysize=cursor.arraysize)


class Mixin_MD5(AbstractMixin_MD5):
    def md5_as_int(self, s: str) -> str:
        # standard_hash is faster than DBMS_CRYPTO.Hash
        # TODO: Find a way to use UTL_RAW.CAST_TO_BINARY_INTEGER ?
        return f"to_number(substr(standard_hash({s}, 'MD5'), 18), 'xxxxxxxxxxxxxxx')"


class Mixin_NormalizeValue(AbstractMixin_NormalizeValue):
    def normalize_text(self, value: str, coltype: StringType) -> str:
        if isinstance(coltype, LongText):
            return value  # to_string() would fail (ORA-22835, ORA-01401) or truncate
        return self.to_string(value)

    def normalize_uuid(self, value: str, coltype: ColType_UUID) -> str:
        # Cast is necessary for correct MD5 (trimming not enough)
        return f"CAST(TRIM({value}) AS VARCHAR(36))"

    def normalize_timestamp(self, value: str, coltype: TemporalType) -> str:
        if self.timestamp_precision is not None:
            p = self.timestamp_precision
            # to_char truncates; cast so DATE columns accept FF
            return f"to_char(cast({value} as timestamp(9)), 'YYYY-MM-DD HH24:MI:SS.FF{p}')"

        if coltype.rounds:
            return f"to_char(cast({value} as timestamp({coltype.precision})), 'YYYY-MM-DD HH24:MI:SS.FF6')"

        if coltype.precision > 0:
            truncated = f"to_char({value}, 'YYYY-MM-DD HH24:MI:SS.FF{coltype.precision}')"
        else:
            truncated = f"to_char({value}, 'YYYY-MM-DD HH24:MI:SS.')"
        return f"RPAD({truncated}, {TIMESTAMP_PRECISION_POS+6}, '0')"

    def normalize_number(self, value: str, coltype: FractionalType) -> str:
        # FM999.9990
        format_str = "FM" + "9" * (38 - coltype.precision)
        if coltype.precision:
            format_str += "0." + "9" * (coltype.precision - 1) + "0"
        return f"to_char({value}, '{format_str}')"


class Mixin_Schema(AbstractMixin_Schema):
    def list_tables(self, table_schema: str, like: Compilable = None) -> Compilable:
        return (
            table("ALL_TABLES")
            .where(
                this.OWNER == table_schema,
                this.TABLE_NAME.like(like) if like is not None else SKIP,
            )
            .select(table_name=this.TABLE_NAME)
        )


class Dialect(BaseDialect, Mixin_Schema, Mixin_OptimizerHints):
    name = "Oracle"
    SUPPORTS_TIMESTAMP_PRECISION = True
    SUPPORTS_PRIMARY_KEY = True
    SUPPORTS_INDEXES = True
    TYPE_CLASSES: Dict[str, type] = {
        "NUMBER": Decimal,
        "FLOAT": Float,
        # Text
        "CHAR": Text,
        "NCHAR": Text,
        "NVARCHAR2": Text,
        "VARCHAR2": Text,
        "CLOB": LongText,
        "NCLOB": LongText,
        "DATE": Timestamp,
    }
    ROUNDS_ON_PREC_LOSS = True
    PLACEHOLDER_TABLE = "DUAL"
    MIXINS = {Mixin_Schema, Mixin_MD5, Mixin_NormalizeValue, Mixin_RandomSample}

    def quote(self, s: str):
        return f'"{s}"'

    def to_string(self, s: str):
        # A shorter length truncates silently
        return f"cast({s} as varchar2({MAX_SQL_STRING_BYTES}))"

    def offset_limit(self, offset: Optional[int] = None, limit: Optional[int] = None):
        if offset:
            raise NotImplementedError("No support for OFFSET in query")

        return f"FETCH NEXT {limit} ROWS ONLY"

    def concat(self, items: List[str]) -> str:
        joined_exprs = " || ".join(items)
        return f"({joined_exprs})"

    def timestamp_value(self, t: DbTime) -> str:
        return "timestamp '%s'" % t.isoformat(" ")

    def random(self) -> str:
        return "dbms_random.value"

    def is_distinct_from(self, a: str, b: str) -> str:
        return f"DECODE({a}, {b}, 1, 0) = 0"

    def type_repr(self, t) -> str:
        if isinstance(t, ForeignKey):
            return self.type_repr(t.type)
        try:
            return {
                str: "VARCHAR(1024)",
            }[t]
        except KeyError:
            return super().type_repr(t)

    def constant_values(self, rows) -> str:
        return " UNION ALL ".join("SELECT %s FROM DUAL" % ", ".join(row) for row in rows)

    def explain_as_text(self, query: str) -> str:
        raise NotImplementedError("Explain not yet implemented in Oracle")

    def parse_type(
        self,
        table_path: DbPath,
        col_name: str,
        type_repr: str,
        datetime_precision: int = None,
        numeric_precision: int = None,
        numeric_scale: int = None,
        data_length: int = None,
        char_length: int = None,
    ) -> ColType:
        regexps = {
            r"TIMESTAMP\((\d)\) WITH LOCAL TIME ZONE": Timestamp,
            r"TIMESTAMP\((\d)\) WITH TIME ZONE": TimestampTZ,
            r"TIMESTAMP\((\d)\)": Timestamp,
        }

        for m, t_cls in match_regexps(regexps, type_repr):
            precision = int(m.group(1))
            return t_cls(precision=precision, rounds=self.ROUNDS_ON_PREC_LOSS)

        if self.TYPE_CLASSES.get(type_repr) is LongText:
            return LongText()
        # Most bytes a value can take in UTF-8: up to 3 per national (UTF-16) char, data_length for the others
        max_utf8_bytes = (char_length or 0) * 3 if type_repr in ("NCHAR", "NVARCHAR2") else data_length or 0
        if self.TYPE_CLASSES.get(type_repr) is Text and max_utf8_bytes > MAX_SQL_STRING_BYTES:
            return LongText(max_chars=char_length or data_length)

        return super().parse_type(table_path, col_name, type_repr, datetime_precision, numeric_precision, numeric_scale)

    def set_timezone_to_utc(self) -> str:
        return "ALTER SESSION SET TIME_ZONE = 'UTC'"

    def current_timestamp(self) -> str:
        return "LOCALTIMESTAMP"


class Oracle(ThreadedDatabase):
    dialect = Dialect()
    CONNECT_URI_HELP = "oracle://<user>:<password>@<host>:port/<database>[?thick_mode=true&lib_dir=<path>]"
    CONNECT_URI_PARAMS = ["database?"]

    def __init__(self, *, host, database, thread_count, port=None, thick_mode=False, lib_dir=None, **kw):
        self.kwargs = kw

        # Thin mode (default) needs no client libraries. Thick mode is needed e.g. for
        # servers that enforce Native Network Encryption (DPY-3001 in thin mode).
        if lib_dir or str(thick_mode).lower() in ("1", "true", "yes"):
            init_thick_mode(import_oracle(), lib_dir)

        # Build dsn if not present
        if "dsn" not in kw:
            # Support for different ports
            port = port or 1521
            self.kwargs["dsn"] = f"{host}:{port}/{database}" if database else f"{host}:{port}"

        self.default_schema = kw.get("user").upper()

        super().__init__(thread_count=thread_count)

    def create_connection(self):
        self._oracle = import_oracle()
        try:
            c = self._oracle.connect(**self.kwargs)
            c.outputtypehandler = _fetch_lobs_as_str
            if SESSION_TIME_ZONE:
                c.cursor().execute(f"ALTER SESSION SET TIME_ZONE = '{SESSION_TIME_ZONE}'")
            return c
        except Exception as e:
            raise ConnectError(*e.args) from e

    def _query_cursor(self, c, sql_code: CompiledCode):
        # Convert %s style parameters to :1, :2, :3 style for Oracle to support queries built by sqeleton (tbl.create())
        if sql_code.args:
            # Replace %s with :1, :2, :3, etc.
            oracle_sql = sql_code.code
            for i in range(len(sql_code.args)):
                oracle_sql = oracle_sql.replace('%s', f':{i+1}', 1)
            sql_code = CompiledCode(oracle_sql, sql_code.args, sql_code.type)
        
        try:
            return super()._query_cursor(c, sql_code)
        except self._oracle.DatabaseError as e:
            raise QueryError(e)

    def select_table_schema(self, path: DbPath) -> str:
        schema, name = self._normalize_table_path(path)

        return (
            f"SELECT column_name, data_type, 6 as datetime_precision, data_precision as numeric_precision, data_scale as numeric_scale, data_length, char_length"
            f" FROM ALL_TAB_COLUMNS WHERE table_name = '{name}' AND owner = '{schema}'"
        )
