"""MCP tool wrappers for existing PKM Bridge tools.

Each MCP tool wraps an existing BaseTool.execute() implementation.
The existing tools return strings, which maps directly to MCP text results.
"""

import functools
import inspect
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import anyio.to_thread
from mcp.server.fastmcp import FastMCP

from pkm_bridge.context_retriever import DEFAULT_MIN_SIMILARITY

logger = logging.getLogger("mcp_server.tools")

# Lazy-initialized shared state
_config = None
_tool_registry = None
_context_retriever = None
_file_editor = None
_init_lock = threading.RLock()  # tools run on worker threads; build shared state once


def _get_config():
    """Lazy-load Config (avoids import at module level before env is loaded)."""
    global _config
    if _config is None:
        from config.settings import Config

        _config = Config()
        logger.info(f"Config loaded: org_dir={_config.org_dir}, logseq_dir={_config.logseq_dir}")
    return _config


def _get_tool_registry():
    """Lazy-initialize the tool registry with all existing tools."""
    with _init_lock:
        if _tool_registry is None:
            _build_tool_registry()
    return _tool_registry


def _build_tool_registry() -> None:
    global _tool_registry

    from pkm_bridge.tools.files import ListFilesTool
    from pkm_bridge.tools.find_context import FindContextTool
    from pkm_bridge.tools.note_proposals import (
        ListNoteProposalsTool,
        ProposeNoteOrganizationTool,
        ResolveNoteProposalTool,
    )
    from pkm_bridge.tools.note_writing import EditNoteTool, JournalAppendTool
    from pkm_bridge.tools.registry import ToolRegistry
    from pkm_bridge.tools.schedule_task import ScheduleTaskTool
    from pkm_bridge.tools.search_notes import SearchNotesTool
    from pkm_bridge.tools.shell import ExecuteShellTool, WriteAndExecuteScriptTool
    from pkm_bridge.tools.skills import ListSkillsTool, NoteToSelfTool, SaveSkillTool, UseSkillTool

    config = _get_config()
    tool_logger = logging.getLogger("pkm_bridge.tools")

    registry = ToolRegistry()

    # Core file/search tools
    registry.register(
        ExecuteShellTool(tool_logger, config.dangerous_patterns, config.org_dir, config.logseq_dir)
    )
    registry.register(
        WriteAndExecuteScriptTool(
            tool_logger, config.dangerous_patterns, config.org_dir, config.logseq_dir
        )
    )
    registry.register(ListFilesTool(tool_logger, config.org_dir, config.logseq_dir))
    registry.register(JournalAppendTool(tool_logger, config.org_dir, config.logseq_dir))
    registry.register(EditNoteTool(tool_logger, config.org_dir, config.logseq_dir))
    registry.register(SearchNotesTool(tool_logger, config.org_dir, config.logseq_dir))
    registry.register(FindContextTool(tool_logger, config.org_dir, config.logseq_dir))

    # Skills tools
    registry.register(SaveSkillTool(tool_logger, config.org_dir, config.dangerous_patterns))
    registry.register(ListSkillsTool(tool_logger, config.org_dir))
    registry.register(UseSkillTool(tool_logger, config.org_dir, config.dangerous_patterns))
    registry.register(NoteToSelfTool(tool_logger))
    registry.register(ScheduleTaskTool(tool_logger))

    # Note-organization proposal tools (curation review workflow)
    registry.register(ProposeNoteOrganizationTool(tool_logger, config.org_dir, config.logseq_dir))
    registry.register(ListNoteProposalsTool(tool_logger))
    registry.register(ResolveNoteProposalTool(tool_logger, config.org_dir, config.logseq_dir))

    # Optional: TickTick (reads credentials from env vars internally)
    try:
        from pkm_bridge.ticktick_oauth import TickTickOAuth
        from pkm_bridge.tools.ticktick import TickTickTool

        ticktick_oauth = TickTickOAuth()
        if ticktick_oauth.client_id:
            registry.register(TickTickTool(tool_logger, ticktick_oauth))
            logger.info("TickTick tool registered")
    except Exception as e:
        logger.info(f"TickTick not available: {e}")

    # Optional: Google Calendar and Gmail, for each configured account
    try:
        from pkm_bridge.google_accounts import CALENDAR, GMAIL, google_connections
        from pkm_bridge.tools.google_calendar import GoogleCalendarTool
        from pkm_bridge.tools.google_gmail import GoogleGmailTool
        from pkm_bridge.tools.google_groups import GoogleGroupsTool

        if calendar := google_connections(CALENDAR):
            registry.register(GoogleCalendarTool(tool_logger, calendar))
            logger.info("Google Calendar tool registered")
        if gmail := google_connections(GMAIL):
            registry.register(GoogleGmailTool(tool_logger, gmail))
            registry.register(GoogleGroupsTool(tool_logger, gmail))
            logger.info("Google Gmail and Groups tools registered")
    except Exception as e:
        logger.info(f"Google tools not available: {e}")

    # Optional: Semantic search (needs pgvector + Voyage)
    try:
        retriever = _get_context_retriever()
        if retriever:
            from pkm_bridge.tools.semantic_search import SemanticSearchTool

            registry.register(
                SemanticSearchTool(tool_logger, retriever, config.org_dir, config.logseq_dir)
            )
            logger.info("Semantic search tool registered")
    except Exception as e:
        logger.info(f"Semantic search not available: {e}")

    _tool_registry = registry
    logger.info(f"Tool registry: {len(registry)} tools: {', '.join(registry.list_tools())}")


