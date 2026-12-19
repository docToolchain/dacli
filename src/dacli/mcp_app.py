"""FastMCP Application for MCP Documentation Server.

This module provides the MCP server using FastMCP. It exposes tools for
document navigation, content access, search, and manipulation.

Tools:
    - get_structure: Get hierarchical document structure
    - get_section: Read content of a specific section
    - search: Search for content in documentation
    - get_elements: Get elements (code, tables, images)
    - update_section: Update section content
    - insert_content: Insert content relative to a section
    - get_metadata: Get project or section metadata
"""

import functools
import logging
import sys
import threading
from pathlib import Path

from fastmcp import FastMCP

from dacli import __version__
from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.file_handler import FileReadError, FileSystemHandler
from dacli.file_utils import find_doc_files
from dacli.index_builder import build_index as _build_index
from dacli.index_freshness import IndexFreshness
from dacli.markdown_parser import MarkdownStructureParser
from dacli.services import (
    get_project_metadata,
    get_section_metadata,
)
from dacli.services import (
    insert_content as service_insert_content,
)
from dacli.services import (
    read_section as service_read_section,
)
from dacli.services import (
    update_section as service_update_section,
)
from dacli.services import (
    validate_structure as service_validate_structure,
)
from dacli.structure_index import StructureIndex

