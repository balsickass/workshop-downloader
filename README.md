# workshop-downloader

Steam Workshop downloader Telegram bot.

**Flow:** workshop link -> steamcmd (anonymous) -> zip -> GitHub Release (permanent
public download link) -> `sendDocument` to your Telegram chat.

**Size-limit bypass:** the workflow builds and runs the official
[tdlib/telegram-bot-api](https://github.com/tdlib/telegram-bot-api) server with
`--local`, which raises uploads from **50 MB -> 2000 MB**. If that server is ever
down, the bot falls back to the public API and splits the zip into <50 MB parts.

## Secrets / variables
- `BOT_TOKEN` - Telegram bot token (required for polling)
- `TG_API_ID`, `TG_API_HASH` - Telegram api_id/api_hash for the local server
- `vars.BOT_ENABLED=true` - enables the scheduled poll (set after the token lands)

## Manual runs
Actions -> workshop-bot -> Run workflow:
- `mode=smoke`, `item_id=<workshop id>` - one-shot pipeline test (download, zip, release link)

## Notes
- Scheduled `*/5` cron with a long-poll job + concurrency group = near-continuous listening.
- `state.json` (offset/chat) is committed back each run; heartbeat commit every 6h keeps
  scheduled workflows from auto-disabling after 60 days of repo inactivity.
- Reassemble split parts: `cat file.zip.part* > file.zip`
