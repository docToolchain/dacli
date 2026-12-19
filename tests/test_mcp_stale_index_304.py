"""Tests for Issue #304: the MCP server must not act on a stale index.

The MCP server builds its structure index once and keeps it in memory. Files
can change underneath it (git pull, an editor, the dacli CLI, a second agent).
Line ranges recorded before such a change point at other content afterwards,
so every tool call has to see the files as they are on disk now.

Traceability: UC-03 (update section), UC-09 (insert content), ADR-001 (file
system is the single source of truth).
"""

import asyncio
import os
from pathlib import Path

import pytest

from dacli.index_freshness import IndexFreshness
from dacli.mcp_app import create_mcp_server

ORIGINAL = "= Doc\n\n== A\n\ntext a\n\n== B\n\ntext b\n"
WITH_INTRO = "= Doc\n\n== Intro\n\nintro text\n\n== A\n\ntext a\n\n== B\n\ntext b\n"


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    (tmp_path / "doc.adoc").write_text(ORIGINAL, encoding="utf-8")
    return tmp_path


def tool(mcp, name: str):
    return asyncio.run(mcp.get_tool(name)).fn


class TestWritesAfterExternalChange:
    """A write must hit the section it names, not the lines that section used to occupy."""

    def test_update_section_changes_the_named_section(self, docs: Path):
        mcp = create_mcp_server(docs)
        doc = docs / "doc.adoc"

        # External change, e.g. git pull: a new section appears before A
        doc.write_text(WITH_INTRO, encoding="utf-8")

        result = tool(mcp, "update_section")(path="doc:a", content="new text for A")

        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== Intro\n\nintro text\n\n== A\n\nnew text for A\n\n== B\n\ntext b\n"
        )

    def test_insert_content_lands_in_the_named_section(self, docs: Path):
        mcp = create_mcp_server(docs)
        doc = docs / "doc.adoc"

        doc.write_text(WITH_INTRO, encoding="utf-8")

        result = tool(mcp, "insert_content")(path="doc:a", position="before", content="// note\n")

        assert result["success"] is True
        content = doc.read_text(encoding="utf-8")
        assert content.index("intro text") < content.index("// note") < content.index("== A")

    def test_update_detects_change_that_keeps_size_and_mtime(self, docs: Path):
        """File systems with coarse timestamps can hide a change from stat()."""
        mcp = create_mcp_server(docs)
        doc = docs / "doc.adoc"
        before = doc.stat()

        # Same size, sections swapped, modification time restored
        swapped = "= Doc\n\n== B\n\ntext b\n\n== A\n\ntext a\n"
        assert len(swapped) == len(ORIGINAL)
        doc.write_text(swapped, encoding="utf-8")
        os.utime(doc, ns=(before.st_atime_ns, before.st_mtime_ns))

        result = tool(mcp, "update_section")(path="doc:a", content="new text for A")

        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== B\n\ntext b\n\n== A\n\nnew text for A\n\n"
        )

    def test_update_of_externally_removed_section_fails(self, docs: Path):
        mcp = create_mcp_server(docs)
        doc = docs / "doc.adoc"

        without_a = "= Doc\n\n== B\n\ntext b\n"
        doc.write_text(without_a, encoding="utf-8")

        result = tool(mcp, "update_section")(path="doc:a", content="new text for A")

        assert result["success"] is False
        assert "not found" in result["error"]
        assert doc.read_text(encoding="utf-8") == without_a


class TestReadsAfterExternalChange:
    """Read tools must describe the files as they are now."""

    def test_get_section_returns_current_content(self, docs: Path):
        mcp = create_mcp_server(docs)
        (docs / "doc.adoc").write_text(WITH_INTRO, encoding="utf-8")

        section = tool(mcp, "get_section")(path="doc:a")

        assert section["content"].startswith("== A\n\ntext a")
        assert section["location"]["start_line"] == 7

    def test_get_structure_shows_new_section(self, docs: Path):
        mcp = create_mcp_server(docs)
        (docs / "doc.adoc").write_text(WITH_INTRO, encoding="utf-8")

        structure = tool(mcp, "get_structure")()

        paths = [child["path"] for child in structure["sections"][0]["children"]]
        assert paths == ["doc:intro", "doc:a", "doc:b"]

    def test_search_finds_text_from_new_file(self, docs: Path):
        mcp = create_mcp_server(docs)
        (docs / "other.adoc").write_text("= Other\n\n== New\n\nfreshly added\n", encoding="utf-8")

        result = tool(mcp, "search")(query="freshly added")

        assert [r["path"] for r in result["results"]] == ["other:new"]

    def test_deleted_file_disappears_from_structure(self, docs: Path):
        (docs / "other.adoc").write_text("= Other\n\n== New\n\ntext\n", encoding="utf-8")
        mcp = create_mcp_server(docs)

        (docs / "other.adoc").unlink()

        structure = tool(mcp, "get_structure")()
        assert [s["path"] for s in structure["sections"]] == ["doc"]

    def test_change_in_included_file_is_seen(self, docs: Path):
        (docs / "doc.adoc").write_text("= Doc\n\ninclude::part.adoc[]\n", encoding="utf-8")
        (docs / "part.adoc").write_text("== Part\n\nold\n", encoding="utf-8")
        mcp = create_mcp_server(docs)

        (docs / "part.adoc").write_text("== Renamed\n\nnew\n", encoding="utf-8")

        structure = tool(mcp, "get_structure")()
        paths = [child["path"] for child in structure["sections"][0]["children"]]
        assert paths == ["doc:renamed"]


