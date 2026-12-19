"""Tests for Issues #19 and #291: include::file.adoc[leveloffset=...].

Files that work standalone and as includes carry their own document title
(= Title). The including document shifts their heading levels with
leveloffset. Without that shift every included title claimed the path of the
root document, and validate reported duplicate_path for each of them.

Traceability: AC-ADOC-03 (include resolution), UC-01 (structure),
UC-03 (update section), UC-07 (validate structure).
"""

from pathlib import Path

import pytest

from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.file_handler import FileSystemHandler
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.parser_utils import collect_all_sections
from dacli.services import update_section, validate_structure
from dacli.structure_index import StructureIndex


def build(docs: Path) -> StructureIndex:
    index = StructureIndex()
    build_index(
        docs,
        index,
        AsciidocStructureParser(base_path=docs),
        MarkdownStructureParser(base_path=docs),
    )
    return index


def write(docs: Path, name: str, text: str) -> Path:
    path = docs / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def levels(index: StructureIndex) -> dict[str, int]:
    return {path: section.level for path, section in index._path_to_section.items()}


@pytest.fixture
def arc42(tmp_path: Path) -> Path:
    """The layout from Issue #291: ADRs included through a chapter file."""
    write(
        tmp_path,
        "arc42.adoc",
        "= arc42\n\n== Intro\n\ntext\n\n"
        "include::chapters/09_decisions.adoc[leveloffset=+1]\n\n== Glossary\n\nterms\n",
    )
    write(
        tmp_path,
        "chapters/09_decisions.adoc",
        "= Decisions\n\n"
        "include::../adr/0001-mail.adoc[leveloffset=+1]\n"
        "include::../adr/0002-language.adoc[leveloffset=+1]\n",
    )
    write(
        tmp_path, "adr/0001-mail.adoc", "= ADR-0001: Mail\n:status: Accepted\n\n== Context\n\nfoo\n"
    )
    write(tmp_path, "adr/0002-language.adoc", "= ADR-0002: Language\n\n== Context\n\nbar\n")
    return tmp_path


class TestLevelOffsetOnInclude:
    def test_ac_adoc_03_included_title_becomes_a_chapter(self, tmp_path: Path):
        write(tmp_path, "main.adoc", "= Main Document\n\ninclude::chapter.adoc[leveloffset=+1]\n")
        chapter = write(tmp_path, "chapter.adoc", "= Chapter\n\nChapter content.\n")

        index = build(tmp_path)

        assert levels(index) == {"main": 0, "main:chapter": 1}
        assert index.get_section("main:chapter").source_location.file == chapter.resolve()

    def test_offsets_of_nested_includes_add_up(self, arc42: Path):
        assert levels(build(arc42)) == {
            "arc42": 0,
            "arc42:intro": 1,
            "arc42:decisions": 1,
            "arc42:decisions.adr-0001-mail": 2,
            "arc42:decisions.adr-0001-mail.context": 3,
            "arc42:decisions.adr-0002-language": 2,
            "arc42:decisions.adr-0002-language.context": 3,
            "arc42:glossary": 1,
        }

    def test_offset_ends_with_the_include(self, arc42: Path):
        """The heading after the include directive keeps its own level."""
        index = build(arc42)
        assert index.get_section("arc42:glossary").level == 1
        assert index.get_section("arc42:glossary") in index.get_section("arc42").children

    def test_included_sections_hang_below_the_including_section(self, arc42: Path):
        decisions = build(arc42).get_section("arc42:decisions")
        assert [child.path for child in decisions.children] == [
            "arc42:decisions.adr-0001-mail",
            "arc42:decisions.adr-0002-language",
        ]

    @pytest.mark.parametrize(
        ("option", "heading", "expected_level"),
        [
            ("leveloffset=+2", "= Part", 2),
            ("leveloffset=2", "= Part", 2),  # absolute
            ("leveloffset=-1", "=== Part", 1),
            ("leveloffset=-3", "== Part", 0),  # never below the document title
            ("leveloffset=abc", "== Part", 1),  # invalid value: no shift
            ("", "== Part", 1),
            ("lines=1..5,leveloffset=+1", "== Part", 2),
            ('leveloffset="+1"', "== Part", 2),  # quoted value
        ],
    )
    def test_offset_values(self, tmp_path: Path, option: str, heading: str, expected_level: int):
        main = write(tmp_path, "main.adoc", f"= Main\n\ninclude::part.adoc[{option}]\n")
        write(tmp_path, "part.adoc", f"{heading}\n\ntext\n")

        document = AsciidocStructureParser(base_path=tmp_path).parse_file(main)

        sections: list = []
        collect_all_sections(document.sections, sections)
        [part] = [section for section in sections if section.title == "Part"]
        assert part.level == expected_level


