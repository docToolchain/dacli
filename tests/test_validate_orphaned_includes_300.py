"""Tests for Issue #300: included files without headings are not orphaned.

validate flagged every file without sections as orphaned_file, also files
that a document includes: attribute files, tables, text fragments. A file is
orphaned only if it holds no section and no document includes it.

Traceability: UC-07 (validate structure).
"""

import asyncio
from pathlib import Path

import pytest
from click.testing import CliRunner

from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.cli import cli
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.mcp_app import create_mcp_server
from dacli.services import validate_structure
from dacli.structure_index import StructureIndex


def validate(docs: Path) -> dict:
    index = StructureIndex()
    build_index(
        docs,
        index,
        AsciidocStructureParser(base_path=docs),
        MarkdownStructureParser(base_path=docs),
    )
    return validate_structure(index, docs)


def orphans(result: dict) -> set[str]:
    return {w["path"] for w in result["warnings"] if w["type"] == "orphaned_file"}


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    (tmp_path / "index.adoc").write_text(
        "= Doc\ninclude::attrs.adoc[]\n\n== A\n\ninclude::table.adoc[]\n\ninclude::frag.adoc[]\n",
        encoding="utf-8",
    )
    (tmp_path / "attrs.adoc").write_text(":product: Widget\n", encoding="utf-8")
    (tmp_path / "table.adoc").write_text("|===\n|a |b\n|===\n", encoding="utf-8")
    (tmp_path / "frag.adoc").write_text("Just a paragraph.\n", encoding="utf-8")
    return tmp_path


class TestIncludedFilesAreNotOrphaned:
    def test_included_files_without_headings(self, docs: Path):
        assert orphans(validate(docs)) == set()

    def test_file_included_through_another_include(self, docs: Path):
        (docs / "frag.adoc").write_text("Outer.\n\ninclude::inner.adoc[]\n", encoding="utf-8")
        (docs / "inner.adoc").write_text("Inner paragraph.\n", encoding="utf-8")
        assert orphans(validate(docs)) == set()

    def test_included_file_in_subdirectory(self, docs: Path):
        (docs / "parts").mkdir()
        (docs / "parts" / "note.adoc").write_text("NOTE: a note\n", encoding="utf-8")
        (docs / "frag.adoc").write_text("include::parts/note.adoc[]\n", encoding="utf-8")
        assert orphans(validate(docs)) == set()

    def test_cli_validate_reports_no_orphans(self, docs: Path):
        result = CliRunner().invoke(cli, ["--docs-root", str(docs), "validate"])
        assert result.exit_code == 0
        assert "orphaned_file" not in result.output

    def test_mcp_validate_structure_reports_no_orphans(self, docs: Path):
        tool = asyncio.run(create_mcp_server(docs).get_tool("validate_structure")).fn
        assert orphans(tool()) == set()


class TestRealOrphansAreStillReported:
    def test_fragment_that_no_document_includes(self, docs: Path):
        (docs / "leftover.adoc").write_text("An old paragraph.\n", encoding="utf-8")
        assert orphans(validate(docs)) == {"leftover.adoc"}

    def test_file_behind_an_include_that_is_switched_off(self, docs: Path):
        """An include inside a false ifdef does not pull the file in."""
        (docs / "index.adoc").write_text(
            "= Doc\n\n== A\n\nifdef::draft[]\ninclude::draft-only.adoc[]\nendif::[]\n",
            encoding="utf-8",
        )
        for name in ("attrs.adoc", "table.adoc", "frag.adoc"):
            (docs / name).unlink()
        (docs / "draft-only.adoc").write_text("Draft paragraph.\n", encoding="utf-8")
        assert orphans(validate(docs)) == {"draft-only.adoc"}
