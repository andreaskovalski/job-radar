"""Hand new ads to an LLM in small batches and check what comes back. No LLM calls in this script.

Usage:
  python triage.py batches  [-c config.toml]   split untriaged inbox ads into state/triage/batch-NN.txt (10 paths each)
  python triage.py validate [-c config.toml]   check state/triage/batch-NN.jsonl, write inbox/<id>/status, print totals

Paths are resolved next to the config file, the same folder hunt.py writes to.
Model output is untrusted: only complete, well-typed lines about ads of that batch are accepted.
An ad whose line is missing or rejected goes into the next `batches` run again.
"""
import argparse
import json
import re
import sys
from pathlib import Path

KEYS = {"id", "fit", "met", "missing", "red_flags", "reason"}
FITS = ("strong", "ok", "weak")
SIZE = 10


def paths(config):
    root = config.resolve().parent
    return root / "inbox", root / "state" / "triage"


def check(r, want):
    """Raise ValueError unless r is a well-formed verdict about an ad of this batch."""
    if not isinstance(r, dict) or not KEYS <= r.keys():
        raise ValueError("missing keys")
    if r["id"] not in want:
        raise ValueError("id not in this batch")
    if r["fit"] not in FITS:
        raise ValueError(f"fit must be one of {FITS}")
    if not all(isinstance(r[k], list) and all(isinstance(x, str) for x in r[k]) for k in ("met", "missing", "red_flags")):
        raise ValueError("met / missing / red_flags must be lists of strings")
    if not isinstance(r["reason"], str) or len(r["reason"]) > 300:
        raise ValueError("reason must be a short string")


def accepted(t):
    """Verdicts that pass the checks, by ad id (a later batch wins)."""
    out, bad = {}, []
    for bf in sorted(t.glob("batch-[0-9]*.txt")):
        want = {Path(p).parent.name for p in bf.read_text(encoding="utf-8").split()}
        jf = bf.with_suffix(".jsonl")
        if not jf.exists():
            continue
        seen = set()
        for line in jf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("```"):
                continue
            try:
                r = json.loads(line)
                check(r, want)
                if r["id"] in seen:
                    raise ValueError("duplicate line for this ad")
                seen.add(r["id"])
                out[r["id"]] = r
            except (ValueError, TypeError) as e:
                bad.append(f"{jf.name}: rejected ({e}) {line[:80]}")
    return out, bad


def batches(inbox, t):
    if not inbox.exists():
        sys.exit(f"{inbox} not found: run hunt.py first")
    t.mkdir(parents=True, exist_ok=True)
    done, _ = accepted(t)
    todo = [d for d in sorted(inbox.iterdir()) if (d / "ad.md").exists() and d.name not in done]
    numbers = [int(m.group(1)) for f in t.glob("batch-*.txt") if (m := re.match(r"batch-(\d+)$", f.stem))]
    start = max(numbers, default=0)
    for i in range(0, len(todo), SIZE):
        n = start + i // SIZE + 1
        (t / f"batch-{n:02d}.txt").write_text("\n".join(f"inbox/{d.name}/ad.md" for d in todo[i:i + SIZE]),
                                               encoding="utf-8")
        print(f"batch-{n:02d}")
    print(len(todo), "ads")
    return []


def validate(inbox, t):
    rows, bad = accepted(t)
    asked = set()
    for bf in sorted(t.glob("batch-[0-9]*.txt")):
        asked |= {Path(p).parent.name for p in bf.read_text(encoding="utf-8").split()}
    for i, r in rows.items():
        if (inbox / i).is_dir():
            (inbox / i / "status").write_text("skipped" if r["fit"] == "weak" else "triaged", encoding="utf-8")
    missing = sorted(asked - rows.keys())
    print({k: sum(r["fit"] == k for r in rows.values()) for k in FITS},
          f"rejected lines: {len(bad)}, ads still without a verdict: {len(missing)} (run `batches` again)")
    for b in bad[:30]:
        print(" ", b)
    return bad + missing


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("batches", "validate"))
    ap.add_argument("-c", "--config", type=Path, default=Path("config.toml"))
    a = ap.parse_args()
    inbox, t = paths(a.config)
    problems = {"batches": batches, "validate": validate}[a.command](inbox, t)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
