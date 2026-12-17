"""Offline tests for the fixes: parsing edge cases, dedupe, state safety, network guards, triage validation."""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import hunt  # noqa: E402
import triage  # noqa: E402

CFG = {"filter": {"delay_seconds": 0}}


def make_ad(**kw):
    base = dict(board="test", id="1", title="Frontend developer", url="https://example.com/1", source="Test")
    return hunt.ad(**{**base, **kw})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = hunt.Context(CFG, self.root, days=30)

    def run_sources(self, mapping, names=None):
        with mock.patch.dict(hunt.SOURCES, mapping):
            return hunt.run(self.ctx, names or list(mapping))


class ParsingTest(unittest.TestCase):
    def test_slug_transliterates_polish_and_symbols(self):
        self.assertEqual(hunt.slug("Programista Zażółć"), "programista-zazolc")
        self.assertEqual(hunt.slug("Łódź C++ Dev"), "lodz-cpp-dev")
        self.assertNotEqual(hunt.slug("C# Dev"), hunt.slug("C++ Dev"))

    def test_iso_date_ignores_unknown_formats(self):
        self.assertEqual(hunt.iso_date("2026-12-20T00:00:00Z"), "2026-12-20")
        self.assertEqual(hunt.iso_date("20/12/2026"), "")
        self.assertEqual(hunt.iso_date(None), "")

    def test_job_posting_inside_graph_or_list(self):
        block = '<script type="application/ld+json">{}</script>'
        graph = {"@graph": [{"@type": "Organization"}, {"@type": "JobPosting", "title": "G"}]}
        self.assertEqual(hunt.job_posting(block.format(json.dumps(graph)))["title"], "G")
        listed = [{"@type": "JobPosting", "title": "L"}]
        self.assertEqual(hunt.job_posting(block.format(json.dumps(listed)))["title"], "L")

    def test_meta_tag_in_either_attribute_order(self):
        self.assertEqual(hunt.meta_tag('<meta property="og:title" content="A &amp; B">', "og:title"), "A & B")
        self.assertEqual(hunt.meta_tag('<meta content="C" property="og:title">', "og:title"), "C")

    def test_solid_offer_id_ignores_non_offer_urls(self):
        self.assertEqual(hunt.solid_offer_id("https://solid.jobs/offer/40472/senior-angular"), "40472")
        self.assertIsNone(hunt.solid_offer_id("https://solid.jobs/about"))

    def test_expired_justjoin_offer_is_skipped_but_missing_date_is_not(self):
        page = '<script type="application/ld+json">{}</script>'
        oid = lambda u: "x"
        old = page.format(json.dumps({"@type": "JobPosting", "title": "T", "validThrough": "2000-01-01"}))
        nodate = page.format(json.dumps({"@type": "JobPosting", "title": "T"}))
        self.assertIsNone(hunt.parse_justjoin("u", old, oid))
        self.assertEqual(hunt.parse_justjoin("u", nodate, oid)["title"], "T")


class NetworkGuardTest(unittest.TestCase):
    def test_non_http_urls_are_refused(self):
        with self.assertRaises(ValueError):
            hunt.get("file:///etc/passwd")

    def test_robots_disallow_blocks_the_fetch(self):
        with mock.patch.object(hunt, "allowed", return_value=False):
            with self.assertRaises(hunt.Blocked):
                hunt.get("https://example.com/private")

    def test_429_is_retried(self):
        calls = []

        class Answer(io.BytesIO):
            headers = {}

            def geturl(self):
                return "https://example.com/x"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "0"}, None)
            return Answer(b"ok")

        with mock.patch.object(hunt, "allowed", return_value=True), \
                mock.patch.object(hunt.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(hunt.time, "sleep"):
            self.assertEqual(hunt.get("https://example.com/x"), "ok")
        self.assertEqual(len(calls), 2)


class DedupeAndStateTest(Base):
    def test_same_title_from_two_ads_gets_two_folders(self):
        self.run_sources({"remoteok": lambda ctx: iter([make_ad(id="1", company="Acme"),
                                                        make_ad(id="2", company="Other")])})
        self.assertEqual(len(list(self.ctx.inbox.iterdir())), 2)

    def test_same_company_and_title_on_two_boards_is_written_once(self):
        lines = self.run_sources({"remoteok": lambda ctx: iter([make_ad(board="remoteok", company="Acme")]),
                                  "remotive": lambda ctx: iter([make_ad(board="remotive", id="9", company="ACME")])})
        self.assertIn("1 new", lines[0])
        self.assertIn("0 new, 1 already seen", lines[1])

    def test_seen_is_saved_even_when_the_run_is_interrupted(self):
        def interrupted(ctx):
            yield make_ad()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.run_sources({"remoteok": interrupted})
        self.assertIn("test:1", json.loads((self.ctx.state / "seen.json").read_text(encoding="utf-8")))

    def test_one_bad_offer_page_does_not_stop_the_source(self):
        pages = {"https://x/1": "boom", "https://x/2": '<script type="application/ld+json">'
                 + json.dumps({"@type": "JobPosting", "title": "Frontend"}) + "</script>"}

        def fake_get(u):
            if pages[u] == "boom":
                raise OSError("timeout")
            return pages[u]

        with mock.patch.object(hunt, "candidates", return_value=list(pages)), \
                mock.patch.object(hunt, "get", fake_get), mock.patch("sys.stderr", io.StringIO()):
            got = list(hunt.fetch_justjoin(self.ctx))
        self.assertEqual([a["title"] for a in got], ["Frontend"])


class TriageTest(Base):
    def setUp(self):
        super().setUp()
        for name in ("ad-a", "ad-b"):
            (self.root / "inbox" / name).mkdir(parents=True)
            (self.root / "inbox" / name / "ad.md").write_text("# ad", encoding="utf-8")
        self.inbox, self.t = triage.paths(self.root / "config.toml")

    def verdict(self, **kw):
        base = {"id": "ad-a", "fit": "ok", "met": [], "missing": [], "red_flags": [], "reason": "r"}
        return json.dumps({**base, **kw})

    def test_rejected_and_missing_ads_are_batched_again_with_new_numbers(self):
        with mock.patch("sys.stdout", io.StringIO()):
            triage.batches(self.inbox, self.t)
            (self.t / "batch-01.jsonl").write_text(
                "```json\n" + self.verdict() + "\n" + self.verdict(id="ad-b", met="not a list") + "\n```",
                encoding="utf-8")
            problems = triage.validate(self.inbox, self.t)
            triage.batches(self.inbox, self.t)
        self.assertTrue(problems)
        self.assertEqual((self.inbox / "ad-a" / "status").read_text(encoding="utf-8"), "triaged")
        self.assertEqual((self.t / "batch-02.txt").read_text(encoding="utf-8"), "inbox/ad-b/ad.md")

    def test_ids_outside_the_batch_are_rejected(self):
        with mock.patch("sys.stdout", io.StringIO()):
            triage.batches(self.inbox, self.t)
            (self.t / "batch-01.jsonl").write_text(self.verdict(id="../../etc"), encoding="utf-8")
            _, bad = triage.accepted(self.t)
        self.assertTrue(any("not in this batch" in b for b in bad))


if __name__ == "__main__":
    unittest.main()
