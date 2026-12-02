import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from agent_review import AgentReviewer, ReviewExportError, reconcile_findings, screening_reason, validate_review
from bot import (
    VOICE, StaleReview, context_prompt, enqueue, handle_callback, handle_message, load_context, make_reviewer, open_queue, permits, publish,
    review_buttons, review_markdown, review_provenance, review_summary, run_job, save, task_status, work_once,
)
from gitlab import GitLab, find_task_keys
from review import ReviewError, ReviewFiles, Reviewer
from tracker import Tracker, TrackerIssueNotFound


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


class ReviewTokenSettingsTest(unittest.TestCase):
    def test_agent_engines_share_model_independent_defaults_and_route_overrides(self):
        for engine in ("pr-agent", "opencode"):
            with self.subTest(engine=engine):
                endpoint = "https://example.test/v1/chat/completions"
                default = make_reviewer(endpoint, "custom-model", "test", engine, {"deep_model": "deep"})
                for model in ("custom-model", "deep"):
                    self.assertEqual(default.model_limits(model), {"context": 96_000, "output": 65_536})
                configured = make_reviewer(endpoint, "custom-model", "test", engine, {
                    "context": "200000", "output": "40000", "deep_model": "deep", "deep_output": 60_000,
                })
                self.assertEqual(configured.model_limits("custom-model"), {"context": 200_000, "output": 40_000})
                self.assertEqual(configured.model_limits("deep"), {"context": 200_000, "output": 60_000})

    def test_python_review_uses_the_configured_output_budget_on_its_first_request(self):
        reviewer = make_reviewer("https://example.test/v1/chat/completions", "custom-model", "test", "python", {
            "context": "200000", "output": "40000",
        })
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(reviewer, "complete", return_value={
                "finish_reason": "stop", "message": {"content": "Готово"},
            }) as complete:
                self.assertEqual(reviewer.review_with_files(Path(tmp), {}, "python-review"), "Готово")
        self.assertEqual(complete.call_args.args[3], 40_000)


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
        self.notes.append({"id": discussion_id, "notes": [{
            "body": body, "author": {"id": 1}, "position": position,
            "resolvable": True, "resolved": False,
        }]})
        if self.posts == 1:
            raise TimeoutError
        return discussion_id


