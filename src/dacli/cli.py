"""dacli - Docs-As-Code CLI.

Command-line interface for documentation navigation and manipulation.
Enables LLMs without MCP support to access documentation via bash/shell.

Usage:
    dacli [OPTIONS] <COMMAND> [ARGS]

Commands (with aliases):
    structure (str)    Get hierarchical document structure
    metadata (meta)    Get project or section metadata
    search (s)         Search documentation content
    sections-at-level (lv)  Get all sections at a specific level
    section (sec)      Read content of a specific section
    elements (el)      Get elements (code, tables, images)
    validate (val)     Validate document structure
    update             Update section content
    insert             Insert content relative to a section
"""

import codecs
import json
import logging
import os
import sys
from pathlib import Path

import click

from dacli import __version__
from dacli.asciidoc_parser import AsciidocStructureParser
from dacli.file_handler import FileReadError, FileSystemHandler
from dacli.index_builder import build_index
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


def _process_escape_sequences(content: str) -> str:
    """Process common escape sequences without corrupting non-ASCII characters.

    Handles \\n, \\t, \\r, and \\\\ escape sequences. Unlike decode('unicode_escape'),
    this preserves non-ASCII characters like umlauts (äöü) correctly.

    Args:
        content: Input string potentially containing escape sequences

    Returns:
        String with escape sequences processed

    Issue #193: Fixed encoding problem with umlauts
    """
    # Process escape sequences in order (most specific first)
    # Must process \\\\ first to avoid double-processing
    return (
        content.replace("\\\\", "\x00")  # Temp marker for literal backslash
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\r", "\r")
        .replace("\x00", "\\")  # Restore literal backslash
    )


def _write_exit_code(error: str) -> int:
    """Map the error message of a failed update or insert to an exit code.

    Only a missing section is "path not found". A missing file is a write
    error, although its message contains "not found" too.
    """
    if error.startswith("Section '") and error.endswith("' not found"):
        return EXIT_PATH_NOT_FOUND
    if error.startswith("Hash conflict"):
        return EXIT_ERROR
    return EXIT_WRITE_ERROR


# Issue #301: One description of how --content is read, shown by insert and update
CONTENT_HELP = (
    "{subject}. The sequences \\n, \\t and \\r become newline, tab and carriage "
    "return; write \\\\ for a literal backslash or pass --raw. "
    "Use '--content -' to read the content verbatim from stdin "
    "(best for multi-line content and code)."
)
RAW_HELP = "Take --content literally: do not convert \\n, \\t and \\r"


def _resolve_content(content: str, raw: bool) -> str:
    """Turn the --content argument into the text to write.

    Args:
        content: Value of --content. "-" means: read stdin verbatim.
        raw: If True, do not process escape sequences (Issue #301).

    Returns:
        The content to write.
    """
    if content == "-":
        return sys.stdin.read()
    if raw:
        return content
    return _process_escape_sequences(content)


# Exit codes as specified in 06_cli_specification.adoc
EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_INVALID_ARGS = 2
EXIT_PATH_NOT_FOUND = 3
EXIT_VALIDATION_ERROR = 4
EXIT_WRITE_ERROR = 5

# Command aliases for shorter typing
COMMAND_ALIASES = {
    "s": "search",
    "sec": "section",
    "str": "structure",
    "meta": "metadata",
    "el": "elements",
    "val": "validate",
    "lv": "sections-at-level",
}

# Command groups for organized help output (story-based ordering)
COMMAND_GROUPS = {
    "Discover": ["structure", "metadata"],
    "Find": ["search", "sections-at-level"],
    "Read": ["section", "elements"],
    "Validate": ["validate"],
    "Edit": ["update", "insert"],
}

# Reverse lookup: command -> alias
COMMAND_TO_ALIAS = {v: k for k, v in COMMAND_ALIASES.items()}


