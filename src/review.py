import json
import logging
import os
import re
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from gitlab import NoRedirect
from localization import translate
from process_logs import model_request
from prompt_loader import PROMPTS_DIR, load_prompt


MAX_FILE_BYTES = 512_000
DEFAULT_CONTEXT = 96_000
MAX_TOOL_CALLS = 16
DEFAULT_OUTPUT = 65536
MODEL_TIMEOUT = 90
FINAL_MODEL_TIMEOUT = 180
MAX_EVIDENCE_BYTES = 80_000

logger = logging.getLogger(__name__)

class ReviewError(RuntimeError):
    pass


TOOLS = json.loads(load_prompt("python-review-tools", PROMPTS_DIR / "python-review-tools.json"))
CHECKPOINT_TOOL = json.loads(load_prompt("requirements-checkpoint", PROMPTS_DIR / "requirements-checkpoint.json"))

DSML = "｜DSML｜"
DSML_CALLS = re.compile(r"<｜DSML｜ calls>(.*?)</｜DSML｜ calls>", re.S)
DSML_INVOKE = re.compile(r'<｜DSML｜ invoke name="([a-z_]+)">(.*?)</｜DSML｜ invoke>', re.S)
DSML_PARAMETER = re.compile(
    r'<｜DSML｜ parameter name="([a-z_]+)" string="(true|false)">(.*?)</｜DSML｜ parameter>',
    re.S,
)


def dsml_tool_calls(content):
    block = DSML_CALLS.fullmatch(content.strip())
    if block:
        calls = []
        body = block[1].strip()
        while match := DSML_INVOKE.match(body):
            arguments = {}
            parameters = match[2].strip()
            while parameter := DSML_PARAMETER.match(parameters):
                name, is_string, value = parameter.groups()
                if name in arguments:
                    raise ReviewError(translate("error.tool_duplicate_parameter"))
                try:
                    arguments[name] = value if is_string == "true" else json.loads(value)
                except ValueError:
                    raise ReviewError(translate("error.tool_bad_parameter")) from None
                parameters = parameters[parameter.end():].strip()
            if parameters:
                break
            calls.append({
                "id": f"call_{uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": match[1], "arguments": json.dumps(arguments, ensure_ascii=False)},
            })
            body = body[match.end():].strip()
        if calls and not body:
            return calls
    raise ReviewError(translate("error.tool_bad_call"))


class ReviewFiles:
    def __init__(self, checkout, *, check_time=lambda: None):
        self.root = checkout.resolve()
        self.check_time = check_time

    def path(self, name):
        path = Path(name)
        if path.is_absolute() or any(part in {".git", ".."} for part in path.parts):
            raise ValueError(translate("error.tool_path"))
        result = self.root
        for part in path.parts:
            result = result / part
            if result.is_symlink():
                raise ValueError(translate("error.tool_symlink"))
        return result

    def lines(self, path):
        if not path.is_file():
            raise ValueError(translate("error.tool_file_missing"))
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES or b"\0" in data:
            raise ValueError(translate("error.tool_file_unsupported"))
        return data.decode("utf-8").removesuffix("\n").split("\n") if data else []

    def read_file(self, path, start_line, end_line):
        if type(start_line) is not int or type(end_line) is not int:
            raise ValueError(translate("error.tool_line_numbers"))
        if not 1 <= start_line <= end_line < start_line + 120:
            raise ValueError(translate("error.tool_line_range"))
        lines = self.lines(self.path(path))
        selected = lines[start_line - 1:end_line]
        return {
            "path": path,
            "total_lines": len(lines),
            "long_lines_truncated": any(len(line) > 1000 for line in selected),
            "lines": [
                [number, line[:1000]]
                for number, line in enumerate(selected, start_line)
            ],
        }

    def search_code(self, query, directory):
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or "\n" in query:
            raise ValueError(translate("error.tool_search_query"))
        base = self.path(directory)
        if not base.is_dir():
            raise ValueError(translate("error.tool_directory_missing"))
        matches = []
        skipped = 0
        for current, dirs, names in os.walk(base):
            self.check_time()
            folder = Path(current)
            dirs[:] = sorted(name for name in dirs if name != ".git" and not (folder / name).is_symlink())
            for name in sorted(names):
                self.check_time()
                path = folder / name
                if name == ".git" or path.is_symlink():
                    continue
                try:
                    lines = self.lines(path)
                except (OSError, ValueError):
                    skipped += 1
                    continue
                for number, line in enumerate(lines, 1):
                    index = line.find(query)
                    if index >= 0:
                        matches.append([str(path.relative_to(self.root)), number, line[max(0, index - 120):index + 280]])
                        if len(matches) == 30:
                            return {"matches": matches, "limit_reached": True, "skipped_files": skipped}
        return {"matches": matches, "limit_reached": False, "skipped_files": skipped}

    def run(self, call):
        methods = {"read_file": self.read_file, "search_code": self.search_code}
        try:
            method = methods[call["name"]]
            return method(**json.loads(call["arguments"]))
        except (KeyError, TypeError, ValueError, OSError) as exc:
            return {"error": str(exc) if type(exc) is ValueError else translate("error.tool_failed")}


