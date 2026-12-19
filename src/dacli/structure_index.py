"""Structure Index for fast document lookups.

This module provides an in-memory index for fast lookups of document
structure and sections. It is built from parsed documents (AsciiDoc
or Markdown) and supports the API endpoints defined in the specification.

Key features:
- O(1) lookup by hierarchical path
- Element filtering by type and section
- Simple text search across section titles
- Statistics for health checks
"""

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from dacli.asciidoc_parser import AsciidocDocument
from dacli.models import Document, Element, Section

logger = logging.getLogger(__name__)


@dataclass
class SearchResult:
    """A search result with context.

    Attributes:
        path: Hierarchical path to the match
        line: Line number in source file
        context: Matching text/context
        score: Relevance score (0-1)
    """

    path: str
    line: int
    context: str
    score: float


class StructureIndex:
    """In-memory index for fast document structure lookups and full-text search.

    This class builds and maintains an index of document structure
    from parsed AsciiDoc and Markdown documents. It provides fast
    lookups by path, level, element type, and full-text search.

    Attributes:
        _path_to_section: Mapping of hierarchical path to Section
        _level_to_sections: Mapping of level to list of Sections
        _elements: List of all elements
        _type_to_elements: Mapping of element type to list of Elements
        _section_to_elements: Mapping of section path to list of Elements
        _file_to_sections: Mapping of file path to list of Sections
        _section_content: Mapping of section path to content for full-text search
        _documents: List of indexed documents
        _index_ready: Whether the index has been built
    """

    def __init__(self) -> None:
        """Initialize an empty index."""
        self._path_to_section: dict[str, Section] = {}
        self._level_to_sections: dict[int, list[Section]] = {}
        self._elements: list[Element] = []
        self._type_to_elements: dict[str, list[Element]] = {}
        self._section_to_elements: dict[str, list[Element]] = {}
        self._file_to_sections: dict[Path, list[Section]] = {}
        self._section_content: dict[str, str] = {}  # Content for full-text search
        self._documents: list[Document] = []
        self._top_level_sections: list[Section] = []
        self._circular_include_errors: list[dict] = []
        self._build_warnings: list[str] = []  # Issue #268: Store duplicate path warnings
        self._index_ready: bool = False

    def build_from_documents(self, documents: list[Document]) -> list[str]:
        """Build index from parsed documents.

        Args:
            documents: List of parsed documents (AsciiDoc or Markdown)

        Returns:
            List of warning messages (e.g., duplicate paths)
        """
        warnings: list[str] = []

        # Clear existing index
        self.clear()

        self._documents = documents

        # Index all sections and elements from each document
        for doc in documents:
            # Index sections recursively
            for section in doc.sections:
                self._top_level_sections.append(section)
                section_warnings = self._index_section(section)
                warnings.extend(section_warnings)

            # Index elements
            for element in doc.elements:
                self._index_element(element)

        self._build_warnings = warnings  # Issue #268: Store for validation
        self._index_ready = True
        logger.info(
            f"Index built: {len(self._path_to_section)} sections, "
            f"{len(self._elements)} elements from {len(documents)} documents"
        )

        return warnings

    def get_structure(self, max_depth: int | None = None) -> dict:
        """Get hierarchical document structure.

        Args:
            max_depth: Maximum depth to return (None for unlimited)

        Returns:
            Dictionary with 'sections' (hierarchical tree) and 'total_sections'
        """
        if max_depth is not None:
            sections = [
                self._section_to_dict(s, max_depth, current_depth=1)
                for s in self._top_level_sections
            ]
        else:
            sections = [
                self._section_to_dict(s, max_depth=None, current_depth=1)
                for s in self._top_level_sections
            ]

        return {
            "sections": sections,
            "total_sections": len(self._path_to_section),
        }

    def get_section(self, path: str) -> Section | None:
        """Find section by hierarchical path.

        Args:
            path: Hierarchical path (e.g., "/chapter-1/section-2")

        Returns:
            Section if found, None otherwise
        """
        return self._path_to_section.get(path)

    def get_sections_at_level(self, level: int) -> list[Section]:
        """Get all sections at a specific level.

        Args:
            level: Nesting level (1 = chapter, 2 = section, etc.)

        Returns:
            List of sections at the specified level
        """
        return self._level_to_sections.get(level, [])

    def get_sections_by_file(self, file_path: Path) -> list[Section]:
        """Get all sections defined in a specific file.

        Args:
            file_path: Path to the source file

        Returns:
            List of sections in the file (empty if file not indexed)
        """
        return self._file_to_sections.get(file_path, [])

    def get_included_files(self) -> set[Path]:
        """Get every file that an indexed document includes.

        Covers nested includes and include targets without headings.

        Returns:
            Set of resolved include target paths
        """
        included: set[Path] = set()
        for doc in self._documents:
            if isinstance(doc, AsciidocDocument):
                included.update(inc.target_path for inc in doc.includes)
        return included

    def get_source_files(self) -> set[Path]:
        """Get every file the index was built from.

        Covers root documents, files that hold sections, and all include
        targets (also those without headings or outside the docs root).

        Returns:
            Set of file paths
        """
        files = set(self._file_to_sections)
        files.update(doc.file_path for doc in self._documents)
        files.update(self.get_included_files())
        return files

    def get_suggestions(self, requested_path: str, max_suggestions: int = 5) -> list[str]:
        """Get path suggestions for a non-existent path.

        Finds similar paths using prefix and suffix matching.
        Useful for providing helpful suggestions in 404 error responses.

        Args:
            requested_path: The requested path that was not found
            max_suggestions: Maximum number of suggestions to return

        Returns:
            List of similar existing paths, sorted by relevance
        """
        if not requested_path:
            return []

        suggestions: list[tuple[int, str]] = []  # (score, path)

        for existing_path in self._path_to_section.keys():
            score = self._calculate_path_similarity(requested_path, existing_path)
            if score > 0:
                suggestions.append((score, existing_path))

        # Sort by score descending, then by path alphabetically
        suggestions.sort(key=lambda x: (-x[0], x[1]))

        return [path for _, path in suggestions[:max_suggestions]]

    def _calculate_path_similarity(self, requested: str, existing: str) -> int:
        """Calculate similarity score between two paths.

        Handles the file-prefix path format from ADR-008:
        - file/path:section.subsection
        - file/path (root sections, no colon)

        Args:
            requested: The requested path
            existing: An existing path to compare

        Returns:
            Similarity score (higher = more similar), 0 = no match
        """
        score = 0

        # Parse paths into file and section components
        req_file, req_section = self._parse_path_components(requested)
        ext_file, ext_section = self._parse_path_components(existing)

        # File path matching (highest priority)
        if req_file and ext_file:
            if req_file == ext_file:
                score += 15  # Exact file match
            else:
                # Directory matching
                req_dirs = req_file.split("/")
                ext_dirs = ext_file.split("/")

                # Same directory (parent path)
                if len(req_dirs) > 1 and len(ext_dirs) > 1:
                    req_parent = "/".join(req_dirs[:-1])
                    ext_parent = "/".join(ext_dirs[:-1])
                    if req_parent == ext_parent:
                        score += 8  # Same directory
                    elif req_parent in ext_parent or ext_parent in req_parent:
                        score += 4  # Partial directory match

                # Filename matching
                req_filename = req_dirs[-1].lower()
                ext_filename = ext_dirs[-1].lower()
                if req_filename == ext_filename:
                    score += 5  # Same filename
                elif req_filename in ext_filename or ext_filename in req_filename:
                    score += 3  # Partial filename match

        # Section path matching
        if req_section and ext_section:
            req_parts = req_section.split(".")
            ext_parts = ext_section.split(".")

            # Same section parent
            if len(req_parts) > 1 and len(ext_parts) > 1:
                req_parent = ".".join(req_parts[:-1])
                ext_parent = ".".join(ext_parts[:-1])
                if req_parent == ext_parent:
                    score += 6  # Same section parent

            # Section name matching
            req_last = req_parts[-1].lower()
            ext_last = ext_parts[-1].lower()
            if req_last == ext_last:
                score += 5  # Exact section name match
            elif req_last in ext_last or ext_last in req_last:
                score += 3  # Partial section name match

        # Cross-component matching (section name in file, or vice versa)
        if req_section and not ext_section:
            # Requested has section, existing is root - check if section name matches filename
            req_last = req_section.split(".")[-1].lower()
            ext_filename = ext_file.split("/")[-1].lower() if ext_file else ""
            if req_last in ext_filename or ext_filename in req_last:
                score += 2

        if not req_section and ext_section:
            # Requested is root-like, existing has section - check if filename matches section
            req_filename = req_file.split("/")[-1].lower() if req_file else requested.lower()
            ext_last = ext_section.split(".")[-1].lower()
            if req_filename in ext_last or ext_last in req_filename:
                score += 2

        # Fallback: simple substring matching for edge cases
        if score == 0:
            req_lower = requested.lower()
            ext_lower = existing.lower()
            if req_lower in ext_lower or ext_lower in req_lower:
                score += 1

        return score

    @staticmethod
    def normalize_path(path: str) -> tuple[str, bool]:
        """Normalize a path by converting extra colons to dots.

        The correct path format is:
        - Colon (:) separates document from first-level section
        - Dot (.) separates nested sections
        Example: doc:section.subsection.detail

        Args:
            path: Path that may contain multiple colons

        Returns:
            Tuple of (normalized_path, had_extra_colons)
            - normalized_path: Path with extra colons converted to dots
            - had_extra_colons: True if path had more than one colon
        """
        if path.count(":") <= 1:
            return path, False

        # Split at first colon only
        parts = path.split(":", 1)
        if len(parts) == 2:
            # Convert additional colons in section part to dots
            file_part = parts[0]
            section_part = parts[1].replace(":", ".")
            return f"{file_part}:{section_part}", True

        return path, False

    def _parse_path_components(self, path: str) -> tuple[str, str]:
        """Parse a path into file and section components.

        Args:
            path: Path in format "file/path:section.subsection" or "file/path"
                  Also handles legacy format "section.subsection" (no colon, no slash)

        Returns:
            Tuple of (file_component, section_component).
            For legacy paths without colon or slash, returns ("", path) to treat as section.
        """
        if ":" in path:
            # New format: file:section
            parts = path.split(":", 1)
            return parts[0], parts[1]
        elif "/" in path:
            # Root section with file path (no colon means no section part)
            return path, ""
        else:
            # Legacy format or simple section name - treat as section, not file
            return "", path

    def get_elements(
        self,
        element_type: str | None = None,
        section_path: str | None = None,
        recursive: bool = False,
    ) -> list[Element]:
        """Get elements, optionally filtered by type and/or section.

        Args:
            element_type: Optional type filter (code, table, image, etc.)
            section_path: Optional section path filter
            recursive: If True, include elements from child sections (prefix match).
                       If False, use exact section match (default).

        Returns:
            List of matching elements
        """
        # Start with all elements or filtered by type
        if element_type is not None:
            elements = self._type_to_elements.get(element_type, [])
        else:
            elements = self._elements

        # Further filter by section if specified
        if section_path is not None:
            if recursive:
                # Prefix match: include elements from child sections
                # Match exact path or path followed by separator (. or :)
                elements = [
                    e
                    for e in elements
                    if e.parent_section == section_path
                    or e.parent_section.startswith(section_path + ".")
                    or e.parent_section.startswith(section_path + ":")
                ]
            else:
                # Exact match only
                elements = [e for e in elements if e.parent_section == section_path]

        return elements

    def search(
        self,
        query: str,
        scope: str | None = None,
        case_sensitive: bool = False,
        max_results: int = 20,
        whole_word: bool = False,
    ) -> list[SearchResult]:
        """Search for content matching query.

        Searches both section titles and section content.

        Args:
            query: Search query string
            scope: Optional path prefix to limit search scope
            case_sensitive: Whether search is case-sensitive
            max_results: Maximum number of results to return (default: 20)
            whole_word: If True, match the query only where no letter, digit,
                        underscore or hyphen touches it, so that "R-021" does
                        not match "ADR-021" (Issue #302)

        Returns:
            List of SearchResult objects
        """
        results: list[SearchResult] = []
        find = self._build_matcher(query, case_sensitive, whole_word)

        for path, section in self._path_to_section.items():
            # Check scope filter
            if scope is not None and not path.startswith(scope):
                continue

            # Check title match
            match_pos = find(section.title)
            if match_pos >= 0:
                # Calculate simple relevance score - title matches score higher
                score = 1.0 - (match_pos / max(len(section.title), 1)) * 0.3

                results.append(
                    SearchResult(
                        path=path,
                        line=section.source_location.line,
                        context=section.title,
                        score=score,
                    )
                )
                continue  # Don't also search content if title matched

            # Check content match
            content = self._section_content.get(path, "")
            match_pos = find(content)
            if match_pos >= 0:
                # Create context snippet around the match
                context = self._build_context_snippet(content, match_pos, query)

                # Content matches score lower than title matches
                score = 0.7 - (match_pos / max(len(content), 1)) * 0.2

                # Find the line number of the match
                line = section.source_location.line
                lines_before_match = content[:match_pos].count("\n")
                line += lines_before_match

                results.append(
                    SearchResult(
                        path=path,
                        line=line,
                        context=context,
                        score=score,
                    )
                )

        # Sort by score descending
        results.sort(key=lambda r: r.score, reverse=True)

        return results[:max_results]

    @staticmethod
    def _build_matcher(query: str, case_sensitive: bool, whole_word: bool):
        """Build a function that finds the query in a text.

        Args:
            query: Search query string, always taken literally
            case_sensitive: Whether matching is case-sensitive
            whole_word: Whether the match must be a word of its own (Issue #302)

        Returns:
            Function that maps a text to the position of the first match,
            or -1 if there is none
        """
        if whole_word:
            # The query is escaped: it never acts as a regular expression.
            flags = 0 if case_sensitive else re.IGNORECASE
            pattern = re.compile(rf"(?<![\w-]){re.escape(query)}(?![\w-])", flags)

            def find_word(text: str) -> int:
                match = pattern.search(text)
                return match.start() if match else -1

            return find_word

        needle = query if case_sensitive else query.lower()

        def find_substring(text: str) -> int:
            return (text if case_sensitive else text.lower()).find(needle)

        return find_substring

    def _build_context_snippet(
        self, content: str, match_pos: int, query: str, context_chars: int = 40
    ) -> str:
        """Build a context snippet around the match position.

        Args:
            content: Full content text
            match_pos: Position of the match
            query: The search query
            context_chars: Number of characters to show before/after match

        Returns:
            Context snippet with ellipsis if truncated
        """
        start = max(0, match_pos - context_chars)
        end = min(len(content), match_pos + len(query) + context_chars)

        snippet = content[start:end]

        # Clean up whitespace and add ellipsis
        snippet = " ".join(snippet.split())
        if start > 0:
            snippet = "..." + snippet
        if end < len(content):
            snippet = snippet + "..."

        return snippet

    def clear(self) -> None:
        """Clear the index."""
        self._path_to_section.clear()
        self._level_to_sections.clear()
        self._elements.clear()
        self._type_to_elements.clear()
        self._section_to_elements.clear()
        self._file_to_sections.clear()
        self._section_content.clear()
        self._documents.clear()
        self._top_level_sections.clear()
        self._circular_include_errors.clear()
        self._build_warnings.clear()
        self._index_ready = False

    def stats(self) -> dict:
        """Return index statistics.

        Returns:
            Dictionary with index statistics for health checks
        """
        return {
            "total_sections": len(self._path_to_section),
            "total_elements": len(self._elements),
            "total_documents": len(self._documents),
            "sections_with_content": len(self._section_content),
            "index_ready": self._index_ready,
            "sections_by_level": {
                level: len(sections) for level, sections in self._level_to_sections.items()
            },
            "elements_by_type": {
                etype: len(elements) for etype, elements in self._type_to_elements.items()
            },
        }

    def get_dependencies(self) -> dict:
        """Get include dependencies across all documents.

        Builds an include tree showing which files include which other files.
        Only AsciiDoc documents contribute (Markdown has no includes).

        Returns:
            Dictionary with 'include_tree' (file → list of included files,
            paths relative to docs root) and 'cross_references' (empty list,
            reserved for future use).
        """
        include_tree: dict[str, list[str]] = {}

        for doc in self._documents:
            if not isinstance(doc, AsciidocDocument) or not doc.includes:
                continue

            # Use the document's parent directory as base for relative paths
            docs_root = doc.file_path.parent
            source_key = doc.file_path.name

            targets = []
            for inc in doc.includes:
                try:
                    rel_target = inc.target_path.relative_to(docs_root)
                except ValueError:
                    # Target outside docs_root — use filename only
                    rel_target = inc.target_path.name
                targets.append(str(rel_target))

            if targets:
                include_tree[source_key] = targets

        return {"include_tree": include_tree, "cross_references": []}

    def _index_section(self, section: Section) -> list[str]:
        """Index a section and its children recursively.

        Args:
            section: Section to index

        Returns:
            List of warning messages
        """
        warnings: list[str] = []

        # Check for duplicate path
        if section.path in self._path_to_section:
            warnings.append(
                f"Duplicate section path: '{section.path}' "
                f"(first at {self._path_to_section[section.path].source_location.file}:"
                f"{self._path_to_section[section.path].source_location.line}, "
                f"duplicate at {section.source_location.file}:{section.source_location.line})"
            )
            # Reject the duplicate - do not add to any index
            # Still index children recursively in case they have unique paths
            for child in section.children:
                child_warnings = self._index_section(child)
                warnings.extend(child_warnings)
            return warnings

        # Index by path
        self._path_to_section[section.path] = section

        # Index by level
        if section.level not in self._level_to_sections:
            self._level_to_sections[section.level] = []
        self._level_to_sections[section.level].append(section)

        # Index by file
        file_path = section.source_location.file
        if file_path not in self._file_to_sections:
            self._file_to_sections[file_path] = []
        self._file_to_sections[file_path].append(section)

        # Read and store section content for full-text search
        self._store_section_content(section)

        # Index children recursively
        for child in section.children:
            child_warnings = self._index_section(child)
            warnings.extend(child_warnings)

        return warnings

    def _store_section_content(self, section: Section) -> None:
        """Read and store section content for full-text search.

        Args:
            section: Section to read content for
        """
        try:
            file_path = section.source_location.file
            if not file_path.exists():
                return

            content = file_path.read_text(encoding="utf-8")
            lines = content.splitlines()

            start_line = section.source_location.line - 1  # Convert to 0-based
            end_line = section.source_location.end_line
            if end_line is None:
                end_line = len(lines)

            section_content = "\n".join(lines[start_line:end_line])
            self._section_content[section.path] = section_content
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("Failed to read content for section '%s': %s", section.path, e)

    def _index_element(self, element: Element) -> None:
        """Index an element.

        Args:
            element: Element to index
        """
        # Assign index within parent section (0-based)
        if element.parent_section not in self._section_to_elements:
            self._section_to_elements[element.parent_section] = []
        element.index = len(self._section_to_elements[element.parent_section])

        # Add to all elements list
        self._elements.append(element)

        # Index by type
        if element.type not in self._type_to_elements:
            self._type_to_elements[element.type] = []
        self._type_to_elements[element.type].append(element)

        # Index by parent section
        self._section_to_elements[element.parent_section].append(element)

    def _section_to_dict(
        self,
        section: Section,
        max_depth: int | None,
        current_depth: int,
    ) -> dict:
        """Convert a section to a dictionary for API response.

        Args:
            section: Section to convert
            max_depth: Maximum depth to include children
            current_depth: Current depth in the tree

        Returns:
            Dictionary representation of the section
        """
        result = {
            "path": section.path,
            "title": section.title,
            "level": section.level,
            "location": {
                "file": str(section.source_location.file),
                "line": section.source_location.line,
                "end_line": section.source_location.end_line,
            },
        }

        # Include children based on max_depth
        # Issue #218: Changed < to <= so max_depth=N shows depths 0..N
        if max_depth is None or current_depth <= max_depth:
            result["children"] = [
                self._section_to_dict(child, max_depth, current_depth + 1)
                for child in section.children
            ]
        else:
            result["children"] = []

        return result