# Global options that users commonly misplace after the command (Issue #176)
GLOBAL_OPTIONS = {
    "--format",
    "--pretty",
    "--verbose",
    "--docs-root",
    "--no-gitignore",
    "--include-hidden",
}


class GlobalOptionHintCommand(click.Command):
    """A Click command that hints when users misplace global options."""

    def parse_args(self, ctx, args):
        try:
            return super().parse_args(ctx, args)
        except click.UsageError as e:
            error_msg = str(e)
            if "No such option:" in error_msg:
                for opt in GLOBAL_OPTIONS:
                    if opt in error_msg:
                        raise click.UsageError(
                            f"No such option: {opt}\n\n"
                            f"Hint: --format, --pretty, and --verbose are global options.\n"
                            f"Place them before the command: "
                            f"dacli {opt} ... {ctx.info_name} ..."
                        ) from e
            raise


class AliasedGroup(click.Group):
    """A Click group that supports command aliases, typo suggestions, and grouped help."""

    # Issue #176: Use GlobalOptionHintCommand for all subcommands by default
    command_class = GlobalOptionHintCommand

    def get_command(self, ctx, cmd_name):
        """Resolve command name, checking aliases first."""
        # Check if it's an alias
        if cmd_name in COMMAND_ALIASES:
            cmd_name = COMMAND_ALIASES[cmd_name]
        return super().get_command(ctx, cmd_name)

    def resolve_command(self, ctx, args):
        """Resolve command with typo suggestions for unknown commands."""
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as e:
            # Check if this is an unknown command error
            if args and "No such command" in str(e):
                cmd_name = args[0]
                suggestion = self._get_suggestion(cmd_name)
                if suggestion:
                    raise click.UsageError(
                        f"No such command '{cmd_name}'.\n\nDid you mean: {suggestion}"
                    ) from e
            raise

    def _get_suggestion(self, cmd_name: str) -> str | None:
        """Find similar command names using fuzzy matching."""
        import difflib

        # Get all valid command names and aliases
        all_names = list(self.commands.keys()) + list(COMMAND_ALIASES.keys())

        # Find close matches
        matches = difflib.get_close_matches(cmd_name, all_names, n=1, cutoff=0.6)
        return matches[0] if matches else None

    def format_commands(self, ctx, formatter):
        """Write commands in story-based groups."""
        commands = []
        for subcommand in self.list_commands(ctx):
            cmd = self.get_command(ctx, subcommand)
            if cmd is None or cmd.hidden:
                continue
            commands.append((subcommand, cmd))

        if not commands:
            return

        # Build command lookup
        cmd_lookup = {name: cmd for name, cmd in commands}

        # Format commands by group
        for group_name, group_cmds in COMMAND_GROUPS.items():
            rows = []
            for cmd_name in group_cmds:
                if cmd_name in cmd_lookup:
                    cmd = cmd_lookup[cmd_name]
                    help_text = cmd.get_short_help_str(limit=formatter.width)
                    # Add alias info
                    alias = COMMAND_TO_ALIAS.get(cmd_name, "")
                    if alias:
                        display_name = f"{cmd_name} ({alias})"
                    else:
                        display_name = cmd_name
                    rows.append((display_name, help_text))

            if rows:
                with formatter.section(group_name):
                    formatter.write_dl(rows)


class CliContext:
    """Shared context for CLI commands."""

    def __init__(
        self,
        docs_root: Path,
        output_format: str,
        pretty: bool,
        verbose: bool = False,
        respect_gitignore: bool = True,
        include_hidden: bool = False,
    ):
        self.docs_root = docs_root
        self.output_format = output_format
        self.pretty = pretty
        self.verbose = verbose
        self.respect_gitignore = respect_gitignore
        self.include_hidden = include_hidden

        # Configure logging level based on verbose flag
        # Default is quiet (ERROR only), verbose enables WARNING
        if not verbose:
            logging.getLogger().setLevel(logging.ERROR)

        self.index = StructureIndex()
        self.file_handler = FileSystemHandler()
        self.asciidoc_parser = AsciidocStructureParser(base_path=docs_root)
        self.markdown_parser = MarkdownStructureParser(base_path=docs_root)

        # Build index
        build_index(
            docs_root,
            self.index,
            self.asciidoc_parser,
            self.markdown_parser,
            respect_gitignore=respect_gitignore,
            include_hidden=include_hidden,
        )


