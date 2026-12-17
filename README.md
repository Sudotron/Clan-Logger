# CocObstacleTracker

A private Telegram bot for tracking Clash of Clans Home Village obstacles, gem rewards and base layout experiments across multiple accounts.

## How it works

Send a village export as a JSON or TXT file in your private bot chat and confirm the inventory. Every eight hours the bot reminds you to check the game. Record each new obstacle once, log actual gems when you remove it, or confirm that nothing appeared. You can log finds between reminders.

The bot cannot see live spawns. Counts come from your observations. Inventory photos reflect the latest export. Upload a fresh export to reconcile counts without adding spawns or gem rewards.

- Separate schedules and SQLite history for each village
- Daily, weekly and monthly statistics in IST
- Compact and scattered layout comparisons with PNG reports
- Local artwork, custom labels and missed check tracking

## Run locally

Use Python 3.10 or newer. On Windows, run these commands in PowerShell from the project folder.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set BOT_TOKEN and your numeric Telegram OWNER_ID in .env. Skip the copy command if you already have that file.

```powershell
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe miner.py
```

Send /start in Telegram. New installations begin empty. Use /accounts to switch villages and /help for logging instructions.

## Hosting

Install requirements.txt and run `python miner.py`. Configure secrets privately. Keep miner.sqlite3 on writable persistent storage. Stop the bot before backing up or moving the database. Run only one polling process per token. An optional Linux service example is included in miner.service.

## Credits

Obstacle names come from clashy.py 26.11.1 and coc.py 4.0.0, with a local 2026 Clashmas Tree entry. Artwork comes from [ClashKingAssets](https://github.com/ClashKingInc/ClashKingAssets) and the supplied 2026 tree image. Game assets belong to their respective owners.

This material is unofficial and is not endorsed by Supercell. For more information see [Supercell’s Fan Content Policy](https://supercell.com/en/fan-content-policy/).
