"""A write to one section must leave the rest of the file as it was.

A section ends where the next heading's block starts. That block includes
the lines that wrap or describe the heading: a conditional directive that
opens directly above it, comment lines and block metadata. A section also
never holds one half of a conditional block: it ends above an `endif` whose
`ifdef` stands above the section, and above an `ifdef` that is closed below it.

Found by the independent review of the branch. Traceability: UC-02 (read
section), UC-03 (update section), UC-09 (insert content), REL-3 (data
integrity), Issue #297.
"""

import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.file_handler import FileSystemHandler
from dacli.index_builder import build_index
from dacli.markdown_parser import MarkdownStructureParser
from dacli.services import insert_content, read_section, update_section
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


def content_of(docs: Path, path: str) -> str:
    return read_section(build(docs).get_section(path), FileSystemHandler())["content"]


def update(docs: Path, path: str, content: str) -> dict:
    return update_section(
        index=build(docs), file_handler=FileSystemHandler(), path=path, content=content
    )


def insert(docs: Path, path: str, position: str, content: str) -> dict:
    return insert_content(
        index=build(docs),
        file_handler=FileSystemHandler(),
        path=path,
        position=position,
        content=content,
    )


@pytest.fixture
def doc(tmp_path: Path):
    """Write doc.adoc and return a function that reads it back."""

    def write(text: str) -> Path:
        (tmp_path / "doc.adoc").write_text(text, encoding="utf-8")
        return tmp_path

    return write


def text_of(docs: Path, name: str = "doc.adoc") -> str:
    return (docs / name).read_text(encoding="utf-8")


WRAPPED = "= Doc\n:foo:\n\n== P\n\np text\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n"
HIDDEN = "= Doc\n\n== P\n\np text\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n\n== R\n\nr text\n"
SPANNING = "= Doc\n:foo:\n\n== P\n\nintro\n\nifdef::foo[]\ncond p\n\n== Q\n\nq text\nendif::[]\n"
INSIDE = "= Doc\n:foo:\n\n== P\n\nifdef::foo[]\ncond text\nendif::[]\n\ntail\n\n== R\n\nr\n"


class TestConditionalThatWrapsTheNextHeading:
    """`ifdef::foo[]` directly above `== Q` belongs to Q, `endif::[]` closes it below Q."""

    def test_section_ends_above_the_opening_directive(self, doc):
        assert content_of(doc(WRAPPED), "doc:p") == "== P\n\np text\n"

    def test_update_keeps_the_opening_directive(self, doc):
        docs = doc(WRAPPED)
        assert update(docs, "doc:p", "new p")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\nnew p\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n"
        )

    @pytest.mark.parametrize("position", ["after", "append"])
    def test_insert_after_goes_above_the_opening_directive(self, doc, position: str):
        docs = doc(WRAPPED)
        assert insert(docs, "doc:p", position, "added")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\np text\n\nadded\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n"
        )

    def test_insert_before_the_wrapped_section_goes_above_its_directive(self, doc):
        docs = doc(WRAPPED)
        assert insert(docs, "doc:q", "before", "added")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\np text\n\nadded\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n"
        )

    def test_wrapped_section_ends_above_its_closing_directive(self, doc):
        assert content_of(doc(WRAPPED), "doc:q") == "== Q\n\nq text"

    def test_update_of_the_wrapped_section_keeps_the_closing_directive(self, doc):
        docs = doc(WRAPPED)
        assert update(docs, "doc:q", "new q")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\np text\n\nifdef::foo[]\n== Q\n\nnew q\n\nendif::[]\n"
        )

    def test_insert_after_the_wrapped_section_stays_inside_the_conditional(self, doc):
        docs = doc(WRAPPED)
        assert insert(docs, "doc:q", "after", "added")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\np text\n\nifdef::foo[]\n== Q\n\nq text\n\nadded\n\nendif::[]\n"
        )


class TestHiddenSectionBelow:
    """A heading that a conditional hides still ends the section above it."""

    def test_section_ends_above_the_hidden_block(self, doc):
        assert content_of(doc(HIDDEN), "doc:p") == "== P\n\np text\n"

    def test_update_keeps_the_hidden_block(self, doc):
        docs = doc(HIDDEN)
        assert update(docs, "doc:p", "new p")["success"] is True
        assert text_of(docs) == HIDDEN.replace("p text", "new p")

    def test_insert_after_goes_above_the_hidden_block(self, doc):
        docs = doc(HIDDEN)
        assert insert(docs, "doc:p", "after", "added")["success"] is True
        assert text_of(docs) == HIDDEN.replace("p text\n", "p text\n\nadded\n")

    def test_hidden_heading_is_no_section(self, doc):
        index = build(doc(HIDDEN))
        assert index.get_section("doc:q") is None
        assert index.get_section("doc:r").source_location.line == 13


