"""Line numbers must stay correct after ifdef/ifndef/endif blocks.

The conditional filter removed directive lines and excluded content before
the lines were numbered. Every section below such a block was reported some
lines too high, and update or insert then wrote to the wrong lines.

Found while working on Issue #297. Traceability: UC-02 (read section),
UC-03 (update section), AC-ADOC-01 (section extraction with source location).
"""

from pathlib import Path

import pytest

from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.file_handler import FileSystemHandler
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.services import read_section, update_section
from dacli.structure_index import StructureIndex

BLOCK_OFF = "= Doc\n\nifdef::foo[]\nhidden\nendif::[]\n\n== A\n\ntext a\n\n== B\n\ntext b\n"
BLOCK_ON = "= Doc\n:foo:\n\nifdef::foo[]\nshown\nendif::[]\n\n== A\n\ntext a\n"
INLINE_OFF = "= Doc\n\nifdef::foo[hidden]\nifndef::foo[shown]\n\n== A\n\ntext a\n"


def build(docs: Path) -> StructureIndex:
    index = StructureIndex()
    build_index(
        docs,
        index,
        AsciidocStructureParser(base_path=docs),
        MarkdownStructureParser(base_path=docs),
    )
    return index


@pytest.mark.parametrize("text", [BLOCK_OFF, BLOCK_ON, INLINE_OFF])
def test_section_line_matches_the_file(tmp_path: Path, text: str):
    (tmp_path / "doc.adoc").write_text(text, encoding="utf-8")

    section = build(tmp_path).get_section("doc:a")

    file_lines = text.splitlines()
    assert file_lines[section.source_location.line - 1] == "== A"


def test_section_content_after_conditional_block(tmp_path: Path):
    (tmp_path / "doc.adoc").write_text(BLOCK_OFF, encoding="utf-8")

    result = read_section(build(tmp_path).get_section("doc:a"), FileSystemHandler())

    assert result["content"] == "== A\n\ntext a\n"
    assert result["location"]["start_line"] == 7


def test_update_after_conditional_block_changes_the_named_section(tmp_path: Path):
    doc = tmp_path / "doc.adoc"
    doc.write_text(BLOCK_OFF, encoding="utf-8")

    result = update_section(
        index=build(tmp_path), file_handler=FileSystemHandler(), path="doc:a", content="new"
    )

    assert result["success"] is True
    assert doc.read_text(encoding="utf-8") == (
        "= Doc\n\nifdef::foo[]\nhidden\nendif::[]\n\n== A\n\nnew\n\n== B\n\ntext b\n"
    )


def test_excluded_heading_is_still_no_section(tmp_path: Path):
    (tmp_path / "doc.adoc").write_text(
        "= Doc\n\nifdef::foo[]\n== Hidden\nendif::[]\n\n== A\n\ntext a\n", encoding="utf-8"
    )
    index = build(tmp_path)
    assert index.get_section("doc:hidden") is None
    assert index.get_section("doc:a").source_location.line == 7


LISTING = (
    "= Doc\n:foo:\n\n== A\n\n[source,python]\n----\n"
    "line1\nifdef::foo[]\nline2\nendif::[]\nline3\n----\n"
)
TABLE = "= Doc\n:foo:\n\n== A\n\n|===\n|a\nifndef::foo[]\n|hidden\nendif::[]\n|b\n|===\n"


class TestElementContentAroundConditionals:
    """Directive lines and excluded lines are no part of a block's content.

    Keeping the line numbers must not turn them into blank lines of a code
    block or a table (UC-05).
    """

    def parse(self, tmp_path: Path, text: str):
        doc = tmp_path / "doc.adoc"
        doc.write_text(text, encoding="utf-8")
        return AsciidocStructureParser(base_path=tmp_path).parse_file(doc)

    def test_code_block_content_has_no_blank_lines_for_directives(self, tmp_path: Path):
        (code,) = [e for e in self.parse(tmp_path, LISTING).elements if e.type == "code"]

        assert code.attributes["content"] == "line1\nline2\nline3"

    def test_table_content_has_no_blank_lines_for_excluded_rows(self, tmp_path: Path):
        (table,) = [e for e in self.parse(tmp_path, TABLE).elements if e.type == "table"]

        assert table.attributes["content"] == "|a\n|b"

    def test_element_lines_still_match_the_file(self, tmp_path: Path):
        (code,) = [e for e in self.parse(tmp_path, LISTING).elements if e.type == "code"]

        assert LISTING.splitlines()[code.source_location.line - 1] == "----"
        assert LISTING.splitlines()[code.source_location.end_line - 1] == "----"
        assert code.source_location.end_line == 13
