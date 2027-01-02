---
name: vertical-diligence
description: Run headless 10-criterion vertical diligence using the 48-Hour Red-Flag Wrapper Audit (wrapper_red_flag_audit) or AI Biopharma Wet-Lab Diligence (ai_biopharma_wetlab_diligence) scorecards. Stage deterministic Go/Conditional/No-Go scoring via arf-diligence plan, highlight critical vetoes, and persist via arf-diligence apply only after human approval.
---

# Vertical Diligence Playbook (48-Hour Wrapper Audit & Wet-Lab Scorecard)

Execute deterministic 10-criterion Go / Conditional / No-Go diligence on Layer 5 software applications or AI-biopharma wet-lab assets via the `arf-diligence` 5-stage `WriteGate`.

## Step 1 — Inspect Validated 10-Criterion Scorecard Rubric

```bash
python -m arf.diligence_cli list --skills config/skills --format json
```

*(Console alias: `arf-diligence list`; or `arf-mcp` `list_diligence_scorecards` and `get_diligence_assessments`.)*

Select the domain scorecard (`config/skills/*.yaml`, weights sum to `1.00`):
- **`wrapper_red_flag_audit`** (*48-Hour Red-Flag Wrapper Audit*): `frontier_2x_survival` (15%), `proprietary_data_flywheel` (14%), `outside_model_guardrails` (12%), `unit_economics_surplus` (12%), `eval_regression_discipline` (10%), `compliance_residency` (10%), `workflow_lock_in` (8%), `multi_model_portability` (7%), `distribution_pricing_power` (6%), `team_production_proof` (6%).
- **`ai_biopharma_wetlab_diligence`** (*AI Biopharma Wet-Lab Diligence*): `target_validation` (15%), `assay_quality` (12%), `in_vitro_potency` (12%), `selectivity` (10%), `pk_pd` (10%), `toxicology` (10%), `translational_model` (8%), `differentiation` (8%), `execution_evidence` (8%), `cmc_scalability` (7%).

## Step 2 — Pull ARF 2.0 Quantitative Context (Listed Targets)

For listed targets (e.g., `PLTR`, `688111.SH`, `RXRX`, `2228.HK`, `1801.HK`), query read-only `arf-mcp` tools before scoring:
- `get_arf_snapshot(ticker="<TICKER>", detail="summary")` — anchor `ARF`, `decile`, `e_score`, `v_score`, `roe`, and `ps_ratio`.
- `screen_solvency_and_froth(include_froth=True, include_solvency=True)` — surface active `Froth` or 2-of-3 `S-Flag` solvency triggers.

## Step 3 — Gather Primary Evidence with Domain Citations

Score all 10 criteria (`0.0–10.0`) using verifiable primary evidence:
- **Wrapper Audit:** Technical architecture docs, inference margin disclosures, golden-set CI evals, PIPL/PDPA/21 CFR Part 11 isolation proofs, and live enterprise SLA deployments.
- **Wet-Lab Diligence:** Human genetic/orthogonal validation, assay reproducibility & controls, `IC50`/`EC50` potency, counter-screen selectivity, PK/PD dose bridge, and GLP toxicology.
- Every criterion note in `notes.json` **must cite its primary source/domain** (filings, clinicaltrials.gov, peer-reviewed preprints, technical docs) — never score from promotional pitch decks alone.

## Step 4 — Stage Deterministic Assessment via `arf-diligence plan`

Never calculate weighted scores or verdicts in LLM prose. Write `<slug>_scores.json` and `<slug>_notes.json` to `data/proposals/` and run:

```bash
python -m arf.diligence_cli plan \
  --scorecard wrapper_red_flag_audit \
  --target "<Target Name>" \
  --ticker <TICKER> \
  --scores '@data/proposals/<slug>_scores.json' \
  --notes '@data/proposals/<slug>_notes.json' \
  --summary "Concise moat, evidence quality, and key risk verdict" \
  --db data/arf.db \
  --out data/proposals/<slug>.dd.json
```

`arf-diligence plan` emits `.dd.json` (with SHA-256 digest + `quant_context`) and `.dd.md` without mutating `data/arf.db`, enforcing `arf/diligence.py` deterministic gates:
- **Critical Veto (`⚠️ VETO`):** Any criterion with `weight >= 12%` (`0.12`) scored `<= 3.0 / 10`.
- **`NO_GO`:** `weighted_score < 5.5` **OR** `>= 2` critical vetoes.
- **`CONDITIONAL`:** `weighted_score` `5.50–7.49` **OR** `1` critical veto.
- **`GO`:** `weighted_score >= 7.5` **AND** `0` critical vetoes.

## Step 5 — Human Review & Approved Archive Commit (`WriteGate` Stage 5)

Present `data/proposals/<slug>.dd.md` to the CIO/analyst, explicitly calling out every `weight >= 12%` & `score <= 3.0` critical veto and any missing primary data.

**HARD APPROVAL GATE:** Wait for explicit human approval in chat before persisting to DuckDB `diligence_assessments` and syncing GCS:

```bash
python -m arf.diligence_cli apply data/proposals/<slug>.dd.json --db data/arf.db --upload-gcs
```
