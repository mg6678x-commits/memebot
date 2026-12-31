# memebot

Eight-agent Solana memecoin bot. Paper money unless `mode` in `config.json` is changed to `live`.

- Settings: `config.json`
- Results: `data/fills_paper.csv` (main) and `data/fills_paper_dip.csv` (buy-the-dip test)
- Sell everything: Actions > memebot > Run workflow > `sell_all`, then cancel the current run. `resume` turns buying back on.
- The bot only runs while this repo is public (free run time).
- Never put a private key in any file here. It goes in Settings > Secrets as `SOLANA_PRIVATE_KEY`, and only for live mode.
