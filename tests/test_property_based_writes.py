"""Property-based tests for the write and search helpers.

Hypothesis generates many inputs to check the invariants that the example
tests of Issues #297, #298, #19 and #302 rely on.

Traceability: UC-03 (update section), UC-04 (search content),
UC-09 (insert content).
"""

import re

from hypothesis import given
from hypothesis import strategies as st

from dacli.asciidoc_parser import apply_level_offset
from dacli.services.content_service import _splice_block
from dacli.structure_index import StructureIndex

# Lines as file_content.splitlines(keepends=True) yields them
line_text = st.text(alphabet=st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")))
file_lines = st.lists(line_text.map(lambda text: text + "\n"), max_size=12)
# Content may hold any character, also separators other than the line feed
content_line = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\n\r")
)
content_text = st.lists(content_line, min_size=1, max_size=6).map("\n".join)
insert_position = st.integers(min_value=0, max_value=12)


def is_blank(line: str) -> bool:
    return not line.strip(" \t")


def core_of(content: str) -> str:
    """The content without the blank lines at its edges."""
    lines = content.split("\n")
    while lines and is_blank(lines[0]):
        lines.pop(0)
    while lines and is_blank(lines[-1]):
        lines.pop()
    return "\n".join(lines)


class TestSpliceBlockProperties:
    """Issues #297/#298: inserted content is a block of its own and nothing gets lost."""

    @given(file_lines, insert_position, content_text)
    def test_original_lines_survive_in_order(self, lines, at, content):
        at = min(at, len(lines))
        new_lines, _ = _splice_block(lines, at, content)

        remaining = iter(new_lines)
        assert all(line in remaining for line in lines)

    @given(file_lines, insert_position, content_text)
    def test_content_is_inserted_verbatim(self, lines, at, content):
        at = min(at, len(lines))
        new_lines, first_content_line = _splice_block(lines, at, content)
        core = core_of(content)

        if core.strip():
            file_lines_after = "".join(new_lines).split("\n")
            first = first_content_line - 1
            last = first + core.count("\n")
            assert "\n".join(file_lines_after[first : last + 1]) == core

    @given(file_lines, insert_position, content_text)
    def test_block_is_separated_from_its_neighbours(self, lines, at, content):
        at = min(at, len(lines))
        new_lines, first_content_line = _splice_block(lines, at, content)
        core = core_of(content)
        if not core.strip():
            return

        file_lines_after = "".join(new_lines).split("\n")[:-1]  # the text ends with a line feed
        first = first_content_line - 1
        last = first + core.count("\n")

        if first > 0:
            assert is_blank(file_lines_after[first - 1])
        if last + 1 < len(file_lines_after):
            assert is_blank(file_lines_after[last + 1])

    @given(file_lines, insert_position, content_text)
    def test_result_ends_with_a_line_feed(self, lines, at, content):
        at = min(at, len(lines))
        new_lines, _ = _splice_block(lines, at, content)
        assert all(chunk.endswith("\n") for chunk in new_lines)


class TestLevelOffsetProperties:
    """Issue #19: the include option leveloffset."""

    @given(st.integers(min_value=-9, max_value=9), st.integers(min_value=0, max_value=9))
    def test_relative_offsets_add_up(self, current, delta):
        assert apply_level_offset(f"+{delta}", current) == current + delta
        assert apply_level_offset(f"-{delta}", current) == current - delta

    @given(st.integers(min_value=-9, max_value=9), st.integers(min_value=0, max_value=9))
    def test_absolute_offset_replaces_current(self, current, value):
        assert apply_level_offset(str(value), current) == value

    @given(st.integers(min_value=-9, max_value=9), st.text())
    def test_any_other_value_leaves_offset_unchanged_or_is_a_number(self, current, option):
        result = apply_level_offset(option, current)
        assert isinstance(result, int)
        if not re.fullmatch(r"\s*[+-]?\d+\s*", option):
            assert result == current

    @given(st.integers(min_value=-9, max_value=9))
    def test_missing_option_leaves_offset_unchanged(self, current):
        assert apply_level_offset(None, current) == current


class TestWholeWordMatcherProperties:
    """Issue #302: the query is literal and never matches inside a longer word."""

    word = st.text(alphabet="abcXYZ019-_", min_size=1, max_size=6)

    @given(st.text(min_size=1), st.text())
    def test_any_query_is_accepted(self, query, text):
        find = StructureIndex._build_matcher(query, case_sensitive=True, whole_word=True)
        assert find(text) >= -1

    @given(word, word, word)
    def test_never_matches_inside_a_longer_word(self, prefix, query, suffix):
        """Text made of word characters only holds no word boundary inside."""
        find = StructureIndex._build_matcher(query, case_sensitive=True, whole_word=True)
        assert find(prefix + query) == -1
        assert find(query + suffix) == -1
        assert find(prefix + query + suffix) == -1

    @given(word)
    def test_matches_the_word_between_spaces(self, query):
        find = StructureIndex._build_matcher(query, case_sensitive=True, whole_word=True)
        assert find(f"see {query} here") == 4

    @given(st.text(min_size=1), st.text())
    def test_a_match_is_always_a_literal_occurrence(self, query, text):
        find = StructureIndex._build_matcher(query, case_sensitive=True, whole_word=True)
        position = find(text)
        if position >= 0:
            assert text[position : position + len(query)] == query
