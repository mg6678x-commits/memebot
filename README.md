# memebot

Eight-agent Solana memecoin bot. Paper money unless `mode` in `config.json` is changed to `live`.

- Settings: `config.json`
- Three wallets: main, `dip` (buy the dip) and `wind` (Second Wind). The last two are paper-only.
- Results: `data/fills_paper.csv`, `data/fills_paper_dip.csv`, `data/fills_paper_wind.csv`
- Skipped coins and how they would have done: `data/skipped_paper*.csv`
- Real-money size starts at 25%. After 20 closed trades in profit, raise `live_size_step` to 2 (50%), later 3 (full).
- Sell everything: Actions > memebot > Run workflow > `sell_all`, then cancel the current run. `resume` turns buying back on.
- The bot only runs while this repo is public (free run time).
- Never put a private key in any file here. It goes in Settings > Secrets as `SOLANA_PRIVATE_KEY`, and only for live mode.
