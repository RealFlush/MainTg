import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "main_tg_v2.py"
spec = importlib.util.spec_from_file_location("main_tg_v2", MODULE_PATH)
main_tg_v2 = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(main_tg_v2)


class JsonParsingTests(unittest.TestCase):
    def test_removes_json_markdown_fence(self):
        raw = ' ```json\n{"title": "Тест"}\n``` '
        self.assertEqual(main_tg_v2.clean_json_text(raw), '{"title": "Тест"}')

    def test_removes_bom(self):
        self.assertEqual(main_tg_v2.clean_json_text('\ufeff{"ok": true}'), '{"ok": true}')


class GeminiResponseTests(unittest.TestCase):
    def test_extracts_candidate_text(self):
        data = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"ok": true}'}]}}]}
        self.assertEqual(main_tg_v2.extract_candidate_text(data), '{"ok": true}')

    def test_rejects_blocked_prompt(self):
        with self.assertRaisesRegex(ValueError, "заблокирован"):
            main_tg_v2.extract_candidate_text({"promptFeedback": {"blockReason": "SAFETY"}})

    def test_rejects_empty_candidates(self):
        with self.assertRaisesRegex(ValueError, "не вернул candidates"):
            main_tg_v2.extract_candidate_text({"candidates": []})


class FactValidationTests(unittest.TestCase):
    def setUp(self):
        self.valid_fact = {
            "title": "Необычный научный факт",
            "body": "А" * 500,
            "top_label": "НАУКА",
            "bottom_label": "ИНТЕРЕСНЫЙ ФАКТ",
            "card_highlight": "НЕОЖИДАННОЕ ОТКРЫТИЕ",
        }

    def test_accepts_valid_fact(self):
        result = main_tg_v2.validate_fact(self.valid_fact)
        self.assertEqual(len(result["body"]), 500)
        self.assertEqual(result["title"], self.valid_fact["title"])

    def test_rejects_short_body(self):
        fact = dict(self.valid_fact, body="Слишком коротко")
        with self.assertRaisesRegex(ValueError, "слишком короткий"):
            main_tg_v2.validate_fact(fact)

    def test_rejects_title_with_too_many_words(self):
        fact = dict(self.valid_fact, title="Это очень длинный заголовок с большим количеством лишних слов")
        with self.assertRaisesRegex(ValueError, "не более 7 слов"):
            main_tg_v2.validate_fact(fact)

    def test_rejects_non_string_body(self):
        fact = dict(self.valid_fact, body=123)
        with self.assertRaisesRegex(ValueError, "должно быть строкой"):
            main_tg_v2.validate_fact(fact)

    def test_fills_missing_labels(self):
        fact = dict(self.valid_fact)
        fact.pop("top_label")
        fact.pop("bottom_label")
        result = main_tg_v2.validate_fact(fact)
        self.assertTrue(result["top_label"])
        self.assertTrue(result["bottom_label"])


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "test.sqlite"
        self.out_dir = Path(self.temp_dir.name) / "cards"
        self.fact = {
            "title": "Проверочный факт",
            "body": "А" * 500,
            "top_label": "ТЕСТ",
            "bottom_label": "ПРОВЕРКА",
            "card_highlight": "ТЕСТОВАЯ ФРАЗА",
            "_raw_text": "{}",
        }

    def test_saves_post_with_database_generated_id(self):
        def fake_render(path, *args, **kwargs):
            path.write_bytes(b"fake-image")

        with patch.object(main_tg_v2, "DB_PATH", self.db_path), \
             patch.object(main_tg_v2, "OUT_DIR", self.out_dir), \
             patch.object(main_tg_v2, "generate_fact", return_value=self.fact), \
             patch.object(main_tg_v2, "render_card", side_effect=fake_render):
            created = main_tg_v2.run_batch("тест", 1, "aurora")

        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].is_file())
        review_path = created[0].with_suffix(".review.html")
        self.assertTrue(review_path.is_file())
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, image_path, status, sources_json, quality_status, review_path FROM posts"
            ).fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], str(created[0]))
        self.assertEqual(row[2], "needs_review")
        self.assertEqual(row[3], "[]")
        self.assertEqual(row[4], "needs_review")
        self.assertEqual(row[5], str(review_path))

    def test_review_page_escapes_fact_text_and_renders_search_suggestions(self):
        path = self.out_dir / "review.html"
        fact = {
            "title": "<опасный заголовок>",
            "body": "Текст & проверка",
            "_search_queries": ["проверочный запрос"],
            "_search_entry_point_html": "<div>Google Search suggestions</div>",
        }
        sources = [{
            "title": "Источник & публикация",
            "url": "https://example.com/article?a=1&b=2",
            "domain": "example.com",
        }]
        main_tg_v2.write_review_page(path, fact, sources)
        content = path.read_text(encoding="utf-8")
        self.assertIn("&lt;опасный заголовок&gt;", content)
        self.assertIn("Google Search suggestions", content)
        self.assertIn("проверочный запрос", content)
        self.assertIn("a=1&amp;b=2", content)

    def test_rolls_back_post_if_image_render_fails(self):
        with patch.object(main_tg_v2, "DB_PATH", self.db_path), \
             patch.object(main_tg_v2, "OUT_DIR", self.out_dir), \
             patch.object(main_tg_v2, "generate_fact", return_value=self.fact), \
             patch.object(main_tg_v2, "render_card", side_effect=RuntimeError("render failed")):
            created = main_tg_v2.run_batch("тест", 1, "aurora")

        self.assertEqual(created, [])
        with sqlite3.connect(self.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertFalse(self.out_dir.exists() and list(self.out_dir.iterdir()))

    def test_migrates_existing_database_without_losing_posts(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    top_label TEXT,
                    bottom_label TEXT,
                    highlight TEXT,
                    theme_name TEXT,
                    raw_json TEXT,
                    image_path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'draft_local',
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute(
                """INSERT INTO posts (title, body, image_path, created_at)
                   VALUES ('Старый факт', 'Текст', 'old.jpg', '2026-01-01T00:00:00+00:00')"""
            )

        with patch.object(main_tg_v2, "DB_PATH", self.db_path):
            main_tg_v2.init_db()

        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT title, sources_json, quality_status, review_path FROM posts"
            ).fetchone()
        self.assertEqual(row, ("Старый факт", "[]", "needs_review", ""))

    def test_rejects_excessive_batch_size(self):
        with self.assertRaisesRegex(ValueError, "от 1 до"):
            main_tg_v2.run_batch("тест", main_tg_v2.MAX_BATCH_COUNT + 1, "aurora")


if __name__ == "__main__":
    unittest.main()
