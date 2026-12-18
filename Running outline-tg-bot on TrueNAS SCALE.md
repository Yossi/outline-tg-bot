# Running outline-tg-bot on TrueNAS SCALE

A short guide to hosting the bot on your own TrueNAS SCALE server. The bot runs from a ready-made image on GitHub’s container registry (ghcr.io), so you don’t build anything or edit any code. You need TrueNAS SCALE 24.10 or newer, plus the bot token and your admin(s) Telegram user ID(s).

## 1. Create the data dataset

The bot keeps its settings in one folder. Put it on its own dataset so it survives restarts and updates.

1. In Datasets, create `<pool>/apps/outline-tg-bot`.
2. Set its owner to the `apps` user and group (uid/gid 568). The bot can’t save anything otherwise.
3. Copy any extant relevant files to there. (`secrets.py` (required), `bot.persist` (where the per-chat domain lists live) and `session.json``)``.`

## 2. Install the app

1. Go to Apps, then Discover Apps, then the ⋮ menu, then **Install via YAML**.
2. Paste the config below. Replace `<pool>` with your pool name.
3. Save. TrueNAS downloads the image from ghcr.io (no login needed) and starts the bot.

```yaml
services:
  outline-tg-bot:
    image: ghcr.io/yossi/outline-tg-bot:latest
    container_name: outline-tg-bot
    restart: unless-stopped
    user: "568:568"
    init: true
    volumes:
      - /mnt/<pool>/apps/outline-tg-bot:/home/botuser/data
```

The bot needs no open ports. It only needs internet access.

## 3. Check that it works

Open the app’s logs. You should see a line like `bypass bot started as @yourbot`. Then message the bot on Telegram with `/start`.

## Troubleshooting

- **The app stops with an error mentioning `data.secrets`:** `secrets.py` is missing, or it isn’t directly inside the dataset you mounted.
- **`Permission denied` in the logs:** the dataset isn’t owned by uid/gid 568.
- **The image won’t download:** check the image name for typos.
- **The bot ignores messages in a group:** Telegram only shows a bot every message if it is a group admin.
