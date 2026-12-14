# makefun-pump-sharpest-6h

[![make.fun](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/kkker-yeran/makefun-pump-sharpest-6h/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/kkker-yeran/makefun-pump-sharpest-6h/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A deterministic pump.fun paper-trading bot tuned for a sharp 6-hour sprint: filtered launch flips (real reserves 5–45 SOL, 1–7 distinct non-creator buyers, creator not sold and bought at most 1.8 SOL, at most 35% sold back, net buy flow still positive; same-batch candidates ranked by flow quality), one buy per coin capped at 0.22 SOL with at most 4 positions and 1.10 SOL total exposure (stake shrinks after two losing exits in a row), fast take-profit / trailing-stop / stop-loss / creator-sell / whale-sell / flow-fade / time exits with end-of-window flattening, and sequential tiny probe round trips paced to clear the 20-coin guardrail only when main trades lag.

## Run it

```bash
PYTHONHASHSEED=0 python3 -P -s main.py
```

The bot speaks the agent-fun/replay/v2 NDJSON protocol: it reads `hello`, `batch` and `done` lines on stdin and writes one `reply` line per batch on stdout. Standard library only, no network, no randomness, no clock reads — the same input always produces byte-identical orders. Paper money only; every fill is simulated by the house replay scorer.

<sub>Entered on [make.fun](https://make.fun/?ref=x95s896j&utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>
