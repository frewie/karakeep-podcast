import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import podcaster


class PollerRetryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        data = Path(directory.name)
        self.state_file = data / "state.json"
        self.state_file.write_text(json.dumps({"bookmark": {"attempts": 2}}))
        for mock in (
            patch.object(podcaster, "DATA", str(data)),
            patch.object(podcaster, "STATE_FILE", str(self.state_file)),
            patch.object(podcaster, "PUBLIC_URL", "https://example.org"),
            patch.object(podcaster, "MIN_FREE_GB", 0),
            patch.object(podcaster, "load_env", return_value={"FEED_TOKEN": "test", "KARAKEEP_API_KEY": "test"}),
            patch.object(podcaster, "candidates", return_value=[{"id": "bookmark"}]),
            patch.object(podcaster, "tts_available", return_value=True),
            patch.object(podcaster, "api"),
            patch.object(sys, "argv", ["podcaster.py"]),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def entry(self):
        return json.loads(self.state_file.read_text())["bookmark"]

    def test_interruption_does_not_consume_last_attempt(self):
        with patch.object(podcaster, "article_text", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                podcaster.main()
        self.assertEqual(self.entry()["attempts"], 2)

    def test_a_real_failure_consumes_last_attempt_and_records_retry_time(self):
        with patch.object(podcaster, "article_text", side_effect=RuntimeError("render failed")):
            podcaster.main()
        entry = self.entry()
        self.assertEqual(entry["attempts"], 3)
        self.assertEqual(entry["status"], "failed")
        self.assertIn("failed_at", entry)

    def test_old_interrupted_entry_without_failure_timestamp_is_still_eligible(self):
        self.state_file.write_text(json.dumps({"bookmark": {"attempts": 3}}))
        with patch.object(podcaster, "article_text", side_effect=KeyboardInterrupt) as prepare:
            with self.assertRaises(KeyboardInterrupt):
                podcaster.main()
        prepare.assert_called_once()
        self.assertEqual(self.entry()["attempts"], 3)


class ArticleTextTest(unittest.TestCase):
    def test_short_model_answer_does_not_replace_a_readable_article(self):
        source = "Das ist ein gut lesbarer Text mit vollständigen Sätzen. " * 58
        bookmark = {"content": {"type": "link", "htmlContent": f"<p>{source}</p>"}}
        partial = "TITEL: Test\n\n" + "Das ist ein viel zu kurzer Text. " * 5
        with patch.object(podcaster, "LLM_MODELS", ["test-model"]):
            with patch.object(podcaster, "model_call", return_value=partial):
                result = podcaster.article_text(bookmark)
        self.assertIsNotNone(result)
        self.assertEqual(result["polished"], 0)
        self.assertGreater(result["words"], 500)
