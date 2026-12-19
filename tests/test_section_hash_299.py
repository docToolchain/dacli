"""Tests for Issue #299: expose the section hash on read.

Optimistic locking needs the hash before the write. Read commands return it,
insert accepts it, and write results say which scope their hashes have.

Traceability: UC-02 (read section), UC-03 (update section), UC-06 (metadata),
UC-09 (insert content).
"""

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.cli import cli
from dacli.file_handler import FileSystemHandler
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.mcp_app import create_mcp_server
from dacli.services import get_section_metadata, insert_content, read_section
from dacli.structure_index import StructureIndex

DOC = "= Doc\n\n== A\n\ntext a\n\n== B\n\ntext b\n"


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    (tmp_path / "doc.adoc").write_text(DOC, encoding="utf-8")
    return tmp_path


def run(docs: Path, *args: str, stdin: str | None = None):
    return CliRunner().invoke(
        cli, ["--docs-root", str(docs), "--format", "json", *args], input=stdin
    )


def read_hash(docs: Path, path: str = "doc:a") -> str:
    return json.loads(run(docs, "section", path).stdout)["hash"]


def tool(docs: Path, name: str):
    return asyncio.run(create_mcp_server(docs).get_tool(name)).fn


class TestHashOnRead:
    def test_section_returns_hash(self, docs: Path):
        section = json.loads(run(docs, "section", "doc:a").stdout)
        assert len(section["hash"]) == 8

    def test_metadata_returns_the_same_hash(self, docs: Path):
        metadata = json.loads(run(docs, "metadata", "doc:a").stdout)
        assert metadata["hash"] == read_hash(docs)

    def test_mcp_get_section_and_get_metadata_return_the_same_hash(self, docs: Path):
        expected = read_hash(docs)
        assert tool(docs, "get_section")(path="doc:a")["hash"] == expected
        assert tool(docs, "get_metadata")(path="doc:a")["hash"] == expected

    def test_sections_with_different_content_have_different_hashes(self, docs: Path):
        assert read_hash(docs, "doc:a") != read_hash(docs, "doc:b")

    def test_project_metadata_has_no_hash(self, docs: Path):
        assert "hash" not in json.loads(run(docs, "metadata").stdout)


