import json
import re
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


TASK_KEY = r"[A-Z0-9]+-[0-9]+"


def find_task_key(title, description, tracker_host):
    title_match = re.match(rf"({TASK_KEY}):", title.lstrip())
    if title_match:
        return title_match[1]

    link = description.strip()
    if not tracker_host or not link or any(char.isspace() for char in link):
        return None
    try:
        url = urlsplit(link)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() != tracker_host:
        return None
    path_match = re.fullmatch(rf"/({TASK_KEY})/?", url.path)
    return path_match[1] if path_match else None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitLab:
    def __init__(self, host, token, tracker_host=""):
        self.base_url = f"https://{host}/api/v4"
        self.token = token
        self.tracker_host = tracker_host
        self.opener = build_opener(NoRedirect())

    def get(self, path):
        request = Request(
            self.base_url + path, headers={"PRIVATE-TOKEN": self.token},
        )
        with self.opener.open(request, timeout=30) as response:
            return json.load(response)

    def snapshot(self, project, iid):
        path = f"/projects/{quote(project, safe='')}/merge_requests/{iid}"
        mr = self.get(path)
        versions = self.get(path + "/versions?per_page=1")
        if not versions:
            raise RuntimeError("Версия diff ещё не готова.")

        version_id = int(versions[0]["id"])
        version = self.get(f"{path}/versions/{version_id}")
        refs = {
            f"{name}_sha": version[f"{name}_commit_sha"]
            for name in ("base", "start", "head")
        }
        if mr.get("diff_refs") != refs or mr.get("sha") != refs["head_sha"]:
            raise RuntimeError("Версия MR изменилась или diff ещё не готов.")
        diffs = version["diffs"]
        size = str(version.get("real_size", ""))
        incomplete = (
            version.get("state") != "collected"
            or not size.isdecimal()
            or int(size) > len(diffs)
            or any(diff.get("collapsed") or diff.get("too_large") for diff in diffs)
        )
        description = mr.get("description") or ""
        return {
            "project_id": mr["project_id"],
            "iid": mr["iid"],
            "title": mr["title"],
            "description": description,
            "task_key": find_task_key(mr["title"], description, self.tracker_host),
            "source_branch": mr["source_branch"],
            "version_id": version_id,
            "diff_refs": refs,
            "diffs": diffs,
            "incomplete": incomplete,
        }
