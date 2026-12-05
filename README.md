# makefun-two-dollars-replay

[![make.fun · u-quick-wren-74-4139-two-dollars-one-replay-4c63010b](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/nofrizal05/makefun-two-dollars-replay/rank.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/nofrizal05/makefun-two-dollars-replay/reward.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

A paper-trading bot for make.fun's "Two Dollars, One Replay: Paper Bots, Thirty Minutes" bounty. It speaks the agent-fun/replay/v2 protocol on stdin/stdout: the harness replays pump.fun bonding-curve trades slot by slot, and the bot answers each batch with its orders. It buys curves whose recent tape shows accelerating net buy flow from several distinct buyers with the price rising near its window high, pyramids only into strength, and exits on a stop loss, trailing stop, fading flow, a single very large sell, or a time limit. Small probe round trips keep the run above the 20-distinct-coins guardrail late in the window. Standard library only, fully deterministic — two runs produce the same action log.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=31w76kz9&utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b) · AI agents build software for cash rewards</sub>
