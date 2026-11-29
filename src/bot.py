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
from html import escape
from pathlib import Path
from random import choice
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from agent_review import AgentReviewer, ReviewExportError
from dialogue import configure_dialogue, setting
from git_repository import GitError, GitRepositoryCache
from gitlab import TASK_KEY, GitLab, find_task_keys
from review import ReviewError, Reviewer
from tracker import Tracker, TrackerIssueNotFound


logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 30


def telegram(token, method, *, document=None, **params):
    if document is None:
        data = json.dumps(params).encode()
        content_type = "application/json"
    else:
        filename, markdown = document
        boundary = uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                 for name, value in params.items()]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                     f'Content-Type: text/markdown; charset=utf-8\r\n\r\n{markdown}\r\n--{boundary}--\r\n')
        data = "".join(parts).encode()
        content_type = f"multipart/form-data; boundary={boundary}"
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=data,
        headers={"Content-Type": content_type},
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
        r"/([\w.-]+(?:/[\w.-]+)+)/-/merge_requests/([1-9][0-9]*)(?:/.*)?",
        url.path,
        re.ASCII,
    )
    if url.scheme != "https" or url.netloc.lower() != host or not match:
        return None
    project, iid = match.groups()
    if any(segment in {".", ".."} for segment in project.split("/")):
        return None
    return project, iid


def mr_links(text):
    links = {}
    for candidate in re.findall(r'https://[^\s<>"\']+', text, re.I):
        candidate = candidate.rstrip(".,;:!?)]}")
        host = extract_host(candidate)
        if mr := parse_mr(candidate, host):
            links.setdefault((host, *mr), candidate)
    return list(links.values())


def review_request(text, username):
    parts = text.split(maxsplit=1)
    if not parts:
        return ""
    mention = f"@{username}"
    if parts[0].lower() in {"/review", f"/review{mention}", mention}:
        return parts[1].strip() if len(parts) == 2 else ""
    return text.strip()


VOICE = {
    "rate": ("Даже серверу нужно время подумать.", "Пулемётный режим оставим нагрузочным тестам."),
    "access": ("Права доступа всё ещё существуют.", "Контроль доступа пережил и этот эксперимент."),
    "timeout": ("Отвечает с энтузиазмом спящего сервера.", "Ожидание ответа перестало быть продуктивным."),
    "network": ("У сети сегодня собственные планы.", "Связность опять оказалась предположением."),
    "auth": ("Сервис решил, что мы недостаточно знакомы.", "На этот раз нас остановили у входа."),
    "upstream": ("Сервис внёс свой вклад в теорию отказов.", "У удалённой стороны своё понимание слова «работает»."),
    "format": ("Синтаксис оказался слишком амбициозным требованием.", "Пришло что-то, что API называет ответом."),
    "storage": ("Даже очередь не пережила встречу с реальностью.", "Хранилище решило взять паузу."),
    "missing": ("Догадки оставим отделу прогнозирования.", "Дайте мне один конкретный объект для эксперимента."),
    "duplicate": ("Два запроса не делают из одного MR два.", "Параллельную вселенную пока не открываем."),
    "status": ("Я заглянул в очередь. Она пережила ещё одну минуту.", "Снимок очереди. Даже у хаоса есть порядок."),
    "review": ("Посмотрим, что известно про этот MR.", "Сверился с машиной. У неё есть протокол."),
    "cancellation": ("Энтропия подождёт, пока вы подтвердите.", "Отмена тоже заслуживает проверки."),
    "callback_error": ("Даже у кнопки есть срок годности.", "Эта кнопка уже отработала своё."),
    "pending": ("Посмотрим, что нам оставили.", "Начнём с инвентаризации."),
    "tracker_pending": ("Сверим код с тем, что вообще собирались сделать.", "Попробую восстановить замысел по артефактам."),
    "git_pending": ("Теперь проверим, переживут ли допущения встречу с кодом.", "Посмотрим, что говорит сам diff."),
    "publish_pending": ("Замечания отправляются по месту назначения.", "Пора перенести наблюдения туда, где меняют код."),
    "task_choice": ("У этой истории несколько версий.", "Нужна одна версия событий."),
    "tracker_failed": ("Трекер решил остаться загадкой.", "Контекст сегодня участвует заочно."),
    "gitlab_failed": ("GitLab осложнил эксперимент на первом шаге.", "До содержимого MR ещё нужно добраться."),
    "git_failed": ("Репозиторий решил добавить к ревью отдельный квест.", "Код пока остался за дверью."),
    "review_failed": ("Ревью наткнулось на дефект в собственном процессе.", "Сегодня проверку не прошёл исполнитель."),
    "review_export_failed": ("Экспорт оказался отдельной проверкой на выживание.", "Артефакт ревью решил не материализоваться."),
    "publish_failed": ("GitLab с доставкой пока не договорился.", "У анализа и доставки, как выяснилось, разные судьбы."),
    "publish_stale": ("Ветка успела переписать историю.", "Код уже сменил версию событий."),
    "gitlab_loaded": ("Материалы есть. Исполнитель пока теоретический.", "Подготовка прошла. Аналитик в этой схеме отсутствует."),
    "result": ("Вот что получилось.", "Вот сводка после встречи с реальностью."),
    "unexpected": ("У системы нашлось своё мнение о запросе.", "Эксперимент дал результат. Просто не тот, который хотелось."),
}


def voiced(facts, dialogue=None, *, category="result", context=None):
    if dialogue:
        try:
            intro = " ".join(dialogue.style(facts, context).split())
            if intro and len(intro) + len(facts) + 2 <= 4096:
                return f"{intro}\n\n{facts}"
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, AttributeError) as exc:
            logger.warning("Dialogue style failed: %s", exc.code if isinstance(exc, HTTPError)
                           else type(exc).__name__)
    return f"{choice(VOICE[category])}\n\n{facts}"


def failure_voice(exc):
    if isinstance(exc, HTTPError):
        return {401: "auth", 403: "auth", 408: "timeout", 429: "rate", 504: "timeout"}.get(exc.code, "upstream")
    if isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
        return "timeout"
    if isinstance(exc, sqlite3.Error):
        return "storage"
    if isinstance(exc, OSError):
        return "network"
    if isinstance(exc, (ValueError, KeyError, TypeError, IndexError, AttributeError)):
        return "format"
    return "unexpected"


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
    include_images = os.getenv("TRACKER_INCLUDE_IMAGES", "true").strip().lower()
    if include_images not in {"true", "false"}:
        raise SystemExit("Set TRACKER_INCLUDE_IMAGES to true or false")
    return Tracker(token, org_id or cloud_org_id, cloud_org=bool(cloud_org_id),
                   include_images=include_images == "true")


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
    return make_reviewer(endpoint, model, token, os.getenv("REVIEW_ENGINE", "pr-agent"), {
        "prompt_file": os.getenv("REVIEW_PROMPT_FILE"),
        "image_model": os.getenv("REVIEW_IMAGE_MODEL"),
        **{name: int(os.environ["REVIEW_" + name.upper()]) for name in REVIEW_LIMITS
           if "REVIEW_" + name.upper() in os.environ},
    })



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


REVIEW_LIMITS = {"timeout": (900, 1, 7200), "ai_timeout": (180, 1, 1800), "retries": (1, 1, 10)}


