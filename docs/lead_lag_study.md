# Customer CapEx to Supplier Revision Study

The `arf-lead-lag` command tests whether disclosed customer CapEx changes are
associated with later supplier EPS-consensus revisions. It is an empirical
correlation study, not a causal claim or a trading signal.

## Input event file

Provide a CSV with one sourced observation per customer CapEx announcement:

| Column | Required | Meaning |
| --- | --- | --- |
| `customer_ticker` | Yes | Customer ticker, normalized to uppercase |
| `event_date` | Yes | Public announcement date (`YYYY-MM-DD`) |
| `capex_change_pct` | Yes | Expected CapEx change as a decimal (`0.15` = +15%, `-0.10` = -10%) |
| `source` | Yes | Filing, earnings-call transcript, or other auditable source identifier |
| `notes` | No | Optional context; not used in the calculation |

Events should describe a quantified change in planned CapEx, not an absolute
CapEx amount. Keep the underlying cited source alongside the CSV in the
research workflow; the exporter preserves the source identifier in each
observation.

## Measurement

For each event and supplier linked through `supply_chain_links`, the study:

1. Finds the latest EPS estimate snapshot strictly before the event date for
   each institution; same-day snapshots are excluded because date-only data
   cannot establish whether they preceded the announcement.
2. Finds that same institution's latest estimate in the configured post-event
   lag window (30–60 calendar days by default).
3. Computes the supplier EPS revision as `(follow-up - baseline) / abs(baseline)`.
   Non-positive baselines and unmatched institutions are excluded.
4. Computes Spearman rank correlation between customer CapEx change and
   supplier EPS revision, both unweighted and weighted by the mapped
   supplier-revenue share.

Only research-report rows with `as_of_date <= --as-of` are visible. A study
requires at least five event-supplier observations by default; below that
threshold, IC fields remain null rather than suggesting precision. A missing
or sparse history is not interpreted as zero revision.

## Run

```bash
arf-lead-lag \
  --events research/customer_capex_events.csv \
  --as-of 2026-12-24 \
  --db data/arf.db \
  --output reports/lead_lag
```

The command writes a JSON summary and a row-level CSV. Configure lag bounds
and minimum sample size with `--min-lag`, `--max-lag`, and `--min-samples`.
Results depend on event coverage, supply-chain mapping quality, analyst
estimate coverage, and consensus-source composition; report sample counts and
the input event sources with any interpretation.
