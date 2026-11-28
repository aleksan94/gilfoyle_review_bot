"""Entry point for the isolated PR-Agent 0.50.0 CLI process."""
import itertools
import json
import sys
from copy import copy
from pathlib import Path
from time import monotonic

from pr_agent.algo import pr_processing
from pr_agent.algo.ai_handlers.litellm_ai_handler import LiteLLMAIHandler
from pr_agent.algo.types import EDIT_TYPE
from pr_agent.algo.run_details import get_run_details
from pr_agent.cli import run
from pr_agent.config_loader import get_settings
from pr_agent.git_providers.gitlab_provider import GitLabProvider
from pr_agent.tools.pr_reviewer import PRReviewer


def review_prompt_with_severity(template):
    # Keep the pinned PR-Agent schema and its YAML examples consistent with the bot's parser.
    return template.replace(
        'One or two word title for the issue. For example: \'Possible Bug\', etc.',
        'Issue title starting with exactly one severity prefix: [minor], [major], or [critical]. '
        'For a finding on a removed line, put [old] immediately after the severity prefix.',
    ).replace(
        'issue_header: |\n        Possible Bug',
        'issue_header: |\n        [major] Ошибка обработки запроса',
    ).replace(
        'issue_header: |\n        ...',
        'issue_header: |\n        [minor] Ошибка отображения',
    )


def main():
    snapshot_path, metadata_path, progress_path, *args = sys.argv[1:]
    snapshot = json.loads(Path(snapshot_path).read_text())
    prepare_review = PRReviewer._prepare_pr_review
    render_patch = pr_processing.decouple_and_convert_to_hunks_with_lines_numbers
    chat_completion = LiteLLMAIHandler.chat_completion
    requests = itertools.count(1)
    settings = get_settings()
    for part in ("system", "user"):
        template = settings.pr_review_prompt[part]
        settings.set(f"PR_REVIEW_PROMPT.{part.upper()}", review_prompt_with_severity(template))

    def progress(message):
        with open(progress_path, "a", encoding="utf-8") as stream:
            stream.write(message + "\n")

    async def log_completion(handler, *args, **kwargs):
        request = next(requests)
        started = monotonic()
        progress(f"model_request={request} status=started")
        try:
            result = await chat_completion(handler, *args, **kwargs)
        except Exception as exc:
            progress(f"model_request={request} status=failed seconds={monotonic() - started:.1f} "
                     f"error_type={type(exc).__name__}")
            raise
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

    def prepare_with_coverage(reviewer):
        result = prepare_review(reviewer)
        details = get_run_details()
        files = reviewer.git_provider.get_diff_files()
        prompts = (
            [reviewer._chunked_patches_diff_list[index] for index in reviewer._chunked_results]
            if reviewer.review_chunk_count > 1 else [reviewer.patches_diff or ""]
        )
        # PR-Agent keeps only the first non-empty value for custom review fields.
        requirement_batches = [
            chunk[1]["review"].get("requirements")
            for _, chunk in sorted(getattr(reviewer, "_chunked_results", {}).items())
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
            "requirement_batches": requirement_batches,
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
    PRReviewer._prepare_pr_review = prepare_with_coverage
    LiteLLMAIHandler.chat_completion = log_completion
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