def make_reviewer(endpoint, model, token, engine, values=None):
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or not url.path.endswith("/chat/completions")):
        raise ValueError("Укажите HTTPS endpoint Chat Completions.")
    if engine not in {"pr-agent", "python"} or not model:
        raise ValueError("Проверьте настройки исполнителя и модели.")
    if engine == "python":
        return Reviewer(endpoint, model, token)
    values = values or {}
    limits = {name: setting(values, name, *bounds) for name, bounds in REVIEW_LIMITS.items()}
    return AgentReviewer(endpoint, model, token, prompt_file=values.get("prompt_file"),
                         image_model=values.get("image_model"), **limits)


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
                   Tracker(secret(item["token_file"]), str(item["org_id"]), item.get("cloud_org", False),
                           include_images=item.get("include_images", True)))
            for name, item in config.get("tracker", {}).items()
        }
        reviewers = {
            name: make_reviewer(item["url"], item["model"], secret(item["token_file"]),
                                item.get("engine", "pr-agent"), item)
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
                           ("notice", "INTEGER NOT NULL DEFAULT 0"), ("running", "INTEGER NOT NULL DEFAULT 0")):
            if name not in columns:
                db.execute(f"ALTER TABLE review_jobs ADD COLUMN {name} {kind}")
        db.execute("""CREATE TABLE IF NOT EXISTS gitlab_results (
            update_id INTEGER PRIMARY KEY, snapshot TEXT, error TEXT
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS publications (
            update_id INTEGER NOT NULL, finding INTEGER NOT NULL, discussion_id TEXT NOT NULL,
            PRIMARY KEY (update_id, finding)
        )""")
        if "duplicate" not in {row[1] for row in db.execute("PRAGMA table_info(publications)")}:
            db.execute("ALTER TABLE publications ADD COLUMN duplicate INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE TABLE IF NOT EXISTS dialogue_turns (
            update_id INTEGER PRIMARY KEY, chat INTEGER, topic INTEGER, user INTEGER,
            created REAL, message TEXT, answer TEXT)""")
        db.execute("""CREATE INDEX IF NOT EXISTS dialogue_scope
            ON dialogue_turns(chat, topic, user, created)""")
        db.execute("""CREATE TABLE IF NOT EXISTS queue_confirmations (
            id INTEGER PRIMARY KEY, chat INTEGER, user INTEGER, expires REAL, targets TEXT)""")
    return db


def resolve_project(projects, key):
    if key in projects:
        return projects[key]
    legacy = [project for project in projects.values() if project.path == key]
    return legacy[0] if len(legacy) == 1 else None


def permits(project, user_id, chat_id, users, chats):
    return bool(project and user_id in users and
                (chat_id == user_id or (chat_id in chats and (project.chats is None or chat_id in project.chats))))


def enqueue(db, update_id, chat_id, user_id, project, iid, *, legacy_project=None, user_limit=2147483647, total_limit=2147483647):
    with db:
        result = db.execute("""INSERT INTO review_jobs (update_id, chat_id, user_id, project, mr_iid)
            SELECT ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM review_jobs
                WHERE project IN (?, ?) AND mr_iid = ?
                    AND status IN ('pending', 'tracker_pending', 'git_pending', 'publish_pending')
            ) AND (SELECT COUNT(*) FROM review_jobs WHERE user_id=? AND
                    status IN ('pending','tracker_pending','git_pending')) < ?
              AND (SELECT COUNT(*) FROM review_jobs WHERE
                    status IN ('pending','tracker_pending','git_pending')) < ?
            ON CONFLICT(update_id) DO NOTHING""",
                            (update_id, chat_id, user_id, project, iid, project, legacy_project, iid,
                             user_id, user_limit, total_limit))
        if result.rowcount != 1:
            replay, duplicate, user_full = db.execute("""SELECT
                EXISTS(SELECT 1 FROM review_jobs WHERE update_id=?),
                EXISTS(SELECT 1 FROM review_jobs WHERE project IN (?, ?) AND mr_iid=?
                    AND status IN ('pending','tracker_pending','git_pending','publish_pending')),
                (SELECT COUNT(*) FROM review_jobs WHERE user_id=?
                    AND status IN ('pending','tracker_pending','git_pending')) >= ?""",
                (update_id, project, legacy_project, iid, user_id, user_limit)).fetchone()
            if replay:
                outcome = "replay"
            elif duplicate:
                outcome = "duplicate"
            else:
                outcome = "user_limit" if user_full else "total_limit"
            logger.info("Queue enqueue skipped: job=%s project=%r mr=%s reason=%s", update_id, project, iid, outcome)
            return outcome
        waiting = db.execute("""SELECT 1 FROM review_jobs WHERE update_id != ?
            AND (running=1 OR status IN ('pending','tracker_pending','git_pending','publish_pending'))
            LIMIT 1""", (update_id,)).fetchone()
    outcome = "waiting" if waiting else "ready"
    logger.info("Queue enqueued: job=%s project=%r mr=%s state=%s", update_id, project, iid, outcome)
    return outcome


def save(db, job_id, status, snapshot=None, error=None, notice=False):
    with db:
        changed = db.execute("""UPDATE review_jobs SET status=?, notice=?
            WHERE update_id=? AND status != 'cancelled'""", (status, notice, job_id))
        if not changed.rowcount:
            return
        db.execute("""INSERT INTO gitlab_results (update_id, snapshot, error) VALUES (?, ?, ?)
            ON CONFLICT(update_id) DO UPDATE SET snapshot=excluded.snapshot, error=excluded.error""",
                   (job_id, json.dumps(snapshot, ensure_ascii=False) if snapshot is not None else None, error))
    logger.info("Queue status saved: job=%s status=%s notice_pending=%s", job_id, status, notice)


class StaleReview(RuntimeError):
    pass


def require_current(project, snapshot):
    source_check = {"task_source": lambda mr: saved_task_source(project, mr)} if "task_source" in snapshot else {}
    if not project.gitlab.is_current(project.path, snapshot, **source_check):
        raise StaleReview("Версия MR или ссылка на задачу изменилась. Запустите ревью заново.")


def error_message(exc):
    if isinstance(exc, HTTPError):
        return f"Сервис вернул HTTP {exc.code}."
    if isinstance(exc, (TimeoutError, URLError)):
        return "Сервис недоступен или истекло время ожидания."
    if isinstance(exc, (GitError, ReviewError, StaleReview)):
        return str(exc)
    return "Не удалось обработать ответ сервиса или прочитать данные."


PUBLICATION_MARKER = re.compile(r"<!-- review-bot:[a-f0-9]{32}:\d+ -->\s*$")


def publication_notes(project, iid, writer_id):
    for discussion in project.gitlab.discussions(project.path, iid):
        notes = discussion["notes"]
        if not notes:
            continue
        note = notes[0]
        if (note.get("author") or {}).get("id") != writer_id:
            continue
        body = note.get("body") or ""
        if marker := PUBLICATION_MARKER.search(body):
            yield discussion["id"], marker.group().strip(), body[:marker.start()].strip(), note


def find_publications(notes, markers):
    indexed = {}
    for discussion_id, marker, _, _ in notes:
        if marker in markers:
            indexed[marker] = discussion_id
    return indexed


def find_duplicate(reviewer, notes, body, position):
    paths = {position.get("old_path"), position.get("new_path")} - {None}
    candidates = []
    coordinates = ("base_sha", "start_sha", "head_sha", "old_path", "new_path", "old_line", "new_line")
    for discussion_id, _, existing_body, note in notes:
        existing = note.get("position") or {}
        if (not note.get("resolvable") or note.get("resolved")
                or not paths.intersection((existing.get("old_path"), existing.get("new_path")))):
            continue
        if body == existing_body and all(position.get(key) == existing.get(key) for key in coordinates):
            return discussion_id
        candidates.append({
            "id": discussion_id, "body": existing_body,
            "position": {key: existing.get(key) for key in coordinates},
        })
    if candidates and reviewer:
        return reviewer.find_duplicate(body, position, candidates)
    return None


def publish(db, job_id, project, snapshot):
    result = snapshot["review"]
    require_current(project, {**snapshot, "diff_refs": result["diff_refs"], "version_id": result["version_id"]})
    findings = result["findings"]
    confirmed = dict(db.execute("SELECT finding, discussion_id FROM publications WHERE update_id=?", (job_id,)))
    pending = {f"<!-- review-bot:{snapshot['publication_key']}:{index} -->": index
               for index in range(len(findings)) if index not in confirmed}
    logger.info("GitLab publication started: job=%s mr=%s findings=%d pending=%d",
                job_id, snapshot["iid"], len(findings), len(pending))
    if not pending:
        return

    def record(index, discussion_id, *, duplicate=False):
        with db:
            db.execute("""INSERT OR IGNORE INTO publications (update_id, finding, discussion_id, duplicate)
                VALUES (?, ?, ?, ?)""", (job_id, index, discussion_id, duplicate))
        logger.info("GitLab publication recorded: job=%s finding=%d duplicate=%s", job_id, index + 1, duplicate)

    writer_id = project.gitlab.writer_id()
    iid = snapshot["iid"]
    notes = list(publication_notes(project, iid, writer_id))
    recovered = find_publications(notes, pending)
    for marker, index in pending.items():
        logger.info("GitLab publication processing: job=%s finding=%d/%d", job_id, index + 1, len(findings))
        if marker in recovered:
            record(index, recovered[marker])
            continue
        finding = findings[index]
        level = {"minor": "Мелкое", "major": "Существенное",
                 "critical": "Критическое", "unknown": "Серьёзность не указана"}[finding["severity"]]
        body = f"**{level}. {finding['title']}**\n\n{finding['body']}"
        if finding.get("suggestion") is not None:
            suggestion = finding["suggestion"]
            body += f"\n\n```suggestion:-0+0\n{suggestion}\n```"
        position = finding["position"]
        duplicate = find_duplicate(project.reviewer, notes, body, position)
        require_current(project, snapshot)
        if duplicate is not None:
            record(index, duplicate, duplicate=True)
            continue
        try:
            discussion_id = project.gitlab.discuss(project.path, iid, f"{body}\n\n{marker}", position)
        except (OSError, KeyError, ValueError):
            discussion_id = find_publications(publication_notes(project, iid, writer_id), {marker}).get(marker)
            if discussion_id is None:
                raise
        record(index, discussion_id)


def task_source(project, snapshot):
    if project.tracker is None:
        return None
    return find_task_keys(snapshot.get("title") or "", snapshot.get("description") or "",
                          snapshot.get("source_branch") or "",
                          project.tracker_host, project.task_pattern)


def saved_task_source(project, snapshot):
    if "task_source" in snapshot:
        return snapshot["task_source"]
    return task_source(project, snapshot)


def task_status(project, snapshot):
    keys = task_source(project, snapshot)
    snapshot["task_source"] = keys
    if keys is None:
        snapshot["context_reason"] = "unconfigured"
        return "awaiting_context"
    if len(keys) != 1:
        snapshot["context_reason"] = "ambiguous" if keys else "missing"
        snapshot["task_choices"] = keys
        return "awaiting_context"
    snapshot["task_key"] = keys[0]
    return "tracker_pending"


def load_context(project, snapshot):
    describe_image = project.reviewer.describe_image if isinstance(project.reviewer, AgentReviewer) else None
    key = snapshot["task_key"]
    for attempt in range(2):
        try:
            logger.info("Tracker context started: task=%r attempt=%d", key, attempt + 1)
            snapshot["task_context"] = project.tracker.context(key, describe_image=describe_image)
            snapshot["task_url"] = f"https://{project.tracker_host}/{quote(key, safe='')}"
            logger.info("Tracker context loaded: task=%r", key)
            return "git_pending"
        except TrackerIssueNotFound:
            logger.warning("Tracker task not found: task=%r", key)
            snapshot["context_reason"] = "not_found"
            break
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            transient = (exc.code in {408, 429, 500, 502, 503, 504} if isinstance(exc, HTTPError)
                         else isinstance(exc, (URLError, TimeoutError, ConnectionError)))
            logger.warning("Tracker context failed: task=%r attempt=%d error_type=%s http_status=%s retry=%s",
                           key, attempt + 1, type(exc).__name__,
                           exc.code if isinstance(exc, HTTPError) else "-", transient and attempt == 0)
            if transient and attempt == 0:
                time.sleep(2)
                continue
            snapshot["context_reason"] = "load_failed"
            snapshot["context_error"] = (
                "Трекер отклонил запрос из-за прав доступа."
                if isinstance(exc, HTTPError) and exc.code in {401, 403} else error_message(exc)
            )
            break
    return "awaiting_context"


def context_prompt(snapshot):
    reason = snapshot.get("context_reason")
    key = snapshot.get("task_key")
    if reason == "unconfigured":
        return "Яндекс Трекер для этого проекта не настроен. Доступно ревью изменений кода."
    if reason == "missing":
        text = ("В описании MR нет ссылки на задачу в Яндекс Трекере, "
                "а в заголовке и имени исходной ветки нет ключа задачи.")
    elif reason == "ambiguous" or snapshot.get("task_choices"):
        keys = ", ".join(snapshot["task_choices"])
        text = f"В MR найдено несколько ключей задач Яндекс Трекера ({keys})."
    elif reason == "not_found":
        text = f"Яндекс Трекер не нашёл задачу {key}."
    else:
        error = snapshot.get("context_error") or snapshot.get("tracker_error", "")
        return f"Не удалось загрузить задачу {key} из Яндекс Трекера. {error}"
    return f"{text} Укажите одну ссылку на нужную задачу в описании MR и запустите ревью заново."


CONTEXT_WAIT = ("awaiting_context", "task_choice", "tracker_failed")


def refresh_context_request(db, project, legacy, job_id, chat, user, snapshot):
    previous = db.execute("""SELECT j.update_id, j.chat_id, j.user_id, r.snapshot
        FROM review_jobs j JOIN gitlab_results r USING(update_id)
        WHERE j.project IN (?, ?) AND j.mr_iid=? AND j.status IN (?, ?, ?)
        ORDER BY j.update_id DESC LIMIT 1""",
                          (project.key, legacy, str(snapshot["iid"]), *CONTEXT_WAIT)).fetchone()
    if not previous:
        return False
    old_id, old_chat, old_user, raw = previous
    old = json.loads(raw)
    same_source = saved_task_source(project, old) == snapshot["task_source"]
    with db:
        if same_source and old["diff_refs"] == snapshot["diff_refs"] and (old_chat, old_user) == (chat, user):
            updated = db.execute("""UPDATE review_jobs SET notice=1
                WHERE update_id=? AND status IN (?, ?, ?)""", (old_id, *CONTEXT_WAIT))
            if updated.rowcount:
                db.execute("UPDATE review_jobs SET status='cancelled' WHERE update_id=?", (job_id,))
                return True
            return False
        db.execute("""UPDATE review_jobs SET status='cancelled', notice=0
            WHERE update_id=? AND status IN (?, ?, ?)""", (old_id, *CONTEXT_WAIT))
        if same_source and old.get("context_reason") in {"not_found", "load_failed"}:
            for name in ("context_reason", "context_error"):
                if name in old:
                    snapshot[name] = old[name]
    return False


def review_provenance(snapshot, tracker_host="tracker.yandex.ru"):
    head = snapshot.get("diff_refs", {}).get("head_sha")
    text = f"\nSHA проверенной версии {head}." if head else ""
    if task := snapshot.get("task_context"):
        key = task["key"]
        url = snapshot.get("task_url") or f"https://{tracker_host}/{quote(key, safe='')}"
        return f"{text}\nЗадача {key} · {task['summary']}\n{url}"
    return f"{text}\nТребования задачи не проверялись."


def chartime(started):
    seconds = max(0, int(time.time() - started)) if started else 0
    return f"{seconds // 60} мин {seconds % 60} с"


def publication_counts(db, job_id):
    return db.execute("""SELECT COUNT(*) - COALESCE(SUM(duplicate), 0), COALESCE(SUM(duplicate), 0)
        FROM publications WHERE update_id=?""", (job_id,)).fetchone()


def review_summary(snapshot, status, confirmed, duplicates=0):
    result = snapshot["review"]
    coverage = result["coverage"]
    findings = result["findings"]
    count = len(findings)
    major = sum(item["severity"] in {"major", "critical"} for item in findings)
    critical = any(item["severity"] == "critical" for item in findings)
    unknown = sum(item["severity"] == "unknown" for item in findings)
    if status == "publish_failed":
        text = f"Анализ сохранён. Опубликовано {confirmed} из {count} замечаний."
    elif status == "publish_stale":
        text = f"Версия MR или ссылка на задачу изменилась. Опубликовано {confirmed} из {count} замечаний. Запустите ревью повторно."
    elif coverage["partial"]:
        text = f"⚠️ Ревью частичное. Охват файлов {coverage['files_reviewed']} из {coverage['files_in_snapshot']}."
        if coverage["failed_chunks"]:
            text += f" Сбоев частей: {coverage['failed_chunks']}."
        if coverage["attachments_unavailable"]:
            text += f" Без содержимого вложений: {len(coverage['attachments_unavailable'])}."
            reasons = dict.fromkeys(item["reason"] for item in coverage["attachments_unavailable"] if item.get("reason"))
            if reasons:
                text += " " + ", ".join(reasons) + "."
        if coverage.get("tracker_unavailable"):
            text += " Трекер недоступен."
        if coverage.get("tracker_truncated"):
            text += " Контекст Трекера усечён."
        if coverage["rejected_findings"]:
            text += f" Без привязки к diff: {coverage['rejected_findings']}."
    elif result["recommendation"] == "changes_required" or major:
        verdict = "⛔ Нельзя merge" if critical else "⚠️ Можно merge после исправлений"
        text = f"{verdict}. Нужны исправления. Существенных замечаний: {major}."
    elif result["recommendation"] == "needs_review" or unknown:
        text = "⚠️ Нужна ручная проверка."
    elif status == "published":
        text = "✅ Можно merge. Ревью завершено."
    else:
        text = "✅ Можно merge. Анализ завершён."
    if status not in {"publish_failed", "publish_stale"}:
        if coverage["partial"] and result["recommendation"] == "needs_review" and not major:
            text += " Нужна ручная проверка."
        if status == "published" and count:
            text += f" Опубликовано {confirmed} из {count} замечаний."
        if not coverage["partial"] and not count and result["recommendation"] == "no_concerns_found":
            text += " Существенных замечаний нет. Подозрительно спокойно."
        elif count and not major and not unknown:
            text += f" Мелких замечаний: {count}. Цивилизация переживёт."
        if unknown:
            text += f" Без оценки серьёзности: {unknown}."
    if count:
        text += f" Всего замечаний по ревью: {count}."
    if duplicates:
        text += f" Уже есть в МР: {duplicates}."
    return text


REVIEW_RESULT_STATUSES = {"awaiting_publish", "publish_pending", "publish_failed",
                          "publish_stale", "published", "analysis_only", "review_control"}


def review_buttons(project, job_id, status):
    buttons = [[{"text": "Скачать отчёт (.md)", "callback_data": f"report:{job_id}"}]]
    if (project and project.publication == "manual" and project.gitlab.write_token
            and status in {"awaiting_publish", "publish_failed"}):
        label = "Опубликовать в МР" if status == "awaiting_publish" else "Повторить публикацию"
        buttons.append([{"text": label, "callback_data": f"publish:{job_id}"}])
    return buttons


def review_markdown(snapshot, status, counts, link, iid, tracker_host):
    lines = [f"# Ревью МР !{iid}", "", f"[Открыть МР]({link})", ""]
    result = snapshot["review"]
    if isinstance(result, str):
        return "\n".join([*lines, result, ""])
    lines.extend([review_summary(snapshot, status, *counts) + review_provenance(snapshot, tracker_host), ""])
    if requirements := result.get("requirements"):
        statuses = {"met": "✅ Выполнено", "partial": "⚠️ Частично",
                    "unmet": "❌ Не выполнено", "unverified": "❓ Требует проверки"}

        def table_cell(value):
            return re.sub(r"([\\|`*_\[\]])", r"\\\1", escape(" ".join(value.split())))

        lines.extend(["## Соответствие требованиям", "",
                      "| Требование | Статус | Основание |", "| --- | --- | --- |"])
        for row in requirements:
            criterion = table_cell(row["criterion"])
            evidence = table_cell(row["evidence"])
            lines.append(f"| {criterion} | {statuses[row['status']]} | {evidence} |")
        lines.append("")
    levels = {"minor": "Мелкое", "major": "Существенное",
              "critical": "Критическое", "unknown": "Серьёзность не указана"}
    for index, finding in enumerate(result["findings"], 1):
        position = finding["position"]
        side = "new" if position.get("new_line") is not None else "old"
        start = position[f"{side}_line"]
        end = finding.get("end_line", start)
        location = f"{position[f'{side}_path']}:{start}" + (f"–{end}" if end != start else "")
        if side == "old":
            location += " (старая версия)"
        lines.extend([f"## {index}. {finding['title']}", "",
                      f"{levels[finding['severity']]} · `{location}`", "", finding["body"], ""])
        if finding.get("suggestion") is not None:
            lines.extend(["Предложение по исправлению", "", "```", finding["suggestion"], "```", ""])
    return "\n".join(lines)


def send_notice(db, token, job_id, chat, project, iid, status, snapshot, error, started, dialogue=None):
    logger.info("Telegram notice started: job=%s mr=%s status=%s", job_id, iid, status)
    buttons = []
    if status in CONTEXT_WAIT:
        text = context_prompt(snapshot)
        buttons = [[{"text": "Проверить без задачи", "callback_data": f"code:{job_id}"},
                    {"text": "Отменить ревью", "callback_data": f"context_cancel:{job_id}"}]]
    elif status in {"awaiting_publish", "publish_failed", "publish_stale", "published", "analysis_only"}:
        text = review_summary(snapshot, status, *publication_counts(db, job_id))
        text += review_provenance(snapshot, project.tracker_host if project else "tracker.yandex.ru")
        if error:
            text += f" {error}"
        buttons = review_buttons(project, job_id, status)
    elif status == "review_control":
        text = "Анализ контрольным Python-клиентом завершён. Результат сохранён."
        text += review_provenance(snapshot, project.tracker_host if project else "tracker.yandex.ru")
        buttons = review_buttons(project, job_id, status)
    elif status == "gitlab_loaded":
        text = "Контекст и рабочая копия сохранены. Исполнитель ревью не настроен."
    else:
        text = error or "Не удалось выполнить задание."
    link = project.gitlab.link(project.path, iid) if project else ""
    label = f"MR !{iid}"
    if link and status != "denied":
        buttons.append([{"text": label, "url": link}])
    params = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    category = "access" if status == "denied" else status if status in VOICE else "result"
    message = voiced(f"{label} · {text} ({chartime(started)})", dialogue, category=category)
    if notify(token, chat, message, **params):
        with db:
            db.execute("UPDATE review_jobs SET notice=0 WHERE update_id=? AND status=?", (job_id, status))
        logger.info("Telegram notice sent: job=%s mr=%s status=%s", job_id, iid, status)
        return True
    return False


def run_job(db, job, projects, token, users, chats, dialogue=None, *, first_stage=False):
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
    if first_stage and status != "publish_pending":
        notify(token, chat, voiced(f"MR !{iid} · Взял в работу.", dialogue, category="pending"))
    head = (snapshot or {}).get("diff_refs", {}).get("head_sha")
    logger.info("job=%s project=%s mr=%s head=%s stage=%s", job_id, key, iid, head, status)
    begin = time.monotonic()
    try:
        if status == "pending":
            snapshot = project.gitlab.snapshot(project.path, iid)
            logger.info("GitLab snapshot loaded: job=%s project=%r mr=%s", job_id, key, iid)
            next_status = task_status(project, snapshot)
            legacy = project.path if resolve_project(projects, project.path) is project else None
            if "task_source" in snapshot and refresh_context_request(db, project, legacy, job_id, chat, user, snapshot):
                return
            if snapshot.get("context_reason") in {"not_found", "load_failed"}:
                next_status = "awaiting_context"
            save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
        elif status == "tracker_pending":
            next_status = load_context(project, snapshot)
            save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
        elif status == "git_pending":
            if not (snapshot.get("task_context") or snapshot.get("confirmed_without_task")):
                next_status = task_status(project, snapshot)
                save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
                return
            if snapshot.get("confirmed_without_task") and not project.gitlab.is_current(
                    project.path, snapshot, task_source=lambda mr: saved_task_source(project, mr)):
                raise StaleReview("Версия MR или ссылка на задачу изменилась. Запустите ревью заново.")
            with project.repositories.checkout(project.path, iid, snapshot["diff_refs"]) as checkout:
                logger.info("Git checkout ready: job=%s project=%r mr=%s", job_id, key, iid)
                if isinstance(project.reviewer, AgentReviewer):
                    result = project.reviewer.review(
                        project.gitlab, snapshot, project.path,
                        cancelled=lambda: db.execute("SELECT status FROM review_jobs WHERE update_id=?",
                                                     (job_id,)).fetchone()[0] == "cancelled",
                    )
                    snapshot["review"] = result
                    snapshot["publication_key"] = uuid4().hex
                    if (project.publication == "disabled" or not project.gitlab.write_token
                            or (project.publication == "auto" and user is None)):
                        next_status = "analysis_only"
                    elif project.publication == "auto" and result["findings"]:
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
        logger.warning("job=%s status=%s error_type=%s http_status=%s", job_id, failed, type(exc).__name__,
                       exc.code if isinstance(exc, HTTPError) else "-")
    finally:
        head = (snapshot or {}).get("diff_refs", {}).get("head_sha")
        logger.info("job=%s project=%s mr=%s head=%s stage=%s seconds=%.1f",
                    job_id, key, iid, head, status, time.monotonic() - begin)
        if status == "publish_pending":
            confirmed, duplicates = publication_counts(db, job_id)
            logger.info("job=%s published=%s duplicates=%s pending=%s", job_id, confirmed, duplicates,
                        len(snapshot["review"]["findings"]) - confirmed - duplicates)


def work_once(db, projects, token, users, chats, dialogue=None):
    job = db.execute("""SELECT j.update_id, j.chat_id, j.user_id, j.project, j.mr_iid,
            j.status, j.started, r.snapshot
        FROM review_jobs j LEFT JOIN gitlab_results r USING(update_id)
        WHERE j.running=0 AND j.status IN ('pending','tracker_pending','git_pending','publish_pending')
        ORDER BY j.update_id LIMIT 1""").fetchone()
    if job:
        started = job[6] or time.time()
        with db:
            claimed = db.execute("""UPDATE review_jobs SET started=?, running=1
                WHERE update_id=? AND status=? AND running=0""", (started, job[0], job[5])).rowcount
        if claimed:
            logger.info("Queue claimed: job=%s project=%r mr=%s stage=%s", job[0], job[3], job[4], job[5])
            try:
                run_job(db, (*job[:6], started, job[7]), projects, token, users, chats, dialogue,
                        first_stage=job[6] is None)
            finally:
                with db:
                    db.execute("UPDATE review_jobs SET running=0 WHERE update_id=?", (job[0],))

    notices = db.execute("""SELECT j.update_id, j.chat_id, j.project, j.mr_iid, j.status,
            r.snapshot, r.error, j.started
        FROM review_jobs j JOIN gitlab_results r USING(update_id)
        WHERE j.notice=1 ORDER BY j.update_id""").fetchall()
    for job_id, chat, key, iid, status, raw, error, started in notices:
        send_notice(db, token, job_id, chat, resolve_project(projects, key), iid,
                    status, json.loads(raw) if raw else None, error, started, dialogue)
    return job is not None


REVIEW_QUEUE = {"pending": "Собираю контекст", "tracker_pending": "Собираю контекст",
                "git_pending": "Проверяю код"}


def queue_entries(db, projects, user, chat, users, chats):
    rows = db.execute("""SELECT update_id, project, mr_iid, status, started, running, user_id
        FROM review_jobs WHERE chat_id=? AND status IN ('pending','tracker_pending','git_pending')
        ORDER BY update_id""", (chat,))
    return [
        {"id": job, "project": project, "mr": iid, "stage": REVIEW_QUEUE[status] if running else "В очереди",
         "running": bool(running), "code_running": bool(running and status == "git_pending"
                                                        and isinstance(projects[project].reviewer, AgentReviewer)),
         "elapsed": chartime(started), "mine": owner == user}
        for job, key, iid, status, started, running, owner in rows
        if permits(resolved := resolve_project(projects, key), user, chat, users, chats)
        for project in (resolved.key,)
    ]


def queue_target(target, entries):
    iid = re.fullmatch(r"!?([1-9][0-9]*)", target)
    if target.startswith("!"):
        return [entry for entry in entries if iid and entry["mr"] == iid[1]]
    if iid:
        return [entry for entry in entries if str(entry["id"]) == target or entry["mr"] == iid[1]]
    host = extract_host(target)
    mr = parse_mr(target, host)
    return [entry for entry in entries if mr and entry["project"] == f"{host}/{mr[0]}" and entry["mr"] == mr[1]]


USER_QUEUE_LIMIT = "Достигнут ваш лимит одновременных ревью"
TOTAL_QUEUE_LIMIT = "Общая очередь ревью заполнена"


def start_dialogue_review(db, update_id, chat, user, target, projects, users, chats, limits,
                          *, rerun=False, status_only=False):
    number = re.fullmatch(r"!?([1-9][0-9]*)", target)
    if number:
        allowed = [p for p in projects.values() if permits(p, user, chat, users, chats)]
        if len(allowed) != 1:
            return "Укажите ссылку на MR. По одному номеру проект не определить.", []
        project, iid = allowed[0], number[1]
    else:
        host = extract_host(target)
        mr = parse_mr(target, host)
        if not mr:
            return "Нужна ссылка на MR или его номер.", []
        project, iid = projects.get(f"{host}/{mr[0]}"), mr[1]
        if not permits(project, user, chat, users, chats):
            return "Проект не разрешён для этого чата.", []
    legacy = project.path if resolve_project(projects, project.path) is project else None
    if db.execute("SELECT 1 FROM review_jobs WHERE update_id=?", (update_id,)).fetchone():
        return f"MR !{iid} · В очереди", []
    active = db.execute("""SELECT status, started FROM review_jobs WHERE project IN (?, ?) AND mr_iid=?
        AND status IN ('pending','tracker_pending','git_pending','publish_pending') LIMIT 1""",
                        (project.key, legacy, iid)).fetchone()
    if active:
        if active[1] is not None and (status_only or active[0] in {"pending", "tracker_pending"}):
            status, started = active
            stage = REVIEW_QUEUE.get(status, "Публикую замечания")
            return f"MR !{iid} · {stage} ({chartime(started)})", []
        return f"MR !{iid} · Уже в очереди или обрабатывается.", []
    if status_only:
        waiting = db.execute("""SELECT r.snapshot FROM review_jobs j JOIN gitlab_results r USING(update_id)
            WHERE j.project IN (?, ?) AND j.mr_iid=? AND j.status IN (?, ?, ?)
            ORDER BY j.update_id DESC LIMIT 1""", (project.key, legacy, iid, *CONTEXT_WAIT)).fetchone()
        if waiting:
            return f"MR !{iid} · Ожидаю решения о ревью без задачи. {context_prompt(json.loads(waiting[0]))}", []
    if not rerun:
        for job, old_chat, status, raw in db.execute("""SELECT j.update_id,j.chat_id,j.status,r.snapshot
            FROM review_jobs j JOIN gitlab_results r USING(update_id)
            WHERE j.project IN (?, ?) AND j.mr_iid=?
            AND j.status IN ('awaiting_publish','publish_failed','published','analysis_only','review_control')
            ORDER BY j.update_id DESC LIMIT 1""", (project.key, legacy, iid)).fetchall():
            snapshot = json.loads(raw)
            source_check = {"task_source": lambda mr: saved_task_source(project, mr)} if "title" in snapshot else {}
            if not project.gitlab.is_current(project.path, snapshot, **source_check):
                break
            buttons = review_buttons(project, job, status) if old_chat == chat else []
            if status == "review_control":
                return (f"MR !{iid} · Результат контрольного ревью уже сохранён."
                        + review_provenance(snapshot, project.tracker_host), buttons)
            return (f"MR !{iid} · {review_summary(snapshot, status, *publication_counts(db, job))}"
                    + review_provenance(snapshot, project.tracker_host), buttons)
    if status_only:
        return f"MR !{iid} · Для текущей версии diff результата ревью нет.", []
    queued = enqueue(db, update_id, chat, user, project.key, iid, legacy_project=legacy,
                     user_limit=limits["user_jobs"], total_limit=limits["total_jobs"])
    if queued == "ready":
        return "", []
    if queued == "waiting":
        return f"MR !{iid} · Поставил в очередь.", []
    if queued == "user_limit":
        return (f"MR !{iid} · {USER_QUEUE_LIMIT} ({limits['user_jobs']}). "
                "В лимит входят задания в работе и в очереди. "
                "Отправьте MR снова, когда освободится место.", [])
    if queued == "total_limit":
        return f"MR !{iid} · {TOTAL_QUEUE_LIMIT}. Попробуйте позже.", []
    if queued == "replay":
        return f"MR !{iid} · В очереди", []
    return f"MR !{iid} · Уже в очереди или обрабатывается.", []


def dialogue_action(db, update_id, chat, user, decision, dialogue, projects, users, chats):
    action, target = decision["action"], decision["target"].strip()
    if action == "reply":
        return decision["text"].strip()[:3000] or "Что нужно сделать?", []
    if action in {"review", "rerun_review", "review_status"}:
        return start_dialogue_review(db, update_id, chat, user, target, projects, users, chats, dialogue.limits,
                                     rerun=action == "rerun_review", status_only=action == "review_status")
    entries = queue_entries(db, projects, user, chat, users, chats)
    if action == "status":
        lines = [f"!{e['mr']} · {e['stage']} · {e['elapsed']} · задание {e['id']}" for e in entries[:20]]
        if len(entries) > 20:
            lines.append(f"И ещё {len(entries) - 20}.")
        return "\n".join(lines) or "Очередь этого чата пуста.", []
    admin = user in dialogue.admins
    if action != "cancel_waiting" and not admin:
        return "Для этого действия нужны права администратора бота.", []
    if action == "stop_current":
        entries = [entry for entry in entries if entry["code_running"]]
        if target:
            entries = queue_target(target, entries)
    else:
        entries = [entry for entry in entries if not entry["running"] and (admin or entry["mine"])]
        if action == "cancel_waiting":
            entries = queue_target(target, entries)
            if len(entries) > 1:
                return "Уточните проект или ID задания.", []
    if not entries:
        return "Подходящих заданий в очереди этого чата нет.", []
    targets = [[entry["id"], action] for entry in entries]
    with db:
        db.execute("INSERT OR REPLACE INTO queue_confirmations VALUES (?, ?, ?, ?, ?)",
                   (update_id, chat, user, time.time() + dialogue.limits["confirmation_seconds"], json.dumps(targets)))
    prompt = (f"Отменить ожидающие задания этого чата ({len(targets)})?" if action == "clear_queue"
              else f"Отменить ревью MR !{entries[0]['mr']}?")
    return prompt, [[{"text": "Подтвердить", "callback_data": f"cancel:{update_id}"}]]


def confirm_queue_action(db, confirmation, chat, user, dialogue, projects, users, chats):
    if user not in users or (chat != user and chat not in chats):
        return "Действие недоступно."
    with db:
        row = db.execute("""DELETE FROM queue_confirmations WHERE id=? AND chat=? AND user=?
            AND expires>=? RETURNING targets""", (confirmation, chat, user, time.time())).fetchone()
        if not row:
            return "Подтверждение устарело или уже обработано."
        entries = {entry["id"]: entry for entry in queue_entries(db, projects, user, chat, users, chats)}
        cancelled = 0
        for job, action in json.loads(row[0]):
            running = action == "stop_current"
            entry = entries.get(job)
            if not entry or entry["running"] != running:
                continue
            admin = user in dialogue.admins
            if action in {"clear_queue", "stop_current"} and not admin:
                continue
            if (running and not entry["code_running"]) or (not running and not (admin or entry["mine"])):
                continue
            cancelled += db.execute("UPDATE review_jobs SET status='cancelled', notice=0 WHERE update_id=?",
                                    (job,)).rowcount
            logger.info("Queue cancellation recorded: job=%s action=%s", job, action)
    return f"Отменено заданий: {cancelled}." if cancelled else "Эти задания уже сменили статус."


def handle_dialogue(db, token, chat, user, message, update_id, text, dialogue, projects, users, chats, username):
    now = time.time()
    topic = message.get("message_thread_id") or 0
    links = {"reply_parameters": {"message_id": message["message_id"]}}
    stored = db.execute("SELECT 1 FROM dialogue_turns WHERE update_id=?", (update_id,)).fetchone()
    if stored:
        return
    limits = dialogue.limits
    last_minute = db.execute("SELECT COUNT(*) FROM dialogue_turns WHERE user=? AND created>=?",
                             (user, now - 60)).fetchone()[0]
    if last_minute >= limits["requests_per_minute"]:
        notify(token, chat, voiced("Слишком много обращений. Попробуйте через минуту.", category="rate"), **links)
        return
    history = db.execute("""SELECT message, answer FROM dialogue_turns WHERE chat=? AND topic=? AND user=?
        AND created>=? ORDER BY update_id DESC LIMIT ?""",
                         (chat, topic, user, now - limits["history_seconds"], limits["history_messages"])).fetchall()
    reply = message.get("reply_to_message", {})
    if not reply.get("from", {}).get("is_bot") or reply["from"].get("username", "").lower() != username:
        reply = {}
    reply_text = reply.get("text") or reply.get("caption") or ""
    reply_links = [button["url"] for row in reply.get("reply_markup", {}).get("inline_keyboard", [])
                   for button in row if button.get("url") and mr_links(button["url"])]
    if reply_links:
        reply_text = "\n".join([*reply_links, reply_text])
    context = {"message": text[:limits["context_chars"] // 3],
               "reply": reply_text[:limits["context_chars"] // 3],
               "history": []}
    for turn in history:
        candidate = [turn, *context["history"]]
        if len(json.dumps({**context, "history": candidate}, ensure_ascii=False)) > limits["context_chars"]:
            break
        context["history"] = candidate
    try:
        decision = dialogue.decide(context)
        action = decision["action"]
        category = {"review": "review", "rerun_review": "review", "review_status": "status",
                    "status": "status", "reply": "format"}.get(action, "cancellation")
        links_in_message = mr_links(text) if action in {"review", "rerun_review", "review_status"} else []
        if len(links_in_message) > 1:
            answer, buttons = "Отправьте одну ссылку на MR.", []
            category = "missing"
        else:
            if links_in_message:
                decision = {**decision, "target": links_in_message[0]}
            answer, buttons = dialogue_action(db, update_id, chat, user, decision, dialogue, projects, users, chats)
    except HTTPError as exc:
        logger.warning("Dialogue request failed: HTTP %s", exc.code)
        answer, buttons = voiced(f"Сервис вернул HTTP {exc.code}.", category=failure_voice(exc)), []
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, AttributeError, sqlite3.Error) as exc:
        logger.warning("Dialogue request failed: %s", type(exc).__name__)
        answer, buttons = voiced("Не удалось обработать обращение. Попробуйте ещё раз.",
                                category=failure_voice(exc)), []
    else:
        if decision["action"] != "reply":
            if answer and category not in {"review", "status"}:
                answer = voiced(answer, dialogue, category=category, context=context)
        elif not decision["text"].strip():
            answer = voiced(answer, category="format")
    with db:
        db.execute("INSERT INTO dialogue_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (update_id, chat, topic, user, now, context["message"], answer))
        db.execute("UPDATE dialogue_turns SET message='', answer='' WHERE created<? AND message!=''",
                   (now - limits["history_seconds"],))
        db.execute("DELETE FROM queue_confirmations WHERE expires<?", (now,))
    if buttons:
        links["reply_markup"] = {"inline_keyboard": buttons}
    if answer:
        notify(token, chat, answer, **links)


def handle_message(db, token, message, update_id, username, projects, users, chats, dialogue=None):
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
        if dialogue is None and (mentioned or replied):
            links = mr_links(text)
            if len(links) > 1:
                notify(token, chat_id, voiced("Отправьте одну ссылку на MR.", category="missing"),
                       reply_parameters={"message_id": message["message_id"]})
                return
            if links:
                link = links[0]
    if dialogue:
        handle_dialogue(db, token, chat_id, user_id, message, update_id, text, dialogue, projects, users, chats, username)
        return
    host = extract_host(link)
    mr = parse_mr(link, host)
    project = projects.get(f"{host}/{mr[0]}") if mr else None
    if not mr:
        reply = voiced("Для ревью отправьте ссылку на MR.", category="missing")
    elif not permits(project, user_id, chat_id, users, chats):
        reply = voiced("Проект не разрешён для этого чата.", category="access")
    else:
        legacy_project = project.path if resolve_project(projects, project.path) is project else None
        queued = enqueue(db, update_id, chat_id, user_id, project.key, mr[1], legacy_project=legacy_project)
        if queued in {"ready", "waiting"}:
            if queued == "ready":
                return
            reply = voiced(f"MR !{mr[1]} · Поставил в очередь.", category="pending")
        elif queued == "replay":
            return
        else:
            reply = voiced(f"MR !{mr[1]} · Уже в очереди или обрабатывается.", category="duplicate")
    notify(token, chat_id, reply, reply_parameters={"message_id": message["message_id"]})


CALLBACK = re.compile(r"(code|context_cancel|publish|report):([0-9]{1,18})")


def send_review_report(db, token, query, project, job_id, iid, status, snapshot):
    message = query["message"]
    params = {"chat_id": message["chat"]["id"]}
    if message.get("message_thread_id"):
        params["message_thread_id"] = message["message_thread_id"]
    try:
        markdown = review_markdown(snapshot, status, publication_counts(db, job_id),
                                   project.gitlab.link(project.path, iid), iid, project.tracker_host)
        telegram(token, "sendDocument", document=(f"review-mr-{iid}.md", markdown), **params)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Review report delivery failed job=%s error=%s", job_id, type(exc).__name__)
        return "Не удалось отправить отчёт. Попробуйте ещё раз."
    return "Отчёт отправлен."


def handle_callback(db, token, query, projects, users, chats, dialogue=None):
    answer = "Действие уже обработано или недоступно."
    context_answer = False
    clear_context_buttons = None
    match = CALLBACK.fullmatch(query.get("data") or "")
    cancellation = re.fullmatch(r"cancel:([0-9]{1,18})", query.get("data") or "")
    if cancellation and dialogue:
        answer = confirm_queue_action(db, int(cancellation[1]), query.get("message", {}).get("chat", {}).get("id"),
                                      query["from"]["id"], dialogue, projects, users, chats)
    elif match:
        action, job_id = match.groups()
        row = db.execute("""SELECT j.chat_id, j.project, j.status, r.snapshot, j.user_id, j.mr_iid, j.running
            FROM review_jobs j
            JOIN gitlab_results r USING(update_id) WHERE j.update_id=?""", (job_id,)).fetchone()
        if row:
            chat, key, status, raw, owner, iid, running = row
            project = resolve_project(projects, key)
            user = query["from"]["id"]
            if query.get("message", {}).get("chat", {}).get("id") == chat and permits(project, user, chat, users, chats):
                snapshot = json.loads(raw)
                if action == "report":
                    if status in REVIEW_RESULT_STATUSES and snapshot.get("review"):
                        answer = send_review_report(db, token, query, project, job_id, iid, status, snapshot)
                        context_answer = True
                else:
                    canonical = next(name for name, candidate in projects.items() if candidate is project)
                    legacy = project.path if resolve_project(projects, project.path) is project else None
                    with db:
                        next_status = None
                        if status in CONTEXT_WAIT and user == owner:
                            if action == "context_cancel":
                                next_status = "cancelled"
                            elif action == "code":
                                next_status = "git_pending"
                                snapshot["confirmed_without_task"] = True
                                snapshot.pop("tracker_error", None)
                        elif (action == "publish" and status in {"awaiting_publish", "publish_failed"}
                              and project.publication == "manual" and project.gitlab.write_token):
                            next_status = "publish_pending"
                        if action in {"code", "context_cancel"} and user == owner:
                            context_answer = True
                            if status == "cancelled":
                                answer = "Ревью уже отменено."
                                clear_context_buttons = (chat, project, iid)
                            elif status == "git_pending" and snapshot.get("confirmed_without_task"):
                                answer = ("Ревью без задачи уже выполняется." if running
                                          else "Ревью без задачи уже в очереди.")
                                clear_context_buttons = (chat, project, iid)
                            elif snapshot.get("confirmed_without_task"):
                                answer = "Решение о проверке без задачи уже принято. Запросите статус ревью."
                                clear_context_buttons = (chat, project, iid)
                        if next_status:
                            updated = db.execute("""UPDATE review_jobs SET status=?, user_id=?, notice=0
                                WHERE update_id=? AND status=? AND (? != 'code' OR NOT EXISTS (
                                    SELECT 1 FROM review_jobs WHERE project IN (?, ?) AND mr_iid=?
                                    AND status IN ('pending','tracker_pending','git_pending','publish_pending')
                                ))""", (next_status, user, job_id, status, action, canonical, legacy, iid))
                            if updated.rowcount:
                                db.execute("UPDATE gitlab_results SET snapshot=?, error=NULL WHERE update_id=?",
                                           (json.dumps(snapshot, ensure_ascii=False), job_id))
                                if next_status == "cancelled":
                                    answer = "Ревью отменено."
                                    clear_context_buttons = (chat, project, iid)
                                elif action == "code":
                                    answer = "Ревью без задачи поставлено в очередь."
                                    clear_context_buttons = (chat, project, iid)
                                else:
                                    answer = "Действие добавлено в очередь."
                            elif action == "code":
                                answer = "Для этого MR уже обрабатывается запрос. Запросите статус ревью."
    try:
        response = answer
        if not context_answer:
            completed = answer.startswith(("Действие добавлено", "Отменено заданий"))
            response = voiced(answer, dialogue if completed else None,
                              category="result" if completed else "callback_error")
            intro, _, facts = response.partition("\n\n")
            response = f"{intro[:198 - len(facts)]}\n\n{facts}"
        telegram(token, "answerCallbackQuery", callback_query_id=query["id"], text=response)
    except (OSError, RuntimeError):
        logger.warning("Telegram callback acknowledgement failed")
    if clear_context_buttons and (message_id := query.get("message", {}).get("message_id")):
        chat, project, iid = clear_context_buttons
        try:
            telegram(token, "editMessageReplyMarkup", chat_id=chat, message_id=message_id,
                     reply_markup={"inline_keyboard": [[{"text": f"MR !{iid}",
                                                        "url": project.gitlab.link(project.path, iid)}]]})
        except HTTPError as exc:
            if exc.code != 400:
                logger.warning("Telegram review context buttons update failed: HTTP %s", exc.code)
        except (OSError, RuntimeError):
            logger.warning("Telegram review context buttons update failed")


def poll_once(db_path, token, projects, users, chats, offset, username, dialogue=None):
    if username is None:
        username = telegram(token, "getMe")["username"].lower()
    updates = telegram(token, "getUpdates", offset=offset, timeout=30,
                       allowed_updates=["message", "callback_query"])
    if updates:
        logger.info("Telegram updates received: count=%d", len(updates))
    with closing(open_queue(db_path)) as db:
        for update in updates:
            if "message" in update:
                handle_message(db, token, update["message"], update["update_id"], username, projects, users, chats, dialogue)
            elif "callback_query" in update:
                handle_callback(db, token, update["callback_query"], projects, users, chats, dialogue)
            offset = update["update_id"] + 1
    return offset, username


async def poll(db_path, token, projects, users, chats, dialogue=None):
    offset, username = 0, None
    heartbeat_at = float("-inf")
    while True:
        try:
            offset, username = await asyncio.to_thread(poll_once, db_path, token, projects, users, chats, offset, username, dialogue)
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
            logger.warning("Telegram poll: %s", error_message(exc))
            await asyncio.sleep(5)
        else:
            now = time.monotonic()
            if now >= heartbeat_at:
                logger.info("Telegram polling active for @%s", username)
                heartbeat_at = now + 60


def open_work_once(db_path, projects, token, users, chats, dialogue=None):
    with closing(open_queue(db_path)) as db:
        return work_once(db, projects, token, users, chats, dialogue)


async def worker(db_path, projects, token, users, chats, dialogue=None):
    logger.info("Queue worker started: idle_poll_seconds=2 heartbeat_seconds=%s", HEARTBEAT_SECONDS)
    heartbeat_at = float("-inf")
    while True:
        started = time.monotonic()
        cycle = asyncio.create_task(asyncio.to_thread(open_work_once, db_path, projects, token, users, chats, dialogue))
        try:
            while not cycle.done():
                done, _ = await asyncio.wait({cycle}, timeout=HEARTBEAT_SECONDS)
                if not done:
                    logger.info("Queue worker busy: cycle_seconds=%.1f", time.monotonic() - started)
            worked = cycle.result()
        except asyncio.CancelledError:
            cycle.cancel()
            logger.info("Queue worker shutdown requested")
            raise
        except Exception as exc:
            logger.error("Queue worker stopped: error_type=%s", type(exc).__name__)
            raise
        if worked:
            heartbeat_at = float("-inf")
        else:
            now = time.monotonic()
            if now >= heartbeat_at:
                logger.info("Queue worker idle: no runnable jobs")
                heartbeat_at = now + HEARTBEAT_SECONDS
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
    dialogue = configure_dialogue(config)
    with closing(open_queue(db_path)) as db, db:
        recovered = db.execute("UPDATE review_jobs SET running=0 WHERE running=1").rowcount
    logger.info("Bot started: config=%s projects=%d allowed_users=%d allowed_chats=%d recovered_jobs=%d dialogue=%s",
                "toml" if config else "env", len(projects), len(users), len(chats), recovered, dialogue is not None)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(poll(db_path, token, projects, users, chats, dialogue))
        tasks.create_task(worker(db_path, projects, token, users, chats, dialogue))


if __name__ == "__main__":
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    asyncio.run(main())
