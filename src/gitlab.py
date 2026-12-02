import json
import re
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from localization import translate


TASK_KEY = r"\b[A-Z0-9]+-[0-9]+\b"


def tracker_link_keys(text, tracker_host, pattern=TASK_KEY):
    keys = []
    for link in re.findall(r"https://[^\s<>()\[\]\"']+", text):
        try:
            url = urlsplit(link.rstrip(".,;"))
        except ValueError:
            continue
        key = url.path.strip("/")
        if url.netloc.lower() == tracker_host and re.fullmatch(pattern, key):
            keys.append(key)
    return list(dict.fromkeys(keys))


def find_task_keys(title, description, branch, tracker_host, pattern=TASK_KEY):
    keys = tracker_link_keys(description, tracker_host, pattern)
    return keys or list(dict.fromkeys(match.group() for text in (title, branch)
                                      for match in re.finditer(pattern, text)))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitLab:
    def __init__(self, host, token, api_url=None, write_token=None):
        self.web_url = f"https://{host}"
        self.base_url = (api_url or self.web_url + "/api/v4").rstrip("/")
        self.token = token
        self.write_token = write_token
        self.opener = build_opener(NoRedirect())

    def link(self, project, iid):
        return f"{self.web_url}/{quote(project, safe='/')}/-/merge_requests/{iid}"

    def path(self, project, iid):
        return f"/projects/{quote(project, safe='')}/merge_requests/{iid}"

    def request(self, path, payload=None, *, write=False):
        headers = {"PRIVATE-TOKEN": self.token}
        if payload is not None or write:
            if not self.write_token:
                raise RuntimeError(translate("error.gitlab_write_token"))
            headers = {"PRIVATE-TOKEN": self.write_token, "Content-Type": "application/json"}
        request = Request(self.base_url + path, headers=headers,
                          data=json.dumps(payload).encode() if payload is not None else None)
        with self.opener.open(request, timeout=30) as response:
            return json.load(response), response.headers

    def get(self, path):
        return self.request(path)[0]

    def pages(self, path):
        page = "1"
        seen = set()
        while page:
            if not page.isdecimal() or page in seen:
                raise ValueError(translate("error.gitlab_pagination"))
            seen.add(page)
            separator = "&" if "?" in path else "?"
            values, headers = self.request(path + separator + urlencode({"per_page": 100, "page": page}))
            if not isinstance(values, list):
                raise ValueError(translate("error.gitlab_response"))
            yield from values
            next_page = headers.get("X-Next-Page")
            if next_page is not None:
                page = next_page.strip()
            else:
                # Some GitLab instances omit pagination headers.
                page = str(int(page) + 1) if len(values) == 100 else ""

    def is_current(self, project, snapshot, *, task_source=None):
        path = self.path(project, snapshot["iid"])
        versions = self.get(path + "/versions?per_page=1")
        mr = self.get(path)
        return bool(versions and versions[0]["id"] == snapshot["version_id"]
                    and mr.get("diff_refs") == snapshot["diff_refs"]
                    and mr.get("sha") == snapshot["diff_refs"]["head_sha"]
                    and (task_source is None or task_source(mr) == task_source(snapshot)))

    def snapshot(self, project, iid):
        path = self.path(project, iid)
        mr = self.get(path)
        versions = self.get(path + "/versions?per_page=1")
        if not versions:
            raise RuntimeError(translate("error.gitlab_diff_pending"))
        version_id = int(versions[0]["id"])
        version = self.get(f"{path}/versions/{version_id}")
        refs = {f"{name}_sha": version[f"{name}_commit_sha"] for name in ("base", "start", "head")}
        diffs = list(self.pages(path + "/diffs"))
        snapshot = {
            "project_id": mr["project_id"], "iid": mr["iid"], "title": mr["title"],
            "description": mr.get("description") or "", "source_branch": mr["source_branch"],
            "version_id": version_id, "diff_refs": refs, "diffs": diffs,
            "discussion_ids": [discussion["id"] for discussion in self.discussions(project, iid)],
        }
        if mr.get("diff_refs") != refs or not self.is_current(project, snapshot):
            raise RuntimeError(translate("error.gitlab_snapshot_changed"))
        size = str(version.get("real_size", ""))
        snapshot["incomplete"] = (
            version.get("state") != "collected" or not size.isdecimal()
            or int(size) != len(diffs) or any(file.get("collapsed") or file.get("too_large") for file in diffs)
        )
        return snapshot

    def discussions(self, project, iid):
        return self.pages(self.path(project, iid) + "/discussions")

    def writer_id(self):
        return self.request("/user", write=True)[0]["id"]

    def discuss(self, project, iid, body, position):
        discussion, _ = self.request(self.path(project, iid) + "/discussions",
                                     {"body": body, "position": position})
        return discussion["id"]
