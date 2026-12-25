# Point-in-Time Replay Audit

`arf-replay` audits snapshot revision visibility, rank stability, and the
forward-return association of ARF factors. It is a historical diagnostics
tool, not a portfolio backtest or a promise of future returns.

## Point-in-time rules

- For each snapshot date, by default only revisions whose `fetched_at` date is
  on or before the replay cutoff (`--as-of`) are visible (accommodating
  next-day batch runs). Pass `--strict-pit` to restrict each `snapshot_date` to
  revisions published on or before that `snapshot_date` itself, preventing
  restatement lookahead in strict IC research. Legacy rows with no `fetched_at`
  remain visible because their original publication time is unknown.
- A re-run uses the latest **whole** revision visible by the cutoff; it never
  merges individual tickers from multiple revisions.
- Forecast reruns are preserved in `forecast_revisions` and filtered by
  `created_at` during replay. A legacy `forecasts` table is backfilled as
  revision 1 when the new ledger is initialized; earlier overwritten forecast
  values cannot be recovered.
- Rank stability and forward IC are calculated within each `(leg, cohort)`.
  Only scored US and China legs are included; Europe-reference and Pre-IPO
  entries are excluded. The default includes only the core cohort.
  `--min-common` applies to each separate group; groups below the minimum are
  omitted.
- Forward returns use the last available positive close on or before the
  snapshot date as the start price and the first available positive close on or
  after the target horizon as the realized close. Tickers without a close on or
  before the snapshot date are excluded. Both closes must be on or before
  `--as-of`; if realized prices are not yet available by that date, the result
  is omitted rather than filled with a later close.
- Horizons are calendar days, and the realized close is the first trading
  close on or after the target date.

## Run

```bash
arf-replay \
  --as-of 2026-12-24 \
  --db data/arf.db \
  --output reports/replay \
  --horizons 30 90 365 \
  --min-common 10 \
  --strict-pit
```

The JSON report includes snapshot/revision counts, adjacent-date factor-rank
correlations, and forward Spearman ICs with sample counts. CSVs contain the
stability and forward-performance rows. Constant-valued factors or return
samples produce a null IC.

The audit does not claim that cross-sectional correlations establish
causation. Historical snapshots may have incomplete coverage, price histories
may be missing, and adjacent snapshots can share most of their observations;
interpret sample size and overlapping windows accordingly.