class Reviewer:
    def __init__(self, endpoint, model, token, *, context_tokens=DEFAULT_CONTEXT, output_tokens=DEFAULT_OUTPUT):
        # Reserve room for the response and use UTF-8 bytes as a conservative input estimate.
        self.input_byte_budget = context_tokens - output_tokens
        self.output_tokens = output_tokens
        self.endpoint = endpoint
        self.model = model
        self.token = token
        self.opener = build_opener(NoRedirect())

    def complete(self, messages, allow_tools, session_id, output_tokens, *, operation="python_review", deadline=None):
        payload = {"model": self.model, "messages": messages, "max_completion_tokens": output_tokens}
        focused = operation == "requirements_review"
        if allow_tools:
            payload.update(tools=[*TOOLS, CHECKPOINT_TOOL] if focused else TOOLS, parallel_tool_calls=focused)
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "User-Agent": "review-bot/1.0",
        }
        if urlsplit(self.endpoint).hostname == "opencode.ai":
            headers["X-OpenCode-Session"] = session_id
        request = Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers=headers,
        )
        timeout = MODEL_TIMEOUT if allow_tools else FINAL_MODEL_TIMEOUT
        if deadline is not None:
            remaining = deadline - monotonic()
            timeout = remaining if focused else min(timeout, remaining)
            if timeout <= 0:
                raise ReviewError(translate("error.model_timeout"))
        try:
            with model_request(operation, self.model, timeout, request_bytes=len(request.data)):
                with self.opener.open(request, timeout=timeout) as response:
                    choice = json.load(response)["choices"][0]
                    if focused and deadline is not None and monotonic() >= deadline:
                        raise TimeoutError
            return choice
        except HTTPError as exc:
            raise ReviewError(translate("error.model_http", code=exc.code)) from None
        except TimeoutError:
            raise ReviewError(translate("error.model_timeout")) from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ReviewError(translate("error.model_timeout")) from None
            raise ReviewError(translate("error.model_unavailable")) from None
        except OSError:
            raise ReviewError(translate("error.model_unavailable")) from None
        except (ValueError, TypeError, KeyError, IndexError):
            raise ReviewError(translate("error.model_response")) from None

    def find_duplicate(self, body, position, candidates):
        prompt = load_prompt("publication", strip=False)
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps({
                "finding": {"body": body, "position": position}, "discussions": candidates,
            }, ensure_ascii=False)},
        ]
        for _ in range(2):
            choice = self.complete(
                messages, allow_tools=False, session_id=uuid4().hex,
                output_tokens=1024, operation="publication_duplicates",
            )
            try:
                discussion_id = json.loads(choice["message"]["content"])
            except (KeyError, ValueError, TypeError):
                raise ReviewError(translate("error.duplicate_response")) from None
            if discussion_id is None or any(discussion_id == item["id"] for item in candidates):
                return discussion_id
        raise ReviewError(translate("error.duplicate_unknown_id"))

    def review(self, checkout, snapshot, project, diff):
        context = {key: snapshot.get(key) for key in (
            "iid", "title", "description", "task_key", "task_context", "diff_refs",
        )}
        context.update(project=project, diff=diff)
        return self.review_with_files(checkout, context, "python-review")

    def review_with_files(self, checkout, context, prompt, *, cancelled=lambda: False, deadline=None,
                          evidence=None, checkpoints=None):
        if prompt == "requirements-review":
            return self.review_requirements(checkout, context, cancelled, deadline, evidence, checkpoints)
        context = dict(context)
        content = json.dumps(context, ensure_ascii=False)
        if len(content.encode()) > self.input_byte_budget:
            raise ReviewError(translate("error.context_too_large"))
        instructions = load_prompt(prompt)
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": content},
        ]
        files = ReviewFiles(checkout)
        session_id = str(uuid4())
        calls_used = 0
        if evidence is None:
            evidence = []
        final_messages = None
        retried_empty = False
        try:
            while True:
                if cancelled():
                    raise ReviewError(translate("error.cancelled"))
                allow_tools = calls_used < MAX_TOOL_CALLS
                if not allow_tools and final_messages is None:
                    logger.info("Review reached the file request limit; requesting final text")
                    context["repository_evidence"] = evidence
                    final_instructions = load_prompt("python-review-final")
                    final_messages = [
                        {"role": "system", "content": f"{instructions}\n\n{final_instructions}"},
                        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
                    ]
                request_messages = messages if allow_tools else final_messages
                if len(json.dumps(request_messages, ensure_ascii=False).encode()) > self.input_byte_budget:
                    raise ReviewError(translate("error.context_too_large"))
                choice = self.complete(
                    request_messages, allow_tools, session_id, self.output_tokens,
                    deadline=deadline,
                )
                answer = choice["message"]
                reason = choice["finish_reason"]
                if reason == "length":
                    raise ReviewError(translate("error.model_output_limit"))
                calls = answer.get("tool_calls") or []
                result = answer.get("content")
                if reason in {"stop", "tool_calls"} and isinstance(result, str) and DSML in result:
                    if allow_tools and not calls:
                        calls = dsml_tool_calls(result)
                        logger.info("Recovered %s text tool calls from DeepSeek", len(calls))
                    result = None
                if not calls:
                    if reason == "stop" and isinstance(result, str) and result.strip():
                        if not allow_tools:
                            return translate("result.file_request_limit", result=result.strip())
                        return result.strip()
                    if reason == "content_filter":
                        raise ReviewError(translate("error.model_filter"))
                    if reason == "stop" and not retried_empty:
                        logger.info("Review returned empty final text after %s tool calls; retrying", calls_used)
                        retried_empty = True
                        continue
                    logger.warning("Review stopped without final text: finish_reason=%r, tool_calls_used=%s",
                                   reason, calls_used)
                    if reason == "stop":
                        raise ReviewError(translate("error.model_empty"))
                    raise ReviewError(translate("error.model_interrupted"))
                if not allow_tools:
                    raise ReviewError(translate("error.model_unfinished"))
                assistant = {"role": "assistant", "content": result, "tool_calls": calls}
                if isinstance(answer.get("reasoning_content"), str):
                    assistant["reasoning_content"] = answer["reasoning_content"]
                messages.append(assistant)
                for call in calls:
                    if calls_used < MAX_TOOL_CALLS:
                        if cancelled():
                            raise ReviewError(translate("error.cancelled"))
                        logger.info("Review reading repository evidence: tool_call=%d", calls_used + 1)
                        output = json.dumps(files.run(call["function"]), ensure_ascii=False)
                        if len(output.encode()) > 24_000:
                            output = json.dumps({"error": translate("error.tool_result_limit")}, ensure_ascii=False)
                        evidence.append({"request": call["function"], "result": json.loads(output)})
                    else:
                        output = json.dumps({"error": translate("error.tool_call_limit")}, ensure_ascii=False)
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
                    calls_used += 1
        except (KeyError, TypeError, AttributeError):
            raise ReviewError(translate("error.model_response")) from None

    def review_requirements(self, checkout, context, cancelled, deadline, evidence, checkpoints):
        instructions = load_prompt("requirements-review")
        final_instructions = load_prompt("requirements-review-final")
        session_id = uuid4().hex
        content = json.dumps(context, ensure_ascii=False)
        # Leave the last third of the stage budget available for the final response.
        started = monotonic()
        read_deadline = started + (deadline - started) * 2 / 3
        final_context = {**context, "repository_evidence": evidence, "saved_progress": checkpoints}
        final_messages = [
            {"role": "system", "content": f"{instructions}\n\n{final_instructions}"},
            {"role": "user", "content": json.dumps(final_context, ensure_ascii=False)},
        ]
        base_size = len(json.dumps(final_messages, ensure_ascii=False).encode())
        # The context is encoded twice in the wire payload (first as message text).
        evidence_budget = min(MAX_EVIDENCE_BYTES, self.input_byte_budget - base_size)
        evidence_bytes = 0
        if evidence_budget <= 0:
            raise ReviewError(translate("error.context_too_large"))

        def check_read_time():
            if cancelled():
                raise ReviewError(translate("error.cancelled"))
            if monotonic() >= read_deadline:
                raise ReviewError(translate("error.model_timeout"))

        files = ReviewFiles(checkout, check_time=check_read_time)
        messages = [{"role": "system", "content": instructions}, {"role": "user", "content": content}]
        cache = {}
        stalled_round = False
        stop = "time"
        while monotonic() < read_deadline:
            if cancelled():
                raise ReviewError(translate("error.cancelled"))
            try:
                choice = self.complete(messages, True, session_id, self.output_tokens,
                                       operation="requirements_review", deadline=read_deadline)
                answer, calls = self.requirements_response(choice)
            except ReviewError as exc:
                logger.warning("Requirements evidence request stopped: %s", exc)
                stop = "response_error"
                break
            if not calls:
                return answer["content"]

            assistant = {"role": "assistant", "content": answer.get("content"), "tool_calls": calls}
            if isinstance(answer.get("reasoning_content"), str):
                assistant["reasoning_content"] = answer["reasoning_content"]
            messages.append(assistant)
            progress = False
            new_request = False
            for call in calls:
                if cancelled():
                    raise ReviewError(translate("error.cancelled"))
                if monotonic() >= read_deadline:
                    break
                function = call["function"]
                try:
                    arguments = json.loads(function["arguments"])
                except (ValueError, TypeError):
                    arguments = None
                key = (function["name"], json.dumps(arguments, sort_keys=True, ensure_ascii=False))
                if key not in cache:
                    if function["name"] == "save_review_progress":
                        result = {"error": translate("error.model_response")}
                        if isinstance(arguments, dict) and all(
                            isinstance(arguments.get(field), list) for field in ("requirements", "regressions")
                        ):
                            result = {"saved": True}
                    else:
                        new_request = True
                        try:
                            result = files.run(function)
                        except ReviewError:
                            break
                    entry = {"request": {"name": function["name"], "arguments": arguments}, "result": result}
                    serialized = json.dumps(entry, ensure_ascii=False)
                    size = len(json.dumps(serialized, ensure_ascii=False).encode())
                    if size > 24_000 or evidence_bytes + size > evidence_budget:
                        result = {"error": translate("error.tool_result_limit")}
                    elif "error" not in result:
                        evidence_bytes += size
                        if function["name"] == "save_review_progress":
                            checkpoints.append(arguments)
                        else:
                            evidence.append(entry)
                            progress = True
                    cache[key] = result
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(cache[key], ensure_ascii=False)})

            logger.info("Requirements evidence: unique_calls=%s results=%s checkpoints=%s bytes=%s",
                        len(cache), len(evidence), len(checkpoints), evidence_bytes)
            if monotonic() >= read_deadline:
                break
            if len(json.dumps(messages, ensure_ascii=False).encode()) >= self.input_byte_budget:
                stop = "context"
                break
            if not progress and (stalled_round or not new_request):
                stop = "no_new_evidence"
                break
            stalled_round = not progress

        if cancelled():
            raise ReviewError(translate("error.cancelled"))
        logger.info("Requirements final response requested: reason=%s remaining=%.1fs", stop, deadline - monotonic())
        final_messages[1]["content"] = json.dumps(final_context, ensure_ascii=False)
        if len(json.dumps(final_messages, ensure_ascii=False).encode()) > self.input_byte_budget:
            raise ReviewError(translate("error.context_too_large"))
        choice = self.complete(final_messages, False, session_id, self.output_tokens,
                               operation="requirements_review", deadline=deadline)
        answer, _ = self.requirements_response(choice, allow_tools=False)
        return answer["content"]

    @staticmethod
    def requirements_response(choice, *, allow_tools=True):
        try:
            answer, reason = choice["message"], choice["finish_reason"]
            calls = answer.get("tool_calls") or []
            content = answer.get("content")
        except (KeyError, TypeError, AttributeError):
            raise ReviewError(translate("error.model_response")) from None
        logger.info("Requirements model response: finish_reason=%s", reason if reason in (
            "stop", "tool_calls", "length", "content_filter"
        ) else "other")
        if reason == "length":
            raise ReviewError(translate("error.requirements_output_limit"))
        if reason == "content_filter":
            raise ReviewError(translate("error.model_filter"))
        if allow_tools and not calls and isinstance(content, str) and DSML in content:
            calls = dsml_tool_calls(content)
            answer = {**answer, "content": None}
        if calls and allow_tools:
            if not isinstance(calls, list) or not all(
                isinstance(call, dict) and isinstance(call.get("id"), str)
                and isinstance(call.get("function"), dict)
                and isinstance(call["function"].get("name"), str)
                and isinstance(call["function"].get("arguments"), str) for call in calls
            ):
                raise ReviewError(translate("error.model_response"))
            return answer, calls
        if not calls and reason == "stop" and isinstance(content, str) and content.strip() and DSML not in content:
            try:
                summary = json.loads(content)
                if all(isinstance(summary[field], list) for field in ("requirements", "regressions")):
                    return answer, []
            except (KeyError, TypeError, ValueError):
                pass
            raise ReviewError(translate("error.model_response"))
        raise ReviewError(translate("error.requirements_tools_unavailable" if calls else "error.model_interrupted"))
