from base64 import b64encode
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from localization import translate
from process_logs import model_request
from prompt_loader import load_prompt
from review import ReviewError, Reviewer


VERSION = "0.50.0"
ARTIFACT_LIMIT = 50_000
RECOMMENDATIONS = {"no_concerns_found", "needs_review", "changes_required"}
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
HEADER = re.compile(r"^\[(minor|major|critical)\]\s*(?:\[(old)\]\s*)?(.+)$", re.I)
logger = logging.getLogger(__name__)
SCREENING_REASONS = {"simple", "business_logic", "cross_module", "missing_context"}
RISKY_PATH = re.compile(
    r"(?:^|/)(?:migrations?|policies|permissions?|auth|jobs|queues?|transactions?|routes|"
    r"contracts?|payments?|integrations?)(?:/|\.|$)|(?:^|/)(?:openapi|swagger)(?:\.|/|$)", re.I,
)


def direct_review_reason(snapshot):
    diffs = snapshot["diffs"]
    if snapshot["incomplete"] or not diffs or any(not file["diff"] for file in diffs):
        return "partial"
    if any(RISKY_PATH.search(file[key]) for file in diffs for key in ("old_path", "new_path")):
        return "sensitive_path"
    if len(diffs) > 10 or sum(len(file["diff"].encode()) for file in diffs) > 30_000:
        return "large_diff"
    lines = (changed_lines(file["diff"]) for file in diffs)
    if sum(len(old) + len(new) for old, new in lines) > 200:
        return "large_diff"
    return None


def screening_reason(raw, details):
    decisions = (details.get("screening_batches") if details["total_chunks"] > 1
                 else [raw["review"].get("screening_reason")])
    if (not isinstance(decisions, list) or len(decisions) != details["total_chunks"]
            or any(not isinstance(value, str) or value not in SCREENING_REASONS for value in decisions)):
        return "invalid_screening"
    return next((value for value in decisions if value != "simple"), "simple")


class ReviewExportError(ReviewError):
    pass


def assess_requirements(task, batches, incomplete):
    if not task:
        return []
    sources = [task.get("description"), *(item["text"] for item in task.get("comments", [])),
               *(item.get("text") for item in task.get("images", []))]
    sources = [" ".join(source.split()) for source in sources if isinstance(source, str)]
    grouped = {}
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for row in batch:
            if not isinstance(row, dict):
                continue
            criterion, status, evidence = (row.get(key) for key in ("criterion", "status", "evidence"))
            if not all(isinstance(value, str) and value.strip() for value in (criterion, status, evidence)):
                continue
            criterion = " ".join(criterion.split())
            if status not in ("met", "partial", "unmet", "unverified") or not any(
                criterion in source for source in sources
            ):
                continue
            judgments = grouped.setdefault(criterion, {})
            judgments.setdefault(status, evidence.strip())

    assessments = []
    for criterion, judgments in grouped.items():
        verified = {status: evidence for status, evidence in judgments.items() if status != "unverified"}
        if len(verified) > 1:
            status = "unverified"
            evidence = translate("evidence.conflicting") + " / ".join(verified.values())
        else:
            status, evidence = next(iter((verified or judgments).items()))
            if incomplete and status in ("met", "unmet"):
                status = "unverified"
                evidence = translate("evidence.partial") + evidence
        assessments.append({"criterion": criterion, "status": status, "evidence": evidence})
    return assessments


def changed_lines(patch):
    old_changed, new_changed = set(), set()
    old = new = old_left = new_left = 0
    for line in patch.split("\n"):
        if match := HUNK.match(line):
            old, old_count, new, new_count = match.groups()
            old, new = int(old), int(new)
            old_left, new_left = int(old_count or 1), int(new_count or 1)
        elif line.startswith("-") and old_left:
            old_changed.add(old)
            old += 1
            old_left -= 1
        elif line.startswith("+") and new_left:
            new_changed.add(new)
            new += 1
            new_left -= 1
        elif line.startswith(" ") and old_left and new_left:
            old += 1
            new += 1
            old_left -= 1
            new_left -= 1
    return old_changed, new_changed


