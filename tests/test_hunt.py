"""Offline tests: no network, everything goes to a temporary folder."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hunt  # noqa: E402

CFG = {"filter": {"keep_title": "python", "keep_body": r"\bdjango\b", "exclude_text": "on-site only",
                  "bad_location": "usa only", "delay_seconds": 0, "max_chars": 20}}


def make_ad(**kw):
    base = dict(board="test", id="1", title="Python developer", url="https://example.com/1", source="Test")
    return hunt.ad(**{**base, **kw})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = hunt.Context(CFG, Path(tmp.name), days=30)


class FilterTest(Base):
    def test_title_or_body_match_keeps_the_ad(self):
        self.assertTrue(hunt.wanted(self.ctx, make_ad()))
        self.assertTrue(hunt.wanted(self.ctx, make_ad(title="Engineer", body="We use Django.")))
        self.assertFalse(hunt.wanted(self.ctx, make_ad(title="Engineer", body="We use Rails.")))

    def test_exclusions_win_over_matches(self):
        self.assertFalse(hunt.wanted(self.ctx, make_ad(body="on-site only")))
        self.assertFalse(hunt.wanted(self.ctx, make_ad(location="USA only")))
        self.assertFalse(hunt.wanted(self.ctx, make_ad(posted="2000-01-01")))


class TextTest(unittest.TestCase):
    def test_html_becomes_lines_without_scripts(self):
        self.assertEqual(hunt.text("<p>A &amp; B</p><script>x()</script><li>C</li>"), "A & B\n C")


class RunTest(Base):
    def run_source(self, *ads, dry=False):
        with mock.patch.dict(hunt.SOURCES, {"remoteok": lambda ctx: iter(ads)}):
            return hunt.run(self.ctx, ["remoteok"], dry)

    def test_second_run_does_not_repeat_an_ad(self):
        self.assertIn("1 new", self.run_source(make_ad())[0])
        self.assertIn("0 new, 1 already seen", self.run_source(make_ad())[0])
        self.assertEqual(len(list(self.ctx.inbox.iterdir())), 1)

    def test_long_description_is_trimmed(self):
        self.run_source(make_ad(body="word " * 50))
        written = next(self.ctx.inbox.iterdir()).joinpath("ad.md").read_text(encoding="utf-8")
        self.assertIn("[...trimmed]", written)

    def test_dry_run_writes_nothing(self):
        self.run_source(make_ad(), dry=True)
        self.assertFalse(self.ctx.inbox.exists())
        self.assertFalse(self.ctx.state.exists())

    def test_broken_source_is_reported_and_the_rest_still_run(self):
        def boom(ctx):
            raise OSError("down")
            yield

        with mock.patch.dict(hunt.SOURCES, {"remoteok": boom, "remotive": lambda ctx: iter([make_ad()])}):
            lines = hunt.run(self.ctx, ["remoteok", "remotive"])
        self.assertIn("ERROR OSError", lines[0])
        self.assertIn("1 new", lines[1])


class JobPostingTest(unittest.TestCase):
    def test_picks_the_job_posting_block(self):
        block = '<script type="application/ld+json">{}</script>'
        page = block.format("not json") + block.format(json.dumps({"@type": "Other"})) \
            + block.format(json.dumps({"@type": "JobPosting", "title": "T"}))
        self.assertEqual(hunt.job_posting(page)["title"], "T")


if __name__ == "__main__":
    unittest.main()
