from base64 import b64encode
from hashlib import sha256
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
from review import DEFAULT_CONTEXT, DEFAULT_OUTPUT, ReviewError, Reviewer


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
    sources = {}
    tasks = task.get("tasks")
    for item in tasks or [task]:
        texts = [item.get("description"), *(comment["text"] for comment in item.get("comments", [])),
                 *(image.get("text") for image in item.get("images", []))]
        sources[item.get("key")] = [" ".join(source.split()) for source in texts if isinstance(source, str)]
    task_keys = {}
    grouped = {}
    code_needed = {}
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
            if tasks:
                key, separator, quote = criterion.partition(": ")
                if not separator or key not in sources:
                    continue
                texts = sources[key]
                task_keys[criterion] = [key]
            else:
                quote = criterion
                texts = next(iter(sources.values()))
            if status not in ("met", "partial", "unmet", "unverified") or not quote or not any(
                quote in text for text in texts
            ):
                continue
            judgments = grouped.setdefault(criterion, {})
            judgments.setdefault(status, evidence.strip())
            if "needs_code" in row:
                code_needed[criterion] = code_needed.get(criterion, False) or row["needs_code"] is True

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
        row = {"criterion": criterion, "status": status, "evidence": evidence}
        if tasks:
            row["task_keys"] = task_keys[criterion]
        if criterion in code_needed:
            row["needs_code"] = code_needed[criterion] or len(verified) > 1
        assessments.append(row)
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


def assess_regressions(batches):
    scenarios = {}
    for batch in batches:
        if not isinstance(batch, list):
            continue
        for row in batch:
            if not isinstance(row, dict):
                continue
            scenario, status, evidence = (row.get(key) for key in ("scenario", "status", "evidence"))
            if not all(isinstance(value, str) and value.strip() for value in (scenario, status, evidence)):
                continue
            if status not in {"checked", "risk", "unverified"}:
                continue
            scenario = " ".join(scenario.split())[:200]
            existing = scenarios.get(scenario.casefold())
            if not existing or {"checked": 0, "unverified": 1, "risk": 2}[status] > {
                "checked": 0, "unverified": 1, "risk": 2
            }[existing["status"]]:
                scenarios[scenario.casefold()] = {
                    "scenario": scenario, "status": status, "evidence": evidence.strip()[:600],
                    "needs_code": row.get("needs_code") is True,
                }
    return list(scenarios.values())