class TestConditionalAcrossAHeading:
    """A conditional that opens in one section and closes in the next belongs to neither."""

    def test_section_ends_above_the_directive_it_does_not_close(self, doc):
        assert content_of(doc(SPANNING), "doc:p") == "== P\n\nintro\n"

    def test_update_keeps_both_directives(self, doc):
        docs = doc(SPANNING)
        assert update(docs, "doc:p", "new p")["success"] is True
        assert update(docs, "doc:q", "new q")["success"] is True
        assert text_of(docs) == (
            "= Doc\n:foo:\n\n== P\n\nnew p\n\nifdef::foo[]\ncond p\n\n== Q\n\nnew q\n\nendif::[]\n"
        )


class TestConditionalInsideASection:
    """A conditional block that opens and closes within a section is its content."""

    def test_section_keeps_its_own_conditional_block(self, doc):
        assert content_of(doc(INSIDE), "doc:p") == (
            "== P\n\nifdef::foo[]\ncond text\nendif::[]\n\ntail\n"
        )

    def test_single_line_conditional_is_content(self, doc):
        docs = doc("= Doc\n\n== P\n\np text\nifdef::foo[only with foo]\n\n== R\n\nr\n")
        assert content_of(docs, "doc:p") == "== P\n\np text\nifdef::foo[only with foo]\n"


class TestConditionalInAnIncludedFile:
    """Included files are not filtered; their directive lines are protected all the same."""

    @pytest.fixture
    def docs(self, tmp_path: Path) -> Path:
        (tmp_path / "doc.adoc").write_text("= Doc\n\ninclude::part.adoc[]\n", encoding="utf-8")
        (tmp_path / "part.adoc").write_text(
            "== P\n\np text\n\nifdef::foo[]\n== Q\n\nq text\nendif::[]\n", encoding="utf-8"
        )
        return tmp_path

    def test_updates_keep_both_directives(self, docs: Path):
        assert update(docs, "doc:p", "new p")["success"] is True
        assert update(docs, "doc:q", "new q")["success"] is True
        assert text_of(docs, "part.adoc") == (
            "== P\n\nnew p\n\nifdef::foo[]\n== Q\n\nnew q\n\nendif::[]\n"
        )

    def test_new_hash_is_the_section_hash_when_the_content_adds_a_wrapped_heading(self, docs: Path):
        """The file is parsed alone to compute new_hash; there the conditional is evaluated."""
        result = update(docs, "doc:p", "new p\n\nifdef::bar[]\n=== Sub\n\nsub\nendif::[]")

        section = build(docs).get_section("doc:p")
        assert result["new_hash"] == read_section(section, FileSystemHandler())["hash"]


class TestCommentNextToBlockMetadata:
    """Issue #297: a comment line above or below an anchor does not cut it off its heading."""

    ABOVE = "= Doc\n\n== A\n\ntext a\n\n// see ADR\n[[b]]\n== B\n\ntext b\n"
    BETWEEN = "= Doc\n\n== A\n\ntext a\n\n[[b]]\n// see ADR\n== B\n\ntext b\n"

    @pytest.mark.parametrize("text", [ABOVE, BETWEEN])
    def test_section_ends_above_comment_and_anchor(self, doc, text: str):
        assert content_of(doc(text), "doc:a") == "== A\n\ntext a\n"

    @pytest.mark.parametrize("text", [ABOVE, BETWEEN])
    def test_update_keeps_comment_and_anchor(self, doc, text: str):
        docs = doc(text)
        assert update(docs, "doc:a", "new a")["success"] is True
        assert text_of(docs) == text.replace("text a", "new a")

    def test_insert_after_goes_above_comment_and_anchor(self, doc):
        docs = doc(self.ABOVE)
        assert insert(docs, "doc:a", "after", "== New\n\nx")["success"] is True
        assert text_of(docs) == (
            "= Doc\n\n== A\n\ntext a\n\n== New\n\nx\n\n// see ADR\n[[b]]\n== B\n\ntext b\n"
        )

    def test_comment_alone_above_a_heading_belongs_to_it(self, doc):
        docs = doc("= Doc\n\n== A\n\ntext a\n\n// about B\n== B\n\ntext b\n")
        assert content_of(docs, "doc:a") == "== A\n\ntext a\n"

    def test_comment_inside_a_paragraph_stays_text(self, doc):
        docs = doc("= Doc\n\n== A\n\ntext a\n// aside\n[1] Fowler\n== B\n\ntext b\n")
        assert content_of(docs, "doc:a") == "== A\n\ntext a\n// aside\n[1] Fowler"