def _get_context_retriever():
    """Lazy-initialize the context retriever for semantic search."""
    with _init_lock:
        return _context_retriever or _build_context_retriever()


def _build_context_retriever():
    global _context_retriever
    voyage_key = os.getenv("VOYAGE_API_KEY")
    if not voyage_key:
        return None

    try:
        from pkm_bridge.context_retriever import ContextRetriever
        from pkm_bridge.database import init_db
        from pkm_bridge.embeddings.voyage_client import VoyageClient

        init_db()
        voyage_client = VoyageClient(api_key=voyage_key)
        _context_retriever = ContextRetriever(voyage_client)
        return _context_retriever
    except Exception as e:
        logger.warning(f"Failed to init context retriever: {e}")
        return None


def _get_file_editor():
    """Lazy-initialize the FileEditor."""
    global _file_editor
    with _init_lock:
        if _file_editor is None:
            from pkm_bridge.file_editor import FileEditor

            config = _get_config()
            _file_editor = FileEditor(
                logging.getLogger("pkm_bridge.file_editor"),
                str(config.org_dir),
                str(config.logseq_dir) if config.logseq_dir else None,
            )
    return _file_editor


def _log_tool_execution(tool_name: str, params: dict, result: str, duration_ms: int):
    """Log tool execution to the ToolExecutionLog table."""
    try:
        from pkm_bridge.database import get_db
        from pkm_bridge.db_repository import ToolExecutionLogRepository

        db = get_db()
        try:
            ToolExecutionLogRepository.create_log(
                db=db,
                session_id="mcp",
                query_id=f"mcp-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}",
                user_message="(via MCP)",
                tool_name=tool_name,
                tool_params=params,
                result_summary=result[:500] if result else "",
                exit_code=0,
                execution_time_ms=duration_ms,
            )
        finally:
            db.close()
    except Exception as e:
        logger.debug(f"Failed to log tool execution: {e}")


def _execute_tool(name: str, params: dict, context: dict | None = None) -> str:
    """Execute a tool from the registry with logging.

    Claude.ai doesn't send the user's timezone, so tools get the configured one.
    """
    registry = _get_tool_registry()
    config = _get_config()
    tz_name = config.timezone.key if config.timezone else "UTC"
    context = {"user_timezone": tz_name, **(context or {})}
    start = time.time()
    result = registry.execute_tool(name, params, context=context)
    duration_ms = int((time.time() - start) * 1000)
    _log_tool_execution(name, params, result, duration_ms)
    return result


RECENT_JOURNAL_DAYS = 3
RECENT_JOURNAL_CHAR_CAP = 5000


def _recent_journals(org_dir: Path, today: date) -> list[str]:
    """Today's and the previous days' ORG journals, newest first, each capped."""
    from pkm_bridge.journal import journal_rel_path

    sections = []
    for days_back in range(RECENT_JOURNAL_DAYS):
        rel = journal_rel_path((today - timedelta(days=days_back)).isoformat())
        path = org_dir / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8").strip()
        if len(text) > RECENT_JOURNAL_CHAR_CAP:
            text = (
                text[:RECENT_JOURNAL_CHAR_CAP]
                + f"\n[... truncated; read_file('org:{rel}') for the rest]"
            )
        sections.append(f"## org:{rel}\n{text}")
    return sections


