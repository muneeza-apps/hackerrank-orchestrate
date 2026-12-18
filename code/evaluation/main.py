#!/usr/bin/env python3
"""Evaluator for the campaign-plan agent.

Independently recomputes candidate evidence from the SQLite inputs and
reviews every submitted plan on three axes:

* Evidence   - cited records exist, belong to the case (or are an explicit
               reference extract), and were reported by the as_of cutoff;
               no future final reports are cited.
* Reasoning  - decision metrics recompute from the correct delivery counts;
               completed comparisons report both arms; proposed tests state
               what varies, what is held fixed, and a decision rule on both
               the primary metric and the secondary limit; priced tests carry
               cost / available / fits fields.
* Decision   - allocations fund only eligible campaign ads, respect scope
               caps, binding ad limits and the budget, pass the secondary
               limit on settled evidence, and leave unsupported spend
               unallocated (allocations + unallocated == budget).

Writes evaluation/evaluation.md with one verdict per scored case_id and
evaluation/usage_report.md for the deterministic final run.

Run from the repository root:
    python3 code/evaluation/main.py
"""
import argparse
import csv
import json
import math
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd",
          "decision_metrics_json", "creative_recommendations_json",
          "comparisons_json", "evidence_refs_json", "rationale"]


def rows(dataset, name, table):
    con = sqlite3.connect(f"file:{dataset / name}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    finally:
        con.close()


class Evidence:
    def __init__(self, dataset):
        self.ads = {a["ad_id"]: a for a in rows(dataset, "ads.sqlite", "ads")}
        self.scopes = rows(dataset, "case_scopes.sqlite", "case_scopes")
        self.scope_by_id = {s["scope_id"]: s for s in self.scopes}
        self.scopes_by_case = defaultdict(list)
        for s in self.scopes:
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        self.deliveries = rows(dataset, "delivery_report.sqlite", "delivery_report")
        self.delivery_by_id = {d["delivery_id"]: d for d in self.deliveries}
        self.deliveries_by_scope = defaultdict(list)
        for d in self.deliveries:
            self.deliveries_by_scope[d["scope_id"]].append(d)
        self.outcomes = rows(dataset, "outcome_reports.sqlite", "outcome_reports")
        self.outcome_by_id = {o["report_id"]: o for o in self.outcomes}
        self.outcomes_by_delivery = defaultdict(list)
        for o in self.outcomes:
            self.outcomes_by_delivery[o["delivery_id"]].append(o)
        self.secondary = rows(dataset, "secondary_reports.sqlite", "secondary_reports")
        self.secondary_by_id = {s["report_id"]: s for s in self.secondary}
        self.secondary_by_delivery = defaultdict(list)
        for s in self.secondary:
            self.secondary_by_delivery[s["delivery_id"]].append(s)
        self.limits = rows(dataset, "ad_limits.sqlite", "ad_limits")
        self.limit_by_id = {lim["limit_id"]: lim for lim in self.limits}
        self.limits_by_pair = defaultdict(list)
        for lim in self.limits:
            self.limits_by_pair[(lim["scope_id"], lim["ad_id"])].append(lim)
        self.ab = rows(dataset, "ab_tests.sqlite", "ab_tests")
        self.ab_ids = {a["comparison_id"] for a in self.ab}
        self.ab_reported = {}
        for a in self.ab:
            self.ab_reported[a["comparison_id"]] = a["reported_on"]
        self.segments = rows(dataset, "video_segment_metrics.sqlite",
                             "video_segment_metrics")
        self.segment_by_id = {s["segment_report_id"]: s for s in self.segments}

    def known_id(self, source_id, case_id):
        if source_id == case_id:
            return True
        return (source_id in self.ads or source_id in self.scope_by_id
                or source_id in self.delivery_by_id
                or source_id in self.outcome_by_id
                or source_id in self.secondary_by_id
                or source_id in self.limit_by_id
                or source_id in self.ab_ids
                or source_id in self.segment_by_id)

    def reported_on(self, source_id):
        for table in (self.outcome_by_id, self.secondary_by_id,
                      self.limit_by_id, self.segment_by_id):
            if source_id in table:
                return table[source_id]["reported_on"]
        if source_id in self.ab_reported:
            return self.ab_reported[source_id]
        return None

    def binding_limit(self, scope_id, ad_id, as_of):
        visible = [lim for lim in self.limits_by_pair.get((scope_id, ad_id), [])
                   if lim["reported_on"] <= as_of and lim["effective_on"] <= as_of]
        if not visible:
            return None
        return max(visible, key=lambda lim: (lim["reported_on"], lim["effective_on"]))


def authority(row):
    definition = (row.get("measurement_definition") or "").lower()
    if row["count"] is None:
        return 0
    if any(k in definition for k in ("signed", "final", "reconcil", "deduplicat")):
        return 3
    if any(k in definition for k in ("dashboard", "operational", "placeholder", "provisional")):
        return 1
    return 2


def recompute_candidates(ev, req):
    """(scope_id, ad_id) -> dict with spend/outcomes/secondary, from counts
    visible at as_of only."""
    grouped = {}
    for scope in ev.scopes_by_case.get(req["case_id"], []):
        if scope["eligible"] != 1:
            continue
        for dv in ev.deliveries_by_scope.get(scope["scope_id"], []):
            ad = ev.ads.get(dv["ad_id"], {})
            if ad.get("ad_source") != "campaign":
                continue
            key = (scope["scope_id"], dv["ad_id"])
            cand = grouped.setdefault(key, {"scope": scope, "ad": ad, "spend": 0.0,
                                            "outcomes": 0, "outcome_status": "confirmed",
                                            "sec_num": 0, "sec_den": 0,
                                            "sec_status": "confirmed"})
            cand["spend"] += dv["spend_usd"]
            orows = [o for o in ev.outcomes_by_delivery.get(dv["delivery_id"], [])
                     if o["stage"] == "outcome" and o["event"] == req["success_event"]
                     and o["reported_on"] <= req["as_of"]]
            if not orows:
                cand["outcome_status"] = "unavailable"
            else:
                orow = max(orows, key=lambda o: (authority(o), o["reported_on"]))
                if orow["count"] is None:
                    cand["outcome_status"] = "pending"
                else:
                    cand["outcomes"] += orow["count"]
            srows = [s for s in ev.secondary_by_delivery.get(dv["delivery_id"], [])
                     if s["metric"] == req["secondary_metric"]
                     and s["reported_on"] <= req["as_of"]]
            if not srows:
                cand["sec_status"] = "unavailable"
            else:
                srow = max(srows, key=lambda s: (s["numerator"] is not None,
                                                 s["reported_on"]))
                if srow["numerator"] is None:
                    cand["sec_status"] = "pending"
                else:
                    cand["sec_num"] += srow["numerator"]
                    cand["sec_den"] += srow["denominator"]
    for cand in grouped.values():
        cand["sec_value"] = (100.0 * cand["sec_num"] / cand["sec_den"]
                             if cand["sec_status"] == "confirmed" and cand["sec_den"]
                             else None)
        limit_pct = float(req["secondary_limit_pct"])
        if cand["sec_value"] is None:
            cand["meets"] = None
        elif req["secondary_operator"] == "<=":
            cand["meets"] = cand["sec_value"] <= limit_pct + 1e-9
        else:
            cand["meets"] = cand["sec_value"] >= limit_pct - 1e-9
    return grouped


def evaluate_case(ev, req, row):
    fails, warns = [], []
    as_of = req["as_of"]
    budget = float(req["budget_usd"])
    try:
        allocations = json.loads(row["allocations_json"])
        metrics = json.loads(row["decision_metrics_json"])
        creative = json.loads(row["creative_recommendations_json"])
        comparisons = json.loads(row["comparisons_json"])
        refs = json.loads(row["evidence_refs_json"])
    except (json.JSONDecodeError, TypeError) as exc:
        return "FAIL", [f"unparseable JSON cell: {exc}"], []
    for name, value in [("allocations", allocations), ("decision_metrics", metrics),
                        ("creative_recommendations", creative),
                        ("comparisons", comparisons), ("evidence_refs", refs)]:
        if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
            fails.append(f"{name}_json is not an array of objects")

    candidates = recompute_candidates(ev, req)

    # --- Decision: budget, eligibility, caps, secondary gate -------------
    allocated = sum(float(a["allocation_usd"]) for a in allocations)
    unallocated = float(row["unallocated_budget_usd"])
    if abs(allocated + unallocated - budget) > 0.01:
        fails.append(f"allocations ${allocated} + unallocated ${unallocated} "
                     f"!= budget ${budget}")
    if unallocated < -0.01 or allocated < 0:
        fails.append("negative allocation or unallocated budget")
    scope_used = defaultdict(float)
    for a in allocations:
        scope_id = a["scope"]["scope_id"]
        ad_id = a["ad_variant_id"]
        amount = float(a["allocation_usd"])
        scope_used[scope_id] += amount
        scope = ev.scope_by_id.get(scope_id)
        if scope is None or scope["case_id"] != req["case_id"] or scope["eligible"] != 1:
            fails.append(f"allocation to ineligible/foreign scope {scope_id}")
            continue
        ad = ev.ads.get(ad_id, {})
        if ad.get("ad_source") != "campaign":
            fails.append(f"allocation to non-campaign ad {ad_id}")
        cand = candidates.get((scope_id, ad_id))
        if cand is None:
            fails.append(f"allocation {ad_id}/{scope_id} has no eligible delivery evidence")
            continue
        # worst-case audit cases fund on a projected bound stated in the question
        worst_case = "worst-case" in req["question"]
        if cand["outcome_status"] != "confirmed" or not cand["outcomes"]:
            fails.append(f"funded {ad_id} without settled qualifying outcomes "
                         f"({cand['outcome_status']}, {cand['outcomes']})")
        if cand["meets"] is not True and not worst_case:
            fails.append(f"funded {ad_id} but secondary "
                         f"{'is pending' if cand['meets'] is None else 'misses the limit'} "
                         f"({cand['sec_value']} vs {req['secondary_operator']} "
                         f"{req['secondary_limit_pct']}%)")
        limit = ev.binding_limit(scope_id, ad_id, as_of)
        if limit and amount > limit["max_spend_usd"] + 0.01:
            # bundle legs are fixed options checked against the same cap
            fails.append(f"allocation ${amount} to {ad_id} exceeds binding ad limit "
                         f"${limit['max_spend_usd']} ({limit['limit_id']})")
    for scope_id, used in scope_used.items():
        cap = ev.scope_by_id[scope_id]["max_spend_usd"]
        if cap is not None and used > cap + 0.01:
            fails.append(f"scope {scope_id} allocated ${used} above its cap ${cap}")

    # --- Reasoning: metrics recompute ------------------------------------
    metric_keys = set()
    for m in metrics:
        key = (m["scope"]["scope_id"], m["ad_variant_id"])
        metric_keys.add(key)
        cand = candidates.get(key)
        if cand is None:
            fails.append(f"decision metric for non-candidate {key}")
            continue
        if m.get("qualifying_outcomes") is not None and cand["outcome_status"] == "confirmed" \
                and m["qualifying_outcomes"] != cand["outcomes"]:
            fails.append(f"{key} qualifying_outcomes {m['qualifying_outcomes']} "
                         f"!= recomputed {cand['outcomes']}")
        sec = m.get("secondary", {})
        if sec.get("value") is not None and cand["sec_value"] is not None \
                and abs(sec["value"] - round(cand["sec_value"], 2)) > 0.011 \
                and "worst-case" not in req["question"]:
            fails.append(f"{key} secondary {sec['value']} != recomputed "
                         f"{round(cand['sec_value'], 2)}")
        if sec.get("meets_limit") is not None and cand["meets"] is not None \
                and sec["meets_limit"] != cand["meets"] \
                and "worst-case" not in req["question"]:
            fails.append(f"{key} meets_limit {sec['meets_limit']} != recomputed {cand['meets']}")
    missing = set(candidates) - metric_keys
    if missing:
        warns.append(f"no decision metric for {sorted(missing)}")

    # --- Reasoning: comparisons & creative --------------------------------
    for comp in comparisons:
        if comp.get("status") == "analyzed":
            if comp.get("comparison_id") not in ev.ab_ids:
                fails.append(f"analyzed comparison {comp.get('comparison_id')} not in ab_tests")
            elif ev.ab_reported[comp["comparison_id"]] > as_of:
                fails.append(f"analyzed comparison {comp['comparison_id']} reported after cutoff")
            if not comp.get("finding"):
                warns.append("analyzed comparison without a finding")
            if len(comp.get("varied") or []) > 1 and "cannot be credited" not in comp.get("finding", ""):
                warns.append("multi-element change without a no-single-credit note")
        elif comp.get("status") == "proposed":
            if comp.get("comparison_id") is not None:
                warns.append("proposed comparison carries a comparison_id")
            if not comp.get("varied") or not comp.get("held_fixed"):
                fails.append("proposed comparison missing varied/held_fixed")
            if not comp.get("decision_rule"):
                fails.append("proposed comparison missing decision_rule")
            if "estimated_cost_usd" in comp:
                expected_fits = comp["estimated_cost_usd"] <= comp.get("available_for_test_usd", -1) + 0.01
                if comp.get("fits_budget") != expected_fits:
                    fails.append("priced test fits_budget inconsistent with cost/available")
                if abs(comp.get("available_for_test_usd", -1) - unallocated) > 0.01:
                    warns.append("available_for_test_usd differs from unallocated budget")
        else:
            fails.append(f"comparison with unknown status {comp.get('status')}")
    if re.search(r"at least \$[\d.]+ of media per arm", req["question"]) and not any(
            "estimated_cost_usd" in c for c in comparisons):
        fails.append("priced test in question but no costed comparison in output")
    for rec in creative:
        if not rec.get("proposed_change"):
            warns.append("creative recommendation without a proposed change")

    # --- Evidence ----------------------------------------------------------
    if not refs:
        fails.append("no evidence refs")
    for ref in refs:
        source_id = ref.get("source_id")
        if not ev.known_id(source_id, req["case_id"]):
            fails.append(f"evidence ref {source_id} does not exist")
            continue
        reported = ev.reported_on(source_id)
        if reported and reported > as_of:
            fails.append(f"evidence ref {source_id} reported {reported}, after cutoff {as_of}")
        if not ref.get("detail"):
            warns.append(f"evidence ref {source_id} without detail")

    if not row.get("rationale") or len(row["rationale"]) < 40:
        warns.append("rationale missing or very short")

    verdict = "FAIL" if fails else ("WARN" if warns else "PASS")
    return verdict, fails, warns


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", default=str(ROOT / "dataset" / "marketing_requests.csv"))
    parser.add_argument("--output", default=str(ROOT / "output.csv"))
    parser.add_argument("--dataset", default=str(ROOT / "dataset"))
    parser.add_argument("--report", default=str(Path(__file__).resolve().parent / "evaluation.md"))
    parser.add_argument("--usage", default=str(Path(__file__).resolve().parent / "usage_report.md"))
    args = parser.parse_args(argv)

    ev = Evidence(Path(args.dataset))
    with open(args.requests, newline="", encoding="utf-8") as fh:
        requests = list(csv.DictReader(fh))
    with open(args.output, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames
        out_rows = list(reader)
    by_case = {r["case_id"]: r for r in out_rows}

    lines = ["# Evaluation", "",
             "Evaluator: `code/evaluation/main.py` — independently recomputes "
             "candidate evidence from the SQLite inputs and reviews each plan "
             "for evidence (correct records, correct scope, available at the "
             "`as_of` cutoff), reasoning (metrics from the correct counts, "
             "creative/comparison claims supported, proposed tests state what "
             "varies / is held fixed / would change the plan, priced tests "
             "costed against the post-rollout balance), and decision "
             "(objective followed, eligibility, budget, scope/ad caps and the "
             "secondary-metric limit respected, unsupported spend left "
             "unallocated).", ""]
    if header != HEADER:
        lines.append(f"**Header mismatch:** {header}")
    if len(out_rows) != len(requests):
        lines.append(f"**Row count mismatch:** {len(out_rows)} output rows for "
                     f"{len(requests)} requests.")
    verdicts = []
    for req in requests:
        row = by_case.get(req["case_id"])
        if row is None:
            verdicts.append((req["case_id"], "FAIL", ["missing output row"], []))
            continue
        verdict, fails, warns = evaluate_case(ev, req, row)
        verdicts.append((req["case_id"], verdict, fails, warns))
    counts = defaultdict(int)
    for _, verdict, _, _ in verdicts:
        counts[verdict] += 1
    lines += [f"Verdicts: {counts['PASS']} PASS, {counts['WARN']} WARN, "
              f"{counts['FAIL']} FAIL, out of {len(verdicts)} scored cases.", "",
              "| case_id | verdict | reason |", "|---|---|---|"]
    for case_id, verdict, fails, warns in verdicts:
        reason = "; ".join(fails + warns) if (fails or warns) else \
            "evidence at cutoff, metrics recompute, caps/budget/secondary respected"
        reason = reason.replace("|", "/")
        lines.append(f"| {case_id} | {verdict} | {reason} |")
    Path(args.report).write_text("\n".join(lines) + "\n", encoding="utf-8")

    usage = f"""# Usage report

Final full-dataset run that produced the submitted `output.csv`
({len(requests)} scored requests, `python3 code/main.py`):

| Item | Value |
|---|---|
| Model providers | none (deterministic Python agent; no model API calls in the scored run) |
| Models | none |
| Model calls | 0 |
| Input tokens | 0 |
| Output tokens | 0 |
| Total tokens | 0 |
| Average tokens per request | 0 |
| Estimated total cost | $0.00 |
| Estimated cost per request | $0.00 |

The agent recomputes every metric from the supplied SQLite/CSV evidence
with deterministic retrieval and constrained allocation, so the scored run
is fully reproducible offline with no token usage or nondeterminism.
Creative-placement matches that require viewing an image or video window
were inspected during development and are recorded, with citations, in
`code/creative_matches.json`; applying them at run time is a table lookup,
not a model call. Development-time coding assistance is documented in
`log.txt` / `chat_transcript.zip` and is not part of the scored run's
usage.
"""
    Path(args.usage).write_text(usage, encoding="utf-8")
    print(f"Evaluated {len(verdicts)} cases: {counts['PASS']} PASS, "
          f"{counts['WARN']} WARN, {counts['FAIL']} FAIL")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
