# job-radar

Collects job ads from job boards, company careers pages and feeds, filters them with your own rules,
removes duplicates and saves each one as a small Markdown file. Collection and filtering use **no LLM and
no third-party packages**; a model is only needed for the optional triage step, on ads that already passed
the filter.

```
sources ──► filter (regex) ──► dedupe ──► inbox/<id>/ad.md ──► batches ──► LLM triage ──► validation
└────────────────────── hunt.py, no model ─────────────────┘   └──────────── triage.py ─────────────┘
```

## Sources

| Name | What it reads |
|---|---|
| `justjoin` | JustJoin.it: sitemap, then matching offer pages (schema.org `JobPosting`) |
| `solid` | Solid.jobs: sitemap, then matching offer pages |
| `ats` | Company boards on Greenhouse, Lever, Recruitee, Workable public APIs |
| `pages` | Any HTML careers page, described by a list URL and a link regex |
| `remoteok`, `remotive` | Public APIs |
| `wwr` | We Work Remotely RSS |
| `freehire` | FreeHire aggregator API |
| `hn` | Hacker News "Who is hiring?" |

## Quick start

Python 3.11 or newer.

```bash
cp config.example.toml config.toml    # then edit the patterns
python hunt.py --dry                  # fetch and count, write nothing
python hunt.py                        # write new ads to inbox/
```

Options: `--days N`, `--only remotive hn`, `-c path/to/config.toml`.

## Triage (optional)

```bash
python triage.py batches     # state/triage/batch-01.txt, batch-02.txt, ...
# give each batch to a cheap model with prompts/triage.md and your profile
python triage.py validate    # check the answers, mark each ad triaged or skipped
```

## Design notes

- **Cheap by construction.** Sitemap slugs are matched before any page is downloaded, so the model never
  sees irrelevant ads and most pages are never fetched.
- **Fault isolation.** A source or company that fails is reported; the run continues.
- **Untrusted input.** Ad text is marked as data in every saved file and in the prompt, and model output is
  validated line by line before it changes anything.
- **Polite.** One request at a time with a delay, a per-source page limit, and already-seen offers are
  skipped.

## Before you use it

This is a tool for a personal job search. Each source has its own terms of use and `robots.txt`: check them
before running, especially before any commercial use or republishing of the data. Some sources ask you to
link back when you show their ads; every saved file keeps the source name and URL. LinkedIn is deliberately
not supported.

HTML-based sources break when a site changes its markup.

## Tests

```bash
python -m unittest discover -s tests
```

## License

MIT
