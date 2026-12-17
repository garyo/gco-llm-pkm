"""Google Groups membership tool (Admin SDK Directory API).

Works only on groups in the user's Workspace domains; consumer
@googlegroups.com groups have no membership API. Rides on each account's
Gmail OAuth grant (see GMAIL_SCOPES), so no separate connection is needed.
"""

import logging
from typing import Any, Dict

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from pkm_bridge.google_accounts import (
    GoogleConnection,
    accounts_help,
    authorized,
    select_connections,
)
from pkm_bridge.google_oauth import GROUP_MEMBER_SCOPE
from pkm_bridge.tools.base import BaseTool

ROLES = ["MEMBER", "MANAGER", "OWNER"]


class GoogleGroupsTool(BaseTool):
    """Add members to Google Workspace groups (e.g. a beta-tester group)."""

    def __init__(self, logger: logging.Logger, connections: list[GoogleConnection]):
        super().__init__(logger)
        self.connections = connections

    @property
    def name(self) -> str:
        return "google_groups"

    @property
    def description(self) -> str:
        return """Manage Google Workspace group membership. Actions:
- add_member: add an email address to a group (idempotent; reports if already a member)

Only groups on the user's own Workspace domain work, not @googlegroups.com groups.
Without `account`, the account on the group's domain is used.""" + accounts_help(self.connections)

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add_member"]},
                "group": {"type": "string", "description": "Group email address"},
                "email": {"type": "string", "description": "Member email address"},
                "role": {"type": "string", "enum": ROLES, "description": "Default MEMBER"},
                "account": {
                    "type": "string",
                    "description": "Google account that administers the group "
                    "(default: the one on the group's domain)",
                },
            },
            "required": ["action", "group", "email"],
        }

    def execute(self, params: Dict[str, Any], context: Dict[str, Any] = None) -> str:
        action = params.get("action")
        if action != "add_member":
            return f"Error: Unknown action: {action}"
        group = (params.get("group") or "").strip()
        email = (params.get("email") or "").strip()
        role = params.get("role") or "MEMBER"
        if not group or not email:
            return "Error: 'group' and 'email' are required"
        if role not in ROLES:
            return f"Error: role must be one of {', '.join(ROLES)}"

        try:
            conn = self.choose_connection(group, params.get("account"))
        except ValueError as e:
            return f"Error: {e}"
        tokens, problems = authorized([conn], [GROUP_MEMBER_SCOPE], self.logger)
        if not tokens:
            return problems[0]

        service = build("admin", "directory_v1", credentials=conn.credentials(tokens[0][1]))
        return self.add_member(service, group, email, role)

    def choose_connection(self, group: str, account: str | None) -> GoogleConnection:
        """The named account, else the one on the group's domain, else the default."""
        if account:
            return select_connections(self.connections, account)[0]
        domain = group.rpartition("@")[2]
        same_domain = [c for c in self.connections if domain and c.account.matches(domain)]
        return (same_domain or self.connections)[0]

    def add_member(self, service: Any, group: str, email: str, role: str) -> str:
        try:
            service.members().insert(groupKey=group, body={"email": email, "role": role}).execute()
        except HttpError as e:
            status = e.resp.status
            if status == 409:
                return f"{email} is already a member of {group}."
            self.logger.error(f"Adding {email} to {group} failed: {e}")
            if status in (403, 404):
                return (
                    f"Could not add {email} to {group} (HTTP {status}). The group must be on "
                    "your Workspace domain and you must be an admin of it; "
                    "@googlegroups.com groups can't be managed through the API."
                )
            return f"Could not add {email} to {group}: HTTP {status}: {e}"
        return f"Added {email} to {group} as {role}."
