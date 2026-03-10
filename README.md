# Moodle Notifier

> A small Python agent that scrapes a Moodle dashboard and forwards new items to a Telegram chat.

This project was created because our university's Moodle instance does not send notifications and the official API is disabled for our domain, so the script uses lightweight web scraping to detect new activity and send alerts via Telegram.

## Features
- Logs in to Moodle (handles standard login and many common SSO/CAS flows)
- Scrapes the dashboard for notifications, recent activity, timeline events, and calendar items
- Deduplicates notifications and persists last-seen state between runs
- Sends messages to a Telegram chat using a bot token
- Simple retry, logging, and graceful shutdown behavior

## Requirements
- Python 3.8+
- requests
- beautifulsoup4
- python-dotenv
- python-telegram-bot

Install dependencies:

```bash
pip install -r requirements.txt
```

## Configuration
Create a `.env` file in the project root (or set environment variables) with the following values:

```
MOODLE_BASE=https://moodle.example.edu          # Moodle base URL (site root, no trailing slash)
MOODLE_USER=your_username
MOODLE_PASS=your_password
TELEGRAM_TOKEN=123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11
TELEGRAM_CHAT_ID=123456789
CHECK_INTERVAL=60   # in seconds (optional, defaults to 60, min 30)
MOODLEBOT_DEBUG=false
```

Notes:
- In some setups the Moodle login page lives at `/login/index.php`; the script normalizes that if present in the provided MOODLE_BASE.
- Keep your `.env` file private; it contains credentials and your bot token.

## Running
Run the notifier from the project root:

```bash
python moodle_notifier.py
```

The script will attempt to log in, then poll the dashboard at `CHECK_INTERVAL` seconds and send new notifications to the configured Telegram chat.

## Logs & State
- `moodlebot.log` — append-only runtime log
- `last_seen.txt` — stores last-seen notification/state to avoid duplicates

## Security & Privacy
- This tool requires your Moodle username and password to log in. Storing these in `.env` is convenient but carries risk — protect the file and your machine.
- The script performs automated scraping of your institution's Moodle site. Ensure you are allowed to do this under your university's policies and terms of service.
- Do not commit `.env` or any credentials to version control. Add `.env` to `.gitignore` if you track this repository.

## Troubleshooting
- If login fails, try enabling `MOODLEBOT_DEBUG=true` to dump pages for inspection.
- If notifications stop, check `moodlebot.log` and verify `MOODLE_BASE`, credentials, and network access.
- Some SSO flows may require additional handling depending on your institution. The script tries common patterns but may need adjustments.

## Customization
- The notification selectors live in `moodle_notifier.py` (extract_notifications). You can extend or tweak CSS selectors to match your Moodle theme.
- You can change the polling cadence via `CHECK_INTERVAL`.

## Deployment
You can deploy the notifier in several ways depending on your environment and needs.

- Render (quick, managed): a `render.yaml` is included. Create a Worker service on Render, connect your repo, and Render will use `startCommand: python moodle_notifier.py`. Set environment variables (secrets) in the Render dashboard instead of committing `.env`.

- Docker (portable): create a `Dockerfile` like below and build the image:

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY . /app
CMD ["python", "moodle_notifier.py"]
```

Build and run:

```bash
docker build -t moodle-notifier .
docker run -d --name moodle-notifier \
	-e MOODLE_BASE='https://moodle.example.edu' \
	-e MOODLE_USER='username' \
	-e MOODLE_PASS='password' \
	-e TELEGRAM_TOKEN='token' \
	-e TELEGRAM_CHAT_ID='chatid' \
	moodle-notifier
```

- Systemd (Linux server): create a unit file `/etc/systemd/system/moodle-notifier.service`:

```ini
[Unit]
Description=Moodle Notifier
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/path/to/project
EnvironmentFile=/path/to/project/.env
ExecStart=/usr/bin/python3 /path/to/project/moodle_notifier.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Then enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now moodle-notifier
```

- Windows (Task Scheduler or service): on Windows you can schedule the script with Task Scheduler to run at user login or on a repeating trigger. Use `schtasks` to create a repeating task or install a service wrapper such as NSSM to run it as a Windows service. Ensure environment variables are set in the task or use a `.env` file.

- Local background (dev): run under `screen`/`tmux` or use a process supervisor (supervisord) during development.

Notes:
- Always provide credentials and tokens via environment variables or platform secrets; avoid committing `.env` to source control.
- If using Render or other managed platforms, use the platform's secret store for `TELEGRAM_TOKEN` and `MOODLE_PASS`.
