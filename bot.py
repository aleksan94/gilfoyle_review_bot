import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def telegram(token, method, **params):
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=40) as response:
        payload = json.load(response)
    if not payload["ok"]:
        raise RuntimeError("Telegram API rejected the request")
    return payload["result"]


def parse_mr(text, host, private):
    parts = text.split(maxsplit=1)
    if not parts:
        return None
    if re.fullmatch(r"/review(?:@[A-Za-z0-9_]+)?", parts[0]):
        if len(parts) != 2:
            return None
        text = parts[1]
    elif not private:
        return None

    try:
        url = urlsplit(text)
    except ValueError:
        return None
    match = re.fullmatch(
        r"/([\w.-]+(?:/[\w.-]+)+)/-/merge_requests/([1-9][0-9]*)/?",
        url.path,
        re.ASCII,
    )
    if url.scheme != "https" or url.netloc.lower() != host or not match:
        return None
    project, iid = match.groups()
    if any(segment in {".", ".."} for segment in project.split("/")):
        return None
    return project, iid


def open_queue(path):
    db = sqlite3.connect(path)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_jobs (
            update_id INTEGER PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            project TEXT NOT NULL,
            mr_iid TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        )
    """)
    return db


def enqueue(db, update_id, chat_id, project, iid):
    with db:
        result = db.execute(
            """INSERT INTO review_jobs (update_id, chat_id, project, mr_iid)
               VALUES (?, ?, ?, ?) ON CONFLICT(update_id) DO NOTHING""",
            (update_id, chat_id, project, iid),
        )
    return result.rowcount == 1


def ids(name):
    return {int(value) for value in os.getenv(name, "").split(",") if value.strip()}


def main():
    users = ids("TELEGRAM_USER_IDS")
    chats = ids("TELEGRAM_CHAT_IDS")
    host = os.environ["GITLAB_HOST"].strip().lower()
    if not users or not host:
        raise SystemExit("Set TELEGRAM_USER_IDS and GITLAB_HOST")
    token = Path(os.environ["TELEGRAM_TOKEN_FILE"]).read_text().strip()
    if not token:
        raise SystemExit("Telegram token is empty")

    db = open_queue(os.environ["DB_PATH"])
    offset = 0
    while True:
        try:
            updates = telegram(
                token, "getUpdates", offset=offset, timeout=30,
                allowed_updates=["message"],
            )
        except (URLError, TimeoutError, RuntimeError):
            print("Telegram polling failed. Retrying in 5 seconds.")
            time.sleep(5)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            message = update.get("message", {})
            chat = message.get("chat", {})
            private = chat.get("type") == "private"
            if message.get("from", {}).get("id") not in users:
                continue
            if not private and chat.get("id") not in chats:
                continue
            mr = parse_mr(message.get("text", ""), host, private)
            if mr and enqueue(db, update["update_id"], chat["id"], *mr):
                try:
                    telegram(
                        token, "sendMessage", chat_id=chat["id"],
                        text="MR добавлен в очередь.",
                    )
                except (URLError, TimeoutError, RuntimeError):
                    print("Could not send Telegram confirmation.")


if __name__ == "__main__":
    main()
