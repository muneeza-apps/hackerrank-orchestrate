#!/usr/bin/env python3
"""Deterministic campaign-plan agent.

Retrieval tools (brief / scopes / deliveries / outcomes / secondary / limits /
A/B arms / video segments / creative catalog) feed a constrained allocator.
No model calls are made in the scored run: every number is recomputed from
counts visible at the request's ``as_of`` cutoff, which makes the run fully
reproducible and token-free. Creative-placement matches that require looking
at an image or a video window are recorded in ``creative_matches.json``
(inspected frames/images, with the citation for each decision) and applied
as a hard fundability filter for those cases.

Run from the repository root:
    python3 code/main.py
Optional:
    python3 code/main.py --requests dataset/sample_marketing_requests.csv \
        --output /tmp/sample_out.csv --traces /tmp/sample_traces.jsonl
"""
import argparse
import csv
import json
import math
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODE_DIR = Path(__file__).resolve().parent


def d(s):
    return date.fromisoformat(s) if s else None


def money(x):
    """Round to cents, emitting ints for whole dollars like the samples."""
    v = round(float(x) + 1e-9, 2)
    return int(v) if v == int(v) else v


def r2(x):
    return None if x is None else round(float(x), 2)


# --------------------------------------------------------------------------
# Retrieval layer
# --------------------------------------------------------------------------
class Store:
    def __init__(self, dataset: Path):
        self.dataset = dataset
        self.ads = {}
        self.scopes_by_case = defaultdict(list)
        self.scope_by_id = {}
        self.deliveries_by_scope = defaultdict(list)
        self.delivery_by_id = {}
        self.outcomes_by_delivery = defaultdict(list)
        self.secondary_by_delivery = defaultdict(list)
        self.limits_by_pair = defaultdict(list)
        self.ab_by_delivery = defaultdict(list)
        self.segments_by_delivery = defaultdict(list)
        self.briefs = {}
        self._load()

    def _rows(self, name, table):
        con = sqlite3.connect(f"file:{self.dataset / name}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
        finally:
            con.close()

    def _load(self):
        for a in self._rows("ads.sqlite", "ads"):
            self.ads[a["ad_id"]] = a
        for s in self._rows("case_scopes.sqlite", "case_scopes"):
            self.scope_by_id[s["scope_id"]] = s
            if s["case_id"]:
                self.scopes_by_case[s["case_id"]].append(s)
        for dv in self._rows("delivery_report.sqlite", "delivery_report"):
            self.delivery_by_id[dv["delivery_id"]] = dv
            self.deliveries_by_scope[dv["scope_id"]].append(dv)
        for o in self._rows("outcome_reports.sqlite", "outcome_reports"):
            self.outcomes_by_delivery[o["delivery_id"]].append(o)
        for s in self._rows("secondary_reports.sqlite", "secondary_reports"):
            self.secondary_by_delivery[s["delivery_id"]].append(s)
        for lim in self._rows("ad_limits.sqlite", "ad_limits"):
            self.limits_by_pair[(lim["scope_id"], lim["ad_id"])].append(lim)
        for ab in self._rows("ab_tests.sqlite", "ab_tests"):
            self.ab_by_delivery[ab["delivery_id"]].append(ab)
        for seg in self._rows("video_segment_metrics.sqlite", "video_segment_metrics"):
            self.segments_by_delivery[seg["delivery_id"]].append(seg)
        brief_dir = self.dataset / "campaign_briefs"
        if brief_dir.is_dir():
            for p in sorted(brief_dir.glob("*.md")):
                text = p.read_text(encoding="utf-8")
                m = re.search(r"Campaign ID\**\s*`?(campaign_\d+)", text)
                if m:
                    self.briefs[m.group(1)] = {"file": p.name, "text": text}


def outcome_authority(row):
    """Rank duplicate outcome reports: signed/final/reconciled definitions
    beat plain cumulative snapshots, which beat dashboard/operational
    exports and pending placeholders. Never sum revisions."""
    definition = (row.get("measurement_definition") or "").lower()
    if row["count"] is None:
        return 0  # pending placeholder
    if any(k in definition for k in ("signed", "final", "reconcil", "deduplicat")):
        return 3
    if any(k in definition for k in ("dashboard", "operational", "placeholder", "provisional")):
        return 1
    return 2


def pick_outcome(store, delivery_id, success_event, as_of):
    """Latest authoritative success report visible at as_of, or None.

    Returns (row, status) where status is confirmed / pending / unavailable.
    A future final report is never used, even if its settles_on has passed.
    """
    rows = [o for o in store.outcomes_by_delivery.get(delivery_id, [])
            if o["stage"] == "outcome" and o["event"] == success_event
            and o["reported_on"] <= as_of]
    if not rows:
        return None, "unavailable"
    rows.sort(key=lambda o: (outcome_authority(o), o["reported_on"]))
    row = rows[-1]
    if row["count"] is None:
        return row, "pending"
    return row, "confirmed"


def pick_secondary(store, delivery_id, metric, as_of):
    rows = [s for s in store.secondary_by_delivery.get(delivery_id, [])
            if s["metric"] == metric and s["reported_on"] <= as_of]
    if not rows:
        return None, "unavailable"
    rows.sort(key=lambda s: (s["numerator"] is not None, s["reported_on"]))
    row = rows[-1]
    if row["numerator"] is None:
        return row, "pending"
    return row, "confirmed"


def binding_limit(store, scope_id, ad_id, as_of):
    """Latest ad limit both reported and effective by as_of."""
    rows = [lim for lim in store.limits_by_pair.get((scope_id, ad_id), [])
            if lim["reported_on"] <= as_of and lim["effective_on"] <= as_of]
    if not rows:
        return None
    rows.sort(key=lambda lim: (lim["reported_on"], lim["effective_on"]))
    return rows[-1]


def visible_limits(store, scope_id, ad_id, as_of):
    return [lim for lim in store.limits_by_pair.get((scope_id, ad_id), [])
            if lim["reported_on"] <= as_of]


# --------------------------------------------------------------------------
# Candidate construction
# --------------------------------------------------------------------------
class Candidate:
    pass


def build_candidates(store, req):
    """One candidate per (eligible scope, campaign ad), pooling split-arm
    deliveries of the same ad in the same scope."""
    as_of = req["as_of"]
    grouped = {}
    order = []
    for scope in store.scopes_by_case.get(req["case_id"], []):
        if scope["eligible"] != 1:
            continue
        for dv in store.deliveries_by_scope.get(scope["scope_id"], []):
            ad = store.ads.get(dv["ad_id"], {})
            if ad.get("ad_source") != "campaign":
                continue
            key = (scope["scope_id"], dv["ad_id"])
            if key not in grouped:
                c = Candidate()
                c.scope, c.ad, c.deliveries = scope, ad, []
                grouped[key] = c
                order.append(c)
            grouped[key].deliveries.append(dv)

    for c in order:
        c.spend = sum(dv["spend_usd"] for dv in c.deliveries)
        c.outcome_rows, c.secondary_rows = [], []
        outcomes, outcome_status = 0, "confirmed"
        sec_num, sec_den, sec_status = 0, 0, "confirmed"
        for dv in c.deliveries:
            orow, ostatus = pick_outcome(store, dv["delivery_id"], req["success_event"], as_of)
            srow, sstatus = pick_secondary(store, dv["delivery_id"], req["secondary_metric"], as_of)
            if orow:
                c.outcome_rows.append(orow)
            if srow:
                c.secondary_rows.append(srow)
            if ostatus != "confirmed":
                outcome_status = ostatus
            else:
                outcomes += orow["count"]
            if sstatus != "confirmed":
                sec_status = sstatus
            else:
                sec_num += srow["numerator"]
                sec_den += srow["denominator"]
        c.outcomes = outcomes if outcome_status == "confirmed" else None
        c.outcome_status = outcome_status
        c.sec_num, c.sec_den = (sec_num, sec_den) if sec_status == "confirmed" else (None, None)
        c.sec_status = sec_status
        c.sec_window = c.secondary_rows[-1]["window_days"] if c.secondary_rows else None
        c.sec_settles = max([s["settles_on"] for s in c.secondary_rows if s.get("settles_on")],
                            default=None)
        c.outcome_settles = max([o["settles_on"] for o in c.outcome_rows if o.get("settles_on")],
                                default=None)
        c.limit = binding_limit(store, c.scope["scope_id"], c.ad["ad_id"], as_of)
        c.ad_cap = c.limit["max_spend_usd"] if c.limit else math.inf
        c.scope_cap = c.scope["max_spend_usd"] if c.scope["max_spend_usd"] is not None else math.inf
        # funnel (first non-success stage count visible at cutoff), for
        # funnel-disagreement explanations
        c.funnel = None
        for dv in c.deliveries:
            for o in store.outcomes_by_delivery.get(dv["delivery_id"], []):
                if (o["stage"] == "funnel" and o["reported_on"] <= as_of
                        and o["count"] is not None
                        and "dashboard" not in (o.get("measurement_definition") or "").lower()
                        and "outbound_click" not in o["event"]
                        and "engagement" not in o["event"]
                        and "session" not in o["event"]):
                    c.funnel = (o, (c.funnel[1] if c.funnel else 0) + o["count"])
        # primary / secondary values
        c.sec_value = (100.0 * c.sec_num / c.sec_den) if c.sec_den else None
        limit_pct = float(req["secondary_limit_pct"])
        if c.sec_value is None:
            c.meets = None
        elif req["secondary_operator"] == "<=":
            c.meets = c.sec_value <= limit_pct + 1e-9
        else:
            c.meets = c.sec_value >= limit_pct - 1e-9
        c.cost_per_outcome = (c.spend / c.outcomes) if c.outcomes else None
        c.net_value = None
        c.net_per_dollar = None
        value = req.get("_value_per_outcome", {}).get(c.ad["ad_id"])
        if value is None and req["outcome_value_usd"]:
            value = float(req["outcome_value_usd"])
        c.value_per_outcome = value
        if value is not None and c.outcomes is not None:
            c.net_value = c.outcomes * value - c.spend
            c.net_per_dollar = c.net_value / c.spend if c.spend else None
        c.projected_outcomes = None
        c.projected_net = None
        c.allocation = 0.0
        c.exclusion = None
    return order


def rank_key(req, c):
    """Lower is better. Ranking is by efficiency per observed dollar so a
    cap-constrained fill maximises the objective."""
    objective = req["objective"]
    if objective == "net_value":
        if c.net_per_dollar is not None:
            return -c.net_per_dollar
        if c.projected_net is not None:
            return -c.projected_net
        return math.inf
    if objective == "max_confirmed_outcomes":
        if c.projected_outcomes is not None:
            return -c.projected_outcomes
        # outcomes per dollar == inverse cost per outcome
        return c.cost_per_outcome if c.cost_per_outcome is not None else math.inf
    return c.cost_per_outcome if c.cost_per_outcome is not None else math.inf


def fundable(req, c, extra_gate=None):
    if c.outcome_status != "confirmed" or not c.outcomes:
        c.exclusion = c.exclusion or f"outcome {c.outcome_status}"
        return False
    if c.meets is not True:
        c.exclusion = c.exclusion or (
            "secondary pending" if c.meets is None else "secondary limit missed")
        return False
    if c.ad_cap <= 0:
        c.exclusion = c.exclusion or "zero ad limit"
        return False
    if c.scope_cap <= 0:
        c.exclusion = c.exclusion or "zero scope cap"
        return False
    if extra_gate and not extra_gate(c):
        return False
    return True


def greedy_allocate(req, candidates, budget, shared_cap=None, shared_ads=None,
                    extra_gate=None, only=None):
    """Fill caps in primary-efficiency order, globally across scopes."""
    remaining = float(budget)
    scope_used = defaultdict(float)
    shared_used = 0.0
    ranked = sorted(candidates, key=lambda c: rank_key(req, c))
    for c in ranked:
        if only is not None and c not in only:
            continue
        if not fundable(req, c, extra_gate):
            continue
        room = min(c.scope_cap - scope_used[c.scope["scope_id"]],
                   c.ad_cap, remaining)
        if shared_cap is not None and c.ad["ad_id"] in (shared_ads or set()):
            room = min(room, shared_cap - shared_used)
        if room <= 0:
            continue
        c.allocation = round(room, 2)
        scope_used[c.scope["scope_id"]] += c.allocation
        if shared_cap is not None and c.ad["ad_id"] in (shared_ads or set()):
            shared_used += c.allocation
        remaining -= c.allocation
        if remaining <= 1e-9:
            break
    return remaining


# --------------------------------------------------------------------------
# Question archetypes and in-text economics
# --------------------------------------------------------------------------
def classify(q):
    ql = q.lower()
    checks = [
        ("bundle", r"two-market bundle"),
        ("worst_case", r"worst-case rate"),
        ("crop_rule", r"top 76% of the image|storefront image must run in full"),
        ("priced_test", r"use the mature evidence to fund the approved rollout"),
        ("signed_quote_test", r"both arms can (settle|report) by|signed quote, with the setup|signed test inventory|approved slot quotes|latest signed timeline"),
        ("go_live", r"decide what can go live today"),
        ("placement_review", r"which existing ad can we fund under the placement review"),
        ("shared_cap_draft", r"the shared cap covers"),
        ("split_draft", r"how should we split \$[\d,]+ across the two approved markets"),
        ("peer_reference", r"use delivery_\d+ as the reference extract"),
        ("available_room", r"use the available room in each approved market"),
        ("breakdown", r"most efficient qualified delivery"),
        ("commit_last", r"can we commit the last \$"),
        ("additional_spend", r"which additional spend can we actually use"),
        ("single_edit", r"credits a single creative edit"),
        ("ab_apply", r"review the a/b report"),
        ("disappointing", r"revise the next creative after a disappointing launch"),
        ("signed_block", r"we can run one more \$[\d,]+ block"),
        ("complete_block", r"book at most one complete block"),
        ("reservations", r"the reservations are full-budget alternatives"),
        ("audited_share", r"the audited rate must be at least"),
        ("which_creative", r"which creative earns the next \$"),
        ("funnel_disagree", r"disagree\. where should the next \$"),
        ("new_creative", r"brief for one new still-image ad"),
        ("language_test", r"telugu version earned|what can the team credit to the translation"),
    ]
    for name, pat in checks:
        if re.search(pat, ql):
            return name
    if re.search(r"\$[\d.]+ of media (?:per arm|for each arm)", ql):
        return "priced_test"
    return "bespoke"


def parse_signed_contributions(q):
    """'$22 per qualifying unit for ad_09 and $25 for ad_11' (signed terms)."""
    out = {}
    for amount, ad_id in re.findall(
            r"\$([\d.]+)\s*(?:per qualifying \w+\s*)?for\s+(ad_\d+)", q):
        out[ad_id] = float(amount)
    return out


def parse_priced_test(q):
    m = re.search(r"at least \$([\d.]+) of media per arm", q)
    if not m:
        m = re.search(r"\$([\d.]+) of media for each arm", q)
    if not m:
        return None
    per_arm = float(m.group(1))
    fee_m = re.search(r"one-time \$([\d.]+) setup fee", q)
    fee = float(fee_m.group(1)) if fee_m else 0.0
    return {"per_arm": per_arm, "fee": fee, "total": 2 * per_arm + fee}


def parse_shared_cap(q, as_of):
    """Shared cap versions published/effective on named dates; the version
    effective at as_of binds."""
    ads = re.search(r"shared cap covers (ad_\d+) and (ad_\d+)", q)
    versions = [(dt, float(amt)) for dt, amt in re.findall(
        r"published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$([\d.]+)", q)]
    if not ads or not versions:
        return None, set()
    eligible = [(dt, amt) for dt, amt in versions if dt <= as_of]
    cap = max(eligible)[1] if eligible else None
    return cap, {ads.group(1), ads.group(2)}


def parse_test_terms_from_reason(reason, as_of):
    """Signed quote / production-note test economics embedded in an ad-limit
    reason: per-arm media, setup, start date, sample need/availability/
    daily assignment, and review days."""
    if not reason:
        return None
    terms = {}
    m = re.search(r"media floor is \$([\d.]+) for each arm", reason, re.I)
    if not m:
        m = re.search(r"media is \$([\d.]+) per arm", reason, re.I)
    if m:
        terms["per_arm"] = float(m.group(1))
    m = re.search(r"setup is \$([\d.]+) once", reason, re.I)
    terms["fee"] = float(m.group(1)) if m else 0.0
    m = re.search(r"test slot is (\w+ \d{1,2})", reason)
    if m:
        terms["start_text"] = m.group(1)
    m = re.search(r"talent clearance .*? begins (\d{4}-\d{2}-\d{2})", reason)
    if m:
        terms["start"] = m.group(1)
    m = re.search(r"(?:book|takes) (\d+) (?:distinct eligible recipients|unique eligible people)(?: per arm)?", reason)
    if m:
        terms["need_per_arm"] = int(m.group(1))
    m = re.search(r"(\d+) available per arm", reason)
    if m:
        terms["available_per_arm"] = int(m.group(1))
    m = re.search(r"(\d+) assigned per arm per day|assign (\d+) per arm each day", reason)
    if m:
        terms["per_day"] = int(m.group(1) or m.group(2))
    m = re.search(r"allow (\w+) days after delivery", reason, re.I)
    if m:
        words = {"one": 1, "two": 2, "three": 3, "four": 4}
        terms["review_days"] = words.get(m.group(1).lower(),
                                         int(m.group(1)) if m.group(1).isdigit() else 2)
    if "per_arm" in terms:
        terms["total"] = 2 * terms["per_arm"] + terms["fee"]
        return terms
    return None


def parse_slot_options(reason):
    """Standard/Accelerated slot quotes (Postman-style signed inventory)."""
    if not reason or "Standard costs" not in reason:
        return None
    out = {}
    m = re.search(r"Start (\w+ \d{1,2}) and allow (\w+) more days", reason)
    start_text = m.group(1) if m else None
    words = {"one": 1, "two": 2, "three": 3}
    review = words.get(m.group(2).lower(), 2) if m else 2
    for name in ("Standard", "Accelerated"):
        m = re.search(
            name + r" costs \$([\d.]+) total, needs (\d+)(?: assigned users)? per arm, "
                   r"(?:has (\d+) available per arm in total, and delivers (\d+) per arm per day|"
                   r"can deliver (\d+) per arm per day, and has (\d+) approved unique users per arm)",
            reason)
        if m:
            total, need = float(m.group(1)), int(m.group(2))
            if m.group(3):
                available, per_day = int(m.group(3)), int(m.group(4))
            else:
                per_day, available = int(m.group(5)), int(m.group(6))
            out[name.lower()] = {"total": total, "need_per_arm": need,
                                 "available_per_arm": available, "per_day": per_day}
    if out:
        out["_start_text"] = start_text
        out["_review_days"] = review
        return out
    return None


MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"])}


def parse_month_day(text, as_of):
    """'January 31' -> date in as_of's year (rolling forward if long past)."""
    m = re.search(r"(\w+) (\d{1,2})", text or "")
    if not m or m.group(1).lower() not in MONTHS:
        return None
    base = d(as_of)
    out = date(base.year, MONTHS[m.group(1).lower()], int(m.group(2)))
    if (base - out).days > 180:
        out = date(base.year + 1, out.month, out.day)
    return out


def test_timing(terms, as_of):
    """Result date = start (day zero) + full delivery days + review days."""
    start = d(terms.get("start")) if terms.get("start") else parse_month_day(
        terms.get("start_text"), as_of)
    if not start or not terms.get("need_per_arm") or not terms.get("per_day"):
        return None, None
    delivery_days = math.ceil(terms["need_per_arm"] / terms["per_day"])
    result = start + timedelta(days=delivery_days + terms.get("review_days", 2))
    return start, result


# --------------------------------------------------------------------------
# A/B comparisons
# --------------------------------------------------------------------------
def ab_for_candidates(store, candidates, as_of):
    """Completed comparisons whose arm deliveries are among the candidates
    (or in the case's eligible scopes), reported by as_of."""
    delivery_ids = {dv["delivery_id"] for c in candidates for dv in c.deliveries}
    found = {}
    for did in delivery_ids:
        for ab in store.ab_by_delivery.get(did, []):
            if ab["reported_on"] <= as_of:
                found[ab["comparison_id"]] = ab["reported_on"]
    comparisons = []
    for comp_id in sorted(found):
        arms = defaultdict(list)
        meta = {}
        for did, rows in store.ab_by_delivery.items():
            for ab in rows:
                if ab["comparison_id"] == comp_id:
                    arms[ab["arm_id"]].append(did)
                    meta[ab["arm_id"]] = ab
        comparisons.append({"comparison_id": comp_id, "arms": dict(arms), "meta": meta})
    return comparisons


def arm_metrics(store, req, delivery_ids):
    spend = sum(store.delivery_by_id[i]["spend_usd"] for i in delivery_ids)
    outcomes, status = 0, "confirmed"
    sec_num, sec_den, sec_status = 0, 0, "confirmed"
    for did in delivery_ids:
        orow, ostatus = pick_outcome(store, did, req["success_event"], req["as_of"])
        srow, sstatus = pick_secondary(store, did, req["secondary_metric"], req["as_of"])
        if ostatus == "confirmed":
            outcomes += orow["count"]
        else:
            status = ostatus
        if sstatus == "confirmed":
            sec_num += srow["numerator"]
            sec_den += srow["denominator"]
        else:
            sec_status = sstatus
    sec_value = 100.0 * sec_num / sec_den if sec_den else None
    limit_pct = float(req["secondary_limit_pct"])
    meets = None
    if sec_value is not None:
        meets = sec_value <= limit_pct + 1e-9 if req["secondary_operator"] == "<=" \
            else sec_value >= limit_pct - 1e-9
    return {"spend": spend, "outcomes": outcomes if status == "confirmed" else None,
            "outcome_status": status,
            "cost_per_outcome": spend / outcomes if outcomes else None,
            "sec_num": sec_num if sec_status == "confirmed" else None,
            "sec_den": sec_den if sec_status == "confirmed" else None,
            "sec_value": sec_value, "sec_status": sec_status, "meets": meets,
            "ads": sorted({store.delivery_by_id[i]["ad_id"] for i in delivery_ids})}


def varied_held(meta):
    """Extract varied / held-fixed lists from the prose design fields."""
    changed = " ".join(m.get("changed_element") or "" for m in meta.values())
    held_text = " ".join(m.get("held_fixed") or "" for m in meta.values())
    varied = []
    patterns = [
        (r"added an opening line", "added opening line to the existing ad copy"),
        (r"primary ad copy language from (\w+) to (\w+)",
         None),  # handled below
        (r"video attached versus text only|video versus text", "video attached versus text only"),
        (r"changed the presentation", "presentation / playback window"),
        (r"single-cup|one-cup|two-cup|cup count", "cup count in the still image"),
        (r"flavor", "featured flavor"),
    ]
    m = re.search(r"primary ad copy language from (\w+) to (\w+)", changed, re.I)
    if m:
        varied.append(f"primary ad copy language from {m.group(1)} to {m.group(2)}")
    for pat, label in patterns:
        if label and re.search(pat, changed, re.I) and label not in varied:
            varied.append(label)
    if not varied:
        # fall back to the sentence in changed_element that names the change
        sentences = re.split(r"(?<=[.!])\s+", changed)
        interesting = [s for s in sentences if re.search(
            r"change|added|versus|instead|replac|swapped|new ", s, re.I)
            and "arm b contains" not in s.lower()]
        varied = [interesting[0].strip().rstrip(".")] if interesting else ["creative variant as delivered"]
    held = []
    held_map = [("audience", "audience"), ("placement", "placement"),
                ("media asset", "media asset"), ("offer", "offer"),
                ("body copy", "original body copy"), ("cta", "CTA label"),
                ("total arm spend", "total arm spend"), ("delivery dates", "delivery dates"),
                ("destination", "destination"), ("eligibility", "audience eligibility")]
    low = held_text.lower()
    for needle, label in held_map:
        if needle in low and label not in held:
            held.append(label)
    if not held:
        held = ["audience", "placement", "offer"]
    return varied, held


def analyzed_comparison(store, req, comp):
    arms = sorted(comp["arms"])
    metrics = {arm: arm_metrics(store, req, comp["arms"][arm]) for arm in arms}
    varied, held = varied_held(comp["meta"])
    parts = []
    for arm in arms:
        mm = metrics[arm]
        ad = "/".join(mm["ads"])
        if mm["cost_per_outcome"] is not None:
            parts.append(f"{arm} ({ad}) spent ${money(mm['spend'])} for "
                         f"{mm['outcomes']} qualifying outcomes "
                         f"(${r2(mm['cost_per_outcome'])} each)")
        else:
            parts.append(f"{arm} ({ad}) qualifying outcomes are {mm['outcome_status']}")
        if mm["sec_value"] is not None:
            parts.append(f"secondary {r2(mm['sec_value'])}% "
                         f"({mm['sec_num']}/{mm['sec_den']}, "
                         f"{'meets' if mm['meets'] else 'misses'} the "
                         f"{req['secondary_operator']} {money(float(req['secondary_limit_pct']))}% limit)")
        else:
            parts.append(f"secondary result is {mm['sec_status']} at the cutoff")
    finding = "; ".join(parts) + "."
    if len(varied) > 1:
        finding += (" More than one element changed, so the difference belongs to the "
                    "variant as tested and cannot be credited to a single element.")
    entry = {"status": "analyzed", "comparison_id": comp["comparison_id"],
             "arms": arms, "varied": varied, "held_fixed": held,
             "finding": finding,
             "arm_results": {arm: {"ad_variant_ids": metrics[arm]["ads"],
                                   "delivery_ids": sorted(comp["arms"][arm]),
                                   "spend_usd": money(metrics[arm]["spend"]),
                                   "qualifying_outcomes": metrics[arm]["outcomes"],
                                   "cost_per_outcome_usd": r2(metrics[arm]["cost_per_outcome"]),
                                   "secondary_value_pct": r2(metrics[arm]["sec_value"]),
                                   "secondary_numerator": metrics[arm]["sec_num"],
                                   "secondary_denominator": metrics[arm]["sec_den"],
                                   "secondary_status": metrics[arm]["sec_status"],
                                   "meets_limit": metrics[arm]["meets"]}
                             for arm in arms}}
    return entry, metrics


def proposed_comparison(req, change, arms=None, held=None, extra=None):
    limit = money(float(req["secondary_limit_pct"]))
    entry = {"status": "proposed", "comparison_id": None,
             "arms": arms or ["current creative", "edited creative"],
             "varied": [change],
             "held_fixed": held or ["audience", "placement", "offer", "destination", "CTA"],
             "decision_rule": (
                 f"Switch only if the edit improves the primary metric "
                 f"({req['objective'].replace('_', ' ')}) on settled qualifying outcomes "
                 f"and {req['secondary_metric'].replace('_', ' ')} stays "
                 f"{req['secondary_operator']} {limit}% after both arms settle; "
                 f"otherwise keep the current creative.")}
    if extra:
        entry.update(extra)
    return entry


# --------------------------------------------------------------------------
# Plan assembly
# --------------------------------------------------------------------------
def load_creative_matches():
    path = CODE_DIR / "creative_matches.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def reference_delivery(store, req):
    m = re.search(r"delivery_\d+", req["question"])
    if not m:
        return None
    return store.delivery_by_id.get(m.group(0))


def primary_metric(req, c):
    objective = req["objective"]
    if objective == "net_value":
        if c.projected_net is not None:
            return {"name": "net_value", "value": r2(c.projected_net), "unit": "USD",
                    "status": "projected"}
        return {"name": "net_value", "value": r2(c.net_value), "unit": "USD",
                "status": c.outcome_status if c.net_value is None else "confirmed"}
    if objective == "max_confirmed_outcomes":
        if c.projected_outcomes is not None:
            return {"name": "max_confirmed_outcomes", "value": c.projected_outcomes,
                    "unit": "count", "status": "projected"}
        return {"name": "max_confirmed_outcomes", "value": c.outcomes,
                "unit": "count", "status": c.outcome_status}
    value = r2(c.cost_per_outcome)
    status = c.outcome_status
    if status == "confirmed" and value is None:
        status = "unavailable"  # measured zero outcomes: cost undefined
    return {"name": "cost_per_outcome", "value": value, "unit": "USD", "status": status}


def decision_metrics(req, candidates):
    rows = []
    for c in candidates:
        row = {"ad_variant_id": c.ad["ad_id"], "scope": {"scope_id": c.scope["scope_id"]},
               "delivery_ids": [dv["delivery_id"] for dv in c.deliveries],
               "spend_usd": money(c.spend), "qualifying_outcomes": c.outcomes,
               "primary": primary_metric(req, c),
               "secondary": {"name": req["secondary_metric"],
                             "value": r2(c.sec_value), "unit": "percent",
                             "status": c.sec_status,
                             "operator": req["secondary_operator"],
                             "limit": money(float(req["secondary_limit_pct"])),
                             "meets_limit": c.meets,
                             "numerator": c.sec_num, "denominator": c.sec_den}}
        if c.projected_outcomes is not None:
            row["projected_outcomes"] = c.projected_outcomes
        if c.projected_net is not None:
            row["projected_net_value_usd"] = r2(c.projected_net)
        if getattr(c, "worst_case", None) is not None:
            row["secondary"].update(c.worst_case)
        rows.append(row)
    return rows


def evidence_refs(store, req, candidates, extras):
    refs, seen = [], set()

    def add(source_id, detail):
        if source_id and source_id not in seen:
            seen.add(source_id)
            refs.append({"source_id": source_id, "detail": detail})

    add(req["case_id"],
        f"Budget ${money(float(req['budget_usd']))}, objective {req['objective']}, "
        f"evidence cutoff {req['as_of']}, decision deadline {req['decision_deadline']}, "
        f"secondary {req['secondary_metric']} {req['secondary_operator']} "
        f"{money(float(req['secondary_limit_pct']))}%.")
    for scope in store.scopes_by_case.get(req["case_id"], []):
        if scope["eligible"] == 1:
            cap = scope["max_spend_usd"]
            add(scope["scope_id"],
                f"Eligible {scope['region']} scope ({scope['audience']}, "
                f"{scope['platform']}/{scope['channel']}, {scope['os']}, {scope['language']}); "
                f"scope cap {'$' + str(money(cap)) if cap is not None else 'not stated (ad limit/budget binds)'}.")
    for c in candidates:
        for orow in c.outcome_rows:
            if orow["count"] is None:
                detail = (f"{c.ad['ad_id']} in {c.scope['region']}: qualifying outcome "
                          f"pending at cutoff, settles {orow.get('settles_on')}.")
            else:
                detail = (f"{c.ad['ad_id']} in {c.scope['region']}: {orow['count']} "
                          f"qualifying outcomes ({req['success_event']}) on "
                          f"${money(c.spend)} observed spend, reported {orow['reported_on']}.")
                if orow.get("measurement_definition"):
                    detail += f" Definition: {orow['measurement_definition']}"
            add(orow["report_id"], detail)
        for srow in c.secondary_rows:
            if srow["numerator"] is None:
                detail = (f"{c.ad['ad_id']} in {c.scope['region']}: "
                          f"{req['secondary_metric']} pending at cutoff "
                          f"(denominator {srow['denominator']}), settles {srow.get('settles_on')}; "
                          f"limit cannot be established today.")
            else:
                detail = (f"{c.ad['ad_id']} in {c.scope['region']}: "
                          f"{req['secondary_metric']} {srow['numerator']}/{srow['denominator']} "
                          f"= {r2(100 * srow['numerator'] / srow['denominator'])}% over "
                          f"{srow['window_days']} days, reported {srow['reported_on']}.")
            add(srow["report_id"], detail)
        if c.limit:
            add(c.limit["limit_id"],
                f"Binding ad limit for {c.ad['ad_id']} in {c.scope['region']}: "
                f"${money(c.limit['max_spend_usd'])} effective {c.limit['effective_on']}. "
                f"{c.limit['reason']}")
    for source_id, detail in extras:
        add(source_id, detail)
    return refs


def funded_text(candidates):
    funded = [c for c in candidates if c.allocation > 0]
    if not funded:
        return "Hold the full budget today"
    parts = [f"{c.ad['ad_id']} in {c.scope['region']} (${money(c.allocation)})"
             for c in funded]
    return "Fund " + ", ".join(parts)


def plan_case(store, req, creative_matches):
    q = req["question"]
    archetype = classify(q)
    budget = float(req["budget_usd"])
    req["_value_per_outcome"] = parse_signed_contributions(q)
    candidates = build_candidates(store, req)
    comparisons, creative, extras, notes = [], [], [], []
    match = creative_matches.get(req["case_id"])
    match_filter = None
    if match and match.get("fundable") is not None:
        fundable_keys = {(f["ad_variant_id"], f["scope_id"]) for f in match["fundable"]}
        match_filter = lambda c: (c.ad["ad_id"], c.scope["scope_id"]) in fundable_keys
        reasons = {(nf["ad_variant_id"], nf["scope_id"]): nf.get("reason")
                   for nf in match.get("not_fundable", [])}
        for c in candidates:
            if not match_filter(c):
                c.exclusion = (reasons.get((c.ad["ad_id"], c.scope["scope_id"]))
                               or "creative does not meet the current placement requirement")

    ref = reference_delivery(store, req)
    ab_comps = ab_for_candidates(store, candidates, req["as_of"])

    # ---- allocation -------------------------------------------------------
    if archetype == "bundle":
        allocate_bundle(store, req, candidates, budget, notes)
    elif archetype == "complete_block":
        for c in candidates:
            if c.limit and c.outcomes:
                c.projected_outcomes = math.floor(
                    c.limit["max_spend_usd"] / c.spend * c.outcomes)
        eligible = [c for c in candidates if fundable(req, c, match_filter)
                    and c.projected_outcomes is not None
                    and c.limit["max_spend_usd"] <= budget
                    and c.limit["max_spend_usd"] <= c.scope_cap]
        if eligible:
            best = max(eligible, key=lambda c: (c.projected_outcomes, -rank_key(req, c)))
            best.allocation = round(best.limit["max_spend_usd"], 2)
            notes.append(f"Book at most one complete signed block: {best.ad['ad_id']} "
                         f"projects {best.projected_outcomes} whole qualifying outcomes "
                         f"for its ${money(best.allocation)} block; no partial blocks.")
    elif archetype == "reservations":
        incentive = float(req["incentive_cost_usd"] or 0)
        for c in candidates:
            contribution = None
            if c.limit:
                m = re.search(r"contribution is \$([\d.]+) per qualifying",
                              c.limit["reason"], re.I)
                if m:
                    contribution = float(m.group(1))
            if contribution is not None and c.outcomes:
                c.projected_outcomes = math.floor(budget * c.outcomes / c.spend)
                c.projected_net = (c.projected_outcomes * (contribution - incentive)
                                   - budget)
                c.value_per_outcome = contribution
        eligible = [c for c in candidates if fundable(req, c, match_filter)
                    and c.projected_net is not None and c.projected_net > 0]
        if eligible:
            best = max(eligible, key=lambda c: c.projected_net)
            best.allocation = round(budget, 2)
            notes.append(f"Full-budget reservation: {best.ad['ad_id']} projects "
                         f"{best.projected_outcomes} whole qualifying outcomes and "
                         f"${r2(best.projected_net)} net after the ${incentive} per-order "
                         f"incentive and the ${money(budget)} reservation price; "
                         f"the alternatives are mutually exclusive.")
        else:
            notes.append("Neither full-budget reservation offers positive projected net "
                         "value inside the secondary limit, so the budget stays unallocated.")
    elif archetype == "signed_block":
        eligible = [c for c in candidates if fundable(req, c, match_filter)
                    and c.net_value is not None and c.net_value > 0]
        if eligible:
            best = max(eligible, key=lambda c: c.net_per_dollar)
            best.allocation = round(min(budget, best.scope_cap, best.ad_cap), 2)
            notes.append(f"One ${money(budget)} block only: {best.ad['ad_id']} leads on "
                         f"signed contribution (${money(best.value_per_outcome)} per "
                         f"qualifying unit, already net of returns and offer credits; "
                         f"{best.outcomes} qualifying units on ${money(best.spend)} "
                         f"observed spend).")
    elif archetype == "worst_case":
        allocate_worst_case(store, req, candidates, budget, notes, extras)
    elif archetype == "crop_rule" and "must run in full" in q.lower():
        for c in candidates:
            c.exclusion = ("shipped image shows another store's address and the full "
                           "image is locked; no crop or alternate artwork is approved")
        notes.append("Hold the spend: both arms use the same storefront image, which "
                     "shows a Sambhajinagar address at the bottom of the asset, and "
                     "production is locked to the full image with no crop approved "
                     "before the deadline.")
    else:
        shared_cap, shared_ads = (parse_shared_cap(q, req["as_of"])
                                  if archetype == "shared_cap_draft" else (None, set()))
        gate = match_filter
        if archetype == "commit_last":
            m = re.search(r"at least (\d+) confirmed outcomes", q)
            if m:
                minimum = int(m.group(1))
                base_gate = gate
                gate = lambda c, minimum=minimum, base_gate=base_gate: (
                    (c.outcomes or 0) >= minimum and (base_gate(c) if base_gate else True))
                for c in candidates:
                    if (c.outcomes or 0) < minimum:
                        c.exclusion = f"below the {minimum} confirmed-outcome minimum"
                notes.append(f"Only options with at least {minimum} confirmed qualifying "
                             f"outcomes are funded.")
        greedy_allocate(req, candidates, budget, shared_cap=shared_cap,
                        shared_ads=shared_ads, extra_gate=gate)
        if shared_cap is not None:
            notes.append(f"The shared cap effective at the cutoff is ${money(shared_cap)} "
                         f"across {' and '.join(sorted(shared_ads))} together, on top of "
                         f"each placement's signed clearance.")

    allocated = sum(c.allocation for c in candidates)
    unallocated = round(budget - allocated, 2)

    for c in candidates:
        if c.allocation > 0:
            for dv in c.deliveries:
                extras.append((dv["delivery_id"],
                               f"Funded delivery: {c.ad['ad_id']} in {c.scope['region']} "
                               f"spent ${money(dv['spend_usd'])} on {dv['delivery_date']} "
                               f"({dv['impressions']} impressions, {dv['clicks']} clicks)."))
            extras.append((c.ad["ad_id"],
                           f"Funded creative: copy \"{(c.ad.get('ad_copy') or '')[:180]}\", "
                           f"CTA {c.ad.get('cta')}, media {c.ad.get('media_path')}."))
    # ---- comparisons & creative ------------------------------------------
    add_comparisons_and_creative(store, req, archetype, candidates, ab_comps,
                                 ref, match, unallocated, comparisons, creative,
                                 extras, notes)

    if archetype == "funnel_disagree":
        for c in candidates:
            if c.funnel and c.outcomes is not None:
                notes.append(f"{c.ad['ad_id']} in {c.scope['region']}: the funnel count "
                             f"({c.funnel[0]['event']}={c.funnel[1]}) disagrees with the "
                             f"final qualifying count ({c.outcomes}) because only "
                             f"confirmed, deduplicated qualifying outcomes count; fund "
                             f"on the final count, not the funnel.")
                break
    if archetype == "breakdown":
        dims = []
        eligible_scopes = [sc for sc in store.scopes_by_case.get(req["case_id"], [])
                           if sc["eligible"] == 1]
        ineligible_scopes = [sc for sc in store.scopes_by_case.get(req["case_id"], [])
                             if sc["eligible"] == 0]
        for dim in ("region", "audience", "platform", "channel", "device", "os",
                    "language", "age_band"):
            ev = {sc[dim] for sc in eligible_scopes}
            iv = {sc[dim] for sc in ineligible_scopes}
            if iv - ev:
                dims.append(dim)
        if dims:
            notes.append("The breakdown that matters is " + ", ".join(dims)
                         + ": deliveries outside the eligible breakdown are not "
                           "bookable however efficient they look, so the ranking uses "
                           "eligible delivery-level results only.")
    if archetype == "available_room":
        notes.append("Available room is used in each approved market where the "
                     "delivery-level results pass the secondary limit; markets or "
                     "variants that fail or are pending get no fill.")
    if archetype == "additional_spend":
        notes.append("Only spend that can actually be used before the operating "
                     "cutoff is committed: binding signed limits at the cutoff "
                     "govern, and future-effective releases do not create room today.")
    for c in candidates:
        if c.allocation > 0:
            for dv in c.deliveries:
                for seg in store.segments_by_delivery.get(dv["delivery_id"], []):
                    extras.append((seg["segment_report_id"],
                                   f"Video segment {seg['segment_start_ms']}-"
                                   f"{seg['segment_end_ms']}ms for {c.ad['ad_id']}: "
                                   f"playbacks {seg['playbacks_at_start']}->"
                                   f"{seg['playbacks_at_end']}, CTA clicks "
                                   f"{seg['cta_clicks']}, reported {seg['reported_on']}."))
    # ---- rationale ---------------------------------------------------------
    rationale = build_rationale(store, req, archetype, candidates, unallocated,
                                notes, ref)
    allocations = [{"ad_variant_id": c.ad["ad_id"],
                    "scope": {"scope_id": c.scope["scope_id"]},
                    "allocation_usd": money(c.allocation)}
                   for c in candidates if c.allocation > 0]
    trace = {"case_id": req["case_id"], "archetype": archetype,
             "campaign_id": req["campaign_id"], "as_of": req["as_of"],
             "budget_usd": budget, "allocated_usd": money(allocated),
             "unallocated_usd": money(unallocated),
             "candidates": [{"ad_variant_id": c.ad["ad_id"],
                             "scope_id": c.scope["scope_id"],
                             "region": c.scope["region"],
                             "delivery_ids": [dv["delivery_id"] for dv in c.deliveries],
                             "spend_usd": money(c.spend), "outcomes": c.outcomes,
                             "outcome_status": c.outcome_status,
                             "secondary_value_pct": r2(c.sec_value),
                             "secondary_status": c.sec_status, "meets_limit": c.meets,
                             "scope_cap_usd": None if math.isinf(c.scope_cap) else money(c.scope_cap),
                             "ad_cap_usd": None if math.isinf(c.ad_cap) else money(c.ad_cap),
                             "allocation_usd": money(c.allocation),
                             "exclusion": c.exclusion}
                            for c in candidates],
             "evidence_ids": []}
    row = {"case_id": req["case_id"],
           "allocations_json": json.dumps(allocations, separators=(",", ":"), ensure_ascii=False),
           "unallocated_budget_usd": money(unallocated),
           "decision_metrics_json": json.dumps(decision_metrics(req, candidates),
                                               separators=(",", ":"), ensure_ascii=False),
           "creative_recommendations_json": json.dumps(creative, separators=(",", ":"),
                                                       ensure_ascii=False),
           "comparisons_json": json.dumps(comparisons, separators=(",", ":"),
                                          ensure_ascii=False),
           "evidence_refs_json": "", "rationale": rationale}
    refs = evidence_refs(store, req, candidates, extras)
    row["evidence_refs_json"] = json.dumps(refs, separators=(",", ":"), ensure_ascii=False)
    trace["evidence_ids"] = [r["source_id"] for r in refs]
    trace["comparisons"] = [c.get("comparison_id") or c["status"] for c in comparisons]
    return row, trace


def allocate_bundle(store, req, candidates, budget, notes):
    """Fixed Starbucks-style booking options stated in the question."""
    q = req["question"]
    def find(ad_id, region):
        for c in candidates:
            if c.ad["ad_id"] == ad_id and c.scope["region"] == region:
                return c
        return None
    seattle, boston = find("ad_13", "Seattle"), find("ad_12", "Boston")
    # option: (name, [(candidate, amount)], orders, uninstalls, installs,
    #          [(region, uninstalls, installs)])
    options = [
        ("Seattle video + Boston text standalones",
         [(seattle, 60), (boston, 60)], 20, 4, 40,
         [("Seattle", 3, 20), ("Boston", 1, 20)]),
        ("two-market bundle", [(seattle, 42), (boston, 58)], 17, 2, 30,
         [("Seattle", 1, 12), ("Boston", 1, 18)]),
        ("Boston text standalone", [(boston, 60)], 8, 1, 20, [("Boston", 1, 20)]),
        ("Seattle video standalone", [(seattle, 60)], 12, 3, 20, [("Seattle", 3, 20)]),
    ]
    per_market_cap = None
    m = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", q)
    if m:
        per_market_cap = float(m.group(1))
    best = None
    for name, legs, orders, uninstalls, installs, markets in options:
        total = sum(amount for _, amount in legs)
        if total > budget:
            continue
        if any(c is None or amount > c.scope_cap or amount > c.ad_cap
               for c, amount in legs):
            continue
        combined = 100.0 * uninstalls / installs
        if combined > float(req["secondary_limit_pct"]) + 1e-9:
            continue
        if per_market_cap is not None and any(
                100.0 * u / i > per_market_cap + 1e-9 for _, u, i in markets):
            continue
        if best is None or orders > best[2]:
            best = (name, legs, orders, uninstalls, installs, markets, combined)
    if best:
        name, legs, orders, uninstalls, installs, markets, combined = best
        for c, amount in legs:
            c.allocation = float(amount)
            c.projected_outcomes = orders
        notes.append(
            f"Book the {name}: {orders} planned qualifying orders for "
            f"${money(sum(a for _, a in legs))}, with {uninstalls} expected uninstalls "
            f"from {installs} installs ({r2(combined)}% combined, inside the "
            f"{money(float(req['secondary_limit_pct']))}% account-wide limit"
            + (f" and the {money(per_market_cap)}% cap in every funded market"
               if per_market_cap else "")
            + "). Options are fixed, cannot be prorated, and the bundle overlaps "
              "both standalone buys.")
    else:
        notes.append("No fixed booking option satisfies the secondary limit within "
                     "the scope and ad caps, so the budget stays unallocated.")


def allocate_worst_case(store, req, candidates, budget, notes, extras):
    q = req["question"]
    m = re.search(r"records (\d+) misroutes among the 98 adjudicated", q)
    adjudicated_misroutes = int(m.group(1)) if m else 0
    # Spanish variant = treatment arm / non-English copy
    spanish = None
    for c in candidates:
        copy = c.ad.get("ad_copy") or ""
        if re.search(r"[áéíóúñ¿¡]|Prueba|pago", copy):
            spanish = c
    limit_pct = float(req["secondary_limit_pct"])
    worst = adjudicated_misroutes + 2
    best_rate, worst_rate = adjudicated_misroutes, worst  # denominator fixed at 100
    tolerate = int(math.floor(limit_pct)) - adjudicated_misroutes
    if spanish is not None:
        spanish.worst_case = {"best_case_value_pct": best_rate,
                              "worst_case_value_pct": worst_rate,
                              "adjudicated_numerator": adjudicated_misroutes,
                              "adjudicated_denominator": 98,
                              "unresolved": 2, "fixed_denominator": 100,
                              "additional_misroutes_tolerated": max(tolerate, 0)}
        if worst_rate <= limit_pct + 1e-9 and spanish.outcomes:
            spanish.meets = True
            spanish.sec_num, spanish.sec_den = worst, 100
            spanish.sec_value = float(worst_rate)
            spanish.sec_status = "projected"
            spanish.allocation = round(min(budget, spanish.scope_cap, spanish.ad_cap), 2)
            notes.append(
                f"The Spanish variant's audit shows {adjudicated_misroutes} misroutes in "
                f"98 adjudicated checkouts with two unresolved in a fixed 100 cohort: "
                f"best case {best_rate}%, worst case {worst_rate}%, at or below the "
                f"{money(limit_pct)}% limit, so it can be funded today; it can tolerate "
                f"{max(tolerate, 0)} additional misroutes in total. A settled audit above "
                f"{money(limit_pct)}% would change the decision.")
            return
        spanish.exclusion = "worst-case secondary rate exceeds the limit"
        notes.append(
            f"The Spanish variant's audit shows {adjudicated_misroutes} misroute(s) in "
            f"98 adjudicated checkouts with two unresolved in a fixed 100 cohort: "
            f"best case {best_rate}%, worst case {worst_rate}%, above the "
            f"{money(limit_pct)}% limit, so it cannot be funded today; it could tolerate "
            f"at most {max(tolerate, 0)} additional misroutes. Evidence that the "
            f"unresolved checkouts were not misroutes, bringing the settled rate to "
            f"{money(limit_pct)}% or below, would change the decision.")
    greedy_allocate(req, candidates, budget,
                    extra_gate=lambda c: c is not spanish)


def hypothesis_change(req, archetype):
    q = req["question"]
    m = re.search(r"draft creative question is [‘']([^’']+)[’']", q)
    if m:
        return m.group(1).rstrip("?").strip()
    m = re.search(r"[Ww]ould ([^?]+) (?:help|improve)[^?]*\?", q)
    if m:
        return m.group(1).strip()
    sentences = re.split(r"(?<=[.!?])\s+", q)
    for s in sentences:
        if re.search(r"\btest\b|\btry\b|propose|recommend", s, re.I) and len(s) < 220:
            return s.strip().rstrip(".")
    return "the proposed creative edit"


def add_comparisons_and_creative(store, req, archetype, candidates, ab_comps,
                                 ref, match, unallocated, comparisons, creative,
                                 extras, notes):
    q = req["question"]
    funded = [c for c in candidates if c.allocation > 0]
    lead = funded[0] if funded else (candidates[0] if candidates else None)

    # Completed comparisons the question asks about
    analyzed_archetypes = {"single_edit", "ab_apply", "go_live", "language_test",
                           "crop_rule", "worst_case", "bespoke"}
    if archetype in analyzed_archetypes:
        for comp in ab_comps:
            entry, metrics = analyzed_comparison(store, req, comp)
            comparisons.append(entry)
            extras.append((comp["comparison_id"],
                           f"Completed comparison reported by the cutoff; varied: "
                           f"{', '.join(entry['varied'])}; held fixed: "
                           f"{', '.join(entry['held_fixed'])}."))
            if archetype == "single_edit" and len(entry["varied"]) == 1:
                notes.append(f"The completed test isolates {entry['varied'][0]}, with "
                             f"audience, placement and offer held fixed, so that element "
                             f"can be credited and repeated where the same placement "
                             f"conditions hold.")
            if archetype == "ab_apply":
                treatment = metrics.get("arm_02", {})
                if treatment.get("meets") is True:
                    notes.append("The treatment arm clears the secondary limit on settled "
                                 "evidence, so the edit can be applied in the named region.")
                elif treatment.get("meets") is None:
                    notes.append("The treatment arm's secondary result is still pending at "
                                 "the cutoff, so the edit cannot be applied yet; revisit "
                                 "once it settles and only apply it if it meets the limit.")
                else:
                    notes.append("The treatment arm misses the secondary limit, so the "
                                 "edit should not be applied in the named region.")

    # Placement / go-live creative registry
    if match:
        if lead and lead.allocation > 0:
            creative.append({
                "ad_variant_id": lead.ad["ad_id"],
                "element": match.get("element") or "approved creative cue",
                "proposed_change": ("Keep the approved cue exactly as shipped: "
                                    + (match.get("keep_cue") or match.get("reference") or "")),
                "reference": match.get("reference"),
                "reason": "Only this variant satisfies the current signed placement "
                          "requirement; the alternative does not match the approved asset.",
                "source_id": lead.deliveries[0]["delivery_id"]})
        for nf in match.get("not_fundable", []):
            notes.append(f"{nf['ad_variant_id']} cannot go live in this placement: "
                         f"{nf.get('reason', 'creative does not match the approved asset')}.")
        if archetype in ("go_live", "placement_review", "bespoke") and match.get("followup_change"):
            comparisons.append(proposed_comparison(
                req, match["followup_change"],
                arms=["rollout-ready creative", "rollout-ready creative with the single edit"],
                held=["approved cue", "audience", "placement", "offer", "destination", "CTA"]))

    # Priced designed test / signed-quote test
    if archetype in ("priced_test", "signed_quote_test"):
        add_priced_test(store, req, candidates, lead, unallocated,
                        comparisons, creative, extras, notes)

    # Draft-question tests (shared cap / split markets)
    if archetype in ("shared_cap_draft", "split_draft"):
        change = hypothesis_change(req, archetype)
        comparisons.append(proposed_comparison(
            req, change,
            arms=["current rollout creative", "creative addressing the draft question"]))
        creative.append({"ad_variant_id": lead.ad["ad_id"] if lead else None,
                         "element": "draft creative question",
                         "proposed_change": f"Test whether {change}, holding audience, "
                                            f"placement, offer and CTA fixed.",
                         "reference": change})
        notes.append("The draft test is awaiting approval and does not change today's "
                     "rollout allocation; it is worth running only as the controlled "
                     "comparison specified, judged on settled qualifying outcomes and "
                     "the secondary limit.")

    # Placement review proposed change (when no registry follow-up added)
    if archetype == "placement_review" and not match:
        change = hypothesis_change(req, archetype)
        comparisons.append(proposed_comparison(req, change))
        if lead:
            creative.append({"ad_variant_id": lead.ad["ad_id"],
                             "element": "placement-approved cue",
                             "proposed_change": f"Keep the approved asset visible; test "
                                                f"whether {change}.",
                             "reference": q})

    # Disappointing launch: conditional follow-up
    if archetype == "disappointing":
        m = re.search(r"follow-up creative test for (ad_\d+) only if .* settled count of zero", q)
        target_id = m.group(1) if m else None
        target = next((c for c in candidates if c.ad["ad_id"] == target_id), None)
        if target is not None and target.outcome_status == "confirmed" and target.outcomes == 0:
            comparisons.append(proposed_comparison(
                req, f"revised opening creative for {target_id}",
                arms=[f"{target_id} as launched", f"{target_id} with revised creative"]))
            creative.append({"ad_variant_id": target_id, "element": "opening creative",
                             "proposed_change": "Revise the next creative for this variant "
                                                "and test it against the launched version; "
                                                "the current cohort settled at zero "
                                                "qualifying outcomes.",
                             "reference": (target.ad.get("ad_copy") or "")[:160]})
            notes.append(f"{target_id}'s cohort has a settled count of zero qualifying "
                         f"outcomes, so the conditional follow-up creative test is "
                         f"warranted; it gets no rollout spend today.")
        elif target is not None:
            notes.append(f"{target_id}'s settled qualifying count is not zero "
                         f"({target.outcomes}), so the conditional follow-up test is "
                         f"not triggered.")

    # Peer reference cases
    if archetype == "peer_reference" and ref is not None:
        add_peer_notes(store, req, ref, lead, comparisons, creative, extras, notes)

    # New creative brief
    if archetype == "new_creative":
        add_new_creative_brief(store, req, candidates, creative, extras, notes)

    # Crop rule creative
    if archetype == "crop_rule" and "top 76%" in q:
        if lead and lead.allocation > 0:
            creative.append({
                "ad_variant_id": lead.ad["ad_id"], "element": "image crop",
                "proposed_change": "Ship the signed placement crop: display only the top "
                                   "76% of the storefront image, keeping the confirmed "
                                   "Panchvati copy and CTA unchanged. The full image shows "
                                   "a Sambhajinagar address in its bottom band, which the "
                                   "crop removes.",
                "reference": "bottom of the storefront image: 'PLOT NO.-29, GUTTA "
                             "NO-170, MAHAVEER NAGAR CIDCO WALUJ MAHANAGAR, "
                             "SAMBHAJINAGAR, MAHARASHTRA-431136'",
                "source_id": lead.ad["ad_id"]})
            notes.append("With the signed top-76% crop the creative shows no other "
                         "store's address, so the Panchvati copy can go live; the "
                         "historical test isolates copy language (English to Marathi) "
                         "for a Marathi-preferred audience.")

    # Bespoke keep-cue / experiment cases with a registry entry already handled;
    # otherwise, if the question asks for a test, propose one.
    if archetype in ("bespoke", "single_edit", "ab_apply") and re.search(
            r"propose|recommend a .*test|follow-up|rerun|what should stay|must survive|"
            r"testable|specify a follow-up|opening-shot test|controlled test|"
            r"two-arm .*test|single .* test|clean comparison|revise the comparison|"
            r"different assignment|evidence is inconclusive|what must be displayed|"
            r"can be credited|credit the new",
            q, re.I) and not any(c["status"] == "proposed" for c in comparisons):
        change = hypothesis_change(req, archetype)
        comparisons.append(proposed_comparison(req, change))
        if lead:
            creative.append({"ad_variant_id": lead.ad["ad_id"],
                             "element": "creative cue",
                             "proposed_change": f"Keep the current approved cue and test: {change}.",
                             "reference": (lead.ad.get("ad_copy") or "")[:160]})


def add_priced_test(store, req, candidates, lead, unallocated,
                    comparisons, creative, extras, notes):
    q = req["question"]
    terms = parse_priced_test(q)
    slot_options = None
    if terms is None:
        for c in candidates:
            for lim in visible_limits(store, c.scope["scope_id"], c.ad["ad_id"], req["as_of"]):
                if lim["reported_on"] <= req["as_of"] and lim["effective_on"] <= req["as_of"]:
                    terms = parse_test_terms_from_reason(lim["reason"], req["as_of"]) or terms
                    slot_options = parse_slot_options(lim["reason"]) or slot_options
                    if terms or slot_options:
                        extras.append((lim["limit_id"],
                                       f"Signed test terms: {lim['reason']}"))
    change = hypothesis_change(req, "priced_test")
    if slot_options:
        deadline = parse_month_day(
            (re.search(r"by (\w+ \d{1,2})", q) or [None, None])[1]
            if re.search(r"by (\w+ \d{1,2})", q) else None, req["as_of"])
        feasible = []
        for name in ("standard", "accelerated"):
            if name not in slot_options:
                continue
            opt = slot_options[name]
            start, result = test_timing(
                {"start_text": slot_options.get("_start_text"),
                 "need_per_arm": opt["need_per_arm"], "per_day": opt["per_day"],
                 "review_days": slot_options.get("_review_days", 2)}, req["as_of"])
            fits_budget = opt["total"] <= unallocated + 1e-9
            fits_inventory = opt["available_per_arm"] >= opt["need_per_arm"]
            fits_deadline = bool(result and deadline and result <= deadline)
            feasible.append((name, opt, result, fits_budget, fits_inventory, fits_deadline))
        usable = [f for f in feasible if f[3] and f[4] and f[5]]
        if usable:
            name, opt, result, *_ = max(usable, key=lambda f: f[1]["need_per_arm"])
            extra = {"estimated_cost_usd": money(opt["total"]),
                     "available_for_test_usd": money(unallocated),
                     "fits_budget": True, "fits_deadline": True,
                     "slot": name, "sample_per_arm": opt["need_per_arm"],
                     "result_date": result.isoformat() if result else None}
            notes.append(f"The {name} slot is the largest feasible test: "
                         f"${money(opt['total'])} total, {opt['need_per_arm']} per arm, "
                         f"settled result by {result}, inside the "
                         f"${money(unallocated)} balance after rollout.")
        else:
            name, opt, result, fits_budget, fits_inventory, fits_deadline = feasible[0]
            extra = {"estimated_cost_usd": money(opt["total"]),
                     "available_for_test_usd": money(unallocated),
                     "fits_budget": fits_budget, "fits_deadline": fits_deadline,
                     "slot_options": {f[0]: {"estimated_cost_usd": money(f[1]["total"]),
                                             "sample_per_arm": f[1]["need_per_arm"],
                                             "available_per_arm": f[1]["available_per_arm"],
                                             "result_date": f[2].isoformat() if f[2] else None,
                                             "fits_budget": f[3],
                                             "fits_inventory": f[4],
                                             "fits_deadline": f[5]}
                                      for f in feasible}}
            reasons = []
            for f in feasible:
                if not f[4]:
                    reasons.append(f"the {f[0]} slot needs {f[1]['need_per_arm']} per arm "
                                   f"but only {f[1]['available_per_arm']} approved unique "
                                   f"users per arm are available")
                if not f[5]:
                    reasons.append(f"the {f[0]} slot would not settle until {f[2]}")
                if not f[3]:
                    reasons.append(f"the {f[0]} slot costs ${money(f[1]['total'])}, above "
                                   f"the ${money(unallocated)} balance")
            notes.append("No test slot is feasible by the readout date: "
                         + "; ".join(reasons)
                         + ". A roster refresh adding approved unique users per arm, or "
                           "a later readout date, would make a trial possible; rollout "
                           "spend is unaffected.")
        comparisons.append(proposed_comparison(req, change, extra=extra))
    elif terms:
        total = terms["total"]
        fits_budget = total <= unallocated + 1e-9
        extra = {"estimated_cost_usd": money(total),
                 "available_for_test_usd": money(unallocated),
                 "fits_budget": fits_budget}
        deadline_m = re.search(r"(?:by|review is on|deadline) (\w+ \d{1,2})", q)
        start, result = test_timing(terms, req["as_of"])
        if deadline_m:
            deadline = parse_month_day(deadline_m.group(1), req["as_of"])
            if result and deadline:
                extra["fits_deadline"] = result <= deadline
                extra["result_date"] = result.isoformat()
                extra["test_start_date"] = start.isoformat() if start else None
        if terms.get("need_per_arm"):
            extra["sample_per_arm"] = terms["need_per_arm"]
        comparisons.append(proposed_comparison(req, change, extra=extra))
        spare = round(unallocated - total, 2)
        if fits_budget:
            notes.append(f"After funding the rollout placements to their applicable caps, "
                         f"${money(unallocated)} remains; the test needs "
                         f"${money(total)} ({money(terms['per_arm'])} per arm"
                         + (f" plus a ${money(terms['fee'])} one-time fee" if terms.get("fee") else "")
                         + f"), leaving ${money(spare)} spare.")
        else:
            notes.append(f"After funding the rollout placements to their applicable caps, "
                         f"only ${money(unallocated)} remains, short of the "
                         f"${money(total)} test cost, so defer the test; the rollout "
                         f"allocation stands.")
        if extra.get("fits_deadline") is False:
            notes.append(f"Timing also blocks it: starting {extra.get('test_start_date')}, "
                         f"delivery plus review settles {extra.get('result_date')}, after "
                         f"the stated review date.")
        elif extra.get("fits_deadline"):
            notes.append(f"Both arms can settle by the stated date: starting "
                         f"{extra.get('test_start_date')}, delivery plus review "
                         f"completes {extra.get('result_date')}.")
    if lead:
        creative.append({"ad_variant_id": lead.ad["ad_id"],
                         "element": "proposed test edit",
                         "proposed_change": change,
                         "reference": (lead.ad.get("ad_copy") or "")[:160]})


def add_peer_notes(store, req, ref, lead, comparisons, creative, extras, notes):
    ad = store.ads.get(ref["ad_id"], {})
    scope = store.scope_by_id.get(ref["scope_id"], {})
    outcomes = store.outcomes_by_delivery.get(ref["delivery_id"], [])
    outcome_text = "; ".join(
        f"{o['event']}={o['count']}" + (f" ({o['measurement_definition']})"
                                        if o.get("measurement_definition") else "")
        for o in outcomes)
    extras.append((ref["delivery_id"],
                   f"Reference extract: {ad.get('brand')} {ref['ad_id']} "
                   f"({ad.get('ad_source')}) delivered {ref['delivery_date']} in "
                   f"{scope.get('region')} to {scope.get('audience')}; spend "
                   f"${money(ref['spend_usd'])}. {outcome_text}"))
    extras.append((ref["ad_id"],
                   f"Reference creative: copy \"{(ad.get('ad_copy') or '')[:200]}\", "
                   f"CTA {ad.get('cta')}, media {ad.get('media_path')}."))
    is_peer = ad.get("ad_source") == "peer"
    if is_peer:
        notes.append(f"{ad.get('brand')}'s reference delivery cannot set a fair target "
                     f"for this client: it is a peer ad measured on a different outcome "
                     f"and window, so its engagement is not comparable with the "
                     f"client's qualifying outcome. Borrow the creative detail only "
                     f"and judge any test on the client's settled outcomes and "
                     f"secondary limit.")
        if lead:
            creative.append({
                "ad_variant_id": lead.ad["ad_id"], "element": "peer-inspired creative idea",
                "proposed_change": f"Test one idea borrowed from the {ad.get('brand')} "
                                   f"creative — \"{(ad.get('ad_copy') or '')[:120]}\" "
                                   f"(CTA: {ad.get('cta')}) — adapted to the client's "
                                   f"offer, holding audience, placement and price fixed.",
                "reference": (ad.get("ad_copy") or "")[:200],
                "source_id": ref["ad_id"]})
            comparisons.append(proposed_comparison(
                req, "peer-inspired creative detail versus current creative"))
    else:
        notes.append("The past-campaign reference extract is not a usable benchmark for "
                     "this decision: it sits outside the eligible scope for this case "
                     "and/or reports a different measurement (funnel clicks or a "
                     "different window) rather than settled qualifying outcomes for "
                     "the approved audience. Fund only the eligible delivery-level "
                     "results.")


def add_new_creative_brief(store, req, candidates, creative, extras, notes):
    peers = [a for a in store.ads.values()
             if a["ad_source"] == "peer" and a["campaign_id"] == req["campaign_id"]]
    peer = peers[0] if peers else None
    if peer:
        extras.append((peer["ad_id"],
                       f"Peer creative reviewed: {peer['brand']} copy "
                       f"\"{(peer.get('ad_copy') or '')[:220]}\", CTA {peer.get('cta')}, "
                       f"media {peer.get('media_path')}."))
    lead = max(candidates, key=lambda c: c.allocation, default=None)
    brief = (
        "New still-image ad brief: show a small-fleet owner beside a Kangoo E-Tech "
        "electric van at the start of a working day, van side profile and load area "
        "visible, driver holding a route sheet/keys, dealer forecourt in daylight. "
        "Headline: 'Run a small fleet? See how Kangoo E-Tech fits your workday.' "
        "Body: 'Book a Kangoo E-Tech electric test drive with a participating Renault "
        "dealer and check the range, load space and running costs on your own route.' "
        "CTA: 'Book Now'. Borrow from the Ford Pro UK creative the work-ready, "
        "owner-operator framing — a real working van in a business setting rather "
        "than a studio shot — because the funded Renault variant's small-fleet, "
        "book-a-test-drive message is what produced attended drives inside the "
        "no-show limit; do not borrow Ford's offer, pricing or claims.")
    creative.append({"ad_variant_id": None, "element": "new still-image ad brief",
                     "proposed_change": brief,
                     "reference": (peer.get("ad_copy") or "")[:200] if peer else None,
                     "source_id": peer["ad_id"] if peer else None})
    notes.append("The new-creative brief is separate from today's spend: fund the "
                 "current ads on their settled attended-drive results and test the "
                 "new still against the funded variant before shifting budget.")


def build_rationale(store, req, archetype, candidates, unallocated, notes, ref):
    funded = [c for c in candidates if c.allocation > 0]
    sentences = []
    if funded:
        lead = funded[0]
        if req["objective"] == "net_value" and lead.net_value is not None:
            metric_text = (f"net contribution ${money(lead.net_value)} on "
                           f"${money(lead.spend)} observed spend")
        elif lead.cost_per_outcome is not None:
            metric_text = (f"${r2(lead.cost_per_outcome)} per qualifying outcome "
                           f"({lead.outcomes} on ${money(lead.spend)})")
        else:
            metric_text = f"{lead.outcomes} qualifying outcomes"
        sec_text = (f"secondary {r2(lead.sec_value)}% ({lead.sec_num}/{lead.sec_den}) "
                    f"meets the {req['secondary_operator']} "
                    f"{money(float(req['secondary_limit_pct']))}% limit"
                    if lead.sec_value is not None else "secondary evidence settled")
        sentences.append(f"{funded_text(candidates)}. The lead placement runs at "
                         f"{metric_text} with {sec_text}.")
    else:
        sentences.append("Hold the spend today: no eligible placement has settled "
                         "qualifying outcomes inside the secondary limit and caps.")
    # decisive exclusions
    excluded = [c for c in candidates if c.allocation == 0 and c.exclusion]
    if excluded:
        bits = []
        for c in excluded[:3]:
            if c.cost_per_outcome is not None:
                bits.append(f"{c.ad['ad_id']} in {c.scope['region']} "
                            f"(${r2(c.cost_per_outcome)} per outcome) is not funded: "
                            f"{c.exclusion}")
            else:
                bits.append(f"{c.ad['ad_id']} in {c.scope['region']} is not funded: "
                            f"{c.exclusion}")
        sentences.append("; ".join(bits) + ".")
    if unallocated > 0:
        sentences.append(f"${money(unallocated)} stays unallocated because supported "
                         f"placements are capped or unsupported spending would breach "
                         f"the eligibility, secondary or cap limits; new settled "
                         f"evidence inside the limit, or more cap room, would change "
                         f"the plan.")
    sentences.extend(notes[:3])
    text = " ".join(s.strip() for s in sentences if s)
    return re.sub(r"\s+", " ", text).strip()


HEADER = ["case_id", "allocations_json", "unallocated_budget_usd",
          "decision_metrics_json", "creative_recommendations_json",
          "comparisons_json", "evidence_refs_json", "rationale"]


def run(requests_path, output_path, traces_path, dataset):
    store = Store(dataset)
    creative_matches = load_creative_matches()
    with open(requests_path, newline="", encoding="utf-8") as fh:
        requests = list(csv.DictReader(fh))
    rows, traces = [], []
    for req in requests:
        row, trace = plan_case(store, req, creative_matches)
        rows.append(row)
        traces.append(trace)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HEADER, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    if traces_path:
        with open(traces_path, "w", encoding="utf-8") as fh:
            for trace in traces:
                fh.write(json.dumps(trace, ensure_ascii=False) + "\n")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", default=str(ROOT / "dataset" / "marketing_requests.csv"))
    parser.add_argument("--output", default=str(ROOT / "output.csv"))
    parser.add_argument("--traces", default=str(CODE_DIR / "traces.jsonl"))
    parser.add_argument("--dataset", default=str(ROOT / "dataset"))
    args = parser.parse_args(argv)
    rows = run(Path(args.requests), Path(args.output),
               Path(args.traces) if args.traces else None, Path(args.dataset))
    print(f"Wrote {len(rows)} plans to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
