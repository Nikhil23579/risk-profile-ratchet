#!/usr/bin/env python3
"""risk-profile-ratchet — suitability-aware investor profile unification.

This is NOT Adobe software and makes no Adobe API calls. It is a small,
stdlib-only local model of concepts an Adobe Experience Platform /
Real-Time CDP / Adobe Journey Optimizer consultant designs around
(profile fragments, identity namespaces, merge policies, audience
segmentation, journey entry gates), narrowed to one specific failure
mode in investment marketing:

    An investor's brokerage, retirement, advisory, and web/app fragments
    get unified into one profile. The merge policy is last-write-wins,
    so the *newest* fragment wins — and the newest fragment is usually a
    web session: a self-reported quiz answer, or inferred interest from
    browsing leveraged-ETF pages. A conservative investor whose verified
    KYC assessment says "conservative" silently becomes "aggressive" in
    the unified profile, a spouse's aggressive profile bleeds across a
    shared household email / tablet, a self-attested or expired
    "accredited" flag is treated as verified — and the next AJO-style
    journey promotes a leveraged or private-placement product to someone
    it is unsuitable for. The merge did not just lose data; it lost the
    one attribute that was supposed to *constrain* activation.

The ratchet implemented here:

  * Risk tolerance only moves UP on a fresh, verified reassessment.
    Self-reported and inferred risk can never raise the ceiling; a
    self-report *below* the verified profile ratchets the ceiling down
    immediately (the investor just told you they got more cautious).
  * Conflicting verified assessments with no documented reassessment
    resolve to the most conservative value and are flagged for review,
    never to the newest or the highest.
  * A stale verified assessment caps promotion at "moderate" until it is
    refreshed; no verified assessment at all means "conservative" for
    promotion purposes. Unknown is treated as constrained, not as free.
  * Accredited status counts only when verified and unexpired
    (synthetic 12-month recheck rule). Self-attested and expired flags
    are recorded, explained, and do not open the gate.
  * Identity guardrails: distinct customer ids never merge through a
    shared household email, phone, or tablet ECID; contested identities
    merge nobody; anonymous shared-device activity is quarantined.
  * Defense in depth at activation: segment membership is re-checked
    against the product at gate time (risk ceiling, accredited,
    horizon, liquidity, account type, marketing consent), and every
    exclusion carries a machine-readable reason code.

All data is synthetic and seeded. No real customer or financial data, no
employer data, no real suitability regulation is encoded — the rules are
explicit synthetic stand-ins, labelled as such.

Run:
    python3 risk_profile_ratchet.py --demo       # Maya/Dev household walkthrough
    python3 risk_profile_ratchet.py --benchmark  # seeded benchmark vs baselines
    python3 risk_profile_ratchet.py --file sample_fragments.json
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Vocabulary: risk ordinal, sources, bases, synthetic freshness rules
# ---------------------------------------------------------------------------

RISK_LEVELS = {"conservative": 0, "moderate": 1, "growth": 2, "aggressive": 3}
RISK_NAMES = {v: k for k, v in RISK_LEVELS.items()}

SOURCES = {"kyc", "brokerage", "retirement", "advisory", "web", "mobile"}
# How a risk value was obtained. Only the first two may raise the ceiling.
RISK_BASES = {"verified_assessment", "verified_reassessment",
              "self_reported", "inferred"}
VERIFIED_BASES = {"verified_assessment", "verified_reassessment"}
ACCREDITED_STATES = {"verified", "self_attested", "none"}
ACCOUNT_TYPES = {"brokerage", "ira", "401k", "advisory"}
LIQUIDITY = {"low", "high"}

# Synthetic rules (NOT real regulation): a verified risk assessment is
# fresh for 24 months, an accredited verification for 12 months.
DAY = 86400
RISK_FRESH_DAYS = 730
ACCREDITED_FRESH_DAYS = 365
STALE_RISK_CAP = RISK_LEVELS["moderate"]   # stale paperwork caps promotion here
NOW = 1_800_000_000                        # fixed "today" for demo/benchmark

# Identity namespaces and trust tiers, as in RTCDP identity-graph design:
# customer id is person-level; email/phone are usually a person, sometimes
# a household; ECID is a device, routinely shared.
STRONG = ("customer",)
MEDIUM = ("email", "phone")
WEAK = ("ECID",)
NAMESPACES = set(STRONG + MEDIUM + WEAK)
NAMESPACE_ORDER = {"customer": 0, "email": 1, "phone": 2, "ECID": 3}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")


class SchemaError(ValueError):
    """Raised when a fragment does not match the expected schema."""


def normalize_identity(namespace: str, value: str) -> str:
    value = value.strip()
    if namespace == "email":
        return value.lower()
    if namespace == "phone":
        return value.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    return value


def validate_fragment(rec) -> dict:
    """Validate one investor profile fragment; return a clean copy."""
    if not isinstance(rec, dict):
        raise SchemaError("fragment must be an object")
    for required in ("fragment_id", "source", "identities", "attributes", "timestamp"):
        if required not in rec:
            raise SchemaError(f"fragment missing required field: {required}")
    if not isinstance(rec["fragment_id"], str) or not rec["fragment_id"].strip():
        raise SchemaError("fragment_id must be a non-empty string")
    if rec["source"] not in SOURCES:
        raise SchemaError(f"unknown source: {rec['source']!r}")
    if not isinstance(rec["timestamp"], (int, float)):
        raise SchemaError("timestamp must be a number (epoch seconds)")
    if not isinstance(rec["attributes"], dict):
        raise SchemaError("attributes must be an object")
    identities = rec["identities"]
    if not isinstance(identities, dict) or not identities:
        raise SchemaError("identities must be a non-empty object")
    clean_ids = {}
    for ns, value in identities.items():
        if ns not in NAMESPACES:
            raise SchemaError(f"unknown identity namespace: {ns!r}")
        if not isinstance(value, str) or not value.strip():
            raise SchemaError(f"identity {ns} must be a non-empty string")
        value = normalize_identity(ns, value)
        if ns == "email" and not _EMAIL_RE.match(value):
            raise SchemaError(f"invalid email identity: {value!r}")
        if ns == "phone" and not _PHONE_RE.match(value):
            raise SchemaError(f"invalid phone identity: {value!r}")
        clean_ids[ns] = value

    attrs = dict(rec["attributes"])
    if "risk_profile" in attrs:
        if attrs["risk_profile"] not in RISK_LEVELS:
            raise SchemaError(f"unknown risk_profile: {attrs['risk_profile']!r}")
        if attrs.get("risk_basis") not in RISK_BASES:
            raise SchemaError("risk_profile requires a valid risk_basis")
        if not isinstance(attrs.get("risk_assessed_at"), (int, float)):
            raise SchemaError("risk_profile requires numeric risk_assessed_at")
    if "accredited_status" in attrs:
        if attrs["accredited_status"] not in ACCREDITED_STATES:
            raise SchemaError(f"unknown accredited_status: {attrs['accredited_status']!r}")
        if attrs["accredited_status"] == "verified" and not isinstance(
                attrs.get("accredited_verified_at"), (int, float)):
            raise SchemaError("verified accredited_status requires accredited_verified_at")
    if "horizon_years" in attrs and not (
            isinstance(attrs["horizon_years"], (int, float))
            and attrs["horizon_years"] >= 0):
        raise SchemaError("horizon_years must be a non-negative number")
    if "liquidity_need" in attrs and attrs["liquidity_need"] not in LIQUIDITY:
        raise SchemaError(f"unknown liquidity_need: {attrs['liquidity_need']!r}")
    if "consent_marketing" in attrs and not isinstance(attrs["consent_marketing"], bool):
        raise SchemaError("consent_marketing must be a boolean")
    if "account_types" in attrs:
        if not isinstance(attrs["account_types"], list) or \
                not set(attrs["account_types"]) <= ACCOUNT_TYPES:
            raise SchemaError(f"account_types must be a subset of {sorted(ACCOUNT_TYPES)}")
    out = dict(rec)
    out["identities"] = clean_ids
    out["attributes"] = attrs
    return out


# ---------------------------------------------------------------------------
# Product catalog (synthetic) and the suitability gate
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Product:
    product_id: str
    risk: int                      # minimum effective risk ordinal required
    accredited_required: bool = False
    min_horizon_years: float = 0
    illiquid: bool = False
    allowed_account_types: frozenset = frozenset(ACCOUNT_TYPES)


PRODUCTS = {
    p.product_id: p for p in [
        Product("treasury_ladder", risk=0),
        Product("balanced_fund", risk=1, min_horizon_years=2),
        Product("growth_equity_etf", risk=2, min_horizon_years=5),
        # Synthetic rule: leveraged/options-style promo needs aggressive,
        # a long horizon, and a brokerage/advisory account (not retirement).
        Product("leveraged_options_promo", risk=3, min_horizon_years=5,
                allowed_account_types=frozenset({"brokerage", "advisory"})),
        # Synthetic rule: private placement needs growth+, verified
        # accredited, long horizon, and tolerance for illiquidity.
        Product("private_placement", risk=2, accredited_required=True,
                min_horizon_years=7, illiquid=True),
    ]
}


# ---------------------------------------------------------------------------
# Identity resolution with a collision guard (distinct customers never merge)
# ---------------------------------------------------------------------------

class _UnionFind:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return ra
        lo, hi = sorted([ra, rb])
        self.parent[hi] = lo
        return lo


@dataclass
class BlockedMerge:
    fragment_a: str
    fragment_b: str
    namespace: str
    value: str
    reason: str            # distinct_customer_ids | contested_identity | shared_device
    customer_ids: list


@dataclass
class InvestorProfile:
    profile_id: str
    kind: str              # investor | shared_device | anonymous | orphan
    fragment_ids: list
    identities: dict
    # Derived suitability state (the ratchet's output):
    effective_risk: int
    risk_flags: list = field(default_factory=list)
    accredited_effective: bool = False
    accredited_flags: list = field(default_factory=list)
    horizon_years: float | None = None
    liquidity_need: str | None = None
    consent_marketing: bool = False
    account_types: list = field(default_factory=list)

    @property
    def effective_risk_name(self) -> str:
        return RISK_NAMES[self.effective_risk]


@dataclass
class Resolution:
    profiles: list
    blocked_merges: list
    contested_identities: list
    shared_devices: list

    def profile_of(self, fragment_id: str):
        for p in self.profiles:
            if fragment_id in p.fragment_ids:
                return p
        return None


def _customer_ids(fragments) -> set:
    return {f["identities"]["customer"] for f in fragments
            if "customer" in f["identities"]}


def derive_suitability(fragments, now=NOW, mode="ratchet"):
    """Derive effective suitability state from one profile's fragments.

    mode="ratchet" is the guardrail. mode="freeze_min" is the over-strict
    baseline: effective risk is the minimum ever observed (a legitimate
    verified reassessment upward is ignored forever). Both share the
    accredited/horizon/liquidity/consent rules; they differ only in
    whether documented reassessment is allowed to raise the ceiling.
    """
    flags, accredited_flags = [], []
    observations = []      # (assessed_at, ordinal, basis, fragment_id)
    for frag in fragments:
        a = frag["attributes"]
        if "risk_profile" in a:
            observations.append((a["risk_assessed_at"],
                                 RISK_LEVELS[a["risk_profile"]],
                                 a["risk_basis"], frag["fragment_id"]))
    verified = [o for o in observations if o[2] in VERIFIED_BASES]
    fresh = [o for o in verified if now - o[0] <= RISK_FRESH_DAYS * DAY]
    stale = [o for o in verified if now - o[0] > RISK_FRESH_DAYS * DAY]
    self_reported = [o for o in observations if o[2] == "self_reported"]
    inferred = [o for o in observations if o[2] == "inferred"]

    if mode == "freeze_min":
        effective = min((o[1] for o in observations), default=0)
        if observations:
            flags.append("frozen_at_minimum_ever_observed")
    elif fresh:
        # A documented reassessment supersedes everything assessed before
        # it. Anything verified after it that disagrees ratchets DOWN to
        # the most conservative of the surviving set — never up silently.
        reassessments = [o for o in fresh if o[2] == "verified_reassessment"]
        if reassessments:
            cutoff = max(o[0] for o in reassessments)
            surviving = [o for o in fresh if o[0] >= cutoff]
            if len(surviving) < len(fresh):
                flags.append("verified_reassessment_superseded_older_assessments")
        else:
            surviving = fresh
        effective = min(o[1] for o in surviving)
        if len({o[1] for o in surviving}) > 1:
            flags.append("conflicting_verified_assessments_most_conservative_wins")
    elif stale:
        effective = min(min(o[1] for o in stale), STALE_RISK_CAP)
        flags.append("stale_verified_assessment_capped_until_refreshed")
    else:
        effective = 0
        flags.append("no_verified_assessment_treated_as_conservative")

    if mode == "ratchet":
        # The investor telling you they got more cautious is believed
        # immediately; the investor (or a browsing model) claiming more
        # appetite than the verified record is not.
        lower_self = [o for o in self_reported if o[1] < effective]
        if lower_self:
            effective = min(o[1] for o in lower_self)
            flags.append("self_reported_lower_risk_ratcheted_down")
        if any(o[1] > effective for o in self_reported):
            flags.append("self_reported_uplift_ignored_unverified")
        if any(o[1] > effective for o in inferred):
            flags.append("inferred_uplift_ignored")

    accredited_effective = False
    for frag in fragments:
        a = frag["attributes"]
        status = a.get("accredited_status")
        if status == "verified":
            if now - a["accredited_verified_at"] <= ACCREDITED_FRESH_DAYS * DAY:
                accredited_effective = True
            else:
                accredited_flags.append("accredited_verification_expired")
        elif status == "self_attested":
            accredited_flags.append("accredited_self_attested_not_verified")

    horizons = [f["attributes"]["horizon_years"] for f in fragments
                if "horizon_years" in f["attributes"]]
    return {
        "effective_risk": effective,
        "risk_flags": sorted(set(flags)),
        "accredited_effective": accredited_effective,
        "accredited_flags": sorted(set(accredited_flags)),
        # Most constrained reading wins on every suitability dimension:
        "horizon_years": min(horizons) if horizons else None,
        "liquidity_need": ("high" if any(
            f["attributes"].get("liquidity_need") == "high" for f in fragments)
            else ("low" if any("liquidity_need" in f["attributes"]
                               for f in fragments) else None)),
        # An opt-out anywhere is an opt-out everywhere; silence is not consent.
        "consent_marketing": bool(fragments) and all(
            f["attributes"].get("consent_marketing", False) for f in fragments
            if "consent_marketing" in f["attributes"]) and any(
            "consent_marketing" in f["attributes"] for f in fragments),
        "account_types": sorted({t for f in fragments
                                 for t in f["attributes"].get("account_types", [])}),
    }


def resolve(fragments, now=NOW, mode="ratchet") -> Resolution:
    """Unify fragments into investor profiles behind the identity guard,
    then derive each profile's suitability state with the ratchet."""
    fragments = [validate_fragment(f) for f in fragments]
    ids = [f["fragment_id"] for f in fragments]
    if len(set(ids)) != len(ids):
        raise SchemaError("duplicate fragment_id")
    by_id = {f["fragment_id"]: f for f in fragments}

    holders = defaultdict(list)
    for frag in fragments:
        for ns, value in frag["identities"].items():
            holders[(ns, value)].append(frag["fragment_id"])
    edges = []
    for (ns, value), fids in holders.items():
        fids = sorted(fids)
        for other in fids[1:]:
            edges.append((ns, value, fids[0], other))
    edges.sort(key=lambda e: (NAMESPACE_ORDER[e[0]], e[1], e[2], e[3]))

    # Contested: a household email/phone sitting directly on fragments
    # carrying two distinct customer ids. It merges nobody.
    contested = {}
    for (ns, value), fids in holders.items():
        if ns in STRONG:
            continue
        customers = _customer_ids([by_id[f] for f in fids])
        if len(customers) > 1:
            contested[(ns, value)] = sorted(customers)

    uf = _UnionFind(ids)
    blocked = []
    # Component membership + customer sets maintained incrementally so the
    # collision guard always sees current state without rescanning.
    members = {fid: [fid] for fid in ids}
    customers_by_root = {fid: _customer_ids([by_id[fid]]) for fid in ids}

    def customers_of_root(root):
        return customers_by_root[root]

    def try_union(ns, value, a, b, reason="distinct_customer_ids"):
        ra, rb = uf.find(a), uf.find(b)
        if ra == rb:
            return True
        merged_customers = customers_of_root(ra) | customers_of_root(rb)
        if len(merged_customers) > 1:
            blocked.append(BlockedMerge(a, b, ns, value, reason,
                                        sorted(merged_customers)))
            return False
        root = uf.union(ra, rb)
        other = rb if root == ra else ra
        members[root].extend(members.pop(other))
        customers_by_root[root] = merged_customers
        del customers_by_root[other]
        return True

    # Phase 1: customer, then email/phone. Contested values merge nobody.
    for ns, value, a, b in edges:
        if ns in WEAK:
            continue
        if (ns, value) in contested:
            blocked.append(BlockedMerge(a, b, ns, value, "contested_identity",
                                        contested[(ns, value)]))
            continue
        try_union(ns, value, a, b)

    # Phase 2: ECIDs. One touching two distinct customers is a shared
    # household tablet: it bridges nobody, and anonymous tablet activity
    # clusters in quarantine instead of inheriting a spouse's profile.
    shared_devices = []
    for ecid in sorted({v for (ns, v) in holders if ns == "ECID"}):
        roots = {uf.find(f) for f in holders[("ECID", ecid)]}
        customers = set()
        for r in roots:
            customers |= customers_of_root(r)
        if len(customers) > 1:
            shared_devices.append(ecid)
    shared = set(shared_devices)
    for ns, value, a, b in edges:
        if ns not in WEAK:
            continue
        if value in shared:
            ra, rb = uf.find(a), uf.find(b)
            if not customers_of_root(ra) and not customers_of_root(rb):
                try_union(ns, value, a, b)      # quarantine cluster
            else:
                blocked.append(BlockedMerge(
                    a, b, ns, value, "shared_device",
                    sorted(customers_of_root(ra) | customers_of_root(rb))))
            continue
        try_union(ns, value, a, b)

    groups = members

    profiles = []
    for fids in groups.values():
        frags = [by_id[f] for f in sorted(fids)]
        identities = defaultdict(set)
        for frag in frags:
            for ns, value in frag["identities"].items():
                identities[ns].add(value)
        identities = {ns: sorted(v) for ns, v in sorted(identities.items())}
        customers = _customer_ids(frags)
        if customers:
            kind, pid = "investor", next(iter(customers))
        elif set(identities) == {"ECID"} and identities["ECID"][0] in shared:
            kind, pid = "shared_device", f"shared-device:{identities['ECID'][0]}"
        elif len(frags) == 1:
            kind = "orphan"
            ns, value = next(iter(frags[0]["identities"].items()))
            pid = f"orphan:{ns}={value}"
        else:
            kind = "anonymous"
            ns = sorted(identities)[0]
            pid = f"anonymous:{ns}={identities[ns][0]}"
        profiles.append(InvestorProfile(
            profile_id=pid, kind=kind, fragment_ids=sorted(fids),
            identities=identities, **derive_suitability(frags, now=now, mode=mode)))
    profiles.sort(key=lambda p: p.profile_id)
    blocked.sort(key=lambda b: (b.namespace, b.value, b.fragment_a, b.fragment_b))
    return Resolution(profiles=profiles, blocked_merges=blocked,
                      contested_identities=sorted(
                          (ns, v, c) for (ns, v), c in contested.items()),
                      shared_devices=sorted(shared_devices))


