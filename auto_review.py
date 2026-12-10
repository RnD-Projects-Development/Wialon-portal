"""
Automatic reviews
=================
Rules that mark some violations Genuine or False without a person, so reviewers only handle what the
rules do not cover. The rules are in auto_review_rules.json, per tenant, each one:

  {"name": "fatigue-calculated-on-server", "type": "FATIGUE_DRIVING", "verdict": "GENUINE", "why": "..."}

  name     shown in apply_auto_reviews.py's counts
  type     the violation type it applies to
  verdict  GENUINE or FALSE
  check    instead of verdict: "seatbelt_conditions" takes the verdict from the check stored with each
           violation (seatbelt_conditions.py: GENUINE when it meets the conditions, FALSE when not);
           a violation the check could not decide is left for a person
  why      for people reading the file; not used

Every rule is the user's own decision: none is ever added here on a guess.

A rule only fills in a violation that has no verdict yet. It never replaces one: not a person's, and
not one an earlier rule set. So a person can change a rule's verdict, and the nightly recalculation of
recent days will not change it back. Rules run as each day is archived (reports.ReportService.archive_day);
apply_auto_reviews.py runs them once over days archived before a rule existed.
"""

import json
import os

import seatbelt_conditions
import violation_store

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RULES_FILE = os.path.join(BASE_DIR, "auto_review_rules.json")


def rules(tenant_key, path=RULES_FILE):
    """The tenant's rules, checked. Read on every call, so an edit to the file needs no restart."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        found = json.load(f).get(tenant_key) or []
    for rule in found:
        missing = [k for k in ("name", "type") if not rule.get(k)]
        if not rule.get("verdict") and not rule.get("check"):
            missing.append("verdict")
        if missing:
            raise ValueError(f"{path}: a {tenant_key} rule is missing {', '.join(missing)}")
        if rule.get("check"):
            if rule["check"] != seatbelt_conditions.CHECK:
                raise ValueError(f"{path}: rule {rule['name']} has check {rule['check']}, "
                                 f"not {seatbelt_conditions.CHECK}")
            continue
        if rule["verdict"] not in violation_store.VERDICTS:
            raise ValueError(f"{path}: rule {rule['name']} has verdict {rule['verdict']}, "
                             f"not one of {', '.join(violation_store.VERDICTS)}")
    return found


def matches(rule, v):
    return v["type"] == rule["type"]


def verdict(rule, v):
    """The rule's verdict for a violation it matches; None when its check could not decide."""
    if rule.get("check"):
        found = seatbelt_conditions.result(v) or {}
        return found.get("verdict") if found.get("verdict") in violation_store.VERDICTS else None
    return rule["verdict"]


def decide(rule_list, violations):
    """{review key: (verdict, rule name)} for the violations a rule covers; the first matching rule wins.
    Wialon's double-fired alerts share a key, so they get one verdict."""
    decided = {}
    for v in violations:
        key = violation_store.review_key(v)
        if key in decided:
            continue
        rule = next((r for r in rule_list if matches(r, v)), None)
        if rule:
            found = verdict(rule, v)
            if found:
                decided[key] = (found, rule["name"])
    return decided


def apply(service, violations):
    """Save the rules' verdicts for these violations where none is stored yet. Returns how many
    violations a rule covered (stored verdicts among them are left as they were)."""
    decided = decide(rules(service.tenant_key), violations)
    if not decided:
        return 0
    service.store.add_auto_reviews(decided)
    service.note_auto_reviews(decided)
    return len(decided)
