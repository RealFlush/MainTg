import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import publish_tg


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "facts.sqlite"
        self.image = self.root / "card.jpg"
        self.image.write_bytes(b"jpeg")
        self.patches = [patch.object(publish_tg.generator, "DB_PATH", self.db)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        publish_tg.init_publication_db()
        with sqlite3.connect(self.db) as conn:
            conn.execute("""
                INSERT INTO posts
                (title, body, image_path, status, created_at, sources_json, quality_status, review_path)
                VALUES (?, ?, ?, 'needs_review', '2026-12-23T00:00:00+00:00', ?, 'source_backed_ai_review', '')
            """, (
                "Проверочный заголовок", "Текст факта " * 60, str(self.image),
                '[{"domain":"example.com","url":"https://example.com/fact"}]',
            ))

    def test_caption_contains_sources_and_respects_telegram_limit(self):
        post = {
            "title": "<Факт & заголовок>",
            "body": "Очень длинный текст " * 100,
            "sources": [{"domain": "example.com", "url": "https://example.com/a?x=1&y=2"}],
        }
        caption = publish_tg.build_caption(post)
        self.assertIn("&lt;Факт &amp; заголовок&gt;", caption)
        self.assertIn("example.com", caption)
        self.assertLessEqual(publish_tg._visible_caption_length(caption), 1024)

    def test_success_is_persisted_and_second_attempt_is_skipped(self):
        with patch.object(publish_tg, "send_photo", return_value=9876) as send:
            first = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
            second = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
        self.assertEqual(first, (1, 0))
        self.assertEqual(second, (0, 1))
        send.assert_called_once()
        with sqlite3.connect(self.db) as conn:
            state = conn.execute("SELECT state, message_id FROM telegram_publications WHERE post_id=1").fetchone()
            post_status = conn.execute("SELECT status, quality_status FROM posts WHERE id=1").fetchone()
        self.assertEqual(state, ("published", 9876))
        self.assertEqual(post_status, ("published", "automated_checks_passed"))

    def test_timeout_is_marked_uncertain_and_never_retried_automatically(self):
        with patch.object(publish_tg, "send_photo", side_effect=httpx.ReadTimeout("timeout")) as send:
            first = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
            second = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
        self.assertEqual(first, (0, 0))
        self.assertEqual(second, (0, 1))
        send.assert_called_once()
        with sqlite3.connect(self.db) as conn:
            state = conn.execute("SELECT state FROM telegram_publications WHERE post_id=1").fetchone()[0]
        self.assertEqual(state, "uncertain")

    def test_failed_publication_requires_explicit_retry(self):
        with patch.object(publish_tg, "send_photo", side_effect=RuntimeError("bad request")) as send:
            first = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
            second = publish_tg.publish_paths([self.image], token="token", chat_id="@channel")
            third = publish_tg.publish_paths([self.image], token="token", chat_id="@channel", retry_failed=True)
        self.assertEqual(first, (0, 0))
        self.assertEqual(second, (0, 1))
        self.assertEqual(third, (0, 0))
        self.assertEqual(send.call_count, 2)

    def test_retry_command_selects_only_definite_failures(self):
        publish_tg._set_publication(1, "failed", error="forbidden")
        self.assertEqual(publish_tg.failed_image_paths(), [self.image])
        publish_tg._set_publication(1, "uncertain", error="timeout")
        self.assertEqual(publish_tg.failed_image_paths(), [])

    def test_missing_credentials_fail_before_publishing(self):
        with self.assertRaisesRegex(ValueError, "TELEGRAM_BOT_TOKEN"):
            publish_tg.publish_paths([self.image], token="", chat_id="")


if __name__ == "__main__":
    unittest.main()
