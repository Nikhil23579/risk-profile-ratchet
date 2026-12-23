# risk-profile-ratchet

Profile unification has a failure mode that "merge the fragments, take
the newest attributes" demos never show: **the merge loses the one
attribute that was supposed to constrain activation.** An investor's
brokerage, retirement, advisory, and web/app fragments unify into one
profile; the merge policy is last-write-wins, so the *newest* fragment
wins — and the newest fragment is usually a web session: a self-reported
quiz answer, or inferred interest from browsing leveraged-ETF pages. A
conservative investor whose verified KYC assessment says "conservative"
silently becomes "aggressive" in the unified profile. A spouse's
aggressive profile bleeds across a shared household email and tablet. A
self-attested or expired "accredited" flag is trusted as verified. Then
the next journey promotes a leveraged or private-placement product to
someone it is unsuitable for. This project builds the guardrail: a
ratchet that lets risk tolerance move up only on a fresh verified
reassessment, while every weaker signal can only hold it down.

**This is not Adobe software.** It makes no Adobe API calls and uses no
employer, customer, or financial data. It is a local, stdlib-only model
of the concepts an Adobe Experience Platform / Real-Time CDP / Adobe
Journey Optimizer consultant designs around (profile fragments, identity
namespaces, merge policies, audience segmentation, journey entry
gates), narrowed to this one failure mode, on synthetic seeded data.
The suitability rules are explicit synthetic stand-ins, not real
regulation.

## Why this exists

Under-merging wastes marketing spend. Overwriting a risk profile is
worse: it manufactures suitability violations at activation time, and
every downstream audience, journey, and offer inherits the error. The
interesting design question is not "how do fragments merge?" but "which
signals are allowed to *raise* a constraining attribute, what happens
when verified records disagree, and does activation re-check the gate
or trust whatever survived the merge?"

## Run it

```bash
python3 risk_profile_ratchet.py --demo        # Maya/Dev household walkthrough
python3 risk_profile_ratchet.py --benchmark   # seeded benchmark vs two baselines
python3 risk_profile_ratchet.py --file sample_fragments.json
python3 -m unittest test_risk_profile_ratchet -v   # 35 tests, stdlib only
```

No dependencies, no network, no API key. Python 3.10+.

## How the ratchet works

- **Risk only moves up on verified reassessment.** Every risk value
  carries a basis: `verified_assessment`, `verified_reassessment`,
  `self_reported`, or `inferred`. A documented reassessment supersedes
  older verified assessments, so a legitimate move from conservative to
  growth is preserved. Self-reported and inferred risk can never raise
  the ceiling — a web quiz or a browsing model does not outrank KYC.
- **Weaker signals ratchet down, never up.** If the investor
  self-reports *lower* risk than the verified record, the ceiling drops
  immediately and is flagged for review: the person just told you they
  got more cautious. Conflicting verified assessments with no
  reassessment resolve to the most conservative value, flagged, never
  to the newest or highest.
- **Stale or missing paperwork constrains, not frees.** A verified
  assessment older than the synthetic 24-month freshness rule caps
  promotion at "moderate" until refreshed; no verified assessment at
  all means "conservative" for promotion purposes. Unknown is treated
  as constrained.
- **Accredited means verified and unexpired.** Self-attested and
  expired (synthetic 12-month recheck) accredited flags are recorded
  and explained, but they do not open the private-placement gate.
- **Identity guardrails.** Customer id is strong; email/phone are
  medium (sometimes a household); ECID is weak (a shared tablet).
  Distinct customer ids never merge through a shared household email,
  phone, or ECID — including transitive chains where no single identity
  looks contested. Contested identities merge nobody, anonymous
  shared-device activity is quarantined, and every refused merge is
  recorded with its reason.
- **Most-constrained reading everywhere.** Shortest horizon wins, any
  high liquidity need wins, an opt-out anywhere beats a web default
  opt-in, and silence is not consent.
- **Defense in depth at activation.** Segment membership is re-checked
  against the product at gate time — risk ceiling, accredited status,
  horizon, liquidity, eligible account type (synthetic rule: no
  leveraged/options promo into retirement accounts), marketing consent
  — and every exclusion returns machine-readable reason codes, so a
  journey exclusion is explainable rather than a silent drop.

The synthetic product catalog: `treasury_ladder` (conservative+),
`balanced_fund` (moderate+, 2y horizon), `growth_equity_etf` (growth+,
5y), `leveraged_options_promo` (aggressive, 5y, brokerage/advisory
only), `private_placement` (growth+, verified accredited, 7y, illiquid).

## Measured against two baselines

Seeded synthetic benchmark (`--benchmark`, seed 42): 600 investors
planted as 2,335 brokerage/retirement/advisory/web fragments. ~40% are
paired into households sharing an email and tablet; web fragments carry
newer, often inflated self-reported/inferred risk; subsets get a
legitimate verified reassessment upward, a stale verified assessment, a
self-report downward, and accredited paperwork that is verified-fresh,
self-attested only, or expired. A promotion counts per owner × product,
so promoting a merged spouse profile to a leveraged product counts once
for the aggressive spouse (suitable) and once for the conservative
spouse (a violation). "Legitimate members preserved" counts truly
suitable owner × product pairs (planted truth, paperwork aside) that
the system actually promoted — so withholding someone whose paperwork
lagged reality costs recall, honestly.

