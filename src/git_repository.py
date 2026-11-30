import base64
import hashlib
import logging
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from time import monotonic
from urllib.parse import quote

from localization import translate

logger = logging.getLogger(__name__)


class GitError(RuntimeError):
    pass


class GitRepositoryCache:
    def __init__(self, root, host, token):
        self.root = root.resolve()
        self.host = host
        credentials = base64.b64encode(f"oauth2:{token}".encode()).decode()
        self.authorization = f"Authorization: Basic {credentials}"

    def git(self, *args, authenticate=False, strip=True):
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        command = ["git", "-c", "core.hooksPath=/dev/null"]
        if authenticate:
            env["REVIEW_BOT_GIT_AUTH"] = self.authorization
            command += [
                "--config-env=http.extraHeader=REVIEW_BOT_GIT_AUTH",
                "-c", "http.followRedirects=false",
            ]
        arguments = args[2:] if args[0] == "-c" else args
        operation = arguments[2] if arguments[0] == "-C" else arguments[0]
        started = monotonic()
        logger.info("Git operation started: command=%s", operation)
        try:
            result = subprocess.run(
                [*command, *args], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                check=True, timeout=180, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            logger.warning("Git operation timed out: command=%s seconds=%.1f", operation, monotonic() - started)
            raise GitError(translate("error.git_timeout")) from None
        except (OSError, subprocess.CalledProcessError) as exc:
            logger.log(logging.INFO if operation == "cat-file" else logging.WARNING,
                       "Git operation failed: command=%s seconds=%.1f error_type=%s exit=%s",
                       operation, monotonic() - started, type(exc).__name__, getattr(exc, "returncode", "-"))
            raise GitError(translate("error.git_command")) from None
        logger.info("Git operation completed: command=%s seconds=%.1f", operation, monotonic() - started)
        return result.stdout.strip() if strip else result.stdout

    def cleanup(self, directory):
        repository = directory / "repository.git"
        checkout = directory / "checkout"
        if checkout.exists() or (repository / "worktrees").is_dir():
            try:
                self.git("-C", repository, "worktree", "remove", "--force", "--force", checkout)
            except GitError:
                if checkout.exists():
                    shutil.rmtree(checkout)
        if (repository / "worktrees").is_dir():
            self.git("-C", repository, "worktree", "prune", "--expire=now")

    def cleanup_stale(self):
        for directory in self.root.glob("*"):
            if re.fullmatch(r"[0-9a-f]{64}", directory.name) and (directory / "repository.git").is_dir():
                self.cleanup(directory)

    def fetch(self, repository, remote, ref):
        self.git("-C", repository, "fetch", "--no-tags", "--no-recurse-submodules",
                 "--", remote, ref, authenticate=True)

    def diff(self, checkout, base, head):
        return self.git(
            "-C", checkout, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
            "--no-relative", "--full-index", base, head, "--", strip=False,
        )

    def recover_snapshot(self, checkout, snapshot):
        refs = snapshot["diff_refs"]
        base, head = refs["base_sha"], refs["head_sha"]
        files = {(file["old_path"], file["new_path"]): dict(file) for file in snapshot["diffs"]}
        inventory = iter(self.git(
            "-C", checkout, "diff", "--name-status", "-z", "--find-renames", base, head, "--",
            strip=False,
        ).removesuffix("\0").split("\0"))
        recovered = 0
        expected = set()
        for status in inventory:
            if not status:
                break
            old = next(inventory)
            new = next(inventory) if status.startswith("R") else old
            key = old, new
            expected.add(key)
            if key not in files:
                # Preserve the GitLab path pairing when the two rename detectors differ.
                if any(new == given_new or old == given_old for given_old, given_new in files):
                    continue
                files[key] = dict(old_path=old, new_path=new, new_file=status == "A",
                                  deleted_file=status == "D", renamed_file=old != new)
            file = files[key]
            if file.get("diff") and not (file.get("collapsed") or file.get("too_large")):
                continue
            patch = self.git(
                "-C", checkout, "diff", "--no-ext-diff", "--no-textconv",
                "--no-color", "--find-renames", base, head, "--",
                *(f":(literal){path}" for path in dict.fromkeys((old, new))),
                strip=False,
            )
            header, separator, hunks = patch.partition("\n@@ ")
            if separator and header.count("\ndiff --git ") == 0 and "\ndiff --git " not in hunks:
                file.update(diff="@@ " + hunks, collapsed=False, too_large=False)
                recovered += 1
        for file in files.values():
            file.setdefault("diff", "")
        snapshot["diffs"] = list(files.values())
        snapshot["incomplete"] = expected != set(files) or any(
            not file["diff"] or file.get("collapsed") or file.get("too_large") for file in files.values()
        )
        snapshot["git_recovered_files"] = recovered

    def has_commit(self, repository, sha):
        try:
            return self.git("-C", repository, "cat-file", "-t", sha) == "commit"
        except GitError:
            return False

    @contextmanager
    def checkout(self, project, iid, diff_refs, *, symlinks=True):
        head = diff_refs["head_sha"]
        base = diff_refs["base_sha"]
        if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (head, base)):
            raise GitError(translate("error.git_bad_sha"))
        directory = self.root / hashlib.sha256(f"{self.host}/{project}".encode()).hexdigest()
        repository = directory / "repository.git"
        checkout = directory / "checkout"
        directory.mkdir(parents=True, exist_ok=True)
        if not (repository / "HEAD").is_file():
            self.git("init", "--bare", repository)
        self.cleanup(directory)

        remote = f"https://{self.host}/{quote(project, safe='/')}.git"
        if not self.has_commit(repository, head):
            try:
                self.fetch(repository, remote, f"refs/merge-requests/{iid}/head")
            except GitError:
                pass
            if not self.has_commit(repository, head):
                try:
                    self.fetch(repository, remote, head)
                except GitError:
                    raise GitError(translate("error.git_head_missing")) from None
        if not self.has_commit(repository, base):
            try:
                self.fetch(repository, remote, base)
            except GitError:
                raise GitError(translate("error.git_base_missing")) from None

        try:
            options = () if symlinks else ("-c", "core.symlinks=false")
            self.git(*options, "-C", repository, "worktree", "add", "--detach", checkout, head)
            if self.git("-C", checkout, "rev-parse", "HEAD") != head:
                raise GitError(translate("error.git_checkout_mismatch"))
            yield checkout
        finally:
            self.cleanup(directory)
