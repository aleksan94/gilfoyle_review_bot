import json
import re
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode
from urllib.request import Request, build_opener

from localization import translate
from gitlab import NoRedirect


class TrackerIssueNotFound(Exception):
    pass


class Tracker:
    def __init__(self, token, org_id, cloud_org=False, *, include_images=True):
        org_header = "X-Cloud-Org-ID" if cloud_org else "X-Org-ID"
        self.headers = {"Authorization": f"OAuth {token}", org_header: org_id}
        self.include_images = include_images
        self.opener = build_opener(NoRedirect())

    def get(self, path):
        request = Request("https://api.tracker.yandex.net/v3" + path, headers=self.headers)
        with self.opener.open(request, timeout=30) as response:
            return json.load(response), response.headers.get_all("Link", [])

    def pages(self, path, **params):
        params["perPage"] = 50
        cursors = set()
        while True:
            page, links = self.get(f"{path}?{urlencode(params)}")
            if not isinstance(page, list):
                raise ValueError("Invalid Tracker page")
            yield from page
            if not any(re.search(r';\s*rel\s*=\s*(?:"next"|next)(?=\s*[,;]|\s*$)', link)
                       for link in links):
                return
            cursor = str(page[-1]["id"]) if page else ""
            if not cursor or cursor in cursors:
                raise ValueError("Invalid Tracker pagination")
            cursors.add(cursor)
            params["id"] = cursor

    def context(self, key, *, describe_image=None):
        path = f"/issues/{quote(key, safe='')}"
        try:
            issue, _ = self.get(path)
        except HTTPError as exc:
            if exc.code == 404:
                raise TrackerIssueNotFound(key) from exc
            raise
        description = issue.get("description") or ""
        if not isinstance(description, str) or not isinstance(issue["summary"], str):
            raise ValueError("Invalid Tracker issue")

        comments = list(self.pages(path + "/comments", expand="attachments"))
        if any(not isinstance(comment["text"], str) for comment in comments):
            raise ValueError("Invalid Tracker comments")
        attachments, _ = self.get(path + "/attachments")
        if not isinstance(attachments, list):
            raise ValueError("Invalid Tracker attachments")
        comment_by_attachment = {
            str(attachment["id"]): comment
            for comment in comments for attachment in comment.get("attachments") or []
        }
        images, unavailable = [], []
        image_deadline = monotonic() + 180
        for attachment in attachments:
            mime = attachment.get("mimetype")
            is_image = (mime or "").startswith("image/")
            if is_image and not self.include_images:
                continue
            attachment_id = str(attachment["id"])
            name = attachment["name"]
            comment = comment_by_attachment.get(attachment_id)
            item = {"id": attachment_id, "name": name, "type": mime, "source": "task"}
            source_text = ""
            if comment is not None:
                item.update(source="comment", comment_id=str(comment["id"]))
                source_text = comment["text"]
            elif attachment.get("content") and unquote(attachment["content"]) in unquote(description):
                item["source"] = "description"
                source_text = description
            elif re.search(r"!\[" + re.escape(name) + r"\]\(|!\[[^\]]*\]\([^)]*"
                           + re.escape(name) + r"(?:[\s)\"?])", unquote(description)):
                item["source"] = "description"
                source_text = description

            if mime not in {"image/jpeg", "image/png"} or describe_image is None:
                reason = translate("attachment.unsupported") if mime not in {"image/jpeg", "image/png"} else translate("attachment.no_model")
            else:
                reason = self.read_image(path, item, source_text, describe_image, image_deadline)
                if reason is None:
                    images.append(item)
                    continue
            unavailable.append({**item, "reason": reason})
        return {
            "key": key,
            "summary": issue["summary"],
            "description": description,
            "comments": comments,
            "images": images,
            "attachments_unavailable": unavailable,
        }

    def read_image(self, path, item, source_text, describe_image, deadline):
        budget_exhausted = translate("attachment.timeout")
        remaining = deadline - monotonic()
        if remaining <= 0:
            return budget_exhausted
        try:
            data = self.download_image(path, item["id"], item["name"], timeout=min(15, remaining))
        except (OSError, ValueError):
            return budget_exhausted if monotonic() >= deadline else translate("attachment.download_failed")

        remaining = deadline - monotonic()
        if remaining <= 0:
            return budget_exhausted
        try:
            item["text"] = describe_image(data, item["type"], source_text, timeout=min(45, remaining))
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return budget_exhausted if monotonic() >= deadline else translate("attachment.model_failed")
        return None

    def download_image(self, issue_path, attachment_id, name, *, timeout=15):
        path = f"{issue_path}/attachments/{quote(attachment_id, safe='')}/{quote(name, safe='')}"
        request = Request("https://api.tracker.yandex.net/v3" + path, headers=self.headers)
        limit = 5 * 1024 * 1024
        with self.opener.open(request, timeout=timeout) as response:
            data = response.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError("Invalid Tracker image size")
        return data
