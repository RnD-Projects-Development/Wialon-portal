"""
Apply the automatic review rules to days already archived
=========================================================
New days are marked as they are archived (reports.ReportService.archive_day). This marks the days
archived before a rule existed: every violation in the archive window that a rule covers and that has
no verdict yet. Verdicts already stored, a person's or a rule's, are never changed.

  python apply_auto_reviews.py              preview: what would be marked, nothing is written
  python apply_auto_reviews.py --apply      write the verdicts
  python apply_auto_reviews.py --tenant sos ...

Restart the portal after --apply: it holds verdicts in memory and reads them from the table only when
it starts, so until then the new ones show as pending (the API included).
"""

import argparse
import sys
import time
from collections import Counter

import auto_review
import reports
import road_limits
import tenants
import violation_store
import wialon_alerts
from supabase_client import db


def main():
    p = argparse.ArgumentParser(description="Apply the automatic review rules to archived days.")
    p.add_argument("--tenant", default="unilever", choices=sorted(tenants.TENANTS))
    p.add_argument("--apply", action="store_true", help="write the verdicts (without it, only a preview)")
    a = p.parse_args()

    tenant = tenants.TENANTS[a.tenant]
    rule_list = auto_review.rules(tenant.key)
    if not rule_list:
        sys.exit(f"No rules for {tenant.label} in {auto_review.RULES_FILE}.")
    store = violation_store.ViolationStore(db.supabase_client, prefix=tenant.table_prefix, alerts=tenant.fatigue_alerts)

    today = reports.day_start(int(time.time()))
    first = reports.day_name(today - reports.ARCHIVE_DAYS * reports.DAY_SEC)
    last = reports.day_name(today - reports.DAY_SEC)
    done = store.done_days(first, last)
    if not done:
        sys.exit(f"No archived days between {first} and {last}.")

    print(f"{tenant.label}: {len(done)} archived days, {first} to {last}")
    for r in rule_list:
        print(f"  rule {r['name']}: {r['type']} -> {r.get('verdict') or r['check']}")

    violations = [v for v in store.load(first, last, types=sorted({r["type"] for r in rule_list}))
                  if reports.violation_store_day(v) in done]
    env = wialon_alerts.load_env()
    sessions = wialon_alerts.SessionPool(env.get("WIALON_BASE_URL", "https://hst-api.wialon.eu"),
                                         token_env=tenant.token_env)
    try:
        roads = road_limits.RoadLimits(sessions.use, tenant.resource_name)
        if any(r.get("check") == road_limits.CHECK for r in rule_list):
            violations, _sure = roads.settle(violations, tenant.type_labels)     # as the portal shows them
        decided = auto_review.decide(rule_list, violations, roads)
    finally:
        sessions.close()
    stored = store.load_reviews(today - reports.ARCHIVE_DAYS * reports.DAY_SEC)
    new = {k: d for k, d in decided.items() if k not in stored}
    kept = Counter(stored[k] for k in decided if k in stored)

    print(f"\n{len(decided)} violations covered by the rules")
    print(f"  already reviewed, left as they are: {sum(kept.values())}"
          + (f" ({', '.join(f'{n} {v}' for v, n in sorted(kept.items()))})" if kept else ""))
    by_rule = Counter((rule, verdict) for verdict, rule in new.values())
    print(f"  no verdict yet, {'marking' if a.apply else 'would mark'}: {len(new)}")
    for (rule, verdict), n in sorted(by_rule.items()):
        print(f"    {n} {verdict} by {rule}")

    if not a.apply:
        print("\nPreview only, nothing written. Run again with --apply to save these verdicts.")
        return
    if new:
        store.add_auto_reviews(new)
    print(f"\nSaved {len(new)} verdicts. Restart the portal so it shows them.")


if __name__ == "__main__":
    main()