# Configure logging to stderr (stdout is reserved for MCP protocol)
logging.basicConfig(
    level=logging.WARNING,
    format="%(levelname)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)


def create_mcp_server(
    docs_root: Path | str | None = None,
    *,
    respect_gitignore: bool = True,
    include_hidden: bool = False,
) -> FastMCP:
    """Create and configure the MCP server.

    Args:
        docs_root: Root directory containing documentation files.
                   If None, uses current directory.
        respect_gitignore: If True, exclude files matching .gitignore patterns.
        include_hidden: If True, include files in hidden directories.

    Returns:
        Configured FastMCP instance with all tools registered.
    """
    # Resolve docs root
    if docs_root is None:
        docs_root = Path.cwd()
    elif isinstance(docs_root, str):
        docs_root = Path(docs_root)
    docs_root = docs_root.resolve()

    # Create server instance
    mcp = FastMCP(
        name="dacli",
        version=__version__,
    )

    # Initialize components
    index = StructureIndex()
    file_handler = FileSystemHandler()
    asciidoc_parser = AsciidocStructureParser(base_path=docs_root)
    markdown_parser = MarkdownStructureParser(base_path=docs_root)

    def indexed_files() -> set[Path]:
        """All files the index depends on: scanned documents plus include targets."""
        files = {
            file_path
            for pattern in ("*.adoc", "*.md")
            for file_path in find_doc_files(
                docs_root,
                pattern,
                respect_gitignore=respect_gitignore,
                include_hidden=include_hidden,
            )
        }
        files.update(index.get_source_files())
        return files

    # Issue #304: The index is valid only while the files stay as they were
    # when it was built. Tool calls run in worker threads, so one lock guards
    # the freshness check, a possible rebuild and the tool body.
    freshness = IndexFreshness(indexed_files)
    index_lock = threading.RLock()

    def rebuild_index() -> None:
        """Rebuild the index from the files on disk.

        Runs at startup, after the server's own writes, and whenever files
        were changed from outside (Issue #304).
        """
        seen = freshness.snapshot()
        _build_index(
            docs_root,
            index,
            asciidoc_parser,
            markdown_parser,
            respect_gitignore=respect_gitignore,
            include_hidden=include_hidden,
        )
        freshness.record(seen)

    def refresh_before_write(section_path: str) -> None:
        """Make sure the line range of a section is current before writing to it.

        Compares file content, so it also catches a change that left size
        and modification time untouched (Issue #304).
        """
        section = index.get_section(section_path.lstrip("/"))
        if section is not None and freshness.file_changed(section.source_location.file):
            rebuild_index()

    def index_tool(fn):
        """Register fn as an MCP tool that sees the files as they are on disk now."""

        @functools.wraps(fn)
        def on_current_index(*args, **kwargs):
            with index_lock:
                if freshness.is_stale():
                    rebuild_index()
                return fn(*args, **kwargs)

        return mcp.tool()(on_current_index)

    # Build initial index
    rebuild_index()

    # Register tools
    @index_tool
    def get_structure(max_depth: int | None = None) -> dict:
        """Get the hierarchical document structure.

        Use this tool to understand the layout of the documentation project.
        It returns a tree of sections with their paths, titles, and nesting levels.

        Args:
            max_depth: Maximum depth to return (None for unlimited).
                       Use 1 for top-level sections only, 2 for sections and
                       their direct children, etc.

        Returns:
            Document structure with 'sections' (hierarchical tree) and
            'total_sections' count.

        Raises:
            ValueError: If max_depth is negative.
        """
        # Issue #220: Validate max_depth
        if max_depth is not None and max_depth < 0:
            raise ValueError("max_depth must be non-negative")
        return index.get_structure(max_depth)

    @index_tool
    def get_section(path: str) -> dict | None:
        """Read the content of a specific section.

        Use this tool to retrieve the full content of a documentation section.
        The path is a hierarchical path using dot notation like
        'document-name.chapter-1.section-2'.

        Args:
            path: Hierarchical path to the section (e.g., 'my-doc.introduction.goals').
                  Paths use '.' as separator and include the document name.

        Returns:
            Section data including 'path', 'title', 'content', 'location',
            'format' and 'hash'. Pass 'hash' as expected_hash to
            update_section or insert_content to make sure the section did
            not change in between. Returns dict with 'error' key if section
            not found.
        """
        # The index uses paths without leading slash
        normalized_path = path.lstrip("/")

        section = index.get_section(normalized_path)
        if section is None:
            suggestions = index.get_suggestions(normalized_path)
            return {
                "error": {
                    "code": "PATH_NOT_FOUND",
                    "message": f"Section '{normalized_path}' not found",
                    "details": {
                        "requested_path": normalized_path,
                        "suggestions": suggestions,
                    },
                }
            }

        # Read actual content from file
        try:
            return service_read_section(section, file_handler)
        except FileReadError as e:
            return {"error": f"Failed to read section content: {e}"}

    @index_tool
    def get_sections_at_level(level: int) -> dict:
        """Get all sections at a specific nesting level.

        Use this tool to retrieve all sections at a particular level of the
        document hierarchy. Level 1 represents chapters/top-level sections,
        level 2 represents sub-sections, etc.

        Args:
            level: Nesting level (1 = chapters, 2 = sections, 3 = sub-sections, etc.)

        Returns:
            Dictionary with 'level', 'sections' (list with path and title),
            and 'count'.

        Raises:
            ValueError: If level is not positive (levels are 1-based).
        """
        # Issue #220: Validate level (must be >= 1, levels are 1-based)
        if level < 1:
            raise ValueError("level must be positive (1 = chapters, 2 = sections, etc.)")
        sections = index.get_sections_at_level(level)

        return {
            "level": level,
            "sections": [
                {
                    "path": s.path,
                    "title": s.title,
                }
                for s in sections
            ],
            "count": len(sections),
        }

    @index_tool
    def search(
        query: str,
        scope: str | None = None,
        max_results: int = 20,
        whole_word: bool = False,
    ) -> dict:
        """Search for content in the documentation.

        Use this tool to find sections matching a search query. It searches
        section titles and section content for substrings, ignoring case.

        Args:
            query: Search query string (case-insensitive by default).
            scope: Optional path prefix to limit search scope
                   (e.g., '/architecture' to search only in that section).
            max_results: Maximum number of results to return (default: 20).
            whole_word: Match whole words only. Set this to True when you
                        look up an identifier: 'R-021' then finds R-021 but
                        not ADR-021 or CR-021.

        Returns:
            Search results with 'query', 'results' (list of matches with
            path, line, context, score), and 'total_results'.

        Raises:
            ValueError: If query is empty or whitespace-only.
        """
        # Validate query is not empty
        if not query or not query.strip():
            raise ValueError("Search query cannot be empty")

        # Issue #220: Validate max_results
        if max_results < 0:
            raise ValueError("max_results must be non-negative")

        results = index.search(
            query=query,
            scope=scope,
            case_sensitive=False,
            max_results=max_results,
            whole_word=whole_word,
        )

        return {
            "query": query,
            "results": [
                {
                    "path": r.path,
                    "line": r.line,
                    "context": r.context,
                    "score": r.score,
                }
                for r in results
            ],
            "total_results": len(results),
        }

    @index_tool
    def get_elements(
        element_type: str | None = None,
        section_path: str | None = None,
        recursive: bool = False,
        include_content: bool = False,
        content_limit: int | None = None,
    ) -> dict:
        """Get elements (code blocks, tables, images) from the documentation.

        Use this tool to find specific types of content elements within
        the documentation, such as code examples, tables, or diagrams.

        Args:
            element_type: Filter by type - 'admonition', 'blockquote', 'code', 'image',
                          'list', 'plantuml', 'table'. None returns all elements.
            section_path: Filter by section path (e.g., '/architecture').
            recursive: If True, include elements from child sections.
                       If False (default), only exact section matches.
            include_content: If True, include element content and attributes (Issue #159).
                             If False (default), only return metadata.
            content_limit: Limit content to first N lines (requires include_content=True).

        Returns:
            Dictionary with 'elements' (list of elements with type, location, and
            optionally attributes/content) and 'count'.

        Raises:
            ValueError: If content_limit is negative.
        """
        # Issue #220: Validate content_limit
        if content_limit is not None and content_limit < 0:
            raise ValueError("content_limit must be non-negative")

        elements = index.get_elements(
            element_type=element_type,
            section_path=section_path,
            recursive=recursive,
        )

        # Build element dicts with optional content (Issue #159)
        element_dicts = []
        for e in elements:
            elem_dict = {
                "type": e.type,
                "parent_section": e.parent_section,
                "location": {
                    "file": str(e.source_location.file),
                    "start_line": e.source_location.line,
                    "end_line": e.source_location.end_line,
                },
            }

            # Include attributes if requested (Issue #159)
            if include_content:
                attributes = dict(e.attributes)  # Copy attributes

                # Apply content limit if specified
                if content_limit is not None and "content" in attributes:
                    content = attributes["content"]
                    lines = content.split("\n")
                    if len(lines) > content_limit:
                        attributes["content"] = "\n".join(lines[:content_limit])

                elem_dict["attributes"] = attributes

            element_dicts.append(elem_dict)

        return {
            "elements": element_dicts,
            "count": len(element_dicts),
        }

    @index_tool
    def update_section(
        path: str,
        content: str,
        preserve_title: bool = True,
        expected_hash: str | None = None,
    ) -> dict:
        """Update the content of a section.

        Use this tool to modify the content of an existing documentation section.
        The change is written directly to the source file.

        Args:
            path: Hierarchical path to the section using dot notation
                  (e.g., 'my-doc.introduction').
            content: New section content. If preserve_title is True and content
                     doesn't start with a heading, the original title is preserved.
            preserve_title: Whether to preserve the original section title
                            (default: True). Set to False to use the title from the
                            provided content (content must then include a title).
            expected_hash: Optional section hash for optimistic locking, as
                          returned by get_section or get_metadata. If provided,
                          the update will fail if the current content hash
                          doesn't match (indicating a conflicting modification).

        Returns:
            Success status with 'success', 'path', 'location', 'previous_hash'
            and 'new_hash' (section hashes; 'new_hash' can be used as
            expected_hash for the next update) and 'hash_scope'.
        """
        refresh_before_write(path)
        result = service_update_section(
            index=index,
            file_handler=file_handler,
            path=path,
            content=content,
            preserve_title=preserve_title,
            expected_hash=expected_hash,
        )
        # Rebuild index to reflect file changes if update was successful
        if result.get("success", False):
            rebuild_index()
        return result

    @index_tool
    def insert_content(
        path: str,
        position: str,
        content: str,
        expected_hash: str | None = None,
    ) -> dict:
        """Insert content relative to a section.

        Use this tool to add new content before, after, or at the end of
        an existing section. This is useful for adding new sections or
        appending content.

        Args:
            path: Hierarchical path to the reference section using dot notation
                  (e.g., 'my-doc.introduction').
            position: Where to insert - 'before' (above the section heading),
                      'after' or 'append' (below the section and all its
                      child sections).
            content: Content to insert. A blank line separates it from the
                     text before and after it.
            expected_hash: Optional hash of the reference section for
                          optimistic locking, as returned by get_section or
                          get_metadata. If provided, the insert will fail if
                          the section changed.

        Returns:
            Success status with 'success', 'inserted_at' (file and line of
            the first inserted line), 'previous_hash' and 'new_hash'. These
            two hashes cover the whole file ('hash_scope' is 'file'); they
            cannot be used as expected_hash.
        """
        refresh_before_write(path)
        result = service_insert_content(
            index=index,
            file_handler=file_handler,
            path=path,
            position=position,
            content=content,
            expected_hash=expected_hash,
        )
        # Rebuild index to reflect file changes if insert was successful
        if result.get("success", False):
            rebuild_index()
        return result

    @index_tool
    def get_metadata(path: str | None = None) -> dict:
        """Get metadata about the project or a specific section.

        Use this tool to retrieve statistics and metadata. Without a path,
        returns project-level metadata. With a path, returns section-level
        metadata including word count and file information.

        Args:
            path: Optional hierarchical path to a section. If None, returns
                  project-level metadata.

        Returns:
            For project: 'path' (null), 'total_files', 'total_sections',
            'total_words', 'last_modified', 'formats'.
            For section: 'path', 'title', 'file', 'word_count',
            'last_modified', 'subsection_count', 'hash' (pass it as
            expected_hash to update_section or insert_content).
        """
        if path is None:
            return get_project_metadata(index)
        else:
            return get_section_metadata(index, path, file_handler)

    @index_tool
    def get_dependencies() -> dict:
        """Get include dependencies between documentation files.

        Use this tool to understand which files include other files.
        Returns an include tree showing the relationships.

        Returns:
            'include_tree': Mapping of source file to list of included files.
            'cross_references': Reserved for future use (currently empty).
        """
        return index.get_dependencies()

    @index_tool
    def validate_structure() -> dict:
        """Validate the document structure.

        Use this tool to check the documentation for structural issues
        like unresolved includes, circular includes, orphaned files,
        or malformed content (unclosed code blocks, tables).

        Returns:
            'valid': True if no errors, False otherwise.
            'errors': List of error objects (unresolved_include, circular_include).
            'warnings': List of warning objects (orphaned_file, unclosed_block, unclosed_table).
            'validation_time_ms': Time taken for validation in milliseconds.
        """
        return service_validate_structure(index, docs_root)

    return mcp
