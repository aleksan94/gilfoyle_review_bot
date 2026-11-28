import unittest
from unittest.mock import Mock, patch

from tracker import Tracker


class TrackerImagesTest(unittest.TestCase):
    def tracker(self, include_images=True):
        tracker = Tracker("token", "org", include_images=include_images)
        tracker.get = Mock(side_effect=[
            ({"summary": "Задача", "description": "![example.png](/ajax/v2/attachment/1)"}, []),
            ([{"id": 1, "name": "example.png", "mimetype": "image/png"},
              {"id": 2, "name": "error.jpg", "mimetype": "image/jpeg"}], []),
        ])
        tracker.pages = Mock(return_value=[{"id": 3, "text": "Ошибка", "attachments": [{"id": "2"}]}])
        tracker.download_image = Mock(return_value=b"image")
        return tracker

    def test_images_keep_their_sources(self):
        tracker = self.tracker()
        describe = Mock(side_effect=["Пример интерфейса", TimeoutError()])
        result = tracker.context("CRM-1020", describe_image=describe)
        self.assertEqual(result["images"][0]["source"], "description")
        self.assertEqual(result["attachments_unavailable"][0]["comment_id"], "3")
        self.assertEqual(result["attachments_unavailable"][0]["reason"], "Модель не обработала изображение")
        describe.assert_any_call(b"image", "image/jpeg", "Ошибка", timeout=45)
        tracker.pages.assert_called_once_with("/issues/CRM-1020/comments", expand="attachments")

    def test_more_than_three_images_can_be_processed(self):
        tracker = self.tracker()
        tracker.get.side_effect = [
            ({"summary": "Задача"}, []),
            ([{"id": i, "name": f"{i}.jpg", "mimetype": "image/jpeg"} for i in range(5)], []),
        ]
        result = tracker.context("CRM-1020", describe_image=Mock(return_value="Скриншот"))
        self.assertEqual(len(result["images"]), 5)
        self.assertEqual(result["attachments_unavailable"], [])

    def test_remaining_budget_caps_timeouts_and_skips_later_images(self):
        tracker = self.tracker()
        describe = Mock(side_effect=TimeoutError())
        with patch("tracker.monotonic", side_effect=[0, 170, 175, 180, 180]):
            result = tracker.context("CRM-1020", describe_image=describe)
        self.assertEqual(tracker.download_image.call_args.kwargs["timeout"], 10)
        self.assertEqual(describe.call_args.kwargs["timeout"], 5)
        self.assertEqual(tracker.download_image.call_count, 1)
        self.assertEqual(describe.call_count, 1)
        self.assertEqual(
            [item["reason"] for item in result["attachments_unavailable"]],
            ["Истекло время обработки изображений"] * 2,
        )

    def test_disabled_images_are_not_downloaded_or_counted_as_missing(self):
        tracker = self.tracker(include_images=False)
        describe = Mock()
        result = tracker.context("CRM-1020", describe_image=describe)
        self.assertEqual(result["images"], [])
        self.assertEqual(result["attachments_unavailable"], [])
        tracker.download_image.assert_not_called()
        describe.assert_not_called()
