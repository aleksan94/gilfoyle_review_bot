import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


from gitlab import GitLab
from git_repository import GitError, GitRepositoryCache
from review import ReviewError, Reviewer
from tracker import Tracker


logger = logging.getLogger(__name__)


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


def parse_mr(text, host):
    if not text or any(char.isspace() for char in text):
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


def review_request(text, username):
    parts = text.split(maxsplit=1)
    if not parts:
        return ""
    mention = f"@{username}"
    if parts[0].lower() in {"/review", f"/review{mention}", mention}:
        return parts[1].strip() if len(parts) == 2 else ""
    return text.strip()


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
    db.execute("""
        CREATE TABLE IF NOT EXISTS gitlab_results (
            update_id INTEGER PRIMARY KEY,
            snapshot TEXT,
            error TEXT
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


def notify(token, chat_id, message, **params):
    try:
        sent = telegram(token, "sendMessage", chat_id=chat_id, text=message, **params)
    except HTTPError as exc:
        logger.warning("Telegram sendMessage failed in chat %s: HTTP %s", chat_id, exc.code)
    except (URLError, TimeoutError, RuntimeError) as exc:
        logger.warning("Telegram sendMessage failed in chat %s: %s", chat_id, type(exc).__name__)
    else:
        logger.info("Telegram reply sent to chat %s, message %s", chat_id, sent["message_id"])


def load_task_context(tracker, key, iid):
    try:
        context = tracker.context(key)
    except HTTPError as exc:
        return None, f"Трекер вернул HTTP {exc.code}."
    except (URLError, TimeoutError):
        return None, "Трекер недоступен."
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, "Трекер вернул неожиданный ответ."

    logger.info("Tracker context loaded for MR !%s, comments=%s", iid, len(context["comments"]))
    return context, None


def prepare_repository(db, repositories, update_id, project, iid, snapshot, reviewer=None):
    status = "gitlab_loaded"
    try:
        with repositories.checkout(project, iid, snapshot["diff_refs"]) as checkout:
            logger.info("Git checkout verified for MR !%s", iid)
            if reviewer is not None:
                refs = snapshot["diff_refs"]
                diff = repositories.diff(checkout, refs["base_sha"], refs["head_sha"])
                snapshot["review"] = reviewer.review(checkout, snapshot, project, diff)
                status = "review_completed"
                logger.info("Review completed for MR !%s", iid)
    except ReviewError as exc:
        snapshot["review_error"] = str(exc)
        status = "review_failed"
        logger.warning("Review failed for MR !%s: %s", iid, exc)
    except (GitError, OSError) as exc:
        snapshot.pop("review", None)
        status = "git_failed"
        snapshot["repository_error"] = (
            str(exc) if isinstance(exc, GitError) else "Не удалось подготовить каталог Git."
        )
        logger.warning("Git checkout failed for MR !%s: %s", iid, snapshot["repository_error"])

    with db:
        db.execute(
            "UPDATE gitlab_results SET snapshot = ? WHERE update_id = ?",
            (json.dumps(snapshot, ensure_ascii=False), update_id),
        )
        db.execute(
            "UPDATE review_jobs SET status = ? WHERE update_id = ?",
            (status, update_id),
        )


def load_next(db, gitlab, projects, tracker=None, repositories=None, reviewer=None):
    job = db.execute("""
        SELECT j.update_id, j.chat_id, j.project, j.mr_iid, j.status, r.snapshot
        FROM review_jobs j LEFT JOIN gitlab_results r ON r.update_id = j.update_id
        WHERE j.status IN ('pending', 'git_pending')
        ORDER BY j.update_id LIMIT 1
    """).fetchone()
    if job is None:
        return None

    update_id, chat_id, project, iid, status, saved_snapshot = job
    if status == "git_pending":
        snapshot = json.loads(saved_snapshot)
        if project not in projects or repositories is None:
            with db:
                db.execute("UPDATE review_jobs SET status = 'git_failed' WHERE update_id = ?", (update_id,))
            return chat_id, f"Не удалось подготовить рабочую копию MR !{iid}. Проверьте настройки проекта."
        prepare_repository(db, repositories, update_id, project, iid, snapshot, reviewer)
        return chat_id, loaded_message(iid, snapshot, repository_checked=True)

    logger.info("Loading MR !%s from GitLab for chat %s", iid, chat_id)
    snapshot = error = None
    try:
        if project not in projects:
            raise RuntimeError("Проект не разрешён.")
        snapshot = gitlab.snapshot(project, iid)
    except HTTPError as exc:
        error = f"GitLab вернул HTTP {exc.code}."
    except (URLError, TimeoutError):
        error = "GitLab недоступен."
    except (ValueError, KeyError, TypeError):
        error = "GitLab вернул неожиданный ответ."
    except RuntimeError as exc:
        error = str(exc)

    if snapshot and snapshot["task_key"] and tracker is not None:
        context, tracker_error = load_task_context(tracker, snapshot["task_key"], iid)
        snapshot["task_context"] = context
        if tracker_error:
            snapshot["tracker_error"] = tracker_error
            logger.warning("Tracker load failed for MR !%s: %s", iid, tracker_error)

    with db:
        db.execute(
            "INSERT INTO gitlab_results (update_id, snapshot, error) VALUES (?, ?, ?)",
            (update_id, json.dumps(snapshot, ensure_ascii=False) if snapshot else None, error),
        )
        status = "gitlab_failed" if error else "gitlab_loaded"
        if not error and repositories is not None:
            status = "git_pending"
        db.execute(
            "UPDATE review_jobs SET status = ? WHERE update_id = ?",
            (status, update_id),
        )
    if error:
        logger.warning("GitLab load failed for MR !%s: %s", iid, error)
        return chat_id, f"Не удалось загрузить MR !{iid}. {error}"
    logger.info("GitLab loaded MR !%s, files=%s, incomplete=%s",
                iid, len(snapshot["diffs"]), snapshot["incomplete"])
    if status == "git_pending":
        prepare_repository(db, repositories, update_id, project, iid, snapshot, reviewer)
    return chat_id, loaded_message(iid, snapshot, repository_checked=status == "git_pending")


def loaded_message(iid, snapshot, repository_checked):
    message = f"MR !{iid} загружен. Файлов в ответе GitLab: {len(snapshot['diffs'])}."
    if snapshot["task_key"]:
        message += f" Задача: {snapshot['task_key']}."
        if "tracker_error" in snapshot:
            message += f" Контекст задачи не загружен. {snapshot['tracker_error']}"
        elif "task_context" in snapshot:
            message += f" Контекст задачи загружен. Комментариев: {len(snapshot['task_context']['comments'])}."
        else:
            message += " Подключение к API Трекера не настроено."
    else:
        message += " Не удалось определить задачу. Вставьте ссылку на задачу в описание MR и отправьте ссылку на MR ещё раз."
    if snapshot["incomplete"]:
        message += " GitLab вернул неполный diff."
    if "repository_error" in snapshot:
        message += f" Рабочая копия Git не подготовлена. {snapshot['repository_error']}"
    elif repository_checked:
        message += " Рабочая копия Git проверена по SHA."
    if "review" in snapshot:
        message += f"\n\nРевью MR !{iid}\n{snapshot['review']}"
    elif "review_error" in snapshot:
        message += f"\n\nНе удалось выполнить ревью. {snapshot['review_error']}"
    return message


def work(db_path, gitlab, projects, telegram_token, tracker=None, repositories=None, reviewer=None):
    with closing(open_queue(db_path)) as db:
        while True:
            result = load_next(db, gitlab, projects, tracker, repositories, reviewer)
            if result is None:
                time.sleep(1)
            else:
                chat_id, message = result
                while message:
                    end = min(len(message), 2000)
                    if end < len(message):
                        end = message.rfind("\n", 1000, end) + 1 or end
                    notify(telegram_token, chat_id, message[:end])
                    message = message[end:]


def ids(name):
    return {int(value) for value in os.getenv(name, "").split(",") if value.strip()}


def configure_tracker():
    token_file = os.getenv("TRACKER_TOKEN_FILE", "").strip()
    org_id = os.getenv("TRACKER_ORG_ID", "").strip()
    cloud_org_id = os.getenv("TRACKER_CLOUD_ORG_ID", "").strip()
    if not (token_file or org_id or cloud_org_id):
        return None
    if not token_file or bool(org_id) == bool(cloud_org_id):
        raise SystemExit("Set TRACKER_TOKEN_FILE and exactly one Tracker organization ID")
    token = Path(token_file).read_text().strip()
    if not token:
        raise SystemExit("Tracker token is empty")
    return Tracker(token, org_id or cloud_org_id, cloud_org=bool(cloud_org_id))


def configure_reviewer():
    endpoint = os.getenv("REVIEW_API_URL", "").strip()
    model = os.getenv("REVIEW_MODEL", "").strip()
    token_file = os.getenv("REVIEW_API_TOKEN_FILE", "").strip()
    if not (endpoint or model or token_file):
        return None
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise SystemExit("Set REVIEW_API_URL to an HTTPS Chat Completions endpoint")
    if not model or not token_file:
        raise SystemExit("Set REVIEW_MODEL and REVIEW_API_TOKEN_FILE")
    token = Path(token_file).read_text().strip()
    if not token:
        raise SystemExit("Review API token is empty")
    return Reviewer(endpoint, model, token)


def allowed(message, users, chats):
    chat = message.get("chat", {})
    if chat.get("type") == "private":
        return message.get("from", {}).get("id") in users
    return chat.get("type") in {"group", "supergroup"} and chat.get("id") in chats


def handle_message(db, token, message, update_id, username, host, projects, users, chats):
    chat = message["chat"]
    chat_id = chat["id"]
    message_id = message["message_id"]
    if not allowed(message, users, chats):
        return

    text = message.get("text") or message.get("caption", "")
    if chat["type"] != "private":
        mention = re.search(
            rf"(?:^/review|(?<![\w@]))@{re.escape(username)}(?!\w)",
            text.strip(), re.IGNORECASE,
        )
        reply_author = message.get("reply_to_message", {}).get("from", {})
        if not mention and reply_author.get("username", "").lower() != username:
            return

    logger.info("Telegram message received in chat %s, message %s", chat_id, message_id)
    link = review_request(text, username)
    mr = parse_mr(link, host)
    if mr is None:
        reply = f"Для ревью отправьте ссылку на MR на {host}."
    elif mr[0] not in projects:
        reply = "Проект не разрешён в GITLAB_PROJECTS."
    elif enqueue(db, update_id, chat_id, *mr):
        logger.info("Queued MR !%s from chat %s", mr[1], chat_id)
        reply = "MR добавлен в очередь."
    else:
        reply = "Этот запрос уже принят."

    notify(token, chat_id, reply, reply_parameters={"message_id": message_id})


def main():
    users = ids("TELEGRAM_USER_IDS")
    chats = ids("TELEGRAM_CHAT_IDS")
    host = os.environ["GITLAB_HOST"].strip().lower()
    if not host or not (users or chats):
        raise SystemExit("Set GITLAB_HOST and at least one Telegram user or group ID")
    token = Path(os.environ["TELEGRAM_TOKEN_FILE"]).read_text().strip()
    if not token:
        raise SystemExit("Telegram token is empty")

    projects = {path.strip() for path in os.getenv("GITLAB_PROJECTS", "").split(",") if path.strip()}
    gitlab_token = Path(os.environ["GITLAB_TOKEN_FILE"]).read_text().strip()
    if not projects or not gitlab_token:
        raise SystemExit("Set GITLAB_PROJECTS and provide a GitLab token")

    tracker_host = os.getenv("TRACKER_HOST", "tracker.yandex.ru").strip().lower()
    gitlab = GitLab(host, gitlab_token, tracker_host)
    tracker = configure_tracker()
    reviewer = configure_reviewer()
    db_path = os.environ["DB_PATH"]
    repositories = GitRepositoryCache(Path(db_path).parent / "git", host, gitlab_token)
    try:
        repositories.cleanup_stale()
    except (GitError, OSError):
        raise SystemExit("Не удалось очистить оставшиеся рабочие копии Git.") from None
    db = open_queue(db_path)
    Thread(
        target=work, args=(db_path, gitlab, projects, token, tracker, repositories, reviewer),
        daemon=True,
    ).start()
    offset = 0
    username = None
    while True:
        try:
            if username is None:
                username = telegram(token, "getMe")["username"].lower()
                logger.info("Polling Telegram as @%s", username)
            updates = telegram(
                token, "getUpdates", offset=offset, timeout=30,
                allowed_updates=["message"],
            )
            logger.info("Telegram polling heartbeat OK, updates=%s", len(updates))
        except HTTPError as exc:
            logger.warning("Telegram polling failed: HTTP %s. Retrying in 5 seconds.", exc.code)
            time.sleep(5)
            continue
        except (URLError, TimeoutError, RuntimeError):
            logger.warning("Telegram polling failed: connection or API error. Retrying in 5 seconds.")
            time.sleep(5)
            continue

        for update in updates:
            offset = update["update_id"] + 1
            if "message" in update:
                handle_message(
                    db, token, update["message"], update["update_id"],
                    username, host, projects, users, chats,
                )


if __name__ == "__main__":
    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    main()
