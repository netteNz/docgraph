import sqlite3

from docgraph import index
from docgraph.audit import audit
from docgraph.links import build_wikilink_index, resolve_wikilink
from docgraph.watch import Watcher


def test_relative_and_boundaries():
    idx = build_wikilink_index({"notapi/Guide.md", "Guide.md"})
    assert resolve_wikilink("api/Guide", idx) is None
    assert resolve_wikilink("./GUIDE", idx, "notapi/source.md") == "notapi/Guide.md"
    assert resolve_wikilink("../Guide", idx, "a/source.md") == "Guide.md"
    assert resolve_wikilink("../../Guide", idx, "a/source.md") is None


def test_audit(tmp_path):
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "Guide.md").write_text(folder)
    (tmp_path / "home.md").write_text("[[Guide]] [[lost]] [[lost]] [[image.png]]")
    db = tmp_path / "graph.db"
    index.build(tmp_path, db, include_all=True)
    report = audit(tmp_path, db)
    assert report["categories"] == {"missing": 2, "attachment": 1, "ambiguous": 1}
    assert report["targets"][0]["potential_matches"] == ["a/Guide.md", "b/Guide.md"]


def test_watch(tmp_path, monkeypatch):
    db = tmp_path / "graph.db"
    note = tmp_path / "note.md"
    hidden = tmp_path / ".obsidian"
    hidden.mkdir()
    watcher = Watcher(tmp_path, db, True)
    watcher.poll(0)
    (hidden / "ignored.py").write_text("pass")
    watcher.poll(2)
    assert watcher.due is None
    for i, action in enumerate([lambda: note.write_text("one"), lambda: note.write_text("second"),
                                lambda: note.rename(tmp_path / "new.md"),
                                lambda: (tmp_path / "new.md").unlink()]):
        action()
        watcher.poll(i * 6 + 4)
        watcher.poll(i * 6 + 6)
        assert watcher.status["generation"] == i + 1
        watcher.poll(i * 6 + 8)
        assert watcher.status["generation"] == i + 2
    before = db.read_bytes()
    note.write_text("new")
    watcher.poll(30)

    def fail(*args):
        raise ValueError("validation failed")

    monkeypatch.setattr(index, "_validate", fail)
    watcher.poll(34)
    assert watcher.status["error"] == "validation failed"
    assert db.read_bytes() == before
    assert not list(tmp_path.glob("graph.db.*"))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM docs").fetchone() == (0,)
    conn.close()


def test_viewer_keeps_hub_and_preview(tmp_path):
    from docgraph.serve import preview
    from docgraph.visualize import graph_data
    import pytest

    db = tmp_path / "graph.db"
    names = [f"Doc{i}" for i in range(15)]
    for name in names:
        (tmp_path / (name + ".md")).write_text(name)
    (tmp_path / "hub.md").write_text("---\ntags: [One, Two]\n---\n[[lost]] [[pic.png]] " +
                                    " ".join(f"[[{n}]]" for n in names) + " " * 1500)
    assert index.build(tmp_path, db)["link_edges"] == 0
    graph = graph_data(db)
    assert len([e for e in graph["links"] if e["kind"] == "link"]) == 15
    hub = next(n for n in graph["nodes"] if n["path"] == "hub.md")
    assert hub["tags"] == ["one", "two"]
    assert list(hub["issues"]) == ["lost"]
    assert len(preview(tmp_path, db, "hub.md")) == 1200
    for invalid in ("../hub.md", "graph.db", "unknown.md"):
        with pytest.raises(ValueError):
            preview(tmp_path, db, invalid)


def test_watch_matches_discovery(tmp_path):
    from pathlib import Path
    from docgraph.discover import discover

    for name in ("home.md", "docs/start.md", "other/read.md", "a/main.py",
                 "node_modules/app.js", ".hidden/tool.ts", "other/foo.png"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("test")
    for vault in (True, False):
        watcher = Watcher(tmp_path, tmp_path / "index.db", vault)
        expected = {p for p, _ in discover(tmp_path, set(), vault)}
        expected.update(tmp_path / p for p in index._discover_code_files(tmp_path, vault))
        assert set(map(Path, watcher.snapshot())) == expected