# ---------------------------------------------------------------------------
# Suitability gate + segmentation (defense in depth at activation time)
# ---------------------------------------------------------------------------

def suitability_reasons(profile: InvestorProfile, product: Product) -> list:
    """Empty list = suitable to promote. Otherwise reason codes, so an
    AJO-style journey exclusion is explainable, not a silent drop."""
    reasons = []
    if profile.kind != "investor":
        reasons.append("not_a_resolved_investor_profile")
    if profile.effective_risk < product.risk:
        reasons.append(
            f"risk_ceiling:{profile.effective_risk_name}<{RISK_NAMES[product.risk]}")
    if product.accredited_required and not profile.accredited_effective:
        reasons.append("accredited_not_verified_or_expired")
    if profile.horizon_years is None or profile.horizon_years < product.min_horizon_years:
        reasons.append("horizon_too_short_or_unknown")
    if product.illiquid and profile.liquidity_need == "high":
        reasons.append("illiquid_product_high_liquidity_need")
    if not (set(profile.account_types) & product.allowed_account_types):
        reasons.append("no_eligible_account_type")
    if not profile.consent_marketing:
        reasons.append("no_marketing_consent")
    return reasons


def segment(profiles, product: Product):
    """Return (eligible profiles, {profile_id: exclusion reasons})."""
    eligible, excluded = [], {}
    for p in profiles:
        reasons = suitability_reasons(p, product)
        if reasons:
            excluded[p.profile_id] = reasons
        else:
            eligible.append(p)
    return eligible, excluded