class TestValidateWithLevelOffset:
    """Issue #291: no duplicate_path warnings for files included with leveloffset."""

    def test_no_duplicate_path_warnings(self, arc42: Path):
        result = validate_structure(build(arc42), arc42)
        assert [w for w in result["warnings"] if w["type"] == "duplicate_path"] == []
        assert result["valid"] is True

    def test_title_without_offset_is_still_a_duplicate(self, tmp_path: Path):
        """Two level-0 titles in one document remain an error in the documentation."""
        write(tmp_path, "main.adoc", "= Main\n\ninclude::part.adoc[]\n")
        write(tmp_path, "part.adoc", "= Part\n\ntext\n")

        result = validate_structure(build(tmp_path), tmp_path)

        assert [w["type"] for w in result["warnings"]] == ["duplicate_path"]


class TestUpdateKeepsSourceHeadingLevel:
    """The heading in the included file keeps the level it has in that file."""

    def test_preserved_title_is_written_with_source_level(self, arc42: Path):
        result = update_section(
            index=build(arc42),
            file_handler=FileSystemHandler(),
            path="arc42:decisions.adr-0002-language",
            content="We use Python.",
        )
        assert result["success"] is True
        assert (arc42 / "adr/0002-language.adoc").read_text(encoding="utf-8") == (
            "= ADR-0002: Language\n\nWe use Python.\n\n== Context\n\nbar\n"
        )

    def test_new_title_with_source_level_is_accepted(self, arc42: Path):
        result = update_section(
            index=build(arc42),
            file_handler=FileSystemHandler(),
            path="arc42:decisions.adr-0002-language.context",
            content="== Background\n\nbaz",
            preserve_title=False,
        )
        assert result["success"] is True
        assert (arc42 / "adr/0002-language.adoc").read_text(encoding="utf-8") == (
            "= ADR-0002: Language\n\n== Background\n\nbaz\n\n"
        )

    def test_new_title_with_other_level_is_rejected(self, arc42: Path):
        result = update_section(
            index=build(arc42),
            file_handler=FileSystemHandler(),
            path="arc42:decisions.adr-0002-language.context",
            content="==== Background\n\nbaz",  # the effective level, not the one in the file
            preserve_title=False,
        )
        assert result["success"] is False
        assert "Cannot change heading level" in result["error"]

    def test_rejection_names_the_level_in_the_file_and_in_the_document(self, arc42: Path):
        """`structure` shows the shifted level; the error must say which one to write."""
        result = update_section(
            index=build(arc42),
            file_handler=FileSystemHandler(),
            path="arc42:decisions.adr-0002-language.context",
            content="==== Background\n\nbaz",
            preserve_title=False,
        )
        assert "written with '=='" in result["error"]
        assert "level 3 in the document" in result["error"]


class TestFileIncludedTwice:
    """The same file may be included more than once (found in review)."""

    @pytest.fixture
    def docs(self, tmp_path: Path) -> Path:
        write(
            tmp_path,
            "main.adoc",
            "= Main\n\n== First\n\ninclude::chap.adoc[leveloffset=+1]\n\n"
            "== Second\n\ninclude::chap.adoc[leveloffset=+1]\n",
        )
        write(tmp_path, "chap.adoc", "= Chap\n\ntext\n\n== Sub\n\nmore\n")
        return tmp_path

    def test_every_section_has_a_valid_line_range(self, docs: Path):
        for path, section in build(docs)._path_to_section.items():
            location = section.source_location
            assert location.end_line >= location.line, path

    @pytest.mark.parametrize("path", ["main:chap", "main:chap-2"])
    def test_update_through_either_path_works(self, docs: Path, path: str):
        result = update_section(
            index=build(docs), file_handler=FileSystemHandler(), path=path, content="new"
        )

        assert result["success"] is True
        assert (docs / "chap.adoc").read_text(encoding="utf-8") == (
            "= Chap\n\nnew\n\n== Sub\n\nmore\n"
        )
