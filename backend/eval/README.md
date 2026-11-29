# VibeX evaluation harness

A dependency-free, causal backtester for LLM trading decisions. It answers one
question: **is the decision layer better than a dumb baseline after DEX costs?**

Located in `backend/eval/`. Run from `backend/`.

## Why it exists

`vibex` has decision validation, circuit breakers, A/B testing and performance
tracking — but no counterfactual. `backend/tests/e2e/test_decision_accuracy_regression.py`
is the only test that claims to check historical accuracy, and it is skipped
(twice, in fact). A decision that is well-formed and well-logged can still be
unprofitable, and nothing in the current system measures that.

This harness adds the missing loop:

1. **Causal snapshots** — a decision at bar `t` receives only `candles[:t+1]`.
   Enforced by `Snapshot`; there is no API to obtain future bars.
2. **Next-open fills** — the signal computed at bar `t`'s close fills at bar
   `t+1`'s open. Tested explicitly.
3. **Purged walk-forward** — test blocks are separated by `horizon` bars of
   purge and `horizon` bars of embargo. Tested explicitly.
4. **DEX costs** — taker fee, half-spread, square-root impact, per-bar funding,
   gas per fill, isolated-margin liquidation. All parameters are yours to set.
5. **Baselines and a null test** — buy-and-hold with the same costs, plus an
   optional permutation test that shuffles direction labels.

## Quick start

```bash
cd backend

# Wiring smoke test - synthetic data, no credentials, no network:
python -m eval.run_eval --strategy sma_cross --data synthetic --bars 900 \
  --folds 3 --horizon 12 --permutations 50 --out /tmp/vibex-eval

# Against your own OHLCV (columns: time,open,high,low,close,volume[,funding_rate]):
python -m eval.run_eval --strategy buy_hold --data csv \
  --candles /path/btcusdt-1h.csv --timeframe 1h --folds 4

# Replay what the LLM actually decided:
python -m eval.run_eval --strategy recorded --data csv \
  --candles /path/btcusdt-1h.csv --decisions /path/decisions.jsonl
```

`--out DIR` writes `report.json`. `report.json` contains: fold geometry,
per-fold metrics, pooled metrics, a representative equity summary, confidence
calibration buckets, and the permutation result when requested.

## Recording decisions for replay

Export one JSON object per decision to a JSONL file. Both the DB shape and the
canonical schema shape are accepted:

```json
{"timestamp":"2026-01-03T05:00:00+00:00","asset_decisions":[
  {"asset":"BTCUSDT","action":"buy","allocation_usd":250,
   "leverage":2,"confidence":73,"tp_price":110,"sl_price":95,
   "rationale":"..."}
]}
```

`action` accepts `buy`, `sell`, `hold`, `close_position`, `adjust_position`.
The last two are treated as flat for now. `allocation_usd` is margin in dollars;
use `allocation_pct` (0-1) if you prefer a fraction of capital.

At replay time the harness looks up the **last decision at or before** each
candle close. A decision written to the DB after the fact cannot leak backwards.

## Reading the output

- **`pooled_sharpe`** is the honest headline: it concatenates per-fold bar
  returns, with capital reset at each fold. Do not read the per-fold
  `cagr_pct`/`sharpe` as forecasts — annualising a 200-hour window produces
  absurd numbers like 265% CAGR from a 3% move. Use per-fold **total return**
  and **max drawdown**.
- **`excess_return_pct`** is against buy-and-hold paying the same fee and
  slippage. A positive number is the only number that matters.
- **`confidence_buckets`** is calibration. If 80-100 confidence trades do not
  have a higher hit rate than 40-59, the LLM's confidence is decoration.
- **`confidence_brier`** is the squared error of stated confidence against the
  realised win flag. Lower is better; 0.25 is what a coin flip scores.
- **`empirical_p_one_sided`** from the permutation test: the fraction of
  shuffled-label runs with a Sharpe at least as high as the observed one.
  Above ~0.05, treat the edge as noise.

## Modeling assumptions you must replace

These are defaults, **not** facts about AsterDEX or any other venue:

| Parameter | Default | Replace with |
|---|---|---|
| `taker_fee_bps` | 4.0 | your actual fee tier |
| `base_slippage_bps` | 2.0 | measured half-spread |
| `impact_coeff` | 0.01 | your measured market impact |
| `funding_every_bars` | 8 | the venue's funding interval |
| `gas_usd_per_fill` | 0.0 | on-chain settlement cost if not gasless |
| `max_hold_bars` | 24 | your intended holding period |

Funding rate is read from the `funding_rate` column when present. Longs pay it,
shorts receive it. Liquidation uses the isolated-margin approximation
`1/leverage - maintenance_margin_rate` and caps loss at posted margin. When
both TP and SL are touched in one candle, SL is assumed to hit first.

## Known limitations

- Single symbol per run. Multi-asset portfolio effects are not modeled.
- One position at a time; new entries are ignored while a position is open.
- No order-book depth, no MEV/sandwich modeling, no partial fills.
- Synthetic data is a wiring test, not evidence. It is deterministic and
  regimes are chosen by the author of this file.
- The harness evaluates *decisions*, not the FastAPI/DB/execution stack.

## Tests

```bash
cd backend && python3 -m unittest tests.unit.test_eval_harness -v
```

11 tests cover purge/embargo geometry, causal snapshots, next-open fills,
PnL arithmetic, cost drag, liquidation caps, the VibeX decision adapter,
determinism, and the permutation test.