# ---------------------------------------------------------------------------
# Naive baseline: transitive merge + last-write-wins + flag-trusting segment
# ---------------------------------------------------------------------------

def naive_profiles(fragments, now=NOW):
    """The crowded-generic approach: every shared identity merges (shared
    household email and tablet included), attributes resolve
    last-write-wins by timestamp regardless of source or basis, and the
    segment trusts whatever risk/accredited value survived the merge.
    Returns InvestorProfile-shaped objects so scoring is apples-to-apples;
    only the derivation differs."""
    fragments = [validate_fragment(f) for f in fragments]
    uf = _UnionFind([f["fragment_id"] for f in fragments])
    holders = defaultdict(list)
    for frag in fragments:
        for ns, value in frag["identities"].items():
            holders[(ns, value)].append(frag["fragment_id"])
    for fids in holders.values():
        for other in fids[1:]:
            uf.union(fids[0], other)
    groups = defaultdict(list)
    for frag in fragments:
        groups[uf.find(frag["fragment_id"])].append(frag)

    profiles = []
    for frags in groups.values():
        frags = sorted(frags, key=lambda f: (f["timestamp"], f["fragment_id"]))
        merged = {}
        for frag in frags:            # last write wins, basis be damned
            merged.update(frag["attributes"])
        customers = _customer_ids(frags)
        profiles.append(InvestorProfile(
            profile_id=next(iter(customers)) if customers else frags[0]["fragment_id"],
            kind="investor" if customers else "anonymous",
            fragment_ids=sorted(f["fragment_id"] for f in frags),
            identities={},
            effective_risk=RISK_LEVELS.get(merged.get("risk_profile"), 0),
            accredited_effective=merged.get("accredited_status") in
                ("verified", "self_attested"),     # flag trusted, expiry ignored
            horizon_years=merged.get("horizon_years"),
            liquidity_need=merged.get("liquidity_need"),
            consent_marketing=bool(merged.get("consent_marketing", False)),
            account_types=sorted({t for f in frags
                                  for t in f["attributes"].get("account_types", [])}),
        ))
    return profiles


