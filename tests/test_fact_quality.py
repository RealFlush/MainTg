import unittest

from fact_quality import (
    extract_grounding_sources,
    extract_search_entry_point,
    extract_search_queries,
    find_near_duplicate,
    has_grounding_support,
    has_independent_sources,
    normalize_text,
    similarity_score,
)


class TextSimilarityTests(unittest.TestCase):
    def test_normalizes_case_punctuation_and_unicode(self):
        self.assertEqual(normalize_text("  ПРИВЕТ,   Мир! "), "привет мир")

    def test_identical_text_has_full_similarity(self):
        self.assertEqual(similarity_score("Факт о космосе", "ФАКТ О КОСМОСЕ!"), 1.0)

    def test_rewritten_title_is_detected_by_body(self):
        original = {
            "id": 12,
            "title": "Почему у осьминога три сердца",
            "body": "У осьминога три сердца. Два перекачивают кровь через жабры, а третье снабжает остальные органы.",
        }
        candidate = {
            "title": "Удивительная система кровообращения осьминога",
            "body": "У осьминога три сердца: два направляют кровь к жабрам, третье обеспечивает кровью тело и органы.",
        }
        duplicate = find_near_duplicate(candidate, [original], threshold=0.45)
        self.assertIsNotNone(duplicate)
        self.assertEqual(duplicate["id"], 12)

    def test_unrelated_fact_is_not_flagged(self):
        candidate = {"title": "Как растут кристаллы", "body": "Минералы формируют кристаллическую решётку."}
        existing = [{"id": 1, "title": "Миграция птиц", "body": "Некоторые птицы ежегодно преодолевают тысячи километров."}]
        self.assertIsNone(find_near_duplicate(candidate, existing))


class GroundingTests(unittest.TestCase):
    def setUp(self):
        self.response = {
            "candidates": [{
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Google Search", "uri": "https://www.google.com/search?q=topic"}},
                        {"web": {"title": "NASA", "uri": "https://www.nasa.gov/article?id=1"}},
                        {"web": {"title": "ESA", "uri": "https://www.esa.int/article"}},
                        {"web": {"title": "Duplicate URL", "uri": "https://www.nasa.gov/article?id=2"}},
                        {"web": {"title": "Unsafe scheme", "uri": "javascript:alert(1)"}},
                    ],
                    "searchEntryPoint": {"renderedContent": "<div>Google search suggestions</div>"},
                    "webSearchQueries": ["test query one", "test query two"],
                    "groundingSupports": [
                        {"groundingChunkIndices": [0, 1, 2, 3]}
                    ],
                }
            }]
        }

    def test_extracts_unique_http_sources(self):
        sources = extract_grounding_sources(self.response)
        self.assertEqual(len(sources), 2)
        self.assertEqual({source["domain"] for source in sources}, {"www.nasa.gov", "www.esa.int"})

    def test_extracts_google_search_suggestions_and_queries(self):
        self.assertIn("Google search suggestions", extract_search_entry_point(self.response))
        self.assertEqual(extract_search_queries(self.response), ["test query one", "test query two"])

    def test_requires_grounding_support(self):
        self.assertTrue(has_grounding_support(self.response))
        self.assertFalse(has_grounding_support({"candidates": [{"groundingMetadata": {"groundingChunks": []}}]}))

    def test_requires_independent_domains(self):
        self.assertTrue(has_independent_sources([
            {"domain": "www.nasa.gov"}, {"domain": "esa.int"}
        ]))
        self.assertFalse(has_independent_sources([
            {"domain": "www.nasa.gov"}, {"domain": "nasa.gov"}
        ]))


if __name__ == "__main__":
    unittest.main()
