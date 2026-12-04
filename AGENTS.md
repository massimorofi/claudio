# Executor guidance

## Telemetry assertions: derive expected values from source quantities

When asserting on telemetry values (ratios, rates, totals, averages) in tests,
the expected value MUST be computed from the same source quantities the
implementation uses, never hand-typed as a rounded decimal.

Rule:

- Write the expected value as an expression over the original inputs, wrapped
  in `pytest.approx` (with an explicit tolerance if the implementation rounds).
- Do not copy a rounded constant (e.g. `0.5417`) out of the implementation or
  a previous test run; rounded constants silently drift when the source
  quantities change and hide off-by-rounding defects.

Example — cache hit ratio for 650 cached / 1200 prompt tokens:

```python
# Wrong: hand-typed rounded decimal
assert acc.usage_totals("r1")["cache_hit_ratio"] == pytest.approx(0.5417, abs=1e-4)

# Right: derived from the same source quantities the implementation uses
cached, prompt = 650, 1200
acc.record_llm_call(LlmCallRecord(..., input_tokens=prompt, cached_input_tokens=cached))
assert acc.usage_totals("r1")["cache_hit_ratio"] == pytest.approx(cached / prompt, abs=1e-4)
```

Here `pytest.approx(650/1200)` makes the assertion self-documenting: the
source quantities (650 cached / 1200 prompt tokens) appear in the test, and
the expected value is derived from them rather than rounded by hand.
