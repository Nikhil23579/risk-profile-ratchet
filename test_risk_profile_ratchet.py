#!/usr/bin/env python3
"""Tests for risk-profile-ratchet. Stdlib unittest only.

Run: python3 -m unittest test_risk_profile_ratchet -v
"""
import copy
import random
import unittest

from risk_profile_ratchet import (
    DAY, NOW, PRODUCTS, RISK_LEVELS, SchemaError, demo_fragments,
    derive_suitability, generate_investors, naive_profiles, naive_segment,
    resolve, run_benchmark, segment, suitability_reasons, truly_eligible,
    validate_fragment,
)


def frag(fid, source="kyc", identities=None, attributes=None, ts=None):
    return {"fragment_id": fid, "source": source,
            "identities": identities or {"customer": "CUST-1",
                                         "email": "a@example.com"},
            "attributes": attributes or {},
            "timestamp": NOW - 10 * DAY if ts is None else ts}


def risk_attrs(level, basis="verified_assessment", days_ago=100, **extra):
    attrs = {"risk_profile": level, "risk_basis": basis,
             "risk_assessed_at": NOW - days_ago * DAY}
    attrs.update(extra)
    return attrs


def investor_attrs(level="aggressive", **overrides):
    attrs = risk_attrs(level, horizon_years=15, liquidity_need="low",
                       consent_marketing=True, account_types=["brokerage"],
                       accredited_status="verified",
                       accredited_verified_at=NOW - 30 * DAY)
    attrs.update(overrides)
    return attrs


def profile_of(fragments, customer="CUST-1"):
    resolution = resolve(fragments)
    matches = [p for p in resolution.profiles if p.profile_id == customer]
    assert len(matches) == 1, resolution.profiles
    return matches[0], resolution


class SchemaTests(unittest.TestCase):
    def test_valid_fragment_normalizes_email_and_phone(self):
        out = validate_fragment(frag("f1", identities={
            "customer": "CUST-1", "email": " Ana@Example.COM ",
            "phone": "+1 555-000-1111"}))
        self.assertEqual(out["identities"]["email"], "ana@example.com")
        self.assertEqual(out["identities"]["phone"], "+15550001111")

    def test_missing_field_rejected(self):
        bad = frag("f1")
        del bad["source"]
        with self.assertRaises(SchemaError):
            validate_fragment(bad)

    def test_unknown_source_and_namespace_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", source="carrier_pigeon"))
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", identities={"ssn": "000-00-0000"}))

    def test_risk_profile_requires_basis_and_date(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", attributes={"risk_profile": "growth"}))
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", attributes=risk_attrs("yolo")))

    def test_verified_accredited_requires_date(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", attributes={
                "accredited_status": "verified"}))

    def test_bad_account_type_and_consent_rejected(self):
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", attributes={"account_types": ["vault"]}))
        with self.assertRaises(SchemaError):
            validate_fragment(frag("f1", attributes={"consent_marketing": "yes"}))

    def test_duplicate_fragment_id_rejected(self):
        with self.assertRaises(SchemaError):
            resolve([frag("f1"), frag("f1")])