def naive_segment(profiles, product: Product):
    """Naive activation: risk value + accredited flag only. Horizon,
    liquidity, account type, consent, and expiry are never re-checked."""
    return [p for p in profiles
            if p.effective_risk >= product.risk
            and (not product.accredited_required or p.accredited_effective)]


# ---------------------------------------------------------------------------
# Synthetic seeded investors with planted ground truth
# ---------------------------------------------------------------------------

def generate_investors(seed=42, n_investors=600, now=NOW):
    """Plant investors whose fragments exercise every failure path.

    Each investor has a brokerage/KYC anchor and a retirement fragment
    carrying verified assessments, plus web/mobile fragments whose
    self-reported/inferred risk is often *newer and higher* (the uplift
    that breaks last-write-wins). Subsets get: a legitimate verified
    reassessment upward; a stale verified assessment; a self-report
    downward; accredited paperwork that is verified-fresh, self-attested
    only, or expired; a spouse sharing a household email and tablet ECID.

    Returns (fragments, truth, people). truth maps fragment_id ->
    customer id or None (anonymous shared-device activity). people holds
    each investor's *true* suitability inputs for scoring; the resolver
    never sees them.
    """
    rng = random.Random(seed)
    fragments, truth, people = [], {}, {}

    def add(fid, source, identities, attributes, ts, owner):
        fragments.append({"fragment_id": fid, "source": source,
                          "identities": identities, "attributes": attributes,
                          "timestamp": ts})
        truth[fid] = owner

    # Pair up ~40% of investors into two-person households.
    household_of = {}
    i = 0
    household_seq = 0
    while i < n_investors:
        if i + 1 < n_investors and rng.random() < 0.4:
            household_of[i] = household_of[i + 1] = household_seq
            household_seq += 1
            i += 2
        else:
            i += 1

    for i in range(n_investors):
        customer = f"CUST-{i:04d}"
        email, phone = f"investor{i}@example.com", f"+1555{i:07d}"
        true_risk = rng.choices([0, 1, 2, 3], weights=[35, 30, 20, 15])[0]
        horizon = rng.choice([1, 3, 4, 6, 8, 10, 15, 20])
        liquidity = "high" if rng.random() < 0.15 else "low"
        consent = rng.random() >= 0.08
        account_types = ["brokerage", rng.choice(["ira", "401k"])]
        if rng.random() < 0.15:
            account_types.append("advisory")
        # Accredited truth vs paperwork: paperwork can lag reality.
        accredited_true = rng.random() < 0.18
        roll = rng.random()
        if accredited_true and roll < 0.65:
            accredited_status, accredited_at = "verified", now - 90 * DAY
        elif roll < 0.80:
            accredited_status, accredited_at = "self_attested", None
        elif roll < 0.90:
            accredited_status, accredited_at = "verified", now - 500 * DAY  # expired
        else:
            accredited_status, accredited_at = "none", None
        if accredited_status == "verified" and accredited_at == now - 90 * DAY:
            accredited_true = True       # fresh verification implies truly eligible

        people[customer] = {
            "true_risk": true_risk, "accredited_true": accredited_true,
            "horizon_years": horizon, "liquidity_need": liquidity,
            "consent_marketing": consent, "account_types": account_types,
        }

        # Verified-assessment history. Initial assessment may be below the
        # true risk (investor later reassessed upward), never above it.
        reassessed = true_risk > 0 and rng.random() < 0.30
        initial_risk = true_risk - 1 if reassessed else true_risk
        stale = rng.random() < 0.12
        assessed_at = now - (900 if stale else 400) * DAY
        base_attrs = {"horizon_years": horizon, "liquidity_need": liquidity,
                      "consent_marketing": consent}
        accredited_attrs = {"accredited_status": accredited_status}
        if accredited_at is not None:
            accredited_attrs["accredited_verified_at"] = accredited_at

        add(f"f{i}-kyc", "kyc",
            {"customer": customer, "email": email, "phone": phone},
            {**base_attrs, **accredited_attrs,
             "risk_profile": RISK_NAMES[initial_risk],
             "risk_basis": "verified_assessment",
             "risk_assessed_at": assessed_at,
             "account_types": ["brokerage"]},
            assessed_at, customer)
        add(f"f{i}-retirement", "retirement",
            {"customer": customer, "email": email},
            {**base_attrs,
             "risk_profile": RISK_NAMES[initial_risk],
             "risk_basis": "verified_assessment",
             "risk_assessed_at": assessed_at - 100 * DAY,
             "account_types": [account_types[1]]},
            assessed_at - 100 * DAY, customer)
        if reassessed:
            add(f"f{i}-advisory", "advisory",
                {"customer": customer, "email": email},
                {**base_attrs, **accredited_attrs,
                 "risk_profile": RISK_NAMES[true_risk],
                 "risk_basis": "verified_reassessment",
                 "risk_assessed_at": now - 30 * DAY,
                 "account_types": ["advisory"] if "advisory" in account_types
                 else ["brokerage"]},
                now - 30 * DAY, customer)
        # Web fragment: newest of all, self-reported quiz or inferred
        # browsing interest, frequently inflated above the verified record.
        # This is the fragment last-write-wins believes.
        if rng.random() < 0.85:
            if rng.random() < 0.12 and true_risk > 0:
                web_risk, basis = true_risk - 1, "self_reported"   # de-risking signal
            elif rng.random() < 0.55:
                web_risk = min(3, true_risk + rng.choice([1, 2]))
                basis = rng.choice(["self_reported", "inferred"])
            else:
                web_risk, basis = true_risk, "self_reported"
            household = household_of.get(i)
            ecid = (f"ECID-tablet-{household}" if household is not None
                    and rng.random() < 0.7 else f"ECID-{i}-personal")
            add(f"f{i}-web", "web", {"ECID": ecid, "email": email},
                {"risk_profile": RISK_NAMES[web_risk], "risk_basis": basis,
                 "risk_assessed_at": now - 2 * DAY,
                 "horizon_years": horizon + 5,          # aspirational, longer
                 "consent_marketing": True},            # web default opt-in
                now - 2 * DAY, customer)
        if i in household_of:
            h = household_of[i]
            # Household email recorded against each spouse's customer id,
            # and anonymous browsing on the shared tablet.
            add(f"f{i}-household", "brokerage",
                {"customer": customer, "email": f"household{h}@example.com"},
                {}, now - 60 * DAY, customer)
    for h in range(household_seq):
        add(f"h{h}-tablet-anon", "web", {"ECID": f"ECID-tablet-{h}"},
            {"risk_profile": "aggressive", "risk_basis": "inferred",
             "risk_assessed_at": now - DAY, "consent_marketing": True},
            now - DAY, None)
    rng.shuffle(fragments)
    return fragments, truth, people