def validate_review(raw, metadata, snapshot, *, engine=f"PR-Agent {VERSION}"):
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
        "engine": engine, "diff_refs": snapshot["diff_refs"], "version_id": snapshot["version_id"],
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
    result["regressions"] = assess_regressions(metadata.get("regression_batches") or [review.get("regressions")])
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
    def __init__(self, endpoint, model, token, *, prompt_file=None, timeout=1200, ai_timeout=300, retries=0, image_model=None,
                 deep_model=None, deep_ai_timeout=None, context=DEFAULT_CONTEXT, deep_context=None,
                 output=DEFAULT_OUTPUT, deep_output=None, reasoning_effort="low"):
        self.instructions = "\n\n".join((load_prompt("review", prompt_file), load_prompt("agent-review-format"),
                                         load_prompt("agent-regressions")))
        self.timeout = timeout
        self.ai_timeout = ai_timeout
        self.retries = retries
        self.endpoint = endpoint
        self.model = model
        self.deep_model = deep_model
        self.deep_ai_timeout = ai_timeout if deep_ai_timeout is None else deep_ai_timeout
        if reasoning_effort not in ("low", "high", "max"):
            raise ValueError(translate("error.review_reasoning_effort"))
        self.reasoning_effort = reasoning_effort
        self.context = context
        self.deep_context = context if deep_context is None else deep_context
        self.output = output
        self.deep_output = output if deep_output is None else deep_output
        self.token = token
        self.image_model = image_model or model
        self.publication_reviewer = Reviewer(endpoint, model, token)

    def model_limits(self, model):
        if model == self.deep_model:
            return {"context": self.deep_context, "output": self.deep_output}
        return {"context": self.context, "output": self.output}

    def generation_settings(self, model):
        return {
            "max_tokens": self.model_limits(model)["output"],
            "reasoning_effort": self.reasoning_effort,
        }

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

    def review(self, gitlab, snapshot, project, *, checkout=None, cancelled=lambda: False, job_id=None,
               checkpoint=None):
        result = self._review(gitlab, snapshot, project, cancelled=cancelled, job_id=job_id, checkpoint=checkpoint)
        model = result.get("route", {}).get("passes", [{}])[-1].get("model", self.model)
        task = snapshot.get("task_context")
        regressions = result.get("regressions", [])
        if checkout is not None and (
            (result["coverage"]["total_chunks"] > 1 and (task or regressions))
            or (task and (not result["requirements"] or any(
                row["status"] == "unverified" and row.get("needs_code", True) for row in result["requirements"]
            )))
            or any(row["needs_code"] for row in regressions)
        ):
            self.verify_requirements(checkout, snapshot, result, model, cancelled, job_id)
        if result.get("recommendation") == "no_concerns_found" and (
            any(row["status"] != "met" for row in result["requirements"])
            or any(row["status"] != "checked" for row in result.get("regressions", []))
        ):
            result["recommendation"] = "needs_review"
        return result

    def verify_requirements(self, checkout, snapshot, result, model, cancelled, job_id):
        started = monotonic()
        limits = self.model_limits(model)
        logger.info("job=%s requirements review started: model=%s max_completion_tokens=%s",
                    job_id, model, limits["output"])
        evidence = []
        checkpoints = []
        failed = False
        initial = {row["criterion"]: row for row in result["requirements"]}
        try:
            answer = Reviewer(self.endpoint, model, self.token, context_tokens=limits["context"],
                              output_tokens=limits["output"]).review_with_files(
                checkout, {
                    "head_sha": snapshot["diff_refs"]["head_sha"],
                    "task_context": snapshot["task_context"],
                    "requirements": result["requirements"],
                    "regressions": result.get("regressions", []),
                    "diff_findings": [
                        {"title": finding["title"], "severity": finding["severity"], "position": finding["position"]}
                        for finding in result["findings"]
                    ],
                    "changed_paths": [file["new_path"] for file in snapshot["diffs"]],
                }, "requirements-review", cancelled=cancelled, deadline=started + min(self.timeout, 600),
                evidence=evidence, checkpoints=checkpoints,
            )
            summary = json.loads(answer)
            rows = summary["requirements"]
            regressions = summary["regressions"]
            if not isinstance(rows, list) or not isinstance(regressions, list):
                raise ValueError("Expected requirements and regression lists")
            checkpoints.append(summary)
        except (ReviewError, ValueError, KeyError, TypeError) as exc:
            if cancelled():
                raise ReviewError(translate("error.cancelled")) from None
            reason = str(exc) if isinstance(exc, ReviewError) else translate("error.model_response")
            logger.warning("job=%s requirements review failed: %s", job_id, reason)
            failed = True

        read_lines = {}
        for file in snapshot["diffs"]:
            if file["new_path"] in result["coverage"]["omitted"] or file["new_path"] in result["coverage"]["clipped"]:
                continue
            _, new_lines = changed_lines(file["diff"])
            read_lines.setdefault(file["new_path"], set()).update(new_lines)
        for entry in evidence:
            if entry["request"]["name"] == "read_file" and (path := entry["result"].get("path")):
                read_lines.setdefault(path, set()).update(line for line, _ in entry["result"]["lines"])
        def grounded(batch):
            for row in batch:
                if not isinstance(row, dict) or not isinstance(row.get("evidence"), str):
                    continue
                if row.get("status") == "unverified":
                    yield row
                    continue
                refs = row.get("references")
                if not isinstance(refs, list) or not refs or not all(
                    isinstance(ref, list) and len(ref) == 2 and isinstance(ref[0], str)
                    and type(ref[1]) is int and ref[1] in read_lines.get(ref[0], ()) for ref in refs
                ):
                    continue
                locations = ", ".join(f"{path}:{line}" for path, line in refs)
                yield {**row, "evidence": f"{row['evidence']} ({locations})"}

        grounded_requirements = [row for batch in checkpoints for row in grounded(batch["requirements"])]
        checked = assess_requirements(snapshot.get("task_context"), [grounded_requirements], incomplete=False)
        resolved_criteria = {row["criterion"] for row in checked if row["status"] != "unverified"}
        for row in grounded_requirements:
            criterion = row.get("criterion")
            aliases = row.get("aliases")
            if isinstance(criterion, str) and criterion in resolved_criteria and isinstance(aliases, list):
                for alias in aliases:
                    if isinstance(alias, str) and alias not in resolved_criteria:
                        initial.pop(alias, None)
        for row in checked:
            prior = initial.get(row["criterion"])
            if (row["status"] != "unverified" or not prior or prior["status"] == "unverified"
                    or row["evidence"].startswith(translate("evidence.conflicting"))):
                initial[row["criterion"]] = row
        result["requirements"] = list(initial.values())
        confirmed_regressions = assess_regressions([list(grounded(batch["regressions"])) for batch in checkpoints])
        resolved = {row["scenario"].casefold() for row in confirmed_regressions if row["status"] != "unverified"}
        remaining = [row for row in result.get("regressions", [])
                     if row["scenario"].casefold() not in resolved or row["status"] == "risk"]
        result["regressions"] = assess_regressions([confirmed_regressions, remaining])
        verified = sum(row["status"] != "unverified" for row in checked)
        result["requirements_review"] = {"failed": failed, "verified": verified}
        logger.info("job=%s requirements review finished: failed=%s verified=%s seconds=%.1f",
                    job_id, failed, verified, monotonic() - started)

    def _review(self, gitlab, snapshot, project, *, cancelled, job_id, checkpoint):
        if cancelled():
            raise ReviewError(translate("error.cancelled"))
        reason = direct_review_reason(snapshot) if self.deep_model else None
        model = self.deep_model if reason else self.model
        stage = "deep" if reason else "primary"
        logger.info("job=%s review_stage=%s model=%s reason=%s", job_id, stage, model, reason or "simple")
        started = monotonic()
        result = self._review_once(gitlab, snapshot, project, model, cancelled=cancelled, job_id=job_id,
                                   checkpoint=checkpoint)
        result["route"] = {"reason": reason or "simple", "passes": [{
            "stage": stage, "model": model, "seconds": round(monotonic() - started, 1),
            "usage": result["usage"], "requests": result["requests"], "coverage": result["coverage"],
        }]}
        return result

    def _review_once(self, gitlab, snapshot, project, model, *, cancelled, job_id=None, checkpoint=None):
        if not gitlab.is_current(project, snapshot):
            raise ReviewError(translate("error.agent_stale"))
        started = monotonic()
        ai_timeout = self.deep_ai_timeout if model == self.deep_model else self.ai_timeout
        generation = self.generation_settings(model)
        context_tokens = self.model_limits(model)["context"]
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
            env.update({
                "HOME": workdir, "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "DISABLE_AIOHTTP_TRANSPORT": "True",
                "REVIEW_AGENT_GENERATION": json.dumps(generation),
                "CONFIG__GIT_PROVIDER": "gitlab", "CONFIG__PUBLISH_OUTPUT": "false",
                "CONFIG__USE_REPO_SETTINGS_FILE": "false", "CONFIG__PROPAGATE_TOOL_ERRORS": "true",
                "CONFIG__REPO_CONTEXT_FILES": "[]", "PR_REVIEWER__REQUIRE_TICKET_ANALYSIS_REVIEW": "false",
                "PR_REVIEWER__REQUIRE_ESTIMATE_EFFORT_TO_REVIEW": "false",
                "PR_REVIEWER__REQUIRE_TESTS_REVIEW": "false",
                "PR_REVIEWER__PERSISTENT_FINDING_STATE": "false",
                "PR_REVIEWER__ENABLE_LARGE_PR_CHUNKING": "true",
                "PR_REVIEWER__MAX_NUMBER_OF_CALLS": "8",
                "CONFIG__MODEL": "openai/" + model, "CONFIG__FALLBACK_MODELS": "[]",
                "CONFIG__CUSTOM_MODEL_MAX_TOKENS": str(context_tokens), "CONFIG__MAX_MODEL_TOKENS": str(context_tokens),
                "CONFIG__NUM_RETRIES": str(self.retries),
                "CONFIG__AI_TIMEOUT": str(ai_timeout), "PR_REVIEWER__REQUIRE_MERGE_RECOMMENDATION": "true",
                "PR_REVIEWER__EXTRA_INSTRUCTIONS": self.instructions,
                "GITLAB__URL": gitlab.base_url.removesuffix("/api/v4"), "GITLAB__AUTH_TYPE": "private_token",
                "GITLAB__PERSONAL_ACCESS_TOKEN": gitlab.token, "OPENAI__KEY": self.token,
                "OPENAI__API_BASE": self.endpoint.removesuffix("/chat/completions"),
            })
            if urlsplit(self.endpoint).hostname == "opencode.ai":
                env["LITELLM__EXTRA_HEADERS"] = json.dumps({
                    "User-Agent": "review-bot/1.0", "X-OpenCode-Session": str(uuid4()),
                })
            if task := snapshot.get("task_context"):
                artifact = directory / "tracker.json"
                content = json.dumps(task if "tasks" in task else {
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
            fingerprint = sha256(json.dumps([
                VERSION, self.endpoint, model, snapshot["diff_refs"], snapshot.get("title"),
                snapshot.get("description"), content if task else None, self.instructions,
                env.get("ARTIFACTS__ARTIFACT_INSTRUCTIONS"), load_prompt("agent-template-replacements",
                    Path(__file__).resolve().parents[1] / "prompts" / "agent-template-replacements.json"),
                generation,
            ], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            checkpoints = directory / "chunks"
            checkpoints.mkdir()
            saved = snapshot.get("review_chunks", {})
            chunks = dict(saved.get("chunks", {})) if saved.get("fingerprint") == fingerprint else {}
            if saved and not chunks:
                snapshot.pop("review_chunks", None)
                if checkpoint is not None:
                    checkpoint()
            for key, prediction in chunks.items():
                if re.fullmatch(r"[a-f0-9]{64}", key) and isinstance(prediction, str):
                    (checkpoints / key).write_text(prediction, encoding="utf-8")

            def save_chunks():
                changed = False
                for path in checkpoints.iterdir():
                    if re.fullmatch(r"[a-f0-9]{64}", path.name) and path.name not in chunks:
                        chunks[path.name] = path.read_text(encoding="utf-8")
                        changed = True
                if changed:
                    snapshot["review_chunks"] = {"fingerprint": fingerprint, "chunks": chunks}
                    if checkpoint is not None:
                        checkpoint()
            logger.info("job=%s engine=PR-Agent version=%s model=%s diff_bytes=%s tracker_bytes=%s generation=%s",
                        job_id, VERSION, model, source.stat().st_size,
                        artifact.stat().st_size if task else 0, generation)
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
                                save_chunks()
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
                                process.wait()
                            save_chunks()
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