class TestIndexFreshness:
    """Unit tests for the change detection itself."""

    @staticmethod
    def tracking(root: Path) -> IndexFreshness:
        freshness = IndexFreshness(lambda: root.glob("*.adoc"))
        freshness.record(freshness.snapshot())
        return freshness

    def test_unchanged_files_are_not_stale(self, docs: Path):
        assert self.tracking(docs).is_stale() is False

    def test_modified_file_is_stale(self, docs: Path):
        freshness = self.tracking(docs)
        (docs / "doc.adoc").write_text(WITH_INTRO, encoding="utf-8")
        assert freshness.is_stale() is True

    def test_added_file_is_stale(self, docs: Path):
        freshness = self.tracking(docs)
        (docs / "new.adoc").write_text("= New\n", encoding="utf-8")
        assert freshness.is_stale() is True

    def test_removed_file_is_stale(self, docs: Path):
        freshness = self.tracking(docs)
        (docs / "doc.adoc").unlink()
        assert freshness.is_stale() is True

    def test_change_during_indexing_is_stale(self, docs: Path):
        """The snapshot is taken before parsing, so a change made meanwhile is not lost."""
        freshness = IndexFreshness(lambda: docs.glob("*.adoc"))
        seen = freshness.snapshot()
        (docs / "doc.adoc").write_text(WITH_INTRO, encoding="utf-8")  # while "parsing"
        freshness.record(seen)
        assert freshness.is_stale() is True

    def test_file_changed_compares_content(self, docs: Path):
        freshness = self.tracking(docs)
        doc = docs / "doc.adoc"
        assert freshness.file_changed(doc) is False

        before = doc.stat()
        doc.write_text(ORIGINAL.replace("text a", "text x"), encoding="utf-8")
        os.utime(doc, ns=(before.st_atime_ns, before.st_mtime_ns))

        assert freshness.is_stale() is False  # invisible to stat()
        assert freshness.file_changed(doc) is True

    def test_untracked_file_counts_as_changed(self, docs: Path, tmp_path: Path):
        freshness = self.tracking(docs)
        assert freshness.file_changed(tmp_path / "unknown.adoc") is True

    def test_unreadable_entry_does_not_look_stale_forever(self, docs: Path):
        """A path that exists but cannot be read (here: a directory) has no content hash."""
        (docs / "parts").mkdir()
        freshness = IndexFreshness(lambda: [docs / "doc.adoc", docs / "parts"])
        freshness.record(freshness.snapshot())

        assert freshness.is_stale() is False
        assert freshness.file_changed(docs / "parts") is True

    def test_missing_include_target_is_stale_once_it_appears(self, docs: Path):
        freshness = IndexFreshness(lambda: [docs / "doc.adoc", docs / "later.adoc"])
        freshness.record(freshness.snapshot())
        assert freshness.is_stale() is False

        (docs / "later.adoc").write_text("== Later\n", encoding="utf-8")
        assert freshness.is_stale() is True


class TestPathsThatCannotBeResolved:
    """A path that cannot be resolved must not stop the server (UC-08)."""

    @pytest.fixture
    def loop(self, docs: Path) -> Path:
        link = docs / "loop.md"
        try:
            os.symlink("loop.md", link)
        except (OSError, NotImplementedError):
            pytest.skip("symbolic links are not available")
        return link

    def test_freshness_tolerates_a_symlink_loop(self, docs: Path, loop: Path):
        freshness = IndexFreshness(lambda: [docs / "doc.adoc", loop])
        freshness.record(freshness.snapshot())

        assert freshness.is_stale() is False
        assert freshness.file_changed(loop) is True

    def test_server_starts_and_answers_with_a_symlink_loop(self, docs: Path, loop: Path):
        mcp = create_mcp_server(docs)

        assert tool(mcp, "get_structure")()["total_sections"] == 3