# --- Property: a write changes the named section and nothing else (REL-3) ---

# How a section is dressed: lines above its heading, and a line that closes it
DRESSINGS = {
    "plain": ([], []),
    "anchor": (["[[s{n}]]"], []),
    "comment_anchor": (["// note {n}", "[[s{n}]]"], []),
    "anchor_comment": (["[[s{n}]]", "// note {n}"], []),
    "wrapped": (["ifdef::foo[]"], ["endif::[]"]),
    "wrapped_anchor": (["ifdef::foo[]", "[[s{n}]]"], ["endif::[]"]),
    "hidden": (["ifndef::foo[]"], ["endif::[]"]),
}
BODIES = [
    ["text {n}"],
    ["text {n}", "", "more {n}"],
    ["ifdef::foo[]", "cond {n}", "endif::[]", "", "tail {n}"],
    ["----", "== no heading {n}", "----"],
    ["* item {n}", "* [x] done {n}"],
]

section_specs = st.lists(
    st.tuples(st.sampled_from(sorted(DRESSINGS)), st.integers(0, len(BODIES) - 1)),
    min_size=1,
    max_size=5,
)


def render(specs) -> tuple[str, list[dict]]:
    """Build a document; return its text and, per section, the lines that make it up."""
    lines = ["= Doc", ":foo:", ""]
    parts = []
    for n, (dressing, body_index) in enumerate(specs, start=1):
        above, below = DRESSINGS[dressing]
        part = {
            "path": f"doc:s{n}",
            "visible": dressing != "hidden",
            "above": [line.format(n=n) for line in above],
            "heading": f"== S{n}",
            "body": [line.format(n=n) for line in BODIES[body_index]],
            "below": list(below),
        }
        parts.append(part)
        lines += [*part["above"], part["heading"], "", *part["body"], *part["below"], ""]
    return "\n".join(lines) + "\n", parts


def expected_lines(parts, target: int, body=None, before=None, after=None) -> list[str]:
    """The non-blank lines of the document after one write to parts[target]."""
    result = ["= Doc", ":foo:"]
    for i, part in enumerate(parts):
        hit = i == target
        result += [before] if hit and before else []
        result += [*part["above"], part["heading"]]
        result += [body] if hit and body else [line for line in part["body"] if line.strip()]
        result += [after] if hit and after else []
        result += part["below"]
    return result


def non_blank(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


@settings(max_examples=60, deadline=None)
@given(section_specs, st.data())
def test_a_write_changes_the_named_section_and_nothing_else(specs, data):
    text, parts = render(specs)
    visible = [i for i, part in enumerate(parts) if part["visible"]]
    if not visible:
        return
    target = data.draw(st.sampled_from(visible))
    path = parts[target]["path"]

    with tempfile.TemporaryDirectory() as folder:
        docs = Path(folder)
        doc_file = docs / "doc.adoc"

        doc_file.write_text(text, encoding="utf-8")
        assert sorted(p["path"] for p in parts if p["visible"]) == sorted(
            path for path in build(docs)._path_to_section if path != "doc"
        )

        assert update(docs, path, "changed")["success"] is True
        after_update = doc_file.read_text(encoding="utf-8")
        assert non_blank(after_update) == expected_lines(parts, target, body="changed")

        doc_file.write_text(text, encoding="utf-8")
        assert insert(docs, path, "before", "inserted")["success"] is True
        after_before = doc_file.read_text(encoding="utf-8")
        assert non_blank(after_before) == expected_lines(parts, target, before="inserted")

        doc_file.write_text(text, encoding="utf-8")
        assert insert(docs, path, "after", "inserted")["success"] is True
        after_after = doc_file.read_text(encoding="utf-8")
        assert non_blank(after_after) == expected_lines(parts, target, after="inserted")
