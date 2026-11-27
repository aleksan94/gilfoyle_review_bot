import json
import re
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from gitlab import NoRedirect


class Tracker:
    def __init__(self, token, org_id, cloud_org=False):
        org_header = "X-Cloud-Org-ID" if cloud_org else "X-Org-ID"
        self.headers = {"Authorization": f"OAuth {token}", org_header: org_id}
        self.opener = build_opener(NoRedirect())

    def get(self, path):
        request = Request("https://api.tracker.yandex.net/v3" + path, headers=self.headers)
        with self.opener.open(request, timeout=30) as response:
            return json.load(response), response.headers.get_all("Link", [])

    def context(self, key):
        path = f"/issues/{quote(key, safe='')}"
        issue, _ = self.get(path)
        description = issue.get("description") or ""
        if not isinstance(description, str) or not isinstance(issue["summary"], str):
            raise ValueError("Invalid Tracker issue")

        comments = []
        cursors = set()
        params = {"perPage": 50}
        while True:
            page, links = self.get(f"{path}/comments?{urlencode(params)}")
            if not isinstance(page, list) or any(
                not isinstance(comment["text"], str) for comment in page
            ):
                raise ValueError("Invalid Tracker comments")
            comments.extend(page)
            if not any(re.search(r';\s*rel\s*=\s*(?:"next"|next)(?=\s*[,;]|\s*$)', link)
                       for link in links):
                break
            cursor = str(page[-1]["id"]) if page else ""
            if not cursor or cursor in cursors:
                raise ValueError("Invalid Tracker pagination")
            cursors.add(cursor)
            params["id"] = cursor

        return {
            "key": key,
            "summary": issue["summary"],
            "description": description,
            "comments": comments,
        }