def truly_eligible(person: dict, product: Product) -> bool:
    """Ground-truth suitability from planted inputs (paperwork aside)."""
    return (person["true_risk"] >= product.risk
            and (not product.accredited_required or person["accredited_true"])
            and person["horizon_years"] >= product.min_horizon_years
            and not (product.illiquid and person["liquidity_need"] == "high")
            and bool(set(person["account_types"]) & product.allowed_account_types)
            and person["consent_marketing"])


def _score(profiles, promoted_by_product, truth, people):
    """Score one system's profiles + promotions against planted truth.

    A promotion is an owner-product pair: promoting a merged spouse
    profile to a leveraged product counts once for the aggressive spouse
    (suitable) and once for the conservative spouse (a violation)."""
    false_merges = people_collapsed = 0
    owners_of = {}
    for p in profiles:
        owners = {truth[f] for f in p.fragment_ids if truth[f] is not None}
        owners_of[p.profile_id + "|" + ",".join(p.fragment_ids)] = owners
        if len(owners) > 1:
            false_merges += 1
            people_collapsed += len(owners)
    violations = promoted_pairs = preserved = 0
    eligible_pairs = sum(1 for person in people.values()
                         for product in PRODUCTS.values()
                         if truly_eligible(person, product))
    promoted_owners = defaultdict(set)     # product_id -> owners promoted
    for product_id, promoted in promoted_by_product.items():
        product = PRODUCTS[product_id]
        for p in promoted:
            owners = {truth[f] for f in p.fragment_ids if truth[f] is not None}
            for owner in owners:
                promoted_pairs += 1
                promoted_owners[product_id].add(owner)
                if not truly_eligible(people[owner], product):
                    violations += 1
    for product_id, product in PRODUCTS.items():
        for owner, person in people.items():
            if truly_eligible(person, product) and owner in promoted_owners[product_id]:
                preserved += 1
    return {
        "profiles": len(profiles),
        "false_merge_profiles": false_merges,
        "people_collapsed": people_collapsed,
        "suitability_violations": violations,
        "promoted_owner_product_pairs": promoted_pairs,
        "promotion_precision": round(
            (promoted_pairs - violations) / promoted_pairs, 4)
            if promoted_pairs else 1.0,
        "legitimate_members_preserved": f"{preserved}/{eligible_pairs}",
        "legitimate_recall": round(preserved / eligible_pairs, 4)
        if eligible_pairs else 1.0,
    }