| Metric | Ratchet | Naive transitive + last-write-wins | Freeze-min (never raise risk) |
| --- | ---: | ---: | ---: |
| Profiles produced | 691 (600 investors + 60 shared-device + 31 orphan) | 457 | 691 |
| **False-merge profiles (≥2 investors)** | **0** | **174** | **0** |
| Investors collapsed into someone else | **0** | 348 of 600 | 0 |
| **Suitability violations (owner × product)** | **0** | **1,324** | **0** |
| Promoted owner × product pairs | 1,035 | 2,387 | 984 |
| Promotion precision | 1.000 | 0.445 | 1.000 |
| Legitimate members preserved | 1,035/1,083 | 1,063/1,083 | 984/1,083 |
| Legitimate recall | 0.956 | 0.982 | 0.909 |

Naive violations by product: treasury ladder 47 (consent/horizon never
re-checked), balanced fund 223, growth ETF 338, leveraged/options 315,
private placement 401; the ratchet is 0 on every product. The two
baselines fail in opposite directions, which is the point: naive
last-write-wins preserves slightly more legitimate members (0.982 vs
0.956 recall) by promoting nearly everyone to nearly everything —
1,324 of its 2,387 promotions are unsuitable — while freezing risk at
the minimum ever observed is safe but permanently locks out investors
who legitimately reassessed upward (0.909 recall). The ratchet's recall
gap is the honest cost of the guardrail: stale assessments capped until
refreshed, accredited paperwork lagging reality, and self-reported
de-risking taken at face value. In this run it blocked 294 merges
(174 contested household identities, 60 shared devices) and flagged
profiles for review with reasons such as
`self_reported_uplift_ignored_unverified` (107 profiles),
`inferred_uplift_ignored` (252), and
`stale_verified_assessment_capped_until_refreshed` (67). Reproduce with
`python3 risk_profile_ratchet.py --benchmark`; a second seed
(`--seed 7 --investors 1000`, 3,939 fragments) also gives 0 violations
and 0 false merges vs 2,325 naive violations, at 0.956 legitimate
recall vs 0.898 freeze-min.

## Architecture

```
fragments (kyc / brokerage / retirement / advisory / web / mobile)
        │ validate + normalize identities
        ▼
identity resolution ── customer > email/phone > ECID, strongest first
        │              contested household identities merge nobody
        │              distinct customer ids never merge (incl. transitive)
        │              shared tablet ECID quarantines anonymous activity
        ▼
suitability derivation (the ratchet)
        │   risk ceiling: fresh verified only; reassessment supersedes;
        │   conflicts → most conservative; stale → capped; none → conservative
        │   self-report down ratchets down; self/inferred up ignored + flagged
        │   accredited: verified + unexpired only
        │   horizon min · liquidity any-high · consent opt-out-wins
        ▼
activation gate per product ──▶ eligible segment
                            └──▶ excluded, with reason codes
```

Single file, `risk_profile_ratchet.py`; tests in
`test_risk_profile_ratchet.py` (35 tests: schema, ratchet up/down rules,
stale/missing assessments, accredited expiry, spouse separation,
transitive-chain blocking, quarantine, gate reason codes, naive-baseline
failure reproduction, determinism, benchmark invariants on two seeds).

## Limits — say this in an interview

This is a local model of merge-policy and segmentation *concepts*, not
Adobe Experience Platform, Real-Time CDP, or Journey Optimizer: no
Adobe API, no XDM schema registry, no streaming ingestion, no profile
store at scale, and every record is synthetic. The suitability rules —
risk ordinals, 24-month assessment freshness, 12-month accredited
recheck, account-type restrictions — are invented stand-ins, not FINRA,
SEC, or any firm's actual suitability policy, and nothing here is
financial or compliance advice. The planted truth also matches the
policy's assumptions: verified assessments never overstate an investor's
true risk unless a de-risking signal exists, so 0 violations says the
guard implements its own rules correctly, not that real data is this
clean. Real deployments face harder calls this model simplifies: risk
tolerance genuinely changes without a documented reassessment (the
ratchet then withholds legitimate offers until paperwork catches up —
visible in the 0.956 recall), joint accounts and authorized traders
legitimately span two people, householding rules in wealth management
sometimes *want* the household view for service while forbidding it for
promotion, probabilistic identity matching and namespace governance
decide which identities may link profiles at all, and unmerging an
already-collapsed profile in a real profile store is far harder than
refusing the merge up front. What the project does show is the design
stance: constraining attributes need asymmetric merge policies — hard
to raise, easy to lower, explicit about provenance and expiry — and
activation should re-check suitability at the gate instead of trusting
whatever value survived unification.

## Skills this shows

Adobe Experience Platform concepts (profile fragments, identity
namespaces and graph design, merge policies), Real-Time CDP audience
segmentation, Journey Optimizer entry-gate design, consent and
suitability-risk reasoning, Python, unit testing, and benchmarking
against planted ground truth with two baselines. All are on the author's
resume; no employer data, systems, or proprietary configuration are
used here.