def validate_review(raw, metadata, snapshot):
    try:
        review = raw["review"]
        verdict = review["merge_recommendation"]
        coverage = raw["coverage"]
        omitted = coverage["files_not_reviewed"]
        clipped = coverage["files_partially_reviewed"]
        issues = review["key_issues_to_review"]
        total, failed = metadata["total_chunks"], metadata["failed_chunks"]
        inputs = metadata["input_files"]
        if (verdict not in RECOMMENDATIONS or not isinstance(issues, list)
                or any(not isinstance(items, list) or any(not isinstance(item, str) for item in items)
                       for items in (omitted, clipped, inputs))
                or type(total) is not int or type(failed) is not int or not 0 <= failed < total):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ReviewExportError(translate("error.agent_invalid")) from None

    diffs = {file["new_path"]: file for file in snapshot["diffs"]}
    omitted = sorted(set(omitted) | {
        path for path, file in diffs.items()
        if path not in inputs or not file["diff"] or file.get("too_large") or file.get("collapsed")
    })
    reviewed = set(inputs) - set(omitted)
    findings = []
    rejected = 0
    seen = set()
    for issue in issues:
        try:
            path = issue["relevant_file"]
            if not isinstance(path, str):
                raise ValueError
            if path not in diffs:
                path = path.strip()
            header = HEADER.fullmatch(issue["issue_header"].strip())
            severity, old, title = header.groups() if header else ("unknown", None, issue["issue_header"].strip())
            body = issue["issue_content"].strip()
            start, end = issue["start_line"], issue["end_line"]
            file = diffs.get(path)
            if file is None and old:
                file = next((item for item in diffs.values() if item["old_path"] == path), None)
            if (not file or file["new_path"] not in reviewed or not title or not body
                    or type(start) is not int or type(end) is not int):
                raise ValueError
            old_lines, new_lines = changed_lines(file["diff"])
            old = bool(old or file.get("deleted_file"))
            lines = old_lines if old else new_lines
            if not 0 < start <= end or end - start >= len(lines) or any(
                line not in lines for line in range(start, end + 1)
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            rejected += 1
            continue
        suggestion = None
        explanation, separator, candidate = body.rpartition("\nSUGGESTION: ")
        if separator and explanation.strip():
            body = explanation.strip()
            if not old and start == end:
                try:
                    replacement = json.loads(candidate)
                    if (isinstance(replacement, str) and len(replacement) <= 1000
                            and all(char not in replacement for char in ("\r", "\n", "\x00", "```"))):
                        suggestion = replacement
                except ValueError:
                    pass
        key = (file["new_path"], old, start, end, title, body)
        if key in seen:
            continue
        seen.add(key)
        position = {
            **snapshot["diff_refs"], "position_type": "text",
            "old_path": file["old_path"], "new_path": file["new_path"],
            "old_line" if old else "new_line": start,
        }
        findings.append({"position": position, "end_line": end, "severity": severity.lower(),
                         "title": title, "body": body, "suggestion": suggestion})

    attachments = (snapshot.get("task_context") or {}).get("attachments_unavailable", [])
    result = {
        "engine": f"PR-Agent {VERSION}", "diff_refs": snapshot["diff_refs"], "version_id": snapshot["version_id"],
        "recommendation": verdict, "findings": findings,
        "coverage": {
            "files_in_snapshot": len(diffs), "files_reviewed": len((set(diffs) & reviewed) - set(clipped)),
            "omitted": omitted, "clipped": clipped, "total_chunks": total, "failed_chunks": failed,
            "rejected_findings": rejected, "attachments_unavailable": attachments,
            "gitlab_incomplete": snapshot["incomplete"],
            "tracker_unavailable": bool(snapshot.get("tracker_error")),
            "tracker_truncated": bool(metadata.get("tracker_truncated")),
            "partial": bool(snapshot["incomplete"] or omitted or clipped or failed or rejected
                            or attachments or snapshot.get("tracker_error") or metadata.get("tracker_truncated")),
        },
    }
    batches = metadata.get("requirement_batches") or [review.get("requirements")]
    result["requirements"] = assess_requirements(
        snapshot.get("task_context"), batches, result["coverage"]["partial"],
    )
    return result


def reconcile_findings(result, candidates, batches):
    decisions = {}
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for row in batch:
            if not isinstance(row, dict):
                continue
            index, status, evidence = (row.get(key) for key in ("id", "status", "evidence"))
            if (type(index) is int and 1 <= index <= len(candidates)
                    and status in ("confirmed", "rejected") and isinstance(evidence, str) and evidence.strip()):
                decisions.setdefault(index, {}).setdefault(status, evidence.strip())

    coverage = result["coverage"]
    excluded = set(coverage["omitted"]) | set(coverage["clipped"])
    audit = []
    for index, finding in enumerate(candidates, 1):
        judgments = decisions.get(index, {})
        status, evidence = "unverified", translate("routing.no_decision")
        if finding["position"]["new_path"] in excluded:
            evidence = translate("routing.uncovered_finding")
        elif len(judgments) > 1:
            evidence = translate("evidence.conflicting") + " / ".join(judgments.values())
        elif judgments:
            status, evidence = next(iter(judgments.items()))
        if status == "confirmed":
            result["findings"].append(finding)
        audit.append({"finding": finding, "status": status, "evidence": evidence})

    if result["recommendation"] == "no_concerns_found" and any(row["status"] != "rejected" for row in audit):
        result["recommendation"] = "needs_review"
    return audit


class AgentReviewer:
    def __init__(self, endpoint, model, token, *, prompt_file=None, timeout=900, ai_timeout=180, retries=1, image_model=None,
                 deep_model=None, deep_ai_timeout=None):
        self.instructions = load_prompt("review", prompt_file) + "\n\n" + load_prompt("agent-review-format")
        self.timeout = timeout
        self.ai_timeout = ai_timeout
        self.retries = retries
        self.endpoint = endpoint
        self.model = model
        self.deep_model = deep_model
        self.deep_ai_timeout = ai_timeout if deep_ai_timeout is None else deep_ai_timeout
        self.token = token
        self.image_model = image_model or model
        self.publication_reviewer = Reviewer(endpoint, model, token)

    def find_duplicate(self, body, position, candidates):
        return self.publication_reviewer.find_duplicate(body, position, candidates)

    def describe_image(self, data, mime, source_text, *, timeout=45):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "User-Agent": "review-bot/1.0"}
        if urlsplit(self.endpoint).hostname == "opencode.ai":
            headers["X-OpenCode-Session"] = str(uuid4())
        image_url = f"data:{mime};base64," + b64encode(data).decode("ascii")
        request = Request(self.endpoint, headers=headers, data=json.dumps({
            "model": self.image_model,
            "messages": [
                {"role": "system", "content": load_prompt("tracker-image")},
                {"role": "user", "content": [
                    {"type": "text", "text": source_text[:4000] or load_prompt("tracker-image-context")},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ]},
            ],
        }).encode())
        with model_request("tracker_image", self.image_model, timeout):
            with urlopen(request, timeout=timeout) as response:
                text = json.load(response)["choices"][0]["message"]["content"]
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Empty image description")
        return text.strip()[:3000]

    def review(self, gitlab, snapshot, project, *, cancelled=lambda: False,
               on_stage=lambda stage, reason: None, job_id=None):
        if not self.deep_model:
            return self._review_once(gitlab, snapshot, project, self.model, cancelled=cancelled, job_id=job_id)

        passes = []
        candidates = []

        def run(stage, model, reason, *, screening=False):
            if cancelled():
                raise ReviewError(translate("error.cancelled"))
            on_stage(stage, reason)
            logger.info("job=%s review_stage=%s model=%s reason=%s", job_id, stage, model, reason or "-")
            started = monotonic()
            entry = {"model": model, "stage": stage}
            passes.append(entry)
            try:
                result = self._review_once(gitlab, snapshot, project, model, cancelled=cancelled,
                                           screening=screening, reason=reason, candidates=candidates, job_id=job_id)
            except ReviewExportError:
                entry["failed"] = True
                raise
            finally:
                entry["seconds"] = round(monotonic() - started, 1)
            entry["usage"] = result["usage"]
            entry["coverage"] = result["coverage"]
            entry["requests"] = result["requests"]
            return result

        reason = direct_review_reason(snapshot)
        if reason is None:
            try:
                result = run("screening", self.model, None, screening=True)
            except ReviewExportError:
                reason = "screening_failed"
            else:
                decision = result.pop("screening_reason")
                candidates = result["findings"]
                if result["coverage"]["partial"]:
                    reason = "partial"
                elif decision == "simple" and any(row["status"] == "unverified" for row in result["requirements"]):
                    reason = "missing_context"
                else:
                    reason = decision

        if reason != "simple":
            result = run("deep", self.deep_model, reason)
        result["route"] = {"reason": reason, "passes": passes}
        return result

    def _review_once(self, gitlab, snapshot, project, model, *, cancelled, screening=False,
                     reason=None, candidates=(), job_id=None):
        if not gitlab.is_current(project, snapshot):
            raise ReviewError(translate("error.agent_stale"))
        started = monotonic()
        ai_timeout = self.deep_ai_timeout if model == self.deep_model else self.ai_timeout
        with TemporaryDirectory(prefix="review-agent-") as workdir:
            directory = Path(workdir)
            source = directory / "snapshot.json"
            source.write_text(json.dumps({key: snapshot[key] for key in ("diff_refs", "diffs")}))
            output = directory / "review.json"
            metadata = directory / "coverage.json"
            names = ("PATH", "LANG", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                     "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
                     "ALL_PROXY", "all_proxy")
            env = {name: os.environ[name] for name in names if name in os.environ}
            instructions = self.instructions
            if reason:
                instructions += "\n\n" + load_prompt("agent-deep-review").format(reason=translate(f"routing.{reason}"))
            if candidates:
                candidate_file = directory / "screening-findings.json"
                records = []
                for index, finding in enumerate(candidates, 1):
                    position = finding["position"]
                    side = "old" if "old_line" in position else "new"
                    records.append({
                        "id": index, "side": side, "path": position[f"{side}_path"],
                        "start": position[f"{side}_line"], "end": finding["end_line"],
                        "severity": finding["severity"], "title": finding["title"], "body": finding["body"],
                    })
                candidate_file.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
                env["REVIEW_BOT_SCREENING_FINDINGS"] = str(candidate_file)
            env.update({
                "REVIEW_BOT_SCREENING": "1" if screening else "0",
                "HOME": workdir, "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "CONFIG__GIT_PROVIDER": "gitlab", "CONFIG__PUBLISH_OUTPUT": "false",
                "CONFIG__USE_REPO_SETTINGS_FILE": "false", "CONFIG__PROPAGATE_TOOL_ERRORS": "true",
                "CONFIG__REPO_CONTEXT_FILES": "[]", "PR_REVIEWER__REQUIRE_TICKET_ANALYSIS_REVIEW": "false",
                "PR_REVIEWER__ENABLE_LARGE_PR_CHUNKING": "true",
                "CONFIG__MODEL": "openai/" + model, "CONFIG__FALLBACK_MODELS": "[]",
                "CONFIG__CUSTOM_MODEL_MAX_TOKENS": "96000", "CONFIG__NUM_RETRIES": str(self.retries),
                "CONFIG__AI_TIMEOUT": str(ai_timeout), "PR_REVIEWER__REQUIRE_MERGE_RECOMMENDATION": "true",
                "PR_REVIEWER__EXTRA_INSTRUCTIONS": instructions,
                "GITLAB__URL": gitlab.base_url.removesuffix("/api/v4"), "GITLAB__AUTH_TYPE": "private_token",
                "GITLAB__PERSONAL_ACCESS_TOKEN": gitlab.token, "OPENAI__KEY": self.token,
                "OPENAI__API_BASE": self.endpoint.removesuffix("/chat/completions"),
            })
            if urlsplit(self.endpoint).hostname == "opencode.ai":
                env["LITELLM__EXTRA_HEADERS"] = json.dumps({"X-OpenCode-Session": str(uuid4())})
            if task := snapshot.get("task_context"):
                artifact = directory / "tracker.json"
                content = json.dumps({
                    "key": task["key"], "title": task["summary"], "description": task["description"],
                    "comments": [{"id": str(comment.get("id", "")), "text": comment["text"]}
                                 for comment in task["comments"]],
                    "images": task.get("images", []),
                    "attachments_unavailable": task.get("attachments_unavailable", []),
                }, ensure_ascii=False)
                artifact.write_text(content, encoding="utf-8")
                env.update({
                    "ARTIFACTS__ENABLE": "true", "ARTIFACTS__ARTIFACT_PATH": str(artifact),
                    "ARTIFACTS__MAX_ARTIFACT_SIZE": str(ARTIFACT_LIMIT),
                    "ARTIFACTS__ARTIFACT_LABEL": load_prompt("tracker-artifact-label"),
                    "ARTIFACTS__ARTIFACT_INSTRUCTIONS": load_prompt("agent-requirements", strip=False),
                })
            logger.info("job=%s engine=PR-Agent version=%s model=%s diff_bytes=%s tracker_bytes=%s",
                        job_id, VERSION, model, source.stat().st_size,
                        artifact.stat().st_size if task else 0)
            try:
                child_log = directory / "runner.log"
                progress_path = directory / "progress.log"
                progress_path.touch()
                with child_log.open("wb") as stream, progress_path.open(encoding="utf-8") as progress:
                    with subprocess.Popen(
                        # Keep the bot's gitlab.py off sys.path. PR-Agent imports python-gitlab.
                        [sys.executable, "-P", str(Path(__file__).with_name("agent_runner.py")), str(source),
                         str(metadata), str(progress_path), "--pr_url", gitlab.link(project, snapshot["iid"]),
                         "--json-output", str(output), "review"],
                        env=env, cwd=directory, stdin=subprocess.DEVNULL, stdout=stream,
                        stderr=subprocess.STDOUT,
                    ) as process:
                        logger.info("PR-Agent started: project=%r mr=%s pid=%d timeout=%ss model_timeout=%ss",
                                    project, snapshot["iid"], process.pid, self.timeout, ai_timeout)
                        deadline = monotonic() + self.timeout
                        try:
                            while process.poll() is None:
                                for event in progress:
                                    logger.info("job=%s PR-Agent pid=%d %s", job_id, process.pid, event.rstrip())
                                if cancelled():
                                    logger.info("PR-Agent cancelled: pid=%d", process.pid)
                                    raise ReviewError(translate("error.cancelled"))
                                remaining = deadline - monotonic()
                                if remaining <= 0:
                                    logger.warning("PR-Agent timed out: pid=%d timeout=%ss", process.pid, self.timeout)
                                    raise ReviewExportError(translate("error.agent_timeout"))
                                try:
                                    process.wait(timeout=min(1, remaining))
                                except subprocess.TimeoutExpired:
                                    continue
                        finally:
                            for event in progress:
                                logger.info("job=%s PR-Agent pid=%d %s", job_id, process.pid, event.rstrip())
                            if process.poll() is None:
                                process.kill()
                    logger.info("PR-Agent exited: pid=%d exit=%d seconds=%.1f",
                                process.pid, process.returncode, monotonic() - started)
            except OSError:
                raise ReviewError(translate("error.agent_start")) from None
            if process.returncode or not output.is_file() or not metadata.is_file():
                with child_log.open("rb") as stream:
                    stream.seek(max(0, child_log.stat().st_size - 65536))
                    tail = stream.read().lower()
                reason = next((message for markers, message in (
                    ((b"missing x-opencode-session",), translate("error.model_session")),
                    ((b"ratelimiterror",), translate("error.model_rate")),
                    ((b"authenticationerror",), translate("error.model_auth")),
                    ((b"apiconnectionerror",), translate("error.model_connection")),
                    ((b"litellm.timeout", b"apitimeouterror", b"request timed out"),
                     translate("error.model_timeout")),
                ) if any(marker in tail for marker in markers)), None)
                logger.warning("PR-Agent export failed: exit=%d review_json=%s coverage_json=%s reason=%s",
                               process.returncode, output.is_file(), metadata.is_file(), reason or "unknown")
                raise ReviewExportError(reason or translate("error.agent_no_export"))
            try:
                raw = json.loads(output.read_text())
                details = json.loads(metadata.read_text())
            except (OSError, ValueError):
                raise ReviewExportError(translate("error.agent_bad_json")) from None
            details["tracker_truncated"] = bool(task and len(content) > ARTIFACT_LIMIT)
            result = validate_review(raw, details, snapshot)
            if candidates:
                batches = (details.get("finding_decision_batches", []) if details["total_chunks"] > 1
                           else [raw["review"].get("screening_findings")])
                result["screening_audit"] = reconcile_findings(result, candidates, batches)
            if screening:
                result["screening_reason"] = screening_reason(raw, details)
            unknown = sum(finding["severity"] == "unknown" for finding in result["findings"])
            if unknown:
                logger.warning("PR-Agent findings without severity: project=%r mr=%s count=%d",
                               project, snapshot["iid"], unknown)
        if not gitlab.is_current(project, snapshot):
            raise ReviewError(translate("error.agent_stale_during_review"))
        usage = raw.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        metrics = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                   if type(usage.get(key)) is int}
        result["usage"] = metrics
        result["requests"] = details.get("successful_requests")
        logger.info("job=%s PR-Agent model=%s seconds=%.1f requests=%s usage=%s failed_chunks=%s files_reviewed=%s",
                    job_id, model, monotonic() - started, result["requests"], metrics,
                    result["coverage"]["failed_chunks"], result["coverage"]["files_reviewed"])
        return result
