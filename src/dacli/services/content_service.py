"""Content service for section updates and inserts.

Provides shared logic for CLI and MCP content manipulation operations.
"""

import hashlib
import re
from collections.abc import Iterator
from pathlib import Path

from dacli.asciidoc_parser import (
    AsciidocStructureParser,
    CircularIncludeError,
    heading_block_start,
)
from dacli.file_handler import FileReadError, FileSystemHandler, FileWriteError
from dacli.markdown_parser import MarkdownStructureParser
from dacli.models import Section
from dacli.structure_index import StructureIndex

INSERT_POSITIONS = ("before", "after", "append")
ASCIIDOC_SUFFIXES = (".adoc", ".asciidoc")

# Blank lines at the start and at the end of content. Only line feeds count
# as line ends; every other character belongs to the content.
LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\r?\n)+")
TRAILING_BLANK_LINES = re.compile(r"(?:\r?\n[ \t]*)+\Z")


def compute_hash(content: str) -> str:
    """Compute MD5 hash (first 8 chars) for optimistic locking.

    Args:
        content: The content to hash.

    Returns:
        First 8 characters of MD5 hex digest.
    """
    return hashlib.md5(content.encode("utf-8")).hexdigest()[:8]


def _get_section_end_line(section, file_path: Path, file_handler: FileSystemHandler) -> int:
    """Get the end line of a section.

    If the section has an end_line in source_location, use that.
    Otherwise, calculate based on next section or file length.

    Args:
        section: The section object.
        file_path: Path to the file.
        file_handler: File system handler.

    Returns:
        The line number where the section ends.
    """
    # Use end_line if available
    if section.source_location.end_line is not None:
        return section.source_location.end_line

    # Fallback: read file and calculate
    try:
        content = file_handler.read_file(file_path)
        total_lines = len(content.splitlines())
        return total_lines
    except FileReadError:
        return section.source_location.line


def compute_section_hash(section: Section, file_handler: FileSystemHandler) -> str:
    """Compute the hash of a section for optimistic locking.

    This is the hash that update_section and insert_content compare with
    expected_hash. Read operations return it so that a client can read,
    modify and write without a conflicting change going unnoticed (Issue #299).

    Args:
        section: The section to hash.
        file_handler: File system handler for I/O.

    Returns:
        Hash of the section's lines as they are in the file now.

    Raises:
        FileReadError: If the source file cannot be read.
    """
    text = file_handler.read_file(section.source_location.file)
    return _hash_of_section_lines(section, text.splitlines(keepends=True))


def _hash_of_section_lines(section: Section, lines: list[str]) -> str:
    """Hash the lines of a section.

    Args:
        section: The section to hash.
        lines: All lines of the section's file, with their line ends.
    """
    start_line = section.source_location.line
    end_line = section.source_location.end_line
    if end_line is None:
        end_line = len(lines)
    return compute_hash("".join(lines[start_line - 1 : end_line]))


def _walk(sections: list[Section]) -> Iterator[Section]:
    """Yield sections and all their descendants."""
    for section in sections:
        yield section
        yield from _walk(section.children)


def _hash_of_section_at(
    file_path: Path, start_line: int, file_handler: FileSystemHandler
) -> str | None:
    """Compute the hash of the section that starts at a line, from the file as it is now.

    After a write the index no longer describes the file. The section may
    have become shorter than the written text: it ends above the first
    heading in that text. Parsing the file again gives the range that the
    next read will see, and with it the hash that read will return.

    Args:
        file_path: The file that was written.
        start_line: 1-based line of the section heading.
        file_handler: File system handler for I/O.

    Returns:
        The section hash, or None if the file cannot be parsed or holds no
        section at that line.
    """
    if file_path.suffix.lower() in ASCIIDOC_SUFFIXES:
        parser = AsciidocStructureParser(base_path=file_path.parent)
    else:
        parser = MarkdownStructureParser(base_path=file_path.parent)
    try:
        document = parser.parse_file(file_path)
        target = file_path.resolve()
        for section in _walk(document.sections):
            location = section.source_location
            if location.line == start_line and location.file.resolve() == target:
                return compute_section_hash(section, file_handler)
    except (OSError, ValueError, CircularIncludeError, FileReadError):
        return None
    return None


