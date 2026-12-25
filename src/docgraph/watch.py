"""Single-worker polling for local graph refreshes."""
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .code_refs import CODE_EXTENSIONS
from .discover import DEFAULT_EXCLUDES, discover
from .index import build


class Watcher:
    def __init__(self, root: Path, db: Path, include_all: bool, watch: bool = True):
        self.root = root.resolve()
        self.db = db
        self.include_all = include_all
        self.stop = threading.Event()
        stamp = db.stat().st_mtime if db.exists() else None
        self.status = dict(watching=watch, generation=0, rebuilding=False, error=None,
                           last_success=datetime.fromtimestamp(stamp, timezone.utc).isoformat()
                           if stamp is not None else None)
        self.previous = None
        self.due = None

    def snapshot(self):
        # One pruned traversal for all extensions. DirEntry caches Windows metadata.
        notes = None if self.include_all else {p for p, _ in discover(self.root, set())}
        extensions = tuple("." + ext for ext in CODE_EXTENSIONS)
        result = {}
        stack = [self.root]
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.name in DEFAULT_EXCLUDES or (self.include_all and entry.name.startswith(".")):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                        continue
                    name = os.path.normcase(entry.name)
                    if not name.endswith(extensions):
                        if not name.endswith(".md") or (notes is not None and Path(entry.path) not in notes):
                            continue
                    stat = entry.stat()
                    result[entry.path] = stat.st_mtime_ns, stat.st_size, stat.st_ino
        return result

    def poll(self, now: float):
        try:
            current = self.snapshot()
            if self.previous is None:
                self.due = now
            elif current != self.previous:
                self.due = now + 3
            self.previous = current
            if self.due is None or now < self.due:
                return
            self.status.update(rebuilding=True)
            build(self.root, self.db, include_all=self.include_all)
            self.status.update(generation=self.status["generation"] + 1, error=None,
                               last_success=datetime.now(timezone.utc).isoformat())
            self.due = None
        except Exception as exc:
            self.status.update(error=str(exc))
            self.due = now + 3
        finally:
            self.status.update(rebuilding=False)

    def run(self):
        while not self.stop.wait(2):
            self.poll(time.monotonic())