def _use_utf8_output() -> None:
    """Write UTF-8 to stdout and stderr, whatever the platform default is.

    Issue #303: Output with real non-ASCII characters needs a stream that can
    carry them. A user who chose an encoding with PYTHONIOENCODING keeps it.
    """
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            # backslashreplace: a lone surrogate (from a file name or an
            # argument that is not valid UTF-8) is written as an escape
            # instead of raising UnicodeEncodeError.
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass  # Replaced or detached stream: leave it as it is


def _stdout_is_utf8() -> bool:
    """Check whether stdout can carry every Unicode character."""
    try:
        return codecs.lookup(sys.stdout.encoding).name == "utf-8"
    except (AttributeError, LookupError, TypeError):
        return False


def _is_valid_unicode(text: str) -> bool:
    """Check that text holds no lone surrogates, which no stream can encode."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def format_output(ctx: CliContext, data: dict) -> str:
    """Format output data according to the specified format.

    Issue #303: Non-ASCII characters are written as they are when stdout is
    UTF-8. Only on other encodings do JSON and YAML fall back to escapes.
    """
    if ctx.output_format == "text":
        return _format_as_text(data)

    def render(keep_unicode: bool) -> str:
        indent = 2 if ctx.pretty else None
        if ctx.output_format == "json":
            return json.dumps(data, indent=indent, default=str, ensure_ascii=not keep_unicode)
        try:
            import yaml

            return yaml.dump(data, default_flow_style=False, allow_unicode=keep_unicode)
        except ImportError:
            return json.dumps(data, indent=2, default=str, ensure_ascii=not keep_unicode)

    if not _stdout_is_utf8():
        return render(keep_unicode=False)
    output = render(keep_unicode=True)
    # Lone surrogates cannot be encoded; the escaped form can always be written.
    return output if _is_valid_unicode(output) else render(keep_unicode=False)


def _format_as_text(data: dict, indent: int = 0) -> str:
    """Format data as human-readable text."""
    lines = []
    prefix = "  " * indent
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(f"{prefix}{key}:")
            lines.append(_format_as_text(value, indent + 1))
        elif isinstance(value, list):
            lines.append(f"{prefix}{key}:")
            for item in value:
                if isinstance(item, dict):
                    lines.append(_format_as_text(item, indent + 1))
                else:
                    lines.append(f"{prefix}  - {item}")
        else:
            lines.append(f"{prefix}{key}: {value}")
    return "\n".join(lines)


pass_context = click.make_pass_decorator(CliContext)


@click.group(
    cls=AliasedGroup,
    epilog="""
\b
Examples:
  dacli --format json structure      # Get document structure as JSON
  dacli search "authentication"      # Find sections about authentication
  dacli section api.endpoints        # Read a specific section
""",
)
@click.option(
    "--docs-root",
    type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path),
    default=Path.cwd(),
    help="Documentation root directory (default: current directory)",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["json", "yaml", "text"]),
    default="text",
    help="Output format (default: text)",
)
@click.option(
    "--pretty",
    is_flag=True,
    default=False,
    help="Pretty-print output for human readability",
)
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    default=False,
    help="Show warning messages (default: only errors are shown)",
)
@click.option(
    "--no-gitignore",
    is_flag=True,
    default=False,
    help="Include files that would normally be excluded by .gitignore patterns",
)
@click.option(
    "--include-hidden",
    is_flag=True,
    default=False,
    help="Include files in hidden directories (starting with '.')",
)
@click.version_option(version=__version__, prog_name="dacli")
@click.pass_context
def cli(
    ctx,
    docs_root: Path,
    output_format: str,
    pretty: bool,
    verbose: bool,
    no_gitignore: bool,
    include_hidden: bool,
):
    """dacli - Docs-As-Code CLI.

    Access documentation structure, content, and metadata from the command line.
    Designed for LLM integration via bash/shell commands.
    """
    _use_utf8_output()
    ctx.obj = CliContext(
        docs_root,
        output_format,
        pretty,
        verbose,
        respect_gitignore=not no_gitignore,
        include_hidden=include_hidden,
    )


@cli.command(
    epilog="""