class RatchetTests(unittest.TestCase):
    def test_self_reported_uplift_never_raises_ceiling(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs("conservative")),
            frag("web", source="web", ts=NOW - DAY,
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes=risk_attrs("aggressive", "self_reported", 1)),
        ])
        self.assertEqual(p.effective_risk_name, "conservative")
        self.assertIn("self_reported_uplift_ignored_unverified", p.risk_flags)

    def test_inferred_uplift_never_raises_ceiling(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs("moderate")),
            frag("web", source="web", ts=NOW - DAY,
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes=risk_attrs("aggressive", "inferred", 1)),
        ])
        self.assertEqual(p.effective_risk_name, "moderate")
        self.assertIn("inferred_uplift_ignored", p.risk_flags)

    def test_self_reported_lower_ratchets_down_immediately(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs("growth")),
            frag("web", source="web", ts=NOW - DAY,
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes=risk_attrs("conservative", "self_reported", 1)),
        ])
        self.assertEqual(p.effective_risk_name, "conservative")
        self.assertIn("self_reported_lower_risk_ratcheted_down", p.risk_flags)

    def test_verified_reassessment_raises_ceiling(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs("conservative")),
            frag("adv", source="advisory",
                 attributes=risk_attrs("growth", "verified_reassessment", 5)),
        ])
        self.assertEqual(p.effective_risk_name, "growth")
        self.assertIn("verified_reassessment_superseded_older_assessments",
                      p.risk_flags)

    def test_conflicting_verified_without_reassessment_most_conservative(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs("conservative")),
            frag("ret", source="retirement",
                 attributes=risk_attrs("aggressive", days_ago=5)),
        ])
        self.assertEqual(p.effective_risk_name, "conservative")
        self.assertIn(
            "conflicting_verified_assessments_most_conservative_wins",
            p.risk_flags)

    def test_verified_after_reassessment_can_only_ratchet_down(self):
        p, _ = profile_of([
            frag("adv", source="advisory",
                 attributes=risk_attrs("aggressive", "verified_reassessment", 50)),
            frag("kyc", attributes=investor_attrs("moderate")),
        ])
        # investor_attrs assessed 100d ago, i.e. before the reassessment:
        # superseded, so the reassessment stands.
        self.assertEqual(p.effective_risk_name, "aggressive")
        p2, _ = profile_of([
            frag("adv", source="advisory",
                 attributes=risk_attrs("aggressive", "verified_reassessment", 50)),
            frag("kyc", attributes=risk_attrs(
                "moderate", days_ago=5, horizon_years=15,
                liquidity_need="low", consent_marketing=True,
                account_types=["brokerage"])),
        ])
        self.assertEqual(p2.effective_risk_name, "moderate")

    def test_stale_verified_assessment_caps_at_moderate(self):
        attrs = investor_attrs("aggressive")
        attrs["risk_assessed_at"] = NOW - 900 * DAY
        p, _ = profile_of([frag("kyc", attributes=attrs)])
        self.assertEqual(p.effective_risk_name, "moderate")
        self.assertIn("stale_verified_assessment_capped_until_refreshed",
                      p.risk_flags)

    def test_stale_conservative_stays_conservative(self):
        attrs = investor_attrs("conservative")
        attrs["risk_assessed_at"] = NOW - 900 * DAY
        p, _ = profile_of([frag("kyc", attributes=attrs)])
        self.assertEqual(p.effective_risk_name, "conservative")

    def test_no_verified_assessment_means_conservative(self):
        p, _ = profile_of([frag("web", source="web",
                                attributes=risk_attrs("aggressive",
                                                      "self_reported", 1))])
        self.assertEqual(p.effective_risk_name, "conservative")
        self.assertIn("no_verified_assessment_treated_as_conservative",
                      p.risk_flags)

    def test_freeze_min_baseline_ignores_reassessment(self):
        fragments = [
            frag("kyc", attributes=investor_attrs("conservative")),
            frag("adv", source="advisory",
                 attributes=risk_attrs("aggressive", "verified_reassessment", 5)),
        ]
        frozen = resolve(fragments, mode="freeze_min").profiles[0]
        self.assertEqual(frozen.effective_risk_name, "conservative")
        self.assertEqual(profile_of(fragments)[0].effective_risk_name,
                         "aggressive")


class AccreditedTests(unittest.TestCase):
    def test_self_attested_accredited_does_not_open_gate(self):
        p, _ = profile_of([frag("kyc", attributes=investor_attrs(
            accredited_status="self_attested"))])
        self.assertFalse(p.accredited_effective)
        self.assertIn("accredited_not_verified_or_expired",
                      suitability_reasons(p, PRODUCTS["private_placement"]))

    def test_expired_accredited_verification_does_not_open_gate(self):
        p, _ = profile_of([frag("kyc", attributes=investor_attrs(
            accredited_verified_at=NOW - 400 * DAY))])
        self.assertFalse(p.accredited_effective)
        self.assertIn("accredited_verification_expired", p.accredited_flags)

    def test_fresh_verified_accredited_opens_gate(self):
        p, _ = profile_of([frag("kyc", attributes=investor_attrs())])
        self.assertTrue(p.accredited_effective)
        self.assertEqual(suitability_reasons(p, PRODUCTS["private_placement"]),
                         [])


