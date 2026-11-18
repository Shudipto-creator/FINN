# Research Proposal — Updatable DEPIR from Quadratic Residuosity

**Working title:** *Updatable Doubly-Efficient PIR from Quadratic Residuosity: First Non-Lattice Implementation and an Append-Only Optimization*

Date: 2026-11-10 · Novelty claims verified by web search this date (all citations below are real; items marked `[verify]` need a final check before submission).

---

## 1. Direct answer: is it "more safe, fast and accurate"?

Compared to (a) lattice-based DEPIR, (b) a plain linear scan / existing banking stack:

| Axis | QR-based DEPIR (Lee 2026/2034) | Blunt verdict |
|---|---|---|
| **Safe** | Privacy is computational under the quadratic-residuosity assumption (Legendre-symbol pseudorandomness, Corrigan-Gibbs & Wu, TCC 2025). Requires an honestly generated CRS. Unkeyed — any client can query. | **Differently safe, not more safe.** QR is classical (factoring-based) → Shor's algorithm breaks it → **not post-quantum**; lattice (RLWE/LWE) is plausibly PQ. QR's advantage: an older, simpler assumption family (Goldwasser–Micali 1982) with less cryptanalytic surprise risk. Privacy guarantee is asymptotic, not information-theoretic. |
| **Fast** | Query answer time o(n/log n) — "barely" sublinear. Preprocessing cost (1/ε)^{O(1/ε)} · Õ(λ^{1+1/ε} · n^{1+ε/2}) (Theorem 4.3 of the paper). No benchmarks exist (no implementation exists). | **Only asymptotically faster, and unproven concretely.** At this project's data sizes (thousands of records) a linear scan always wins. Speed claims would be a bluff until an implementation measures them. |
| **Accurate** | Correctness is exact: Pr[Fin(h,r) = DB[i]] = 1, no error terms. | **Equal, not better.** Every correct PIR is exact. "Accuracy" is not a differentiator here. |

Bottom line: nobody can honestly sell this as "more safe, fast and accurate". Its real value is **assumption diversity** (the only DEPIR from a non-lattice foundation) and its **new data structure** (sublinear modular reduction under a fresh per-query modulus).

---

## 2. Verified novelty landscape (searched 2026-11-10)