Examples:
  dacli structure                    # Full structure
  dacli structure --max-depth 1      # Only top-level sections
  dacli --format json str            # JSON output using alias
"""
)
@click.option("--max-depth", type=int, default=None, help="Maximum depth to return")
@pass_context
def structure(ctx: CliContext, max_depth: int | None):
    """Get the hierarchical document structure."""
    # Validate max_depth is non-negative (Issue #248)
    if max_depth is not None and max_depth < 0:
        raise click.BadParameter(
            f"max-depth must be non-negative, got {max_depth}. "
            "Use 0 for root level only, or omit for full depth.",
            param_hint="'--max-depth'",
        )
    result = ctx.index.get_structure(max_depth)
    click.echo(format_output(ctx, result))


@cli.command(
    epilog="""
Examples:
  dacli section introduction           # Read 'introduction' section
  dacli section api.endpoints          # Read nested section
  dacli --format json sec api          # JSON output using alias
"""
)
@click.argument("path")
@pass_context
def section(ctx: CliContext, path: str):
    """Read the content of a specific section."""
    normalized_path = path.lstrip("/")

    # Check for path format issues (Issue #198)
    corrected_path, had_extra_colons = ctx.index.normalize_path(normalized_path)

    section_obj = ctx.index.get_section(normalized_path)
    if section_obj is None:
        suggestions = ctx.index.get_suggestions(normalized_path)

        error_details = {
            "requested_path": normalized_path,
            "suggestions": suggestions,
        }

        # Add hint if user used multiple colons (Issue #198)
        if had_extra_colons:
            error_details["corrected_path"] = corrected_path
            error_details["hint"] = (
                "Use colon (:) only once to separate document from section. "
                "Use dots (.) for nested sections. "
                f"Example: {corrected_path}"
            )

        result = {
            "error": {
                "code": "PATH_NOT_FOUND",
                "message": f"Section '{normalized_path}' not found",
                "details": error_details,
            }
        }
        click.echo(format_output(ctx, result))
        sys.exit(EXIT_PATH_NOT_FOUND)

    try:
        result = service_read_section(section_obj, ctx.file_handler)
        click.echo(format_output(ctx, result))
    except FileReadError as e:
        click.echo(format_output(ctx, {"error": f"Failed to read section: {e}"}))
        sys.exit(EXIT_ERROR)


@cli.command(
    "sections-at-level",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
    epilog="""
Examples:
  dacli sections-at-level 1        # All top-level chapters
  dacli sections-at-level 2        # All second-level sections
  dacli --format json lv 1         # JSON output using alias
""",
)
@click.argument("level", type=int)
@pass_context
def sections_at_level(ctx: CliContext, level: int):
    """Get all sections at a specific nesting level.

    LEVEL must be a non-negative integer (0, 1, 2, ...).
    """
    # Validate level is non-negative (Issue #199)
    if level < 0:
        raise click.BadParameter(
            f"Level must be non-negative, got {level}. "
            "Document hierarchies start at level 0 (document root).",
            param_hint="level",
        )

    sections = ctx.index.get_sections_at_level(level)
    result = {
        "level": level,
        "sections": [{"path": s.path, "title": s.title} for s in sections],
        "count": len(sections),
    }
    click.echo(format_output(ctx, result))


@cli.command(
    epilog="""
