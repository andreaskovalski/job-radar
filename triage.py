"""Hand new ads to an LLM in small batches and check what comes back. No LLM calls in this script.

Usage:
  python triage.py batches    split untriaged inbox ads into state/triage/batch-NN.txt (10 paths each)
  python triage.py validate   check state/triage/batch-NN.jsonl, write inbox/<id>/status, print totals
"""
import json
import sys
from pathlib import Path

ROOT = Path.cwd()
INBOX, T = ROOT / "inbox", ROOT / "state" / "triage"
KEYS = {"id", "fit", "met", "missing", "red_flags", "reason"}
FITS = ("strong", "ok", "weak")
SIZE = 10


def done_ids():
    ids = set()
    for f in T.glob("batch-*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                ids.add(json.loads(line)["id"])
            except (ValueError, KeyError, TypeError):
                pass
    return ids


def batches():
    T.mkdir(parents=True, exist_ok=True)
    done = done_ids()
    todo = [d for d in sorted(INBOX.iterdir()) if (d / "ad.md").exists() and d.name not in done]
    start = len(list(T.glob("batch-*.txt")))
    for i in range(0, len(todo), SIZE):
        n = start + i // SIZE + 1
        paths = (f"inbox/{d.name}/ad.md" for d in todo[i:i + SIZE])
        (T / f"batch-{n:02d}.txt").write_text("\n".join(paths), encoding="utf-8")
        print(f"batch-{n:02d}")
    print(len(todo), "ads")


def validate():
    """Model output is untrusted: accept only complete lines about ads that were in the batch."""
    bad, rows = [], []
    for bf in sorted(T.glob("batch-*.txt")):
        want = {Path(p).parent.name for p in bf.read_text(encoding="utf-8").split()}
        jf = bf.with_suffix(".jsonl")
        got = {}
        if jf.exists():
            for line in jf.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    if not (KEYS <= r.keys() and r["fit"] in FITS and r["id"] in want):
                        raise ValueError("wrong shape")
                    got[r["id"]] = r
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    bad.append(f"{jf.name}: bad line ({type(e).__name__}) {line[:80]}")
        bad += [f"{bf.stem}: missing {m}" for m in sorted(want - got.keys())]
        for i, r in got.items():
            (INBOX / i / "status").write_text("skipped" if r["fit"] == "weak" else "triaged", encoding="utf-8")
            rows.append(r)
    print({k: sum(r["fit"] == k for r in rows) for k in FITS}, "problems:", len(bad))
    for b in bad[:30]:
        print(" ", b)
    return bad


if __name__ == "__main__":
    cmd = {"batches": batches, "validate": validate}.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if cmd is None:
        sys.exit(__doc__)
    sys.exit(1 if cmd() else 0)
