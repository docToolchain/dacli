"""AsciiDoc Parser for MCP Documentation Server.

This module provides the AsciidocStructureParser class for parsing AsciiDoc documents.
It supports section extraction (AC-ADOC-01), attributes (AC-ADOC-02),
includes (AC-ADOC-03, AC-ADOC-04), structural elements (AC-ADOC-05,
AC-ADOC-06, AC-ADOC-07), and cross-references (AC-ADOC-08).
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from dacli.models import (
    CrossReference,
    Document,
    Element,
    ParseWarning,
    Section,
    SourceLocation,
    WarningType,
)
from dacli.parser_utils import (
    collect_all_sections,
    find_section_by_path,
    slugify,
    strip_doc_extension,
)

# Regex patterns from specification
SECTION_PATTERN = re.compile(r"^(={1,6})\s+(.+?)(?:\s+=*)?$")
ATTRIBUTE_PATTERN = re.compile(r"^:([a-zA-Z0-9_-]+):\s*(.*)$")
INCLUDE_PATTERN = re.compile(r"^include::(.+?)\[(.*)\]$")

# Element patterns - with optional whitespace after commas
CODE_BLOCK_START_PATTERN = re.compile(r"^\[source(?:,\s*([a-zA-Z0-9_+-]+))?\]$")
PLANTUML_BLOCK_START_PATTERN = re.compile(
    r"^\[plantuml(?:,\s*([a-zA-Z0-9_-]+))?(?:,\s*([a-zA-Z0-9_]+))?\]$"
)
# Mermaid and Ditaa diagram patterns (Issue #122)
MERMAID_BLOCK_START_PATTERN = re.compile(
    r"^\[mermaid(?:,\s*([a-zA-Z0-9_-]+))?(?:,\s*([a-zA-Z0-9_]+))?\]$"
)
DITAA_BLOCK_START_PATTERN = re.compile(
    r"^\[ditaa(?:,\s*([a-zA-Z0-9_-]+))?(?:,\s*([a-zA-Z0-9_]+))?\]$"
)
LISTING_DELIMITER_PATTERN = re.compile(r"^-{4,}$")
# Generic block delimiter pattern (Issue #207: covers all AsciiDoc block types)
# Matches: ---- (listing/source), .... (literal), **** (sidebar), ==== (example), ____ (quote)
BLOCK_DELIMITER_PATTERN = re.compile(r"^(-{4,}|\.{4,}|\*{4,}|={4,}|_{4,})$")
TABLE_DELIMITER_PATTERN = re.compile(r"^\|===$")
IMAGE_PATTERN = re.compile(r"^image::(.+?)\[(.*)?\]$")
ADMONITION_PATTERN = re.compile(r"^(NOTE|TIP|IMPORTANT|WARNING|CAUTION):\s*(.*)$")

# Block metadata that belongs to the block below it (Issue #297):
# block anchors ([[id]]), block attribute lines ([#id], [appendix], [source,python])
# and block titles (.Title)
BLOCK_METADATA_PATTERN = re.compile(r"^(\[.*\]|\.[^\s.].*)\s*$")

# Lines the preprocessor consumes; a new block can start below them
PREPROCESSOR_DIRECTIVE_PATTERN = re.compile(r"^(include|ifdef|ifndef|ifeval|endif)::.*\[.*\]\s*$")

# Block form of a conditional: ifdef::attr[] ... endif::[]. The single-line
# form ifdef::attr[text] is content, not a block.
CONDITIONAL_OPEN_PATTERN = re.compile(r"^(?:(?:ifdef|ifndef)::[^\[\]]*\[\]|ifeval::\[.*\])\s*$")
CONDITIONAL_CLOSE_PATTERN = re.compile(r"^endif::[^\[\]]*\[\]\s*$")

# A line comment (//// is a block delimiter, not a comment line)
LINE_COMMENT_PATTERN = re.compile(r"^//(?!/).*$")

# Conditional block patterns (Issue #14)
# ifdef::attr[] or ifdef::attr[inline content]
IFDEF_PATTERN = re.compile(r"^ifdef::([a-zA-Z0-9_-]+)\[(.*)\]$")
# ifndef::attr[] or ifndef::attr[inline content]
IFNDEF_PATTERN = re.compile(r"^ifndef::([a-zA-Z0-9_-]+)\[(.*)\]$")
# endif::[] or endif::attr[]
ENDIF_PATTERN = re.compile(r"^endif::([a-zA-Z0-9_-]*)?\[\]$")

# Cross-reference pattern: <<target>> or <<target,display text>>
XREF_PATTERN = re.compile(r"<<([^,>]+)(?:,([^>]+))?>>", re.MULTILINE)

# List patterns
UNORDERED_LIST_PATTERN = re.compile(r"^\*+\s+.+$")
ORDERED_LIST_PATTERN = re.compile(r"^\.+\s+.+$")
DESCRIPTION_LIST_PATTERN = re.compile(r"^.+::(\s+.+)?$")


def is_block_metadata_line(line: str) -> bool:
    """Check whether a line looks like block metadata.

    Whether it is metadata depends on where it stands: see heading_block_start.

    Args:
        line: A single line of AsciiDoc source

    Returns:
        True for [[anchor]], [#id], [attribute,list] and .Title lines
    """
    return BLOCK_METADATA_PATTERN.match(line) is not None


def _new_block_can_start_after(line: str) -> bool:
    """Check whether the line below this one starts a new block.

    True after a blank line, a block or table delimiter, a heading and a
    preprocessor directive. False after ordinary text: the next line then
    continues that paragraph.
    """
    return (
        not line.strip()
        or BLOCK_DELIMITER_PATTERN.match(line) is not None
        or TABLE_DELIMITER_PATTERN.match(line) is not None
        or SECTION_PATTERN.match(line) is not None
        or PREPROCESSOR_DIRECTIVE_PATTERN.match(line) is not None
    )


def _belongs_to_heading_below(line: str) -> bool:
    """Check whether a line directly above a heading may be part of its block."""
    return (
        is_block_metadata_line(line)
        or LINE_COMMENT_PATTERN.match(line) is not None
        or CONDITIONAL_OPEN_PATTERN.match(line) is not None
    )


def heading_block_start(heading_line: int, text_of: Callable[[int], str]) -> int:
    """Find the line where the block of a heading starts.

    These lines directly above a heading belong to that heading, not to the
    section before it (Issue #297):

    - block anchors, block attribute lines and block titles
    - line comments next to them
    - a conditional directive that opens there (ifdef::attr[]): it wraps
      the heading

    Metadata and comments count only where a new block can start. Lines
    that continue a paragraph are text, even if they stand in brackets or
    start with a dot. A conditional directive always starts a block: the
    preprocessor takes it out before paragraphs are formed.

    Args:
        heading_line: 1-based line number of the heading
        text_of: Returns the text of a 1-based line number as it is in the
                 file, "" if unknown

    Returns:
        1-based line number of the first line of the heading's block, or
        heading_line if nothing above belongs to it
    """
    top = heading_line
    while top > 1 and _belongs_to_heading_below(text_of(top - 1)):
        top -= 1

    for start in range(top, heading_line):
        if (
            start == 1
            or CONDITIONAL_OPEN_PATTERN.match(text_of(start)) is not None
            or _new_block_can_start_after(text_of(start - 1))
        ):
            return start
    return heading_line


def balanced_section_end(start_line: int, end_line: int, text_of: Callable[[int], str]) -> int:
    """Shorten a line range so that it holds no half of a conditional block.

    A write replaces the whole range of a section. If that range held an
    endif whose ifdef stands above the section, or an ifdef that is closed
    below it, the write would leave the other half behind.

    Args:
        start_line: 1-based first line of the section (its heading)
        end_line: 1-based last line of the section
        text_of: Returns the text of a 1-based line number as it is in the file

    Returns:
        The last line of the section: end_line, or the line above the first
        directive that has no partner inside the range
    """
    open_lines: list[int] = []
    for line_num in range(start_line + 1, end_line + 1):
        text = text_of(line_num)
        if CONDITIONAL_OPEN_PATTERN.match(text):
            open_lines.append(line_num)
        elif CONDITIONAL_CLOSE_PATTERN.match(text):
            if not open_lines:
                return line_num - 1
            open_lines.pop()
    if open_lines:
        return open_lines[0] - 1
    return end_line


def apply_level_offset(option: str | None, current_offset: int) -> int:
    """Compute the heading level offset inside an include (Issue #19).

    Args:
        option: Value of the include option leveloffset. "+1" and "-1" are
                relative to the current offset, "1" is absolute. None means
                the option is absent.
        current_offset: Offset in effect where the include directive stands

    Returns:
        The offset for the lines of the included file. An invalid value
        leaves the offset unchanged.
    """
    if option is None:
        return current_offset
    option = option.strip().strip("\"'")
    try:
        value = int(option)
    except ValueError:
        return current_offset
    if option.startswith(("+", "-")):
        return current_offset + value
    return value


class CircularIncludeError(Exception):
    """Raised when a circular include is detected."""

    def __init__(self, file_path: Path, include_chain: list[Path]):
        """Initialize the error.

        Args:
            file_path: The file that caused the circular reference
            include_chain: The chain of includes that led to the cycle
        """
        self.file_path = file_path
        self.include_chain = include_chain
        chain_str = " -> ".join(str(p.name) for p in include_chain)
        super().__init__(f"Circular include detected: {chain_str} -> {file_path.name}")


@dataclass
class IncludeInfo:
    """Information about a resolved include directive.

    Attributes:
        source_location: Where the include directive was found
        target_path: The resolved path to the included file
        options: Include options (leveloffset, lines, etc.)
    """

    source_location: SourceLocation
    target_path: Path
    options: dict[str, str] = field(default_factory=dict)


@dataclass
class AsciidocDocument(Document):
    """A parsed AsciiDoc document.

    Extends Document with AsciiDoc-specific fields.

    Attributes:
        attributes: Document attributes (:attr: value)
        cross_references: List of cross-references found
        includes: List of resolved includes
    """

    attributes: dict[str, str] = field(default_factory=dict)
    cross_references: list[CrossReference] = field(default_factory=list)
    includes: list[IncludeInfo] = field(default_factory=list)


class AsciidocStructureParser:
    """Parser for AsciiDoc documents.

    Parses AsciiDoc files and extracts structure, elements, cross-references,
    and includes, providing the full AsciiDoc parsing functionality required
    by the MCP documentation server (including section extraction
    as defined in AC-ADOC-01).

    Attributes:
        base_path: Base path for resolving relative file paths
        max_include_depth: Maximum depth for nested includes (default: 20)
    """

    def __init__(self, base_path: Path, max_include_depth: int = 20):
        """Initialize the parser.

        Args:
            base_path: Base path for resolving relative file paths
            max_include_depth: Maximum depth for nested includes
        """
        self.base_path = base_path
        self.max_include_depth = max_include_depth

    @staticmethod
    def scan_includes(file_path: Path) -> set[Path]:
        """Scan file for include directives and return set of included file paths.

        This is a lightweight scan that does NOT fully parse the file. It only
        extracts include:: directives to determine which files are included by others.

        Args:
            file_path: Path to the AsciiDoc file to scan

        Returns:
            Set of absolute paths to files included by this file.
            Returns empty set if file cannot be read or has no includes.

        Note:
            - Paths are resolved relative to the file containing the include
            - Handles conditional includes (ifdef/ifndef) - all includes are collected
            - Does NOT check if included files exist (that's handled during parsing)
            - Does NOT resolve nested includes (that's handled during full parsing)
        """
        included_files: set[Path] = set()

        try:
            with open(file_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    match = INCLUDE_PATTERN.match(line)
                    if match:
                        include_path_str = match.group(1)
                        # Resolve path relative to file containing the include
                        try:
                            included_path = (file_path.parent / include_path_str).resolve()
                            included_files.add(included_path)
                        except (ValueError, OSError):
                            # Invalid path or resolution error - skip it
                            # The full parser will handle this properly
                            pass
        except (OSError, UnicodeDecodeError):
            # File cannot be read - return empty set
            # The full parser will handle the error
            pass

        return included_files

    def _get_file_prefix(self, file_path: Path) -> str:
        """Calculate file prefix for path generation (Issue #130, ADR-008).

        The file prefix is the relative path from base_path to file_path,
        without the file extension. This ensures unique paths across documents.

        Issue #266: Only strips known extensions (.md, .adoc) to preserve dots
        in filenames (e.g. version numbers like "report_v1.2.3.adoc").

        Args:
            file_path: Path to the document being parsed

        Returns:
            Relative path without extension (e.g., "guides/installation")
        """
        try:
            relative = file_path.relative_to(self.base_path)
        except ValueError:
            relative = Path(file_path.name)
        return strip_doc_extension(relative)

    def get_section(self, doc: AsciidocDocument, path: str) -> Section | None:
        """Get a section by its hierarchical path.

        Args:
            doc: The parsed document
            path: Dot-separated section path (e.g., "haupttitel.kapitel-1")

        Returns:
            The section if found, None otherwise
        """
        return find_section_by_path(doc.sections, path)

    def get_elements(self, doc: AsciidocDocument, element_type: str | None = None) -> list[Element]:
        """Get elements from a document, optionally filtered by type.

        Args:
            doc: The parsed document
            element_type: Optional type to filter by (code, table, image, etc.)

        Returns:
            List of elements matching the criteria
        """
        if element_type is None:
            return doc.elements
        return [e for e in doc.elements if e.type == element_type]

    def parse_file(
        self,
        file_path: Path,
        _depth: int = 0,
        _include_chain: list[Path] | None = None,
    ) -> AsciidocDocument:
        """Parse an AsciiDoc file.

        Args:
            file_path: Path to the AsciiDoc file
            _depth: Internal parameter for tracking include depth
            _include_chain: Internal parameter for tracking include chain

        Returns:
            Parsed AsciidocDocument

        Raises:
            FileNotFoundError: If the file does not exist
            CircularIncludeError: If a circular include is detected
        """
        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        # Initialize or copy include chain
        if _include_chain is None:
            _include_chain = []

        # Check for circular include
        resolved_path = file_path.resolve()
        if resolved_path in [p.resolve() for p in _include_chain]:
            raise CircularIncludeError(file_path, _include_chain)

        # Add current file to include chain
        current_chain = _include_chain + [file_path]

        content = file_path.read_text(encoding="utf-8")
        lines = content.splitlines()
        # The lines of every file as they are on disk, for section boundaries
        file_lines: dict[Path, list[str]] = {file_path: lines}

        # Parse attributes first (they can be used in sections)
        attributes = self._parse_attributes(lines)

        # Evaluate conditional blocks (ifdef/ifndef/endif) before include expansion
        # so that ifdef can control whether includes are processed (Issue #14).
        # Removed lines stay as empty lines, so line numbers match the file.
        evaluated = self._evaluate_conditionals(lines, attributes)
        removed_lines = {num for num, line in enumerate(evaluated, start=1) if line is None}
        hidden_headings = self._find_hidden_headings(lines, removed_lines)
        lines = [line or "" for line in evaluated]

        # Expand includes and collect include info
        expanded_lines, includes, level_offsets = self._expand_includes(
            lines, file_path, _depth, current_chain, file_lines=file_lines
        )

        # Parse sections with attribute substitution
        sections, title = self._parse_sections(expanded_lines, file_path, attributes, level_offsets)

        # Calculate end_line for all sections
        self._compute_end_lines(sections, expanded_lines, file_lines, {file_path: hidden_headings})

        # Parse elements with section context. Removed lines are no content:
        # a code block or table must not show them as blank lines.
        content_lines = [
            entry
            for entry in expanded_lines
            if not (entry[1] == file_path and entry[2] in removed_lines)
        ]
        elements, parse_warnings = self._parse_elements(content_lines, sections, attributes)

        # Parse cross-references
        cross_references = self._parse_cross_references(expanded_lines)

        return AsciidocDocument(
            file_path=file_path,
            title=title,
            sections=sections,
            elements=elements,
            parse_warnings=parse_warnings,
            attributes=attributes,
            cross_references=cross_references,
            includes=includes,
        )

    def _expand_includes(
        self,
        lines: list[str],
        file_path: Path,
        depth: int,
        include_chain: list[Path],
        level_offset: int = 0,
        file_lines: dict[Path, list[str]] | None = None,
    ) -> tuple[
        list[tuple[str, Path, int, SourceLocation | None]],
        list[IncludeInfo],
        list[int],
    ]:
        """Expand include directives in lines.

        Args:
            lines: Document lines
            file_path: Path to the source file
            depth: Current include depth
            include_chain: Chain of files for circular include detection
            level_offset: Heading level offset in effect for these lines,
                          set by leveloffset on the enclosing includes (Issue #19)
            file_lines: Collects the lines of every included file as they
                        are on disk (file -> lines)

        Returns:
            Tuple of (expanded lines with source info, list of IncludeInfo,
            heading level offset of every expanded line)

        Raises:
            CircularIncludeError: If a circular include is detected
        """
        expanded: list[tuple[str, Path, int, SourceLocation | None]] = []
        includes: list[IncludeInfo] = []
        level_offsets: list[int] = []

        for line_num, line in enumerate(lines, start=1):
            match = INCLUDE_PATTERN.match(line)
            if match and depth < self.max_include_depth:
                include_path = match.group(1)
                options_str = match.group(2)

                # Parse options
                options: dict[str, str] = {}
                if options_str:
                    for opt in options_str.split(","):
                        if "=" in opt:
                            key, value = opt.split("=", 1)
                            options[key.strip()] = value.strip()

                # Resolve include path relative to current file
                target_path = (file_path.parent / include_path).resolve()

                # Check for circular include
                if target_path in [p.resolve() for p in include_chain]:
                    raise CircularIncludeError(target_path, include_chain)

                # Record include info
                include_info = IncludeInfo(
                    source_location=SourceLocation(file=file_path, line=line_num),
                    target_path=target_path,
                    options=options,
                )
                includes.append(include_info)

                # Expand the included file
                if target_path.exists():
                    included_content = target_path.read_text(encoding="utf-8")
                    included_lines = included_content.splitlines()
                    if file_lines is not None:
                        file_lines.setdefault(target_path, included_lines)

                    # Create resolved_from reference
                    resolved_from = SourceLocation(file=file_path, line=line_num)

                    # Recursively expand includes in the included file.
                    # Issue #19: leveloffset shifts its headings; offsets of
                    # nested includes add up and end with the include.
                    new_chain = include_chain + [target_path]
                    nested_offset = apply_level_offset(options.get("leveloffset"), level_offset)
                    nested_expanded, nested_includes, nested_offsets = self._expand_includes(
                        included_lines,
                        target_path,
                        depth + 1,
                        new_chain,
                        nested_offset,
                        file_lines,
                    )
                    includes.extend(nested_includes)
                    level_offsets.extend(nested_offsets)

                    # Add expanded lines with resolved_from info
                    for inc_line, inc_file, inc_line_num, inc_resolved in nested_expanded:
                        # Preserve original resolved_from or use current include location
                        final_resolved = inc_resolved if inc_resolved else resolved_from
                        expanded.append((inc_line, inc_file, inc_line_num, final_resolved))
            else:
                expanded.append((line, file_path, line_num, None))
                level_offsets.append(level_offset)

        return expanded, includes, level_offsets

    def _parse_attributes(self, lines: list[str]) -> dict[str, str]:
        """Parse document attributes from lines.

        Attributes are defined as :name: value at the start of the document.

        Args:
            lines: Document lines

        Returns:
            Dictionary of attribute name to value
        """
        attributes: dict[str, str] = {}

        for line in lines:
            match = ATTRIBUTE_PATTERN.match(line)
            if match:
                name = match.group(1)
                value = match.group(2).strip()
                attributes[name] = value
            elif line.strip() and not line.startswith(":"):
                # Stop parsing attributes when we hit non-attribute content
                # (but continue through empty lines)
                if SECTION_PATTERN.match(line):
                    break

        return attributes

    @staticmethod
    def _find_hidden_headings(lines: list[str], removed_lines: set[int]) -> list[int]:
        """Find the headings that a conditional block hides.

        A hidden heading is no section, but the section above it ends there
        all the same. Otherwise that section would hold the hidden block,
        and an update would delete it.

        Args:
            lines: The lines of the file as they are on disk
            removed_lines: 1-based numbers of the lines the conditionals removed

        Returns:
            1-based line numbers of headings among the removed lines
        """
        hidden: list[int] = []
        in_delimited_block = False
        in_table = False
        for line_num, line in enumerate(lines, start=1):
            if BLOCK_DELIMITER_PATTERN.match(line):
                in_delimited_block = not in_delimited_block
            elif TABLE_DELIMITER_PATTERN.match(line):
                in_table = not in_table
            elif (
                line_num in removed_lines
                and not in_delimited_block
                and not in_table
                and SECTION_PATTERN.match(line)
            ):
                hidden.append(line_num)
        return hidden

    def _evaluate_conditionals(
        self, lines: list[str], attributes: dict[str, str]
    ) -> list[str | None]:
        """Evaluate ifdef/ifndef/endif conditional blocks (Issue #14).

        Processes conditional directives and returns only the lines that should
        be included based on the current attribute definitions.

        Supports:
        - ifdef::attr[] / endif::[] - include when attribute is defined
        - ifndef::attr[] / endif::[] - include when attribute is NOT defined
        - Single-line form: ifdef::attr[content] / ifndef::attr[content]
        - Nested conditions with proper depth tracking

        Args:
            lines: Raw document lines
            attributes: Known document attributes

        Returns:
            List of the same length as `lines`, so that every remaining line
            keeps its line number in the file. None stands for a line that
            is no part of the document: a directive line or excluded content.
        """
        result: list[str | None] = []
        # Stack of booleans: True = currently including content
        # When empty, we're at top level (always including)
        condition_stack: list[bool] = []

        for line in lines:
            stripped = line.strip()

            # Check for ifdef::attr[] or ifdef::attr[inline content]
            ifdef_match = IFDEF_PATTERN.match(stripped)
            if ifdef_match:
                attr_name = ifdef_match.group(1)
                inline_content = ifdef_match.group(2)
                condition_met = attr_name in attributes

                if inline_content:
                    # Single-line form: ifdef::attr[content]
                    if self._is_including(condition_stack) and condition_met:
                        attr_match = ATTRIBUTE_PATTERN.match(inline_content)
                        if attr_match:
                            attributes[attr_match.group(1)] = attr_match.group(2).strip()
                        result.append(inline_content)
                    else:
                        result.append(None)
                else:
                    # Block form: push condition onto stack
                    currently_including = self._is_including(condition_stack)
                    condition_stack.append(currently_including and condition_met)
                    result.append(None)
                continue

            # Check for ifndef::attr[] or ifndef::attr[inline content]
            ifndef_match = IFNDEF_PATTERN.match(stripped)
            if ifndef_match:
                attr_name = ifndef_match.group(1)
                inline_content = ifndef_match.group(2)
                condition_met = attr_name not in attributes

                if inline_content:
                    # Single-line form: ifndef::attr[content]
                    if self._is_including(condition_stack) and condition_met:
                        attr_match = ATTRIBUTE_PATTERN.match(inline_content)
                        if attr_match:
                            attributes[attr_match.group(1)] = attr_match.group(2).strip()
                        result.append(inline_content)
                    else:
                        result.append(None)
                else:
                    # Block form: push condition onto stack
                    currently_including = self._is_including(condition_stack)
                    condition_stack.append(currently_including and condition_met)
                    result.append(None)
                continue

            # Check for endif::[] or endif::attr[]
            endif_match = ENDIF_PATTERN.match(stripped)
            if endif_match:
                if condition_stack:
                    condition_stack.pop()
                result.append(None)
                continue

            # Track attribute definitions inside conditional blocks
            if self._is_including(condition_stack):
                attr_match = ATTRIBUTE_PATTERN.match(line)
                if attr_match:
                    attributes[attr_match.group(1)] = attr_match.group(2).strip()
                result.append(line)
            else:
                result.append(None)

        return result

    def _filter_conditionals(self, lines: list[str], attributes: dict[str, str]) -> list[str]:
        """Filter lines based on ifdef/ifndef/endif conditional blocks (Issue #14).

        Args:
            lines: Raw document lines
            attributes: Known document attributes

        Returns:
            List of the same length as `lines`. Directive lines and excluded
            content are replaced by empty lines, so that every remaining line
            keeps its line number in the file.
        """
        return [line or "" for line in self._evaluate_conditionals(lines, attributes)]

    @staticmethod
    def _is_including(condition_stack: list[bool]) -> bool:
        """Check if we're currently in an including state.

        Args:
            condition_stack: Stack of condition states

        Returns:
            True if all conditions in the stack are True (or stack is empty)
        """
        return not condition_stack or condition_stack[-1]

    def _substitute_attributes(self, text: str, attributes: dict[str, str]) -> str:
        """Substitute attribute references in text.

        Replaces {attribute} with the attribute value.

        Args:
            text: Text with potential attribute references
            attributes: Dictionary of attribute name to value

        Returns:
            Text with attribute references substituted
        """
        result = text
        for name, value in attributes.items():
            result = result.replace(f"{{{name}}}", value)
        return result

    def _parse_sections(
        self,
        lines: list[tuple[str, Path, int, SourceLocation | None]],
        file_path: Path,
        attributes: dict[str, str] | None = None,
        level_offsets: list[int] | None = None,
    ) -> tuple[list[Section], str]:
        """Parse sections from document lines.

        Args:
            lines: Expanded lines with source info (line, file, line_num, resolved_from)
            file_path: Path to the main source file
            attributes: Document attributes for substitution
            level_offsets: Heading level offset of every line, as set by
                           include::...[leveloffset=...] (Issue #19)

        Returns:
            Tuple of (list of top-level sections, document title)
        """
        # Check if file is empty or contains only whitespace (Issue #145)
        is_empty = not lines or all(line[0].strip() == "" for line in lines)
        if is_empty:
            # Create minimal root section for empty files
            file_prefix = self._get_file_prefix(file_path)
            filename = file_path.stem  # Filename without extension
            root_section = Section(
                title=filename,
                level=0,
                path=file_prefix,
                source_location=SourceLocation(file=file_path, line=1, end_line=1),
            )
            return [root_section], filename

        if attributes is None:
            attributes = {}
        if level_offsets is None:
            level_offsets = [0] * len(lines)

        sections: list[Section] = []
        section_stack: list[Section] = []
        document_title = ""
        # Track used paths for disambiguation (Issue #123)
        used_paths: dict[str, int] = {}
        # Calculate file prefix for cross-document unique paths (Issue #130, ADR-008)
        file_prefix = self._get_file_prefix(file_path)

        def get_unique_path(base_path: str) -> str:
            """Get a unique path, appending -2, -3 etc. for duplicates."""
            if base_path not in used_paths:
                used_paths[base_path] = 1
                return base_path
            # Path already exists, disambiguate
            used_paths[base_path] += 1
            new_path = f"{base_path}-{used_paths[base_path]}"
            # Track the new path too in case there are further references
            used_paths[new_path] = 1
            return new_path

        # Issue #207: Track block state to avoid parsing sections inside code/literal blocks
        in_delimited_block = False
        in_table = False

        for (line_text, source_file, line_num, resolved_from), level_offset in zip(
            lines, level_offsets, strict=True
        ):
            # Issue #207: Track delimited blocks (----, ...., ****, ====, ____)
            if BLOCK_DELIMITER_PATTERN.match(line_text):
                in_delimited_block = not in_delimited_block
                continue

            # Issue #207: Track table blocks (|===)
            if TABLE_DELIMITER_PATTERN.match(line_text):
                in_table = not in_table
                continue

            # Issue #207: Skip section detection inside blocks
            if in_delimited_block or in_table:
                continue

            match = SECTION_PATTERN.match(line_text)
            if match:
                equals = match.group(1)
                raw_title = match.group(2).strip()
                # Substitute attribute references in title
                title = self._substitute_attributes(raw_title, attributes)
                source_level = len(equals) - 1  # = is level 0, == is level 1, etc.
                # Issue #19: An include with leveloffset shifts the level
                level = max(0, source_level + level_offset)

                # Create section with proper source location
                source_location = SourceLocation(
                    file=source_file,
                    line=line_num,
                    resolved_from=resolved_from,
                )

                section = Section(
                    title=title,
                    level=level,
                    path="",  # Will be set below
                    source_location=source_location,
                    children=[],
                    anchor=None,
                    level_offset=level - source_level,
                )

                # Document title (level 0)
                if level == 0:
                    document_title = title
                    # Issue #130, ADR-008: Document title path is the file prefix
                    section.path = file_prefix
                    sections.append(section)
                    section_stack = [section]
                else:
                    # Find parent section
                    while section_stack and section_stack[-1].level >= level:
                        section_stack.pop()

                    slug = slugify(title)
                    if section_stack:
                        parent = section_stack[-1]
                        # Issue #130, ADR-008: Build section path with file prefix
                        if parent.level == 0:
                            # Direct child of document title
                            section_path = slug
                        else:
                            # Extract section_path from parent (part after the colon)
                            if ":" in parent.path:
                                parent_section_path = parent.path.split(":", 1)[1]
                            else:
                                parent_section_path = parent.path
                            section_path = f"{parent_section_path}.{slug}"
                        # Full path is file_prefix:section_path
                        full_path = f"{file_prefix}:{section_path}"
                        # Get unique path (Issue #123: disambiguate duplicates)
                        section.path = get_unique_path(full_path)
                        parent.children.append(section)
                    else:
                        # No parent found, add as top-level with file prefix
                        full_path = f"{file_prefix}:{slug}"
                        # Get unique path (Issue #123: disambiguate duplicates)
                        section.path = get_unique_path(full_path)
                        sections.append(section)

                    section_stack.append(section)

        return sections, document_title

    def _compute_end_lines(
        self,
        sections: list[Section],
        lines: list[tuple[str, Path, int, SourceLocation | None]],
        file_lines: dict[Path, list[str]] | None = None,
        hidden_headings: dict[Path, list[int]] | None = None,
    ) -> None:
        """Compute end_line for all sections.

        A section ends above the block of the next heading in the same file,
        or at the last line of the file. The block of a heading includes its
        block metadata, comments next to it and a conditional directive that
        opens directly above it (Issue #297). A heading that a conditional
        hides ends the section above it as well. A section never holds one
        half of a conditional block.

        Args:
            sections: List of parsed sections (modified in place)
            lines: Expanded lines with source info
            file_lines: The lines of each file as they are on disk
            hidden_headings: Per file, the line numbers of headings that
                             conditionals removed
        """
        # Collect all sections with their file paths and start lines
        all_sections: list[Section] = []
        collect_all_sections(sections, all_sections)

        if not all_sections:
            return

        file_lines = file_lines or {}
        hidden_headings = hidden_headings or {}

        # Group sections by file
        sections_by_file: dict[Path, list[Section]] = {}
        for section in all_sections:
            file_path = section.source_location.file
            if file_path not in sections_by_file:
                sections_by_file[file_path] = []
            sections_by_file[file_path].append(section)

        # Fallback for files whose lines are not known: the expanded lines
        lines_per_file: dict[Path, int] = {}
        line_text: dict[tuple[Path, int], str] = {}
        for text, source_file, line_num, _ in lines:
            line_text[(source_file, line_num)] = text
            lines_per_file[source_file] = max(lines_per_file.get(source_file, 0), line_num)

        for file_path, file_sections in sections_by_file.items():
            raw_lines = file_lines.get(file_path)
            if raw_lines is not None:
                max_line = len(raw_lines)
            else:
                max_line = lines_per_file.get(file_path, 0)

            def text_of(
                line_num: int,
                file_path: Path = file_path,
                raw_lines: list[str] | None = raw_lines,
            ) -> str:
                if raw_lines is not None:
                    return raw_lines[line_num - 1] if 0 < line_num <= len(raw_lines) else ""
                return line_text.get((file_path, line_num), "")

            # Every heading in this file ends the section above it. A file
            # that is included twice yields two sections for the same
            # heading; both get the same range.
            headings = sorted(
                {section.source_location.line for section in file_sections}
                | set(hidden_headings.get(file_path, []))
            )

            for section in file_sections:
                start_line = section.source_location.line
                next_start = next((line for line in headings if line > start_line), None)
                if next_start is not None:
                    end_line = max(heading_block_start(next_start, text_of) - 1, start_line)
                else:
                    # Last section in the file (0 for an empty file)
                    end_line = max_line
                section.source_location.end_line = balanced_section_end(
                    start_line, end_line, text_of
                )

    def _create_diagram_element(
        self,
        diagram_type: str,
        name: str | None,
        fmt: str | None,
        source_file: Path,
        line_num: int,
        resolved_from: SourceLocation | None,
        current_section_path: str,
    ) -> Element:
        """Create a diagram element (plantuml, mermaid, ditaa).

        Args:
            diagram_type: Type of diagram ("plantuml", "mermaid", "ditaa")
            name: Optional diagram name
            fmt: Optional output format
            source_file: Source file path
            line_num: Line number in source file
            resolved_from: Optional resolved_from location
            current_section_path: Path of containing section

        Returns:
            Created Element
        """
        source_location = SourceLocation(
            file=source_file,
            line=line_num,
            resolved_from=resolved_from,
        )
        attrs: dict[str, str] = {}
        if name is not None:
            attrs["name"] = name
        if fmt is not None:
            attrs["format"] = fmt
        return Element(
            type=diagram_type,
            source_location=source_location,
            attributes=attrs,
            parent_section=current_section_path,
        )

    def _close_open_block(
        self,
        open_blocks: list[Element],
        line_num: int,
    ) -> None:
        """Close the most recently opened block by setting its end_line.

        Args:
            open_blocks: Stack of open blocks (modified in place)
            line_num: Line number where block ends
        """
        if open_blocks:
            block = open_blocks.pop()
            block.source_location.end_line = line_num

    def _create_list_element(
        self,
        list_type: str,
        source_file: Path,
        line_num: int,
        resolved_from: SourceLocation | None,
        current_section_path: str,
    ) -> Element:
        """Create a list element.

        Args:
            list_type: Type of list ("unordered", "ordered", "description")
            source_file: Source file path
            line_num: Line number in source file
            resolved_from: Optional resolved_from location
            current_section_path: Path of containing section

        Returns:
            Created Element
        """
        source_location = SourceLocation(
            file=source_file,
            line=line_num,
            end_line=line_num,  # Initialize end_line to start (Issue #136)
            resolved_from=resolved_from,
        )
        return Element(
            type="list",
            source_location=source_location,
            attributes={"list_type": list_type},
            parent_section=current_section_path,
        )

    def _parse_elements(
        self,
        lines: list[tuple[str, Path, int, SourceLocation | None]],
        sections: list[Section],
        attributes: dict[str, str],
    ) -> tuple[list[Element], list[ParseWarning]]:
        """Parse elements from document lines.

        Args:
            lines: Expanded lines with source info
            sections: Parsed sections for parent context
            attributes: Document attributes for substitution

        Returns:
            Tuple of (elements, parse_warnings)
        """
        warnings: list[ParseWarning] = []
        elements: list[Element] = []
        current_section_path = ""
        pending_code_language: str | None = None
        pending_plantuml_info: tuple[str | None, str | None] | None = None
        pending_mermaid_info: tuple[str | None, str | None] | None = None
        pending_ditaa_info: tuple[str | None, str | None] | None = None
        in_code_block = False
        in_plantuml_block = False
        in_mermaid_block = False
        in_ditaa_block = False
        in_table = False
        current_list_type: str | None = None  # Track if we're in a list
        current_list_element: Element | None = None  # Track list for end_line (#136)
        # Track ALL open blocks for end_line (Issue #157: use stack instead of single element)
        open_blocks: list[Element] = []
        # Content tracking for Issue #159
        code_block_content: list[str] = []
        plantuml_content: list[str] = []
        mermaid_content: list[str] = []
        ditaa_content: list[str] = []
        table_content: list[str] = []
        list_content: list[str] = []

        for line_text, source_file, line_num, resolved_from in lines:
            # Issue #207: Track current section for parent_section (but skip if inside blocks)
            in_any_block = (
                in_code_block or in_plantuml_block or in_mermaid_block or in_ditaa_block or in_table
            )
            if not in_any_block:
                section_match = SECTION_PATTERN.match(line_text)
                if section_match:
                    title = section_match.group(2).strip()
                    # Apply attribute substitution to section titles so they match
                    # the substituted titles stored in `sections`.
                    if attributes:

                        def _sub_attr(match: re.Match) -> str:
                            name = match.group(1)
                            return attributes.get(name, match.group(0))

                        title = re.sub(r"\{([^}]+)\}", _sub_attr, title)
                    current_section_path = self._find_section_path(sections, title)
                    continue

            # Detect code block attribute [source,language]
            code_attr_match = CODE_BLOCK_START_PATTERN.match(line_text)
            if code_attr_match:
                pending_code_language = code_attr_match.group(1)
                continue

            # Detect plantuml block attribute [plantuml,name,format]
            plantuml_attr_match = PLANTUML_BLOCK_START_PATTERN.match(line_text)
            if plantuml_attr_match:
                name = plantuml_attr_match.group(1)
                fmt = plantuml_attr_match.group(2)
                pending_plantuml_info = (name, fmt)
                continue

            # Detect mermaid block attribute [mermaid,name,format]
            mermaid_attr_match = MERMAID_BLOCK_START_PATTERN.match(line_text)
            if mermaid_attr_match:
                name = mermaid_attr_match.group(1)
                fmt = mermaid_attr_match.group(2)
                pending_mermaid_info = (name, fmt)
                continue

            # Detect ditaa block attribute [ditaa,name,format]
            ditaa_attr_match = DITAA_BLOCK_START_PATTERN.match(line_text)
            if ditaa_attr_match:
                name = ditaa_attr_match.group(1)
                fmt = ditaa_attr_match.group(2)
                pending_ditaa_info = (name, fmt)
                continue

            # Detect listing delimiter ----
            if LISTING_DELIMITER_PATTERN.match(line_text):
                in_any_block = (
                    in_code_block or in_plantuml_block or in_mermaid_block or in_ditaa_block
                )
                if not in_any_block:
                    if pending_plantuml_info is not None:
                        # Start of plantuml block
                        in_plantuml_block = True
                        plantuml_content = []  # Initialize content tracking (Issue #159)
                        name, fmt = pending_plantuml_info
                        element = self._create_diagram_element(
                            "plantuml",
                            name,
                            fmt,
                            source_file,
                            line_num,
                            resolved_from,
                            current_section_path,
                        )
                        elements.append(element)
                        open_blocks.append(element)
                        pending_plantuml_info = None
                    elif pending_mermaid_info is not None:
                        # Start of mermaid block
                        in_mermaid_block = True
                        mermaid_content = []  # Initialize content tracking (Issue #159)
                        name, fmt = pending_mermaid_info
                        element = self._create_diagram_element(
                            "mermaid",
                            name,
                            fmt,
                            source_file,
                            line_num,
                            resolved_from,
                            current_section_path,
                        )
                        elements.append(element)
                        open_blocks.append(element)
                        pending_mermaid_info = None
                    elif pending_ditaa_info is not None:
                        # Start of ditaa block
                        in_ditaa_block = True
                        ditaa_content = []  # Initialize content tracking (Issue #159)
                        name, fmt = pending_ditaa_info
                        element = self._create_diagram_element(
                            "ditaa",
                            name,
                            fmt,
                            source_file,
                            line_num,
                            resolved_from,
                            current_section_path,
                        )
                        elements.append(element)
                        open_blocks.append(element)
                        pending_ditaa_info = None
                    elif pending_code_language is not None:
                        # Start of code block
                        in_code_block = True
                        code_block_content = []  # Initialize content tracking (Issue #159)
                        source_location = SourceLocation(
                            file=source_file,
                            line=line_num,
                            resolved_from=resolved_from,
                        )
                        element = Element(
                            type="code",
                            source_location=source_location,
                            attributes={"language": pending_code_language},
                            parent_section=current_section_path,
                        )
                        elements.append(element)
                        open_blocks.append(element)
                    pending_code_language = None
                elif in_code_block:
                    # End of code block - save content (Issue #159)
                    if open_blocks:
                        open_blocks[-1].attributes["content"] = "\n".join(code_block_content)
                    in_code_block = False
                    self._close_open_block(open_blocks, line_num)
                elif in_plantuml_block:
                    # End of plantuml block - save content (Issue #159)
                    if open_blocks:
                        open_blocks[-1].attributes["content"] = "\n".join(plantuml_content)
                    in_plantuml_block = False
                    self._close_open_block(open_blocks, line_num)
                elif in_mermaid_block:
                    # End of mermaid block - save content (Issue #159)
                    if open_blocks:
                        open_blocks[-1].attributes["content"] = "\n".join(mermaid_content)
                    in_mermaid_block = False
                    self._close_open_block(open_blocks, line_num)
                elif in_ditaa_block:
                    # End of ditaa block - save content (Issue #159)
                    if open_blocks:
                        open_blocks[-1].attributes["content"] = "\n".join(ditaa_content)
                    in_ditaa_block = False
                    self._close_open_block(open_blocks, line_num)
                continue

            # Detect table delimiter |===
            if TABLE_DELIMITER_PATTERN.match(line_text):
                if not in_table:
                    # Start of table
                    in_table = True
                    table_content = []  # Initialize content tracking (Issue #159)
                    source_location = SourceLocation(
                        file=source_file,
                        line=line_num,
                        resolved_from=resolved_from,
                    )
                    element = Element(
                        type="table",
                        source_location=source_location,
                        attributes={},
                        parent_section=current_section_path,
                    )
                    elements.append(element)
                    open_blocks.append(element)
                else:
                    # End of table - save content (Issue #159)
                    if open_blocks:
                        open_blocks[-1].attributes["content"] = "\n".join(table_content)
                    in_table = False
                    self._close_open_block(open_blocks, line_num)
                continue

            # Detect image macro
            image_match = IMAGE_PATTERN.match(line_text)
            if image_match:
                target = image_match.group(1)
                alt_text = image_match.group(2) or ""
                source_location = SourceLocation(
                    file=source_file,
                    line=line_num,
                    end_line=line_num,  # Single-line element
                    resolved_from=resolved_from,
                )
                elements.append(
                    Element(
                        type="image",
                        source_location=source_location,
                        attributes={"target": target, "alt": alt_text},
                        parent_section=current_section_path,
                    )
                )
                continue

            # Detect admonition
            admonition_match = ADMONITION_PATTERN.match(line_text)
            if admonition_match:
                admonition_type = admonition_match.group(1)
                content = admonition_match.group(2)
                source_location = SourceLocation(
                    file=source_file,
                    line=line_num,
                    end_line=line_num,  # Single-line element
                    resolved_from=resolved_from,
                )
                elements.append(
                    Element(
                        type="admonition",
                        source_location=source_location,
                        attributes={"admonition_type": admonition_type, "content": content},
                        parent_section=current_section_path,
                    )
                )
                # Save list content before reset (Issue #159)
                if current_list_element is not None and list_content:
                    current_list_element.attributes["content"] = "\n".join(list_content)
                current_list_type = None  # Reset list tracking
                current_list_element = None
                continue

            # Detect lists (unordered, ordered, description)
            # Check for unordered list (* item)
            if UNORDERED_LIST_PATTERN.match(line_text):
                if current_list_type != "unordered":
                    # Save previous list content if any (Issue #159)
                    if current_list_element is not None and list_content:
                        current_list_element.attributes["content"] = "\n".join(list_content)
                    # Start of a new unordered list
                    current_list_type = "unordered"
                    list_content = []  # Initialize content tracking (Issue #159)
                    current_list_element = self._create_list_element(
                        "unordered",
                        source_file,
                        line_num,
                        resolved_from,
                        current_section_path,
                    )
                    elements.append(current_list_element)
                # Collect list item content (Issue #159)
                list_content.append(line_text)
                if current_list_element is not None:
                    # Continue list - update end_line (Issue #136)
                    current_list_element.source_location.end_line = line_num
                continue

            # Check for ordered list (. item)
            if ORDERED_LIST_PATTERN.match(line_text):
                if current_list_type != "ordered":
                    # Save previous list content if any (Issue #159)
                    if current_list_element is not None and list_content:
                        current_list_element.attributes["content"] = "\n".join(list_content)
                    # Start of a new ordered list
                    current_list_type = "ordered"
                    list_content = []  # Initialize content tracking (Issue #159)
                    current_list_element = self._create_list_element(
                        "ordered",
                        source_file,
                        line_num,
                        resolved_from,
                        current_section_path,
                    )
                    elements.append(current_list_element)
                # Collect list item content (Issue #159)
                list_content.append(line_text)
                if current_list_element is not None:
                    # Continue list - update end_line (Issue #136)
                    current_list_element.source_location.end_line = line_num
                continue

            # Check for description list (term:: definition)
            if DESCRIPTION_LIST_PATTERN.match(line_text):
                if current_list_type != "description":
                    # Start of a new description list
                    current_list_type = "description"
                    current_list_element = self._create_list_element(
                        "description",
                        source_file,
                        line_num,
                        resolved_from,
                        current_section_path,
                    )
                    elements.append(current_list_element)
                elif current_list_element is not None:
                    # Continue list - update end_line (Issue #136)
                    current_list_element.source_location.end_line = line_num
                continue

            # If line is not a list item, reset list tracking
            if line_text.strip():
                # Save list content before reset (Issue #159)
                if current_list_element is not None and list_content:
                    current_list_element.attributes["content"] = "\n".join(list_content)
                current_list_type = None
                current_list_element = None

            # Collect content for open blocks (Issue #159)
            if in_code_block:
                code_block_content.append(line_text)
            elif in_plantuml_block:
                plantuml_content.append(line_text)
            elif in_mermaid_block:
                mermaid_content.append(line_text)
            elif in_ditaa_block:
                ditaa_content.append(line_text)
            elif in_table:
                table_content.append(line_text)

        # Handle ALL unclosed blocks - set end_line to last line of their source file
        # Issue #146: unclosed code blocks should have proper end_line
        # Issue #157: ALL unclosed blocks should be detected, not just the last one
        for unclosed_block in open_blocks:
            source_file = unclosed_block.source_location.file
            max_line = max(line_num for _, file, line_num, _ in lines if file == source_file)
            unclosed_block.source_location.end_line = max_line

            # Add warning for unclosed block (Issue #148)
            block_type = unclosed_block.type
            block_line = unclosed_block.source_location.line
            if block_type == "table":
                warning_type = WarningType.UNCLOSED_TABLE
                warning_msg = f"Table starting at line {block_line} is not properly closed"
            else:
                warning_type = WarningType.UNCLOSED_BLOCK
                warning_msg = (
                    f"{block_type.capitalize()} block starting at line {block_line} "
                    "is not properly closed"
                )

            warnings.append(
                ParseWarning(
                    type=warning_type,
                    file=source_file,
                    line=block_line,
                    message=warning_msg,
                )
            )

        # Save list content if list is still open at end of file (Issue #159)
        if current_list_element is not None and list_content:
            current_list_element.attributes["content"] = "\n".join(list_content)

        return elements, warnings

    def _find_section_path(self, sections: list[Section], title: str) -> str:
        """Find the path of a section by its title.

        Args:
            sections: List of sections to search
            title: Title to find

        Returns:
            Section path or empty string if not found
        """
        for section in sections:
            if section.title == title:
                return section.path
            # Search in children
            result = self._find_section_path(section.children, title)
            if result:
                return result
        return ""

    def _parse_cross_references(
        self,
        lines: list[tuple[str, Path, int, SourceLocation | None]],
    ) -> list[CrossReference]:
        """Parse cross-references from document lines.

        Args:
            lines: Expanded lines with source info

        Returns:
            List of extracted cross-references
        """
        cross_references: list[CrossReference] = []

        for line_text, source_file, line_num, resolved_from in lines:
            # Find all cross-references in the line
            for match in XREF_PATTERN.finditer(line_text):
                target = match.group(1).strip()
                display_text = match.group(2)
                if display_text:
                    display_text = display_text.strip()

                source_location = SourceLocation(
                    file=source_file,
                    line=line_num,
                    resolved_from=resolved_from,
                )

                cross_references.append(
                    CrossReference(
                        type="internal",
                        target=target,
                        source_location=source_location,
                        text=display_text,
                    )
                )

        return cross_references