def build_prompt_context() -> str:
    """User context, learned patterns, recent journals and the local date/time."""
    config = _get_config()
    now = datetime.now(config.timezone) if config.timezone else datetime.now()

    user_context, rules = None, None
    try:
        from pkm_bridge.database import get_db
        from pkm_bridge.db_repository import LearnedRuleRepository, UserSettingsRepository

        db = get_db()
        try:
            user_context = UserSettingsRepository.get_user_context(db, user_id="default")
            rules = LearnedRuleRepository.get_active(db)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Failed to load user context and learned rules: {e}")

    parts: list[str] = []
    user_context = config.get_user_context(user_context)
    if user_context:
        parts.append(f"# USER CONTEXT\n\n{user_context.strip()}")
    rules_text = config.get_learned_patterns_block(rules).strip()
    if rules_text:
        parts.append(rules_text)
    journals = _recent_journals(config.org_dir, now.date())
    if journals:
        parts.append("# RECENT JOURNALS\n\n" + "\n\n".join(journals))
    parts.append(
        f"The current local date/time is {now.strftime('%A, %B %-d, %Y, %H:%M %Z')} "
        f"({now.isoformat(timespec='minutes')}). Use it for today and relative dates."
    )
    return "\n\n".join(parts)


class _ThreadedTools:
    """Stands in for FastMCP when registering tools, running each in a worker thread.

    FastMCP calls a plain `def` tool directly on the event loop, so one slow
    tool (a 60 s shell command) stalls every other request — parallel tool
    calls, /health, OAuth. Tools registered through this are wrapped as
    async functions that run the blocking body on anyio's thread pool.
    """

    def __init__(self, server: FastMCP):
        self._server = server

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable], Callable]:
        register = self._server.tool(*args, **kwargs)

        def decorator(fn: Callable) -> Callable:
            if inspect.iscoroutinefunction(fn):
                return register(fn)

            # wraps() keeps the name, docstring and signature FastMCP builds the schema from
            @functools.wraps(fn)
            async def run_in_thread(*a: Any, **kw: Any) -> Any:
                return await anyio.to_thread.run_sync(functools.partial(fn, *a, **kw))

            register(run_in_thread)
            return fn

        return decorator