class TestReadModifyWrite:
    """The hash from a read is the one a write checks."""

    def test_update_accepts_hash_from_section(self, docs: Path):
        result = run(
            docs, "update", "doc:a", "--content", "new", "--expected-hash", read_hash(docs)
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["success"] is True

    def test_update_rejects_outdated_hash(self, docs: Path):
        outdated = read_hash(docs)
        run(docs, "update", "doc:a", "--content", "changed by someone else")

        result = run(docs, "update", "doc:a", "--content", "new", "--expected-hash", outdated)

        assert result.exit_code == 1
        assert json.loads(result.stdout)["current_hash"] == read_hash(docs)

    def test_new_hash_of_update_is_the_hash_of_the_next_read(self, docs: Path):
        result = json.loads(run(docs, "update", "doc:a", "--content", "new").stdout)
        assert result["new_hash"] == read_hash(docs)

    def test_new_hash_matches_when_the_content_adds_a_subsection(self, docs: Path):
        """The section then ends above the new sub-heading; new_hash covers that range."""
        result = json.loads(
            run(docs, "update", "doc:a", "--content", "new a\\n\\n=== Sub\\n\\nsub text").stdout
        )
        assert result["success"] is True
        assert result["new_hash"] == read_hash(docs)

        again = run(
            docs, "update", "doc:a", "--content", "x", "--expected-hash", result["new_hash"]
        )
        assert again.exit_code == 0, again.output

    def test_new_hash_matches_in_markdown_with_a_new_subsection(self, tmp_path: Path):
        (tmp_path / "doc.md").write_text("# Doc\n\n## A\n\ntext a\n\n## B\n\nb\n", encoding="utf-8")
        result = json.loads(
            run(tmp_path, "update", "doc:a", "--content", "new a\\n\\n### Sub\\n\\nsub text").stdout
        )
        assert result["success"] is True
        assert result["new_hash"] == read_hash(tmp_path)

    def test_mcp_new_hash_matches_when_the_content_adds_a_subsection(self, docs: Path):
        mcp = create_mcp_server(docs)
        update = asyncio.run(mcp.get_tool("update_section")).fn
        get_section = asyncio.run(mcp.get_tool("get_section")).fn

        result = update(path="doc:a", content="new a\n\n=== Sub\n\nsub text")

        assert result["new_hash"] == get_section(path="doc:a")["hash"]

    def test_new_hash_matches_when_the_title_is_replaced(self, docs: Path):
        """Leading blank lines in the new content must not move the heading."""
        result = run(
            docs, "update", "doc:a", "--no-preserve-title", "--content", "\\n\\n== A2\\n\\nnew"
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["new_hash"] == read_hash(docs, "doc:a2")
        assert (docs / "doc.adoc").read_text(encoding="utf-8") == (
            "= Doc\n\n== A2\n\nnew\n\n== B\n\ntext b\n"
        )


class CountingHandler(FileSystemHandler):
    """Counts how often a file is read."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def read_file(self, path):
        self.reads += 1
        return super().read_file(path)


class TestHashAndContentComeFromTheSameRead:
    """Content and hash of one answer must describe the same state of the file."""

    @pytest.fixture
    def index(self, docs: Path) -> StructureIndex:
        index = StructureIndex()
        build_index(
            docs,
            index,
            AsciidocStructureParser(base_path=docs),
            MarkdownStructureParser(base_path=docs),
        )
        return index

    def test_read_section_reads_the_file_once(self, index: StructureIndex):
        handler = CountingHandler()

        result = read_section(index.get_section("doc:a"), handler)

        assert handler.reads == 1
        assert result["content"] == "== A\n\ntext a\n"
        assert result["hash"] == read_section(index.get_section("doc:a"), handler)["hash"]

    def test_insert_checks_the_hash_on_the_lines_it_writes(self, index: StructureIndex):
        handler = CountingHandler()
        expected = read_section(index.get_section("doc:a"), FileSystemHandler())["hash"]

        result = insert_content(index, handler, "doc:a", "after", "new", expected_hash=expected)

        assert result["success"] is True
        assert handler.reads == 1

    def test_metadata_reads_through_the_given_handler(self, index: StructureIndex):
        handler = CountingHandler()

        result = get_section_metadata(index, "doc:a", handler)

        assert handler.reads == 1
        assert result["hash"] == read_section(index.get_section("doc:a"), handler)["hash"]


class TestInsertWithExpectedHash:
    def test_insert_accepts_hash_of_target_section(self, docs: Path):
        result = run(
            docs,
            "insert",
            "doc:a",
            "--position",
            "append",
            "--content",
            "more",
            "--expected-hash",
            read_hash(docs),
        )
        assert result.exit_code == 0, result.output
        assert "more" in (docs / "doc.adoc").read_text(encoding="utf-8")

    def test_insert_rejects_outdated_hash_and_writes_nothing(self, docs: Path):
        result = run(
            docs,
            "insert",
            "doc:a",
            "--position",
            "append",
            "--content",
            "more",
            "--expected-hash",
            "00000000",
        )

        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["success"] is False
        assert "Hash conflict" in payload["error"]
        assert payload["current_hash"] == read_hash(docs)
        assert (docs / "doc.adoc").read_text(encoding="utf-8") == DOC

    def test_mcp_insert_content_checks_expected_hash(self, docs: Path):
        insert = tool(docs, "insert_content")

        rejected = insert(path="doc:a", position="append", content="more", expected_hash="00000000")
        assert rejected["success"] is False
        assert (docs / "doc.adoc").read_text(encoding="utf-8") == DOC

        accepted = insert(
            path="doc:a", position="append", content="more", expected_hash=read_hash(docs)
        )
        assert accepted["success"] is True


class TestHashScope:
    """update returns section hashes, insert returns file hashes; the result says so."""

    def test_update_result_names_section_scope(self, docs: Path):
        result = json.loads(run(docs, "update", "doc:a", "--content", "new").stdout)
        assert result["hash_scope"] == "section"

    def test_insert_result_names_file_scope(self, docs: Path):
        result = json.loads(
            run(docs, "insert", "doc:a", "--position", "append", "--content", "more").stdout
        )
        assert result["hash_scope"] == "file"

    def test_help_explains_which_hash_is_expected(self, docs: Path):
        for command in ("update", "insert"):
            help_text = CliRunner().invoke(cli, [command, "--help"]).output
            assert "--expected-hash" in help_text
            assert "section" in help_text.lower()


class TestClearWarningOnlyWhenWritten:
    def test_no_warning_when_hash_check_fails(self, docs: Path):
        result = run(docs, "update", "doc:a", "--content", "", "--expected-hash", "00000000")
        assert result.exit_code == 1
        assert "will be cleared" not in result.stderr
        assert (docs / "doc.adoc").read_text(encoding="utf-8") == DOC

    def test_warning_when_section_is_cleared(self, docs: Path):
        result = run(docs, "update", "doc:a", "--content", "")
        assert result.exit_code == 0
        assert "Warning: Section content will be cleared" in result.stderr


class TestWriteExitCodes:
    """Only a missing section is 'path not found'; a missing file is a write error."""

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            ("Section 'doc:x' not found", 3),
            ("Hash conflict: expected 'a', but current is 'b'", 1),
            ("Failed to insert content: File not found: /docs/doc.adoc", 5),
            ("Failed to write file", 5),
        ],
    )
    def test_exit_code_for_error(self, error: str, expected: int):
        from dacli.cli import _write_exit_code

        assert _write_exit_code(error) == expected
