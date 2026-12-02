import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot


class DialogueQueueTest(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(bot.open_queue(":memory:")))
        self.key = "git.example/group/project"
        self.project = SimpleNamespace(key=self.key, chats=None, reviewer=Mock(spec=bot.AgentReviewer),
                                       tracker_host="tracker.yandex.ru", publication="disabled")
        self.projects = {self.key: self.project}
        self.dialogue = SimpleNamespace(admins={2}, limits={"confirmation_seconds": 120})
        self.users = {2}
        self.chats = {-10}

    def request(self, user, action, target=""):
        return bot.dialogue_action(self.db, 100, -10, user, {"action": action, "target": target},
                                   self.dialogue, self.projects, self.users, self.chats)

    def confirm(self, user):
        answer, _, _ = bot.confirm_queue_action(self.db, 100, -10, user, self.dialogue, self.projects,
                                             self.users, self.chats)
        return answer

    def state(self, job):
        return self.db.execute("SELECT status FROM review_jobs WHERE update_id=?", (job,)).fetchone()[0]

    def test_message_access_for_group_member_and_admin(self):
        with patch.object(bot, "handle_dialogue") as handle:
            for user, chat, kind, allowed in (
                (1, -10, "group", True),
                (1, -11, "supergroup", False),
                (2, -11, "supergroup", False),
                (1, 1, "private", False),
                (2, 2, "private", True),
            ):
                with self.subTest(user=user, chat=chat):
                    handle.reset_mock()
                    message = {"chat": {"id": chat, "type": kind}, "from": {"id": user},
                               "text": "@review_bot Привет"}
                    bot.handle_message(self.db, "token", message, 1, "review_bot", self.projects,
                                       self.users, self.chats, self.dialogue)
                    self.assertEqual(handle.called, allowed)

    def test_clear_only_confirmed_waiting_jobs(self):
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        bot.enqueue(self.db, 2, -10, 1, self.key, "8")
        with self.db:
            self.db.execute("UPDATE review_jobs SET running=1 WHERE update_id=2")
        self.assertFalse(self.request(1, "clear_queue")[1])
        self.assertTrue(self.request(2, "clear_queue")[1])
        self.assertIn("устарело", self.confirm(3))
        bot.enqueue(self.db, 3, -10, 1, self.key, "9")
        self.assertEqual(self.confirm(2), "Отменено заданий: 1.")
        self.assertEqual([self.state(job) for job in (1, 2, 3)], ["cancelled", "pending", "pending"])
        self.assertIn("уже обработано", self.confirm(2))

    @patch.object(bot, "telegram")
    def test_confirmation_replaces_message_only_after_owner_confirms(self, telegram):
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        self.request(1, "cancel_waiting", "!7")
        query = {"id": "click", "data": "cancel:100",
                 "message": {"chat": {"id": -10}, "message_id": 25}}

        for user in (3, 1, 1):
            with self.subTest(user=user, state=self.state(1)):
                telegram.reset_mock()
                was_pending = self.state(1) == "pending"
                bot.handle_callback(self.db, "token", {**query, "from": {"id": user}},
                                    self.projects, self.users, self.chats, self.dialogue)
                methods = [call.args[1] for call in telegram.call_args_list]
                if user == 1 and was_pending:
                    self.assertEqual(self.state(1), "cancelled")
                    self.assertEqual(methods, ["answerCallbackQuery", "editMessageText"])
                    params = telegram.call_args.kwargs
                    intro, facts = params["text"].split("\n\n")
                    self.assertIn(intro, bot.VOICE["queue_cancelled"])
                    self.assertEqual(facts, "MR !7 · Ревью отменено.")
                    self.assertEqual(params["message_id"], 25)
                    self.assertEqual(params["reply_markup"], {"inline_keyboard": []})
                else:
                    self.assertEqual(methods, ["answerCallbackQuery"])

    def test_stopped_review_cannot_publish_late_result(self):
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        with self.db:
            self.db.execute("UPDATE review_jobs SET running=1, status='git_pending' WHERE update_id=1")
        self.assertFalse(self.request(1, "stop_current")[1])
        self.assertTrue(self.request(2, "stop_current")[1])
        self.assertEqual(self.confirm(2), "MR !7 · Ревью отменено.")
        bot.save(self.db, 1, "publish_pending", {"review": {}}, notice=True)
        self.assertEqual(self.state(1), "cancelled")

    def test_queue_limits_allow_new_work_after_cancellation(self):
        self.assertTrue(bot.enqueue(self.db, 1, -10, 1, self.key, "7", user_limit=1))
        self.assertEqual(bot.enqueue(self.db, 2, -10, 1, self.key, "8", user_limit=1), "user_limit")
        self.assertEqual(bot.enqueue(self.db, 3, -10, 2, self.key, "8", total_limit=1), "total_limit")
        self.assertEqual(bot.enqueue(self.db, 5, -10, 1, self.key, "7", user_limit=1), "duplicate")
        self.assertTrue(self.request(1, "cancel_waiting", "!7")[1])
        self.assertEqual(self.confirm(1), "MR !7 · Ревью отменено.")
        self.assertTrue(bot.enqueue(self.db, 4, -10, 1, self.key, "8", user_limit=1))

    def test_third_review_reports_personal_limit_without_generated_intro(self):
        self.project.path = "group/project"
        self.dialogue.limits.update(history_messages=12, history_seconds=1800, context_chars=12000,
                                    requests_per_minute=10, user_jobs=2, total_jobs=10)
        self.dialogue.decide = Mock(return_value={"action": "review", "target": "!524", "text": ""})
        self.dialogue.style = Mock()
        bot.enqueue(self.db, 1, -10, 1, self.key, "522")
        bot.enqueue(self.db, 2, -11, 1, self.key, "523")
        with patch.object(bot, "notify") as notify:
            bot.handle_dialogue(self.db, "token", -10, 1, {"message_id": 3}, 3, "Запусти !524",
                                self.dialogue, self.projects, self.users, self.chats, "review_bot")
        notify.assert_called_once()
        self.assertIn("MR !524 · Достигнут ваш лимит одновременных ревью (2).", notify.call_args.args[2])
        self.dialogue.style.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_jobs").fetchone()[0], 2)

    def test_follow_up_retries_rejected_review_from_history(self):
        self.project.path = "group/project"
        self.dialogue.limits.update(history_messages=12, history_seconds=1800, context_chars=12000,
                                    requests_per_minute=10, user_jobs=2, total_jobs=10)
        target = "https://git.example/group/project/-/merge_requests/524"
        self.dialogue.decide = Mock(return_value={"action": "review", "target": target, "text": ""})
        self.dialogue.style = Mock()
        bot.enqueue(self.db, 1, -10, 1, self.key, "522")
        with self.db:
            self.db.execute("INSERT INTO dialogue_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (2, -10, 0, 1, bot.time.time(),
                             f"Проверь {target}",
                             "MR !524 · Достигнут ваш лимит одновременных ревью (2)."))
        with patch.object(bot, "notify") as notify:
            bot.handle_dialogue(self.db, "token", -10, 1, {"message_id": 3}, 3,
                                "@review_bot А сейчас получится запустить?", self.dialogue,
                                self.projects, self.users, self.chats, "review_bot")
        self.assertEqual(self.db.execute("SELECT mr_iid, status FROM review_jobs WHERE update_id=3").fetchone(),
                         ("524", "pending"))
        intro, facts = notify.call_args.args[2].split("\n\n")
        self.assertIn(intro, bot.VOICE["enqueued"])
        self.assertEqual(facts, "MR !524 · Поставил в очередь.")
        self.assertEqual(self.dialogue.decide.call_args.args[0]["history"][0][0], f"Проверь {target}")
        self.dialogue.style.assert_not_called()

    def test_completed_review_reused_without_enqueue(self):
        self.project.path = "group/project"
        self.project.gitlab = Mock()
        self.project.gitlab.is_current.return_value = True
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        bot.save(self.db, 1, "review_control", {"iid": "7"})
        with patch.object(bot, "enqueue") as enqueue:
            answer, _ = bot.start_dialogue_review(self.db, 2, -10, 1, "!7", self.projects,
                                                   self.users, self.chats, {})
        self.assertIn("уже сохранён", answer)
        enqueue.assert_not_called()

    def test_review_status_does_not_enqueue(self):
        self.project.path = "group/project"
        self.project.gitlab = Mock()
        self.project.gitlab.is_current.return_value = True
        answer, _ = self.request(1, "review_status", "!7")
        self.assertIn("результата ревью нет", answer)
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        answer, _ = self.request(1, "review_status", "!7")
        self.assertIn("Уже в очереди", answer)
        bot.save(self.db, 1, "review_control", {"iid": "7"})
        answer, _ = self.request(1, "review_status", "!7")
        self.assertIn("уже сохранён", answer)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_jobs").fetchone()[0], 1)

    def test_rerun_bypasses_saved_result_but_respects_active_job(self):
        self.project.path = "group/project"
        self.project.gitlab = Mock()
        self.dialogue.limits.update(user_jobs=2, total_jobs=10)
        bot.enqueue(self.db, 1, -10, 1, self.key, "7")
        answer, _ = self.request(1, "rerun_review", "!7")
        self.assertIn("Уже в очереди", answer)
        bot.save(self.db, 1, "review_control", {"iid": "7"})
        answer, _ = self.request(1, "rerun_review", "!7")
        self.assertEqual(answer, "")
        self.assertEqual(self.state(100), "pending")
        self.project.gitlab.is_current.assert_not_called()

    def test_waiting_review_announces_start_only_when_claimed(self):
        self.project.path = "group/project"
        self.project.gitlab = Mock()
        self.dialogue.limits.update(user_jobs=2, total_jobs=10)
        self.project.gitlab.snapshot.return_value = {}
        self.assertEqual(bot.enqueue(self.db, 1, -10, 1, self.key, "7"), "ready")
        answer, buttons = self.request(1, "review", "!8")
        intro, facts = answer.split("\n\n")
        self.assertIn(intro, bot.VOICE["enqueued"])
        self.assertEqual(facts, "MR !8 · Поставил в очередь.")
        self.assertEqual(buttons, [])
        with patch.object(bot, "task_status", return_value="tracker_pending"), patch.object(bot, "notify") as notify:
            bot.work_once(self.db, self.projects, "token", self.users, self.chats)
            notify.assert_called_once()
            intro, facts = notify.call_args.args[2].split("\n\n")
            self.assertIn(intro, bot.VOICE["pending"])
            self.assertEqual(facts, "MR !7 · Взял в работу.")
            bot.save(self.db, 1, "cancelled")
            bot.work_once(self.db, self.projects, "token", self.users, self.chats)
            self.assertTrue(notify.call_args.args[2].endswith("\n\nMR !8 · Взял в работу."))

    def test_review_extracts_tab_link_from_message(self):
        self.project.path = "group/project"
        self.dialogue.limits.update(history_messages=12, history_seconds=1800, context_chars=12000,
                                    requests_per_minute=10, user_jobs=2, total_jobs=10)
        self.dialogue.decide = Mock(return_value={"action": "review", "target": "", "text": ""})
        self.dialogue.style = Mock(return_value="У этой истории будет diff.")
        text = "Вот MR: https://git.example/group/project/-/merge_requests/522/pipelines/123?tab=jobs#logs\nДействуй."
        with patch.object(bot, "notify") as notify:
            bot.handle_dialogue(self.db, "token", -10, 1, {"message_id": 5}, 5, text,
                                self.dialogue, self.projects, self.users, self.chats, "review_bot")
        self.assertEqual(self.state(5), "pending")
        notify.assert_not_called()

    def test_long_style_reply_preserves_all_sentences(self):
        intro = "Вот и итог. " + "Длинная фраза " * 15 + "закончилась."
        self.dialogue.style = Mock(return_value=intro)
        self.assertEqual(bot.voiced("Ревью завершено.", self.dialogue), f"{intro}\n\nРевью завершено.")

    def test_fallback_preserves_facts_when_style_model_times_out(self):
        self.dialogue.style = Mock(side_effect=TimeoutError)
        with self.assertLogs("bot", level="WARNING"):
            response = bot.voiced("Очередь этого чата пуста.", self.dialogue, category="status")
        intro, facts = response.split("\n\n")
        self.assertIn(intro, bot.VOICE["status"])
        self.assertEqual(facts, "Очередь этого чата пуста.")

    def test_mr_link_variants_resolve_to_same_target(self):
        base = "https://git.example/group/project/-/merge_requests/522"
        variants = [base, base + "/", base + "?foo=1#note_3", base + "/diffs", base + "/new-tab/item/"]
        for url in variants:
            with self.subTest(url=url):
                self.assertEqual(bot.parse_mr(url, "git.example"), ("group/project", "522"))
        self.assertEqual(bot.mr_links(" ".join(variants)), [base])
        self.assertIsNone(bot.parse_mr(base + "abc/diffs", "git.example"))
