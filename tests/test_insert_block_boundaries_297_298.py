"""Tests for Issues #297 and #298: inserted content must stay a block of its own.

#297: Block metadata directly above a heading ([[anchor]], [#id], [attributes],
.Title) belongs to that heading. A section ends before it, and inserted content
never lands between the metadata and its heading.

#298: A blank line separates inserted content from the text before and after
it, whatever the content starts with.

Traceability: UC-02 (read section), UC-03 (update section), UC-09 (insert content).
"""

import asyncio
from pathlib import Path

import pytest
from click.testing import CliRunner

from dacli.asciidoc_parser import AsciidocStructureParser, is_block_metadata_line
from dacli.cli import cli
from dacli.file_handler import FileSystemHandler
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.mcp_app import create_mcp_server
from dacli.services import insert_content, update_section
from dacli.structure_index import StructureIndex

ANCHORED = "= Doc\n\n[[a]]\n== A\n\ntext a\n\n[[b]]\n== B\n\ntext b\n"
PLAIN = "= Doc\n\n== A\n\ntext a\n"


def build(docs: Path) -> StructureIndex:
    index = StructureIndex()
    build_index(
        docs,
        index,
        AsciidocStructureParser(base_path=docs),
        MarkdownStructureParser(base_path=docs),
    )
    return index


def insert(docs: Path, path: str, position: str, content: str) -> dict:
    return insert_content(
        index=build(docs),
        file_handler=FileSystemHandler(),
        path=path,
        position=position,
        content=content,
    )


def write_doc(tmp_path: Path, text: str, name: str = "doc.adoc") -> Path:
    doc = tmp_path / name
    doc.write_bytes(text.encode("utf-8"))
    return doc


class TestSectionEndsBeforeBlockMetadata:
    """#297: the anchor of the next heading is not part of the previous section."""

    def test_end_line_stops_before_anchor(self, tmp_path: Path):
        write_doc(tmp_path, ANCHORED)
        section = build(tmp_path).get_section("doc:a")
        assert section.source_location.line == 4
        assert section.source_location.end_line == 7

    @pytest.mark.parametrize(
        "metadata",
        ["[[b]]", "[#b]", "[appendix]", "[[b]]\n[appendix]", ".A title\n[[b]]", "[#b.role]"],
    )
    def test_all_kinds_of_block_metadata_stay_with_their_heading(
        self, tmp_path: Path, metadata: str
    ):
        write_doc(tmp_path, f"= Doc\n\n== A\n\ntext a\n\n{metadata}\n== B\n\ntext b\n")
        section = build(tmp_path).get_section("doc:a")
        assert section.source_location.end_line == 6

    def test_section_content_excludes_next_anchor(self, tmp_path: Path):
        write_doc(tmp_path, ANCHORED)
        result = CliRunner().invoke(
            cli, ["--docs-root", str(tmp_path), "--format", "json", "section", "doc:a"]
        )
        assert result.exit_code == 0
        assert "[[b]]" not in result.output

    def test_search_context_excludes_next_anchor(self, tmp_path: Path):
        write_doc(tmp_path, ANCHORED)
        results = build(tmp_path).search("text a")
        assert "[[b]]" not in results[0].context

    def test_metadata_directly_below_own_heading_stays_in_section(self, tmp_path: Path):
        """A section never ends above its own heading."""
        write_doc(tmp_path, "= Doc\n\n== A\n[[b]]\n== B\n\ntext b\n")
        section = build(tmp_path).get_section("doc:a")
        assert section.source_location.end_line == 3

    def test_update_keeps_anchor_of_next_section(self, tmp_path: Path):
        doc = write_doc(tmp_path, ANCHORED)
        result = update_section(
            index=build(tmp_path),
            file_handler=FileSystemHandler(),
            path="doc:a",
            content="new text",
        )
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n[[a]]\n== A\n\nnew text\n\n[[b]]\n== B\n\ntext b\n"
        )

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("[[anchor]]", True),
            ("[#id]", True),
            ("[source,python]", True),
            ("[NOTE]", True),
            (".Block title", True),
            ("", False),
            ("plain text", False),
            ("....", False),
            (". ordered list item", False),
            ("[link text] in a sentence", False),
            ("== Heading", False),
        ],
    )
    def test_is_block_metadata_line(self, line: str, expected: bool):
        assert is_block_metadata_line(line) is expected