def _hash_conflict(expected_hash: str, current_hash: str) -> dict:
    """Build the error result for a failed optimistic-locking check."""
    return {
        "success": False,
        "error": f"Hash conflict: expected '{expected_hash}', but current is '{current_hash}'",
        "current_hash": current_hash,
    }


def read_section(section: Section, file_handler: FileSystemHandler) -> dict:
    """Read the content of a section from its source file.

    Args:
        section: The section to read.
        file_handler: File system handler for I/O.

    Returns:
        Dictionary with path, title, content, location (file, start_line,
        end_line), format ('asciidoc' or 'markdown') and hash (the section
        hash to pass as expected_hash, Issue #299).

    Raises:
        FileReadError: If the source file cannot be read.
    """
    file_path = section.source_location.file
    # One read for content and hash: both must describe the same file state.
    text = file_handler.read_file(file_path)
    lines = text.splitlines()

    start_line = section.source_location.line
    end_line = section.source_location.end_line
    if end_line is None:
        end_line = len(lines)

    is_asciidoc = file_path.suffix.lower() in ASCIIDOC_SUFFIXES
    return {
        "path": section.path,
        "title": section.title,
        "content": "\n".join(lines[start_line - 1 : end_line]),
        "location": {
            "file": str(file_path),
            "start_line": start_line,
            "end_line": end_line,
        },
        "format": "asciidoc" if is_asciidoc else "markdown",
        "hash": _hash_of_section_lines(section, text.splitlines(keepends=True)),
    }


def update_section(
    index: StructureIndex,
    file_handler: FileSystemHandler,
    path: str,
    content: str,
    preserve_title: bool = True,
    expected_hash: str | None = None,
) -> dict:
    """Update the content of a section.

    Args:
        index: The structure index.
        file_handler: File system handler for I/O.
        path: Hierarchical path to the section.
        content: New section content.
        preserve_title: Whether to preserve the original section title.
        expected_hash: Optional hash for optimistic locking.

    Returns:
        Dictionary with:
        - success: True if update succeeded
        - path: The normalized section path
        - location: dict with file and line
        - previous_hash: Hash of the section before update
        - new_hash: Hash of the section after update
        - hash_scope: "section" (both hashes can be used as expected_hash)

        Or error dict if failed:
        - success: False
        - error: Error message
        - current_hash: (optional) Current hash if conflict
    """
    normalized_path = path.lstrip("/")

    section = index.get_section(normalized_path)
    if section is None:
        return {"success": False, "error": f"Section '{normalized_path}' not found"}

    file_path = section.source_location.file
    start_line = section.source_location.line
    end_line = _get_section_end_line(section, file_path, file_handler)

    # Compute hash of the current content for optimistic locking
    try:
        previous_hash = compute_section_hash(section, file_handler)
    except FileReadError:
        previous_hash = ""

    # Check for conflict if expected_hash is provided
    if expected_hash is not None and expected_hash != previous_hash:
        return _hash_conflict(expected_hash, previous_hash)

    # Issue #19: The heading in the file has the level it had before an
    # include with leveloffset shifted it.
    source_level = section.level - section.level_offset

    # Prepare content
    new_content = content
    if preserve_title:
        stripped_content = new_content.lstrip()
        has_explicit_title = stripped_content.startswith("=") or stripped_content.startswith("#")

        # If content has a heading, strip it (we always use the original title)
        if has_explicit_title:
            content_lines = stripped_content.split("\n", 1)
            if len(content_lines) > 1:
                # Keep content after heading, strip leading newlines
                new_content = content_lines[1].lstrip("\n")
            else:
                new_content = ""  # Content was just the heading

        # Always prepend the original title when preserve_title is True
        file_ext = file_path.suffix.lower()
        if file_ext in (".adoc", ".asciidoc"):
            # AsciiDoc: level 0 = "=", level 1 = "==", etc.
            level_markers = "=" * (source_level + 1)
        else:
            # Markdown: level 1 = "#", level 2 = "##", etc.
            level_markers = "#" * source_level
        new_content = f"{level_markers} {section.title}\n\n{new_content}"
    else:
        # Issue #195: When preserve_title is False, content must include a title
        # to maintain document structure
        stripped_content = new_content.lstrip()
        has_title = stripped_content.startswith("=") or stripped_content.startswith("#")
        if not has_title:
            return {
                "success": False,
                "error": (
                    "Content must include a section title when preserve_title is false. "
                    "Expected content to start with '=' (AsciiDoc) or '#' (Markdown)."
                ),
            }
        # The section starts with its heading: drop blank lines above it, so
        # that the heading stays on the section's first line.
        new_content = stripped_content

        # Issue #217 / #245: Reject heading level changes
        first_line = stripped_content.split("\n", 1)[0]
        if stripped_content.startswith("="):
            new_level = len(first_line) - len(first_line.lstrip("="))
            new_level = new_level - 1  # AsciiDoc: "=" = level 0, "==" = level 1
        else:
            new_level = len(first_line) - len(first_line.lstrip("#"))

        # Issue #245: Always reject heading level changes to prevent
        # hierarchy corruption, even for sections without children.
        if new_level != source_level:
            if section.children:
                reason = (
                    f"because section '{normalized_path}' has "
                    f"{len(section.children)} child section(s). "
                    "Remove or relocate child sections first."
                )
            else:
                reason = (
                    "because it would corrupt the document hierarchy. "
                    f"Section '{normalized_path}' must remain at "
                    f"heading level {source_level}."
                )
            return {
                "success": False,
                "error": (
                    f"Cannot change heading level from {source_level} to {new_level} {reason}"
                    f"{_level_offset_hint(section, file_path)}"
                ),
            }

    # Ensure content ends with blank line (two newlines) to separate from next section
    # Issue #194: Preserve blank lines between sections
    if not new_content.endswith("\n\n"):
        if new_content.endswith("\n"):
            new_content += "\n"
        else:
            new_content += "\n\n"

    # Perform update
    try:
        file_handler.update_section(
            path=file_path,
            start_line=start_line,
            end_line=end_line,
            new_content=new_content,
        )
        # Issue #299: new_hash is the hash the next read returns. If the new
        # content holds sub-headings, the section ends above the first one.
        new_hash = _hash_of_section_at(file_path, start_line, file_handler)
        if new_hash is None:
            new_hash = compute_hash(new_content)
        return {
            "success": True,
            "path": normalized_path,
            "location": {
                "file": str(file_path),
                "line": start_line,
            },
            "previous_hash": previous_hash,
            "new_hash": new_hash,
            "hash_scope": "section",
        }
    except FileWriteError as e:
        return {"success": False, "error": str(e)}


