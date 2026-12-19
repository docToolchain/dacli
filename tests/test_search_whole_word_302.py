"""Tests for Issue #302: search for an ID without matching longer IDs.

search matches substrings, so "R-021" also finds "ADR-021" and "CR-021", and a
title that merely contains the ID outranks the section that was meant. With
whole-word matching the query matches only where no letter, digit, underscore
or hyphen touches it.

Traceability: UC-04 (search content).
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
from dacli.structure_index import StructureIndex

DECISIONS = (
    "= Decisions\n\n== ADR-021 Use a cache\n\nWe cache results.\n\n"
    "== Risks\n\n=== Stale data\n\nSee R-021 in the risk list.\n"
)


def build(docs: Path) -> StructureIndex:
    index = StructureIndex()
    build_index(
        docs,
        index,
        AsciidocStructureParser(base_path=docs),
        MarkdownStructureParser(base_path=docs),
    )
    return index


def index_of(tmp_path: Path, text: str) -> StructureIndex:
    (tmp_path / "doc.adoc").write_text(text, encoding="utf-8")
    return build(tmp_path)


def paths(results) -> list[str]:
    return [result.path for result in results]


class TestWholeWordSearch:
    def test_id_does_not_match_longer_id(self, tmp_path: Path):
        index = index_of(tmp_path, DECISIONS)
        assert paths(index.search("R-021", whole_word=True)) == ["doc:risks.stale-data"]

    def test_default_search_still_matches_substrings(self, tmp_path: Path):
        index = index_of(tmp_path, DECISIONS)
        assert paths(index.search("R-021")) == ["doc:adr-021-use-a-cache", "doc:risks.stale-data"]

    @pytest.mark.parametrize(
        "text",
        ["R-021", "See R-021.", "(R-021)", "R-021, R-022", "risk R-021\nnext line", "r-021"],
    )
    def test_matches_where_nothing_extends_the_word(self, tmp_path: Path, text: str):
        index = index_of(tmp_path, f"= Doc\n\n== A\n\n{text}\n")
        assert paths(index.search("R-021", whole_word=True)) == ["doc:a"]

    @pytest.mark.parametrize(
        "text", ["ADR-021", "CR-021", "R-0215", "R-021-a", "R-021_x", "ÄR-021"]
    )
    def test_does_not_match_inside_a_longer_word(self, tmp_path: Path, text: str):
        index = index_of(tmp_path, f"= Doc\n\n== A\n\n{text}\n")
        assert index.search("R-021", whole_word=True) == []

    def test_title_match_ranks_above_content_match(self, tmp_path: Path):
        index = index_of(
            tmp_path, "= Doc\n\n== Other\n\nmentions R-021 here\n\n== R-021 Stale data\n\ntext\n"
        )
        assert paths(index.search("R-021", whole_word=True)) == [
            "doc:r-021-stale-data",
            "doc:other",
        ]

    def test_context_and_line_point_at_the_whole_word_match(self, tmp_path: Path):
        index = index_of(tmp_path, "= Doc\n\n== A\n\nADR-021 first\n\nthen R-021 follows\n")
        [result] = index.search("R-021", whole_word=True)
        assert result.line == 7
        assert "then R-021 follows" in result.context

    def test_case_sensitive_whole_word(self, tmp_path: Path):
        index = index_of(tmp_path, "= Doc\n\n== A\n\nr-021\n")
        assert index.search("R-021", whole_word=True, case_sensitive=True) == []

    @pytest.mark.parametrize("query", ["a.c", "(", "[a-z]+", "R-021\\", ".*", "a|b"])
    def test_query_is_taken_literally(self, tmp_path: Path, query: str):
        """The query is never interpreted as a regular expression."""
        index = index_of(tmp_path, "= Doc\n\n== A\n\nabc R-021 xyz\n")
        assert index.search(query, whole_word=True) == []

    def test_literal_special_characters_are_found(self, tmp_path: Path):
        index = index_of(tmp_path, "= Doc\n\n== A\n\ncall f(x) or a.c here\n")
        assert paths(index.search("a.c", whole_word=True)) == ["doc:a"]
        assert paths(index.search("f(x)", whole_word=True)) == ["doc:a"]

    def test_scope_and_limit_apply(self, tmp_path: Path):
        index = index_of(tmp_path, DECISIONS)
        assert index.search("R-021", whole_word=True, scope="doc:adr") == []
        assert index.search("R-021", whole_word=True, max_results=0) == []


class TestInterfaces:
    def test_cli_word_option(self, tmp_path: Path):
        (tmp_path / "doc.adoc").write_text(DECISIONS, encoding="utf-8")
        result = CliRunner().invoke(
            cli, ["--docs-root", str(tmp_path), "search", "R-021", "--word"]
        )
        assert result.exit_code == 0, result.output
        assert "doc:risks.stale-data" in result.output
        assert "doc:adr-021-use-a-cache" not in result.output

    def test_cli_help_explains_word_option(self):
        help_text = CliRunner().invoke(cli, ["search", "--help"]).output
        assert "--word" in help_text

    def test_mcp_whole_word_parameter(self, tmp_path: Path):
        (tmp_path / "doc.adoc").write_text(DECISIONS, encoding="utf-8")
        search = asyncio.run(create_mcp_server(tmp_path).get_tool("search")).fn

        exact = search(query="R-021", whole_word=True)
        assert [r["path"] for r in exact["results"]] == ["doc:risks.stale-data"]

        default = search(query="R-021")
        assert len(default["results"]) == 2
