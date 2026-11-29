import json
import logging
import os
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener
from uuid import uuid4

from gitlab import NoRedirect
from localization import translate
from process_logs import model_request
from prompt_loader import load_prompt


MAX_FILE_BYTES = 512_000
MAX_CONTEXT_BYTES = 160_000
MAX_TOOL_CALLS = 16
INITIAL_OUTPUT_TOKENS = 4000
RETRY_OUTPUT_TOKENS = 12000
MODEL_TIMEOUT = 90
FINAL_MODEL_TIMEOUT = 180

logger = logging.getLogger(__name__)

class ReviewError(RuntimeError):
    pass


def tool(name, description, properties):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {key: {"type": kind} for key, kind in properties.items()},
                "required": list(properties),
                "additionalProperties": False,
            },
        },
    }


TOOLS = [
    tool("read_file", load_prompt("python-tool-read-file"),
         {"path": "string", "start_line": "integer", "end_line": "integer"}),
    tool("search_code", load_prompt("python-tool-search-code"),
         {"query": "string", "directory": "string"}),
]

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
    def __init__(self, checkout):
        self.root = checkout.resolve()

    def path(self, name):
        path = Path(name)
        if path.is_absolute() or any(part in {".git", ".."} for part in path.parts):
            raise ValueError("Укажите путь внутри рабочей копии.")
        result = self.root
        for part in path.parts:
            result = result / part
            if result.is_symlink():
                raise ValueError("Символические ссылки пропускаются.")
        return result

    def lines(self, path):
        if not path.is_file():
            raise ValueError("Файл отсутствует.")
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES or b"\0" in data:
            raise ValueError("Файл слишком большой или содержит бинарные данные.")
        return data.decode("utf-8").removesuffix("\n").split("\n") if data else []

    def read_file(self, path, start_line, end_line):
        if type(start_line) is not int or type(end_line) is not int:
            raise ValueError("Укажите целые номера строк.")
        if not 1 <= start_line <= end_line < start_line + 120:
            raise ValueError("Укажите диапазон до 120 строк.")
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
            raise ValueError("Укажите строку поиска длиной до 200 символов.")
        base = self.path(directory)
        if not base.is_dir():
            raise ValueError("Каталог отсутствует.")
        matches = []
        skipped = 0
        for current, dirs, names in os.walk(base):
            folder = Path(current)
            dirs[:] = sorted(name for name in dirs if name != ".git" and not (folder / name).is_symlink())
            for name in sorted(names):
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
            return {"error": str(exc) if type(exc) is ValueError else "Не удалось выполнить запрос к рабочей копии."}


class Reviewer:
    def __init__(self, endpoint, model, token):
        self.endpoint = endpoint
        self.model = model
        self.token = token
        self.opener = build_opener(NoRedirect())

    def complete(self, messages, allow_tools, session_id, output_tokens, *, operation="python_review"):
        payload = {"model": self.model, "messages": messages, "max_completion_tokens": output_tokens}
        if allow_tools:
            payload.update(tools=TOOLS, parallel_tool_calls=False)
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
        try:
            with model_request(operation, self.model, timeout):
                with self.opener.open(request, timeout=timeout) as response:
                    choice = json.load(response)["choices"][0]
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
        content = json.dumps(context, ensure_ascii=False)
        if len(content.encode()) > MAX_CONTEXT_BYTES:
            raise ReviewError(translate("error.context_too_large"))
        instructions = load_prompt("python-review")
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": content},
        ]
        files = ReviewFiles(checkout)
        session_id = str(uuid4())
        calls_used = 0
        evidence = []
        final_messages = None
        output_tokens = INITIAL_OUTPUT_TOKENS
        try:
            while True:
                allow_tools = calls_used < MAX_TOOL_CALLS
                if not allow_tools and final_messages is None:
                    logger.info("Review reached the file request limit; requesting final text")
                    output_tokens = RETRY_OUTPUT_TOKENS
                    context["repository_evidence"] = evidence
                    final_instructions = load_prompt("python-review-final")
                    final_messages = [
                        {"role": "system", "content": f"{instructions}\n\n{final_instructions}"},
                        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
                    ]
                choice = self.complete(
                    messages if allow_tools else final_messages, allow_tools, session_id, output_tokens,
                )
                answer = choice["message"]
                reason = choice["finish_reason"]
                if reason == "length":
                    if output_tokens == INITIAL_OUTPUT_TOKENS:
                        logger.info("Review hit the model output limit after %s tool calls; retrying", calls_used)
                        output_tokens = RETRY_OUTPUT_TOKENS
                        continue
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
                    if reason == "stop" and output_tokens == INITIAL_OUTPUT_TOKENS:
                        logger.info("Review returned empty final text after %s tool calls; retrying", calls_used)
                        output_tokens = RETRY_OUTPUT_TOKENS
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
                        logger.info("Review reading repository evidence: tool_call=%d", calls_used + 1)
                        output = json.dumps(files.run(call["function"]), ensure_ascii=False)
                        if len(output.encode()) > 24_000:
                            output = json.dumps({"error": "Результат слишком большой. Сузьте запрос."}, ensure_ascii=False)
                        evidence.append({"request": call["function"], "result": json.loads(output)})
                    else:
                        output = '{"error":"Лимит запросов исчерпан."}'
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
                    calls_used += 1
        except (KeyError, TypeError, AttributeError):
            raise ReviewError(translate("error.model_response")) from None