def _level_offset_hint(section: Section, file_path: Path) -> str:
    """Explain a heading level that an include with leveloffset has shifted.

    The structure shows the level in the document, the file holds the level
    as written. Without this hint the level in an error message contradicts
    the level that the structure reports.
    """
    if not section.level_offset:
        return ""
    source_level = section.level - section.level_offset
    is_asciidoc = file_path.suffix.lower() in ASCIIDOC_SUFFIXES
    marker = "=" * (source_level + 1) if is_asciidoc else "#" * source_level
    return (
        f" The heading is written with '{marker}' in {file_path.name};"
        f" an include with leveloffset shifts it to level {section.level} in the document."
    )


def _get_subtree_end_line(
    section: Section, index: StructureIndex, file_handler: FileSystemHandler
) -> int:
    """Get the last line of a section including all its descendants.

    Issues #197, #223, #229: 'after' and 'append' insert below the last
    descendant, not below the section's own content.

    Args:
        section: The section whose subtree is measured.
        index: Structure index for finding the descendants.
        file_handler: File system handler.

    Returns:
        The 1-based line number of the last line of the subtree.
    """
    file_path = section.source_location.file
    end_line = _get_section_end_line(section, file_path, file_handler)

    # Level 1 children use ":" (doc:child), nested children use "." (doc:child.grandchild)
    prefixes = (section.path + ":", section.path + ".")
    for other in index.get_sections_by_file(file_path):
        if other.path.startswith(prefixes):
            end_line = max(end_line, _get_section_end_line(other, file_path, file_handler))

    return end_line