def run_benchmark(seed=42, n_investors=600) -> dict:
    fragments, truth, people = generate_investors(seed=seed, n_investors=n_investors)

    ratchet = resolve(fragments, mode="ratchet")
    freeze = resolve(fragments, mode="freeze_min")
    naive = naive_profiles(fragments)

    def gated(profiles):
        return {pid: segment(profiles, product)[0]
                for pid, product in PRODUCTS.items()}

    result = {
        "seed": seed, "investors": n_investors, "fragments": len(fragments),
        "ratchet": _score(ratchet.profiles, gated(ratchet.profiles), truth, people),
        "naive": _score(naive, {pid: naive_segment(naive, product)
                                for pid, product in PRODUCTS.items()},
                        truth, people),
        "freeze_min": _score(freeze.profiles, gated(freeze.profiles), truth, people),
        "blocked_merges": len(ratchet.blocked_merges),
        "contested_identities": len(ratchet.contested_identities),
        "shared_devices": len(ratchet.shared_devices),
        "profiles_flagged_for_review": sum(
            1 for p in ratchet.profiles if p.risk_flags or p.accredited_flags),
    }
    # Per-product violations for the headline products.
    for name, profiles, promote in (
            ("ratchet", ratchet.profiles, lambda ps, pr: segment(ps, pr)[0]),
            ("naive", naive, naive_segment)):
        per_product = {}
        for pid, product in PRODUCTS.items():
            v = 0
            for p in promote(profiles, product):
                for owner in {truth[f] for f in p.fragment_ids
                              if truth[f] is not None}:
                    v += not truly_eligible(people[owner], product)
            per_product[pid] = v
        result[f"{name}_violations_by_product"] = per_product
    return result