class FlowTests(unittest.TestCase):
    def test_requirements_from_all_chunks_are_rendered_in_markdown(self):
        saved = snapshot()
        saved["task_context"] = {
            "key": "CRM-12", "summary": "Проверка",
            "description": "Сохранить A | B. Показать ошибку. Обновить таблицу.",
            "images": [{"text": "Поддержать экспорт."}],
        }
        first = [
            {"criterion": "Сохранить A | B.", "status": "met", "evidence": "save()"},
            {"criterion": "Показать ошибку.", "status": "partial", "evidence": "Только в карточке."},
            {"criterion": "Выдуманное требование.", "status": "met", "evidence": "save()"},
        ]
        second = [
            {"criterion": "Сохранить A | B.", "status": "unmet", "evidence": "delete()"},
            {"criterion": "Обновить таблицу.", "status": "unmet", "evidence": "refresh() удалён."},
            {"criterion": "Поддержать экспорт.", "status": "met", "evidence": "export()"},
        ]
        metadata = {"total_chunks": 2, "failed_chunks": 0, "input_files": ["new.py"],
                    "requirement_batches": [first, second]}
        saved["review"] = validate_review(agent_response(), metadata, saved)
        report = review_markdown(saved, "analysis_only", (0, 0), "https://example.org/mr/7", 7,
                                 "tracker.yandex.ru")
        self.assertIn("## Соответствие требованиям", report)
        self.assertIn(r"Сохранить A \| B. | ❓ Требует проверки", report)
        self.assertIn("Показать ошибку. | ⚠️ Частично", report)
        self.assertIn("Обновить таблицу. | ❌ Не выполнено", report)
        self.assertIn("Поддержать экспорт. | ✅ Выполнено", report)
        self.assertNotIn("Выдуманное требование", report)
        self.assertNotIn("Поддержать экспорт", review_summary(saved, "analysis_only", 0))

        metadata.update(failed_chunks=1, requirement_batches=[first])
        result = validate_review(agent_response(), metadata, saved)
        self.assertEqual(result["requirements"][0]["status"], "unverified")

    @patch("bot.time.sleep")
    def test_tracker_failure_reason_and_bounded_retry(self, sleep):
        project = SimpleNamespace(tracker=Mock(), reviewer=None, tracker_host="tracker.example")
        data = {"task_key": "CRM-12"}
        issue = {"key": "CRM-12", "summary": "Проверить договор"}
        project.tracker.context.side_effect = [TimeoutError(), issue]
        self.assertEqual(load_context(project, data), "git_pending")
        self.assertEqual(project.tracker.context.call_count, 2)
        sleep.assert_called_once()
        self.assertIn("https://tracker.example/CRM-12", review_provenance(data))
        self.assertIn(issue["summary"], review_provenance(data))

        for error, reason, message, calls in (
            (TrackerIssueNotFound(), "not_found", "не нашёл задачу CRM-12", 1),
            (HTTPError("", 403, "", {}, None), "load_failed", "из-за прав доступа", 1),
            (HTTPError("", 404, "", {}, None), "load_failed", "HTTP 404", 1),
            (TimeoutError(), "load_failed", "истекло время ожидания", 2),
        ):
            with self.subTest(reason=reason, message=message):
                data = {"task_key": "CRM-12"}
                project.tracker.context.reset_mock()
                project.tracker.context.side_effect = error
                self.assertEqual(load_context(project, data), "awaiting_context")
                self.assertEqual(data["context_reason"], reason)
                self.assertIn(message, context_prompt(data))
                self.assertEqual(project.tracker.context.call_count, calls)

    def test_issue_endpoint_404_is_distinguished_from_other_tracker_errors(self):
        tracker = Tracker("token", "org")
        with patch.object(tracker, "get", side_effect=HTTPError("", 404, "", {}, None)):
            with self.assertRaises(TrackerIssueNotFound):
                tracker.context("CRM-12")

    @patch("bot.telegram")
    @patch("bot.notify", return_value=True)
    def test_context_confirmation_and_relaunch_with_corrected_link(self, notify, telegram):
        db = self.enterContext(closing(open_queue(":memory:")))
        key = "gitlab.example/group/project"
        gitlab = Mock()
        mr = dict(snapshot(), title="Review bot test 2", description="", source_branch="review-bot-test-2")
        gitlab.snapshot.side_effect = lambda *args: dict(mr)
        gitlab.link.return_value = "https://gitlab.example/group/project/-/merge_requests/7"
        project = SimpleNamespace(key=key, path="group/project", chats=None, gitlab=gitlab, reviewer=None,
                                  tracker=Mock(), tracker_host="tracker.example", task_pattern=r"\bCRM-\d+\b")
        projects = {key: project}

        def work():
            work_once(db, projects, "token", {17, 18}, {-10})

        def status(job):
            return db.execute("SELECT status FROM review_jobs WHERE update_id=?", (job,)).fetchone()[0]

        def callback(data, user=17):
            handle_callback(db, "token", {"id": "id", "data": data,
                            "message": {"chat": {"id": -10}, "message_id": 10}, "from": {"id": user}},
                            projects, {17, 18}, {-10})

        enqueue(db, 1, -10, 17, key, "7")
        work()
        self.assertEqual(status(1), "awaiting_context")
        self.assertIn("нет ссылки", notify.call_args.args[2])
        self.assertEqual([button["text"] for button in notify.call_args.kwargs["reply_markup"]["inline_keyboard"][0]],
                         ["Проверить без задачи", "Отменить ревью"])
        project.tracker.context.assert_not_called()
        callback("code:1", user=18)
        self.assertEqual(status(1), "awaiting_context")
        enqueue(db, 2, -10, 17, key, "7")
        work()
        self.assertEqual(status(2), "cancelled")
        self.assertEqual(status(1), "awaiting_context")
        mr["description"] = "https://tracker.example/CRM-12"
        enqueue(db, 3, -10, 17, key, "7")
        callback("code:1")
        self.assertEqual(status(1), "awaiting_context")
        work()
        self.assertEqual(status(1), "cancelled")
        self.assertEqual(status(3), "tracker_pending")
        project.tracker.context.return_value = {"key": "CRM-12", "summary": "Договор"}
        work()
        self.assertEqual(status(3), "git_pending")
        project.tracker.context.assert_called_once_with("CRM-12", describe_image=None)

        save(db, 3, "cancelled")
        mr["description"] = ""
        enqueue(db, 4, -10, 17, key, "7")
        work()
        callback("context_cancel:4")
        intro, facts = telegram.call_args_list[-2].kwargs["text"].split("\n\n")
        self.assertIn(intro, VOICE["queue_cancelled"])
        self.assertEqual(facts, "Ревью отменено.")
        self.assertEqual(telegram.call_args.args[1], "editMessageReplyMarkup")
        self.assertEqual(telegram.call_args.kwargs["reply_markup"]["inline_keyboard"],
                         [[{"text": "MR !7", "url": gitlab.link.return_value}]])
        callback("context_cancel:4")
        intro, facts = telegram.call_args_list[-2].kwargs["text"].split("\n\n")
        self.assertIn(intro, VOICE["queue_cancelled"])
        self.assertEqual(facts, "Ревью уже отменено.")
        callback("code:4")
        self.assertEqual(status(4), "cancelled")

        enqueue(db, 5, -10, 17, key, "7")
        work()
        callback("code:5")
        intro, facts = telegram.call_args_list[-2].kwargs["text"].split("\n\n")
        self.assertIn(intro, VOICE["code_only"])
        self.assertEqual(facts, "Ревью без задачи поставлено в очередь.")
        self.assertEqual(telegram.call_args.args[1], "editMessageReplyMarkup")
        callback("code:5")
        intro, facts = telegram.call_args_list[-2].kwargs["text"].split("\n\n")
        self.assertIn(intro, VOICE["code_only"])
        self.assertEqual(facts, "Ревью без задачи уже в очереди.")
        with db:
            db.execute("UPDATE review_jobs SET running=1 WHERE update_id=5")
        callback("code:5")
        intro, facts = telegram.call_args_list[-2].kwargs["text"].split("\n\n")
        self.assertIn(intro, VOICE["code_only"])
        self.assertEqual(facts, "Ревью без задачи уже выполняется.")
        self.assertEqual(status(5), "git_pending")
        saved = db.execute("SELECT snapshot FROM gitlab_results WHERE update_id=5").fetchone()[0]
        self.assertIn('"confirmed_without_task": true', saved)
        self.assertIn("Требования задачи не проверялись.", review_provenance(mr))
        self.assertIn(mr["diff_refs"]["head_sha"], review_provenance(mr))

    def test_current_diff_also_checks_task_source_when_requested(self):
        gitlab = GitLab("gitlab.example", "token")
        saved = dict(snapshot(), description="https://tracker.example/CRM-11")
        current = dict(saved, sha=saved["diff_refs"]["head_sha"], description="https://tracker.example/CRM-12")
        with patch.object(gitlab, "get", side_effect=[[{"id": saved["version_id"]}], current]):
            self.assertFalse(gitlab.is_current("group/project", saved, task_source=lambda mr: mr["description"]))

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
        saved["review"]["findings"][0]["body"] = (
            "Условие: выбор файлов `new.py`. Ожидаемое поведение (до MR): отдельные запросы. "
            "Фактически: один запрос. Последствие: превышение лимита. Исправление: отправлять по одному."
        )
        gitlab = FakeGitLab()
        project = SimpleNamespace(gitlab=gitlab, path="group/project", reviewer=None)
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.sqlite"
            with closing(open_queue(db_path)) as db:
                with self.assertRaises(TimeoutError):
                    publish(db, 21, project, saved)
                self.assertEqual(db.execute("SELECT discussion_id FROM publications").fetchall(),
                                 [("discussion-1",)])
                self.assertIn("```suggestion:-0+0\n  fix", gitlab.notes[0]["notes"][0]["body"])
                self.assertIn(
                    "**LOW.** Добавление\n\nСценарий: выбор файлов `new.py`."
                    "\n\nОжидание (до MR): отдельные запросы.\n\nФакт: один запрос."
                    "\n\nПоследствие: превышение лимита.\n\nКак чинить: отправлять по одному.",
                    gitlab.notes[0]["notes"][0]["body"],
                )
            with closing(open_queue(db_path)) as db:
                gitlab.current = False
                with self.assertRaises(StaleReview):
                    publish(db, 21, project, saved)
                self.assertEqual(gitlab.posts, 2)
                gitlab.current = True
                publish(db, 21, project, saved)
                publish(db, 21, project, saved)
                self.assertEqual(gitlab.posts, 3)
                self.assertTrue(gitlab.notes[1]["notes"][0]["body"].startswith("**MEDIUM.** Удаление"))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM publications").fetchone(), (2,))

    def test_publication_skips_open_duplicates_without_changing_review(self):
        saved = snapshot()
        saved["review"] = checked(saved)
        gitlab = FakeGitLab()
        gitlab.fail_second = False
        reviewer = Mock()
        project = SimpleNamespace(gitlab=gitlab, path="group/project", reviewer=reviewer)
        with tempfile.TemporaryDirectory() as directory, closing(open_queue(Path(directory) / "test.sqlite")) as db:
            publish(db, 21, project, saved)
            saved["publication_key"] = "e" * 32
            saved["review"]["findings"][0]["title"] = "Та же проблема другими словами"
            gitlab.notes[1]["notes"][0]["resolved"] = True
            reviewer.find_duplicate.side_effect = ["discussion-1", None]
            publish(db, 22, project, saved)
            publish(db, 22, project, saved)
            self.assertEqual(gitlab.posts, 3)
            self.assertEqual(reviewer.find_duplicate.call_count, 2)
            for call in reviewer.find_duplicate.call_args_list:
                self.assertEqual([item["id"] for item in call.args[2]], ["discussion-1"])
            self.assertEqual(db.execute("""SELECT discussion_id, duplicate FROM publications
                WHERE update_id=22 ORDER BY finding""").fetchall(), [("discussion-1", 1), ("discussion-3", 0)])
            self.assertEqual(len(saved["review"]["findings"]), 2)
            self.assertIn("Всего замечаний по ревью: 2", review_summary(saved, "published", 1, 1))
            self.assertIn("Уже есть в МР: 1", review_summary(saved, "published", 1, 1))
            reviewer.reset_mock()
            saved["publication_key"] = "d" * 32
            gitlab.notes[0]["notes"][0]["body"] = gitlab.notes[0]["notes"][0]["body"].replace(
                "**LOW.** Добавление", "**Мелкое. Та же проблема другими словами**")
            publish(db, 23, project, saved)
            reviewer.find_duplicate.assert_not_called()
            self.assertEqual(gitlab.posts, 3)

    @patch("bot.telegram", return_value={"message_id": 42})
    def test_failed_review_notice_allows_owner_to_enqueue_fresh_review(self, telegram):
        key = "gitlab.example.com/group/project"
        project = SimpleNamespace(key=key, gitlab=FakeGitLab(), path="group/project", chats={-10})
        query = {"id": "example", "data": "retry_review:21", "from": {"id": 17},
                 "message": {"chat": {"id": -10}}}
        with closing(open_queue(":memory:")) as db:
            enqueue(db, 21, -10, 17, key, "7")
            save(db, 21, "review_export_failed", snapshot(), "Истекло время ожидания.", notice=True)
            work_once(db, {key: project}, "token", {17, 18}, {-10})
            buttons = telegram.call_args.kwargs["reply_markup"]["inline_keyboard"]
            self.assertEqual(buttons[0][0]["callback_data"], "retry_review:21")
            for update_id, user in ((22, 18), (23, 17), (24, 17)):
                handle_callback(db, "token", {**query, "from": {"id": user}}, {key: project}, {17, 18}, {-10},
                                update_id=update_id)
            self.assertEqual(db.execute("SELECT update_id, status FROM review_jobs ORDER BY update_id").fetchall(),
                             [(21, "review_export_failed"), (23, "pending")])
            self.assertIsNone(db.execute("SELECT snapshot FROM gitlab_results WHERE update_id=23").fetchone())

    @patch("bot.telegram", return_value=True)
    def test_report_download_and_publication_modes(self, telegram):
        key = "gitlab.example.com/group/project"
        project = SimpleNamespace(gitlab=FakeGitLab(), path="group/project", publication="manual",
                                  chats={-10}, tracker_host="tracker.yandex.ru")
        saved = snapshot()
        saved["review"] = checked(saved)
        query = {"id": "example", "data": "report:21", "from": {"id": 17},
                 "message": {"chat": {"id": -10}, "message_thread_id": 8, "message_id": 42}}
        with closing(open_queue(":memory:")) as db:
            enqueue(db, 21, -10, 17, key, "7")
            save(db, 21, "awaiting_publish", saved)
            self.assertEqual(len(review_buttons(project, 21, "awaiting_publish")), 2)
            project.publication = "auto"
            self.assertEqual(len(review_buttons(project, 21, "publish_failed")), 1)
            handle_callback(db, "token", {**query, "data": "publish:21"}, {key: project}, {17}, {-10})
            self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("awaiting_publish",))
            telegram.reset_mock()
            handle_callback(db, "token", query, {key: project}, {18}, {-10})
            call = telegram.call_args_list[0]
            self.assertEqual(call.args, ("token", "sendDocument"))
            self.assertEqual(call.kwargs["message_thread_id"], 8)
            intro, facts = telegram.call_args_list[1].kwargs["text"].split("\n\n")
            self.assertIn(intro, VOICE["report_sent"])
            self.assertIn("отправлен", facts.lower())
            filename, report = call.kwargs["document"]
            self.assertEqual(filename, "review-mr-7.md")
            for text in ("Всего замечаний по ревью: 2", "new.py:4", "old.py:4", "  fix"):
                self.assertIn(text, report)
            telegram.reset_mock()
            handle_callback(db, "token", query, {key: project}, {18}, {-11})
            self.assertEqual([call.args[1] for call in telegram.call_args_list], ["answerCallbackQuery"])
            project.publication = "manual"
            handle_callback(db, "token", {**query, "data": "publish:21"}, {key: project}, {17}, {-10})
            intro, facts = telegram.call_args.kwargs["text"].split("\n\n")
            self.assertIn(intro, VOICE["publish_enqueued"])
            self.assertEqual(facts, "Действие добавлено в очередь.")
            self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("publish_pending",))
            for status, callbacks in (("publish_failed", ["report:21", "publish:21"]),
                                      ("published", ["report:21"])):
                save(db, 21, status, saved, notice=True)
                telegram.reset_mock()
                work_once(db, {key: project}, "token", {17}, {-10})
                telegram.assert_called_once()
                self.assertEqual(telegram.call_args.args, ("token", "editMessageText"))
                params = telegram.call_args.kwargs
                self.assertEqual(params["message_id"], 42)
                buttons = params["reply_markup"]["inline_keyboard"]
                self.assertEqual([button[0]["callback_data"] for button in buttons[:-1]], callbacks)
                self.assertEqual(db.execute("SELECT notice FROM review_jobs").fetchone(), (0,))

    @patch("bot.telegram", return_value=True)
    @patch("bot.notify", return_value=True)
    def test_callback_authorization_deduplication_and_worker_resume(self, notify, telegram):
        gitlab = FakeGitLab()
        gitlab.fail_second = False
        project = SimpleNamespace(gitlab=gitlab, path="group/project", publication="manual", chats={-10},
                                  tracker_host="tracker.yandex.ru", reviewer=None)
        projects = {"gitlab.example.com/group/project": project}
        saved = snapshot()
        saved["review"] = checked(saved)
        query = {"id": "example", "data": "publish:21", "message": {"chat": {"id": -10}},
                 "from": {"id": 17}}
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "test.sqlite"
            with closing(open_queue(db_path)) as db:
                self.assertTrue(enqueue(db, 21, -10, 17, next(iter(projects)), "7"))
                self.assertEqual(enqueue(db, 21, -10, 17, next(iter(projects)), "7"), "replay")
                save(db, 21, "awaiting_publish", saved)
                handle_callback(db, "token", {**query, "from": {"id": 19}}, projects, {18}, {-10})
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("awaiting_publish",))
                handle_callback(db, "token", query, projects, {17}, {-10})
                handle_callback(db, "token", query, projects, {17}, {-10})
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("publish_pending",))
            with closing(open_queue(db_path)) as db:
                self.assertTrue(work_once(db, projects, "token", {17}, {-10}))
                self.assertEqual(db.execute("SELECT status FROM review_jobs").fetchone(), ("published",))
                self.assertEqual(gitlab.posts, 2)
                self.assertEqual(db.execute("SELECT notice FROM review_jobs").fetchone(), (0,))

    @patch("bot.notify", return_value=True)
    def test_publication_finishes_while_review_worker_is_busy(self, notify):
        gitlab = FakeGitLab()
        gitlab.fail_second = False
        key = "gitlab.example.com/group/project"
        projects = {key: SimpleNamespace(gitlab=gitlab, path="group/project", publication="manual",
                                         chats={-10}, tracker_host="tracker.yandex.ru", reviewer=None)}
        saved = snapshot()
        saved["review"] = checked(saved)
        review_started = Event()
        release_review = Event()

        def run_stage(db, job, *args, **kwargs):
            if job[4] == "8":
                review_started.set()
                self.assertTrue(release_review.wait(10))
                save(db, job[0], "gitlab_loaded", notice=True)
            else:
                run_job(db, job, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as executor:
            db_path = Path(directory) / "queue.sqlite"
            with closing(open_queue(db_path)) as db:
                enqueue(db, 20, -10, 17, key, "8")
                enqueue(db, 21, -10, 17, key, "7")
                save(db, 21, "publish_pending", saved)

            def cycle(name):
                with closing(open_queue(db_path)) as db:
                    return work_once(db, projects, "token", {17}, {-10}, worker_name=name)

            with patch("bot.run_job", side_effect=run_stage):
                review = executor.submit(cycle, "review")
                try:
                    self.assertTrue(review_started.wait(5))
                    self.assertTrue(cycle("publication"))
                    with closing(open_queue(db_path)) as db:
                        self.assertEqual(db.execute(
                            "SELECT status, running FROM review_jobs ORDER BY update_id"
                        ).fetchall(), [("pending", 1), ("published", 0)])
                    self.assertEqual(gitlab.posts, 2)
                    self.assertEqual(notify.call_count, 1)
                finally:
                    release_review.set()
                self.assertTrue(review.result(timeout=5))
                self.assertFalse(cycle("review"))
                self.assertEqual(notify.call_count, 1)
                self.assertFalse(cycle("publication"))
                self.assertFalse(cycle("publication"))
                self.assertEqual(notify.call_count, 2)

    @patch("bot.notify")
    def test_review_request_task_overrides_mr_metadata(self, notify):
        db = self.enterContext(closing(open_queue(":memory:")))
        key = "gitlab.example/group/project"
        gitlab = Mock()
        gitlab.snapshot.return_value = dict(
            snapshot(), title="CRM-1255", source_branch="feature/CRM-1257",
            description="https://tracker.example/CRM-1256",
        )
        project = SimpleNamespace(key=key, path="group/project", chats=None, gitlab=gitlab, reviewer=None,
                                  tracker=Mock(), tracker_host="tracker.example", task_pattern=r"CRM-\d+")
        project.tracker.context.return_value = {"description": "Explicit task"}
        message = {"chat": {"id": -10, "type": "supergroup"}, "from": {"id": 17}, "message_id": 1,
                   "text": f"/review@bot https://{key}/-/merge_requests/7 https://tracker.example/CRM-1257"}
        projects = {key: project}
        dialogue = Mock(limits={"user_jobs": 2, "total_jobs": 5})

        handle_message(db, "token", message, 1, "bot", projects, set(), {-10}, dialogue)
        dialogue.decide.assert_not_called()
        work_once(db, projects, "token", set(), {-10}, worker_name="review")
        work_once(db, projects, "token", set(), {-10}, worker_name="review")

        status, raw = db.execute("SELECT status, snapshot FROM review_jobs JOIN gitlab_results "
                                 "USING(update_id)").fetchone()
        self.assertEqual(status, "git_pending")
        saved = json.loads(raw)
        self.assertEqual(saved["task_source"], ["CRM-1257"])
        self.assertEqual(saved["task_url"], "https://tracker.example/CRM-1257")
        project.tracker.context.assert_called_once_with("CRM-1257", describe_image=None)

    @patch("bot.telegram")
    @patch("bot.notify")
    def test_multiple_tasks_use_explicit_links_and_continue_with_available_context(self, notify, telegram):
        db = self.enterContext(closing(open_queue(":memory:")))
        key = "gitlab.example/group/project"
        gitlab = Mock()
        description = "https://tracker.example/CRM-10 https://tracker.example/CRM-11"
        gitlab.snapshot.side_effect = lambda *args: dict(snapshot(), description=description)
        project = SimpleNamespace(key=key, path="group/project", chats=None, gitlab=gitlab, reviewer=None,
                                  tracker=Mock(), tracker_host="tracker.example", task_pattern=r"CRM-\d+")
        data = {"description": description}
        self.assertEqual(task_status(project, data), "tracker_pending")
        self.assertEqual(data["task_source"], ["CRM-10", "CRM-11"])

        task = {"key": "CRM-12", "summary": "Проверка", "description": "Сохранить данные."}
        project.tracker.context.side_effect = [task, TrackerIssueNotFound()]
        message = {"chat": {"id": -10, "type": "supergroup"}, "from": {"id": 17}, "message_id": 1,
                   "text": f"/review@bot https://{key}/-/merge_requests/7 https://tracker.example/CRM-12 "
                           "https://tracker.example/CRM-13 https://tracker.example/CRM-12"}
        projects = {key: project}

        handle_message(db, "token", message, 1, "bot", projects, set(), {-10})
        work_once(db, projects, "token", set(), {-10}, worker_name="review")
        work_once(db, projects, "token", set(), {-10}, worker_name="review")
        status, raw = db.execute("SELECT status, snapshot FROM review_jobs JOIN gitlab_results "
                                 "USING(update_id)").fetchone()
        self.assertEqual(status, "awaiting_context")
        self.assertEqual([call.args[0] for call in project.tracker.context.call_args_list], ["CRM-12", "CRM-13"])
        self.assertIn("не нашёл задачу CRM-13", context_prompt(json.loads(raw)))

        query = {"id": "test", "data": "code:1", "from": {"id": 17},
                 "message": {"chat": {"id": -10}, "message_id": 1}}
        handle_callback(db, "token", query, projects, set(), {-10})
        status, raw = db.execute("SELECT status, snapshot FROM review_jobs JOIN gitlab_results "
                                 "USING(update_id)").fetchone()
        self.assertEqual(status, "git_pending")
        saved = json.loads(raw)
        self.assertTrue(saved["confirmed_partial_context"])
        self.assertEqual(saved["task_context"]["tasks"], [task])
        rows = [
            {"criterion": "CRM-12: Сохранить данные.", "status": "met", "evidence": "save()"},
            {"criterion": "CRM-13: Сохранить данные.", "status": "met", "evidence": "save()"},
        ]
        metadata = {"total_chunks": 1, "failed_chunks": 0, "input_files": ["new.py"],
                    "requirement_batches": [rows]}
        saved["review"] = validate_review(agent_response(), metadata, saved)
        report = review_markdown(saved, "analysis_only", (0, 0), "https://example.org/mr/7", 7,
                                 "tracker.example")
        self.assertIn("CRM-12 · Сохранить данные. | ✅ Выполнено", report)
        self.assertIn("CRM-13 | ❓ Требует проверки", report)
        self.assertEqual(len(saved["review"]["requirements"]), 1)

    def test_tracker_priority_and_project_permissions(self):
        self.assertEqual(find_task_keys("CRM-3", "[задача](https://tracker.example/CRM-1)",
                                        "feature/CRM-2", "tracker.example"), ["CRM-1"])
        self.assertEqual(find_task_keys("CRM-3", "", "feature/CRM-2", "tracker.example"), ["CRM-3", "CRM-2"])
        project = SimpleNamespace(tracker=object(), tracker_host="tracker.example",
                                  task_pattern="TEAM-[0-9]+", chats={-10})
        data = {"title": "TEAM-2", "description": "", "source_branch": "TEAM-3"}
        self.assertEqual(task_status(project, data), "awaiting_context")
        self.assertEqual(data["context_reason"], "ambiguous")
        self.assertEqual(data["task_choices"], ["TEAM-2", "TEAM-3"])
        project.tracker = None
        self.assertEqual(task_status(project, data), "awaiting_context")
        self.assertEqual(data["context_reason"], "unconfigured")
        self.assertTrue(permits(project, 17, -10, {18}, {-10, -11}))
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


class ReviewRoutingTest(unittest.TestCase):
    def setUp(self):
        self.reviewer = AgentReviewer("https://example.com/v1/chat/completions", "flash", "test",
                                      deep_model="glm")
        self.gitlab = Mock()
        self.saved = snapshot()
        self.patch = patch.object(self.reviewer, "_review_once")
        self.once = self.patch.start()
        self.addCleanup(self.patch.stop)

    def review(self, **kwargs):
        return self.reviewer.review(self.gitlab, self.saved, "group/project", **kwargs)

    def result(self, reason=None, *, partial=False):
        result = {"usage": {}, "requests": 1, "coverage": {"partial": partial},
                  "requirements": [], "findings": []}
        if reason:
            result["screening_reason"] = reason
        return result

    def models(self):
        return [call.args[3] for call in self.once.call_args_list]

    def test_checkout_evidence_can_resolve_requirement_despite_partial_diff(self):
        self.reviewer.deep_model = None
        self.saved["task_context"] = {"description": "Создать черновик. Запретить запуск."}
        result = checked(self.saved, failed=1)
        result.update(usage={}, requests=1)
        result["requirements"] = [
            {"criterion": criterion, "status": "unverified", "evidence": "Нужен контроллер"}
            for criterion in ("Создать черновик.", "Запретить запуск.")
        ]

        def read(_reviewer, _checkout, _context, _prompt, *, evidence, **_kwargs):
            evidence.append({
                "request": {"name": "read_file"},
                "result": {"path": "controller.py", "lines": [[4, "status = DRAFT"]]},
            })
            return json.dumps({"regressions": [], "requirements": [
                {"criterion": "Создать черновик.", "status": "met", "evidence": "Статус DRAFT",
                 "references": [["controller.py", 4]]},
                {"criterion": "Запретить запуск.", "status": "met", "evidence": "Запуск недоступен",
                 "references": [["controller.py", 5]]},
            ]})

        self.once.return_value = result
        with patch("review.Reviewer.review_with_files", autospec=True, side_effect=read):
            actual = self.review(checkout=Path("/checkout"))
        self.assertTrue(actual["coverage"]["partial"])
        self.assertEqual([row["status"] for row in actual["requirements"]], ["met", "unverified"])
        self.assertIn("controller.py:4", actual["requirements"][0]["evidence"])

    def test_uses_screening_result_for_simple_mr(self):
        self.once.return_value = self.result("simple")
        result = self.review()
        self.assertEqual(self.models(), ["flash"])
        self.assertEqual(result["route"]["reason"], "simple")

    def test_routes_renamed_migration_directly(self):
        self.saved["diffs"][0]["old_path"] = "database/migrations/old.php"
        self.once.return_value = self.result()
        result = self.review()
        self.assertEqual(self.models(), ["glm"])
        self.assertEqual(result["route"]["reason"], "sensitive_path")
        self.assertEqual(result["route"]["passes"][0]["stage"], "deep")

    def test_partial_result_does_not_resend_diff_to_deep_model(self):
        self.once.return_value = self.result(partial=True)
        result = self.review()
        self.assertTrue(result["coverage"]["partial"])
        self.assertEqual(self.models(), ["flash"])

    def test_failed_screening_does_not_start_deep_review(self):
        self.once.side_effect = ReviewExportError("timeout")
        with self.assertRaises(ReviewExportError):
            self.review()
        self.assertEqual(self.models(), ["flash"])

    def test_does_not_start_review_after_cancellation(self):
        self.once.return_value = self.result("cross_module")
        with self.assertRaises(ReviewError):
            self.review(cancelled=lambda: True)
        self.assertEqual(self.models(), [])

    def test_complete_single_chunk_does_not_call_summary_model(self):
        self.saved["task_context"] = {"description": "Создать черновик."}
        result = checked(self.saved)
        result["coverage"]["total_chunks"] = 1
        result.update(usage={}, requests=1, requirements=[
            {"criterion": "Создать черновик.", "status": "met", "evidence": "new.py:4"},
        ])
        self.once.return_value = result
        with patch("review.Reviewer.review_with_files") as summarize:
            self.saved["review"] = self.review(checkout=Path("/checkout"))
        summarize.assert_not_called()
        self.assertEqual(self.models(), ["flash"])

    def test_requirements_read_beyond_sixteen_and_keep_grounded_checkpoint_on_final_failure(self):
        self.reviewer.deep_model = None
        self.reviewer.output = 48_000
        self.saved["task_context"] = {"description": "Создать черновик. Запретить запуск."}
        result = checked(self.saved, failed=1)
        result.update(usage={}, requests=2, requirements=[
            {"criterion": criterion, "status": "unverified", "evidence": "Нужен контроллер"}
            for criterion in ("Создать черновик.", "Запретить запуск.")
        ])
        self.once.return_value = result

        def tool(index, name, arguments):
            return {"id": str(index), "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)}}

        reads = [tool(line, "read_file", {"path": "controller.py", "start_line": line, "end_line": line})
                 for line in range(1, 21)]
        saved = tool(21, "save_review_progress", {"regressions": [], "requirements": [
            {"criterion": "Создать черновик.", "status": "met", "evidence": "Статус DRAFT",
             "references": [["controller.py", 20]]},
            {"criterion": "Запретить запуск.", "status": "unmet", "evidence": "Ветка запуска",
             "references": [["controller.py", 21]]},
        ]})
        repeated = tool(22, "read_file", {"end_line": 20, "start_line": 20, "path": "controller.py"})
        responses = [
            {"finish_reason": "tool_calls", "message": {"tool_calls": reads}},
            {"finish_reason": "tool_calls", "message": {"tool_calls": [saved, repeated]}},
            {"finish_reason": "length", "message": {}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp)
            (checkout / "controller.py").write_text("draft\n" * 20)
            with (patch("review.Reviewer.complete", side_effect=responses) as complete,
                  patch.object(ReviewFiles, "run", autospec=True, side_effect=ReviewFiles.run) as read):
                actual = self.review(checkout=checkout)

        self.assertEqual(read.call_count, 20)
        first, second, final = complete.call_args_list
        self.assertEqual([call.args[3] for call in complete.call_args_list], [48_000] * 3)
        self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
        self.assertGreater(final.kwargs["deadline"], second.kwargs["deadline"])
        self.assertFalse(final.args[1])
        self.assertEqual([row["status"] for row in actual["requirements"]], ["met", "unverified"])
        self.assertIn("controller.py:20", actual["requirements"][0]["evidence"])
        self.assertEqual(actual["requirements_review"], {"failed": True, "verified": 1})

    def test_requirements_requests_use_time_left_in_their_stage(self):
        reviewer = Reviewer("https://example.test/chat", "glm", "token")
        opener = Mock()
        opener.open.side_effect = lambda *args, **kwargs: BytesIO(b'{"choices":[{}]}')
        reviewer.opener = opener
        with patch("review.monotonic", return_value=100):
            reviewer.complete([], True, "session", 12000, operation="requirements_review", deadline=350)
            reviewer.complete([], False, "session", 12000, operation="requirements_review", deadline=500)
            with self.assertRaises(ReviewError):
                reviewer.complete([], False, "session", 12000, operation="requirements_review", deadline=100)
            reviewer.complete([], False, "session", 12000)
        self.assertEqual([call.kwargs["timeout"] for call in opener.open.call_args_list], [250, 400, 180])

    def test_multi_chunk_summary_uses_existing_evidence_without_sending_diff(self):
        self.saved["task_context"] = {"key": "CRM-7", "summary": "Кампания", "description": "Создать черновик."}
        result = checked(self.saved)
        result.update(usage={}, requests=2, requirements=[
            {"criterion": "Создать черновик.", "status": "unverified", "evidence": "new.py:4"},
        ])
        self.once.return_value = result
        summary = {
            "requirements": [{"criterion": "Создать черновик.", "status": "met", "evidence": "Сохраняет черновик",
                              "references": [["new.py", 4]]}],
            "regressions": [{"scenario": "Редактирование кампании", "status": "checked", "evidence": "Контракт сохранён",
                             "references": [["new.py", 4]]}],
        }
        with patch("review.Reviewer.review_with_files", return_value=json.dumps(summary)) as summarize:
            self.saved["review"] = self.review(checkout=Path("/checkout"))
        summarize.assert_called_once()
        self.assertNotIn("diff", summarize.call_args.args[1])
        self.assertEqual(self.saved["review"]["requirements"][0]["status"], "met")
        report = review_markdown(self.saved, "analysis_only", (0, 0), "https://example.com/mr/7", 7, "tracker.test")
        self.assertIn("Редактирование кампании | ✅ Проверено по коду", report)

    def test_reconciles_first_pass_findings_and_keeps_new_findings(self):
        deep = checked(self.saved)
        candidates = [dict(deep["findings"][0], title=title)
                      for title in ("Confirmed", "Rejected", "Conflicting", "Missing")]
        original = list(deep["findings"])
        deep["recommendation"] = "no_concerns_found"
        deep["screening_audit"] = reconcile_findings(deep, candidates, [
            [{"id": 1, "status": "confirmed", "evidence": "Visible branch"},
             {"id": 2, "status": "rejected", "evidence": "Covered by guard"},
             {"id": 3, "status": "confirmed", "evidence": "Visible branch"}],
            [{"id": 3, "status": "rejected", "evidence": "Covered by guard"},
             {"id": 4, "status": "confirmed", "evidence": ""}],
        ])
        self.assertEqual(deep["findings"], [*original, candidates[0]])
        self.assertEqual(deep["recommendation"], "needs_review")
        self.assertEqual([row["status"] for row in deep["screening_audit"]],
                         ["confirmed", "rejected", "unverified", "unverified"])
        self.saved["review"] = deep
        report = review_markdown(self.saved, "analysis_only", (0, 0), "https://example.com/mr/7", 7, "tracker.test")
        self.assertIn("Отклонено", report)
        self.assertIn("Covered by guard", report)
        self.assertIn("### Missing", report)

    def test_does_not_confirm_a_finding_in_a_clipped_file(self):
        deep = checked(self.saved)
        candidate = deep["findings"][0]
        original = list(deep["findings"])
        deep["coverage"]["clipped"] = [candidate["position"]["new_path"]]
        audit = reconcile_findings(deep, [candidate], [
            [{"id": 1, "status": "confirmed", "evidence": "Visible branch"}],
        ])
        self.assertEqual(audit[0]["status"], "unverified")
        self.assertEqual(deep["findings"], original)

    def test_requires_a_valid_decision_from_every_chunk(self):
        raw = {"review": {"screening_reason": "simple"}}
        self.assertEqual(screening_reason(raw, {"total_chunks": 2, "screening_batches": ["simple", "cross_module"]}),
                         "cross_module")
        self.assertEqual(screening_reason(raw, {"total_chunks": 2, "screening_batches": ["simple", None]}),
                         "invalid_screening")


if __name__ == "__main__":
    unittest.main()
