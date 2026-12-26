"""Build the id-to-text lookup used by store.py. Usage: build_db.py <corpus_norm.parquet> <out.duckdb>"""
import sys, duckdb
src, out = sys.argv[1:3]
c = duckdb.connect(out)
c.execute(f"create table docs as select 'd'||substr(sha1(path),1,14) sid, path, source, text from read_parquet('{src}')")
c.execute("create unique index i_sid on docs(sid)")
c.execute("create unique index i_path on docs(path)")
print(c.execute("select count(*) from docs").fetchone())