def register_all_tools(server: FastMCP):
    """Register all MCP tools on the FastMCP server."""
    mcp = _ThreadedTools(server)

    # --- Core search tools ---

    @mcp.tool()
    def search_notes(
        pattern: str,
        context: int = 3,
        limit: int = 15000,
        files_only: bool = False,
    ) -> str:
        """Search all notes for a regex pattern: org journals newest first, then other
        org notes, then Logseq. Results are grouped per file under an org:/logseq: path
        that read_file accepts.

        Args:
            pattern: Regex pattern to search for (case-insensitive)
            context: Lines of context around each match
            limit: Approximate character limit for results (default 15000; raise it
                if you need more matches and the result was truncated)
            files_only: List matching files with match counts instead of lines
                (use for broad terms, then read the relevant files)
        """
        return _execute_tool(
            "search_notes",
            {
                "pattern": pattern,
                "context": context,
                "limit": limit,
                "files_only": files_only,
            },
        )

    @mcp.tool()
    def find_context(
        pattern: str,
        paths: list[str] | None = None,
        newer: str | None = None,
        max_results: int = 50,
    ) -> str:
        """Find notes matching a regex with full hierarchical context (headings, parent bullets).

        Returns YAML with filename, date, matched text, and surrounding context structure.
        Results sorted by date (newest first). Only first match per file.

        Args:
            pattern: Regex pattern to search for (case-insensitive)
            paths: Optional files/directories to search, e.g. 'org:journals' or
                'logseq:Personal/pages' (must be inside the note directories)
            newer: Optional YYYY-MM-DD date filter (only notes >= this date)
            max_results: Maximum number of results
        """
        params: dict[str, Any] = {"pattern": pattern, "max_results": max_results}
        if paths:
            params["paths"] = paths
        if newer:
            params["newer"] = newer
        return _execute_tool("find_context", params)

    @mcp.tool()
    def semantic_search(
        query: str,
        limit: int = 10,
        min_similarity: float = DEFAULT_MIN_SIMILARITY,
        newer: str | None = None,
    ) -> str:
        """Search notes with hybrid retrieval: semantic similarity plus exact keyword matching.

        Use this for knowledge-base questions. Exact tokens (names, codes, filenames) are
        matched even when semantically dissimilar. Returns YAML sorted by hybrid relevance:
        org:/logseq: filename, similarity, heading path, line number, and an excerpt of up
        to ~600 chars (at most 2 per note); read_file gets the full note.

        Args:
            query: Natural language search query
            limit: Maximum results
            min_similarity: Minimum cosine similarity threshold 0-1 (higher = more strict)
            newer: Optional YYYY-MM-DD date filter
        """
        params: dict[str, Any] = {
            "query": query,
            "limit": limit,
            "min_similarity": min_similarity,
        }
        if newer:
            params["newer"] = newer
        return _execute_tool("semantic_search", params)

    # --- File tools ---

    @mcp.tool()
    def list_files(
        pattern: str = "*",
        show_stats: bool = False,
        directory: str = "both",
    ) -> str:
        """List files in PKM directories, newest first (at most 100 per directory).

        Args:
            pattern: Glob pattern relative to each directory; '**' matches any depth
                (e.g. '*', 'journals/2026-09-*', '**/*sciatica*'). An 'org:' or
                'logseq:' prefix selects the directory.
            show_stats: Show file sizes and modification times
            directory: Which directory: 'both' (default), 'org-mode', or 'logseq'
        """
        return _execute_tool(
            "list_files",
            {
                "pattern": pattern,
                "show_stats": show_stats,
                "directory": directory,
            },
        )

    @mcp.tool()
    def read_file(path: str, offset: int = 0) -> str:
        """Read a PKM file's content.

        The response starts with a [mtime=<float> hash=<hex>] header. Pass the hash as
        base_hash to write_file so concurrent changes are merged instead of overwritten.

        Long files come back in pages that end with a note giving the offset to read
        next. A partial read (a truncated page, or any offset) has no hash or mtime:
        writing its text back would drop the rest of the file. Make targeted edits to
        long files instead of rewriting them.

        Args:
            path: File path in format 'org:relative/path.org' or 'logseq:relative/path.md'
            offset: Character offset to start reading from, for paging through long files
        """
        editor = _get_file_editor()
        start = time.time()
        try:
            result = editor.read_file(path, offset=offset)
            content = result["content"]
            duration_ms = int((time.time() - start) * 1000)
            _log_tool_execution(
                "read_file",
                {"path": path, "offset": offset},
                f"({len(content)} bytes)",
                duration_ms,
            )
            if offset or result["truncated"]:
                return (
                    f"[partial read from offset {offset} of {result['total_chars']} chars; "
                    "no hash, so this text can't be written back as the whole file]\n"
                    f"{content}"
                )
            return f"[mtime={result['modified']} hash={result['hash']}]\n{content}"
        except Exception as e:
            return (
                f"Error reading file '{path}': {type(e).__name__}: {e}. "
                "Use list_files to verify the path exists. "
                "Path format: 'org:relative/path.org' or 'logseq:relative/path.md'."
            )

    @mcp.tool()
    def write_file(
        path: str,
        content: str,
        create_only: bool = False,
        base_hash: str | None = None,
        expected_mtime: float | None = None,
    ) -> str:
        """Replace a PKM file's whole content. Creates parent directories if needed.

        For adding to or changing notes, prefer journal_append and edit_note,
        which never need the whole file resent.

        If the exact path doesn't exist but the same filename exists at the
        toplevel or under pages/, the existing file is updated instead of
        creating a duplicate (the result reports the actual path). Create NEW
        pages under pages/ (e.g. 'org:pages/topic.md'), not at the toplevel.

        Always pass base_hash when rewriting an existing file: if the file
        changed since you read it, your edits are three-way merged with the
        changes on disk instead of overwriting them. Overlapping edits are
        reported as a conflict, and nothing is written.

        Args:
            path: File path in format 'org:relative/path.org' or 'logseq:relative/path.md'
            content: File content to write
            create_only: If true, only create the file if it doesn't already exist
            base_hash: The hash=... value from the read_file header your edits are based on.
            expected_mtime: Legacy alternative to base_hash (the mtime=... header value);
                            rejects the write outright if the file changed.
        """
        from pkm_bridge.file_editor import ConflictError

        editor = _get_file_editor()
        start = time.time()
        try:
            result = editor.write_file(
                path,
                content,
                create_only=create_only,
                expected_mtime=expected_mtime,
                base_hash=base_hash,
            )
            duration_ms = int((time.time() - start) * 1000)
            _log_tool_execution(
                "write_file",
                {"path": path, "create_only": create_only},
                f"status={result['status']}",
                duration_ms,
            )
            msg = (
                f"File {result['status']}: {result.get('path', path)}"
                f" ({result.get('size', 0)} bytes, hash={result.get('hash', '')})"
            )
            if result["status"] == "merged":
                msg += (
                    "\n\nThe file had changed on disk since you read it; your edits were "
                    "merged with those changes. Re-read the file before editing it again."
                )
            elif base_hash is None and expected_mtime is None and not create_only:
                msg += (
                    "\n\nTip: pass base_hash from read_file's [hash=...] header so"
                    " concurrent changes are merged instead of overwritten."
                )
            return msg
        except ConflictError as e:
            return (
                f"CONFLICT ({e.reason}): {e}. Nothing was written. "
                f"Re-read the file with read_file('{path}') to get the current content "
                "and hash, redo your edit on top of it, then write again with base_hash."
            )
        except Exception as e:
            return (
                f"Error writing file '{path}': {type(e).__name__}: {e}. "
                "Path format: 'org:relative/path.org' or 'logseq:relative/path.md'."
            )

    @mcp.tool()
    def journal_append(date: str, text: str, heading: str | None = None) -> str:
        """Add Markdown text to the journal for a date (org:journals/YYYY-MM-DD.md),
        creating the journal if needed.

        With `heading`, the text goes at the end of that section, and a missing
        heading is added at the end of the file; without it, at the end of the
        file. Existing text is never changed. Use this for every journal addition
        rather than shell commands or write_file.

        Args:
            date: Journal date, YYYY-MM-DD
            text: Markdown lines to add, e.g. '- Rehearsed for the gig'
            heading: Section to add under, e.g. 'Music' (matches any level) or
                '# Heartbeat (14:05)' (that exact level). Case-insensitive.
        """
        params: dict[str, Any] = {"date": date, "text": text}
        if heading:
            params["heading"] = heading
        return _execute_tool("journal_append", params)

    @mcp.tool()
    def edit_note(
        path: str,
        edits: list[dict[str, str]] | None = None,
        content: str | None = None,
    ) -> str:
        """Change a note with exact find/replace edits, or create a new note.

        Read the note first: each edit's `find` must quote text that occurs exactly
        once in it. All edits are checked before anything is written, and none are
        applied if any fails. Changes made to the file meanwhile are merged, not
        overwritten. To create a note, pass `content` and no edits (refused if the
        file exists). For journal additions, use journal_append. Prefer this to
        write_file or shell commands for any note change.

        Args:
            path: Note path, e.g. 'org:pages/travel.md' (default prefix org:)
            edits: List of {find, replace}; replace '' deletes. All applied or none.
            content: Full Markdown content for a NEW note only
        """
        params: dict[str, Any] = {"path": path}
        if edits is not None:
            params["edits"] = edits
        if content is not None:
            params["content"] = content
        return _execute_tool("edit_note", params)

    # --- Shell tools ---

    @mcp.tool()
    def execute_shell(command: str, working_dir: str | None = None) -> str:
        """Execute a shell command in the PKM environment (Docker-isolated).

        Available tools: ripgrep (rg), fd, emacs, git, sed, awk, standard Unix tools.
        Dangerous patterns (rm -rf /, fork bombs, package installs) are blocked.

        Args:
            command: Shell command or pipeline to execute
            working_dir: Working directory (defaults to org-mode directory)
        """
        params: dict[str, Any] = {"command": command}
        if working_dir:
            params["working_dir"] = working_dir
        return _execute_tool("execute_shell", params)

    @mcp.tool()
    def write_and_execute_script(
        script_content: str,
        description: str,
        working_dir: str | None = None,
    ) -> str:
        """Write a shell script to /tmp and execute it. Use for multi-step operations.

        Script automatically gets #!/bin/bash and set -euo pipefail.

        Args:
            script_content: Shell script content (without shebang)
            description: Brief description of what the script does (for audit log)
            working_dir: Working directory for execution
        """
        params: dict[str, Any] = {
            "script_content": script_content,
            "description": description,
        }
        if working_dir:
            params["working_dir"] = working_dir
        return _execute_tool("write_and_execute_script", params)

    # --- TickTick ---

    @mcp.tool()
    def ticktick(
        action: str,
        task_id: str | None = None,
        project_id: str | None = None,
        title: str | None = None,
        content: str | None = None,
        due_date: str | None = None,
        priority: int | None = None,
        query: str | None = None,
        reminders: str | None = None,
        project: str | None = None,
        due_before: str | None = None,
        due_after: str | None = None,
        priority_min: int | None = None,
        include_completed: bool | None = None,
        days: int | None = None,
    ) -> str:
        """Query and manage TickTick tasks.

        Actions: 'list_today', 'list_all', 'search', 'create', 'update', 'complete',
                 'list_projects', 'list_upcoming', 'list_overdue'.

        Args:
            action: The action to perform
            **kwargs: Additional parameters depending on action (e.g., title, due_date, task_id)
        """
        params: dict = {"action": action}
        if task_id is not None:
            params["task_id"] = task_id
        if project_id is not None:
            params["project_id"] = project_id
        if title is not None:
            params["title"] = title
        if content is not None:
            params["content"] = content
        if due_date is not None:
            params["due_date"] = due_date
        if priority is not None:
            params["priority"] = priority
        if query is not None:
            params["query"] = query
        if reminders is not None:
            import json as _json

            try:
                params["reminders"] = _json.loads(reminders)
            except (ValueError, TypeError):
                params["reminders"] = reminders
        if project is not None:
            params["project"] = project
        if due_before is not None:
            params["due_before"] = due_before
        if due_after is not None:
            params["due_after"] = due_after
        if priority_min is not None:
            params["priority_min"] = priority_min
        if include_completed is not None:
            params["include_completed"] = include_completed
        if days is not None:
            params["days"] = days
        return _execute_tool("ticktick_query", params)

    # --- Google: Gmail search and drafts, group membership ---

    @mcp.tool()
    def gmail_search(query: str, max_results: int = 20, account: str | None = None) -> str:
        """Search Gmail (read-only) with Gmail search syntax; returns message summaries.

        Searches every connected Google account, each under its own header, unless
        `account` picks one.
        Drafts are included, so e.g. "to:a@example.com (in:sent OR in:drafts)" checks
        whether someone was already written to.

        Args:
            query: Gmail search query, e.g. "from:alice subject:meeting after:2026/01/01"
            max_results: Maximum messages per account (default 20, max 50)
            account: Only this account: its address, domain or key
        """
        params: dict = {"action": "search", "query": query, "max_results": max_results}
        if account:
            params["account"] = account
        return _execute_tool("google_gmail", params)

    @mcp.tool()
    def gmail_create_draft(
        to: list[str],
        subject: str,
        html_body: str | None = None,
        text_body: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        account: str | None = None,
    ) -> str:
        """Create a Gmail draft for Gary to review and send. Never sends.

        The draft goes in the default (first) Google account unless `account` picks
        another; draft from the account the conversation belongs to.

        Links are stored exactly as written, unlike the claude.ai Gmail connector,
        which rewrites them through google.com/url redirects. Prefer html_body; a
        plain-text part is derived from it (link targets kept) unless text_body is given.

        Args:
            to: Recipient addresses
            subject: Subject line
            html_body: HTML body
            text_body: Plain-text body (optional alternative or sole body)
            cc: Cc addresses
            bcc: Bcc addresses
            account: Account to draft in: its address, domain or key
        """
        params: dict = {"action": "create_draft", "to": to, "subject": subject}
        for key, value in (
            ("html_body", html_body),
            ("text_body", text_body),
            ("cc", cc),
            ("bcc", bcc),
            ("account", account),
        ):
            if value is not None:
                params[key] = value
        return _execute_tool("google_gmail", params)

    @mcp.tool()
    def google_group_add_member(group: str, email: str, role: str = "MEMBER") -> str:
        """Add an email address to a Google Workspace group. Idempotent.

        Only groups on Gary's Workspace domains work (e.g. pelorus-nav@oberbrunner.com,
        the Play Store beta-tester group), not @googlegroups.com groups. The account on
        the group's domain manages it.

        Args:
            group: Group email address
            email: Address to add
            role: MEMBER (default), MANAGER, or OWNER
        """
        return _execute_tool(
            "google_groups", {"action": "add_member", "group": group, "email": email, "role": role}
        )

    # --- Skill tools ---

    @mcp.tool()
    def save_skill(
        skill_name: str,
        skill_type: str,
        description: str,
        content: str,
        trigger: str = "",
        tags: list[str] | None = None,
    ) -> str:
        """Save a reusable skill (shell script, Python script, or recipe).

        Args:
            skill_name: Kebab-case name (e.g., 'weekly-review'). Max 50 chars, [a-z0-9-].
            skill_type: 'shell' for .sh scripts, 'python' for .py scripts,
                'recipe' for .md procedures
            description: Brief description of what the skill does
            content: Shell script code or markdown procedure steps
            trigger: When to use this skill (e.g., 'user asks for weekly review')
            tags: Tags for categorization
        """
        return _execute_tool(
            "save_skill",
            {
                "skill_name": skill_name,
                "skill_type": skill_type,
                "description": description,
                "content": content,
                "trigger": trigger,
                "tags": tags or [],
            },
        )

    @mcp.tool()
    def list_skills(tag: str = "", search: str = "") -> str:
        """List available saved skills with descriptions and usage stats.

        Args:
            tag: Optional tag filter
            search: Optional text to match in name/description
        """
        return _execute_tool("list_skills", {"tag": tag, "search": search})

    @mcp.tool()
    def use_skill(skill_name: str, args: str | None = None) -> str:
        """Load and optionally execute a saved skill.

        - For shell/python skills: pass `args` to execute directly and get output.
          Without `args`, returns the script content for inspection.
        - For recipe skills: returns the procedure to follow (args ignored).
        Tracks usage count.

        Args:
            skill_name: Name of the skill to load
            args: Arguments to pass when executing a shell/python skill
        """
        params: dict[str, Any] = {"skill_name": skill_name}
        if args is not None:
            params["args"] = args
        return _execute_tool("use_skill", params)

    # --- Working memory ---

    @mcp.tool()
    def note_to_self(
        note: str,
        category: str = "other",
    ) -> str:
        """Save a note to working memory. Notes persist within the MCP session.

        Use for: user preferences, effective strategies, corrections, context to retain.

        Args:
            note: The note to save
            category: One of: user_preference, discovery, strategy, correction, other
        """
        return _execute_tool(
            "note_to_self",
            {
                "note": note,
                "category": category,
            },
            context={"session_id": "mcp"},
        )

    # --- New MCP-specific tools ---

    @mcp.tool()
    def read_prompt_context() -> str:
        """Load Gary's personal context. Call once at the start of a conversation.

        Returns his user context, learned patterns, the last few days' journals and
        the current local date/time. (The core rules are in the server instructions.)
        """
        start = time.time()
        result = build_prompt_context()
        duration_ms = int((time.time() - start) * 1000)
        _log_tool_execution("read_prompt_context", {}, f"({len(result)} chars)", duration_ms)
        return result

    @mcp.tool()
    def log_feedback(
        feedback_type: str,
        message: str,
        query_context: str = "",
    ) -> str:
        """Log feedback for self-improvement analysis. Call at end of significant sessions.

        Args:
            feedback_type: 'positive', 'negative', or 'summary'
            message: Description of what worked well or what didn't
            query_context: Optional context about what was being discussed
        """
        start = time.time()
        try:
            from pkm_bridge.database import get_db
            from pkm_bridge.db_repository import QueryFeedbackRepository

            db = get_db()
            try:
                query_id = f"mcp-feedback-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
                QueryFeedbackRepository.create(
                    db=db,
                    query_id=query_id,
                    session_id="mcp",
                    user_message=query_context or message,
                    had_rag_context=False,
                    rag_context_chars=0,
                    search_tools_used=[],
                    tool_error_count=0,
                    total_tool_calls=0,
                    explicit_feedback=(
                        feedback_type if feedback_type in ("positive", "negative") else None
                    ),
                    feedback_note=message,
                )
                duration_ms = int((time.time() - start) * 1000)
                _log_tool_execution("log_feedback", {"type": feedback_type}, "logged", duration_ms)
                return f"Feedback logged [{feedback_type}]: {message[:100]}"
            finally:
                db.close()
        except Exception as e:
            return (
                f"Failed to log feedback: {type(e).__name__}: {e}. This is a non-critical "
                "error; feedback was not saved but the session can continue."
            )

    @mcp.tool()
    def open_in_editor(
        file_path: str,
        line: int | None = None,
        org_id: str | None = None,
    ) -> str:
        """Get a URL to open a file in the standalone PKM editor.

        Returns a clickable HTTPS link. Include it in your response for the user.

        Args:
            file_path: File path (e.g., 'org:journals/2026-02-28.org')
            line: Optional line number to jump to
            org_id: Optional org-id UUID (alternative to file_path)
        """
        editor_base = os.getenv("EDITOR_BASE_URL", "https://pkm.oberbrunner.com/editor")

        if org_id:
            url = f"{editor_base}/?id={org_id}"
        else:
            url = f"{editor_base}/?file={file_path}"
            if line:
                url += f"&line={line}"

        _log_tool_execution("open_in_editor", {"file_path": file_path, "line": line}, url, 0)
        return url

    # --- Push notifications ---

    @mcp.tool()
    def notify(
        message: str,
        title: str | None = None,
        priority: str = "default",
        tags: list[str] | None = None,
        click_url: str | None = None,
        topic: str | None = None,
        markdown: bool = False,
    ) -> str:
        """Send a push notification to the user's phone via ntfy.

        Use this to surface something the user asked to be alerted about — a
        scheduled task finding new items, a long job finishing, a deadline.
        Do not use it for ordinary conversational replies: the user is already
        reading those. Send ONE notification per event, with all items in the
        body, rather than one per item.

        Credentials and the default topic come from the server environment, so
        no secret is needed here.

        Args:
            message: Notification body. Multiline is fine — one line per item.
            title: Short title shown on the lock screen.
            priority: 'min', 'low', 'default', 'high', or 'urgent'.
            tags: Emoji shortcodes shown as icons, e.g. ['bell'] or ['warning'].
            click_url: URL opened when the notification is tapped.
            topic: ntfy topic to publish to. Defaults to the server's configured
                topic; set it explicitly to route to a different one.
            markdown: Render the body as Markdown in supporting clients.
        """
        from pkm_bridge.ntfy import NtfyError
        from pkm_bridge.ntfy import send as send_ntfy

        start = time.time()
        try:
            result = send_ntfy(
                message,
                title=title,
                topic=topic,
                priority=priority,
                tags=tags,
                click_url=click_url,
                markdown=markdown,
            )
        except NtfyError as e:
            return f"Notification NOT sent: {e}"

        duration_ms = int((time.time() - start) * 1000)
        _log_tool_execution(
            "notify",
            {"title": title, "priority": priority, "topic": topic},
            f"sent ({len(message)} chars)",
            duration_ms,
        )
        msg_id = result.get("id", "")
        return f"Notification sent{f' (id {msg_id})' if msg_id else ''}: {(title or message)[:80]}"

    # --- Schedule task ---

    @mcp.tool()
    def schedule_task(
        action: str,
        name: str | None = None,
        prompt: str | None = None,
        schedule_type: str | None = None,
        schedule_expr: str | None = None,
        max_turns: int | None = None,
    ) -> str:
        """Manage scheduled tasks (cron jobs that run Claude with specific prompts).

        Args:
            action: 'list', 'create', 'update', 'delete', or 'toggle'
            name: Task name (required for create/update/delete/toggle)
            prompt: Task prompt (required for create; optional for update)
            schedule_type: 'cron' or 'interval' (required for create; optional for update)
            schedule_expr: Cron expression or interval spec (required for create;
                optional for update)
            max_turns: Maximum turns for task execution (create/update)
        """
        params: dict[str, Any] = {"action": action}
        if name is not None:
            params["name"] = name
        fields: dict[str, Any] = {}
        if prompt is not None:
            fields["prompt"] = prompt
        if schedule_type is not None:
            fields["schedule_type"] = schedule_type
        if schedule_expr is not None:
            fields["schedule_expr"] = schedule_expr
        if max_turns is not None:
            fields["max_turns"] = max_turns
        if action == "update":
            params["updates"] = fields
        else:
            params.update(fields)
        return _execute_tool("schedule_task", params)

    # --- Note-organization proposals (curation review workflow) ---

    @mcp.tool()
    def list_note_proposals(status: str = "pending", limit: int = 10) -> str:
        """List note-organization proposals from the background curator for review.

        Pending proposals are shown in full — complete new-page drafts and exact
        text edits. Present them one per reply, as the system instructions
        describe, and resolve each with resolve_note_proposal.

        Args:
            status: 'pending' (default), 'applied', 'rejected', or 'stale'
            limit: Maximum proposals to return
        """
        return _execute_tool(
            "list_note_proposals",
            {"status": status, "limit": limit},
            context={"session_id": "mcp"},
        )

    @mcp.tool()
    def resolve_note_proposal(
        proposal_id: int,
        action: str,
        reason: str | None = None,
        title: str | None = None,
        edits: list[dict[str, str]] | None = None,
        page_file: str | None = None,
        page_content: str | None = None,
    ) -> str:
        """Approve, reject, or modify a pending note-organization proposal.

        Only use this to enact what the user explicitly decided during review.
        'approve' applies the change to the note files immediately (refused and
        marked stale if the files changed since the proposal was filed).
        'reject' declines it — pass the user's reason so the curator learns.
        'modify' replaces the proposal content with the supplied fields and
        keeps it pending; approve afterwards to apply.

        Args:
            proposal_id: The proposal's id (from list_note_proposals)
            action: 'approve', 'reject', or 'modify'
            reason: Reject reason or modification summary
            title: modify only — new title
            edits: modify only — list of {file, find, replace} anchored edits
            page_file: modify only — new page path (e.g. 'logseq:pages/Foo.md')
            page_content: modify only — complete new page draft
        """
        params: dict[str, Any] = {"proposal_id": proposal_id, "action": action}
        if reason is not None:
            params["reason"] = reason
        if title is not None:
            params["title"] = title
        if edits is not None:
            params["edits"] = edits
        if page_file is not None:
            params["page_file"] = page_file
        if page_content is not None:
            params["page_content"] = page_content
        return _execute_tool("resolve_note_proposal", params, context={"session_id": "mcp"})

    @mcp.tool()
    def propose_note_organization(
        kind: str,
        title: str,
        rationale: str,
        confidence: float = 0.5,
        edits: list[dict[str, str]] | None = None,
        page_file: str | None = None,
        page_content: str | None = None,
    ) -> str:
        """File a note-organization proposal for later user review (edits no files).

        Args:
            kind: 'add_links', 'new_page', or 'insight' (pure observation, no file changes)
            title: What it would do, at most 80 characters
            rationale: One plain sentence stating the change or insight, then up to
                three short evidence points citing the notes; at most 800 characters
            confidence: Honest 0-1 confidence
            edits: List of {file, find, replace}; 'find' must be exact text
                occurring exactly once in the file
            page_file: new_page only — prefixed path for the new page
            page_content: new_page only — complete draft content
        """
        params: dict[str, Any] = {
            "kind": kind,
            "title": title,
            "rationale": rationale,
            "confidence": confidence,
        }
        if edits is not None:
            params["edits"] = edits
        if page_file is not None:
            params["page_file"] = page_file
        if page_content is not None:
            params["page_content"] = page_content
        return _execute_tool("propose_note_organization", params, context={"session_id": "mcp"})