class TestParagraphLinesAreNotMetadata:
    """Block metadata can only start where a new block can start.

    A line that continues a paragraph is text, even if it stands in brackets
    or starts with a dot.
    """

    BIBLIOGRAPHY = "= Doc\n\n== A\n\nSee the book\n[1] Fowler, Refactoring [book]\n== B\n\ntext b\n"

    @pytest.mark.parametrize(
        "last_line", ["[1] Fowler, Refactoring [book]", ".NET is a platform", "[[b]]"]
    )
    def test_paragraph_line_stays_in_its_section(self, tmp_path: Path, last_line: str):
        write_doc(tmp_path, f"= Doc\n\n== A\n\nSee the book\n{last_line}\n== B\n\ntext b\n")
        section = build(tmp_path).get_section("doc:a")
        assert section.source_location.end_line == 6

    def test_update_replaces_the_whole_paragraph(self, tmp_path: Path):
        doc = write_doc(tmp_path, self.BIBLIOGRAPHY)
        result = update_section(
            index=build(tmp_path), file_handler=FileSystemHandler(), path="doc:a", content="new"
        )
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == "= Doc\n\n== A\n\nnew\n\n== B\n\ntext b\n"

    def test_insert_before_does_not_split_the_paragraph(self, tmp_path: Path):
        doc = write_doc(tmp_path, self.BIBLIOGRAPHY)
        result = insert(tmp_path, "doc:b", "before", "NEW")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== A\n\nSee the book\n[1] Fowler, Refactoring [book]\n\nNEW\n\n"
            "== B\n\ntext b\n"
        )

    @pytest.mark.parametrize(
        ("above", "expected_end"),
        [
            ("----\ncode\n----", 7),  # closing block delimiter
            ("|===\n|a\n|===", 7),  # closing table delimiter
            ("ifdef::x[]\nvisible\nendif::[]", 7),  # preprocessor directive
            ("text\n\n.Title", 6),  # blank line, then two metadata lines
        ],
    )
    def test_metadata_after_a_block_boundary_belongs_to_the_heading(
        self, tmp_path: Path, above: str, expected_end: int
    ):
        write_doc(tmp_path, f"= Doc\n\n== A\n\n{above}\n[[b]]\n== B\n\ntext b\n")
        section = build(tmp_path).get_section("doc:a")
        assert section.source_location.end_line == expected_end


class TestInsertRespectsBlockMetadata:
    """#297: inserted content never separates block metadata from its heading."""

    def test_after_inserts_above_the_next_anchor(self, tmp_path: Path):
        doc = write_doc(tmp_path, ANCHORED)
        result = insert(tmp_path, "doc:a", "after", "== New\n\nx")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n[[a]]\n== A\n\ntext a\n\n== New\n\nx\n\n[[b]]\n== B\n\ntext b\n"
        )

    def test_before_inserts_above_the_own_anchor(self, tmp_path: Path):
        doc = write_doc(tmp_path, ANCHORED)
        result = insert(tmp_path, "doc:b", "before", "A remark.")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n[[a]]\n== A\n\ntext a\n\nA remark.\n\n[[b]]\n== B\n\ntext b\n"
        )

    def test_markdown_line_in_brackets_is_not_metadata(self, tmp_path: Path):
        """Block metadata is an AsciiDoc concept; Markdown lines are left alone."""
        doc = write_doc(tmp_path, "# Doc\n\n## A\n\ntext a\n\n[TOC]\n## B\n", "doc.md")
        result = insert(tmp_path, "doc:b", "before", "A remark.")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "# Doc\n\n## A\n\ntext a\n\n[TOC]\n\nA remark.\n\n## B\n"
        )

    @pytest.mark.parametrize("position", ["after", "append"])
    def test_heading_content_is_separated_from_following_heading(
        self, tmp_path: Path, position: str
    ):
        """The blank line before the next heading must not depend on the content."""
        doc = write_doc(tmp_path, "= Doc\n\n== A\n\ntext a\n== B\n\ntext b\n")
        result = insert(tmp_path, "doc:a", position, "== New\n\nx")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== A\n\ntext a\n\n== New\n\nx\n\n== B\n\ntext b\n"
        )


