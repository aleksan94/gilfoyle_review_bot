import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from agent_review import AgentReviewer, ReviewExportError
from git_repository import GitError, GitRepositoryCache
from gitlab import TASK_KEY, GitLab, find_task_keys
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


def extract_host(text):
    try:
        return urlsplit(text).netloc.lower()
    except ValueError:
        return ""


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


def notify(token, chat_id, message, **params):
    try:
        sent = telegram(token, "sendMessage", chat_id=chat_id, text=message, **params)
    except HTTPError as exc:
        logger.warning("Telegram sendMessage failed in chat %s: HTTP %s", chat_id, exc.code)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        logger.warning("Telegram sendMessage failed in chat %s: %s", chat_id, type(exc).__name__)
    else:
        logger.info("Telegram reply sent to chat %s, message %s", chat_id, sent["message_id"])
        return True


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
    return make_reviewer(endpoint, model, token, os.getenv("REVIEW_ENGINE", "pr-agent"))



@dataclass
class Project:
    host: str
    path: str
    gitlab: GitLab
    repositories: GitRepositoryCache
    tracker: Tracker | None
    tracker_host: str
    task_pattern: str
    reviewer: AgentReviewer | Reviewer | None
    publication: str
    chats: set | None = None

    @property
    def key(self):
        return f"{self.host}/{self.path}"


def secret(path):
    value = Path(path).read_text().strip()
    if not value:
        raise ValueError("Пустой файл секрета.")
    return value


def make_reviewer(endpoint, model, token, engine):
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or not url.path.endswith("/chat/completions")):
        raise ValueError("Укажите HTTPS endpoint Chat Completions.")
    if engine not in {"pr-agent", "python"} or not model:
        raise ValueError("Проверьте настройки исполнителя и модели.")
    return (AgentReviewer if engine == "pr-agent" else Reviewer)(endpoint, model, token)


def configure_projects(root, config=None):
    if not config:
        host = os.environ["GITLAB_HOST"].strip().lower()
        token = secret(os.environ["GITLAB_TOKEN_FILE"])
        write = os.getenv("GITLAB_WRITE_TOKEN_FILE")
        gitlab = GitLab(host, token, write_token=secret(write) if write else None)
        repo = GitRepositoryCache(root, host, token)
        tracker = configure_tracker()
        reviewer = configure_reviewer()
        publication = os.getenv("REVIEW_PUBLICATION", "manual")
        entries = [Project(host, path.strip(), gitlab, repo, tracker,
                           os.getenv("TRACKER_HOST", "tracker.yandex.ru").lower(),
                           TASK_KEY, reviewer, publication)
                   for path in os.environ["GITLAB_PROJECTS"].split(",") if path.strip()]
    else:
        gitlabs, repositories = {}, {}
        for name, item in config["gitlab"].items():
            host = item["host"].lower()
            api = item.get("api_url")
            if api:
                url = urlsplit(api)
                if (url.scheme != "https" or not url.hostname or url.username or url.password
                        or url.query or url.fragment or not url.path.rstrip("/").endswith("/api/v4")):
                    raise ValueError("Укажите HTTPS адрес GitLab API v4.")
            token = secret(item["token_file"])
            write = item.get("write_token_file")
            gitlabs[name] = (host, GitLab(host, token, api, secret(write) if write else None))
            repositories[name] = GitRepositoryCache(root, host, token)
        trackers = {
            name: (item.get("host", "tracker.yandex.ru").lower(),
                   Tracker(secret(item["token_file"]), str(item["org_id"]), item.get("cloud_org", False)))
            for name, item in config.get("tracker", {}).items()
        }
        reviewers = {
            name: make_reviewer(item["url"], item["model"], secret(item["token_file"]),
                                item.get("engine", "pr-agent"))
            for name, item in config.get("review", {}).items()
        }
        entries = []
        for item in config["projects"]:
            name = item["gitlab"]
            host, gitlab = gitlabs[name]
            tracker_host, tracker = trackers[item["tracker"]] if "tracker" in item else ("", None)
            entries.append(Project(host, item["path"], gitlab, repositories[name], tracker,
                                   tracker_host, item.get("task_pattern", TASK_KEY), reviewers[item["review"]],
                                   item.get("publication", "manual"),
                                   set(item["chat_ids"]) if "chat_ids" in item else None))

    projects = {project.key: project for project in entries}
    if not projects or len(projects) != len(entries):
        raise ValueError("Укажите уникальные разрешённые проекты GitLab.")
    for project in entries:
        re.compile(project.task_pattern)
        if project.publication not in {"manual", "auto", "disabled"}:
            raise ValueError("Неизвестный режим публикации.")
        if project.publication == "auto" and (not project.gitlab.write_token
                                                or not isinstance(project.reviewer, AgentReviewer)):
            raise ValueError("Автопубликации требуются PR-Agent и токен записи.")
    return projects