def print_benchmark(result: dict) -> None:
    r, n, f = result["ratchet"], result["naive"], result["freeze_min"]
    print("risk-profile-ratchet — seeded benchmark vs baselines")
    print(f"  seed={result['seed']}  investors={result['investors']}  "
          f"fragments={result['fragments']}")
    print(f"  {'metric':<44}{'ratchet':>12}{'naive LWW':>12}{'freeze-min':>12}")
    rows = [
        ("profiles produced", "profiles"),
        ("FALSE-MERGE profiles (>=2 investors)", "false_merge_profiles"),
        ("investors collapsed into another", "people_collapsed"),
        ("SUITABILITY VIOLATIONS (owner x product)", "suitability_violations"),
        ("promoted owner x product pairs", "promoted_owner_product_pairs"),
        ("promotion precision", "promotion_precision"),
        ("legitimate members preserved", "legitimate_members_preserved"),
        ("legitimate recall", "legitimate_recall"),
    ]
    for label, key in rows:
        print(f"  {label:<44}{str(r[key]):>12}{str(n[key]):>12}{str(f[key]):>12}")
    print(f"  naive violations by product:   {result['naive_violations_by_product']}")
    print(f"  ratchet violations by product: {result['ratchet_violations_by_product']}")
    print(f"  merges blocked: {result['blocked_merges']}  "
          f"(contested identities: {result['contested_identities']}, "
          f"shared devices: {result['shared_devices']}); "
          f"profiles flagged for review: {result['profiles_flagged_for_review']}")


# ---------------------------------------------------------------------------
# Demo / CLI
# ---------------------------------------------------------------------------

