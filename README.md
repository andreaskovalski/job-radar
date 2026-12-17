# job-radar

[![tests](https://github.com/andreaskovalski/job-radar/actions/workflows/tests.yml/badge.svg)](https://github.com/andreaskovalski/job-radar/actions/workflows/tests.yml)

Collects job ads from job boards, company careers pages and feeds, filters them with your own rules,
drops duplicates (also across boards) and saves each ad as a small Markdown file. Collection and filtering use
**no LLM and no third-party packages**. A model is needed only for the optional triage step, and only on ads
that already passed the filter, so the expensive part sees a fraction of the volume.

```
sources ──► filter (regex) ──► dedupe ──► inbox/<id>/ad.md ──► batches ──► LLM triage ──► validation
└────────────────────── hunt.py, no model ─────────────────┘   └──────────── triage.py ─────────────┘
```

## Sources

| Name | What it reads |
|---|---|
| `justjoin` | JustJoin.it: sitemap, then matching offer pages (schema.org `JobPosting`) |
| `solid` | Solid.jobs: sitemap, then matching offer pages |
| `ats` | Company boards on the public Greenhouse, Lever, Recruitee and Workable APIs |
| `pages` | Any HTML careers page, described by a list URL and a link regex |
| `remoteok`, `remotive` | Public APIs |
| `wwr` | We Work Remotely RSS |
| `freehire` | FreeHire aggregator API |
| `hn` | Hacker News "Who is hiring?" |

## Quick start

Python 3.11 or newer, nothing to install.

```bash
cp config.example.toml config.toml    # the example targets front-end roles; edit the patterns
python hunt.py --dry                  # fetch and count, write nothing
python hunt.py                        # write new ads to inbox/
```

Options: `--days N`, `--only remotive hn`, `-c path/to/config.toml`. Output goes next to the config file.

Example run with `config.example.toml` (December 2026, API and feed sources only):

```
$ python hunt.py --dry --only remoteok remotive wwr hn
remoteok: 100 fetched, 3 new, 0 already seen
remotive: 12 fetched, 2 new, 0 already seen
wwr: 451 fetched, 52 new, 0 already seen
hn: 49 fetched, 19 new, 0 already seen
```

"new" counts ads that passed the filter; with `--dry` nothing is written.

## Triage (optional)

```bash
python triage.py batches     # state/triage/batch-01.txt, batch-02.txt, ... (10 ads each)
# give each batch to a cheap model with prompts/triage.md and your profile
python triage.py validate    # check the answers, mark each ad triaged or skipped
```

The prompt asks for one JSON line per ad. `validate` accepts a line only if it has every field with the right
type, a known `fit` value and the id of an ad from that batch. Ads without an accepted verdict go into the
next `batches` run. Your profile goes to whichever model you choose, so pick one whose data terms you accept.

## Design notes

- **Cheap by construction.** For the sitemap boards, URL slugs are matched before any page is downloaded, so
  most offer pages are never fetched. API and feed sources are filtered right after the fetch, before anything
  is written or shown to a model.
- **Fault isolation.** A failing source, company or offer page is reported on stderr and skipped; the run
  continues. The seen-ads memory is saved atomically, also when a run is interrupted.
- **Dedupe.** The same ad is skipped on later runs (board + id), and the same company + title from a second
  board is skipped too.
- **Untrusted input.** Ad text is marked as data in every saved file and in the prompt, and model output is
  validated line by line before it changes anything. This limits what a hostile ad can do to a wrong label
  on that ad; it does not make prompt injection impossible, so use a model without access to anything else.
- **Polite.** `robots.txt` is honoured, requests go one at a time with a delay, 429 and 5xx answers are
  retried with backoff (respecting `Retry-After`), each source has a page cap, and the User-Agent names the
  project. Only http(s) URLs are fetched, and responses are capped at 5 MB.

## Before you use it

This is a tool for a personal job search. Each source has its own terms of use: read them before running,
and especially before any commercial use or republishing of the data. Some sources ask you to link back when
you show their ads; every saved file keeps the source name and URL. LinkedIn is deliberately not supported.

HTML-based sources (`solid`, `pages`) break when a site changes its markup; the Solid.jobs parser relies on
the Polish section headings of its offer pages.

## Tests

```bash
python -m unittest discover -s tests
```

Offline: no network, everything runs in a temporary folder.

## License

MIT