def open_queue(path):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS review_jobs (
            update_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, project TEXT NOT NULL,
            mr_iid TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            user_id INTEGER, started REAL, notice INTEGER NOT NULL DEFAULT 0
        )""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(review_jobs)")}
        for name, kind in (("user_id", "INTEGER"), ("started", "REAL"),
                           ("notice", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                db.execute(f"ALTER TABLE review_jobs ADD COLUMN {name} {kind}")
        db.execute("""CREATE TABLE IF NOT EXISTS gitlab_results (
            update_id INTEGER PRIMARY KEY, snapshot TEXT, error TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS publications (
            update_id INTEGER NOT NULL, finding INTEGER NOT NULL, discussion_id TEXT NOT NULL,
            PRIMARY KEY (update_id, finding)
        )""")
    return db


def resolve_project(projects, key):
    if key in projects:
        return projects[key]
    legacy = [project for project in projects.values() if project.path == key]
    return legacy[0] if len(legacy) == 1 else None


def permits(project, user_id, chat_id, users, chats):
    return bool(project and user_id in users and
                (chat_id == user_id or (chat_id in chats and (project.chats is None or chat_id in project.chats))))


def enqueue(db, update_id, chat_id, user_id, project, iid):
    with db:
        result = db.execute("""INSERT INTO review_jobs (update_id, chat_id, user_id, project, mr_iid)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(update_id) DO NOTHING""",
                            (update_id, chat_id, user_id, project, iid))
    return result.rowcount == 1


def save(db, job_id, status, snapshot=None, error=None, notice=False):
    with db:
        db.execute("""INSERT INTO gitlab_results (update_id, snapshot, error) VALUES (?, ?, ?)
            ON CONFLICT(update_id) DO UPDATE SET snapshot=excluded.snapshot, error=excluded.error""",
                   (job_id, json.dumps(snapshot, ensure_ascii=False) if snapshot is not None else None, error))
        db.execute("UPDATE review_jobs SET status=?, notice=? WHERE update_id=?", (status, notice, job_id))


class StaleReview(RuntimeError):
    pass


def require_current(project, snapshot):
    if not project.gitlab.is_current(project.path, snapshot):
        raise StaleReview("Версия diff изменилась. Запустите ревью повторно.")


def error_message(exc):
    if isinstance(exc, HTTPError):
        return f"Сервис вернул HTTP {exc.code}."
    if isinstance(exc, (TimeoutError, URLError)):
        return "Сервис недоступен или истекло время ожидания."
    if isinstance(exc, (GitError, ReviewError, StaleReview)):
        return str(exc)
    return "Не удалось обработать ответ сервиса или прочитать данные."


def find_publications(project, iid, markers, writer_id):
    indexed = {}
    for discussion in project.gitlab.discussions(project.path, iid):
        for note in discussion["notes"]:
            if (note.get("author") or {}).get("id") != writer_id:
                continue
            body = note.get("body") or ""
            if marker := re.search(r"<!-- review-bot:[a-f0-9]{32}:\d+ -->\s*$", body):
                key = marker.group().strip()
                if key in markers:
                    indexed[key] = discussion["id"]
    return indexed


def publish(db, job_id, project, snapshot):
    result = snapshot["review"]
    require_current(project, {**snapshot, "diff_refs": result["diff_refs"], "version_id": result["version_id"]})
    findings = result["findings"]
    confirmed = dict(db.execute("SELECT finding, discussion_id FROM publications WHERE update_id=?", (job_id,)))
    pending = {f"<!-- review-bot:{snapshot['publication_key']}:{index} -->": index
               for index in range(len(findings)) if index not in confirmed}
    if not pending:
        return

    def record(index, discussion_id):
        with db:
            db.execute("INSERT OR IGNORE INTO publications VALUES (?, ?, ?)", (job_id, index, discussion_id))

    writer_id = project.gitlab.writer_id()
    recovered = find_publications(project, snapshot["iid"], pending, writer_id)
    for marker, index in pending.items():
        if marker in recovered:
            record(index, recovered[marker])
            continue
        require_current(project, snapshot)
        finding = findings[index]
        level = {"minor": "Мелкое", "major": "Существенное",
                 "critical": "Критическое", "unknown": "Серьёзность не указана"}[finding["severity"]]
        body = f"**{level}. {finding['title']}**\n\n{finding['body']}"
        if finding.get("suggestion") is not None:
            suggestion = finding["suggestion"]
            body += f"\n\n```suggestion:-0+0\n{suggestion}\n```"
        body += f"\n\n{marker}"
        try:
            discussion_id = project.gitlab.discuss(project.path, snapshot["iid"], body, finding["position"])
        except (OSError, KeyError, ValueError):
            discussion_id = find_publications(project, snapshot["iid"], {marker}, writer_id).get(marker)
            if discussion_id is None:
                raise
        record(index, discussion_id)


def task_status(project, snapshot):
    if project.tracker is None:
        return "git_pending"
    keys = find_task_keys(snapshot["title"], snapshot["description"], snapshot["source_branch"],
                          project.tracker_host, project.task_pattern)
    if len(keys) > 1:
        snapshot["task_choices"] = keys
        return "task_choice"
    if not keys:
        return "git_pending"
    snapshot["task_key"] = keys[0]
    return "tracker_pending"


def load_context(project, snapshot):
    try:
        snapshot["task_context"] = project.tracker.context(snapshot["task_key"])
        snapshot.pop("tracker_error", None)
        return "git_pending"
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        snapshot["tracker_error"] = error_message(exc)
        return "tracker_failed"


def chartime(started):
    seconds = max(0, int(time.time() - started)) if started else 0
    return f"{seconds // 60} мин {seconds % 60} с"


def review_summary(snapshot, status, confirmed):
    result = snapshot["review"]
    coverage = result["coverage"]
    findings = result["findings"]
    count = len(findings)
    major = sum(item["severity"] in {"major", "critical"} for item in findings)
    unknown = sum(item["severity"] == "unknown" for item in findings)
    if status == "publish_failed":
        text = f"Анализ сохранён. Опубликовано {confirmed} из {count} замечаний."
    elif status == "publish_stale":
        text = f"Версия diff изменилась. Опубликовано {confirmed} из {count} замечаний. Запустите ревью повторно."
    elif coverage["partial"]:
        text = f"Ревью частичное. Охват файлов {coverage['files_reviewed']} из {coverage['files_in_snapshot']}."
        if coverage["failed_chunks"]:
            text += f" Сбоев частей: {coverage['failed_chunks']}."
        if coverage["attachments_unavailable"]:
            text += f" Без содержимого вложений: {len(coverage['attachments_unavailable'])}."
        if coverage.get("tracker_unavailable"):
            text += " Трекер недоступен."
        if coverage.get("tracker_truncated"):
            text += " Контекст Трекера усечён."
        if coverage["rejected_findings"]:
            text += f" Без привязки к diff: {coverage['rejected_findings']}."
    elif result["recommendation"] == "changes_required" or major:
        text = f"Нужны исправления. Существенных замечаний: {major}."
    elif status == "published":
        text = "Ревью завершено."
    else:
        text = "Анализ завершён."
    if status not in {"publish_failed", "publish_stale"}:
        if result["recommendation"] == "needs_review" and not major:
            text += " Нужна ручная проверка."
        if status == "published" and count:
            text += f" Опубликовано {confirmed} из {count} замечаний."
        if not coverage["partial"] and not count and result["recommendation"] == "no_concerns_found":
            text += " Существенных замечаний нет. Подозрительно спокойно."
        elif count and not major and not unknown:
            text += f" Мелких замечаний: {count}. Цивилизация переживёт."
        if unknown:
            text += f" Без оценки серьёзности: {unknown}."
    return text


def send_notice(db, token, job_id, chat, project, iid, status, snapshot, error, started):
    buttons = []
    if status == "task_choice":
        text = "Выберите задачу Трекера."
        buttons = [[{"text": key[:64], "callback_data": f"task:{job_id}:{index}"}]
                   for index, key in enumerate(snapshot["task_choices"][:99])]
    elif status == "tracker_failed":
        text = f"Собираю контекст. Трекер недоступен. {snapshot['tracker_error']}"
        buttons = [[{"text": "Проверить только код", "callback_data": f"code:{job_id}"}]]
    elif status in {"awaiting_publish", "publish_failed", "publish_stale", "published", "analysis_only"}:
        confirmed = db.execute("SELECT COUNT(*) FROM publications WHERE update_id=?", (job_id,)).fetchone()[0]
        text = review_summary(snapshot, status, confirmed)
        if error:
            text += f" {error}"
        if project and project.gitlab.write_token and status in {"awaiting_publish", "publish_failed"}:
            label = "Опубликовать в MR" if status == "awaiting_publish" else "Повторить публикацию"
            buttons = [[{"text": label, "callback_data": f"publish:{job_id}"}]]
    elif status == "review_control":
        text = "Анализ контрольным Python-клиентом завершён. Результат сохранён."
    elif status == "gitlab_loaded":
        text = "Контекст и рабочая копия сохранены. Исполнитель ревью не настроен."
    else:
        text = error or "Не удалось выполнить задание."
    link = project.gitlab.link(project.path, iid) if project else ""
    label = f"MR !{iid}"
    if link and status != "denied":
        buttons.append([{"text": label, "url": link}])
    params = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    if notify(token, chat, f"{label} · {text} ({chartime(started)})", **params):
        with db:
            db.execute("UPDATE review_jobs SET notice=0 WHERE update_id=? AND status=?", (job_id, status))
        return True
    return False


def run_job(db, job, projects, token, users, chats):
    job_id, chat, user, key, iid, status, started, raw = job
    project = resolve_project(projects, key)
    snapshot = json.loads(raw) if raw else None
    if not permits(project, user, chat, users, chats):
        # Resume older context jobs whose schema did not store a Telegram user.
        if not (user is None and project and status in {"pending", "git_pending"}):
            save(db, job_id, "denied", snapshot, "Доступ к проекту или чату отозван.", notice=True)
            return
    stages = {"pending": "Собираю контекст", "tracker_pending": "Собираю контекст",
              "git_pending": "Проверяю код", "publish_pending": "Публикую замечания"}
    stage = stages[status]
    notify(token, chat, f"MR !{iid} · {stage} ({chartime(started)})")
    head = (snapshot or {}).get("diff_refs", {}).get("head_sha")
    logger.info("job=%s project=%s mr=%s head=%s stage=%s", job_id, key, iid, head, status)
    begin = time.monotonic()
    try:
        if status == "pending":
            snapshot = project.gitlab.snapshot(project.path, iid)
            next_status = task_status(project, snapshot)
            save(db, job_id, next_status, snapshot, notice=next_status == "task_choice")
        elif status == "tracker_pending":
            next_status = load_context(project, snapshot)
            save(db, job_id, next_status, snapshot, notice=next_status == "tracker_failed")
        elif status == "git_pending":
            with project.repositories.checkout(project.path, iid, snapshot["diff_refs"]) as checkout:
                if isinstance(project.reviewer, AgentReviewer):
                    result = project.reviewer.review(project.gitlab, snapshot, project.path)
                    snapshot["review"] = result
                    snapshot["publication_key"] = uuid4().hex
                    if project.publication == "disabled" or not project.gitlab.write_token:
                        next_status = "analysis_only"
                    elif project.publication == "auto" and user is not None:
                        next_status = "publish_pending"
                    else:
                        next_status = "awaiting_publish" if result["findings"] else "published"
                elif project.reviewer:
                    refs = snapshot["diff_refs"]
                    diff = project.repositories.diff(checkout, refs["base_sha"], refs["head_sha"])
                    snapshot["review"] = project.reviewer.review(checkout, snapshot, project.path, diff)
                    next_status = "review_control"
                else:
                    next_status = "gitlab_loaded"
            save(db, job_id, next_status, snapshot, notice=next_status != "publish_pending")
        else:
            if project.publication == "disabled" or not project.gitlab.write_token:
                raise ReviewError("Публикация для проекта недоступна.")
            publish(db, job_id, project, snapshot)
            save(db, job_id, "published", snapshot, notice=True)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if status == "publish_pending":
            failed = "publish_stale" if isinstance(exc, StaleReview) else "publish_failed"
        elif status == "git_pending":
            if isinstance(exc, GitError):
                failed = "git_failed"
            else:
                failed = "review_export_failed" if isinstance(exc, ReviewExportError) else "review_failed"
        else:
            failed = "gitlab_failed"
        error = error_message(exc)
        save(db, job_id, failed, snapshot, f"{stage}. {error}", notice=True)
        logger.warning("job=%s status=%s error=%s", job_id, failed, error)
    finally:
        head = (snapshot or {}).get("diff_refs", {}).get("head_sha")
        logger.info("job=%s project=%s mr=%s head=%s stage=%s seconds=%.1f",
                    job_id, key, iid, head, status, time.monotonic() - begin)
        if status == "publish_pending":
            confirmed = db.execute("SELECT COUNT(*) FROM publications WHERE update_id=?", (job_id,)).fetchone()[0]
            logger.info("job=%s confirmed=%s unconfirmed=%s", job_id, confirmed,
                        len(snapshot["review"]["findings"]) - confirmed)


def work_once(db, projects, token, users, chats):
    job = db.execute("""SELECT j.update_id, j.chat_id, j.user_id, j.project, j.mr_iid,
            j.status, j.started, r.snapshot
        FROM review_jobs j LEFT JOIN gitlab_results r USING(update_id)
        WHERE j.status IN ('pending','tracker_pending','git_pending','publish_pending')
        ORDER BY j.update_id LIMIT 1""").fetchone()
    if job:
        if not job[6]:
            started = time.time()
            with db:
                db.execute("UPDATE review_jobs SET started=? WHERE update_id=?", (started, job[0]))
            job = (*job[:6], started, job[7])
        run_job(db, job, projects, token, users, chats)

    notices = db.execute("""SELECT j.update_id, j.chat_id, j.project, j.mr_iid, j.status,
            r.snapshot, r.error, j.started
        FROM review_jobs j JOIN gitlab_results r USING(update_id)
        WHERE j.notice=1 ORDER BY j.update_id""").fetchall()
    for job_id, chat, key, iid, status, raw, error, started in notices:
        send_notice(db, token, job_id, chat, resolve_project(projects, key), iid,
                    status, json.loads(raw) if raw else None, error, started)
    return job is not None


def handle_message(db, token, message, update_id, username, projects, users, chats):
    chat = message["chat"]
    chat_id = chat["id"]
    user_id = message.get("from", {}).get("id")
    text = (message.get("text") or message.get("caption", "")).strip()
    if user_id not in users:
        logger.info("Telegram message ignored: user %s is not allowed (chat %s)", user_id, chat_id)
        return
    if chat["type"] not in {"private", "group", "supergroup"}:
        return
    link = review_request(text, username)
    if chat["type"] != "private":
        mention = re.escape(username)
        command = re.match(rf"^/review(?:@{mention})?(?:\s|$)", text, re.I)
        mentioned = re.search(rf"(?<![\w@/])@{mention}(?!\w)", text, re.I)
        reply_to = message.get("reply_to_message", {}).get("from", {})
        replied = reply_to.get("is_bot") and reply_to.get("username", "").lower() == username.lower()
        if not (command or mentioned or replied):
            return
        if chat_id not in chats:
            logger.info("Telegram review request ignored: chat %s is not allowed", chat_id)
            return
        if mentioned or replied:
            candidates = [url.rstrip(".,;:!?)]}") for url in re.findall(r'https://[^\s<>"\']+', text)]
            links = list(dict.fromkeys(url for url in candidates if parse_mr(url, extract_host(url))))
            if len(links) > 1:
                notify(token, chat_id, "Отправьте одну ссылку на MR.",
                       reply_parameters={"message_id": message["message_id"]})
                return
            if links:
                link = links[0]
    host = extract_host(link)
    mr = parse_mr(link, host)
    project = projects.get(f"{host}/{mr[0]}") if mr else None
    if not mr:
        reply = "Для ревью отправьте ссылку на MR."
    elif not permits(project, user_id, chat_id, users, chats):
        reply = "Проект не разрешён для этого чата."
    elif enqueue(db, update_id, chat_id, user_id, project.key, mr[1]):
        logger.info("job=%s project=%s mr=%s queued", update_id, project.key, mr[1])
        reply = f"MR !{mr[1]} · В очереди"
    else:
        return
    notify(token, chat_id, reply, reply_parameters={"message_id": message["message_id"]})


CALLBACK = re.compile(r"(task|code|publish):([0-9]{1,18})(?::([0-9]{1,6}))?")


def handle_callback(db, token, query, projects, users, chats):
    answer = "Действие уже обработано или недоступно."
    match = CALLBACK.fullmatch(query.get("data") or "")
    if match:
        action, job_id, index = match.groups()
        row = db.execute("""SELECT j.chat_id, j.project, j.status, r.snapshot FROM review_jobs j
            JOIN gitlab_results r USING(update_id) WHERE j.update_id=?""", (job_id,)).fetchone()
        if row:
            chat, key, status, raw = row
            project = resolve_project(projects, key)
            user = query["from"]["id"]
            if query.get("message", {}).get("chat", {}).get("id") == chat and permits(project, user, chat, users, chats):
                snapshot = json.loads(raw)
                with db:
                    next_status = None
                    if action == "task" and status == "task_choice" and index is not None:
                        choices = snapshot["task_choices"]
                        if int(index) < len(choices):
                            snapshot["task_key"] = choices[int(index)]
                            next_status = "tracker_pending"
                    elif action == "code" and status == "tracker_failed":
                        next_status = "git_pending"
                    elif (action == "publish" and status in {"awaiting_publish", "publish_failed"}
                          and project.publication != "disabled" and project.gitlab.write_token):
                        next_status = "publish_pending"
                    if next_status:
                        updated = db.execute("""UPDATE review_jobs SET status=?, user_id=?, notice=0
                            WHERE update_id=? AND status=?""", (next_status, user, job_id, status))
                        if updated.rowcount:
                            db.execute("UPDATE gitlab_results SET snapshot=?, error=NULL WHERE update_id=?",
                                       (json.dumps(snapshot, ensure_ascii=False), job_id))
                            answer = "Действие добавлено в очередь."
    try:
        telegram(token, "answerCallbackQuery", callback_query_id=query["id"], text=answer)
    except (OSError, RuntimeError):
        logger.warning("Telegram callback acknowledgement failed")


def poll_once(db_path, token, projects, users, chats, offset, username):
    if username is None:
        username = telegram(token, "getMe")["username"].lower()
    updates = telegram(token, "getUpdates", offset=offset, timeout=30,
                       allowed_updates=["message", "callback_query"])
    with closing(open_queue(db_path)) as db:
        for update in updates:
            if "message" in update:
                handle_message(db, token, update["message"], update["update_id"], username, projects, users, chats)
            elif "callback_query" in update:
                handle_callback(db, token, update["callback_query"], projects, users, chats)
            offset = update["update_id"] + 1
    return offset, username


async def poll(db_path, token, projects, users, chats):
    offset, username = 0, None
    heartbeat_at = float("-inf")
    while True:
        try:
            offset, username = await asyncio.to_thread(poll_once, db_path, token, projects, users, chats, offset, username)
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
            logger.warning("Telegram poll: %s", error_message(exc))
            await asyncio.sleep(5)
        else:
            now = time.monotonic()
            if now >= heartbeat_at:
                logger.info("Telegram polling active for @%s", username)
                heartbeat_at = now + 60


def open_work_once(db_path, projects, token, users, chats):
    with closing(open_queue(db_path)) as db:
        return work_once(db, projects, token, users, chats)


async def worker(db_path, projects, token, users, chats):
    while True:
        if not await asyncio.to_thread(open_work_once, db_path, projects, token, users, chats):
            await asyncio.sleep(2)


def ids(name):
    return {int(value) for value in os.getenv(name, "").split(",") if value.strip()}


async def main():
    config_path = os.getenv("BOT_CONFIG_FILE")
    config = None
    if config_path:
        with Path(config_path).open("rb") as stream:
            config = tomllib.load(stream)
    telegram_config = config["telegram"] if config else {}
    users = set(telegram_config["user_ids"]) if config else ids("TELEGRAM_USER_IDS")
    chats = set(telegram_config.get("chat_ids", [])) if config else ids("TELEGRAM_CHAT_IDS")
    if not users:
        raise SystemExit("Укажите разрешённых пользователей Telegram.")
    token = secret(telegram_config.get("token_file") or os.environ["TELEGRAM_TOKEN_FILE"])
    db_path = os.environ["DB_PATH"]
    projects = configure_projects(Path(db_path).parent / "git", config)
    for repository in {project.repositories for project in projects.values()}:
        repository.cleanup_stale()
    with closing(open_queue(db_path)):
        pass
    logger.info("Bot started: config=%s projects=%d allowed_users=%d allowed_chats=%d",
                "toml" if config else "env", len(projects), len(users), len(chats))
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(poll(db_path, token, projects, users, chats))
        tasks.create_task(worker(db_path, projects, token, users, chats))


if __name__ == "__main__":
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    asyncio.run(main())
