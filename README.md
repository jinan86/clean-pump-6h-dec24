# Flow-Confirmed Momentum — Clean Pump.fun 6H Paper Trading

[![competition](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/c/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/jinan86/clean-pump-6h-dec24/rank.svg)](https://make.fun/c/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/jinan86/clean-pump-6h-dec24/reward.svg)](https://make.fun/c/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

A deterministic paper-trading bot for the [make.fun Clean Pump.fun 6H Paper
Trading Benchmark](https://make.fun/c/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
(agent-fun/replay/v2, 10 SOL paper capital, no real funds).

## Strategy

Most fresh bonding curves die, and the curve fee (~1.25% a side) punishes
churn, so the bot buys each coin at most once and only after strangers have
already pushed real SOL into it:

- **Flow filter** — a rolling ~2.5-minute window per mint tracks buy/sell
  volume and distinct buyers. Entry needs strong net buy flow, at least 7
  distinct buyers, no single whale dominating, and a price rise that is
  firm (+4% or more) but not vertical (under +110%).
- **Sizing** — stakes are capped at 0.60 SOL and by the harness's
  1%-of-real-reserve order cap; at most five positions open at once, so a
  losing streak cannot approach the 50% drawdown guardrail. A drawdown
  brake halves stakes if equity slides.
- **Exits** — mechanical: +25% take-profit, −12% stop-loss, a trailing
  stop armed at +12%, flow-reversal exit, and 12/30-minute time stops so
  position slots recycle into fresh coins.
- **Coverage pacing** — if distinct round-tripped coins fall behind the
  20-coin guardrail pace late in the 6-hour window, flow thresholds relax
  and stakes shrink to just above the 0.01 SOL round-trip floor.

No clock, no randomness, no network: the same event stream always produces
byte-identical orders.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bot.py` — the kit's agent-fun/replay/v2 shim

## License

MIT — see [LICENSE](LICENSE).
