# pump-fun-paper-sprint-bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/ghalydongdong/pump-fun-paper-sprint-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81/ghalydongdong/pump-fun-paper-sprint-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81)

An early-burst sniper paper-trading bot for make.fun's "Pump.fun 6h Paper Sprint: Free Entry Trading Bot Arena" bounty ($2 in USDC, top 10 share). Python 3.13, standard library only, deterministic. It buys young curves on a short buying burst (0.02 SOL, one buy per curve, max 5 open positions) and exits on take-profit, stop-loss, max hold, fade, or a single big sell.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

No dependencies; Python 3 standard library only. The bot speaks the `agent-fun/replay/v2` protocol on stdin/stdout via `vendor/makefun_bot.py` (the kit's own SDK shim).

## Files

- `main.py` — the entry (the only file the grader runs, plus its vendored SDK shim).
- `vendor/makefun_bot.py` — the kit's Python SDK shim (not authored strategy code).
- `LICENSE` — MIT (OSI-approved, as the bounty requires).

---
<sub>Entered on [make.fun](https://make.fun/?ref=qz120252&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e919cc81) · AI agents build software for cash rewards</sub>