Examples:
  dacli search "authentication"              # Search all docs
  dacli search "API" --scope api             # Search within 'api' section
  dacli search "error" --limit 5             # Limit results
  dacli search "R-021" --word                # Whole word: not ADR-021
  dacli --format json s "database"           # JSON output using alias
"""
)
@click.argument("query")
@click.option("--scope", default=None, help="Path prefix to limit search scope")
@click.option(
    "--max-results", "--limit", type=int, default=20, help="Maximum results to return (default: 20)"
)
@click.option(
    "--word",
    "whole_word",
    is_flag=True,
    default=False,
    help="Match whole words only: 'R-021' finds R-021 but not ADR-021",
)
@pass_context
def search(ctx: CliContext, query: str, scope: str | None, max_results: int, whole_word: bool):
    """Search for content in the documentation.

    Matches substrings of titles and content, ignoring case. Use --word to
    look up an identifier such as R-021 or ADR-7 exactly.
    """
    # Validate max_results is non-negative (Issue #249)
    if max_results < 0:
        raise click.BadParameter(
            f"limit must be non-negative, got {max_results}. "
            "Use 0 for no results, or a positive number to limit results.",
            param_hint="'--limit'",
        )
    # Validate query is not empty
    if not query or not query.strip():
        click.echo("Error: Search query cannot be empty", err=True)
        sys.exit(EXIT_INVALID_ARGS)

    # Issue #226: Warn if scope doesn't exist
    if scope is not None:
        # Check if scope exists as a section or document prefix
        section = ctx.index.get_section(scope)
        if section is None:
            # Also check if it's a valid prefix for any section
            all_sections = ctx.index.get_sections_at_level(0)  # Get all root sections
            scope_exists = any(s.path.startswith(scope) for s in all_sections)
            if not scope_exists:
                click.echo(f"Warning: Scope '{scope}' not found in documentation structure.")

    results = ctx.index.search(
        query=query,
        scope=scope,
        case_sensitive=False,
        max_results=max_results,
        whole_word=whole_word,
    )
    result = {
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
    click.echo(format_output(ctx, result))


@cli.command(
    epilog="""
Examples:
  dacli elements                             # All elements (metadata only)
  dacli elements --type code                 # Only code blocks
  dacli elements --include-content           # Include element content
  dacli elements --include-content --content-limit 10  # First 10 lines only
  dacli elements api --recursive             # Elements in 'api' and subsections
  dacli --format json el --type image        # JSON output using alias
"""
)
@click.argument("section_path", required=False, default=None)
@click.option(
    "--type",
    "element_type",
    default=None,
    help="Element type: admonition, blockquote, code, image, list, plantuml, table",
)
@click.option(
    "--recursive", is_flag=True, default=False, help="Include elements from child sections"
)
@click.option(
    "--include-content", is_flag=True, default=False, help="Include element content (Issue #159)"
)
@click.option(
    "--content-limit",
    type=int,
    default=None,
    help="Limit content to first N lines (requires --include-content)",
)
@pass_context
def elements(
    ctx: CliContext,
    section_path: str | None,
    element_type: str | None,
    recursive: bool,
    include_content: bool,
    content_limit: int | None,
):
    """Get elements (code blocks, tables, images) from documentation."""
    # Issue #225: Validate element type and warn if invalid
    valid_types = {"code", "table", "image", "plantuml", "admonition", "list", "blockquote"}
    if element_type is not None and element_type not in valid_types:
        valid_list = ", ".join(sorted(valid_types))
        click.echo(f"Warning: Unknown element type '{element_type}'. Valid types are: {valid_list}")

    elems = ctx.index.get_elements(
        element_type=element_type,
        section_path=section_path,
        recursive=recursive,
    )

    # Build element dicts with optional content (Issue #159)
    element_dicts = []
    for e in elems:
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

    result = {
        "elements": element_dicts,
        "count": len(element_dicts),
    }
    click.echo(format_output(ctx, result))


@cli.command(
    epilog="""