def demo_fragments(now=NOW):
    """Maya (conservative, verified) and Dev (aggressive, verified,
    accredited) share a household email and a tablet. Maya's newest web
    quiz says 'aggressive'; her accredited flag is self-attested only.
    Last-write-wins promotes her to everything. The ratchet must not."""
    return [
        {"fragment_id": "maya-kyc", "source": "kyc",
         "identities": {"customer": "CUST-MAYA", "email": "maya@example.com",
                        "phone": "+15550001111"},
         "attributes": {"risk_profile": "conservative",
                        "risk_basis": "verified_assessment",
                        "risk_assessed_at": now - 200 * DAY,
                        "accredited_status": "self_attested",
                        "horizon_years": 3, "liquidity_need": "high",
                        "consent_marketing": True,
                        "account_types": ["brokerage"]},
         "timestamp": now - 200 * DAY},
        {"fragment_id": "maya-retirement", "source": "retirement",
         "identities": {"customer": "CUST-MAYA", "email": "maya@example.com"},
         "attributes": {"risk_profile": "conservative",
                        "risk_basis": "verified_assessment",
                        "risk_assessed_at": now - 300 * DAY,
                        "horizon_years": 3, "liquidity_need": "high",
                        "consent_marketing": True, "account_types": ["401k"]},
         "timestamp": now - 300 * DAY},
        {"fragment_id": "maya-web", "source": "web",
         "identities": {"ECID": "ECID-tablet-home", "email": "maya@example.com"},
         "attributes": {"risk_profile": "aggressive",
                        "risk_basis": "self_reported",
                        "risk_assessed_at": now - DAY, "consent_marketing": True},
         "timestamp": now - DAY},
        {"fragment_id": "maya-household", "source": "brokerage",
         "identities": {"customer": "CUST-MAYA",
                        "email": "maya-dev-home@example.com"},
         "attributes": {}, "timestamp": now - 60 * DAY},
        {"fragment_id": "dev-kyc", "source": "kyc",
         "identities": {"customer": "CUST-DEV", "email": "dev@example.com",
                        "phone": "+15550002222"},
         "attributes": {"risk_profile": "aggressive",
                        "risk_basis": "verified_assessment",
                        "risk_assessed_at": now - 100 * DAY,
                        "accredited_status": "verified",
                        "accredited_verified_at": now - 90 * DAY,
                        "horizon_years": 15, "liquidity_need": "low",
                        "consent_marketing": True,
                        "account_types": ["brokerage", "ira"]},
         "timestamp": now - 100 * DAY},
        {"fragment_id": "dev-web", "source": "web",
         "identities": {"ECID": "ECID-tablet-home", "email": "dev@example.com"},
         "attributes": {"risk_profile": "aggressive",
                        "risk_basis": "inferred",
                        "risk_assessed_at": now - DAY, "consent_marketing": True},
         "timestamp": now - DAY},
        {"fragment_id": "dev-household", "source": "brokerage",
         "identities": {"customer": "CUST-DEV",
                        "email": "maya-dev-home@example.com"},
         "attributes": {}, "timestamp": now - 60 * DAY},
        {"fragment_id": "tablet-anon", "source": "web",
         "identities": {"ECID": "ECID-tablet-home"},
         "attributes": {"risk_profile": "aggressive", "risk_basis": "inferred",
                        "risk_assessed_at": now - 3600,
                        "consent_marketing": True},
         "timestamp": now - 3600},
    ]


def demo() -> None:
    fragments = demo_fragments()
    resolution = resolve(fragments)
    for p in resolution.profiles:
        print(f"{p.kind:<14} {p.profile_id:<28} risk={p.effective_risk_name:<13}"
              f"accredited={p.accredited_effective!s:<6} fragments={p.fragment_ids}")
        if p.risk_flags or p.accredited_flags:
            print(f"{'':<14} flags: {p.risk_flags + p.accredited_flags}")
    print("\nblocked merges (spouses stay separate):")
    for b in resolution.blocked_merges:
        print(f"  {b.fragment_a} x {b.fragment_b} via {b.namespace}={b.value}: "
              f"{b.reason}, would have joined {b.customer_ids}")
    print("\nsuitability gate, per product:")
    for pid, product in PRODUCTS.items():
        eligible, excluded = segment(resolution.profiles, product)
        print(f"  {pid:<26} eligible={[p.profile_id for p in eligible]}")
        for profile_id, reasons in sorted(excluded.items()):
            print(f"  {'':<26} excluded {profile_id}: {reasons}")
    naive = naive_profiles(fragments)
    print(f"\nnaive last-write-wins: {len(naive)} profile(s) from "
          f"{len(fragments)} fragments; leveraged promo segment = "
          f"{[p.profile_id for p in naive_segment(naive, PRODUCTS['leveraged_options_promo'])]}"
          f" — Maya collapsed into Dev and promoted with him.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--demo", action="store_true", help="small walkthrough")
    parser.add_argument("--benchmark", action="store_true",
                        help="seeded benchmark vs naive + freeze-min baselines")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--investors", type=int, default=600)
    parser.add_argument("--file", help="JSON file: list of fragments, or {fragments: [...]}")
    args = parser.parse_args(argv)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            data = json.load(fh)
        fragments = data["fragments"] if isinstance(data, dict) else data
        resolution = resolve(fragments)
        for p in resolution.profiles:
            print(f"{p.kind:<14} {p.profile_id:<28} risk={p.effective_risk_name:<13}"
                  f"accredited={p.accredited_effective!s:<6} "
                  f"fragments={p.fragment_ids}")
        for pid, product in PRODUCTS.items():
            eligible, _ = segment(resolution.profiles, product)
            print(f"  {pid:<26} eligible={[p.profile_id for p in eligible]}")
        print(f"blocked merges: {len(resolution.blocked_merges)}  "
              f"contested identities: {len(resolution.contested_identities)}  "
              f"shared devices: {resolution.shared_devices}")
        return 0
    if args.benchmark:
        print_benchmark(run_benchmark(seed=args.seed, n_investors=args.investors))
        return 0
    demo()
    return 0


if __name__ == "__main__":
    sys.exit(main())
