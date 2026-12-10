"""Benchmark the Oracle checksum of long strings (CLOBs hashed in chunks, wide rows hashed per column).

Creates temporary tables BENCH_*, times TableSegment.count_and_checksum() on them and drops them. "first" is the
first run, with the LOBs not yet in the buffer cache; "warm" the best of the next 3.
Results are documented in docs/supported-databases.md ("Oracle: long rows and CLOBs"); update them when this changes.

Usage:
    docker compose up -d oracle
    ORACLE_URI=oracle://<user>:<password>@localhost/<database> uv run python dev/benchmark_oracle_long_strings.py [ROWS]
"""

import os
import sys
import time

from namidiff import connect
from namidiff.hashdiff_tables import HashDiffer
from namidiff.table_segment import TableSegment

ROWS = int(sys.argv[1]) if len(sys.argv) > 1 else 10_000

X4000 = "rpad('x', 4000, 'x')"
CLOB_10K = f"to_clob({X4000}) || {X4000} || rpad('x', 2000, 'x')"

CASES = [
    # name, column type, value of each row
    ("varchar2_4000", "varchar2(4000)", X4000),
    ("clob_100", "clob", "to_clob(rpad('x', 100, 'x'))"),
    ("clob_10k", "clob", CLOB_10K),
    ("clob_100_longest_10k", "clob", f"case when level = 1 then {CLOB_10K} else to_clob(rpad('x', 100, 'x')) end"),
    ("clob_50pct_null", "clob", f"case when mod(level, 2) = 0 then {CLOB_10K} end"),
]


def main():
    db = connect(os.environ["ORACLE_URI"])
    differ = HashDiffer()
    print(f"{ROWS} rows per table")
    for name, coltype, value in CASES:
        tbl = f"BENCH_{name.upper()}"
        try:
            db.query(f"drop table {tbl}")
        except Exception:
            pass
        db.query(f"create table {tbl} (id int primary key, body {coltype})")
        db.query(f"insert into {tbl} select level, {value} from dual connect by level <= {ROWS}")
        db.query("commit")
        try:
            seg = TableSegment(db, (tbl,), ("ID",), extra_columns=("BODY",)).with_schema()
            seg, _ = differ._with_chunked_columns(seg, seg)
            mode = f"{seg._chunked_columns['BODY']} chunks" if seg._chunked_columns else "plain"
            try:
                first = _timed(seg.count_and_checksum)
            except Exception:
                seg, mode = seg.with_md5_text_columns(), "md5 retry"  # like HashDiffer, after ORA-01489
                first = _timed(seg.count_and_checksum)

            warm = min(_timed(seg.count_and_checksum) for _ in range(3))
            print(
                f"{name:22} {mode:10} first {first:6.2f}s ({first / ROWS * 1e6:6.1f} us/row)"
                f"   warm {warm:6.2f}s ({warm / ROWS * 1e6:6.1f} us/row)"
            )
        finally:
            db.query(f"drop table {tbl}")


def _timed(f):
    start = time.monotonic()
    f()
    return time.monotonic() - start


if __name__ == "__main__":
    main()