| What | Status | Source |
|---|---|---|
| First DEPIR (RingLWE), **including updates**: generic upgrade of any basic DEPIR to *updatable* DEPIR via hierarchical ORAM-style levels, update time O(N^ε) | **EXISTS** | Lin–Mook– Wichs, *Doubly Efficient PIR and Fully Homomorphic RAM Computation from Ring LWE*, STOC 2023 (Best Paper), DOI 10.1145/3564246.3585175; ePrint 2022/1703 (§ on updatable DEPIR) |
| Barely-DEPIR from LWE (CRS model), o(n/log n) | EXISTS | Lee, CRYPTO 2026 (per 2026/2034 abstract) |
| **DEPIR from quadratic residuosity** + fast per-query-modulus reduction data structure | EXISTS (Sept 2026, preprint) | Keewoo Lee, ePrint 2026/2034 |
| **Implementation of DEPIR** (optimized LMW/RingLWE; batch queries beat SOTA) | EXISTS | Okada–Player–Pohmann–Weinert, *Towards Practical Doubly-Efficient PIR*, ePrint 2023/1510 |
| **Implementation of the QR-based scheme** | **NOT FOUND** | No implementation of 2026/2034 found in any search |
| **Updatable/incremental instantiation of the QR-based DEPIR** (LMW's transform applied + specialized for append-only) | **NOT FOUND** | LMW's transform is generic ("any basic DEPIR"), but nobody has instantiated it on the QR scheme or shown the append-only specialization |
| Incremental preprocessing for *other* PIR families (client-hint OO-PIR; SimplePIR family) | EXISTS — different model | Ma et al., *Incremental Offline/Online PIR*, USENIX Sec 2022; iSimplePIR, ePrint 2026/030 |
| Barrier results (black-box crypto useless for SK-DEPIR; attack on BIPW toy conjecture) | EXISTS | Mook seminar 2025 [verify exact paper]; Boyle–Holmgren–Ma–Weiss, *On the Security of Doubly Efficient PIR* |

**Claims a reviewer will accept:** "first implementation of a non-lattice DEPIR", "first updatable instantiation of the QR-based scheme, with an append-only specialization".
**Claims that would be desk-reject lies:** "first updatable DEPIR" (LMW23 has it), "first DEPIR implementation" (2023/1510 has it), "faster/safer than lattice DEPIR" (unmeasured / wrong axis).

---

## 3. The idea (recommended)

Build the missing pieces around Lee's QR-DEPIR, with three contributions only:

1. **First non-lattice DEPIR implementation.** Implement Figure 1 of ePrint 2026/2034 (Setup/Prep/Query/Answer/Extract) including the Theorem 3.2 modular-reduction data structure and Williams-style matrix-vector preprocessing. Concrete parameter selection: Blum primes p,q ≡ 3 (mod 4), CRS vector length, ε tradeoff. Benchmarks vs (a) linear scan, (b) the RingLWE implementation of ePrint 2023/1510 at matched security.
2. **Append-only updatable specialization.** Instantiate LMW's generic updatable transform on the QR scheme (multi-level hierarchy, fresh CRS per level), then prove that for **append-only** growth the ORAM-style location-independent update machinery can be simplified — an append's position is determined by the public counter, so no index-hiding shuffle is needed; only query-oblivious level addressing is. Result: leaner scheme, amortized per-append preprocessing cost Õ(poly(λ)) instead of full rebuild; correctness + privacy proofs under QR.
3. **Ledger case study + honest limits.** Private record/balance lookup over an append-only payment ledger (transaction log / hash-chained audit of the CASHFLOW project as the workload). Crossover analysis: at what n and query rate does DEPIR beat scanning. Explicit limits section: not post-quantum, asymptotic privacy, CRS trust, large preprocessing, unkeyed access.

Why this is publishable as a paper/thesis chapter: the construction is 2 months old and unimplemented; the updatable instantiation and append-only specialization do not exist; the evaluation is concrete and honest. Target: IACR ePrint + applied-crypto venue (ACNS / FC workshop / CiE) or a strong master's thesis. **Not** a STOC/CRYPTO theory claim.

## 4. Risks and reversal conditions

- **Risk: "instantiating a generic transform is trivial."** Reversal: lead with contributions 1 and 3; contribution 2 becomes a section, not the headline.
- **Risk: someone publishes a QR-DEPIR implementation first** (the author is at the Ethereum Foundation and application-minded — a 2026 sharded-PIR-for-Ethereum design exists with Atiia). Reversal: pivot to the append-only specialization + comparative evaluation as the core.
- **Risk: proofs of the specialization stall** (query-oblivious addressing across levels under fresh CRS per level). Reversal: ship implementation + concrete analysis as a shorter paper.
- **Risk: preprocessing cost means no crossover at realistic n** (likely!). Not fatal — a rigorous "here is exactly where it does and does not pay" paper is itself a contribution, as long as it is stated up front.

## 5. Paper skeleton

1. Introduction (PIR → DEPIR → why non-lattice → why growing DBs) · 2. Preliminaries (QR, Legendre PRF-ness, Williams mat-vec, LMW updatable DEPIR) · 3. The QR-DEPIR scheme (exposition of 2026/2034) · 4. Append-only updatable QR-DEPIR (construction + proofs) · 5. Implementation (parameters, engineering) · 6. Evaluation (vs scan, vs 2023/1510, ledger workload, crossover) · 7. Limits & conclusion.

## 6. Next steps (execution order)

1. Read ePrint 2026/2034 in full (Figure 1, Theorem 3.2, Theorem 4.3) + ePrint 2022/1703 updatable section + 2023/1510 optimizations.
2. Final novelty sweep (Google Scholar "cited by" of 2026/2034; ePrint search) — 30 min, closes the `[verify]` items.
3. Prototype: QR-DEPIR core in Python, correctness tests, then the modular-reduction structure.
4. Updatable specialization design note + proofs.
5. Benchmarks + ledger case study; write paper (academic-paper-writing pipeline, quality gate ≥95).
