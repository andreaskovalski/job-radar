"""Fixture tests for every source parser: get() is replaced by canned answers, no network."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hunt  # noqa: E402


class SourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = {"filter": {"delay_seconds": 0}}
        self.ctx = hunt.Context(self.cfg, Path(tmp.name), days=30)

    def fetch(self, source, answers):
        """Run one source with get() answering from a {url-substring: body} map."""
        def fake_get(url):
            for key, body in answers.items():
                if key in url:
                    return body if isinstance(body, str) else json.dumps(body)
            raise OSError(f"unexpected URL {url}")

        with mock.patch.object(hunt, "get", fake_get), mock.patch("sys.stderr", io.StringIO()):
            return list(hunt.SOURCES[source](self.ctx))


class ApiSourcesTest(SourceTest):
    def test_remoteok_skips_terms_entry_and_handles_partial_salary(self):
        ads = self.fetch("remoteok", {"remoteok.com/api": [
            {"legal": "terms of use"},
            {"id": 1, "position": "Frontend Engineer", "company": "Acme", "salary_max": 90000,
             "date": "2026-12-15T10:00:00+00:00", "tags": ["react"], "description": "<p>Hi</p>"},
            {"id": 2, "position": "Angular Dev", "salary_min": 50000},
        ]})
        self.assertEqual([a["id"] for a in ads], ["1", "2"])
        self.assertEqual(ads[0]["salary"], "$?-90000")
        self.assertEqual(ads[0]["posted"], "2026-12-15")
        self.assertEqual(ads[1]["salary"], "from $50000")

    def test_remotive(self):
        ads = self.fetch("remotive", {"remotive.com": {"jobs": [
            {"id": 7, "title": "UI Engineer", "url": "https://r/7", "company_name": " Beta ",
             "candidate_required_location": "Europe", "publication_date": "2026-12-14T08:00:00"}]}})
        self.assertEqual((ads[0]["company"], ads[0]["location"], ads[0]["posted"]), ("Beta", "Europe", "2026-12-14"))

    def test_wwr_rss(self):
        self.cfg["wwr"] = {"categories": ["front-end"]}
        rss = """<rss><channel><item><title>Acme: Senior Angular Developer</title>
        <link>https://wwr/1</link><guid>wwr-1</guid><pubDate>Mon, 14 Dec 2026 10:00:00 +0000</pubDate>
        <region>Anywhere</region><description>&lt;p&gt;Remote&lt;/p&gt;</description></item></channel></rss>"""
        ads = self.fetch("wwr", {"weworkremotely.com": rss})
        self.assertEqual((ads[0]["company"], ads[0]["title"], ads[0]["posted"]),
                         ("Acme", "Senior Angular Developer", "2026-12-14"))

    def test_hn_keeps_remote_posts_in_region(self):
        self.cfg["hn"] = {"region": "europe"}
        ads = self.fetch("hn", {
            "search_by_date": {"hits": [{"objectID": "42", "title": "Ask HN: Who is hiring? (December 2026)"}]},
            "items/42": {"children": [
                {"id": 1, "text": "Acme | Frontend | REMOTE (Europe)<p>Angular", "created_at": "2026-12-01T00:00:00Z"},
                {"id": 2, "text": "Beta | Backend | Onsite NYC"},
                {"id": 3, "text": "Gamma | Frontend | Remote US only"}]}})
        self.assertEqual([a["id"] for a in ads], ["1"])
        self.assertEqual(ads[0]["company"], "Acme")

    def test_hn_without_thread_yields_nothing(self):
        self.assertEqual(self.fetch("hn", {"search_by_date": {"hits": []}}), [])

    def test_freehire_encodes_query_and_dedupes(self):
        self.cfg["freehire"] = {"queries": ["c++ dev"], "filters": ["work_mode=remote"], "skip_sources": ["linkedin"]}
        seen_urls = []
        rows = {"data": [
            {"public_slug": "a", "title": "Frontend", "company": "Acme", "source": "x"},
            {"public_slug": "b", "title": "Frontend", "company": "ACME", "source": "y"},  # same ad, other source
            {"public_slug": "c", "title": "Angular", "company": "Beta", "source": "linkedin"}]}

        def fake_get(url):
            seen_urls.append(url)
            return json.dumps(rows if "/search?" in url else {"data": {"description": "full text"}})

        with mock.patch.object(hunt, "get", fake_get):
            ads = list(hunt.fetch_freehire(self.ctx))
        self.assertEqual([a["id"] for a in ads], ["a"])
        self.assertIn("q=c%2B%2B+dev", seen_urls[0])
        self.assertIn("work_mode=remote", seen_urls[0])
        self.assertEqual(ads[0]["body"], "full text")


class AtsTest(SourceTest):
    def fetch_ats(self, kind, payload):
        self.cfg["ats"] = [{"kind": kind, "account": "acme", "company": "Acme"}]
        return self.fetch("ats", {"": payload})

    def test_greenhouse(self):
        ads = self.fetch_ats("greenhouse", {"jobs": [{"id": 5, "title": "FE", "absolute_url": "https://g/5",
                                                      "location": {"name": "Warsaw"}, "first_published": "2026-12-10T00:00:00Z",
                                                      "content": "&lt;p&gt;Angular&lt;/p&gt;"}]})
        self.assertEqual((ads[0]["id"], ads[0]["location"], ads[0]["body"]), ("greenhouse-acme-5", "Warsaw", "Angular"))

    def test_lever_date_is_utc(self):
        # 2026-12-10 23:30 UTC is already 2026-12-11 in Warsaw; the UTC date must win.
        # The local zone is switched where the OS allows it (Linux CI), so a local-time bug would show there.
        if hasattr(time, "tzset"):
            old = os.environ.get("TZ")
            os.environ["TZ"] = "Europe/Warsaw"
            time.tzset()

            def restore():
                if old is None:
                    os.environ.pop("TZ", None)
                else:
                    os.environ["TZ"] = old
                time.tzset()
            self.addCleanup(restore)
        ads = self.fetch_ats("lever", [{"id": "x", "text": "FE", "hostedUrl": "https://l/x",
                                        "createdAt": 1796945400000, "descriptionPlain": "React"}])
        self.assertEqual(ads[0]["posted"], "2026-12-10")

    def test_recruitee_and_workable(self):
        r = self.fetch_ats("recruitee", {"offers": [{"id": 1, "title": "FE", "careers_url": "https://r/1",
                                                     "description": "A", "requirements": "B"}]})
        self.assertEqual(r[0]["body"], "A B")
        w = self.fetch_ats("workable", {"jobs": [{"shortcode": "S1", "title": "FE", "url": "https://w/1",
                                                  "city": "Krakow", "country": "Poland"}]})
        self.assertEqual(w[0]["location"], "Krakow, Poland")

    def test_broken_company_does_not_stop_the_others(self):
        self.cfg["ats"] = [{"kind": "lever", "account": "down", "company": "Down"},
                           {"kind": "lever", "account": "up", "company": "Up"}]
        ads = self.fetch("ats", {"postings/down": "not json",
                                 "postings/up": [{"id": "1", "text": "FE", "hostedUrl": "https://l/1"}]})
        self.assertEqual([a["company"] for a in ads], ["Up"])


class PagesTest(SourceTest):
    def test_list_page_links_and_detail_title(self):
        self.cfg["pages"] = [{"company": "Acme", "list_urls": ["https://acme/careers/"],
                              "link_regex": r'href="(/jobs/[a-z-]+/)"', "base": "https://acme"}]
        ads = self.fetch("pages", {
            "careers/": '<a href="/jobs/frontend-dev/">x</a><a href="/jobs/frontend-dev/">dup</a>',
            "jobs/frontend-dev": "<h1>Frontend Developer</h1><p>Angular</p>"})
        self.assertEqual(len(ads), 1)
        self.assertEqual((ads[0]["id"], ads[0]["title"]), ("Acme-frontend-dev", "Frontend Developer"))


if __name__ == "__main__":
    unittest.main()
