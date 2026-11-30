import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from agent_review import AgentReviewer, ReviewExportError, direct_review_reason, validate_review
from localization import translate
from prompt_loader import load_prompt
from review import ReviewError


logger = logging.getLogger(__name__)
VERSION = "1.19.5"
TOKEN_KEYS = {"input": "prompt_tokens", "output": "completion_tokens", "total": "total_tokens"}
READ_TOOLS = ("read", "grep", "glob")


class OpenCodeReviewer(AgentReviewer):
    def __init__(self, endpoint, model, token, *, token_settings=None, **kwargs):
        super().__init__(endpoint, model, token, **kwargs)
        self.token_settings = {}
        for name, value in (token_settings or {}).items():
            if isinstance(value, str) and value.isascii() and value.isdecimal():
                value = int(value)
            if type(value) is not int or value < 1:
                raise ValueError(translate("error.opencode_token_limit", name=name))
            self.token_settings[name] = value

    def model_limits(self, model):
        endpoint = urlsplit(self.endpoint)
        on_go = endpoint.hostname == "opencode.ai" and endpoint.path in {
            "/inference/go/openai/v1/chat/completions", "/zen/go/v1/chat/completions",
        }
        context = 1_000_000 if on_go and model in {"deepseek-v4.1-flash", "glm-5.3"} else 96_000
        prefix = "deep_" if model == self.deep_model else ""
        return {
            "context": self.token_settings.get(prefix + "context", context),
            "output": self.token_settings.get(prefix + "output", 32_000),
        }

    def review(self, gitlab, snapshot, project, *, checkout, cancelled=lambda: False, job_id=None, checkpoint=None):
        if cancelled():
            raise ReviewError(translate("error.cancelled"))
        if not gitlab.is_current(project, snapshot):
            raise ReviewError(translate("error.agent_stale"))
        reason = direct_review_reason(snapshot) if self.deep_model else None
        model = self.deep_model if reason else self.model
        started = monotonic()
        with TemporaryDirectory(prefix="review-opencode-") as temp:
            directory = Path(temp)
            inputs = directory / "inputs"
            inputs.mkdir()
            checkout = checkout.resolve()
            files = []
            input_lines = {}
            clipped_patches = set()
            for index, file in enumerate(snapshot["diffs"]):
                entry = {key: file[key] for key in ("old_path", "new_path")}
                if file["diff"] and not (file.get("too_large") or file.get("collapsed")):
                    patch = inputs / f"{index}.diff"
                    patch.write_text(file["diff"], encoding="utf-8")
                    entry["patch"] = str(patch)
                    lines = file["diff"].split("\n")
                    input_lines[str(patch)] = len(lines) - int(not lines[-1])
                    if any(len(line) > 2000 for line in lines):
                        clipped_patches.add(str(patch))
                files.append(entry)
            context = inputs / "mr.json"
            with context.open("w", encoding="utf-8") as stream:
                json.dump({
                    key: snapshot.get(key) for key in ("diff_refs", "title", "description", "task_context")
                } | {"files": files}, stream, ensure_ascii=False, indent=2)
            with context.open("rb") as stream:
                input_lines[str(context)] = sum(1 for _ in stream)
            prompt = "\n\n".join((self.instructions, load_prompt("agent-requirements"),
                                  load_prompt("opencode-review").format(checkout=checkout, context=context),
                                  load_prompt("opencode-result")))
            logger.info("job=%s OpenCode started sha=%s model=%s files=%d context_bytes=%d timeout=%ss limits=%s",
                        job_id, snapshot["diff_refs"]["head_sha"], model, len(files),
                        context.stat().st_size, self.timeout, self.model_limits(model))
            raw, usage, requests, reads = self.run(directory, inputs, checkout, model, prompt, cancelled, job_id)
        if not gitlab.is_current(project, snapshot):
            raise ReviewError(translate("error.agent_stale_during_review"))
        try:
            coverage = raw["coverage"]
            partial = coverage["files_partially_reviewed"]
            if not isinstance(partial, list):
                raise ValueError
            reviewed = []
            for file in files:
                patch = file.get("patch")
                if patch not in reads:
                    continue
                reviewed.append(file["new_path"])
                if patch in clipped_patches or not read_all(reads[patch], input_lines[patch]):
                    partial.append(file["new_path"])
            result = validate_review(raw, {
                "input_files": reviewed, "total_chunks": 1, "failed_chunks": 0,
                "tracker_truncated": bool(snapshot.get("task_context")
                                          and not read_all(reads.get(str(context), []), input_lines[str(context)])),
            }, snapshot, engine=f"OpenCode CLI {VERSION}")
        except (KeyError, TypeError, ValueError, ReviewExportError) as exc:
            logger.warning("job=%s OpenCode report validation failed type=%s", job_id, type(exc).__name__)
            raise ReviewExportError(translate("error.opencode_invalid")) from None
        if result["recommendation"] == "no_concerns_found" and (
            result["coverage"]["partial"] or any(row["status"] != "met" for row in result["requirements"])
            or any(row["status"] != "checked" for row in result["regressions"])
        ):
            result["recommendation"] = "needs_review"
        seconds = round(monotonic() - started, 1)
        result.update(usage=usage, requests=requests, route={"reason": reason or "simple", "passes": [{
            "stage": "deep" if reason else "primary", "model": model, "seconds": seconds,
            "usage": usage, "requests": requests, "coverage": result["coverage"],
        }]})
        logger.info("job=%s OpenCode finished seconds=%s steps=%s usage=%s files_reviewed=%s",
                    job_id, seconds, requests, usage, result["coverage"]["files_reviewed"])
        return result

    def run(self, directory, inputs, checkout, model, prompt, cancelled, job_id):
        options = {"baseURL": self.endpoint.removesuffix("/chat/completions"),
                   "timeout": 1000 * (self.deep_ai_timeout if model == self.deep_model else self.ai_timeout)}
        if urlsplit(self.endpoint).hostname == "opencode.ai":
            options["headers"] = {"X-OpenCode-Session": str(uuid4())}
        model_limits = self.model_limits(model)
        config = {
            "autoupdate": False, "share": "disabled", "lsp": False,
            "enabled_providers": ["review-api"],
            "provider": {"review-api": {
                "npm": "@ai-sdk/openai-compatible", "env": ["REVIEW_OPENCODE_KEY"],
                "options": options,
                "models": {model: {"name": model, "tool_call": True,
                                   "limit": model_limits}},
            }},
            "agent": {"review": {"mode": "primary", "permission": {
                "*": "deny", "grep": "allow", "glob": "allow",
                "external_directory": {str(checkout / "*"): "allow", "*/../*": "deny"},
                # In a non-Git working directory OpenCode reports read targets relative to /.
                "read": {str(inputs / "*").lstrip("/"): "allow", str(checkout).lstrip("/"): "allow",
                         str(checkout / "*").lstrip("/"): "allow", str(checkout / ".git").lstrip("/"): "deny"},
            }}},
        }
        names = ("PATH", "LANG", "SSL_CERT_FILE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "no_proxy", "ALL_PROXY", "all_proxy")
        env = {name: os.environ[name] for name in names if name in os.environ}
        if certificates := os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE"):
            env["NODE_EXTRA_CA_CERTS"] = certificates
        env.update({
            "HOME": str(directory), "XDG_CONFIG_HOME": str(directory / "config"),
            "XDG_DATA_HOME": str(directory / "data"), "XDG_CACHE_HOME": str(directory / "cache"),
            "XDG_STATE_HOME": str(directory / "state"),
            "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": str(model_limits["output"]),
            "OPENCODE_CONFIG_CONTENT": json.dumps(config), "REVIEW_OPENCODE_KEY": self.token,
            "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        })
        prompt_path = directory / "prompt"
        prompt_path.write_text(prompt, encoding="utf-8")
        events = directory / "events.jsonl"
        events.touch()
        answer = []
        usage = {}
        reads = {}
        requests = 0
        failed = False
        finish = None
        try:
            with (prompt_path.open("rb") as stdin, events.open("ab") as stdout, events.open("rb") as stream,
                  subprocess.Popen(["opencode", "run", "--agent", "review", "--format", "json", "--title", "MR review",
                                    "--model", f"review-api/{model}"],
                                   cwd=directory, env=env, stdin=stdin, stdout=stdout,
                                   stderr=subprocess.DEVNULL, start_new_session=True) as process):
                deadline = monotonic() + self.timeout
                try:
                    while True:
                        position = stream.tell()
                        line = stream.readline()
                        if line.endswith(b"\n"):
                            event = json.loads(line)
                            part = event.get("part") or {}
                            match event.get("type"):
                                case "step_start":
                                    answer.clear()
                                case "step_finish":
                                    requests += 1
                                    finish = part.get("reason")
                                    tokens = part.get("tokens") or {}
                                    for key, name in TOKEN_KEYS.items():
                                        if type(tokens.get(key)) is int:
                                            usage[name] = usage.get(name, 0) + tokens[key]
                                    logger.info("job=%s OpenCode step=%d usage=%s", job_id, requests, usage)
                                case "tool_use":
                                    tool = part.get("tool")
                                    state = part.get("state") or {}
                                    if tool == "read" and state.get("status") == "completed":
                                        display = (state.get("metadata") or {}).get("display") or {}
                                        if display.get("type") == "file":
                                            reads.setdefault(display["path"], []).append(
                                                (display["lineStart"], display["lineEnd"]))
                                    if tool in READ_TOOLS:
                                        logger.info("job=%s OpenCode tool=%s", job_id, tool)
                                case "text":
                                    answer.append(part["text"])
                                case "error":
                                    failed = True
                        else:
                            stream.seek(position)
                            if process.poll() is not None:
                                # The child may have appended its last event since readline hit EOF.
                                if line or position == events.stat().st_size:
                                    break
                                continue
                            try:
                                process.wait(timeout=0.2)
                            except subprocess.TimeoutExpired:
                                pass
                        if cancelled():
                            raise ReviewError(translate("error.cancelled"))
                        if monotonic() >= deadline:
                            raise ReviewExportError(translate("error.opencode_timeout"))
                finally:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                if failed or process.returncode:
                    logger.warning("job=%s OpenCode failed exit=%s error_event=%s", job_id, process.returncode, failed)
                    raise ReviewExportError(translate("error.opencode_failed"))
                if finish in {"length", "content-filter", "error", "tool-calls"}:
                    logger.warning("job=%s OpenCode incomplete response finish=%s steps=%s", job_id, finish, requests)
                    raise ReviewExportError(translate("error.opencode_invalid"))
            response = "".join(answer).strip()
            fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", response, re.DOTALL | re.IGNORECASE)
            return json.loads(fenced[1] if fenced else response), usage, requests, reads
        except OSError:
            raise ReviewError(translate("error.opencode_start")) from None
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            logger.warning("job=%s OpenCode JSON parsing failed type=%s steps=%s",
                           job_id, type(exc).__name__, requests)
            raise ReviewExportError(translate("error.opencode_invalid")) from None


def read_all(ranges, line_count):
    covered = 0
    for start, end in sorted(ranges):
        if start > covered + 1:
            break
        covered = max(covered, end)
    return covered >= line_count