class TestInsertedContentIsABlockOfItsOwn:
    """#298: a blank line separates inserted content from its neighbours."""

    def test_attribute_entry_is_not_glued_to_paragraph(self, tmp_path: Path):
        doc = write_doc(tmp_path, PLAIN)
        result = insert(tmp_path, "doc:a", "append", ":prod: Widget\n\nName: {prod}")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== A\n\ntext a\n\n:prod: Widget\n\nName: {prod}\n"
        )

    @pytest.mark.parametrize(
        "content",
        ["[[x]]\nAnchored paragraph.", "[source,python]\n----\nprint(1)\n----", "More text."],
    )
    def test_any_content_gets_a_blank_line_before_it(self, tmp_path: Path, content: str):
        doc = write_doc(tmp_path, PLAIN)
        insert(tmp_path, "doc:a", "append", content)
        assert doc.read_text(encoding="utf-8") == f"= Doc\n\n== A\n\ntext a\n\n{content}\n"

    def test_no_second_blank_line_when_one_is_there(self, tmp_path: Path):
        doc = write_doc(tmp_path, "= Doc\n\n== A\n\ntext a\n\n== B\n\ntext b\n")
        insert(tmp_path, "doc:a", "after", "\nMore text.\n\n")
        assert doc.read_text(encoding="utf-8") == (
            "= Doc\n\n== A\n\ntext a\n\nMore text.\n\n== B\n\ntext b\n"
        )

    def test_file_without_trailing_newline(self, tmp_path: Path):
        doc = write_doc(tmp_path, "= Doc\n\n== A\n\ntext a")
        insert(tmp_path, "doc:a", "append", "More text.")
        assert doc.read_text(encoding="utf-8") == "= Doc\n\n== A\n\ntext a\n\nMore text.\n"

    def test_reports_line_of_first_inserted_content_line(self, tmp_path: Path):
        doc = write_doc(tmp_path, PLAIN)
        result = insert(tmp_path, "doc:a", "append", "More text.")
        line = result["inserted_at"]["line"]
        assert doc.read_text(encoding="utf-8").splitlines()[line - 1] == "More text."

    def test_content_is_inserted_verbatim(self, tmp_path: Path):
        """Only line feeds separate lines; other separator characters are content."""
        doc = write_doc(tmp_path, PLAIN)
        content = "x\u2028y\x0cz\x85w\n  indented last line  "
        insert(tmp_path, "doc:a", "append", content)
        assert doc.read_bytes().decode("utf-8") == PLAIN + "\n" + content + "\n"

    def test_unknown_position_is_rejected(self, tmp_path: Path):
        doc = write_doc(tmp_path, PLAIN)
        result = insert(tmp_path, "doc:a", "inside", "x")
        assert result["success"] is False
        assert "Invalid position" in result["error"]
        assert doc.read_text(encoding="utf-8") == PLAIN

    def test_unknown_section_is_rejected(self, tmp_path: Path):
        write_doc(tmp_path, PLAIN)
        result = insert(tmp_path, "doc:missing", "append", "x")
        assert result["success"] is False
        assert "not found" in result["error"]


class TestCliAndMcpShareTheInsertLogic:
    """Both interfaces must produce the same file for the same request."""

    EXPECTED_AFTER = "= Doc\n\n[[a]]\n== A\n\ntext a\n\n== New\n\nx\n\n[[b]]\n== B\n\ntext b\n"
    EXPECTED_APPEND = "= Doc\n\n== A\n\ntext a\n\n:prod: Widget\n\nName: {prod}\n"

    def test_cli_insert_after(self, tmp_path: Path):
        doc = write_doc(tmp_path, ANCHORED)
        result = CliRunner().invoke(
            cli,
            ["--docs-root", str(tmp_path), "insert", "doc:a", "--position", "after"]
            + ["--content", "== New\\n\\nx"],
        )
        assert result.exit_code == 0, result.output
        assert doc.read_text(encoding="utf-8") == self.EXPECTED_AFTER

    def test_mcp_insert_after(self, tmp_path: Path):
        doc = write_doc(tmp_path, ANCHORED)
        tool = asyncio.run(create_mcp_server(tmp_path).get_tool("insert_content")).fn
        result = tool(path="doc:a", position="after", content="== New\n\nx")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == self.EXPECTED_AFTER

    def test_cli_insert_append(self, tmp_path: Path):
        doc = write_doc(tmp_path, PLAIN)
        result = CliRunner().invoke(
            cli,
            ["--docs-root", str(tmp_path), "insert", "doc:a", "--position", "append"]
            + ["--content", ":prod: Widget\\n\\nName: {prod}"],
        )
        assert result.exit_code == 0, result.output
        assert doc.read_text(encoding="utf-8") == self.EXPECTED_APPEND

    def test_mcp_insert_append_goes_after_the_last_line(self, tmp_path: Path):
        """MCP 'append' used to insert above the last line of the section."""
        doc = write_doc(tmp_path, PLAIN)
        tool = asyncio.run(create_mcp_server(tmp_path).get_tool("insert_content")).fn
        result = tool(path="doc:a", position="append", content=":prod: Widget\n\nName: {prod}")
        assert result["success"] is True
        assert doc.read_text(encoding="utf-8") == self.EXPECTED_APPEND

    def test_cli_exit_code_for_unknown_section(self, tmp_path: Path):
        write_doc(tmp_path, PLAIN)
        result = CliRunner().invoke(
            cli,
            ["--docs-root", str(tmp_path), "insert", "doc:missing", "--position", "append"]
            + ["--content", "x"],
        )
        assert result.exit_code == 3
