import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_review import ReviewExportError, validate_review
from bot import (
    StaleReview, enqueue, handle_callback, open_queue, permits, publish,
    review_summary, save, task_status, work_once,
)
from gitlab import find_task_keys


def snapshot():
    return {
        "iid": 7, "version_id": 12, "incomplete": False,
        "diff_refs": {"base_sha": "a" * 40, "start_sha": "b" * 40, "head_sha": "c" * 40},
        "diffs": [{
            "old_path": "old.py", "new_path": "new.py",
            "diff": "@@ -3,2 +3,2 @@\n keep\n-old\n+new\n",
            "renamed_file": True,
        }],
        "publication_key": "f" * 32,
    }


def agent_response():
    return {
        "review": {
            "merge_recommendation": "needs_review",
            "key_issues_to_review": [
                {"relevant_file": "new.py\n", "issue_header": "[minor] Добавление",
                 "issue_content": 'Описание\nSUGGESTION: "  fix"', "start_line": 4, "end_line": 4},
                {"relevant_file": "old.py", "issue_header": "[major] [old] Удаление",
                 "issue_content": "Описание", "start_line": 4, "end_line": 4},
            ],
        },
        "coverage": {"files_not_reviewed": [], "files_partially_reviewed": []},
    }


def checked(data=None, raw=None, failed=0):
    return validate_review(raw or agent_response(), {
        "input_files": ["new.py"], "total_chunks": 2, "failed_chunks": failed,
    }, data or snapshot())


class FakeGitLab:
    write_token = "write"

    def __init__(self):
        self.notes = []
        self.posts = 0
        self.current = True
        self.fail_second = True

    def is_current(self, project, snapshot):
        return self.current

    def writer_id(self):
        return 1

    def discussions(self, project, iid):
        return iter(self.notes)

    def link(self, project, iid):
        return f"https://gitlab.example.com/{project}/-/merge_requests/{iid}"

    def discuss(self, project, iid, body, position):
        self.posts += 1
        if self.posts == 2 and self.fail_second:
            raise TimeoutError
        discussion_id = f"discussion-{self.posts}"
        self.notes.append({"id": discussion_id, "notes": [{"body": body, "author": {"id": 1}}]})
        if self.posts == 1:
            raise TimeoutError
        return discussion_id


class FlowTests(unittest.TestCase):
    def test_both_sides_rename_and_suggestion(self):
        review = checked()
        new, old = review["findings"]
        self.assertEqual(new["suggestion"], "  fix")
        self.assertEqual(new["position"]["new_line"], 4)
        self.assertEqual(old["position"]["old_line"], 4)
        self.assertEqual(old["position"]["old_path"], "old.py")
        self.assertEqual(old["position"]["new_path"], "new.py")
        self.assertFalse(review["coverage"]["partial"])

    def test_invalid_coordinates_and_failed_chunks_make_review_partial(self):
        raw = agent_response()
        raw["review"]["key_issues_to_review"][0]["start_line"] = 3
        result = checked(raw=raw, failed=1)
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["coverage"]["rejected_findings"], 1)
        self.assertTrue(result["coverage"]["partial"])
        raw["review"]["merge_recommendation"] = "approve"
        with self.assertRaises(ReviewExportError):
            checked(raw=raw)

    def test_publication_recovers_after_ambiguous_and_partial_writes(self):
        saved = snapshot()
        saved["review"] = checked(saved)
        gitlab = FakeGitLab()
        project = SimpleNamespace(gitlab=gitlab, path="group/project")
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.sqlite"
            with closing(open_queue(db_path)) as db:
                with self.assertRaises(TimeoutError):
                    publish(db, 21, project, saved)
                self.assertEqual(db.execute("SELECT discussion_id FROM publications").fetchall(),
                                 [("discussion-1",)])
                self.assertIn("```suggestion:-0+0\n  fix", gitlab.notes[0]["notes"][0]["body"])
            with closing(open_queue(db_path)) as db:
                gitlab.current = False
                with self.assertRaises(StaleReview):
                    publish(db, 21, project, saved)
                self.assertEqual(gitlab.posts, 2)
                gitlab.current = True
                publish(db, 21, project, saved)
                publish(db, 21, project, saved)
                self.assertEqual(gitlab.posts, 3)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM publications").fetchone(), (2,))

    @patch("bot.telegram", return_value=True)
    @patch("bot.notify", return_value=True)
    def test_callback_authorization_deduplication_and_worker_resume(self, notify, telegram):
        gitlab = FakeGitLab()
        gitlab.fail_second = False
        project = SimpleNamespace(gitlab=gitlab, path="group/project", publication="manual", chats={-10})
        projects = {"gitlab.example.com/group/project": project}
        saved = snapshot()
        saved["review"] = checked(saved)
        query = {"id": "example", "data": "publish:21", "message": {"chat": {"id": -10}},
                 "from": {"id": 17}}
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.sqlite"
            with closing(open_queue(db_path)) as db:
                self.assertTrue(enqueue(db, 21, -10, 17, next(iter(projects)), "7"))
                self.assertFalse(enqueue(db, 21, -10, 17, next(iter(projects)), "7"))
                save(db, 21, "awaiting_publish", saved)
                handle_callback(db, "token", query, projects, {18}, {-10})
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("awaiting_publish",))
                handle_callback(db, "token", query, projects, {17}, {-10})
                handle_callback(db, "token", query, projects, {17}, {-10})
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("publish_pending",))
            with closing(open_queue(db_path)) as db:
                self.assertTrue(work_once(db, projects, "token", {17}, {-10}))
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("published",))
                self.assertEqual(gitlab.posts, 2)
                self.assertEqual(db.execute("SELECT notice FROM review_jobs").fetchone(), (0,))

    def test_tracker_priority_and_project_permissions(self):
        self.assertEqual(find_task_keys("CRM-3", "[задача](https://tracker.example/CRM-1)",
                                        "feature/CRM-2", "tracker.example"), ["CRM-1"])
        self.assertEqual(find_task_keys("CRM-3", "", "feature/CRM-2", "tracker.example"), ["CRM-3", "CRM-2"])
        project = SimpleNamespace(tracker=object(), tracker_host="tracker.example",
                                  task_pattern="TEAM-[0-9]+", chats={-10})
        data = {"title": "TEAM-2", "description": "", "source_branch": "TEAM-3"}
        self.assertEqual(task_status(project, data), "task_choice")
        self.assertEqual(data["task_choices"], ["TEAM-2", "TEAM-3"])
        project.tracker = None
        self.assertEqual(task_status(project, data), "git_pending")
        self.assertTrue(permits(project, 17, -10, {17}, {-10, -11}))
        self.assertFalse(permits(project, 17, -11, {17}, {-10, -11}))
        self.assertFalse(permits(None, 17, -10, {17}, {-10}))

    def test_summary_distinguishes_analysis_coverage_and_publication(self):
        saved = snapshot()
        saved["review"] = checked(saved)
        self.assertIn("1 из 2", review_summary(saved, "publish_failed", 1))
        self.assertIn("Нужны исправления", review_summary(saved, "published", 2))
        saved["review"] = checked(saved, failed=1)
        self.assertIn("Ревью частичное", review_summary(saved, "published", 2))
        raw = agent_response()
        raw["review"] = {"merge_recommendation": "no_concerns_found", "key_issues_to_review": []}
        saved["review"] = checked(saved, raw=raw)
        self.assertIn("Анализ завершён", review_summary(saved, "analysis_only", 0))
        self.assertIn("Ревью завершено", review_summary(saved, "published", 0))


if __name__ == "__main__":
    unittest.main()
