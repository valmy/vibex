"""Evaluation harness for VibeX trading decisions.

This package is deliberately dependency-free (standard library only). It can be
run from any Python 3.10+ environment without installing the FastAPI app, which
matters because evaluation must remain reproducible on a machine that has no
exchange credentials and no OpenRouter key.

Modules:
    data     - candles, CSV loading, synthetic market generator, visible-window features
    costs    - DEX cost model (fees, slippage, impact, funding, gas)
    split    - purged walk-forward folds
    metrics  - performance and calibration statistics
    engine   - event-driven simulator with no look-ahead
"""
