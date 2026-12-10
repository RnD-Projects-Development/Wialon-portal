"""
Copy FFC Fleet Safety's old SQLite data into Supabase (one time)
================================================================
FFC used to keep everything in instance/fleet_safety.sqlite. Inside the portal it keeps it in the
Supabase project's `ffc` schema (ffc/db.py). This copies over what is worth keeping:

  events, daily_stats, trakker_days   the Trakker archive (the last ~30 days), so it is not downloaded again
  vehicles                            the vehicle master
  settings: TRAKKER_CALC_VERSION      without it every archived day would be rebuilt from Trakker
  settings: VEHICLES_REMOVED          vehicles deleted on the Vehicles page, so the archive keeps them out

and leaves out what starts fresh: users (sign-in is now the portal's accounts), the e-mail log and its
send markers. It also sets DAILY_REPORT_START to today (Pakistan time), so the portal's FFC mails reports
from today's data onward and never re-sends a day the old FFC already mailed. Run it on the day you
switch over, with the old ffcapp service already stopped.

  python migrate_ffc_sqlite.py "C:\\path\\to\\fleet_safety.sqlite"
  python migrate_ffc_sqlite.py "...\\fleet_safety.sqlite" --yes          # no confirmation prompt
  python migrate_ffc_sqlite.py --check                                   # only test the connection

It creates the ffc schema and tables when missing, and lets the portal's accounts table accept client
"ffc". The copied tables are emptied first, so running it again replaces rather than duplicates; do not
run it again once the new FFC has been live for a while, or its newer archive days are replaced too.
Needs SUPABASE_DB_URL in .env (Supabase > Connect > Session pooler). The SQLite file is only read.
"""

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import supabase_client  # noqa: F401  (loads .env into os.environ)
from ffc import db as dbm

TABLES = {   # table -> columns copied (the order they are inserted in)
    "vehicles": ["id", "reg_no", "employee_name", "designation", "department", "base_location", "make",
                 "model", "p_no", "category", "active", "updated_at"],
    "events": ["id", "reg_no", "event_time", "event_date", "raw_message", "event_type", "limit_kph", "speed",
               "latitude", "longitude", "source", "created_at"],
    "daily_stats": ["reg_no", "stat_date", "distance_km", "max_speed", "night_km", "source", "updated_at"],
    "trakker_days": ["day", "status", "detail", "attempted_at"],
}
IDENTITY_TABLES = ("vehicles", "events")
KEPT_SETTINGS = ("TRAKKER_CALC_VERSION", "VEHICLES_REMOVED")
FRESH_TABLES = ("settings", "report_log", "report_recipients", "api_sources")   # emptied, not copied
CLIENT_CHECK = """
ALTER TABLE public.accounts DROP CONSTRAINT IF EXISTS accounts_client_check;
ALTER TABLE public.accounts ADD CONSTRAINT accounts_client_check
    CHECK (client IN ('unilever', 'sos', 'tcs', 'ffc'));
"""
PKT = timezone(timedelta(hours=5))
BATCH = 1000


def connect():
    import psycopg
    url = dbm.database_url()
    if not url:
        sys.exit("SUPABASE_DB_URL is not set in .env. In Supabase: Connect > Session pooler, copy the URI, "
                 "put your database password in it, and add it to .env as SUPABASE_DB_URL=...")
    try:
        return psycopg.connect(url, prepare_threshold=None)
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Could not connect to Supabase: {e}")


def read_sqlite(path):
    if not os.path.isfile(path):
        sys.exit(f"No such file: {path}")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)   # read only: the file is never changed
    src.row_factory = sqlite3.Row
    have = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    missing = [t for t in TABLES if t not in have]
    if missing:
        sys.exit(f"{path} is not an FFC database: no table {', '.join(missing)}")
    return src


