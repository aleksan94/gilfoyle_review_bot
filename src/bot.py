import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import tomllib
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from html import escape
from pathlib import Path
from random import choice
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from agent_review import AgentReviewer, ReviewExportError
from dialogue import configure_dialogue, dialogue_admin_ids, setting
from git_repository import GitError, GitRepositoryCache
from gitlab import TASK_KEY, GitLab, find_task_keys, tracker_link_keys
from localization import messages, translate
from opencode_review import OpenCodeReviewer
from process_logs import review_job
from review import ReviewError, Reviewer
from tracker import Tracker, TrackerIssueNotFound

from localization import translate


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


VOICE = messages("voice")


def voiced(facts, dialogue=None, *, category="result", context=None):
    if dialogue:
        try:
            intro = " ".join(dialogue.style(facts, context).split())
            if intro and len(intro) + len(facts) + 2 <= 4096:
                return f"{intro}\n\n{facts}"
        except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, AttributeError) as exc:
            logger.warning("Dialogue style failed: %s", exc.code if isinstance(exc, HTTPError)
                           else type(exc).__name__)
    return f"{choice(VOICE[category])}\n\n{facts}" if category else facts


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
    if bool(org_id) == bool(cloud_org_id):
        raise SystemExit(translate("error.tracker_org_id"))
    token = secret(token_file or "/run/secrets/tracker-token")
    include_images = os.getenv("TRACKER_INCLUDE_IMAGES", "true").strip().lower()
    if include_images not in {"true", "false"}:
        raise SystemExit(translate("error.tracker_include_images"))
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
        raise SystemExit(translate("error.review_api_url"))
    if not model:
        raise SystemExit(translate("error.review_model_required"))
    token = secret(token_file or "/run/secrets/review-api-token")
    return make_reviewer(endpoint, model, token, os.getenv("REVIEW_ENGINE", "pr-agent"), {
        "prompt_file": os.getenv("REVIEW_PROMPT_FILE"),
        "image_model": os.getenv("REVIEW_IMAGE_MODEL"),
        "deep_model": os.getenv("REVIEW_DEEP_MODEL"),
        "reasoning_effort": os.getenv("REVIEW_REASONING_EFFORT", "").strip() or None,
        **{name: value for name in REVIEW_TOKEN_SETTINGS
           if (value := os.getenv("REVIEW_" + name.upper(), "").strip())},
        **{name: int(os.environ["REVIEW_" + name.upper()]) for name in (*REVIEW_LIMITS, "deep_ai_timeout")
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
        raise ValueError(translate("error.empty_secret", path=path))
    return value


REVIEW_LIMITS = {"timeout": (1200, 1, 7200), "ai_timeout": (300, 1, 1800), "retries": (0, 0, 10)}

REVIEW_TOKEN_SETTINGS = ("context", "output", "deep_context", "deep_output")


def make_reviewer(endpoint, model, token, engine, values=None):
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or not url.path.endswith("/chat/completions")):
        raise ValueError(translate("error.review_endpoint"))
    if engine not in {"pr-agent", "opencode", "python"} or not model:
        raise ValueError(translate("error.review_engine_model"))
    values = values or {}
    deep_model = (values.get("deep_model") or "").strip() or None
    if deep_model and (engine == "python" or deep_model == model):
        raise ValueError(translate("error.deep_model_config"))
    tokens = {}
    for name in REVIEW_TOKEN_SETTINGS:
        if name in values:
            value = values[name]
            if isinstance(value, str) and value.isascii() and value.isdecimal():
                value = int(value)
            if type(value) is not int or value < 1:
                raise ValueError(translate("error.review_token_limit", name=name))
            tokens[name] = value
    if engine == "python":
        return Reviewer(endpoint, model, token, **{
            name + "_tokens": tokens[name] for name in ("context", "output") if name in tokens
        })
    limits = {name: setting(values, name, *bounds) for name, bounds in REVIEW_LIMITS.items()}
    deep_ai_timeout = setting(values, "deep_ai_timeout", *REVIEW_LIMITS["ai_timeout"]) if "deep_ai_timeout" in values else None
    reviewer_class = OpenCodeReviewer if engine == "opencode" else AgentReviewer
    if engine == "pr-agent" and values.get("reasoning_effort") is not None:
        limits["reasoning_effort"] = values["reasoning_effort"]
    return reviewer_class(endpoint, model, token, prompt_file=values.get("prompt_file"),
                          image_model=values.get("image_model"), deep_model=deep_model,
                          deep_ai_timeout=deep_ai_timeout, **limits, **tokens)


def configure_projects(root, config=None):
    if not config:
        host = os.environ["GITLAB_HOST"].strip().lower()
        token = secret(os.environ["GITLAB_TOKEN_FILE"])
        publication = os.getenv("REVIEW_PUBLICATION", "manual")
        write = os.getenv("GITLAB_WRITE_TOKEN_FILE")
        default_write = Path("/run/secrets/gitlab-write-token")
        if write is None and (publication == "auto" or (publication == "manual" and default_write.is_file())):
            write = default_write
        gitlab = GitLab(host, token, write_token=secret(write) if write else None)
        repo = GitRepositoryCache(root, host, token)
        tracker = configure_tracker()
        reviewer = configure_reviewer()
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
                    raise ValueError(translate("error.gitlab_api_url"))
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
        raise ValueError(translate("error.gitlab_projects"))
    for project in entries:
        re.compile(project.task_pattern)
        if project.publication not in {"manual", "auto", "disabled"}:
            raise ValueError(translate("error.publication_mode"))
        if project.publication == "auto" and (not project.gitlab.write_token
                                                or not isinstance(project.reviewer, AgentReviewer)):
            raise ValueError(translate("error.auto_publication_config"))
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
                           ("notice", "INTEGER NOT NULL DEFAULT 0"), ("running", "INTEGER NOT NULL DEFAULT 0"),
                           ("publish_message_id", "INTEGER"), ("retry_of", "INTEGER")):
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


def telegram_access(user_id, chat_id, admins, chats):
    return user_id is not None and (user_id in admins if chat_id == user_id else chat_id in chats)


def permits(project, user_id, chat_id, admins, chats):
    return bool(project and telegram_access(user_id, chat_id, admins, chats)
                and (chat_id == user_id or project.chats is None or chat_id in project.chats))


def enqueue(db, update_id, chat_id, user_id, project, iid, *, legacy_project=None, user_limit=2147483647,
            total_limit=2147483647, retry_of=None, requested_task=None):
    with db:
        result = db.execute("""INSERT INTO review_jobs (update_id, chat_id, user_id, project, mr_iid, retry_of)
            SELECT ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM review_jobs
                WHERE project IN (?, ?) AND mr_iid = ?
                    AND status IN ('pending', 'tracker_pending', 'git_pending', 'publish_pending')
            ) AND (SELECT COUNT(*) FROM review_jobs WHERE user_id=? AND
                    status IN ('pending','tracker_pending','git_pending')) < ?
              AND (SELECT COUNT(*) FROM review_jobs WHERE
                    status IN ('pending','tracker_pending','git_pending')) < ?
            ON CONFLICT(update_id) DO NOTHING""",
                            (update_id, chat_id, user_id, project, iid, retry_of, project, legacy_project, iid,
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
        if requested_task:
            db.execute("INSERT INTO gitlab_results (update_id, snapshot) VALUES (?, ?)",
                       (update_id, json.dumps({"requested_task": requested_task})))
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
    source_check = ({"task_source": lambda mr: saved_task_source(project, mr)}
                    if "task_source" in snapshot and not snapshot.get("requested_task") else {})
    if not project.gitlab.is_current(project.path, snapshot, **source_check):
        raise StaleReview(translate("review.stale"))


def error_message(exc):
    if isinstance(exc, HTTPError):
        return translate("error.http", code=exc.code)
    if isinstance(exc, (TimeoutError, URLError)):
        return translate("error.unreachable")
    if isinstance(exc, (GitError, ReviewError, StaleReview)):
        return str(exc)
    return translate("error.generic")


PUBLICATION_MARKER = re.compile(r"<!-- review-bot:[a-f0-9]{32}:\d+ -->\s*$")


def format_publication_text(body, *, legacy=False):
    sections = messages("report")["gitlab_sections"]
    names = {alias: name for name, aliases in sections.items() for alias in (name, *aliases)}
    names.update({label: label for label in messages("report")["publication_consequence_labels"]})
    labels = "|".join(map(re.escape, names))
    pattern = rf"(?:^|(?<=[.!?])\s+|\n\s*)(?P<label>{labels})(?P<detail> \([^()\n]+\))?:[ \t]+"

    def format_section(match):
        label = match["label"]
        detail = match["detail"] or ""
        if legacy:
            return f"\n\n**{label}{detail}:** "
        return f"\n\n{names[label]}{detail}: "

    return re.sub(pattern, format_section, body).lstrip("\n")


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


def find_duplicate(reviewer, notes, body, position, previous_bodies):
    paths = {position.get("old_path"), position.get("new_path")} - {None}
    candidates = []
    coordinates = ("base_sha", "start_sha", "head_sha", "old_path", "new_path", "old_line", "new_line")
    for discussion_id, _, existing_body, note in notes:
        existing = note.get("position") or {}
        if (not note.get("resolvable") or note.get("resolved")
                or not paths.intersection((existing.get("old_path"), existing.get("new_path")))):
            continue
        if existing_body in (body, *previous_bodies) and all(position.get(key) == existing.get(key) for key in coordinates):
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
        severity = finding["severity"]
        title = finding["title"]
        content = finding["body"]
        body = translate("report.gitlab_body", level=messages("report")["gitlab_severity"][severity],
                         title=title, body=format_publication_text(content))
        previous_bodies = [
            translate("report.publication_body", level=messages("severity")[severity], title=title, body=text)
            for text in (content, format_publication_text(content, legacy=True))
        ]
        if finding.get("suggestion") is not None:
            suggestion = finding["suggestion"]
            suggestion_block = f"\n\n```suggestion:-0+0\n{suggestion}\n```"
            body += suggestion_block
            previous_bodies = [previous + suggestion_block for previous in previous_bodies]
        position = finding["position"]
        duplicate = find_duplicate(project.reviewer, notes, body, position, previous_bodies)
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
    if requested_task := snapshot.get("requested_task"):
        return [requested_task] if isinstance(requested_task, str) else requested_task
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
    explicit = snapshot.get("requested_task") or tracker_link_keys(
        snapshot.get("description") or "", project.tracker_host, project.task_pattern,
    )
    if not keys or (len(keys) > 1 and not explicit):
        snapshot["context_reason"] = "ambiguous" if keys else "missing"
        snapshot["task_choices"] = keys
        return "awaiting_context"
    snapshot["task_key"] = keys[0]
    return "tracker_pending"


@contextmanager
def review_timing(job_id, operation, **details):
    started = time.monotonic()
    dimensions = "".join(f" {key}={value}" for key, value in details.items())
    logger.info("job=%s operation=%s status=started%s", job_id, operation, dimensions)
    outcome = "completed"
    token = review_job.set(job_id)
    try:
        yield
    except BaseException:
        outcome = "failed"
        raise
    finally:
        review_job.reset(token)
        logger.info("job=%s operation=%s status=%s seconds=%.3f%s",
                    job_id, operation, outcome, time.monotonic() - started, dimensions)


def load_context(project, snapshot, job_id=None):
    describe_image = None
    if isinstance(project.reviewer, AgentReviewer):
        def describe_image(data, mime, source_text, *, timeout):
            with review_timing(job_id, "tracker_image_model", image_bytes=len(data),
                               source_bytes=len(source_text.encode("utf-8")), timeout=round(timeout, 1)):
                return project.reviewer.describe_image(data, mime, source_text, timeout=timeout)
    keys = snapshot.get("task_source") or [snapshot["task_key"]]
    tasks, unavailable = [], {}
    for key in keys:
        task, reason, error = load_tracker_task(project, key, describe_image, job_id)
        if task is None:
            unavailable[key] = translate(f"context.{reason}", key=key, error=error)
            snapshot.update(context_reason=reason, context_error=error, task_key=key)
        else:
            tasks.append(task)
    if len(keys) == 1:
        if tasks:
            snapshot["task_context"] = tasks[0]
            snapshot["task_url"] = f"https://{project.tracker_host}/{quote(keys[0], safe='')}"
    else:
        if tasks:
            snapshot["task_context"] = {
                "tasks": tasks,
                "attachments_unavailable": [
                    {**item, "task_key": task["key"]}
                    for task in tasks for item in task.get("attachments_unavailable", [])
                ],
            }
        if unavailable:
            snapshot["unavailable_tasks"] = unavailable
    return "awaiting_context" if unavailable else "git_pending"


def load_tracker_task(project, key, describe_image, job_id):
    for attempt in range(2):
        try:
            logger.info("Tracker context started: task=%r attempt=%d", key, attempt + 1)
            with review_timing(job_id, "tracker_context", task=key, attempt=attempt + 1):
                task = project.tracker.context(key, describe_image=describe_image)
            logger.info("Tracker context loaded: task=%r", key)
            return task, None, None
        except TrackerIssueNotFound:
            logger.warning("Tracker task not found: task=%r", key)
            return None, "not_found", ""
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            transient = (exc.code in {408, 429, 500, 502, 503, 504} if isinstance(exc, HTTPError)
                         else isinstance(exc, (URLError, TimeoutError, ConnectionError)))
            logger.warning("Tracker context failed: task=%r attempt=%d error_type=%s http_status=%s retry=%s",
                           key, attempt + 1, type(exc).__name__,
                           exc.code if isinstance(exc, HTTPError) else "-", transient and attempt == 0)
            if transient and attempt == 0:
                time.sleep(2)
                continue
            error = (
                translate("context.access_denied")
                if isinstance(exc, HTTPError) and exc.code in {401, 403} else error_message(exc)
            )
            return None, "load_failed", error


def context_prompt(snapshot):
    if unavailable := snapshot.get("unavailable_tasks"):
        key = "context.partial" if snapshot.get("task_context") else "context.all_unavailable"
        return translate(key, errors="\n".join(unavailable.values()))
    reason = snapshot.get("context_reason")
    key = snapshot.get("task_key")
    if reason == "unconfigured":
        return translate("context.unconfigured")
    if reason == "missing":
        text = translate("context.missing")
    elif reason == "ambiguous" or snapshot.get("task_choices"):
        keys = ", ".join(snapshot["task_choices"])
        text = translate("context.ambiguous", keys=keys)
    elif reason == "not_found":
        text = translate("context.not_found", key=key)
    else:
        error = snapshot.get("context_error") or snapshot.get("tracker_error", "")
        return translate("context.load_failed", key=key, error=error)
    return translate("context.link_required", text=text)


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
    same_source = (not snapshot.get("requested_task") and not old.get("requested_task")
                   and saved_task_source(project, old) == snapshot["task_source"])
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
        if same_source and len(snapshot["task_source"] or []) == 1 and old.get("context_reason") in {"not_found", "load_failed"}:
            for name in ("context_reason", "context_error"):
                if name in old:
                    snapshot[name] = old[name]
    return False


def review_provenance(snapshot, tracker_host="tracker.yandex.ru", *, compact=False):
    head = snapshot.get("diff_refs", {}).get("head_sha")
    text = translate("report.head_sha", head=head) if head else ""
    task = snapshot.get("task_context")
    if compact and task and task.get("tasks"):
        text += translate("report.tasks_used", keys=", ".join(item["key"] for item in task["tasks"]))
    elif task:
        for item in task.get("tasks", [task]):
            key = item["key"]
            url = snapshot.get("task_url") or f"https://{tracker_host}/{quote(key, safe='')}"
            text = translate("report.task", text=text, key=key, summary=item["summary"], url=url)
    else:
        text = translate("report.requirements_unchecked", text=text)
    if unavailable := snapshot.get("unavailable_tasks"):
        text += translate("report.tasks_unavailable", keys=", ".join(unavailable))
    return text


def chartime(started):
    seconds = max(0, int(time.time() - started)) if started else 0
    return translate("queue.elapsed", minutes=seconds // 60, seconds=seconds % 60)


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
        text = translate("result.publish_failed", confirmed=confirmed, count=count)
    elif status == "publish_stale":
        text = translate("result.publish_stale", confirmed=confirmed, count=count)
    elif coverage["partial"]:
        text = translate("result.partial", files_reviewed=coverage["files_reviewed"],
                         files_in_snapshot=coverage["files_in_snapshot"])
        if coverage["failed_chunks"]:
            text += translate("result.failed_chunks", failed_chunks=coverage['failed_chunks'])
        if coverage["attachments_unavailable"]:
            text += translate("result.missing_attachments", count=len(coverage['attachments_unavailable']))
            reasons = dict.fromkeys(item["reason"] for item in coverage["attachments_unavailable"] if item.get("reason"))
            if reasons:
                text += " " + ", ".join(reasons) + "."
        if coverage.get("tracker_unavailable"):
            text += translate("result.tracker_unavailable")
        if coverage.get("tracker_truncated"):
            text += translate("result.tracker_truncated")
        if coverage["rejected_findings"]:
            text += translate("result.unbound_findings", rejected_findings=coverage['rejected_findings'])
    elif result["recommendation"] == "changes_required" or major:
        verdict = translate("result.merge_blocked") if critical else translate("result.merge_after_fixes")
        text = translate("result.fixes_required", verdict=verdict, major=major)
    elif result["recommendation"] == "needs_review" or unknown:
        text = translate("result.manual_review")
    elif status == "published":
        text = translate("result.published")
    else:
        text = translate("result.analysis_complete")
    if status not in {"publish_failed", "publish_stale"}:
        if coverage["partial"] and result["recommendation"] == "needs_review" and not major:
            text += translate("result.manual_review_detail")
        if status == "published" and count:
            text += translate("result.published_count", confirmed=confirmed, count=count)
        if not coverage["partial"] and not count and result["recommendation"] == "no_concerns_found":
            text += translate("result.no_findings")
        elif count and not major and not unknown:
            text += translate("result.minor_count", count=count)
        if unknown:
            text += translate("result.unknown_count", unknown=unknown)
    if count:
        text += translate("result.total_count", count=count)
    if duplicates:
        text += translate("result.duplicates", duplicates=duplicates)
    return text


REVIEW_RESULT_STATUSES = {"awaiting_publish", "publish_pending", "publish_failed",
                          "publish_stale", "published", "analysis_only", "review_control"}
REVIEW_FAILURE_STATUSES = {"git_failed", "review_failed", "review_export_failed"}


def can_retry_review(status, snapshot):
    if status in REVIEW_FAILURE_STATUSES:
        return True
    review = (snapshot or {}).get("review")
    return (status in REVIEW_RESULT_STATUSES and isinstance(review, dict)
            and (review["coverage"]["partial"] or review.get("requirements_review", {}).get("failed")))


def review_buttons(project, job_id, status):
    buttons = [[{"text": translate("button.download_report"), "callback_data": f"report:{job_id}"}]]
    if (project and project.publication == "manual" and project.gitlab.write_token
            and status in {"awaiting_publish", "publish_failed"}):
        label = translate("button.publish") if status == "awaiting_publish" else translate("button.retry_publish")
        buttons.append([{"text": label, "callback_data": f"publish:{job_id}"}])
    return buttons


def finding_location(finding):
    position = finding["position"]
    side = "new" if position.get("new_line") is not None else "old"
    start = position[f"{side}_line"]
    end = finding.get("end_line", start)
    location = f"{position[f'{side}_path']}:{start}" + (f"–{end}" if end != start else "")
    if side == "old":
        location += translate("report.old_version")
    return location


def review_markdown(snapshot, status, counts, link, iid, tracker_host):
    lines = [translate("report.title", iid=iid), "", translate("report.open_mr", link=link), ""]
    result = snapshot["review"]
    if isinstance(result, str):
        return "\n".join([*lines, review_provenance(snapshot, tracker_host), "", result, ""])
    lines.extend([review_summary(snapshot, status, *counts) + review_provenance(snapshot, tracker_host), ""])
    if route := result.get("route"):
        lines.extend([translate("report.routing", reason=translate(f"routing.{route['reason']}")), ""])
        for item in route["passes"]:
            lines.append(translate("report.model_pass", stage=translate(f"routing.{item['stage']}"),
                                   model=escape(item["model"]), seconds=item["seconds"],
                                   status=translate("routing.failed") if item.get("failed") else ""))
        lines.append("")
    if recovered := snapshot.get("git_recovered_files"):
        lines.extend([translate("report.git_recovered", count=recovered), ""])
    if supplemental := result.get("supplemental_diff"):
        key = "report.supplemental_diff_failed" if supplemental["failed"] else "report.supplemental_diff"
        lines.extend([translate(key, count=supplemental["files"]), ""])
    if verification := result.get("requirements_review"):
        key = "report.requirements_review_failed" if verification["failed"] else "report.requirements_review"
        lines.extend([translate(key, count=verification["verified"]), ""])
    for field in ("omitted", "clipped"):
        if paths := result["coverage"].get(field):
            lines.extend([translate(f"report.diff_{field}"), ""])
            lines.extend(f"- {escape(path)}" for path in paths)
            lines.append("")
    def table_cell(value):
        return re.sub(r"([\\|`*_\[\]])", r"\\\1", escape(" ".join(value.split())))

    requirements = list(result.get("requirements") or [])
    tasks = (snapshot.get("task_context") or {}).get("tasks", [])
    covered = {key for row in requirements for key in row.get("task_keys", [])}
    for task in tasks:
        if task["key"] not in covered:
            requirements.append({"criterion": task["summary"], "status": "unverified",
                                 "task_keys": [task["key"]], "evidence": translate("report.task_no_evidence")})
    for key, error in snapshot.get("unavailable_tasks", {}).items():
        requirements.append({"criterion": key, "status": "unverified", "evidence": error})
    if requirements:
        statuses = messages("requirement")
        lines.extend([translate("report.requirements_title"), "",
                      translate("report.requirements_columns"), "| --- | --- | --- |"])
        for row in requirements:
            criterion = table_cell(row["criterion"])
            if keys := row.get("task_keys"):
                prefix = f"{keys[0]}: "
                criterion = table_cell(f"{keys[0]} · {row['criterion'].removeprefix(prefix)}")
            evidence = table_cell(row["evidence"])
            lines.append(f"| {criterion} | {statuses[row['status']]} | {evidence} |")
        lines.append("")
    if "regressions" in result:
        regressions = result["regressions"]
        statuses = messages("regression")
        lines.extend([translate("report.regressions_title"), ""])
        if regressions:
            lines.extend([translate("report.regressions_columns"), "| --- | --- | --- |"])
            for row in regressions:
                lines.append(
                    f"| {table_cell(row['scenario'])} | {statuses[row['status']]} | {table_cell(row['evidence'])} |"
                )
        else:
            lines.append(translate("report.regressions_empty"))
        lines.append("")
    levels = messages("severity")
    for index, finding in enumerate(result["findings"], 1):
        location = finding_location(finding)
        lines.extend([f"## {index}. {finding['title']}", "",
                      f"{levels[finding['severity']]} · `{location}`", "", finding["body"], ""])
        if finding.get("suggestion") is not None:
            lines.extend([translate("report.suggestion"), "", "```", finding["suggestion"], "```", ""])
    if audit := result.get("screening_audit"):
        lines.extend([translate("report.screening_audit"), ""])
        for row in audit:
            finding = row["finding"]
            lines.extend([
                f"### {finding['title']}", "",
                f"{translate('routing.' + row['status'])} · `{finding_location(finding)}`",
                "", row["evidence"], "",
            ])
            if row["status"] != "confirmed":
                lines.extend([finding["body"], ""])
    return "\n".join(lines)


def send_notice(db, token, job_id, chat, project, iid, status, snapshot, error, started, dialogue=None):
    logger.info("Telegram notice started: job=%s mr=%s status=%s", job_id, iid, status)
    buttons = []
    style_context = None
    if status in CONTEXT_WAIT:
        text = context_prompt(snapshot)
        partial = snapshot.get("unavailable_tasks") and snapshot.get("task_context")
        button = "button.partial_context" if partial else "button.code_only"
        buttons = [[{"text": translate(button), "callback_data": f"code:{job_id}"},
                    {"text": translate("button.cancel_review"), "callback_data": f"context_cancel:{job_id}"}]]
    elif status in {"awaiting_publish", "publish_failed", "publish_stale", "published", "analysis_only"}:
        text = review_summary(snapshot, status, *publication_counts(db, job_id))
        findings = snapshot["review"]["findings"]
        severity_order = {"critical": 0, "major": 1, "unknown": 2, "minor": 3}
        finding = min(findings, key=lambda item: severity_order.get(item["severity"], 4), default=None)
        style_context = {"review": {"status": status}}
        if finding:
            style_context["review"]["finding"] = {
                "title": " ".join(finding["title"].split())[:300],
                "severity": finding["severity"],
            }
        text += review_provenance(snapshot, project.tracker_host if project else "tracker.yandex.ru", compact=True)
        if error:
            text += f" {error}"
        if snapshot["review"].get("requirements_review", {}).get("failed"):
            text += " " + translate("result.requirements_review_failed")
        buttons = review_buttons(project, job_id, status)
    elif status == "review_control":
        text = translate("result.control_complete")
        text += review_provenance(snapshot, project.tracker_host if project else "tracker.yandex.ru", compact=True)
        buttons = review_buttons(project, job_id, status)
    elif status == "gitlab_loaded":
        text = translate("result.no_reviewer")
    else:
        text = error or translate("result.job_failed")
    if project and can_retry_review(status, snapshot):
        buttons.append([{"text": translate("button.retry_review"), "callback_data": f"retry_review:{job_id}"}])
    link = project.gitlab.link(project.path, iid) if project else ""
    label = f"MR !{iid}"
    if link and status != "denied":
        buttons.append([{"text": label, "url": link}])
    params = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
    category = "access" if status == "denied" else status if status in VOICE else "result"
    if style_context and category == "result":
        category = "review_complete"
    message = voiced(translate("queue.notice", label=label, text=text, elapsed=chartime(started)),
                     dialogue, category=category, context=style_context)
    publish_message_id = db.execute(
        "SELECT publish_message_id FROM review_jobs WHERE update_id=?", (job_id,)
    ).fetchone()[0]
    if publish_message_id:
        try:
            telegram(token, "editMessageText", chat_id=chat, message_id=publish_message_id,
                     text=message, **params)
        except HTTPError as exc:
            description = exc.read().lower() if exc.code == 400 else b""
            if b"message is not modified" not in description:
                logger.warning("Telegram result edit failed: job=%s HTTP %s", job_id, exc.code)
                if b"message to edit not found" not in description and b"message can't be edited" not in description:
                    return False
                with db:
                    db.execute("UPDATE review_jobs SET notice=0 WHERE update_id=? AND status=?", (job_id, status))
                return False
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            logger.warning("Telegram result edit failed: job=%s %s", job_id, type(exc).__name__)
            return False
        delivered = True
    else:
        delivered = notify(token, chat, message, **params)
    if delivered:
        with db:
            db.execute("UPDATE review_jobs SET notice=0 WHERE update_id=? AND status=?", (job_id, status))
        logger.info("Telegram notice delivered: job=%s mr=%s status=%s", job_id, iid, status)
        return True
    return False


REVIEW_QUEUE = {
    "pending": translate("queue.collecting_context"),
    "tracker_pending": translate("queue.collecting_context"),
    "git_pending": translate("queue.reviewing_code"),
    "publish_pending": translate("queue.publishing"),
}


def run_job(db, job, projects, token, admins, chats, dialogue=None, *, first_stage=False):
    job_id, chat, user, key, iid, status, started, raw = job
    project = resolve_project(projects, key)
    snapshot = json.loads(raw) if raw else None
    if not permits(project, user, chat, admins, chats):
        # Resume older context jobs whose schema did not store a Telegram user.
        if not (user is None and project and status in {"pending", "git_pending"}):
            save(db, job_id, "denied", snapshot, translate("queue.access_revoked"), notice=True)
            return
    if first_stage and status != "publish_pending":
        notify(token, chat, voiced(translate("queue.started", iid=iid), dialogue, category="pending"))
    head = (snapshot or {}).get("diff_refs", {}).get("head_sha")
    logger.info("job=%s project=%s mr=%s head=%s stage=%s", job_id, key, iid, head, status)
    begin = time.monotonic()
    try:
        if status == "pending":
            requested_task = (snapshot or {}).get("requested_task")
            with review_timing(job_id, "gitlab_snapshot"):
                snapshot = project.gitlab.snapshot(project.path, iid)
            logger.info("GitLab snapshot loaded: job=%s project=%r mr=%s", job_id, key, iid)
            if requested_task:
                snapshot["requested_task"] = requested_task
            next_status = task_status(project, snapshot)
            legacy = project.path if resolve_project(projects, project.path) is project else None
            if "task_source" in snapshot and refresh_context_request(db, project, legacy, job_id, chat, user, snapshot):
                return
            if snapshot.get("context_reason") in {"not_found", "load_failed"}:
                next_status = "awaiting_context"
            save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
        elif status == "tracker_pending":
            next_status = load_context(project, snapshot, job_id)
            save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
        elif status == "git_pending":
            if not (snapshot.get("task_context") or snapshot.get("confirmed_without_task")):
                next_status = task_status(project, snapshot)
                save(db, job_id, next_status, snapshot, notice=next_status == "awaiting_context")
                return
            if snapshot.get("confirmed_without_task") or snapshot.get("confirmed_partial_context"):
                require_current(project, snapshot)
            with ExitStack() as resources:
                with review_timing(job_id, "git_checkout"):
                    checkout = resources.enter_context(project.repositories.checkout(
                        project.path, iid, snapshot["diff_refs"],
                        symlinks=not isinstance(project.reviewer, OpenCodeReviewer),
                    ))
                if isinstance(project.reviewer, AgentReviewer):
                    with review_timing(job_id, "diff_recovery"):
                        project.repositories.recover_snapshot(checkout, snapshot)
                    if not isinstance(project.reviewer, OpenCodeReviewer):
                        previous = db.execute("""SELECT previous.snapshot FROM review_jobs j
                            JOIN gitlab_results previous ON previous.update_id=j.retry_of
                            WHERE j.update_id=?""", (job_id,)).fetchone()
                        if previous and previous[0]:
                            previous_chunks = json.loads(previous[0]).get("review_chunks")
                            if previous_chunks and "review_chunks" not in snapshot:
                                snapshot["review_chunks"] = previous_chunks
                    with review_timing(job_id, "agent_review"):
                        result = project.reviewer.review(
                            project.gitlab, snapshot, project.path, checkout=checkout, job_id=job_id,
                            checkpoint=lambda: save(db, job_id, "git_pending", snapshot),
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
                    with review_timing(job_id, "git_diff"):
                        diff = project.repositories.diff(checkout, refs["base_sha"], refs["head_sha"])
                    with review_timing(job_id, "python_review", diff_bytes=len(diff.encode("utf-8"))):
                        snapshot["review"] = project.reviewer.review(checkout, snapshot, project.path, diff)
                    next_status = "review_control"
                else:
                    next_status = "gitlab_loaded"
            save(db, job_id, next_status, snapshot, notice=next_status != "publish_pending")
        else:
            if project.publication == "disabled" or not project.gitlab.write_token:
                raise ReviewError(translate("result.publication_unavailable"))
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
        save(db, job_id, failed, snapshot, translate("error.stage", stage=REVIEW_QUEUE[status], error=error),
             notice=True)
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


def work_once(db, projects, token, admins, chats, dialogue=None, *, worker_name=None):
    job = db.execute("""SELECT j.update_id, j.chat_id, j.user_id, j.project, j.mr_iid,
            j.status, j.started, r.snapshot
        FROM review_jobs j LEFT JOIN gitlab_results r USING(update_id)
        WHERE j.running=0 AND j.status IN ('pending','tracker_pending','git_pending','publish_pending')
            AND (? IS NULL OR (j.status='publish_pending') = (? = 'publication'))
        ORDER BY j.update_id LIMIT 1""", (worker_name, worker_name)).fetchone()
    if job:
        started = job[6] or time.time()
        with db:
            claimed = db.execute("""UPDATE review_jobs SET started=?, running=1
                WHERE update_id=? AND status=? AND running=0""", (started, job[0], job[5])).rowcount
        if claimed:
            logger.info("Queue claimed: worker=%s job=%s project=%r mr=%s stage=%s",
                        worker_name or "combined", job[0], job[3], job[4], job[5])
            started_at = time.monotonic()
            try:
                run_job(db, (*job[:6], started, job[7]), projects, token, admins, chats, dialogue,
                        first_stage=job[6] is None)
            finally:
                with db:
                    db.execute("UPDATE review_jobs SET running=0 WHERE update_id=?", (job[0],))
            logger.info("Queue stage finished: worker=%s job=%s mr=%s stage=%s seconds=%.1f",
                        worker_name or "combined", job[0], job[4], job[5], time.monotonic() - started_at)

    if worker_name == "review":
        return job is not None
    notices = db.execute("""SELECT j.update_id, j.chat_id, j.project, j.mr_iid, j.status,
            r.snapshot, r.error, j.started
        FROM review_jobs j JOIN gitlab_results r USING(update_id)
        WHERE j.notice=1 AND j.running=0 ORDER BY j.update_id""").fetchall()
    for job_id, chat, key, iid, status, raw, error, started in notices:
        send_notice(db, token, job_id, chat, resolve_project(projects, key), iid,
                    status, json.loads(raw) if raw else None, error, started, dialogue)
    return job is not None


def queue_entries(db, projects, user, chat, admins, chats):
    rows = db.execute("""SELECT update_id, project, mr_iid, status, started, running, user_id
        FROM review_jobs WHERE chat_id=? AND status IN ('pending','tracker_pending','git_pending')
        ORDER BY update_id""", (chat,))
    return [
        {"id": job, "project": project, "mr": iid, "stage": REVIEW_QUEUE[status] if running else translate("queue.waiting"),
         "running": bool(running), "code_running": bool(running and status == "git_pending"
                                                        and isinstance(projects[project].reviewer, AgentReviewer)),
         "elapsed": chartime(started), "mine": owner == user}
        for job, key, iid, status, started, running, owner in rows
        if permits(resolved := resolve_project(projects, key), user, chat, admins, chats)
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


USER_QUEUE_LIMIT = translate("queue.user_limit")
TOTAL_QUEUE_LIMIT = translate("queue.total_limit")


def start_dialogue_review(db, update_id, chat, user, target, projects, admins, chats, limits,
                          *, rerun=False, status_only=False, requested_task=None):
    number = re.fullmatch(r"!?([1-9][0-9]*)", target)
    if number:
        allowed = [p for p in projects.values() if permits(p, user, chat, admins, chats)]
        if len(allowed) != 1:
            return voiced(translate("queue.project_missing"), category="missing"), []
        project, iid = allowed[0], number[1]
    else:
        host = extract_host(target)
        mr = parse_mr(target, host)
        if not mr:
            return voiced(translate("queue.target_missing"), category="missing"), []
        project, iid = projects.get(f"{host}/{mr[0]}"), mr[1]
        if not permits(project, user, chat, admins, chats):
            return voiced(translate("queue.project_denied"), category="access"), []
    legacy = project.path if resolve_project(projects, project.path) is project else None
    if db.execute("SELECT 1 FROM review_jobs WHERE update_id=?", (update_id,)).fetchone():
        return voiced(translate("queue.mr_waiting", iid=iid), category="duplicate"), []
    active = db.execute("""SELECT j.status, j.started, r.snapshot FROM review_jobs j
        LEFT JOIN gitlab_results r USING(update_id) WHERE j.project IN (?, ?) AND j.mr_iid=?
        AND status IN ('pending','tracker_pending','git_pending','publish_pending') LIMIT 1""",
                        (project.key, legacy, iid)).fetchone()
    if active:
        if active[1] is not None and (status_only or active[0] in {"pending", "tracker_pending"}):
            status, started, raw = active
            stage = REVIEW_QUEUE[status]
            text = translate("queue.active_stage", iid=iid, stage=stage, elapsed=chartime(started))
            if status == "git_pending" and raw and (chunks := json.loads(raw).get("review_chunks", {}).get("chunks")):
                text += " " + translate("queue.saved_chunks", count=len(chunks))
            return voiced(text, category="review_status"), []
        return voiced(translate("queue.already_active", iid=iid), category="duplicate"), []
    if status_only:
        waiting = db.execute("""SELECT r.snapshot FROM review_jobs j JOIN gitlab_results r USING(update_id)
            WHERE j.project IN (?, ?) AND j.mr_iid=? AND j.status IN (?, ?, ?)
            ORDER BY j.update_id DESC LIMIT 1""", (project.key, legacy, iid, *CONTEXT_WAIT)).fetchone()
        if waiting:
            text = translate("queue.awaiting_context", iid=iid, context=context_prompt(json.loads(waiting[0])))
            return voiced(text, category="awaiting_context"), []
    if not rerun:
        for job, old_chat, status, raw in db.execute("""SELECT j.update_id,j.chat_id,j.status,r.snapshot
            FROM review_jobs j JOIN gitlab_results r USING(update_id)
            WHERE j.project IN (?, ?) AND j.mr_iid=?
            AND j.status IN ('awaiting_publish','publish_failed','published','analysis_only','review_control')
            ORDER BY j.update_id DESC LIMIT 1""", (project.key, legacy, iid)).fetchall():
            snapshot = json.loads(raw)
            if snapshot.get("requested_task") and not status_only:
                break
            source_check = ({"task_source": lambda mr: saved_task_source(project, mr)}
                            if "title" in snapshot and not snapshot.get("requested_task") else {})
            if not project.gitlab.is_current(project.path, snapshot, **source_check):
                break
            buttons = review_buttons(project, job, status) if old_chat == chat else []
            text = (translate("queue.control_saved", iid=iid) if status == "review_control"
                    else f"MR !{iid} · {review_summary(snapshot, status, *publication_counts(db, job))}")
            return voiced(text + review_provenance(snapshot, project.tracker_host, compact=True), category="saved_review"), buttons
    if status_only:
        return voiced(translate("queue.no_result", iid=iid), category="review_status"), []
    queued = enqueue(db, update_id, chat, user, project.key, iid, legacy_project=legacy,
                     user_limit=limits["user_jobs"], total_limit=limits["total_jobs"], requested_task=requested_task)
    if queued == "ready":
        return "", []
    if queued == "waiting":
        return voiced(translate("queue.enqueued", iid=iid), category="enqueued"), []
    if queued == "user_limit":
        text = translate("queue.user_limit_detail", iid=iid, message=USER_QUEUE_LIMIT, limit=limits["user_jobs"])
        return voiced(text, category="queue_limit"), []
    if queued == "total_limit":
        return voiced(translate("queue.total_limit_detail", iid=iid, message=TOTAL_QUEUE_LIMIT), category="queue_limit"), []
    if queued == "replay":
        return voiced(translate("queue.mr_waiting", iid=iid), category="duplicate"), []
    return voiced(translate("queue.already_active", iid=iid), category="duplicate"), []


def dialogue_action(db, update_id, chat, user, decision, dialogue, projects, admins, chats):
    action, target = decision["action"], decision["target"].strip()
    if action == "reply":
        return decision["text"].strip()[:3000] or translate("dialogue.clarify"), []
    if action in {"review", "rerun_review", "review_status"}:
        return start_dialogue_review(db, update_id, chat, user, target, projects, admins, chats, dialogue.limits,
                                     rerun=action == "rerun_review", status_only=action == "review_status")
    entries = queue_entries(db, projects, user, chat, admins, chats)
    if action == "status":
        lines = [
            translate("queue.entry", mr=entry["mr"], stage=entry["stage"], elapsed=entry["elapsed"], id=entry["id"])
            for entry in entries[:20]
        ]
        if len(entries) > 20:
            lines.append(translate("queue.more_entries", count=len(entries) - 20))
        return "\n".join(lines) or translate("queue.empty"), []
    admin = user in dialogue.admins
    if action != "cancel_waiting" and not admin:
        return translate("queue.admin_required"), []
    if action == "stop_current":
        entries = [entry for entry in entries if entry["code_running"]]
        if target:
            entries = queue_target(target, entries)
    else:
        entries = [entry for entry in entries if not entry["running"] and (admin or entry["mine"])]
        if action == "cancel_waiting":
            entries = queue_target(target, entries)
            if len(entries) > 1:
                return translate("queue.target_ambiguous"), []
    if not entries:
        return translate("queue.no_matching_jobs"), []
    targets = [[entry["id"], action] for entry in entries]
    with db:
        db.execute("INSERT OR REPLACE INTO queue_confirmations VALUES (?, ?, ?, ?, ?)",
                   (update_id, chat, user, time.time() + dialogue.limits["confirmation_seconds"], json.dumps(targets)))
    prompt = (translate("queue.confirm_clear", count=len(targets)) if action == "clear_queue"
              else translate("queue.confirm_review", iid=entries[0]['mr']))
    return prompt, [[{"text": translate("button.confirm"), "callback_data": f"cancel:{update_id}"}]]


def confirm_queue_action(db, confirmation, chat, user, dialogue, projects, admins, chats):
    if not telegram_access(user, chat, admins, chats):
        return translate("queue.action_unavailable"), False, False
    with db:
        row = db.execute("""DELETE FROM queue_confirmations WHERE id=? AND chat=? AND user=?
            RETURNING expires, targets""", (confirmation, chat, user)).fetchone()
        if not row:
            return translate("queue.confirmation_expired"), False, False
        if row[0] < time.time():
            return translate("queue.confirmation_expired"), False, True
        entries = {entry["id"]: entry for entry in queue_entries(db, projects, user, chat, admins, chats)}
        cancelled = []
        for job, action in json.loads(row[1]):
            running = action == "stop_current"
            entry = entries.get(job)
            if not entry or entry["running"] != running:
                continue
            admin = user in dialogue.admins
            if action in {"clear_queue", "stop_current"} and not admin:
                continue
            if (running and not entry["code_running"]) or (not running and not (admin or entry["mine"])):
                continue
            updated = db.execute("UPDATE review_jobs SET status='cancelled', notice=0 WHERE update_id=?", (job,))
            if updated.rowcount:
                cancelled.append((action, entry["mr"]))
                logger.info("Queue cancellation recorded: job=%s action=%s", job, action)
    if not cancelled:
        return translate("queue.already_changed"), False, True
    action, iid = cancelled[0]
    if len(cancelled) == 1 and action != "clear_queue":
        return translate("queue.review_cancelled", iid=iid), True, True
    return translate("queue.cancelled_count", cancelled=len(cancelled)), True, True


def handle_dialogue(db, token, chat, user, message, update_id, text, dialogue, projects, admins, chats, username):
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
        notify(token, chat, voiced(translate("dialogue.rate_limit"), category="rate"), **links)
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
               "queue_admin": user in dialogue.admins,
               "history": []}
    for turn in history:
        candidate = [turn, *context["history"]]
        if len(json.dumps({**context, "history": candidate}, ensure_ascii=False)) > limits["context_chars"]:
            break
        context["history"] = candidate
    try:
        decision = dialogue.decide(context)
        action = decision["action"]
        category = {"review": "review", "rerun_review": "review", "review_status": "review",
                    "status": "status", "reply": "format"}.get(action, "cancellation")
        links_in_message = mr_links(text) if action in {"review", "rerun_review", "review_status"} else []
        if len(links_in_message) > 1:
            answer, buttons = translate("dialogue.one_link"), []
            category = "missing"
        else:
            if links_in_message:
                decision = {**decision, "target": links_in_message[0]}
            answer, buttons = dialogue_action(db, update_id, chat, user, decision, dialogue, projects, admins, chats)
    except HTTPError as exc:
        logger.warning("Dialogue request failed: HTTP %s", exc.code)
        answer, buttons = voiced(translate("error.http", code=exc.code), category=failure_voice(exc)), []
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, AttributeError, sqlite3.Error) as exc:
        logger.warning("Dialogue request failed: %s", type(exc).__name__)
        answer, buttons = voiced(translate("dialogue.failed"),
                                category=failure_voice(exc)), []
    else:
        if decision["action"] != "reply":
            if answer and category != "review":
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


def handle_message(db, token, message, update_id, username, projects, admins, chats, dialogue=None):
    chat = message["chat"]
    chat_id = chat["id"]
    user_id = message.get("from", {}).get("id")
    text = (message.get("text") or message.get("caption", "")).strip()
    if chat["type"] not in {"private", "group", "supergroup"} or user_id is None:
        return
    if not telegram_access(user_id, chat_id, admins, chats):
        logger.info("Telegram access denied: user=%s chat=%s", user_id, chat_id)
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
        if dialogue is None and (mentioned or replied):
            links = mr_links(text)
            if len(links) > 1:
                notify(token, chat_id, voiced(translate("dialogue.one_link"), category="missing"),
                       reply_parameters={"message_id": message["message_id"]})
                return
            if links:
                link = links[0]
    request = re.sub(rf"(?<!\S)@{re.escape(username)}(?!\S)", "", review_request(text, username), flags=re.I)
    parts = [part.rstrip(".,;:!?)]}") for part in request.split()]
    links = mr_links(request)
    if len(parts) >= 2 and links and all(part.startswith("https://") for part in parts):
        host = extract_host(links[0])
        path, _ = parse_mr(links[0], host)
        project = projects.get(f"{host}/{path}")
        if permits(project, user_id, chat_id, admins, chats):
            tracker_host = project.tracker_host or "tracker.yandex.ru"
            task_parts = [tracker_link_keys(part, tracker_host, project.task_pattern)
                          for part in parts if part != links[0]]
            keys = list(dict.fromkeys(key for matches in task_parts for key in matches))
            if keys or len(links) == 1:
                if len(links) != 1:
                    answer, buttons = voiced(translate("dialogue.one_link"), category="missing"), []
                elif not keys or not all(task_parts) or parts.count(links[0]) != 1:
                    answer, buttons = voiced(translate("context.request_task_links"), category="missing"), []
                else:
                    limits = dialogue.limits if dialogue else {"user_jobs": 2147483647, "total_jobs": 2147483647}
                    answer, buttons = start_dialogue_review(
                        db, update_id, chat_id, user_id, links[0], projects, admins, chats, limits,
                        rerun=True, requested_task=keys,
                    )
                if answer:
                    reply_options = {"reply_parameters": {"message_id": message["message_id"]}}
                    if buttons:
                        reply_options["reply_markup"] = {"inline_keyboard": buttons}
                    notify(token, chat_id, answer, **reply_options)
                return
    if dialogue:
        handle_dialogue(db, token, chat_id, user_id, message, update_id, text, dialogue, projects, admins, chats, username)
        return
    host = extract_host(link)
    mr = parse_mr(link, host)
    project = projects.get(f"{host}/{mr[0]}") if mr else None
    if not mr:
        reply = voiced(translate("dialogue.send_link"), category="missing")
    elif not permits(project, user_id, chat_id, admins, chats):
        reply = voiced(translate("queue.project_denied"), category="access")
    else:
        legacy_project = project.path if resolve_project(projects, project.path) is project else None
        queued = enqueue(db, update_id, chat_id, user_id, project.key, mr[1], legacy_project=legacy_project)
        if queued in {"ready", "waiting"}:
            if queued == "ready":
                return
            reply = voiced(translate("queue.enqueued", iid=mr[1]), category="enqueued")
        elif queued == "replay":
            return
        else:
            reply = voiced(translate("queue.already_active", iid=mr[1]), category="duplicate")
    notify(token, chat_id, reply, reply_parameters={"message_id": message["message_id"]})


CALLBACK = re.compile(r"(code|context_cancel|publish|report|retry_review):([0-9]{1,18})")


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
        return translate("report.send_failed"), "report_failed"
    return translate("report.sent"), "report_sent"


def handle_callback(db, token, query, projects, admins, chats, dialogue=None, *, update_id=None):
    answer = translate("callback.unavailable")
    category = "callback_error"
    clear_context_buttons = None
    replace_confirmation = False
    match = CALLBACK.fullmatch(query.get("data") or "")
    cancellation = re.fullmatch(r"cancel:([0-9]{1,18})", query.get("data") or "")
    if cancellation and dialogue:
        answer, completed, replace_confirmation = confirm_queue_action(
            db, int(cancellation[1]), query.get("message", {}).get("chat", {}).get("id"),
            query["from"]["id"], dialogue, projects, admins, chats,
        )
        category = "queue_cancelled" if completed else "callback_error"
    elif match:
        action, job_id = match.groups()
        row = db.execute("""SELECT j.chat_id, j.project, j.status, r.snapshot, j.user_id, j.mr_iid, j.running
            FROM review_jobs j
            JOIN gitlab_results r USING(update_id) WHERE j.update_id=?""", (job_id,)).fetchone()
        if row:
            chat, key, status, raw, owner, iid, running = row
            project = resolve_project(projects, key)
            user = query["from"]["id"]
            if query.get("message", {}).get("chat", {}).get("id") == chat and permits(project, user, chat, admins, chats):
                snapshot = json.loads(raw or "{}")
                if action == "report":
                    if status in REVIEW_RESULT_STATUSES and snapshot.get("review"):
                        answer, category = send_review_report(db, token, query, project, job_id, iid, status, snapshot)
                elif action == "retry_review":
                    if (update_id is not None and can_retry_review(status, snapshot)
                            and (user == owner or (dialogue and user in dialogue.admins))):
                        legacy = project.path if resolve_project(projects, project.path) is project else None
                        limits = ({"user_limit": dialogue.limits["user_jobs"], "total_limit": dialogue.limits["total_jobs"]}
                                  if dialogue else {})
                        queued = enqueue(db, update_id, chat, user, project.key, iid, legacy_project=legacy,
                                         retry_of=int(job_id), requested_task=snapshot.get("requested_task"), **limits)
                        answer = translate(f"callback.retry_review_{queued}")
                        if queued in {"ready", "waiting"}:
                            category = "enqueued"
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
                                if snapshot.get("unavailable_tasks") and snapshot.get("task_context"):
                                    snapshot["confirmed_partial_context"] = True
                                else:
                                    snapshot["confirmed_without_task"] = True
                                snapshot.pop("tracker_error", None)
                        elif (action == "publish" and (user == owner or user in admins)
                              and status in {"awaiting_publish", "publish_failed"}
                              and project.publication == "manual" and project.gitlab.write_token):
                            next_status = "publish_pending"
                        if action in {"code", "context_cancel"} and user == owner:
                            if status == "cancelled":
                                answer = translate("callback.already_cancelled")
                                category = "queue_cancelled"
                                clear_context_buttons = (chat, project, iid)
                            elif snapshot.get("confirmed_partial_context"):
                                answer = translate("callback.partial_context_enqueued")
                                category = "code_only"
                                clear_context_buttons = (chat, project, iid)
                            elif status == "git_pending" and snapshot.get("confirmed_without_task"):
                                answer = (translate("callback.code_running") if running
                                          else translate("callback.code_waiting"))
                                category = "code_only"
                                clear_context_buttons = (chat, project, iid)
                            elif snapshot.get("confirmed_without_task"):
                                answer = translate("callback.code_confirmed")
                                category = "code_only"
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
                                    answer = translate("callback.cancelled")
                                    category = "queue_cancelled"
                                    clear_context_buttons = (chat, project, iid)
                                elif action == "code":
                                    answer = translate("callback.partial_context_enqueued"
                                                       if snapshot.get("confirmed_partial_context")
                                                       else "callback.code_enqueued")
                                    category = "code_only"
                                    clear_context_buttons = (chat, project, iid)
                                else:
                                    db.execute("UPDATE review_jobs SET publish_message_id=? WHERE update_id=?",
                                               (query["message"].get("message_id"), job_id))
                                    answer = translate("callback.action_enqueued")
                                    category = "publish_enqueued"
                            elif action == "code":
                                answer = translate("callback.mr_busy")
                                category = "duplicate"
    response = voiced(answer, category=category)
    try:
        callback_text = answer if replace_confirmation or len(response) > 200 else response
        telegram(token, "answerCallbackQuery", callback_query_id=query["id"], text=callback_text)
    except (OSError, RuntimeError):
        logger.warning("Telegram callback acknowledgement failed")
    if replace_confirmation and (message_id := query.get("message", {}).get("message_id")):
        chat = query["message"]["chat"]["id"]
        try:
            telegram(token, "editMessageText", chat_id=chat, message_id=message_id, text=response,
                     reply_markup={"inline_keyboard": []})
        except (OSError, RuntimeError):
            logger.warning("Telegram queue confirmation edit failed: chat=%s message=%s", chat, message_id)
            notify(token, chat, response, reply_parameters={"message_id": message_id, "allow_sending_without_reply": True})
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


def poll_once(db_path, token, projects, admins, chats, offset, username, dialogue=None):
    if username is None:
        username = telegram(token, "getMe")["username"].lower()
    updates = telegram(token, "getUpdates", offset=offset, timeout=30,
                       allowed_updates=["message", "callback_query"])
    if updates:
        logger.info("Telegram updates received: count=%d", len(updates))
    with closing(open_queue(db_path)) as db:
        for update in updates:
            if "message" in update:
                handle_message(db, token, update["message"], update["update_id"], username, projects, admins, chats, dialogue)
            elif "callback_query" in update:
                handle_callback(db, token, update["callback_query"], projects, admins, chats, dialogue,
                                update_id=update["update_id"])
            offset = update["update_id"] + 1
    return offset, username


async def poll(db_path, token, projects, admins, chats, dialogue=None):
    offset, username = 0, None
    heartbeat_at = float("-inf")
    while True:
        try:
            offset, username = await asyncio.to_thread(poll_once, db_path, token, projects, admins, chats, offset, username, dialogue)
        except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as exc:
            logger.warning("Telegram poll: %s", error_message(exc))
            await asyncio.sleep(5)
        else:
            now = time.monotonic()
            if now >= heartbeat_at:
                logger.info("Telegram polling active for @%s", username)
                heartbeat_at = now + 60


def open_work_once(db_path, projects, token, admins, chats, dialogue, worker_name):
    with closing(open_queue(db_path)) as db:
        return work_once(db, projects, token, admins, chats, dialogue, worker_name=worker_name)


async def worker(db_path, projects, token, admins, chats, dialogue, worker_name):
    logger.info("Queue worker started: worker=%s idle_poll_seconds=2 heartbeat_seconds=%s",
                worker_name, HEARTBEAT_SECONDS)
    heartbeat_at = float("-inf")
    while True:
        started = time.monotonic()
        cycle = asyncio.create_task(asyncio.to_thread(
            open_work_once, db_path, projects, token, admins, chats, dialogue, worker_name
        ))
        try:
            while not cycle.done():
                done, _ = await asyncio.wait({cycle}, timeout=HEARTBEAT_SECONDS)
                if not done:
                    logger.info("Queue worker busy: worker=%s cycle_seconds=%.1f",
                                worker_name, time.monotonic() - started)
            worked = cycle.result()
        except asyncio.CancelledError:
            cycle.cancel()
            logger.info("Queue worker shutdown requested: worker=%s", worker_name)
            raise
        except Exception as exc:
            logger.error("Queue worker stopped: worker=%s error_type=%s", worker_name, type(exc).__name__)
            raise
        if worked:
            heartbeat_at = float("-inf")
        else:
            now = time.monotonic()
            if now >= heartbeat_at:
                logger.info("Queue worker idle: worker=%s", worker_name)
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
    admins = dialogue_admin_ids(config)
    chats = set(telegram_config.get("chat_ids", [])) if config else ids("TELEGRAM_CHAT_IDS")
    if not (admins or chats):
        raise SystemExit(translate("error.telegram_access_required"))
    token = secret(telegram_config.get("token_file") or os.environ["TELEGRAM_TOKEN_FILE"])
    db_path = os.environ["DB_PATH"]
    projects = configure_projects(Path(db_path).parent / "git", config)
    for repository in {project.repositories for project in projects.values()}:
        repository.cleanup_stale()
    dialogue = configure_dialogue(config)
    with closing(open_queue(db_path)) as db, db:
        recovered = db.execute("UPDATE review_jobs SET running=0 WHERE running=1").rowcount
    logger.info("Bot started: config=%s projects=%d admins=%d allowed_chats=%d recovered_jobs=%d dialogue=%s",
                "toml" if config else "env", len(projects), len(admins), len(chats), recovered, dialogue is not None)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(poll(db_path, token, projects, admins, chats, dialogue))
        tasks.create_task(worker(db_path, projects, token, admins, chats, dialogue, "review"))
        tasks.create_task(worker(db_path, projects, token, admins, chats, dialogue, "publication"))


if __name__ == "__main__":
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    asyncio.run(main())
