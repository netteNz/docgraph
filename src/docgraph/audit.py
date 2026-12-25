"""Read-only wikilink diagnostics for indexed Markdown notes."""
import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

import frontmatter

from .links import build_wikilink_index, extract_wikilinks, is_attachment, resolve_wikilink, wiki_candidates


def audit(root: Path, db: Path) -> dict:
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        paths = {r[0] for r in conn.execute("SELECT path FROM docs WHERE bucket != 'code'")}
    index = build_wikilink_index(paths)
    issues = defaultdict(Counter)
    relative = set()
    total = resolved = 0
    for source in sorted(paths):
        body = frontmatter.loads((root / source).read_text(encoding="utf-8", errors="replace")).content
        for name in extract_wikilinks(body):
            total += 1
            if resolve_wikilink(name, index, source):
                resolved += 1
                if name.startswith(("./", "../")):
                    relative.add(name)
                continue
            matches = wiki_candidates(name, index, source)
            category = "ambiguous" if matches else "attachment" if is_attachment(name) else "missing"
            suggestions = matches or index.get(name.lower().removesuffix(".md").split("/")[-1], [])
            issues[category, name, tuple(suggestions)][source] += 1
    targets = [
        dict(category=kind, target=name, occurrences=sum(counts.values()), sources=dict(counts),
             potential_matches=list(matches))
        for (kind, name, matches), counts in sorted(issues.items())
    ]
    categories = Counter()
    for item in targets:
        categories[item["category"]] += item["occurrences"]
    return dict(notes=len(paths), references=total, resolved=resolved, relative_targets=len(relative),
                unresolved=total-resolved, distinct_targets=len({key[1] for key in issues}),
                categories=dict(categories), targets=targets)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("db", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    report = audit(args.root, args.db)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for target in report.pop("targets"):
            print(f"{target['category']} {target['target']} ({target['occurrences']})",
                  target["sources"], "potential matches", target["potential_matches"])
        print(report)
