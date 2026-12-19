"""Tests for Issue #301: --content must not corrupt code examples unnoticed.

insert/update --content turns the two-character sequences \\n, \\t and \\r into
control characters. That helps when a shell cannot pass newlines, but it
changes source code examples that contain these sequences literally. --raw
switches the processing off, and --help documents all ways to pass content.

Traceability: UC-03 (update section), UC-09 (insert content).
"""

from pathlib import Path

import pytest
from click.testing import CliRunner

from dacli.cli import cli

DOC = "= Doc\n\n== A\n\ntext a\n"
CODE = '[source,python]\n----\nprint("a\\nb\\tc")\n----'


@pytest.fixture
def doc(tmp_path: Path) -> Path:
    path = tmp_path / "doc.adoc"
    path.write_text(DOC, encoding="utf-8")
    return path


def run(doc: Path, *args: str, stdin: str | None = None):
    return CliRunner().invoke(cli, ["--docs-root", str(doc.parent), *args], input=stdin)


class TestRawContent:
    def test_insert_raw_keeps_escape_sequences(self, doc: Path):
        result = run(doc, "insert", "doc:a", "--position", "append", "--raw", "--content", CODE)
        assert result.exit_code == 0, result.output
        assert doc.read_text(encoding="utf-8") == DOC + "\n" + CODE + "\n"

    def test_update_raw_keeps_escape_sequences(self, doc: Path):
        result = run(doc, "update", "doc:a", "--raw", "--content", CODE)
        assert result.exit_code == 0, result.output
        assert doc.read_text(encoding="utf-8") == "= Doc\n\n== A\n\n" + CODE + "\n\n"

    def test_raw_keeps_double_backslashes(self, doc: Path):
        run(doc, "insert", "doc:a", "--position", "append", "--raw", "--content", r"C:\\temp\new")
        assert r"C:\\temp\new" in doc.read_text(encoding="utf-8")


class TestExistingWaysStillWork:
    def test_escape_sequences_are_processed_by_default(self, doc: Path):
        run(doc, "insert", "doc:a", "--position", "append", "--content", r"line 1\nline 2")
        assert "line 1\nline 2\n" in doc.read_text(encoding="utf-8")

    def test_double_backslash_gives_literal_sequence(self, doc: Path):
        run(doc, "insert", "doc:a", "--position", "append", "--content", r'print("a\\nb")')
        assert r'print("a\nb")' in doc.read_text(encoding="utf-8")

    def test_stdin_is_taken_verbatim(self, doc: Path):
        result = run(doc, "insert", "doc:a", "--position", "append", "--content", "-", stdin=CODE)
        assert result.exit_code == 0, result.output
        assert doc.read_text(encoding="utf-8") == DOC + "\n" + CODE + "\n"


class TestHelpDocumentsContentInput:
    @pytest.mark.parametrize("command", ["insert", "update"])
    def test_help_names_escapes_raw_and_stdin(self, command: str):
        help_text = " ".join(CliRunner().invoke(cli, [command, "--help"]).output.split())
        assert "--raw" in help_text
        assert r"\n" in help_text  # escape processing is mentioned
        assert r"\\" in help_text  # and how to write a literal backslash
        assert "--content -" in help_text  # and stdin
        assert "stdin" in help_text