class IdentityGuardTests(unittest.TestCase):
    def test_spouses_sharing_household_email_and_tablet_stay_separate(self):
        resolution = resolve(demo_fragments())
        investors = {p.profile_id: p for p in resolution.profiles
                     if p.kind == "investor"}
        self.assertEqual(set(investors), {"CUST-MAYA", "CUST-DEV"})
        self.assertEqual(investors["CUST-MAYA"].effective_risk_name,
                         "conservative")
        self.assertEqual(investors["CUST-DEV"].effective_risk_name,
                         "aggressive")
        reasons = {b.reason for b in resolution.blocked_merges}
        self.assertIn("contested_identity", reasons)
        self.assertIn("shared_device", reasons)
        self.assertEqual(resolution.shared_devices, ["ECID-tablet-home"])

    def test_anonymous_shared_tablet_activity_is_quarantined(self):
        resolution = resolve(demo_fragments())
        anon = resolution.profile_of("tablet-anon")
        self.assertEqual(anon.kind, "shared_device")
        for product in PRODUCTS.values():
            eligible, _ = segment(resolution.profiles, product)
            self.assertNotIn(anon, eligible)

    def test_transitive_chain_cannot_bridge_two_customers(self):
        # A -email-> web fragment -phone-> B: no single identity is
        # contested, but the union would still join two customer ids.
        fragments = [
            frag("a", identities={"customer": "CUST-A",
                                  "email": "a@example.com"},
                 attributes=investor_attrs("conservative")),
            frag("bridge", source="web",
                 identities={"email": "a@example.com",
                             "phone": "+15550009999"}),
            frag("b", identities={"customer": "CUST-B",
                                  "phone": "+15550009999"},
                 attributes=investor_attrs("aggressive")),
        ]
        resolution = resolve(fragments)
        kinds = sorted(p.profile_id for p in resolution.profiles
                       if p.kind == "investor")
        self.assertEqual(kinds, ["CUST-A", "CUST-B"])
        self.assertTrue(any(b.reason == "distinct_customer_ids"
                            for b in resolution.blocked_merges))

    def test_same_investor_fragments_merge_across_silos(self):
        p, resolution = profile_of([
            frag("kyc", attributes=investor_attrs("growth")),
            frag("ret", source="retirement",
                 identities={"customer": "CUST-1", "email": "a@example.com"},
                 attributes={"account_types": ["401k"]}),
            frag("web", source="web",
                 identities={"email": "a@example.com", "ECID": "E1"}),
        ])
        self.assertEqual(p.fragment_ids, ["kyc", "ret", "web"])
        self.assertEqual(p.account_types, ["401k", "brokerage"])
        self.assertEqual(len(resolution.profiles), 1)

    def test_deterministic_under_input_shuffle(self):
        fragments, _, _ = generate_investors(seed=3, n_investors=80)
        baseline = resolve(fragments)
        shuffled = copy.deepcopy(fragments)
        random.Random(99).shuffle(shuffled)
        again = resolve(shuffled)
        self.assertEqual(
            [(p.profile_id, p.fragment_ids, p.effective_risk)
             for p in baseline.profiles],
            [(p.profile_id, p.fragment_ids, p.effective_risk)
             for p in again.profiles])
        self.assertEqual(len(baseline.blocked_merges),
                         len(again.blocked_merges))


