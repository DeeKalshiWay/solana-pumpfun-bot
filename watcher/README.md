# Wallet watcher ($0/month, paper only)

The watcher follows proven pump.fun wallets instead of racing for the first block.
It never signs, sends or trades. It reads public chain data and sends Telegram alerts.

## What it does

- **Scores wallets** from their real pump.fun history: closed trades, win rate,
  SOL profit, how early they enter (entry market cap), how long they hold, and how
  their last 15 trades went.
- **Finds wallets for you.** Every time a token graduates (free PumpPortal feed), it
  pulls that token's early buyers and scores them. Wallets that clear the bar join the
  roster. You can also add wallets you already know.
- **Cluster alerts.** When 3 proven wallets buy the same token within 15 minutes, you
  get a Telegram alert with each wallet's record and the rug check.
- **Rug flags** on every alert: the dev sold most of their bag, the top 10 holders own
  too much, several wallets bought in the launch slot (a bundle), or the creator is a
  known rugger. You also get an alert when a known rugger launches a new token.
- **Rugger blacklist.** Creators who dumped and left the token near zero are added to
  `logs/rugger_creators.json`, the same file the trading bot already blocks.
- **Edge decay.** Copied wallets stop working. A wallet whose recent trades slip goes on
  probation and is dropped if it keeps slipping, so the roster stays fresh.
- **Paper results.** Each alert records the price at alert time and again after 10 and
  60 minutes, so you can see whether following the alerts would have made money.
- **Nightly backup** of `logs/` (the wallet data that matters) to a folder you choose.

## Cost: $0

| Piece | Free tier used |
|---|---|
| RPC (Helius Free) | 1M credits a month, 10 requests a second |
| PumpPortal launches and graduations | free, no API key |
| Telegram alerts | free |

The watcher caps itself at `WATCHER_RPS` (default 5 per second) and
`WATCHER_DAILY_RPC_CAP` (default 25,000 a day, about 750k a month), and pauses until
the next day if it hits the cap. Nothing in it needs a paid plan. PumpPortal's paid
wallet-trade feed is not used.

## Setup

1. Make a free Helius account and put your key in `.env` as `HELIUS_API_KEY`
   (or set `RPC_URL` to any RPC you have).
2. For alerts, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_OWNER_CHAT_ID` (same as the bot).
3. Optional: set `WATCHER_BACKUP_DIR` to a folder that syncs, like a Google Drive folder.

No private key is needed. Leave `SOLANA_PRIVATE_KEY` empty for the watcher.

## Commands

```
python -m watcher run                 # start watching (leave it running)
python -m watcher add WALLET [...]    # score wallets you already know
python -m watcher mine WALLET [...]   # watch your own wallet; logged, never a signal
python -m watcher discover MINT [...] # score early buyers of tokens that ran
python -m watcher report              # roster, scores and paper results
python -m watcher ruggers             # rebuild the rugger blacklist from alerts
python -m watcher backup [DIR]        # back up logs/ now
```

The roster starts empty and fills as tokens graduate, so give it a day or two of
running before you judge the alerts. `add` gets you going faster if you remember wallets.

## Where the data lives

All under `logs/` (git-ignored, never pushed): `logs/watcher/wallets.json` (scores),
`logs/watcher/trades/` (each wallet's trades), `logs/watcher/alerts.jsonl` (alerts and
paper results) and `logs/rugger_creators.json` (blacklist).

## Settings

Every setting is optional. See the `WATCHER_` lines in `.env.example`.
