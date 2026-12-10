"""Oracle rows and values longer than the 4000-byte VARCHAR2 limit (MAX_STRING_SIZE=STANDARD).

Each test builds the same table in Oracle and PostgreSQL and diffs them with HASHDIFF, using a small
bisection threshold so that segments are checksummed before their rows are downloaded.
"""

import unittest

from namidiff import databases as db
from namidiff.hashdiff_tables import HashDiffer
from namidiff.query_utils import drop_table
from namidiff.sqeleton.queries import commit, table
from namidiff.table_segment import TableSegment

from .common import CONN_STRINGS, get_conn, random_table_suffix

N_ROWS = 10


def _needs(*dbs):
    missing = [d.__name__ for d in dbs if d not in CONN_STRINGS]
    return unittest.skipIf(missing, f"Connection not configured: {', '.join(missing)}")


@_needs(db.Oracle, db.PostgreSQL)
class TestOracleLongValues(unittest.TestCase):
    def setUp(self):
        self.ora = get_conn(db.Oracle)
        self.pg = get_conn(db.PostgreSQL)
        self.name = f"long{random_table_suffix()}"
        self.ora_path = self.ora.parse_table_name(self.name)
        self.pg_path = self.pg.parse_table_name(self.name)
        self.differ = HashDiffer(bisection_factor=2, bisection_threshold=3)

    def tearDown(self):
        drop_table(self.ora, self.ora_path)
        drop_table(self.pg, self.pg_path)

    def _create(self, columns, ora_type, pg_type, rows_ora, rows_pg):
        cols = ["id"] + list(columns)
        ora_cols = ", ".join(f'"{c}" {ora_type}' for c in columns)
        pg_cols = ", ".join(f'"{c}" {pg_type}' for c in columns)
        self.ora.query(f'create table "{self.name}" ("id" int primary key, {ora_cols})')
        self.pg.query(f'create table "{self.name}" ("id" int primary key, {pg_cols})')
        self.ora.query([table(self.ora_path).insert_rows(rows_ora, columns=cols), commit])
        self.pg.query([table(self.pg_path).insert_rows(rows_pg, columns=cols), commit])
        return (
            TableSegment(self.ora, self.ora_path, ("id",), extra_columns=tuple(columns)),
            TableSegment(self.pg, self.pg_path, ("id",), extra_columns=tuple(columns)),
        )

    def _diff(self, t1, t2):
        return sorted(self.differ.diff_tables(t1, t2), key=lambda r: (r[1][0], r[0]))

    def _assert_one_row_differs(self, diff, row_id, expected_ora, expected_pg):
        self.assertEqual([(s, r[0]) for s, r in diff], [("+", str(row_id)), ("-", str(row_id))])
        by_sign = {s: r[1:] for s, r in diff}
        # Values come back whole, not truncated
        self.assertEqual(by_sign["-"], tuple(expected_ora))
        self.assertEqual(by_sign["+"], tuple(expected_pg))

    def test_wide_row(self):
        "Row over 4000 bytes (5 x 1000 chars): ORA-01489 in the checksum"
        cols = [f"c{i}" for i in range(5)]
        rows = [(i, *[f"{chr(97 + c)}{i}".ljust(1000, "x") for c in range(5)]) for i in range(N_ROWS)]
        changed = rows[4][:3] + ("changed".ljust(1000, "x"),) + rows[4][4:]
        t1, t2 = self._create(cols, "varchar2(1000)", "varchar(1000)", rows, rows[:4] + [changed] + rows[5:])

        self._assert_one_row_differs(self._diff(t1, t2), 4, rows[4][1:], changed[1:])

    def test_long_varchar_identical(self):
        "Values over 1024 chars must not be truncated: identical rows are not a difference"
        rows = [(i, f"row {i} " + "lorem ipsum " * 300) for i in range(N_ROWS)]  # ~3600 chars
        changed = (4, rows[4][1] + "!")
        t1, t2 = self._create(["body"], "varchar2(4000)", "varchar(4000)", rows, rows[:4] + [changed] + rows[5:])

        self._assert_one_row_differs(self._diff(t1, t2), 4, rows[4][1:], changed[1:])

    def test_multibyte(self):
        "4000 is bytes, not chars: 2000 x 'é' fills a VARCHAR2(4000 BYTE)"
        rows = [(i, f"{i}" + "é" * 1990) for i in range(N_ROWS)]
        changed = (4, rows[4][1][:-1] + "e")
        t1, t2 = self._create(["body"], "varchar2(4000 byte)", "varchar(4000)", rows, rows[:4] + [changed] + rows[5:])

        self._assert_one_row_differs(self._diff(t1, t2), 4, rows[4][1:], changed[1:])

    def test_clob(self):
        "CLOB values over 4000 chars: ORA-22835 when fetching rows (and checksumming)"
        rows = [(i, f"row {i} " + "lorem ipsum " * (360 if i % 2 else 3000)) for i in range(N_ROWS)]  # 4.3k / 36k chars
        changed = (5, rows[5][1] + "!")
        t1, t2 = self._create(["body"], "clob", "text", rows, rows[:5] + [changed] + rows[6:])

        self._assert_one_row_differs(self._diff(t1, t2), 5, rows[5][1:], changed[1:])

    def _assert_checksums_match(self, t1, t2, modes=("plain", "md5")):
        "The checksum Oracle computes in SQL equals the one PostgreSQL computes (same string, same MD5)"
        t1, t2 = self.differ._with_chunked_columns(t1.with_schema(), t2.with_schema())
        for mode in modes:
            with self.subTest(mode=mode):
                a, b = (t1, t2) if mode == "plain" else (t1.with_md5_text_columns(), t2.with_md5_text_columns())
                self.assertEqual(a.count_and_checksum(), b.count_and_checksum())

    def _assert_no_download(self, t1, t2):
        "Identical tables: the checksums match at the top, so no row is downloaded"
        self.assertEqual(self._diff(t1, t2), [])
        self.assertEqual(self.differ.stats.get("rows_downloaded", 0), 0)

    def test_checksum_matches_postgres(self):
        # Under 4000 bytes per row (3000 bytes of 'é'), so that the plain checksum also runs in SQL
        rows = [(i, "é" * 1500 + str(i), "lorem ipsum " * 70) for i in range(N_ROWS)]
        t1, t2 = self._create(["c0", "c1"], "varchar2(4000)", "varchar(4000)", rows, rows)
        self._assert_checksums_match(t1, t2)

    def test_wide_row_no_download(self):
        "Rows over 4000 bytes: HashDiffer retries in MD5 mode, which matches PostgreSQL"
        cols = [f"c{i}" for i in range(5)]
        rows = [(i, *["é" * 499 + str(i) for _ in cols]) for i in range(N_ROWS)]  # 5 x 1000 bytes
        t1, t2 = self._create(cols, "varchar2(1000)", "varchar(1000)", rows, rows)
        self._assert_checksums_match(t1, t2, modes=("md5",))
        self._assert_no_download(t1, t2)

    def test_clob_no_download(self):
        "CLOBs are hashed in chunks in SQL, with the same result as PostgreSQL"
        rows = [(i, "é" * 2500 + "lorem ipsum " * 400 * i, None if i == 3 else "x") for i in range(N_ROWS)]
        t1, t2 = self._create(["c0", "c1"], "clob", "text", rows, rows)
        self._assert_checksums_match(t1, t2)
        self._assert_no_download(t1, t2)

    def test_clob_longer_on_other_side(self):
        "Chunks cover the longest Oracle value; a longer value on the other side must still differ"
        rows = [(i, "x" * 1500) for i in range(N_ROWS)]
        changed = (4, "x" * 2500)
        t1, t2 = self._create(["body"], "clob", "text", rows, rows[:4] + [changed] + rows[5:])

        self._assert_one_row_differs(self._diff(t1, t2), 4, rows[4][1:], changed[1:])

    def test_clob_with_emoji(self):
        """Oracle counts an emoji in a CLOB as 2 characters (UTF-16), PostgreSQL as 1, so the chunks of such
        values differ and so do the checksums. The rows still compare equal once downloaded."""
        rows = [(i, "😀" * 600 + "x" * 1000) for i in range(N_ROWS)]
        t1, t2 = self._create(["body"], "clob", "text", rows, rows)
        self.assertEqual(self._diff(t1, t2), [])

    def test_nvarchar2(self):
        "NVARCHAR2(2000) holds 2000 CJK chars, which are 6000 bytes in UTF-8: ORA-01401 when converted to VARCHAR2"
        rows = [(i, f"{i}" + "中" * 1999) for i in range(N_ROWS)]
        changed = (4, rows[4][1][:-1] + "文")
        t1, t2 = self._create(["body"], "nvarchar2(2000)", "varchar(2000)", rows, rows[:4] + [changed] + rows[5:])

        self._assert_one_row_differs(self._diff(t1, t2), 4, rows[4][1:], changed[1:])

    def test_nvarchar2_no_download(self):
        rows = [(i, f"{i}" + "中" * 1999, "ünïcode") for i in range(N_ROWS)]
        t1, t2 = self._create(["c0", "c1"], "nvarchar2(2000)", "varchar(2000)", rows, rows)
        self._assert_checksums_match(t1, t2)
        self._assert_no_download(t1, t2)

    def test_many_columns_no_download(self):
        "Even MD5-hashed, 250 columns are over 4000 bytes: MD5 mode hashes them in groups"
        cols = [f"c{i}" for i in range(250)]
        rows = [(i, *[f"value {c} {i}" for c in range(250)]) for i in range(N_ROWS)]
        t1, t2 = self._create(cols, "varchar2(30)", "varchar(30)", rows, rows)
        self._assert_checksums_match(t1, t2, modes=("md5",))
        self._assert_no_download(t1, t2)