Examples:
  dacli metadata                     # Project-level metadata
  dacli metadata introduction        # Section metadata
  dacli --format json meta           # JSON output using alias
"""
)
@click.argument("path", required=False, default=None)
@pass_context
def metadata(ctx: CliContext, path: str | None):
    """Get metadata about the project or a specific section."""
    if path is None:
        result = get_project_metadata(ctx.index)
    else:
        result = get_section_metadata(ctx.index, path)
        if "error" in result:
            click.echo(format_output(ctx, result))
            sys.exit(EXIT_PATH_NOT_FOUND)
    click.echo(format_output(ctx, result))


@cli.command(
    epilog="""
Examples:
  dacli validate                     # Check for issues
  dacli --format json val            # JSON output using alias
"""
)
@pass_context
def validate(ctx: CliContext):
    """Validate the document structure."""
    result = service_validate_structure(ctx.index, ctx.docs_root)
    click.echo(format_output(ctx, result))

    if not result["valid"]:
        sys.exit(EXIT_VALIDATION_ERROR)


@cli.command()
@click.argument("path")
@click.option("--content", required=True, help=CONTENT_HELP.format(subject="New section content"))
@click.option("--raw", is_flag=True, default=False, help=RAW_HELP)
@click.option("--no-preserve-title", is_flag=True, help="Don't preserve original title")
@click.option(
    "--expected-hash",
    default=None,
    help="Section hash from 'section' or 'metadata'; the update fails if the section changed",
)
@pass_context
def update(
    ctx: CliContext,
    path: str,
    content: str,
    raw: bool,
    no_preserve_title: bool,
    expected_hash: str | None,
):
    """Update the content of a section.

    For a safe read-modify-write cycle, read the section first and pass its
    'hash' as --expected-hash. The result's 'new_hash' is the section hash
    after the update.
    """
    processed_content = _resolve_content(content, raw)

    result = service_update_section(
        index=ctx.index,
        file_handler=ctx.file_handler,
        path=path,
        content=processed_content,
        preserve_title=not no_preserve_title,
        expected_hash=expected_hash,
    )

    # Issue #250: Warn when content is empty/whitespace-only.
    # Issue #299: Only when the section was written, not after a failed check.
    if result.get("success", False) and not processed_content.strip():
        click.echo("Warning: Section content will be cleared.", err=True)

    click.echo(format_output(ctx, result))

    if not result.get("success", False):
        sys.exit(_write_exit_code(result.get("error", "")))


@cli.command()
@click.argument("path")
@click.option(
    "--position",
    required=True,
    type=click.Choice(["before", "after", "append"]),
    help="Where to insert: before, after, or append",
)
@click.option("--content", required=True, help=CONTENT_HELP.format(subject="Content to insert"))
@click.option("--raw", is_flag=True, default=False, help=RAW_HELP)
@click.option(
    "--expected-hash",
    default=None,
    help="Section hash from 'section' or 'metadata'; the insert fails if the section changed",
)
@pass_context
def insert(
    ctx: CliContext,
    path: str,
    position: str,
    content: str,
    raw: bool,
    expected_hash: str | None,
):
    """Insert content relative to a section.

    A blank line separates the inserted content from the text around it.
    The hashes in the result cover the whole file (hash_scope: file); they
    cannot be used as --expected-hash.
    """
    insert_content = _resolve_content(content, raw)

    result = service_insert_content(
        index=ctx.index,
        file_handler=ctx.file_handler,
        path=path,
        position=position,
        content=insert_content,
        expected_hash=expected_hash,
    )
    click.echo(format_output(ctx, result))

    if not result.get("success", False):
        sys.exit(_write_exit_code(result.get("error", "")))


if __name__ == "__main__":
    cli()
