"""Google Gmail integration tool for Claude: read mail and create drafts."""

import logging
from typing import Any, Dict

from pkm_bridge.google_accounts import (
    GoogleConnection,
    accounts_help,
    authorized_clients,
    by_account,
    select_connections,
)
from pkm_bridge.google_gmail_client import GoogleGmailClient
from pkm_bridge.google_oauth import GMAIL_SCOPE_COMPOSE
from pkm_bridge.tools.base import BaseTool

ACTIONS = ["search", "get_message", "list_threads", "get_thread", "list_labels", "create_draft"]
# A message or thread ID belongs to one mailbox; these try each account in turn.
LOOKUP_ACTIONS = ("get_message", "get_thread")


def as_address_list(value: Any) -> list[str]:
    """Recipients given as a list or a comma-separated string."""
    if not value:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return [a.strip() for a in items if a and a.strip()]


class GoogleGmailTool(BaseTool):
    """Tool for querying Gmail messages and threads, and creating drafts."""

    def __init__(self, logger: logging.Logger, connections: list[GoogleConnection]):
        super().__init__(logger)
        self.connections = connections

    @property
    def name(self) -> str:
        return "google_gmail"

    @property
    def description(self) -> str:
        return """Search and read Gmail messages, and create drafts. Use this to:
- Search emails by keyword, sender, date, label, etc. (uses Gmail search syntax)
- Read a specific email by its message ID
- List email threads and read full thread conversations
- List Gmail labels
- Create a draft (never sends; the user reviews and sends it). Links in the body are
  stored exactly as given. Prefer html_body; a plain-text part is derived from it.

Gmail search syntax examples:
  from:alice@example.com
  subject:meeting after:2025/01/01
  is:unread label:important
  has:attachment filename:pdf

Reading covers every connected account unless `account` names one; create_draft uses
the default account unless `account` names another.""" + accounts_help(self.connections)

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ACTIONS,
                    "description": "Action to perform",
                },
                "account": {
                    "type": "string",
                    "description": "Google account: its address, domain or key "
                    "(default: all accounts for reading, the first for create_draft)",
                },
                "query": {
                    "type": "string",
                    "description": "Gmail search query (for search, list_threads)",
                },
                "message_id": {
                    "type": "string",
                    "description": "Message ID (for get_message)",
                },
                "thread_id": {
                    "type": "string",
                    "description": "Thread ID (for get_thread)",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum results to return (default 20, max 50)",
                },
                "label_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filter by label IDs, e.g. ['INBOX', 'UNREAD'] (for search)",
                },
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Recipient addresses (for create_draft)",
                },
                "cc": {"type": "array", "items": {"type": "string"}},
                "bcc": {"type": "array", "items": {"type": "string"}},
                "subject": {"type": "string", "description": "Subject (for create_draft)"},
                "html_body": {"type": "string", "description": "HTML body (for create_draft)"},
                "text_body": {
                    "type": "string",
                    "description": "Plain-text body; derived from html_body when omitted",
                },
            },
            "required": ["action"],
        }

    def clients(
        self, targets: list[GoogleConnection], scopes: list[str]
    ) -> tuple[list[tuple[GoogleConnection, GoogleGmailClient]], list[str]]:
        """Gmail clients for the usable `targets`, plus why any others aren't usable."""
        return authorized_clients(targets, scopes, GoogleGmailClient, self.logger)

    def execute(self, params: Dict[str, Any], context: Dict[str, Any] = None) -> str:
        action = params.get("action")
        if not action:
            return "Error: 'action' parameter is required"
        if action not in ACTIONS:
            return f"Error: Unknown action: {action}"
        try:
            targets = select_connections(self.connections, params.get("account"))
        except ValueError as e:
            return f"Error: {e}"

        scopes: list[str] = []
        if action == "create_draft":
            targets, scopes = targets[:1], [GMAIL_SCOPE_COMPOSE]
        clients, problems = self.clients(targets, scopes)
        if not clients:
            return "\n".join(problems) or "Gmail is not configured."

        if action in LOOKUP_ACTIONS:
            result = self.look_up(clients, action, params)
        else:
            result = by_account(
                [(conn, self.run_safely(client, conn, action, params)) for conn, client in clients]
            )
        return "\n\n".join([result, *problems])

    def look_up(
        self, clients: list[tuple[GoogleConnection, GoogleGmailClient]], action: str, params: dict
    ) -> str:
        """Run a message or thread lookup in each account until one has the ID."""
        *others, (last_conn, last_client) = clients
        for conn, client in others:
            try:
                return self.run(client, conn, action, params)
            except Exception:
                continue
        return self.run_safely(last_client, last_conn, action, params)

    def run_safely(
        self, client: GoogleGmailClient, conn: GoogleConnection, action: str, params: dict
    ) -> str:
        try:
            return self.run(client, conn, action, params)
        except Exception as e:
            return self.failure(action, e)

    def failure(self, action: str, e: Exception) -> str:
        self.logger.error(f"Gmail error ({action}): {e}", exc_info=e)
        return (
            f"Gmail '{action}' failed: {type(e).__name__}: {e}. "
            "Check that Gmail is connected via OAuth."
        )

    def run(
        self, client: GoogleGmailClient, conn: GoogleConnection, action: str, params: dict
    ) -> str:
        """One action against one account's mailbox."""
        max_results = min(params.get("max_results", 20), 50)

        if action == "search":
            query = params.get("query", "")
            label_ids = params.get("label_ids")
            results = client.list_messages(
                query=query, label_ids=label_ids, max_results=max_results
            )
            messages = results.get("messages", [])

            if not messages:
                return f"No messages found{f' for query: {query}' if query else ''}."

            # Fetch full details for each message
            summaries = []
            for msg_stub in messages:
                msg = client.get_message(msg_stub["id"])
                summaries.append(client.format_message_summary(msg, include_body=False))

            header = f"Messages ({len(summaries)})"
            if query:
                header += f" matching '{query}'"
            if results.get("nextPageToken"):
                header += " (more available)"

            return header + ":\n\n" + "\n---\n".join(summaries)

        elif action == "get_message":
            message_id = params.get("message_id")
            if not message_id:
                return "Error: message_id is required for get_message"

            msg = client.get_message(message_id)
            return client.format_message_summary(msg, include_body=True)

        elif action == "list_threads":
            query = params.get("query", "")
            results = client.list_threads(query=query, max_results=max_results)
            threads = results.get("threads", [])

            if not threads:
                return f"No threads found{f' for query: {query}' if query else ''}."

            # Fetch snippet for each thread
            lines = []
            for t in threads:
                thread = client.get_thread(t["id"])
                msgs = thread.get("messages", [])
                if msgs:
                    first = msgs[0]
                    headers = first.get("payload", {}).get("headers", [])
                    subject = client.extract_header(headers, "Subject") or "(no subject)"
                    from_addr = client.extract_header(headers, "From")
                    lines.append(
                        f"Thread ID: {t['id']} | {len(msgs)} message(s)\n"
                        f"  Subject: {subject}\n"
                        f"  From: {from_addr}"
                    )

            header = f"Threads ({len(threads)})"
            if query:
                header += f" matching '{query}'"
            if results.get("nextPageToken"):
                header += " (more available)"

            return header + ":\n\n" + "\n\n".join(lines)

        elif action == "get_thread":
            thread_id = params.get("thread_id")
            if not thread_id:
                return "Error: thread_id is required for get_thread"

            thread = client.get_thread(thread_id)
            msgs = thread.get("messages", [])

            if not msgs:
                return f"Thread {thread_id} has no messages."

            summaries = [client.format_message_summary(m, include_body=True) for m in msgs]
            return f"Thread ({len(msgs)} messages):\n\n" + "\n---\n".join(summaries)

        elif action == "list_labels":
            labels = client.list_labels()
            if not labels:
                return "No labels found."

            lines = [f"Gmail labels ({len(labels)}):"]
            for label in labels:
                name = label.get("name", "Unknown")
                label_id = label.get("id", "")
                label_type = label.get("type", "")
                lines.append(f"  {name} (ID: {label_id}, type: {label_type})")

            return "\n".join(lines)

        elif action == "create_draft":
            return self.create_draft(client, params, conn.account.email)

        return f"Error: Unknown action: {action}"

    @staticmethod
    def create_draft(
        client: GoogleGmailClient, params: Dict[str, Any], account_email: str | None = None
    ) -> str:
        to = as_address_list(params.get("to"))
        if not to:
            return "Error: 'to' is required for create_draft"
        if not params.get("html_body") and not params.get("text_body"):
            return "Error: html_body or text_body is required for create_draft"
        draft = client.create_draft(
            to=to,
            subject=params.get("subject", ""),
            html_body=params.get("html_body"),
            text_body=params.get("text_body"),
            cc=as_address_list(params.get("cc")),
            bcc=as_address_list(params.get("bcc")),
        )
        message_id = draft.get("message", {}).get("id", "")
        mailbox = "https://mail.google.com/mail/" + (f"u/{account_email}/" if account_email else "")
        return (
            f"Draft created for {', '.join(to)} (draft ID: {draft.get('id')}). Not sent.\n"
            f"Open: {mailbox}#drafts?compose={message_id}"
        )