class GateTests(unittest.TestCase):
    def test_conservative_never_gets_high_risk_products(self):
        p, _ = profile_of([frag("kyc", attributes=investor_attrs("conservative"))])
        for pid in ("balanced_fund", "growth_equity_etf",
                    "leveraged_options_promo", "private_placement"):
            self.assertTrue(any(r.startswith("risk_ceiling")
                                for r in suitability_reasons(p, PRODUCTS[pid])),
                            pid)
        self.assertEqual(suitability_reasons(p, PRODUCTS["treasury_ladder"]), [])

    def test_horizon_liquidity_account_and_consent_gates(self):
        cases = [
            ({"horizon_years": 2}, "growth_equity_etf",
             "horizon_too_short_or_unknown"),
            ({"liquidity_need": "high"}, "private_placement",
             "illiquid_product_high_liquidity_need"),
            ({"account_types": ["401k"]}, "leveraged_options_promo",
             "no_eligible_account_type"),
            ({"consent_marketing": False}, "treasury_ladder",
             "no_marketing_consent"),
        ]
        for overrides, pid, reason in cases:
            p, _ = profile_of([frag("kyc", attributes=investor_attrs(**overrides))])
            self.assertIn(reason, suitability_reasons(p, PRODUCTS[pid]), pid)

    def test_opt_out_anywhere_wins_over_web_opt_in(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs(consent_marketing=False)),
            frag("web", source="web", ts=NOW - DAY,
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes={"consent_marketing": True}),
        ])
        self.assertFalse(p.consent_marketing)

    def test_shortest_horizon_wins(self):
        p, _ = profile_of([
            frag("kyc", attributes=investor_attrs(horizon_years=3)),
            frag("web", source="web",
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes={"horizon_years": 20}),
        ])
        self.assertEqual(p.horizon_years, 3)

    def test_segment_returns_exclusion_reasons(self):
        resolution = resolve(demo_fragments())
        eligible, excluded = segment(resolution.profiles,
                                     PRODUCTS["private_placement"])
        self.assertEqual([p.profile_id for p in eligible], ["CUST-DEV"])
        self.assertIn("accredited_not_verified_or_expired",
                      excluded["CUST-MAYA"])


class NaiveBaselineTests(unittest.TestCase):
    def test_naive_collapses_spouses_and_promotes_conservative(self):
        fragments = demo_fragments()
        naive = naive_profiles(fragments)
        self.assertEqual(len(naive), 1)
        promoted = naive_segment(naive, PRODUCTS["leveraged_options_promo"])
        self.assertEqual(len(promoted), 1)
        self.assertIn("maya-kyc", promoted[0].fragment_ids)

    def test_naive_last_write_wins_believes_web_quiz(self):
        fragments = [
            frag("kyc", ts=NOW - 200 * DAY,
                 attributes=investor_attrs("conservative")),
            frag("web", source="web", ts=NOW - DAY,
                 identities={"email": "a@example.com", "ECID": "E1"},
                 attributes=risk_attrs("aggressive", "self_reported", 1)),
        ]
        self.assertEqual(naive_profiles(fragments)[0].effective_risk,
                         RISK_LEVELS["aggressive"])
        self.assertEqual(profile_of(fragments)[0].effective_risk,
                         RISK_LEVELS["conservative"])


class BenchmarkTests(unittest.TestCase):
    def test_benchmark_seed42_invariants(self):
        result = run_benchmark(seed=42, n_investors=600)
        self.assertEqual(result["ratchet"]["suitability_violations"], 0)
        self.assertEqual(result["ratchet"]["false_merge_profiles"], 0)
        self.assertEqual(result["ratchet"]["promotion_precision"], 1.0)
        self.assertGreater(result["naive"]["suitability_violations"], 500)
        self.assertGreater(result["naive"]["false_merge_profiles"], 100)
        # The ratchet keeps almost all legitimate members, and strictly
        # more than freezing risk at the minimum ever observed.
        self.assertGreater(result["ratchet"]["legitimate_recall"], 0.94)
        self.assertGreater(result["ratchet"]["legitimate_recall"],
                           result["freeze_min"]["legitimate_recall"])
        self.assertEqual(result["freeze_min"]["suitability_violations"], 0)

    def test_benchmark_second_seed_invariants(self):
        result = run_benchmark(seed=7, n_investors=1000)
        self.assertEqual(result["ratchet"]["suitability_violations"], 0)
        self.assertEqual(result["ratchet"]["false_merge_profiles"], 0)
        self.assertGreater(result["naive"]["suitability_violations"], 1000)
        self.assertGreater(result["ratchet"]["legitimate_recall"],
                           result["freeze_min"]["legitimate_recall"])

    def test_generator_truth_is_self_consistent(self):
        fragments, truth, people = generate_investors(seed=11, n_investors=50)
        self.assertEqual(len(people), 50)
        self.assertTrue(all(t is None or t in people for t in truth.values()))
        for fragment in fragments:
            validate_fragment(fragment)
        # Every investor has at least one truly suitable product or a
        # recorded reason (consent/horizon) — sanity, not a tautology:
        eligible_somewhere = sum(
            any(truly_eligible(person, p) for p in PRODUCTS.values())
            for person in people.values())
        self.assertGreater(eligible_somewhere, 25)


if __name__ == "__main__":
    unittest.main()