def _get_block_start_line(section: Section, lines: list[str]) -> int:
    """Get the first line of a section's heading block.

    In AsciiDoc, block metadata directly above a heading ([[anchor]], [#id],
    .Title) belongs to the heading. Content inserted 'before' the section has
    to go above it (Issue #297).

    Args:
        section: The section to locate.
        lines: All lines of the section's file.

    Returns:
        The 1-based line number where the heading block starts.
    """
    start_line = section.source_location.line
    if section.source_location.file.suffix.lower() not in ASCIIDOC_SUFFIXES:
        return start_line

    def text_of(line_num: int) -> str:
        return lines[line_num - 1].rstrip("\r\n") if 0 < line_num <= len(lines) else ""

    return heading_block_start(start_line, text_of)


def _splice_block(lines: list[str], at: int, content: str) -> tuple[list[str], int]:
    """Insert content into lines as a block of its own.

    A blank line separates the content from a non-blank line before it and
    from a non-blank line after it (Issues #297, #298). Blank lines at the
    edges of the content are dropped, so exactly one blank line remains.
    Everything between them is inserted as it is.

    Args:
        lines: File lines with line endings.
        at: Index in lines before which the content is inserted.
        content: The content to insert.

    Returns:
        Tuple of (new lines, 1-based line number of the first content line).
    """
    before, after = list(lines[:at]), lines[at:]
    if before and not before[-1].endswith("\n"):
        before[-1] += "\n"  # file ended without a newline

    block = TRAILING_BLANK_LINES.sub("", LEADING_BLANK_LINES.sub("", content))
    if not block.strip():
        return before + ["\n"] + after, len(before) + 1

    lead = ["\n"] if before and before[-1].strip() else []
    trail = ["\n"] if after and after[0].strip() else []

    first_content_line = len(before) + len(lead) + 1
    return before + lead + [block + "\n"] + trail + after, first_content_line


def insert_content(
    index: StructureIndex,
    file_handler: FileSystemHandler,
    path: str,
    position: str,
    content: str,
    expected_hash: str | None = None,
) -> dict:
    """Insert content relative to a section.

    Args:
        index: The structure index.
        file_handler: File system handler for I/O.
        path: Hierarchical path to the reference section.
        position: 'before' (above the section heading), 'after' or 'append'
                  (below the section and all its child sections).
        content: Content to insert.
        expected_hash: Optional hash of the reference section for optimistic
                       locking, as returned by read_section (Issue #299).

    Returns:
        Dictionary with:
        - success: True if the insert succeeded
        - inserted_at: dict with file and line of the first inserted content line
        - previous_hash: Hash of the file before the insert
        - new_hash: Hash of the file after the insert
        - hash_scope: "file" (these hashes cover the whole file and cannot
          be used as expected_hash)

        Or error dict if failed:
        - success: False
        - error: Error message
        - current_hash: (optional) Current section hash if conflict
    """
    if position not in INSERT_POSITIONS:
        return {
            "success": False,
            "error": f"Invalid position '{position}'. Use 'before', 'after', or 'append'.",
        }

    normalized_path = path.lstrip("/")
    section = index.get_section(normalized_path)
    if section is None:
        return {"success": False, "error": f"Section '{normalized_path}' not found"}

    file_path = section.source_location.file

    try:
        file_content = file_handler.read_file(file_path)
        lines = file_content.splitlines(keepends=True)

        # Check the hash on the lines that the insert goes into.
        if expected_hash is not None:
            current_hash = _hash_of_section_lines(section, lines)
            if expected_hash != current_hash:
                return _hash_conflict(expected_hash, current_hash)

        if position == "before":
            insert_index = _get_block_start_line(section, lines) - 1
        else:
            insert_index = _get_subtree_end_line(section, index, file_handler)
        insert_index = min(insert_index, len(lines))

        new_lines, first_content_line = _splice_block(lines, insert_index, content)
        new_file_content = "".join(new_lines)

        file_handler.write_file(file_path, new_file_content)
    except (FileReadError, FileWriteError) as e:
        return {"success": False, "error": f"Failed to insert content: {e}"}

    return {
        "success": True,
        "inserted_at": {"file": str(file_path), "line": first_content_line},
        "previous_hash": compute_hash(file_content),
        "new_hash": compute_hash(new_file_content),
        "hash_scope": "file",
    }