def copy(src, conn):
    counts = {}
    with conn.cursor() as cur:
        cur.execute(CLIENT_CHECK)
        dbm.init_db(conn)
        cur.execute("TRUNCATE " + ", ".join(f"ffc.{t}" for t in (*TABLES, *FRESH_TABLES)))
        for table, cols in TABLES.items():
            rows = [tuple(r[c] for c in cols) for r in src.execute(f"SELECT {', '.join(cols)} FROM {table}")]
            sql = (f"INSERT INTO ffc.{table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})")
            for i in range(0, len(rows), BATCH):
                cur.executemany(sql, rows[i:i + BATCH])
            counts[table] = len(rows)
            print(f"  {table:<13} {len(rows):>7} rows")
        for table in IDENTITY_TABLES:   # new rows continue after the copied ids
            cur.execute(f"SELECT setval(pg_get_serial_sequence('ffc.{table}', 'id'), "
                        f"COALESCE((SELECT MAX(id) FROM ffc.{table}), 0) + 1, false)")
        now = datetime.now().replace(microsecond=0).isoformat()
        kept = {r["key"]: r["value"] for r in src.execute("SELECT key, value FROM settings")
                if r["key"] in KEPT_SETTINGS}
        kept["DAILY_REPORT_START"] = datetime.now(PKT).date().isoformat()
        for key, value in kept.items():
            cur.execute("INSERT INTO ffc.settings (key, value, updated_at) VALUES (%s, %s, %s)", (key, value, now))
        print(f"  settings      {', '.join(f'{k}={v[:40]}' for k, v in kept.items())}")
    return counts


def verify(conn, counts):
    ok = True
    with conn.cursor() as cur:
        for table, n in counts.items():
            cur.execute(f"SELECT COUNT(*) FROM ffc.{table}")
            got = cur.fetchone()[0]
            mark = "ok" if got == n else "MISMATCH"
            ok = ok and got == n
            print(f"  {table:<13} sqlite {n:>7}   supabase {got:>7}   {mark}")
    return ok


def main():
    ap = argparse.ArgumentParser(description="Copy FFC's SQLite data into Supabase (schema ffc).",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("sqlite_file", nargs="?", help="path to fleet_safety.sqlite")
    ap.add_argument("--yes", action="store_true", help="do not ask before replacing the ffc tables")
    ap.add_argument("--check", action="store_true", help="only test the Supabase connection")
    ap.add_argument("--mail-start-today", action="store_true",
                    help="only set DAILY_REPORT_START to today (PKT), touching no data: run on switch-over day "
                         "so the portal never re-mails a day the old FFC already sent")
    a = ap.parse_args()

    conn = connect()
    if a.mail_start_today:
        today = datetime.now(PKT).date().isoformat()
        with conn.cursor() as cur:
            cur.execute("INSERT INTO ffc.settings (key, value, updated_at) VALUES ('DAILY_REPORT_START', %s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (today, datetime.now().replace(microsecond=0).isoformat()))
        conn.commit()
        print(f"DAILY_REPORT_START = {today}: reports are mailed for {today} onward (the first goes out after "
              f"midnight tonight).")
        return
    if a.check:
        with conn.cursor() as cur:
            cur.execute("SELECT current_user, version()")
            user, version = cur.fetchone()
        print(f"Connected to Supabase as {user}: {version.split(',')[0]}")
        return
    if not a.sqlite_file:
        ap.error("give the path to fleet_safety.sqlite (or --check)")

    src = read_sqlite(a.sqlite_file)
    print(f"From {a.sqlite_file}:")
    for table in TABLES:
        print(f"  {table:<13} {src.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:>7} rows")
    if not a.yes:
        answer = input("This empties FFC's tables in Supabase and copies these in. Continue? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            sys.exit("Nothing changed.")

    print("Copying (one transaction: all of it or nothing)...")
    try:
        counts = copy(src, conn)
        conn.commit()
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        sys.exit(f"Failed, nothing was changed in Supabase: {e}")

    print("Checking:")
    if not verify(conn, counts):
        sys.exit("Row counts differ: run it again, or check the errors above.")
    print("Done. Next: python create_account.py --username <name> --client ffc "
          "(the first FFC account to sign in becomes its admin).")


if __name__ == "__main__":
    main()
