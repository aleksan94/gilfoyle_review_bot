import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from localization import translate
from process_logs import model_request
from prompt_loader import load_prompt

logger = logging.getLogger(__name__)

ACTIONS = {"reply", "review", "review_status", "rerun_review", "status", "cancel_waiting", "stop_current", "clear_queue"}
LIMITS = {
    "history_messages": (12, 0, 100),
    "history_seconds": (1800, 1, 86400),
    "context_chars": (12000, 4096, 100000),
    "requests_per_minute": (10, 1, 120),
    "user_jobs": (2, 1, 100),
    "total_jobs": (10, 1, 1000),
    "confirmation_seconds": (120, 1, 3600),
    "timeout": (20, 1, 120),
    "retries": (0, 0, 3),
    "style_timeout": (4, 1, 20),
}


def setting(values, name, default, low, high):
    value = values.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(translate("error.setting_range", name=name, low=low, high=high))
    return value


class Dialogue:
    def __init__(self, values):
        self.limits = {name: setting(values, name, *bounds) for name, bounds in LIMITS.items()}
        self.admins = set(values.get("admin_ids", []))
        self.url = values["url"]
        endpoint = urlsplit(self.url)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
                or endpoint.query or endpoint.fragment or not endpoint.path.endswith("/chat/completions")):
            raise ValueError(translate("error.dialog_endpoint"))
        self.model = values["model"]
        self.opencode = endpoint.hostname == "opencode.ai"
        self.token = Path(values["token_file"]).read_text().strip()
        if not self.model or not self.token:
            raise ValueError(translate("error.dialog_credentials"))
        self.prompt = load_prompt("dialog", values.get("prompt_file"))

    def request(self, instructions, context, timeout, *, operation="dialogue"):
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "User-Agent": "review-bot/1.0"}
        if self.opencode:
            headers["X-OpenCode-Session"] = str(uuid4())
        request = Request(self.url, headers=headers, data=json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.prompt + "\n\n" + instructions},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
        }).encode())
        with model_request(operation, self.model, timeout):
            with urlopen(request, timeout=timeout) as response:
                content = json.load(response)["choices"][0]["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("Empty model response")
        return content.strip()

    def style(self, facts, context=None):
        data = {"facts": facts}
        if context:
            data.update({key: context[key] for key in ("message", "review") if key in context})
        return self.request(
            load_prompt("dialog-style"),
            data, self.limits["style_timeout"], operation="telegram_style",
        )

    def decide(self, context):
        instructions = load_prompt("dialog-decision") + "\n\n" + load_prompt("dialog-capabilities")
        for attempt in range(self.limits["retries"] + 1):
            try:
                content = self.request(instructions, context, self.limits["timeout"])
                if content.startswith("```json") and content.endswith("```"):
                    content = content[7:-3].strip()
                result = json.loads(content)
                if (not isinstance(result, dict) or result.get("action") not in ACTIONS
                        or any(not isinstance(result.get(key), str) for key in ("target", "text"))):
                    raise ValueError("Invalid dialogue result")
                return result
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                if attempt == self.limits["retries"]:
                    raise
                logger.warning("Dialogue retry scheduled: attempt=%d", attempt + 2)
                time.sleep(1)


def dialogue_admin_ids(config):
    values = (config or {}).get("dialog", {})
    if "admin_ids" in values:
        return set(values["admin_ids"])
    return {int(value) for value in os.getenv("DIALOG_ADMIN_IDS", "").split(",") if value.strip()}


def configure_dialogue(config):
    values = config.get("dialog") if config else None
    if values is None and os.getenv("DIALOG_MODEL"):
        values = {"model": os.environ["DIALOG_MODEL"], "url": os.environ["DIALOG_API_URL"],
                  "token_file": os.getenv("DIALOG_TOKEN_FILE", "/run/secrets/dialog-token"),
                  "prompt_file": os.getenv("DIALOG_PROMPT_FILE")}
        values.update({name: int(os.environ["DIALOG_" + name.upper()])
                       for name in LIMITS if "DIALOG_" + name.upper() in os.environ})
    return Dialogue({**values, "admin_ids": dialogue_admin_ids(config)}) if values is not None else None
