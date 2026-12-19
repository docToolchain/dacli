"""Tests for Issue #303: structured output keeps non-ASCII characters readable.

JSON output escaped every non-ASCII character as \\uXXXX, YAML output as \\xXX.
For German or French documentation that makes the output hard to read and
several times longer, which costs tokens when an LLM reads it.

Traceability: UC-04 (search content), CLI specification (output formats).
"""

import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from dacli.cli import cli

DOC = "= Doc\n\n== Übersicht\n\nGrößere Änderungen für Übersetzer. 日本語 → ok\n"


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    (tmp_path / "doc.adoc").write_text(DOC, encoding="utf-8")
    return tmp_path


def search(docs: Path, *options: str, runner: CliRunner | None = None):
    runner = runner or CliRunner()
    return runner.invoke(cli, ["--docs-root", str(docs), *options, "search", "Größere"])


class TestJsonOutput:
    @pytest.mark.parametrize("options", [["--format", "json"], ["--format", "json", "--pretty"]])
    def test_non_ascii_characters_are_written_as_they_are(self, docs: Path, options: list[str]):
        result = search(docs, *options)
        assert result.exit_code == 0, result.output
        assert "Größere Änderungen für Übersetzer. 日本語 →" in result.stdout
        assert "doc:übersicht" in result.stdout
        assert "\\u" not in result.stdout

    def test_output_is_still_valid_json(self, docs: Path):
        data = json.loads(search(docs, "--format", "json").stdout)
        assert data["query"] == "Größere"
        assert data["results"][0]["path"] == "doc:übersicht"

    def test_ascii_escapes_remain_when_the_stream_is_not_utf8(self, docs: Path):
        """A stream that cannot carry every character must not make dacli crash."""
        runner = CliRunner(charset="cp1252", env={"PYTHONIOENCODING": "cp1252"})
        result = search(docs, "--format", "json", runner=runner)
        assert result.exit_code == 0, result.output
        assert result.stdout.isascii()
        assert json.loads(result.stdout)["query"] == "Größere"


class TestYamlOutput:
    def test_non_ascii_characters_are_written_as_they_are(self, docs: Path):
        result = search(docs, "--format", "yaml")
        assert result.exit_code == 0, result.output
        assert "Größere Änderungen für Übersetzer. 日本語 →" in result.stdout
        assert "\\x" not in result.stdout

    def test_output_is_still_valid_yaml(self, docs: Path):
        data = yaml.safe_load(search(docs, "--format", "yaml").stdout)
        assert data["results"][0]["path"] == "doc:übersicht"

    def test_escapes_remain_when_the_stream_is_not_utf8(self, docs: Path):
        runner = CliRunner(charset="cp1252", env={"PYTHONIOENCODING": "cp1252"})
        result = search(docs, "--format", "yaml", runner=runner)
        assert result.exit_code == 0, result.output
        assert result.stdout.isascii()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a file name that is not valid UTF-8")
class TestUndecodableNames:
    """A file name that is not valid UTF-8 reaches Python as a lone surrogate.

    Such a character cannot be written as UTF-8. Output must fall back to an
    escape instead of failing (found in review).
    """

    @pytest.fixture
    def docs(self, tmp_path: Path) -> Path:
        with open(os.fsencode(tmp_path) + b"/b\xffad.adoc", "wb") as handle:
            handle.write(b"= Doc\n\n== A\n\ntext\n")
        return tmp_path

    @pytest.mark.parametrize("output_format", ["json", "yaml", "text"])
    def test_structure_does_not_fail(self, docs: Path, output_format: str):
        result = CliRunner().invoke(
            cli, ["--docs-root", str(docs), "--format", output_format, "structure"]
        )
        assert result.exit_code == 0, result.output
        assert "ad:a" in result.stdout

    def test_json_stays_parseable(self, docs: Path):
        result = CliRunner().invoke(
            cli, ["--docs-root", str(docs), "--format", "json", "structure"]
        )
        data = json.loads(result.stdout)
        assert data["sections"][0]["path"] == "b\udcffad"

    def test_query_with_lone_surrogate(self, docs: Path):
        """In a C locale, a non-ASCII argument arrives as lone surrogates."""
        result = CliRunner().invoke(
            cli, ["--docs-root", str(docs), "--format", "json", "search", "\udcc3\udca4"]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["total_results"] == 0
