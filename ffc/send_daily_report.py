"""Send the fleet-safety e-mails by hand (one e-mail per group; both groups unless --group is given), from the portal folder (the daily ones go out automatically after the nightly archive).

    python -m ffc.send_daily_report                       # yesterday, management + staff
    python -m ffc.send_daily_report --date 2026-11-03
    python -m ffc.send_daily_report --date yesterday --group management
    python -m ffc.send_daily_report --from 2026-10-28 --to 2026-11-03 --group staff --to-email x@y.com

Exit code is non-zero if any group failed to send.
"""
import argparse
import sys
from datetime import date, timedelta

from . import db as dbm
from . import emailer
from . import create_app


def resolve(d):
    if not d or d == "yesterday":
        return (date.today() - timedelta(days=1)).isoformat()
    if d == "today":
        return date.today().isoformat()
    return d


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="single day (YYYY-MM-DD | yesterday | today). Default: yesterday")
    ap.add_argument("--from", dest="d_from", help="range start")
    ap.add_argument("--to", dest="d_to", help="range end")
    ap.add_argument("--group", choices=["management", "staff", "all"], action="append",
                    help="repeatable; default: management and staff")
    ap.add_argument("--to-email", action="append", default=[], help="send only to this address (repeatable), not the regular To/CC")
    ap.add_argument("--dry-run", action="store_true", help="build the reports but do not send")
    args = ap.parse_args()

    d_from = resolve(args.d_from or args.date)
    d_to = resolve(args.d_to or args.d_from or args.date)
    groups = args.group or ["management", "staff"]

    app = create_app(start_jobs=False)
    with app.app_context():
        db = dbm.get_db()
        customer = app.config["CUSTOMER_NAME"]
        to, cc = (args.to_email, []) if args.to_email else (emailer.report_to(), emailer.report_cc())
        failed = 0
        for g in groups:   # one e-mail per group, as at night
            if args.dry_run:
                rep = emailer.build_report(db, customer, g, d_from, d_to)
                s = rep["summary"]
                print(f"[dry-run] {rep['subject']}: {s['total_vehicles']} vehicles, {s['total_violations']} violations, "
                      f"attachment {rep['filename']} ({len(rep['xlsx'])//1024} KB) -> To: {', '.join(to)}"
                      + (f" · CC: {', '.join(cc)}" if cc else ""))
                continue
            # --to-email sends to those addresses only, as a manual send
            ok, detail = emailer.send_report(db, customer, g, d_from, d_to, to, cc,
                                             kind=("manual:" + g) if args.to_email else g)
            print(f"{g}: {detail}")
            failed += 0 if ok else 1
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
