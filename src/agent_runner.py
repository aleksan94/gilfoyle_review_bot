"""Entry point for the isolated PR-Agent 0.50.0 CLI process."""
import asyncio
import itertools
import json
import os
import re
import sys
from copy import copy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from time import monotonic

from pr_agent.algo import pr_processing
from pr_agent.algo.ai_handlers import litellm_ai_handler
from pr_agent.algo.types import EDIT_TYPE
from pr_agent.algo.run_details import get_run_details
from pr_agent.cli import run
from pr_agent.config_loader import get_settings
from pr_agent.git_providers.gitlab_provider import GitLabProvider
from pr_agent.tools.pr_reviewer import PRReviewer


def apply_prompt_replacements(template, replacements):
    # Keep the pinned PR-Agent schema and its YAML examples consistent with the bot's parser.
    for original, replacement in replacements:
        template = template.replace(original, replacement)
    return template


def main():
    snapshot_path, metadata_path, progress_path, *args = sys.argv[1:]
    snapshot = json.loads(Path(snapshot_path).read_text())
    checkpoints = Path(snapshot_path).parent / "chunks"
    prepare_review = PRReviewer._prepare_pr_review
    review_chunk = PRReviewer._review_chunk
    concurrency = asyncio.Semaphore(3)
    render_patch = pr_processing.decouple_and_convert_to_hunks_with_lines_numbers
    chat_completion = litellm_ai_handler.LiteLLMAIHandler.chat_completion
    requests = itertools.count(1)
    settings = get_settings()
    if settings.config.get("num_retries") == 0:
        litellm_ai_handler.MODEL_RETRIES = 1
    # The runner starts with python -P to keep the bot's gitlab.py off sys.path.
    prompts = Path(__file__).resolve().parents[1] / "prompts"
    replacements_path = prompts / "agent-template-replacements.json"
    with replacements_path.open(encoding="utf-8") as stream:
        replacements = json.load(stream)
    for part in ("system", "user"):
        template = settings.pr_review_prompt[part]
        settings.set(f"PR_REVIEW_PROMPT.{part.upper()}", apply_prompt_replacements(template, replacements))

    def progress(message):
        with open(progress_path, "a", encoding="utf-8") as stream:
            stream.write(message + "\n")

    async def log_completion(handler, *args, **kwargs):
        request = next(requests)
        started = monotonic()
        progress(f"model_request={request} status=started")
        loop = asyncio.get_running_loop()

        def log_waiting():
            nonlocal heartbeat
            progress(f"model_request={request} status=waiting seconds={monotonic() - started:.1f}")
            heartbeat = loop.call_later(30, log_waiting)

        heartbeat = loop.call_later(30, log_waiting)
        try:
            result = await chat_completion(handler, *args, **kwargs)
        except Exception as exc:
            progress(f"model_request={request} status=failed seconds={monotonic() - started:.1f} "
                     f"error_type={type(exc).__name__}")
            raise
        finally:
            heartbeat.cancel()
        progress(f"model_request={request} status=completed seconds={monotonic() - started:.1f}")
        return result

    def saved_changes(provider):
        refs = snapshot["diff_refs"]
        if provider.mr.diff_refs != refs:
            raise RuntimeError("MR changed")
        return {
            "changes": [dict(diff) for diff in snapshot["diffs"]],
            "diff_refs": refs,
            "changes_count": str(len(snapshot["diffs"])),
        }

    def feature(path):
        stem = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", Path(path).stem)
        words = re.findall(r"[a-z]+", stem.lower())
        words = [word.removesuffix("s") for word in words if word not in {"app", "test", "controller"}]
        return tuple(words[:2])

    original_packer = pr_processing._get_pr_multi_diffs_from_prepared

    def pack_related_files(prepared_diff, *args, **kwargs):
        if prepared_diff.file_dict:
            ordered = sorted(prepared_diff.file_dict, key=feature)
            prepared_diff = replace(prepared_diff, file_dict={name: prepared_diff.file_dict[name] for name in ordered})
        return original_packer(prepared_diff, *args, **kwargs)

    async def bounded_review_chunk(reviewer, model, prompt):
        key = sha256((model + "\0" + prompt).encode()).hexdigest()
        path = checkpoints / key
        if path.is_file():
            progress(f"chunk={key[:12]} status=reused")
            reporter = getattr(reviewer, "_chunk_progress", None)
            if reporter is not None:
                await reporter.record_settled()
            return path.read_text(encoding="utf-8")
        async with concurrency:
            prediction = await review_chunk(reviewer, model, prompt)
        try:
            data = reviewer._load_valid_review_yaml(prediction)
            if reviewer._validate_review_schema(data):
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                temporary.replace(path)
                progress(f"chunk={key[:12]} status=checkpointed")
        except (ValueError, TypeError):
            pass
        return prediction

    def prepare_with_coverage(reviewer):
        result = prepare_review(reviewer)
        details = get_run_details()
        files = reviewer.git_provider.get_diff_files()
        prompts = (
            [reviewer._chunked_patches_diff_list[index] for index in reviewer._chunked_results]
            if reviewer.review_chunk_count > 1 else [reviewer.patches_diff or ""]
        )
        # PR-Agent keeps only the first non-empty value for custom review fields.
        chunk_reviews = [
            chunk[1]["review"] for _, chunk in sorted(getattr(reviewer, "_chunked_results", {}).items())
        ]
        rendered = {line for prompt in prompts for line in prompt.splitlines() if line.startswith("## File: ")}
        Path(metadata_path).write_text(json.dumps({
            "total_chunks": reviewer.review_chunk_count,
            "failed_chunks": reviewer.review_failed_chunk_count,
            "input_files": [
                file.filename for file in files
                if file.patch and not file.content_fetch_failed and f"## File: '{file.filename.strip()}'" in rendered
            ],
            "successful_requests": details.num_ai_calls if details else None,
            "requirement_batches": [chunk.get("requirements") for chunk in chunk_reviews],
            "regression_batches": [chunk.get("regressions") for chunk in chunk_reviews],
        }))
        return result

    def preserve_deletions(patch, _base, _head, _name, _edit_type=None):
        return patch

    def render_with_deletions(patch, file):
        # The stock formatter turns whole-file deletions into filename notices.
        if file.edit_type == EDIT_TYPE.DELETED:
            file = copy(file)
            file.edit_type = EDIT_TYPE.MODIFIED
        return render_patch(patch, file)

    GitLabProvider._get_merge_request_changes = saved_changes
    pr_processing.handle_patch_deletions = preserve_deletions
    pr_processing.decouple_and_convert_to_hunks_with_lines_numbers = render_with_deletions
    pr_processing._get_pr_multi_diffs_from_prepared = pack_related_files
    PRReviewer._prepare_pr_review = prepare_with_coverage
    PRReviewer._review_chunk = bounded_review_chunk
    litellm_ai_handler.LiteLLMAIHandler.chat_completion = log_completion
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
