#!/usr/bin/env python3
"""
Asana REST API Client for Claude Code.

A self-contained client with 30-second timeouts and automatic retries.
Requires requests; Secrets Manager OAuth additionally requires boto3.

Environment Variables:
    ASANA_OAUTH_SECRET: Secrets Manager OAuth secret (preferred; automatic refresh)
    ASANA_ACCESS_TOKEN: Injected access token (legacy; no automatic refresh)
    SECRETS_REGION: Secret region override (otherwise AWS_REGION or us-west-2)
    ASANA_WORKSPACE: Default workspace GID (optional)

Usage as CLI:
    python3 asana_client.py workspaces
    python3 asana_client.py projects
    python3 asana_client.py tasks --project <gid> --incomplete
    python3 asana_client.py task <gid>
    python3 asana_client.py search "keyword"
    python3 asana_client.py create "Task name" --project <gid>
    python3 asana_client.py update <gid> --completed true
    python3 asana_client.py comment <gid> "Comment text"
    python3 asana_client.py my-tasks
    python3 asana_client.py sections <project_gid>
    python3 asana_client.py stories <task_gid>
    python3 asana_client.py subtasks <task_gid>

Usage as library:
    from asana_client import AsanaClient
    client = AsanaClient()
    tasks = client.search_tasks(text="keyword")
"""

import argparse
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except ImportError:
    print("Error: requests package required. Install with: pip install requests")
    sys.exit(1)

from asana_links import LinkResolver, annotate_objects, display_with_links
from asana_to_markdown import asana_html_to_markdown
from markdown_to_asana import markdown_to_asana_html

# Configure logging
logger = logging.getLogger(__name__)

# Constants
ASANA_BASE_URL = "https://app.asana.com/api/1.0"
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
JOB_POLL_INTERVAL = 1.0
JOB_FIELDS = "status,resource_subtype,new_task.name,new_project.name,dates_rollup_progress"
EFFECTIVE_MEMBERSHIP_FIELDS = (
    "effective_memberships.project.name,effective_memberships.section.name,"
    "effective_memberships.is_inherited"
)
PROJECT_FIELDS = "name,owner.name,due_on,start_on,archived,completed,team.name,permalink_url"
STORY_FIELDS = (
    "created_at,created_by.name,text,html_text,type,resource_subtype,is_pinned,is_edited,"
    "num_likes,liked,reaction_summary"
)
NOTIFICATION_PAGE_MAX = 100
NOTIFICATION_MARK_BATCH = 50
TABLE_FIELDS = "name,archived,default_access_level,created_by.name,modified_at"
TABLE_COLUMN_FIELDS = (
    "custom_field.name,custom_field.resource_subtype,custom_field.precision,"
    "custom_field.enum_options.name,custom_field.enum_options.enabled"
)
RECORD_FIELDS = (
    "name,modified_at,permalink_url,custom_fields.name,custom_fields.display_value,"
    "custom_fields.text_value,custom_fields.resource_subtype,custom_fields.date_value"
)
RECORD_DETAIL_FIELDS = RECORD_FIELDS + ",workspace,table.name,created_at,created_by.name,comment_count"
GOAL_FIELDS = "name,status,due_on,owner.name,privacy_setting,permalink_url"
GOAL_DETAIL_FIELDS = GOAL_FIELDS + ",start_on,notes,metric,workspace,team,time_period"
GOAL_LINK_FIELDS = (
    "resource_subtype,contribution_weight,supporting_resource.name,supporting_resource.resource_type"
)
BATCH_MAX_ACTIONS = 10
COLUMN_TYPES = ("text", "number", "enum", "multi_enum", "date", "people")
NOTIFICATION_FIELDS = (
    "created_at,created_by.name,is_read,story_resource_subtype,"
    "story.text,story.resource_subtype,work_objects.name,work_objects.resource_type"
)


class AsanaError(Exception):
    """Base exception for Asana errors."""
    pass


class AsanaAPIError(AsanaError):
    """Raised when Asana API returns an error."""

    def __init__(self, message: str, status_code: int = None):
        self.status_code = status_code
        super().__init__(message)


class AsanaAuthError(AsanaError):
    """Raised when authentication fails."""
    pass


class AsanaClient:
    """
    Asana REST API client.

    All operations have 30-second timeouts and automatic retries.
    """

    # Fields returned by list/search endpoints. custom_fields is included so
    # enum/text custom field values are readable straight off the task dict.
    DEFAULT_TASK_LIST_FIELDS = (
        "name,start_on,due_on,completed,assignee.name,projects.name,"
        "custom_fields.gid,custom_fields.name,custom_fields.display_value"
    )

    def __init__(self, token: str = None, workspace: str = None):
        """
        Initialize client.

        Args:
            token: Explicit access token, overriding other sources. Otherwise uses
                   ASANA_OAUTH_SECRET, then ASANA_ACCESS_TOKEN, then local OAuth
                   tokens in ~/.config/asana/tokens.json. Configured-secret errors
                   are fatal and never fall back to another token source.
            workspace: Default workspace GID. If not provided, uses ASANA_WORKSPACE env var.
        """
        self._oauth_token_manager = None
        self._oauth_secret = os.environ.get("ASANA_OAUTH_SECRET")
        if not token and self._oauth_secret:
            from asana_sdk.token_manager import TokenManager

            self._oauth_token_manager = TokenManager()
            self._token = self._resolve_secret_token()
        else:
            self._token = token or os.environ.get("ASANA_ACCESS_TOKEN") or self._load_oauth_token()
        self._workspace = workspace or os.environ.get("ASANA_WORKSPACE")
        self._session = requests.Session()
        self._session.headers["Accept"] = "application/json"

        if not self._token:
            raise AsanaAuthError(
                "No Asana token provided.\n"
                "Options:\n"
                "  1. Set ASANA_OAUTH_SECRET for Secrets Manager OAuth\n"
                "  2. Set ASANA_ACCESS_TOKEN environment variable\n"
                "  3. Pass token to constructor\n"
                "  4. Run: python3 oauth_setup.py for local OAuth"
            )

    def _resolve_secret_token(self) -> str:
        """Resolve the configured OAuth secret without a static or file fallback."""
        from asana_sdk.errors import AsanaAuthenticationError

        try:
            return self._oauth_token_manager._get_token_from_secrets_manager(self._oauth_secret)
        except AsanaAuthenticationError as error:
            raise AsanaAuthError(str(error)) from error

    def _load_oauth_token(self) -> Optional[str]:
        """Load OAuth token from ~/.config/asana/tokens.json if available."""
        import time
        token_file = os.path.expanduser("~/.config/asana/tokens.json")
        if not os.path.exists(token_file):
            return None

        try:
            with open(token_file) as f:
                tokens = json.load(f)

            # Check if token is expired
            expires_at = tokens.get("expires_at", 0)
            if time.time() > expires_at - 60:  # 60 second buffer
                # Try to refresh
                refreshed = self._refresh_oauth_token(tokens)
                if refreshed:
                    return refreshed
                return None

            return tokens.get("access_token")
        except (json.JSONDecodeError, IOError, KeyError):
            return None

    def _refresh_oauth_token(self, tokens: dict) -> Optional[str]:
        """Refresh OAuth token using refresh_token."""
        import time
        import urllib.request
        import urllib.parse
        import urllib.error

        refresh_token = tokens.get("refresh_token")
        client_id = tokens.get("client_id")
        client_secret = tokens.get("client_secret")

        if not all([refresh_token, client_id, client_secret]):
            return None

        try:
            data = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            }).encode()

            req = urllib.request.Request(
                "https://app.asana.com/-/oauth_token",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            with urllib.request.urlopen(req, timeout=30) as resp:
                new_tokens = json.loads(resp.read())

            # Update token file
            tokens["access_token"] = new_tokens["access_token"]
            tokens["expires_at"] = time.time() + new_tokens.get("expires_in", 3600)
            if "refresh_token" in new_tokens:
                tokens["refresh_token"] = new_tokens["refresh_token"]

            token_file = os.path.expanduser("~/.config/asana/tokens.json")
            with open(token_file, "w") as f:
                json.dump(tokens, f, indent=2)

            logger.info("OAuth token refreshed successfully")
            return new_tokens["access_token"]

        except (urllib.error.URLError, json.JSONDecodeError, IOError) as e:
            logger.warning(f"Failed to refresh OAuth token: {e}")
            return None

    def _request(
        self,
        method: str,
        endpoint: str,
        params: dict = None,
        json_data: dict = None,
        retries: int = MAX_RETRIES,
    ) -> Dict[str, Any]:
        """Make authenticated request with retry logic."""
        if self._oauth_token_manager is not None:
            self._token = self._resolve_secret_token()
        headers = {"Authorization": f"Bearer {self._token}"}
        url = f"{ASANA_BASE_URL}/{endpoint}"

        try:
            resp = self._session.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json_data,
                timeout=REQUEST_TIMEOUT,
            )

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", 60))
                raise AsanaAPIError(f"Rate limited. Retry after {retry_after}s", 429)

            if resp.status_code == 401:
                raise AsanaAuthError("Authentication failed. Check your access token.")

            if not resp.ok:
                error_detail = ""
                try:
                    error_json = resp.json()
                    if "errors" in error_json:
                        error_detail = "; ".join(
                            e.get("message", str(e)) for e in error_json["errors"]
                        )
                    elif "error" in error_json:
                        error_detail = error_json["error"]
                except json.JSONDecodeError:
                    # Response is not JSON - use raw text
                    error_detail = resp.text[:500] if resp.text else "No error details"

                raise AsanaAPIError(f"API error {resp.status_code}: {error_detail}", resp.status_code)

            return resp.json()

        except requests.Timeout:
            if retries > 0:
                logger.warning(f"Request timed out, retrying ({retries} left)...")
                return self._request(method, endpoint, params, json_data, retries - 1)
            raise AsanaAPIError(f"Request timed out after {REQUEST_TIMEOUT}s")

        except requests.ConnectionError as e:
            if retries > 0:
                logger.warning(f"Connection error, retrying ({retries} left)...")
                return self._request(method, endpoint, params, json_data, retries - 1)
            raise AsanaAPIError(f"Connection error: {e}")

    def _get_workspace(self, workspace: str = None) -> str:
        """Get workspace GID, resolving default if needed."""
        if workspace:
            return workspace
        if self._workspace:
            return self._workspace

        # Auto-detect: get first workspace
        workspaces = self.list_workspaces()
        if not workspaces:
            raise AsanaError("No workspaces found for this user")
        self._workspace = workspaces[0]["gid"]
        return self._workspace

    # ========== Workspace Operations ==========

    def list_workspaces(self) -> List[Dict[str, Any]]:
        """List all accessible workspaces."""
        result = self._request("GET", "workspaces", {"opt_fields": "name,is_organization"})
        return result.get("data", [])

    # ========== Project Operations ==========

    def get_project(self, project_gid: str, opt_fields: str = None) -> Dict[str, Any]:
        """Get project details."""
        params = {
            "opt_fields": opt_fields or "name,notes,owner.name,due_on,current_status.color,custom_fields"
        }
        result = self._request("GET", f"projects/{project_gid}", params)
        return result.get("data", {})

    def get_projects(
        self,
        workspace: str = None,
        archived: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List projects in workspace."""
        params = {
            "workspace": self._get_workspace(workspace),
            "archived": str(archived).lower(),
            "opt_fields": "name,owner.name,due_on,current_status.color",
            "limit": str(limit),
        }
        result = self._request("GET", "projects", params)
        return result.get("data", [])

    def get_project_sections(self, project_gid: str) -> List[Dict[str, Any]]:
        """Get sections in a project."""
        result = self._request("GET", f"projects/{project_gid}/sections", {"opt_fields": "name"})
        return result.get("data", [])

    def get_custom_field_settings(self, project_gid: str) -> List[Dict[str, Any]]:
        """Get custom field settings for a project, including enum options."""
        result = self._request(
            "GET",
            f"projects/{project_gid}/custom_field_settings",
            {"opt_fields": "custom_field.name,custom_field.type,custom_field.enum_options,custom_field.enum_options.name,custom_field.enum_options.enabled"},
        )
        return [item.get("custom_field", {}) for item in result.get("data", [])]

    # ========== Task Operations ==========

    def get_task(self, task_gid: str) -> Dict[str, Any]:
        """Get task details."""
        params = {
            "opt_fields": "name,notes,html_notes,start_on,due_on,due_at,completed,assignee.name,projects.name,"
                          "custom_fields.name,custom_fields.display_value,custom_fields.text_value,tags.name,"
                          "memberships.section.name,dependencies,dependents,num_subtasks,recurrence,"
                          "liked,num_likes," + EFFECTIVE_MEMBERSHIP_FIELDS
        }
        result = self._request("GET", f"tasks/{task_gid}", params)
        return result.get("data", {})

    def get_tasks(
        self,
        project: str = None,
        section: str = None,
        assignee: str = None,
        workspace: str = None,
        completed: bool = None,
        limit: int = 100,
        opt_fields: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Get tasks from project, section, or by assignee.

        Args:
            opt_fields: Comma-separated Asana opt_fields. Defaults to
                DEFAULT_TASK_LIST_FIELDS, which includes custom_fields so
                callers can read enum values (Project, Execution Status, ...)
                without a second round-trip per task.
            limit: Page size; Asana caps this at 100.
        """
        if limit > 100:
            raise ValueError(f"limit must be <= 100 (Asana API page cap); got {limit}")
        params = {
            "opt_fields": opt_fields or self.DEFAULT_TASK_LIST_FIELDS,
            "limit": str(limit),
        }

        if project:
            endpoint = f"projects/{project}/tasks"
        elif section:
            endpoint = f"sections/{section}/tasks"
        elif assignee:
            endpoint = "tasks"
            params["assignee"] = assignee
            params["workspace"] = self._get_workspace(workspace)
        else:
            raise ValueError("Must provide project, section, or assignee")

        if completed is not None:
            params["completed_since"] = "now" if not completed else None

        result = self._request("GET", endpoint, params)
        return result.get("data", [])

    def search_tasks(
        self,
        text: str = None,
        workspace: str = None,
        assignee: str = None,
        projects: str = None,
        completed: bool = None,
        custom_fields: Optional[Dict[str, str]] = None,
        limit: int = 100,
        opt_fields: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Search tasks with filters.

        Args:
            custom_fields: Dict mapping custom field GIDs to enum option GIDs.
                           e.g. {"1213217236613486": "1213217236613488"} filters
                           for Status=Triaged.
            opt_fields: Comma-separated Asana opt_fields; defaults to
                        DEFAULT_TASK_LIST_FIELDS (includes custom_fields).
        """
        params = {
            "opt_fields": opt_fields or self.DEFAULT_TASK_LIST_FIELDS,
            "limit": str(min(limit, 100)),
            "sort_by": "modified_at",
            "sort_ascending": "false",
        }

        if text:
            params["text"] = text
        if assignee:
            params["assignee.any"] = assignee
        if projects:
            params["projects.any"] = projects
        if completed is not None:
            params["completed"] = str(completed).lower()
        if custom_fields:
            for field_gid, value_gid in custom_fields.items():
                params[f"custom_fields.{field_gid}.value"] = value_gid

        ws = self._get_workspace(workspace)
        result = self._request("GET", f"workspaces/{ws}/tasks/search", params)
        return result.get("data", [])

    def create_task(
        self,
        name: str,
        project: Optional[str] = None,
        section: Optional[str] = None,
        assignee: Optional[str] = None,
        due_on: Optional[str] = None,
        start_on: Optional[str] = None,
        notes: Optional[str] = None,
        html_notes: Optional[str] = None,
        custom_fields: Optional[Dict[str, Any]] = None,
        workspace: Optional[str] = None,
        recurrence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Create a new task.

        Args:
            name: Task name (required)
            project: Project GID to add task to
            section: Section GID to place task in (requires project)
            assignee: User GID or 'me' to assign the task
            due_on: Due date in YYYY-MM-DD format
            start_on: Start date in YYYY-MM-DD format (requires due_on)
            notes: Plain text description
            html_notes: HTML description (use instead of notes, not both)
            custom_fields: Dict mapping custom field GIDs to values
            workspace: Workspace GID (auto-detected if not provided)

        Returns:
            Created task data including 'gid' and 'name'

        Raises:
            AsanaAPIError: If the API request fails
            ValueError: If start_on is provided without due_on
        """
        if start_on and not due_on:
            raise ValueError("start_on requires due_on (Asana API constraint)")

        data = {"name": name}

        if project:
            data["projects"] = [project]
        if assignee:
            data["assignee"] = assignee
        if due_on:
            data["due_on"] = due_on
        if start_on:
            data["start_on"] = start_on
        if notes:
            data["notes"] = notes
        if html_notes:
            data["html_notes"] = html_notes
        if custom_fields:
            data["custom_fields"] = custom_fields
        if recurrence is not None:
            # Asana rejects recurrence without due_on/due_at — surface that early.
            if not due_on:
                raise ValueError("recurrence requires due_on (Asana API constraint)")
            data["recurrence"] = recurrence
        if workspace and not project:
            data["workspace"] = self._get_workspace(workspace)
        elif not project:
            data["workspace"] = self._get_workspace()

        result = self._request("POST", "tasks", json_data={"data": data})
        task = result.get("data", {})

        # Move to section if specified
        if section and task.get("gid"):
            self._request(
                "POST",
                f"sections/{section}/addTask",
                json_data={"data": {"task": task["gid"]}},
            )

        return task

    def update_task(
        self,
        task_gid: str,
        name: Optional[str] = None,
        completed: Optional[bool] = None,
        assignee: Optional[str] = None,
        due_on: Optional[str] = None,
        start_on: Optional[str] = None,
        notes: Optional[str] = None,
        html_notes: Optional[str] = None,
        custom_fields: Optional[Dict[str, Any]] = None,
        recurrence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Update a task."""
        data = {}

        if name is not None:
            data["name"] = name
        if completed is not None:
            data["completed"] = completed
        if assignee is not None:
            data["assignee"] = assignee
        if due_on is not None:
            data["due_on"] = due_on
        if start_on is not None:
            data["start_on"] = start_on if start_on != "" else None
        if notes is not None:
            data["notes"] = notes
        if html_notes is not None:
            data["html_notes"] = html_notes
        if custom_fields is not None:
            data["custom_fields"] = custom_fields
        if recurrence is not None:
            data["recurrence"] = recurrence

        if not data:
            raise ValueError("No updates provided")

        result = self._request(
            "PUT", f"tasks/{task_gid}",
            params={"opt_fields": "name,due_on,due_at,completed,recurrence"},
            json_data={"data": data},
        )
        return result.get("data", {})

    def delete_task(self, task_gid: str) -> bool:
        """Delete a task."""
        self._request("DELETE", f"tasks/{task_gid}")
        return True

    # ========== Subtask Operations ==========

    def get_subtasks(self, task_gid: str) -> List[Dict[str, Any]]:
        """Get subtasks of a task."""
        params = {"opt_fields": "name,completed,start_on,due_on,assignee.name"}
        result = self._request("GET", f"tasks/{task_gid}/subtasks", params)
        return result.get("data", [])

    def create_subtask(
        self,
        parent_gid: str,
        name: str,
        assignee: str = None,
        due_on: str = None,
        notes: str = None,
        custom_fields: Optional[Dict[str, Any]] = None,
        projects: Optional[List[str]] = None,
        html_notes: str = None,
    ) -> Dict[str, Any]:
        """
        Create a subtask.

        Args:
            parent_gid: Parent task GID
            name: Subtask name (required)
            assignee: User GID or 'me'
            due_on: Due date in YYYY-MM-DD format
            notes: Plain text description
            html_notes: Rich text description (use instead of notes, not both)
            custom_fields: Dict mapping custom field GIDs to values
            projects: Project GIDs to multi-home the subtask into.
                Subtasks do NOT inherit the parent's projects, so pass these
                explicitly if the subtask should appear on a project board.
        """
        data = {"name": name}
        if assignee:
            data["assignee"] = assignee
        if due_on:
            data["due_on"] = due_on
        if notes:
            data["notes"] = notes
        if html_notes:
            data["html_notes"] = html_notes
        if custom_fields:
            data["custom_fields"] = custom_fields
        if projects:
            data["projects"] = projects

        result = self._request("POST", f"tasks/{parent_gid}/subtasks", json_data={"data": data})
        return result.get("data", {})

    def set_parent(
        self,
        task_gid: str,
        parent_gid: str = None,
        insert_before: str = None,
        insert_after: str = None,
    ) -> Dict[str, Any]:
        """
        Set or remove the parent of a task (reparenting).

        Args:
            task_gid: The task to reparent.
            parent_gid: New parent task GID, or None to remove parent.
            insert_before: Position before this sibling subtask (optional).
            insert_after: Position after this sibling subtask (optional).

        Returns:
            The updated task record.

        Note:
            - Only one of insert_before/insert_after can be specified.
            - Subtasks do NOT inherit parent's projects.
            - Maximum 5 levels of subtask nesting.
        """
        data = {"parent": parent_gid}
        if insert_before:
            data["insert_before"] = insert_before
        elif insert_after:
            data["insert_after"] = insert_after

        result = self._request(
            "POST",
            f"tasks/{task_gid}/setParent",
            json_data={"data": data},
        )
        return result.get("data", {})

    # ========== Story/Comment Operations ==========

    def get_stories(self, task_gid: str, limit: int = 50, opt_fields: str = None) -> List[Dict[str, Any]]:
        """Get all stories (comments, activity) for a task."""
        params = {
            "opt_fields": opt_fields or "created_at,created_by.name,text,html_text,type,resource_subtype",
            "limit": str(limit),
        }
        result = self._request("GET", f"tasks/{task_gid}/stories", params)
        return result.get("data", [])

    def get_comments(self, task_gid: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Get comments on a task (filtered from stories)."""
        stories = self.get_stories(task_gid, limit)
        return [s for s in stories if s.get("resource_subtype") == "comment_added"]

    def add_comment(
        self, task_gid: str, text: str = None, html_text: str = None
    ) -> Dict[str, Any]:
        """Add a comment to a task.

        Args:
            task_gid: The task GID to comment on
            text: Plain text comment
            html_text: Rich text comment in Asana HTML format (takes precedence over text)
        """
        data = {}
        if html_text:
            data["html_text"] = html_text
        elif text:
            data["text"] = text
        else:
            raise ValueError("Either text or html_text must be provided")

        result = self._request(
            "POST", f"tasks/{task_gid}/stories", json_data={"data": data}
        )
        return result.get("data", {})

    # ========== Dependency Operations ==========

    def get_dependencies(self, task_gid: str) -> List[Dict[str, Any]]:
        """Get tasks that this task depends on."""
        result = self._request(
            "GET", f"tasks/{task_gid}/dependencies", {"opt_fields": "name,completed"}
        )
        return result.get("data", [])

    def add_dependency(self, task_gid: str, depends_on_gid: str) -> Dict[str, Any]:
        """Make task depend on another task."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/addDependencies",
            json_data={"data": {"dependencies": [depends_on_gid]}},
        )
        return result.get("data", {})

    def add_dependencies(self, task_gid: str, depends_on_gids: List[str]) -> Dict[str, Any]:
        """Add multiple dependencies to a task."""
        if not depends_on_gids:
            return {}
        result = self._request(
            "POST",
            f"tasks/{task_gid}/addDependencies",
            json_data={"data": {"dependencies": depends_on_gids}},
        )
        return result.get("data", {})

    def remove_dependency(self, task_gid: str, depends_on_gid: str) -> Dict[str, Any]:
        """Remove a dependency from a task."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/removeDependencies",
            json_data={"data": {"dependencies": [depends_on_gid]}},
        )
        return result.get("data", {})

    def get_dependents(self, task_gid: str) -> List[Dict[str, Any]]:
        """Get tasks that depend on this task."""
        result = self._request(
            "GET",
            f"tasks/{task_gid}/dependents",
            params={"opt_fields": "name,completed,gid"},
        )
        return result.get("data", [])

    def add_dependent(self, task_gid: str, dependent_gid: str) -> Dict[str, Any]:
        """Make another task depend on this task (this task blocks dependent)."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/addDependents",
            json_data={"data": {"dependents": [dependent_gid]}},
        )
        return result.get("data", {})

    def remove_dependent(self, task_gid: str, dependent_gid: str) -> Dict[str, Any]:
        """Remove a dependent from this task."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/removeDependents",
            json_data={"data": {"dependents": [dependent_gid]}},
        )
        return result.get("data", {})

    def chain_dependencies(self, task_gids: List[str]) -> int:
        """
        Chain tasks sequentially so each depends on the previous.
        Given [A, B, C, D], creates: B depends on A, C depends on B, D depends on C.
        Returns number of dependencies created.
        """
        if len(task_gids) < 2:
            return 0

        count = 0
        for i in range(1, len(task_gids)):
            self.add_dependency(task_gids[i], task_gids[i - 1])
            count += 1

        return count

    # ========== User Operations ==========

    def get_me(self) -> Dict[str, Any]:
        """Get current user info."""
        result = self._request("GET", "users/me", {"opt_fields": "name,email,workspaces.name"})
        return result.get("data", {})

    def typeahead(
        self,
        query: str,
        resource_type: str = "user",
        workspace: str = None,
        count: int = 10,
    ) -> List[Dict[str, Any]]:
        """Fuzzy-find users, projects, tags, tasks, portfolios, goals, or teams by name."""
        params = {
            "resource_type": resource_type,
            "query": query,
            "count": str(min(count, 100)),
            "opt_fields": "name,email" if resource_type == "user" else "name",
        }
        ws = self._get_workspace(workspace)
        result = self._request("GET", f"workspaces/{ws}/typeahead", params)
        return result.get("data", [])

    # ========== Portfolio Operations ==========

    def get_portfolio(self, portfolio_gid: str, opt_fields: str = None) -> Dict[str, Any]:
        """Get portfolio details."""
        params = {
            "opt_fields": opt_fields or "name,owner.name,color,created_at,current_status_update.status,members.name"
        }
        result = self._request("GET", f"portfolios/{portfolio_gid}", params)
        return result.get("data", {})

    def get_portfolios(
        self,
        workspace: str = None,
        owner: str = "me",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """List portfolios in workspace."""
        params = {
            "workspace": self._get_workspace(workspace),
            "owner": owner,
            "opt_fields": "name,owner.name,color",
            "limit": str(limit),
        }
        result = self._request("GET", "portfolios", params)
        return result.get("data", [])

    def get_portfolio_items(self, portfolio_gid: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Get items (projects) in a portfolio."""
        params = {
            "opt_fields": "name,resource_type,owner.name,current_status.color,due_on",
            "limit": str(limit),
        }
        result = self._request("GET", f"portfolios/{portfolio_gid}/items", params)
        return result.get("data", [])

    # ========== Team Operations ==========

    def get_teams(self, organization: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """List teams in an organization/workspace."""
        ws = self._get_workspace(organization)
        params = {
            "opt_fields": "name,description,organization.name",
            "limit": str(limit),
        }
        result = self._request("GET", f"organizations/{ws}/teams", params)
        return result.get("data", [])

    def get_team(self, team_gid: str, opt_fields: str = None) -> Dict[str, Any]:
        """Get team details."""
        params = {
            "opt_fields": opt_fields or "name,description,organization.name,html_description"
        }
        result = self._request("GET", f"teams/{team_gid}", params)
        return result.get("data", {})

    def get_team_members(self, team_gid: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Get members of a team."""
        params = {
            "opt_fields": "name,email",
            "limit": str(limit),
        }
        result = self._request("GET", f"teams/{team_gid}/users", params)
        return result.get("data", [])

    # ========== Tag Operations ==========

    def get_tags(self, workspace: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        """List tags in workspace."""
        params = {
            "workspace": self._get_workspace(workspace),
            "opt_fields": "name,color,notes",
            "limit": str(limit),
        }
        result = self._request("GET", "tags", params)
        return result.get("data", [])

    def get_tag(self, tag_gid: str) -> Dict[str, Any]:
        """Get tag details."""
        params = {"opt_fields": "name,color,notes,followers.name"}
        result = self._request("GET", f"tags/{tag_gid}", params)
        return result.get("data", {})

    def create_tag(
        self,
        name: str,
        workspace: str = None,
        color: str = None,
        notes: str = None,
    ) -> Dict[str, Any]:
        """Create a new tag."""
        data = {
            "name": name,
            "workspace": self._get_workspace(workspace),
        }
        if color:
            data["color"] = color
        if notes:
            data["notes"] = notes

        result = self._request("POST", "tags", json_data={"data": data})
        return result.get("data", {})

    def update_tag(
        self,
        tag_gid: str,
        name: str = None,
        color: str = None,
        notes: str = None,
    ) -> Dict[str, Any]:
        """Update a tag."""
        data = {}
        if name is not None:
            data["name"] = name
        if color is not None:
            data["color"] = color
        if notes is not None:
            data["notes"] = notes

        if not data:
            raise ValueError("No updates provided")

        result = self._request("PUT", f"tags/{tag_gid}", json_data={"data": data})
        return result.get("data", {})

    def delete_tag(self, tag_gid: str) -> bool:
        """Delete a tag."""
        self._request("DELETE", f"tags/{tag_gid}")
        return True

    def add_tag_to_task(self, task_gid: str, tag_gid: str) -> Dict[str, Any]:
        """Add a tag to a task."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/addTag",
            json_data={"data": {"tag": tag_gid}},
        )
        return result.get("data", {})

    def remove_tag_from_task(self, task_gid: str, tag_gid: str) -> Dict[str, Any]:
        """Remove a tag from a task."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/removeTag",
            json_data={"data": {"tag": tag_gid}},
        )
        return result.get("data", {})

    def remove_from_project(self, task_gid: str, project_gid: str) -> Dict[str, Any]:
        """Remove a task from a project."""
        result = self._request(
            "POST",
            f"tasks/{task_gid}/removeProject",
            json_data={"data": {"project": project_gid}},
        )
        return result.get("data", {})

    # ========== Job Operations ==========

    def get_job(self, job_gid: str) -> Dict[str, Any]:
        """Get an asynchronous job (duplication, template instantiation, date rollup)."""
        result = self._request("GET", f"jobs/{job_gid}", {"opt_fields": JOB_FIELDS})
        return result.get("data", {})

    def wait_for_job(self, job: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        """Poll a job until it succeeds or fails, or until timeout seconds pass.

        Returns the latest job; check `status` ("succeeded", "failed", or still
        "in_progress"/"not_started" if the timeout was reached).
        """
        deadline = time.monotonic() + timeout
        while job.get("gid") and job.get("status") not in ("succeeded", "failed"):
            if time.monotonic() >= deadline:
                break
            time.sleep(JOB_POLL_INTERVAL)
            job = self.get_job(job["gid"])
        return job

    def _start_job(self, endpoint: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        result = self._request(
            "POST",
            endpoint,
            params={"opt_fields": JOB_FIELDS},
            json_data={"data": data} if data is not None else None,
        )
        return result.get("data", {})

    # ========== Duplication, Templates & Rollups ==========

    TASK_DUPLICATE_INCLUDE = (
        "assignee", "attachments", "dates", "dependencies", "followers",
        "notes", "parent", "projects", "subtasks", "tags",
    )
    PROJECT_DUPLICATE_INCLUDE = (
        "allocations", "forms", "members", "notes", "permissions", "task_assignee",
        "task_attachments", "task_dates", "task_dependencies", "task_followers",
        "task_notes", "task_projects", "task_subtasks", "task_tags", "task_templates",
        "task_type_default",
    )

    @staticmethod
    def _include(values: Optional[List[str]], allowed: tuple) -> Optional[str]:
        if not values:
            return None
        unknown = sorted(set(values) - set(allowed))
        if unknown:
            raise ValueError(f"Unknown include value(s) {unknown}; allowed: {', '.join(allowed)}")
        return ",".join(values)

    def duplicate_task(self, task_gid: str, name: str, include: Optional[List[str]] = None) -> Dict[str, Any]:
        """Start duplicating a task. Returns a job; the copy is its `new_task`.

        include: which parts to copy (see TASK_DUPLICATE_INCLUDE). Nothing but
        the name is copied when omitted.
        """
        data: Dict[str, Any] = {"name": name}
        joined = self._include(include, self.TASK_DUPLICATE_INCLUDE)
        if joined:
            data["include"] = joined
        return self._start_job(f"tasks/{task_gid}/duplicate", data)

    def get_task_templates(self, project_gid: str, limit: int = 50) -> List[Dict[str, Any]]:
        """List a project's task templates."""
        params = {"project": project_gid, "limit": str(limit), "opt_fields": "name,project.name"}
        return self._request("GET", "task_templates", params).get("data", [])

    def instantiate_task_template(self, task_template_gid: str, name: Optional[str] = None) -> Dict[str, Any]:
        """Start creating a task from a task template. Returns a job; the task is its `new_task`."""
        data = {"name": name} if name else {}
        return self._start_job(f"task_templates/{task_template_gid}/instantiateTask", data)

    def get_project_templates(
        self, team_gid: Optional[str] = None, workspace: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """List project templates in a team, or across the workspace.

        Organizations only allow listing by team, so without team_gid this
        walks the organization's teams until `limit` templates are found.
        """
        params = {"limit": str(limit), "opt_fields": "name,description,team.name"}
        if team_gid:
            params["team"] = team_gid
            return self._request("GET", "project_templates", params).get("data", [])
        try:
            return self._request(
                "GET", "project_templates", {**params, "workspace": self._get_workspace(workspace)}
            ).get("data", [])
        except AsanaAPIError as exc:
            if exc.status_code != 400 or "organization" not in str(exc).lower():
                raise
        templates: List[Dict[str, Any]] = []
        for team in self.get_teams(organization=workspace):
            if len(templates) >= limit:
                break
            params["team"] = team["gid"]
            templates.extend(self._request("GET", "project_templates", params).get("data", []))
        return templates[:limit]

    def get_project_template(self, project_template_gid: str) -> Dict[str, Any]:
        """Get a project template, including the dates and roles it asks for."""
        params = {
            "opt_fields": "name,description,team.name,requested_dates.name,requested_dates.description,"
                          "requested_roles.name"
        }
        return self._request("GET", f"project_templates/{project_template_gid}", params).get("data", {})

    def instantiate_project_template(
        self,
        project_template_gid: str,
        name: str,
        team: Optional[str] = None,
        privacy_setting: Optional[str] = None,
        requested_dates: Optional[Dict[str, str]] = None,
        requested_roles: Optional[Dict[str, str]] = None,
        is_strict: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Start creating a project from a template. Returns a job; the project is its `new_project`.

        requested_dates maps a template date GID to YYYY-MM-DD ("1" is the
        project start date, "2" the project due date). requested_roles maps a
        template role GID to "me", an email, or a user GID.
        """
        data: Dict[str, Any] = {"name": name}
        if team:
            data["team"] = team
        if privacy_setting:
            data["privacy_setting"] = privacy_setting
        if requested_dates:
            data["requested_dates"] = [{"gid": g, "value": v} for g, v in requested_dates.items()]
        if requested_roles:
            data["requested_roles"] = [{"gid": g, "value": v} for g, v in requested_roles.items()]
        if is_strict is not None:
            data["is_strict"] = is_strict
        return self._start_job(f"project_templates/{project_template_gid}/instantiateProject", data)

    def rollup_task_dates(self, task_gid: str) -> Dict[str, Any]:
        """Start stretching a task's dates to cover its subtasks' dates. Returns a job."""
        return self._start_job(f"tasks/{task_gid}/rollup")

    def rollup_project_dates(self, project_gid: str) -> Dict[str, Any]:
        """Start rolling subtask dates up into every parent task of a project. Returns a job."""
        return self._start_job(f"projects/{project_gid}/rollup")

    # ========== Project Write Operations ==========

    PROJECT_WRITE_FIELDS = (
        "name", "notes", "html_notes", "color", "default_view", "due_on", "start_on",
        "privacy_setting", "owner", "archived",
    )

    def create_project(
        self,
        name: str,
        team: Optional[str] = None,
        workspace: Optional[str] = None,
        **fields: Any,
    ) -> Dict[str, Any]:
        """Create a project. Organizations require `team`.

        Other fields: notes, html_notes, color, default_view (list, board,
        calendar, timeline), due_on, start_on, privacy_setting
        (public_to_workspace, private), owner.
        """
        data = self._project_fields(fields)
        data["name"] = name
        data["workspace"] = self._get_workspace(workspace)
        if team:
            data["team"] = team
        result = self._request(
            "POST", "projects", params={"opt_fields": PROJECT_FIELDS}, json_data={"data": data}
        )
        return result.get("data", {})

    def update_project(self, project_gid: str, **fields: Any) -> Dict[str, Any]:
        """Update a project. Fields: see PROJECT_WRITE_FIELDS (archived=True archives it)."""
        data = self._project_fields(fields)
        if not data:
            raise ValueError("No updates provided")
        result = self._request(
            "PUT", f"projects/{project_gid}", params={"opt_fields": PROJECT_FIELDS}, json_data={"data": data}
        )
        return result.get("data", {})

    def _project_fields(self, fields: Dict[str, Any]) -> Dict[str, Any]:
        unknown = sorted(set(fields) - set(self.PROJECT_WRITE_FIELDS))
        if unknown:
            raise ValueError(f"Unknown project field(s) {unknown}")
        return {k: v for k, v in fields.items() if v is not None}

    def duplicate_project(
        self,
        project_gid: str,
        name: str,
        include: Optional[List[str]] = None,
        team: Optional[str] = None,
        start_on: Optional[str] = None,
        due_on: Optional[str] = None,
        skip_weekends: bool = True,
    ) -> Dict[str, Any]:
        """Start duplicating a project. Returns a job; the copy is its `new_project`.

        Tasks, views and rules are always copied; `include` adds more (see
        PROJECT_DUPLICATE_INCLUDE). start_on or due_on (one of them) shifts
        task dates to the new schedule and needs "task_dates" in include.
        """
        if start_on and due_on:
            raise ValueError("Give start_on or due_on, not both")
        data: Dict[str, Any] = {"name": name}
        joined = self._include(include, self.PROJECT_DUPLICATE_INCLUDE)
        if joined:
            data["include"] = joined
        if team:
            data["team"] = team
        if start_on or due_on:
            if "task_dates" not in (include or []):
                raise ValueError('start_on/due_on need "task_dates" in include')
            schedule: Dict[str, Any] = {"should_skip_weekends": skip_weekends}
            if start_on:
                schedule["start_on"] = start_on
            if due_on:
                schedule["due_on"] = due_on
            data["schedule_dates"] = schedule
        return self._start_job(f"projects/{project_gid}/duplicate", data)

    def _project_people(self, project_gid: str, action: str, field: str, users: List[str]) -> Dict[str, Any]:
        if not users:
            raise ValueError(f"{field} must be a non-empty list")
        result = self._request(
            "POST",
            f"projects/{project_gid}/{action}",
            params={"opt_fields": "name,followers.name,members.name"},
            # removeMembers rejects "me", so always send real user GIDs.
            json_data={"data": {field: ",".join(self._user_gid(u) for u in users)}},
        )
        return result.get("data", {})

    def add_project_followers(self, project_gid: str, followers: List[str]) -> Dict[str, Any]:
        """Add project followers ("me", email, or user GID); they also become members."""
        return self._project_people(project_gid, "addFollowers", "followers", followers)

    def remove_project_followers(self, project_gid: str, followers: List[str]) -> Dict[str, Any]:
        """Remove project followers; they stay members."""
        return self._project_people(project_gid, "removeFollowers", "followers", followers)

    def add_project_members(self, project_gid: str, members: List[str]) -> Dict[str, Any]:
        """Add project members ("me", email, or user GID)."""
        return self._project_people(project_gid, "addMembers", "members", members)

    def remove_project_members(self, project_gid: str, members: List[str]) -> Dict[str, Any]:
        """Remove project members."""
        return self._project_people(project_gid, "removeMembers", "members", members)

    PROJECT_SEARCH_SORTS = ("modified_at", "created_at", "completed_at", "due_date", "relevance")

    def search_projects(
        self,
        text: Optional[str] = None,
        completed: Optional[bool] = None,
        team: Optional[str] = None,
        owner: Optional[str] = None,
        member: Optional[str] = None,
        portfolio: Optional[str] = None,
        due_before: Optional[str] = None,
        due_after: Optional[str] = None,
        sort_by: str = "modified_at",
        sort_ascending: bool = False,
        limit: int = 50,
        workspace: Optional[str] = None,
        extra_params: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """Search projects by name and filters (premium workspaces only).

        Results lag writes by up to a minute and have no offset paging; page by
        sorting on created_at and passing extra_params={"created_at.before": ...}.
        extra_params takes any other documented filter (custom_fields.<gid>.value,
        members.not, created_on.after, ...).
        """
        if sort_by not in self.PROJECT_SEARCH_SORTS:
            raise ValueError(f"sort_by must be one of {', '.join(self.PROJECT_SEARCH_SORTS)}")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        params: Dict[str, str] = {
            "sort_by": sort_by,
            "sort_ascending": str(sort_ascending).lower(),
            "limit": str(limit),
            "opt_fields": PROJECT_FIELDS,
        }
        optional = {
            "text": text,
            "teams.any": team,
            "owner.any": owner,
            "members.any": member,
            "portfolios.any": portfolio,
            "due_on.before": due_before,
            "due_on.after": due_after,
        }
        params.update({k: v for k, v in optional.items() if v})
        if completed is not None:
            params["completed"] = str(completed).lower()
        params.update(extra_params or {})
        endpoint = f"workspaces/{self._get_workspace(workspace)}/projects/search"
        return self._request("GET", endpoint, params).get("data", [])

    def get_task_projects(self, task_gid: str, include_inherited: bool = True) -> List[Dict[str, Any]]:
        """Projects a task is in; for a subtask, optionally those inherited from its ancestors."""
        params = {"opt_fields": "name", "include_inherited_projects": str(include_inherited).lower()}
        return self._request("GET", f"tasks/{task_gid}/projects", params).get("data", [])

    # ========== Story Editing, Likes & Reactions ==========

    def get_story(self, story_gid: str) -> Dict[str, Any]:
        """Get one story (comment) with its pin state, likes and reaction summary."""
        return self._request("GET", f"stories/{story_gid}", {"opt_fields": STORY_FIELDS}).get("data", {})

    def update_story(
        self,
        story_gid: str,
        text: Optional[str] = None,
        html_text: Optional[str] = None,
        is_pinned: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Edit a comment's text (author only) and/or pin or unpin it."""
        if text and html_text:
            raise ValueError("Give text or html_text, not both")
        data: Dict[str, Any] = {}
        if html_text:
            data["html_text"] = html_text
        elif text:
            data["text"] = text
        if is_pinned is not None:
            data["is_pinned"] = is_pinned
        if not data:
            raise ValueError("No updates provided")
        result = self._request(
            "PUT", f"stories/{story_gid}", params={"opt_fields": STORY_FIELDS}, json_data={"data": data}
        )
        return result.get("data", {})

    def set_task_liked(self, task_gid: str, liked: bool = True) -> Dict[str, Any]:
        """Like or unlike a task as the current user.

        Asana's API cannot like a comment or add emoji reactions; those are read-only.
        """
        result = self._request(
            "PUT",
            f"tasks/{task_gid}",
            params={"opt_fields": "name,liked,num_likes"},
            json_data={"data": {"liked": liked}},
        )
        return result.get("data", {})

    def get_reactions(self, target_gid: str, emoji_base: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Who reacted with one emoji on a story or status update.

        Use get_story's `reaction_summary` to see which emoji are present.
        """
        params = {
            "target": target_gid,
            "emoji_base": emoji_base,
            "limit": str(limit),
            "opt_fields": "emoji,user.name",
        }
        return self._request("GET", "reactions", params).get("data", [])

    # ========== Out of Office Operations ==========

    def _user_gid(self, user: str) -> str:
        if user != "me":
            return user
        return self._request("GET", "users/me", {"opt_fields": "gid"})["data"]["gid"]

    def get_ooo_entries(
        self,
        user: str = "me",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 50,
        workspace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """A user's out-of-office entries, optionally only those overlapping a date range."""
        params = {
            "user": self._user_gid(user),
            "workspace": self._get_workspace(workspace),
            "limit": str(limit),
            "opt_fields": "start_date,end_date,user.name,created_by.name",
        }
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date
        return self._request("GET", "ooo_entries", params).get("data", [])

    def create_ooo_entry(
        self, start_date: str, end_date: str, user: str = "me", workspace: Optional[str] = None
    ) -> Dict[str, Any]:
        """Mark a user out of office from start_date through end_date (YYYY-MM-DD).

        Asana rejects an entry that overlaps another for the same user.
        """
        data = {
            "user": self._user_gid(user),
            "workspace": self._get_workspace(workspace),
            "start_date": start_date,
            "end_date": end_date,
        }
        return self._request("POST", "ooo_entries", json_data={"data": data}).get("data", {})

    def update_ooo_entry(
        self, ooo_entry_gid: str, start_date: Optional[str] = None, end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Change the dates of an out-of-office entry."""
        data = {k: v for k, v in (("start_date", start_date), ("end_date", end_date)) if v}
        if not data:
            raise ValueError("No updates provided")
        return self._request("PUT", f"ooo_entries/{ooo_entry_gid}", json_data={"data": data}).get("data", {})

    def delete_ooo_entry(self, ooo_entry_gid: str) -> bool:
        """Delete an out-of-office entry."""
        self._request("DELETE", f"ooo_entries/{ooo_entry_gid}")
        return True

    # ========== Follower Operations ==========

    def add_followers(self, task_gid: str, followers: List[str]) -> Dict[str, Any]:
        """Add followers to a task. Each follower is "me", an email, or a user GID."""
        if not followers:
            raise ValueError("followers must be a non-empty list")
        result = self._request(
            "POST",
            f"tasks/{task_gid}/addFollowers",
            json_data={"data": {"followers": followers}},
        )
        return result.get("data", {})

    def remove_followers(self, task_gid: str, followers: List[str]) -> Dict[str, Any]:
        """Remove followers from a task. Each follower is "me", an email, or a user GID.

        Users who aren't following are ignored. Returns the updated task.
        """
        if not followers:
            raise ValueError("followers must be a non-empty list")
        result = self._request(
            "POST",
            f"tasks/{task_gid}/removeFollowers",
            json_data={"data": {"followers": followers}},
        )
        return result.get("data", {})

    # ========== Inbox Notification Operations ==========

    def get_notifications(
        self,
        user: str = "me",
        workspace: str = None,
        limit: int = 50,
        offset: str = None,
        opt_fields: str = None,
    ) -> Dict[str, Any]:
        """List a user's unarchived Inbox notifications, newest first.

        Asana's API only exposes the active (unarchived) Inbox. Returns
        {"notifications": [...], "next_offset": str | None}.
        """
        if not 1 <= limit <= NOTIFICATION_PAGE_MAX:
            raise ValueError(f"limit must be between 1 and {NOTIFICATION_PAGE_MAX}")
        params = {
            "workspace": self._get_workspace(workspace),
            "limit": str(limit),
            "opt_fields": opt_fields or NOTIFICATION_FIELDS,
        }
        if offset:
            params["offset"] = offset
        result = self._request("GET", f"users/{user}/notifications", params)
        next_page = result.get("next_page") or {}
        return {"notifications": result.get("data", []), "next_offset": next_page.get("offset")}

    def mark_notifications_read(
        self, notification_gids: List[str], user: str = "me", workspace: str = None
    ) -> List[str]:
        """Mark Inbox notifications read. Returns the GIDs Asana could not update."""
        return self._mark_notifications("markRead", notification_gids, user, workspace)

    def mark_notifications_unread(
        self, notification_gids: List[str], user: str = "me", workspace: str = None
    ) -> List[str]:
        """Mark notifications unread; archived ones also return to the top of the Inbox.

        Returns the GIDs Asana could not update.
        """
        return self._mark_notifications("markUnread", notification_gids, user, workspace)

    def _mark_notifications(
        self, action: str, notification_gids: List[str], user: str, workspace: str
    ) -> List[str]:
        gids = list(dict.fromkeys(notification_gids or []))
        if not gids:
            raise ValueError("notification_gids must be a non-empty list")
        workspace_gid = self._get_workspace(workspace)
        failed: List[str] = []
        for start in range(0, len(gids), NOTIFICATION_MARK_BATCH):
            batch = gids[start:start + NOTIFICATION_MARK_BATCH]
            result = self._request(
                "POST",
                f"users/{user}/notifications/{action}",
                params={"opt_fields": "failed_gids"},
                json_data={"data": {"workspace": workspace_gid, "notification_gids": batch}},
            )
            failed.extend((result.get("data") or {}).get("failed_gids") or [])
        return failed

    # ========== Status Update Operations ==========

    def create_status_update(
        self,
        parent_gid: str,
        title: str,
        text: str,
        status_type: str = "on_track",
    ) -> Dict[str, Any]:
        """
        Create a status update for a project or goal.

        Args:
            parent_gid: Project or goal GID.
            title: Status update title.
            text: Status update body (plain text).
            status_type: on_track, at_risk, off_track, on_hold, complete,
                         achieved, partial, missed, dropped.
        """
        result = self._request(
            "POST",
            "status_updates",
            json_data={"data": {
                "parent": parent_gid,
                "title": title,
                "text": text,
                "status_type": status_type,
            }},
        )
        return result.get("data", {})

    def delete_status_update(self, status_update_gid: str) -> bool:
        """Delete a status update."""
        self._request("DELETE", f"status_updates/{status_update_gid}")
        return True

    def get_status_updates(self, parent_gid: str, limit: int = 5) -> List[Dict[str, Any]]:
        """List status updates for a project or goal."""
        result = self._request(
            "GET",
            "status_updates",
            params={
                "parent": parent_gid,
                "opt_fields": "title,text,status_type,created_at,created_by.name",
                "limit": str(limit),
            },
        )
        return result.get("data", [])

    # ========== Goal Operations ==========

    def get_goals(
        self,
        workspace: Optional[str] = None,
        team_gid: Optional[str] = None,
        time_period_gid: Optional[str] = None,
        opt_fields: str = GOAL_FIELDS,
    ) -> List[Dict[str, Any]]:
        """Every goal in the workspace, following all pages."""
        params = {"workspace": self._get_workspace(workspace), "opt_fields": opt_fields}
        if team_gid:
            params["team"] = team_gid
        if time_period_gid:
            params["time_periods"] = time_period_gid
        return self._get_all("goals", params)

    def get_goal(self, goal_gid: str, opt_fields: str = GOAL_DETAIL_FIELDS) -> Dict[str, Any]:
        """Get one goal."""
        return self._request("GET", f"goals/{goal_gid}", {"opt_fields": opt_fields}).get("data", {})

    def create_goal(self, name: str, workspace: Optional[str] = None, **fields) -> Dict[str, Any]:
        """Create a goal. Extra fields (owner, due_on, notes, ...) are sent as given."""
        data = {"name": name, "workspace": self._get_workspace(workspace), **fields}
        result = self._request("POST", "goals", {"opt_fields": GOAL_FIELDS}, json_data={"data": data})
        return result.get("data", {})

    def update_goal(self, goal_gid: str, **fields) -> Dict[str, Any]:
        """Update a goal's fields."""
        return self._request("PUT", f"goals/{goal_gid}", json_data={"data": fields}).get("data", {})

    def update_goal_metric(self, goal_gid: str, current_number_value: float) -> Dict[str, Any]:
        """Set the current value of a goal's metric."""
        result = self._request(
            "POST",
            f"goals/{goal_gid}/setMetricCurrentValue",
            json_data={"data": {"current_number_value": current_number_value}},
        )
        return result.get("data", {})

    def get_goal_links(
        self,
        goal_gid: str,
        resource_subtype: str = "supporting_work",
        opt_fields: str = GOAL_LINK_FIELDS,
    ) -> List[Dict[str, Any]]:
        """Relationships supporting a goal: "supporting_work" (tasks, projects, portfolios) or "subgoal"."""
        return self._get_all(
            "goal_relationships",
            {"supported_goal": goal_gid, "resource_subtype": resource_subtype, "opt_fields": opt_fields},
        )

    def add_goal_link(self, goal_gid: str, supporting_gid: str) -> Dict[str, Any]:
        """Link a task (or project, portfolio, goal) to a goal as supporting work."""
        result = self._request(
            "POST",
            f"goals/{goal_gid}/addSupportingRelationship",
            json_data={"data": {"supporting_resource": supporting_gid}},
        )
        return result.get("data", {})

    def remove_goal_link(self, goal_gid: str, supporting_gid: str) -> bool:
        """Remove a supporting link from a goal. Neither item is deleted."""
        self._request(
            "POST",
            f"goals/{goal_gid}/removeSupportingRelationship",
            json_data={"data": {"supporting_resource": supporting_gid}},
        )
        return True

    # ========== Section Operations (CRUD) ==========

    def create_section(self, project_gid: str, name: str, insert_before: str = None, insert_after: str = None) -> Dict[str, Any]:
        """Create a section in a project."""
        data = {"name": name}
        if insert_before:
            data["insert_before"] = insert_before
        if insert_after:
            data["insert_after"] = insert_after

        result = self._request(
            "POST",
            f"projects/{project_gid}/sections",
            json_data={"data": data},
        )
        return result.get("data", {})

    def update_section(self, section_gid: str, name: str) -> Dict[str, Any]:
        """Update a section's name."""
        result = self._request(
            "PUT",
            f"sections/{section_gid}",
            json_data={"data": {"name": name}},
        )
        return result.get("data", {})

    def delete_section(self, section_gid: str) -> bool:
        """Delete a section."""
        self._request("DELETE", f"sections/{section_gid}")
        return True

    def move_section(self, project_gid: str, section_gid: str, before_section: str = None, after_section: str = None) -> Dict[str, Any]:
        """Move/reorder a section within a project."""
        data = {"section": section_gid}
        if before_section:
            data["before_section"] = before_section
        if after_section:
            data["after_section"] = after_section

        result = self._request(
            "POST",
            f"projects/{project_gid}/sections/insert",
            json_data={"data": data},
        )
        return result.get("data", {})

    def move_task_to_section(
        self,
        task_gid: str,
        section_gid: str,
        insert_before: str = None,
        insert_after: str = None,
    ) -> Dict[str, Any]:
        """
        Move a task to a section (removes from other sections in the project).

        Args:
            task_gid: The task to move.
            section_gid: The destination section.
            insert_before: Position before this task in section (optional).
            insert_after: Position after this task in section (optional).

        Returns:
            Empty data dict on success.
        """
        data = {"task": task_gid}
        if insert_before:
            data["insert_before"] = insert_before
        elif insert_after:
            data["insert_after"] = insert_after

        result = self._request(
            "POST",
            f"sections/{section_gid}/addTask",
            json_data={"data": data},
        )
        return result.get("data", {})

    # ========== Batch ==========

    def batch_get(self, paths: List[str], fields: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """GET many paths through POST /batch, 10 per call. Returns one result per path, in order.

        Each result is {"status_code", "body"}; a 403 or 404 on one path comes
        back as that path's result, not an exception. Every action still counts
        against the rate limit.
        """
        results: List[Dict[str, Any]] = []
        for start in range(0, len(paths), BATCH_MAX_ACTIONS):
            actions = []
            for path in paths[start:start + BATCH_MAX_ACTIONS]:
                action: Dict[str, Any] = {"method": "get", "relative_path": path}
                if fields:
                    action["options"] = {"fields": fields}
                actions.append(action)
            results.extend(self._request("POST", "batch", json_data={"data": {"actions": actions}}).get("data", []))
        return results

    # ========== Table & Record Operations ==========
    #
    # Records are their own object type (resource_type "record"): task endpoints
    # and task search never return them. A table's columns are workspace-global
    # custom fields attached through custom field settings.

    def _get_all(self, endpoint: str, params: Optional[Dict[str, Any]] = None, page_size: int = 100) -> List[Dict[str, Any]]:
        """GET every page of an offset-paginated list endpoint."""
        params = dict(params or {})
        params["limit"] = str(page_size)
        items: List[Dict[str, Any]] = []
        while True:
            result = self._request("GET", endpoint, params)
            items.extend(result.get("data", []))
            offset = (result.get("next_page") or {}).get("offset")
            if not offset:
                return items
            params["offset"] = offset

    def get_tables(self, workspace: Optional[str] = None) -> List[Dict[str, Any]]:
        """All tables in the workspace."""
        return self._get_all(
            f"workspaces/{self._get_workspace(workspace)}/tables",
            {"opt_fields": TABLE_FIELDS},
        )

    def get_table(self, table_gid: str) -> Dict[str, Any]:
        """A table plus its columns under "columns" (custom field dicts with enum options).

        GET /tables/{gid} leaves custom_field_settings empty, so the columns come
        from the table's custom_field_settings endpoint.
        """
        table = self._request("GET", f"tables/{table_gid}", {"opt_fields": TABLE_FIELDS}).get("data", {})
        table["columns"] = self.get_table_columns(table_gid)
        return table

    def get_table_columns(self, table_gid: str) -> List[Dict[str, Any]]:
        """The table's columns: custom fields with name, type and enum options."""
        settings = self._get_all(
            f"tables/{table_gid}/custom_field_settings", {"opt_fields": TABLE_COLUMN_FIELDS}
        )
        return [s.get("custom_field", {}) for s in settings]

    def create_table(self, name: str, workspace: Optional[str] = None) -> Dict[str, Any]:
        """Create an empty table. Add columns with add_table_column."""
        data = {"name": name, "workspace": self._get_workspace(workspace)}
        return self._request("POST", "tables", json_data={"data": data}).get("data", {})

    def delete_table(self, table_gid: str) -> bool:
        """Delete a table and its records. Its columns stay in the workspace."""
        self._request("DELETE", f"tables/{table_gid}")
        return True

    def add_table_column(
        self,
        table_gid: str,
        name: Optional[str] = None,
        field_type: str = "text",
        options: Optional[List[str]] = None,
        precision: Optional[int] = None,
        custom_field: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add a column to a table and return its custom field.

        Pass custom_field to reuse an existing workspace-global field; otherwise a
        new global field named `name` of `field_type` is created inline. Tables
        only take global fields (Asana returns 403 for others). Number columns
        default to precision 0. Creating a field needs a paid seat (402 for
        free/guest users); attaching an existing one doesn't.
        """
        if custom_field:
            field: Any = custom_field
        else:
            if not name:
                raise ValueError("name is required when not reusing a custom field")
            if field_type not in COLUMN_TYPES:
                raise ValueError(f"field_type must be one of {', '.join(COLUMN_TYPES)}")
            field = {"name": name, "resource_subtype": field_type}
            if field_type in ("enum", "multi_enum"):
                if not options:
                    raise ValueError(f"{field_type} columns need at least one option")
                field["enum_options"] = [{"name": o} for o in options]
            elif options:
                raise ValueError("options only apply to enum and multi_enum columns")
            if precision is not None and field_type != "number":
                raise ValueError("precision only applies to number columns")
            if field_type == "number":
                # Asana rejects a new number field without precision (400).
                field["precision"] = 0 if precision is None else precision
        try:
            result = self._request(
                "POST",
                f"tables/{table_gid}/addCustomFieldSetting",
                json_data={"data": {"custom_field": field}},
            )
        except AsanaAPIError as e:
            if e.status_code == 402 and not custom_field:
                raise AsanaAPIError(
                    f"{e} (free/guest seats can't create fields; have a paid member create it, "
                    "or attach an existing field with --custom-field)",
                    402,
                ) from e
            raise
        return result.get("data", {}).get("custom_field", {})

    def get_records(
        self, table_gid: str, modified_since: Optional[str] = None, opt_fields: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Every record in a table (all pages), with column values."""
        params = {"opt_fields": opt_fields or RECORD_FIELDS}
        if modified_since:
            params["modified_since"] = modified_since
        return self._get_all(f"tables/{table_gid}/records", params)

    def get_record(self, record_gid: str) -> Dict[str, Any]:
        """A record with its table, column values and permalink."""
        return self._request("GET", f"records/{record_gid}", {"opt_fields": RECORD_DETAIL_FIELDS}).get("data", {})

    def create_record(
        self,
        table_gid: str,
        name: str,
        custom_fields: Optional[Dict[str, Any]] = None,
        unique_fingerprint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a record. custom_fields maps field GID to an API value (see resolve_record_fields).

        A unique_fingerprint already used in the table raises AsanaAPIError 409.
        """
        data: Dict[str, Any] = {"name": name, "table": table_gid}
        if custom_fields:
            data["custom_fields"] = custom_fields
        if unique_fingerprint:
            data["unique_fingerprint"] = unique_fingerprint
        result = self._request("POST", "records", {"opt_fields": RECORD_DETAIL_FIELDS}, json_data={"data": data})
        return self._with_permalink(result.get("data", {}))

    def update_record(
        self, record_gid: str, name: Optional[str] = None, custom_fields: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Change a record's name and/or column values. A record can't move tables."""
        data: Dict[str, Any] = {}
        if name:
            data["name"] = name
        if custom_fields:
            data["custom_fields"] = custom_fields
        if not data:
            raise ValueError("No updates provided")
        result = self._request(
            "PUT", f"records/{record_gid}", {"opt_fields": RECORD_DETAIL_FIELDS}, json_data={"data": data}
        )
        return self._with_permalink(result.get("data", {}))

    @staticmethod
    def _with_permalink(record: Dict[str, Any]) -> Dict[str, Any]:
        """Fill permalink_url, which Asana omits from record write responses."""
        workspace_gid = (record.get("workspace") or {}).get("gid")
        if not record.get("permalink_url") and workspace_gid and record.get("gid"):
            record["permalink_url"] = f"https://app.asana.com/1/{workspace_gid}/record/{record['gid']}"
        return record

    def delete_record(self, record_gid: str) -> bool:
        """Delete a record."""
        self._request("DELETE", f"records/{record_gid}")
        return True

    def search_records(
        self,
        text: Optional[str] = None,
        tables: Optional[List[str]] = None,
        limit: int = 100,
        workspace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Search records across the workspace's tables (Premium; one page, at most 100).

        Asana needs at least one filter and indexes writes 10-60s late; use
        get_records for read-your-writes.
        """
        if not text and not tables:
            raise ValueError("Provide text and/or tables: Asana requires at least one search filter")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        params = {"opt_fields": RECORD_FIELDS + ",table.name", "limit": str(limit)}
        if text:
            params["text"] = text
        if tables:
            params["tables.any"] = ",".join(tables)
        endpoint = f"workspaces/{self._get_workspace(workspace)}/records/search"
        return self._request("GET", endpoint, params).get("data", [])

    def get_record_stories(self, record_gid: str) -> List[Dict[str, Any]]:
        """All stories (comments and activity) on a record, oldest first."""
        return self._get_all(f"records/{record_gid}/stories", {"opt_fields": STORY_FIELDS})

    def add_record_comment(self, record_gid: str, text: str) -> Dict[str, Any]:
        """Comment on a record."""
        result = self._request("POST", f"records/{record_gid}/stories", json_data={"data": {"text": text}})
        return result.get("data", {})

    @staticmethod
    def find_column(columns: List[Dict[str, Any]], key: str) -> Dict[str, Any]:
        """The column whose name (exact, then case-insensitive) or GID is `key`."""
        for match in (
            lambda c: c.get("name") == key,
            lambda c: (c.get("name") or "").lower() == key.lower(),
            lambda c: c.get("gid") == key,
        ):
            found = [c for c in columns if match(c)]
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                raise ValueError(f"Column name {key!r} is ambiguous; use its GID")
        names = ", ".join(repr(c.get("name")) for c in columns) or "none"
        raise ValueError(f"No column {key!r} on this table. Columns: {names}")

    @classmethod
    def resolve_record_fields(cls, columns: List[Dict[str, Any]], values: Dict[str, Any]) -> Dict[str, Any]:
        """Turn {column name or GID: value} into the {field GID: API value} Asana expects.

        Enum options resolve by name (case-insensitive) or GID; multi_enum and
        people take lists or comma-separated strings; dates take YYYY-MM-DD.
        An empty string or None clears the value. Non-string values pass
        through, so JSON input can already be in API form.
        """
        resolved: Dict[str, Any] = {}
        for key, value in values.items():
            column = cls.find_column(columns, key)
            resolved[column["gid"]] = cls._column_value(column, value)
        return resolved

    @classmethod
    def _column_value(cls, column: Dict[str, Any], value: Any) -> Any:
        if value is None or value == "":
            return None
        kind = column.get("resource_subtype") or column.get("type")
        if kind == "number":
            if isinstance(value, (int, float)):
                return value
            try:
                number = float(value)
            except ValueError:
                raise ValueError(f"{column.get('name')}: {value!r} is not a number")
            return int(number) if number.is_integer() else number
        if kind == "enum":
            return cls._enum_option(column, value) if isinstance(value, str) else value
        if kind == "multi_enum":
            return [cls._enum_option(column, v) for v in cls._as_list(value)]
        if kind == "people":
            return cls._as_list(value)
        if kind == "date":
            return {"date": value} if isinstance(value, str) else value
        return value

    @staticmethod
    def _as_list(value: Any) -> List[Any]:
        if isinstance(value, list):
            return value
        return [v.strip() for v in str(value).split(",") if v.strip()]

    @staticmethod
    def _enum_option(column: Dict[str, Any], value: str) -> str:
        options = column.get("enum_options") or []
        for option in options:
            if option.get("gid") == value or (option.get("name") or "").lower() == value.lower():
                return option["gid"]
        names = ", ".join(repr(o.get("name")) for o in options if o.get("enabled", True))
        raise ValueError(f"{column.get('name')}: no option {value!r}. Options: {names}")

    @staticmethod
    def record_values(record: Dict[str, Any]) -> Dict[str, Any]:
        """{column name: display value} for a record; all-day dates as YYYY-MM-DD."""
        values = {}
        for f in record.get("custom_fields") or []:
            date_value = f.get("date_value") or {}
            if date_value.get("date") and not date_value.get("date_time"):
                values[f.get("name")] = date_value["date"]
            else:
                values[f.get("name")] = display_with_links(f)
        return values

    def upsert_record(
        self,
        table_gid: str,
        name: str,
        values: Dict[str, Any],
        key: str,
        fingerprint: Optional[str] = None,
        columns: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """Create a record, or update the one already holding the same key.

        `key` is the column that identifies the object (e.g. "Domain"), or "name"
        for the record name. The key's value is sent as the record's
        unique_fingerprint (or `fingerprint`, if given), so Asana refuses a
        duplicate with 409. The 409 carries no GID and the fingerprint can't be
        read back, so the existing record is found by scanning the table for the
        key value. Returns ("created" | "updated", record).
        """
        columns = columns if columns is not None else self.get_table_columns(table_gid)
        key_value = name if key.lower() == "name" else self._key_value(columns, values, key)
        fields = self.resolve_record_fields(columns, values)
        try:
            record = self.create_record(table_gid, name, fields, unique_fingerprint=fingerprint or str(key_value))
            return "created", record
        except AsanaAPIError as e:
            if e.status_code != 409:
                raise
        existing = self.find_record(table_gid, key, key_value, columns)
        if not existing:
            raise AsanaError(
                f"A record in table {table_gid} already has fingerprint {fingerprint or key_value!r}, "
                f"but none has {key} = {key_value!r} (its {key} was probably edited). Update it by GID."
            )
        return "updated", self.update_record(existing["gid"], name=name, custom_fields=fields or None)

    def find_record(
        self, table_gid: str, key: str, value: Any, columns: Optional[List[Dict[str, Any]]] = None
    ) -> Optional[Dict[str, Any]]:
        """The first record whose `key` column (or "name") displays `value`."""
        index = self.index_records(table_gid, key, columns)
        return index.get(self._normalize_key(value))

    def index_records(
        self, table_gid: str, key: str, columns: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Dict[str, Any]]:
        """{normalized key value: record} for every record in the table."""
        if key.lower() == "name":
            column_gid = None
        else:
            columns = columns if columns is not None else self.get_table_columns(table_gid)
            column_gid = self.find_column(columns, key)["gid"]
        index: Dict[str, Dict[str, Any]] = {}
        for record in self.get_records(table_gid, opt_fields="name,custom_fields.display_value"):
            if column_gid is None:
                value = record.get("name")
            else:
                value = next(
                    (f.get("display_value") for f in record.get("custom_fields") or [] if f.get("gid") == column_gid),
                    None,
                )
            if value not in (None, ""):
                index.setdefault(self._normalize_key(value), record)
        return index

    @staticmethod
    def _normalize_key(value: Any) -> str:
        return str(value).strip().lower()

    def _key_value(self, columns: List[Dict[str, Any]], values: Dict[str, Any], key: str) -> Any:
        column = self.find_column(columns, key)
        for k, v in values.items():
            if k == column["gid"] or self.find_column(columns, k)["gid"] == column["gid"]:
                if v in (None, ""):
                    break
                return v
        raise ValueError(f"Upsert needs a value for the key column {column.get('name')!r}")


# ========== CLI ==========

def format_count(count: int, limit: int, label: str = "tasks") -> str:
    """Format result count with limit-reached indicator."""
    if count >= limit:
        return f"\n({count} {label} shown, more exist - use -l to increase limit)"
    return f"\n({count} {label})"


def format_task(task: dict, verbose: bool = False) -> str:
    """Format task for display."""
    status = "✓" if task.get("completed") else " "
    start = task.get("start_on") or ""
    due = task.get("due_on") or "-"
    date_str = f"{start}..{due}" if start else due
    name = task.get("name", "Untitled")
    assignee = (task.get("assignee") or {}).get("name", "-")

    line = f"[{status}] {date_str:<25} {assignee:<15} {name}"

    if verbose:
        gid = task.get("gid", "")
        line = f"{gid:<20} {line}"

    return line


def _resolve_links(client: AsanaClient, objects: List[dict], enabled: bool) -> None:
    """Name the Asana URLs in each object's custom field values (adds "links" to those fields)."""
    if enabled and objects:
        annotate_objects(objects, LinkResolver(client))


def _story_text(story: dict) -> str:
    """A story's text with linked objects and @-mentions by name (plain text drops them to URLs)."""
    if story.get("html_text"):
        return asana_html_to_markdown(story["html_text"])
    return story.get("text", "")


def _print_linked_fields(obj: dict, indent: str = "    ") -> None:
    for field in obj.get("custom_fields") or []:
        if field.get("links"):
            print(f"{indent}{field.get('name')}: {display_with_links(field)}")


def cmd_workspaces(client: AsanaClient, args):
    """List workspaces."""
    workspaces = client.list_workspaces()
    if args.json:
        print(json.dumps(workspaces, indent=2))
        return

    if args.verbose:
        print(f"{'GID':<20} {'Name':<40} {'Organization'}")
        print("-" * 70)
        for ws in workspaces:
            org = "Yes" if ws.get("is_organization") else "No"
            print(f"{ws['gid']:<20} {ws['name']:<40} {org}")
    else:
        for ws in workspaces:
            print(ws["name"])


def cmd_projects(client: AsanaClient, args):
    """List projects."""
    projects = client.get_projects(archived=args.archived, limit=args.limit)
    if args.json:
        print(json.dumps(projects, indent=2))
        return

    if args.verbose:
        print(f"{'GID':<20} {'Due':<12} {'Project Name'}")
        print("-" * 60)
        for p in projects:
            due = p.get("due_on") or "-"
            print(f"{p['gid']:<20} {due:<12} {p['name']}")
    else:
        for p in projects:
            due = p.get("due_on") or "-"
            print(f"{due:<12} {p['name']}")


def cmd_task(client: AsanaClient, args):
    """Get task details."""
    task = client.get_task(args.task_gid)
    _resolve_links(client, [task], not getattr(args, "no_resolve_links", False))
    if args.json:
        print(json.dumps(task, indent=2))
        return

    print(f"Task: {task.get('name')}")
    print(f"GID: {args.task_gid}")
    print(f"URL: https://app.asana.com/0/0/{args.task_gid}")
    print(f"Completed: {'Yes' if task.get('completed') else 'No'}")
    if task.get("start_on"):
        print(f"Start: {task.get('start_on')}")
    print(f"Due: {task.get('due_on') or 'None'}")
    print(f"Assignee: {(task.get('assignee') or {}).get('name', 'Unassigned')}")

    recurrence = task.get("recurrence") or {}
    if recurrence.get("type") and recurrence["type"] != "never":
        rec_data = recurrence.get("data") or {}
        # Strip server-injected original_due_date for readability; keep on -v.
        if not args.verbose:
            rec_data = {k: v for k, v in rec_data.items() if k != "original_due_date"}
        suffix = f" {rec_data}" if rec_data else ""
        print(f"Recurrence: {recurrence['type']}{suffix}")

    projects = task.get("projects", [])
    if projects:
        print(f"Projects: {', '.join(p['name'] for p in projects)}")

    fields = [f for f in task.get("custom_fields") or [] if f.get("display_value") not in (None, "")]
    if fields:
        print("Fields:")
        for f in fields:
            print(f"  {f.get('name')}: {display_with_links(f)}")

    num_subtasks = task.get("num_subtasks", 0)
    if getattr(args, "subtasks", False) and num_subtasks > 0:
        subtasks = client.get_subtasks(args.task_gid)
        print(f"\nSubtasks ({num_subtasks}):")
        for st in subtasks:
            print(f"  {format_task(st, verbose=args.verbose)}")
    elif num_subtasks > 0:
        print(f"Subtasks: {num_subtasks} (use --subtasks to list)")

    if getattr(args, "markdown", True) and not getattr(args, "plain", False) and task.get("html_notes"):
        notes = asana_html_to_markdown(task["html_notes"])
    else:
        notes = task.get("notes")
    if notes:
        print(f"\nDescription:\n{notes}")


def cmd_tasks(client: AsanaClient, args):
    """List tasks."""
    # project + assignee: delegate to search API (GET /tasks doesn't support both)
    if args.assignee and (args.project or args.section):
        tasks = client.search_tasks(
            assignee=args.assignee,
            projects=args.project,
            completed=False if args.incomplete else None,
            limit=args.limit,
        )
    else:
        tasks = client.get_tasks(
            project=args.project,
            section=args.section,
            assignee=args.assignee,
            completed=False if args.incomplete else None,
            limit=args.limit,
        )
    _resolve_links(client, tasks, getattr(args, "resolve_links", False))

    if args.json:
        print(json.dumps(tasks, indent=2))
        return

    for task in tasks:
        print(format_task(task, verbose=args.verbose))
        _print_linked_fields(task)
    print(format_count(len(tasks), args.limit))


def cmd_search(client: AsanaClient, args):
    """Search tasks."""
    # Support both positional query and -t/--text flag
    text = args.text or args.query

    custom_fields = None
    if args.custom_field:
        custom_fields = {field_gid: value_gid for field_gid, value_gid in args.custom_field}

    tasks = client.search_tasks(
        text=text,
        workspace=args.workspace,
        assignee=args.assignee,
        projects=args.projects,
        completed=False if args.incomplete else None,
        custom_fields=custom_fields,
        limit=args.limit,
    )
    _resolve_links(client, tasks, getattr(args, "resolve_links", False))
    if args.json:
        print(json.dumps(tasks, indent=2))
        return

    for task in tasks:
        print(format_task(task, verbose=args.verbose))
        _print_linked_fields(task)
    print(format_count(len(tasks), args.limit))


def cmd_my_tasks(client: AsanaClient, args):
    """Get my tasks."""
    tasks = client.get_tasks(
        assignee="me",
        completed=False if args.incomplete else None,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(tasks, indent=2))
        return

    for task in tasks:
        print(format_task(task, verbose=args.verbose))
    print(format_count(len(tasks), args.limit))


def cmd_create(client: AsanaClient, args):
    """Create task."""
    notes = args.notes
    html_notes = None

    # --plain disables markdown conversion
    if args.plain:
        args.markdown = False

    # Support -m "text" as shorthand for -n "text" -m
    if isinstance(args.markdown, str):
        notes = args.markdown
        args.markdown = True

    if args.markdown and notes:
        html_notes = markdown_to_asana_html(notes)
        notes = None

    custom_fields = None
    if args.custom_fields:
        custom_fields = json.loads(args.custom_fields)

    recurrence = json.loads(args.recurrence_json) if args.recurrence_json else None

    parent = getattr(args, "parent", None)

    task = client.create_task(
        name=args.name,
        # Subtasks belong under the parent, not in the project. Only pass
        # --project for a subtask when the user explicitly asked for both.
        project=args.project,
        assignee=args.assignee,
        due_on=args.due,
        start_on=args.start,
        notes=notes,
        html_notes=html_notes,
        custom_fields=custom_fields,
        recurrence=recurrence,
    )

    if parent:
        client.set_parent(task["gid"], parent)

    if args.json:
        print(json.dumps(task, indent=2))
        return

    print(f"Created: {task.get('name')}")
    print(f"GID: {task.get('gid')}")
    if parent:
        in_project = " (also added to project)" if args.project else ""
        print(f"Subtask of: {parent}{in_project}")
    print(f"URL: https://app.asana.com/0/0/{task.get('gid')}")


def cmd_update(client: AsanaClient, args):
    """Update task."""
    # --plain disables markdown conversion
    if args.plain:
        args.markdown = False

    # Support -m "text" as shorthand for -n "text" -m
    if isinstance(args.markdown, str):
        args.notes = args.markdown
        args.markdown = True

    updates = {}
    if args.name:
        updates["name"] = args.name
    if args.completed is not None:
        updates["completed"] = args.completed.lower() == "true"
    if args.assignee:
        updates["assignee"] = args.assignee
    if args.due:
        updates["due_on"] = args.due
    if args.start is not None:
        updates["start_on"] = args.start
    if args.notes:
        if args.markdown:
            updates["html_notes"] = markdown_to_asana_html(args.notes)
        else:
            updates["notes"] = args.notes
    if args.custom_fields:
        updates["custom_fields"] = json.loads(args.custom_fields)
    if args.recurrence_json is not None:
        updates["recurrence"] = json.loads(args.recurrence_json) if args.recurrence_json else {"type": "never", "data": None}

    task = client.update_task(args.task_gid, **updates)
    if args.json:
        print(json.dumps(task, indent=2))
        return

    print(f"Updated: {task.get('name')}")
    print(f"Completed: {'Yes' if task.get('completed') else 'No'}")


def cmd_comment(client: AsanaClient, args):
    """Add comment."""
    text = args.text
    html_text = None

    # --plain disables markdown conversion
    if args.plain:
        args.markdown = False

    if args.markdown:
        html_text = markdown_to_asana_html(text)
        text = None

    story = client.add_comment(args.task_gid, text=text, html_text=html_text)
    if args.json:
        print(json.dumps(story, indent=2))
        return

    print(f"Added comment to task {args.task_gid}")


def cmd_subtasks(client: AsanaClient, args):
    """Get subtasks."""
    subtasks = client.get_subtasks(args.task_gid)
    if args.json:
        print(json.dumps(subtasks, indent=2))
        return

    if not subtasks:
        print("No subtasks")
        return

    for task in subtasks:
        print(format_task(task))


def cmd_sections(client: AsanaClient, args):
    """List project sections."""
    sections = client.get_project_sections(args.project_gid)
    if args.json:
        print(json.dumps(sections, indent=2))
        return

    if args.verbose:
        print(f"{'GID':<20} {'Section Name'}")
        print("-" * 50)
        for s in sections:
            print(f"{s.get('gid', 'N/A'):<20} {s.get('name', 'N/A')}")
    else:
        for s in sections:
            print(s.get("name", "N/A"))


def cmd_custom_fields(client: AsanaClient, args):
    """List custom fields for a project."""
    fields = client.get_custom_field_settings(args.project_gid)
    if args.json:
        print(json.dumps(fields, indent=2))
        return

    for f in fields:
        name = f.get("name", "N/A")
        gid = f.get("gid", "N/A")
        ftype = f.get("type", "unknown")
        print(f"\n{name} ({gid}) [{ftype}]")
        if ftype == "enum":
            for opt in f.get("enum_options", []):
                if opt.get("enabled", True):
                    print(f"  {opt.get('name', 'N/A'):<30} {opt.get('gid', 'N/A')}")


def cmd_stories(client: AsanaClient, args):
    """Get task stories (activity history)."""
    stories = client.get_stories(args.task_gid, limit=args.limit)
    if args.json:
        print(json.dumps(stories, indent=2))
        return

    print(f"Stories for task {args.task_gid}:\n")
    for s in stories:
        stype = s.get("resource_subtype", s.get("type", "unknown"))
        author = (s.get("created_by") or {}).get("name", "System")
        created = s.get("created_at", "")[:10]
        text = _story_text(s) if stype == "comment_added" else s.get("text", "")
        text = text[:100]

        if stype == "comment_added":
            print(f"[{created}] {author}: {text}")
        elif text:
            print(f"[{created}] ({stype}) {text}")


def cmd_move(client: AsanaClient, args):
    """Move task to section."""
    client.move_task_to_section(
        task_gid=args.task_gid,
        section_gid=args.section,
        insert_before=args.before,
        insert_after=args.after,
    )
    if args.json:
        print(json.dumps({"success": True, "task": args.task_gid, "section": args.section}, indent=2))
        return

    print(f"Moved task {args.task_gid} to section {args.section}")


def cmd_set_parent(client: AsanaClient, args):
    """Set parent of a task (make it a subtask)."""
    task = client.set_parent(
        task_gid=args.task_gid,
        parent_gid=args.parent if args.parent != "none" else None,
        insert_before=args.before,
        insert_after=args.after,
    )
    if args.json:
        print(json.dumps(task, indent=2))
        return

    if args.parent and args.parent != "none":
        print(f"Task {args.task_gid} is now a subtask of {args.parent}")
    else:
        print(f"Task {args.task_gid} is now a standalone task (parent removed)")


def cmd_dep(client: AsanaClient, args):
    """Show, add, or remove task dependencies."""
    action = getattr(args, "dep_action", None)

    if action in (None, "show"):
        task_gid = getattr(args, "task_gid", None)
        if not task_gid:
            print("Error: task GID required (usage: asana dep <task_gid>)", file=sys.stderr)
            sys.exit(2)
        dependencies = client.get_dependencies(task_gid)
        dependents = client.get_dependents(task_gid)

        if args.json:
            print(json.dumps({"dependencies": dependencies, "dependents": dependents}, indent=2))
            return

        task = client.get_task(task_gid)
        print(f"Dependencies for: {task.get('name', task_gid)}")
        print()

        if dependencies:
            print("Blocked by:")
            for dep in dependencies:
                status = "✓" if dep.get("completed") else " "
                print(f"  [{status}] {dep['gid']}  {dep.get('name', 'Untitled')}")
        else:
            print("Blocked by: (none)")

        print()

        if dependents:
            print("Blocks:")
            for dep in dependents:
                status = "✓" if dep.get("completed") else " "
                print(f"  [{status}] {dep['gid']}  {dep.get('name', 'Untitled')}")
        else:
            print("Blocks: (none)")

    elif action == "add":
        if args.blocked_by:
            for other in args.blocked_by:
                client.add_dependency(args.task_gid, other)
                print(f"{args.task_gid} is now blocked by {other}")
        if args.blocks:
            for other in args.blocks:
                client.add_dependent(args.task_gid, other)
                print(f"{args.task_gid} now blocks {other}")

    elif action == "rm":
        if args.blocked_by:
            for other in args.blocked_by:
                client.remove_dependency(args.task_gid, other)
                print(f"Removed: {args.task_gid} no longer blocked by {other}")
        if args.blocks:
            for other in args.blocks:
                client.remove_dependent(args.task_gid, other)
                print(f"Removed: {args.task_gid} no longer blocks {other}")

    elif action == "chain":
        gids = args.task_gids
        if len(gids) < 2:
            print("Error: need at least 2 task GIDs to chain", file=sys.stderr)
            sys.exit(1)
        count = client.chain_dependencies(gids)
        print(f"Chained {count} dependencies: {' → '.join(gids)}")


def cmd_markdown(client: AsanaClient, args):
    """Preview markdown to Asana HTML conversion."""
    # Get input from argument or stdin
    if args.text:
        text = args.text
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        print("Error: provide markdown text as argument or via stdin", file=sys.stderr)
        sys.exit(1)

    result = markdown_to_asana_html(text)

    if args.unwrap:
        # Remove <body> wrapper
        result = result[6:-7]

    print(result)


# =============================================================================
# Goals Commands (uses asana_sdk)
# =============================================================================


def cmd_remove(client: AsanaClient, args):
    """Remove an association from a task."""
    if args.project:
        client.remove_from_project(args.task_gid, args.project)
        if args.json:
            print(json.dumps({"removed": "project", "task": args.task_gid, "project": args.project}, indent=2))
            return
        print(f"Removed task {args.task_gid} from project {args.project}")
    elif args.tag:
        client.remove_tag_from_task(args.task_gid, args.tag)
        if args.json:
            print(json.dumps({"removed": "tag", "task": args.task_gid, "tag": args.tag}, indent=2))
            return
        print(f"Removed tag {args.tag} from task {args.task_gid}")
    else:
        print("Specify --project or --tag to remove", file=sys.stderr)
        sys.exit(1)


def _print_job(client: AsanaClient, job: dict, args, key: Optional[str] = None):
    job = client.wait_for_job(job)
    if args.json:
        print(json.dumps(job, indent=2))
        return
    created = job.get(key) if key else None
    if created:
        print(f"{job.get('status')}: {created.get('name', '')} [{created.get('gid')}]")
    else:
        print(f"Job {job.get('gid')}: {job.get('status')}")
    if job.get("status") == "failed":
        sys.exit(1)


def cmd_duplicate(client: AsanaClient, args):
    """Duplicate a task or project."""
    include = args.include.split(",") if args.include else None
    if args.project:
        job = client.duplicate_project(args.gid, args.name, include=include)
        _print_job(client, job, args, "new_project")
    else:
        job = client.duplicate_task(args.gid, args.name, include=include)
        _print_job(client, job, args, "new_task")


def cmd_templates(client: AsanaClient, args):
    """List task templates of a project, or project templates."""
    if args.project:
        items = client.get_task_templates(args.project)
    else:
        items = client.get_project_templates(team_gid=args.team)
    if args.json:
        print(json.dumps(items, indent=2))
        return
    for item in items:
        print(f"[{item['gid']}] {item.get('name', '')}")


def cmd_from_template(client: AsanaClient, args):
    """Create a task or project from a template."""
    if args.project:
        if not args.name:
            print("A project from a template needs a name", file=sys.stderr)
            sys.exit(1)
        job = client.instantiate_project_template(args.template_gid, args.name, team=args.team)
        _print_job(client, job, args, "new_project")
    else:
        job = client.instantiate_task_template(args.template_gid, name=args.name)
        _print_job(client, job, args, "new_task")


def cmd_project_search(client: AsanaClient, args):
    """Search projects."""
    projects = client.search_projects(
        text=args.text, completed=args.completed, team=args.team, owner=args.owner,
        member=args.member, sort_by=args.sort_by, limit=args.limit,
    )
    if args.json:
        print(json.dumps(projects, indent=2))
        return
    for project in projects:
        print(f"[{project['gid']}] {project.get('name', '')}")


def cmd_ooo(client: AsanaClient, args):
    """List, add or remove out-of-office entries."""
    action = args.ooo_action or "list"
    if action == "add":
        result = client.create_ooo_entry(args.start_date, args.end_date, user=args.user)
    elif action == "rm":
        client.delete_ooo_entry(args.entry_gid)
        result = {"deleted": args.entry_gid}
    else:
        result = client.get_ooo_entries(user=args.user)
    if args.json:
        print(json.dumps(result, indent=2))
        return
    entries = result if isinstance(result, list) else [result]
    for entry in entries:
        if "deleted" in entry:
            print(f"Deleted out-of-office entry {entry['deleted']}")
        else:
            print(f"[{entry.get('gid')}] {entry.get('start_date')} to {entry.get('end_date')}")


def cmd_followers(client: AsanaClient, args):
    """Add or remove task followers."""
    if args.followers_action == "add":
        task = client.add_followers(args.task_gid, args.users)
    else:
        task = client.remove_followers(args.task_gid, args.users)
    if args.json:
        print(json.dumps(task, indent=2))
        return
    verb = "Added" if args.followers_action == "add" else "Removed"
    print(f"{verb} {len(args.users)} follower(s) on task {args.task_gid}")


def cmd_inbox(client: AsanaClient, args):
    """List Inbox notifications, or mark them read/unread."""
    action = args.inbox_action or "list"
    if action == "list":
        page = client.get_notifications(limit=args.limit, offset=args.offset)
        if args.json:
            print(json.dumps(page, indent=2))
            return
        for n in page["notifications"]:
            mark = " " if n.get("is_read") else "*"
            objects = ", ".join(w.get("name") or w.get("gid", "") for w in n.get("work_objects") or [])
            who = (n.get("created_by") or {}).get("name") or ""
            line = f"{mark} {n.get('story_resource_subtype') or ''}: {objects}"
            if who:
                line += f" ({who})"
            if args.verbose:
                line = f"[{n['gid']}] {line}"
            print(line)
        if page["next_offset"]:
            print(f"More: --offset {page['next_offset']}")
        return
    if action == "read":
        failed = client.mark_notifications_read(args.gids)
    else:
        failed = client.mark_notifications_unread(args.gids)
    if args.json:
        print(json.dumps({"marked": action, "failed_gids": failed}, indent=2))
        return
    print(f"Marked {len(set(args.gids)) - len(failed)} notification(s) {action}")
    if failed:
        print(f"Failed: {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)


def cmd_status_update(client: AsanaClient, args):
    """Create or list status updates."""
    if args.status_action == "create":
        result = client.create_status_update(
            parent_gid=args.parent_gid,
            title=args.title,
            text=args.text,
            status_type=args.status or "on_track",
        )
        gid = result.get("gid", "")
        if args.json:
            print(json.dumps(result, indent=2))
            return
        print(f"Created status update: {args.title}")
        print(f"GID: {gid}")

    elif args.status_action == "list":
        updates = client.get_status_updates(args.parent_gid, limit=args.limit)
        if args.json:
            print(json.dumps(updates, indent=2))
            return
        if not updates:
            print("No status updates found.")
            return
        for u in updates:
            created = u.get("created_at", "")[:10]
            creator = u.get("created_by", {}).get("name", "")
            print(f"  [{u.get('status_type', '')}] {u.get('title', '')} — {creator} ({created})")
            if args.verbose:
                print(f"    GID: {u.get('gid', '')}")
            text = u.get("text", "")
            if text:
                preview = text[:120].replace("\n", " ")
                print(f"    {preview}")

    elif args.status_action == "delete":
        client.delete_status_update(args.status_gid)
        if args.json:
            print(json.dumps({"deleted": args.status_gid}, indent=2))
            return
        print(f"Deleted status update {args.status_gid}")


def cmd_goals(client: AsanaClient, args):
    """List goals in workspace."""
    goals = client.get_goals(
        team_gid=args.team,
        time_period_gid=args.time_period,
        opt_fields=args.fields or GOAL_FIELDS,
    )
    total = len(goals)
    if args.limit is not None:
        goals = goals[:args.limit]

    if args.json:
        print(json.dumps(goals, indent=2))
        return

    if not goals:
        print("No goals found")
        return

    print(f"{'GID':<20} {'Status':<12} {'Goal Name'}")
    print("-" * 70)
    for g in goals:
        status = g.get("status") or "-"
        name = g.get("name", "Untitled")[:45]
        print(f"{g['gid']:<20} {status:<12} {name}")
    print(f"\n({len(goals)} of {total} goals)" if len(goals) < total else f"\n({total} goals)")


def cmd_goal(client: AsanaClient, args):
    """Get goal details."""
    goal = client.get_goal(args.goal_gid)
    subs = []
    if args.subgoals:
        links = client.get_goal_links(
            args.goal_gid,
            resource_subtype="subgoal",
            opt_fields=",".join(f"supporting_resource.{f}" for f in ("name", "owner.name", "status", "metric")),
        )
        subs = [link["supporting_resource"] for link in links if link.get("supporting_resource")]

    if args.json:
        data = goal
        if args.subgoals:
            data["subgoals"] = subs
        print(json.dumps(data, indent=2))
        return

    print(f"Goal: {goal.get('name')}")
    print(f"GID: {args.goal_gid}")
    print(f"URL: {goal.get('permalink_url') or f'https://app.asana.com/0/{args.goal_gid}'}")
    print(f"Status: {goal.get('status') or 'Not set'}")
    print(f"Privacy: {goal.get('privacy_setting') or 'Not returned'}")
    print(f"Due: {goal.get('due_on') or 'None'}")
    print(f"Start: {goal.get('start_on') or 'None'}")

    owner = goal.get("owner")
    if owner:
        print(f"Owner: {owner.get('name', owner.get('gid'))}")

    metric = goal.get("metric")
    if metric:
        current = metric.get("current_number_value", 0)
        target = metric.get("target_number_value", 0)
        unit = metric.get("unit", "")
        print(f"Progress: {current}/{target} {unit}")

    notes = goal.get("notes")
    if notes:
        print(f"\nDescription:\n{notes}")

    if args.subgoals:
        if subs:
            print(f"\nSub-goals ({len(subs)}):")
            for sg in subs:
                name = sg.get("name", "Untitled")
                status = sg.get("status", "")
                sg_owner = sg.get("owner", {})
                owner_name = sg_owner.get("name", "") if sg_owner else ""
                metric_str = ""
                sg_metric = sg.get("metric")
                if sg_metric:
                    cur = sg_metric.get("current_number_value", 0)
                    tgt = sg_metric.get("target_number_value", 0)
                    metric_str = f" ({cur}/{tgt})"
                gid_str = f" [{sg.get('gid', '')}]" if args.verbose else ""
                print(f"  - {name} [{status}]{metric_str} — {owner_name}{gid_str}")
        else:
            print("\nNo sub-goals.")


def cmd_create_goal(client: AsanaClient, args):
    """Create a goal."""
    fields = {
        "owner": args.owner,
        "due_on": args.due,
        "start_on": args.start,
        "status": args.status,
        "notes": args.notes,
    }
    goal = client.create_goal(args.name, **{k: v for k, v in fields.items() if v})

    if args.json:
        print(json.dumps(goal, indent=2))
        return

    print(f"Created goal: {args.name}")
    print(f"GID: {goal.get('gid')}")
    print(f"URL: {goal.get('permalink_url')}")


def cmd_update_goal(client: AsanaClient, args):
    """Update a goal."""
    kwargs = {}
    if args.name:
        kwargs["name"] = args.name
    if args.owner:
        kwargs["owner"] = args.owner
    if args.due:
        kwargs["due_on"] = args.due
    if args.start:
        kwargs["start_on"] = args.start
    if args.status:
        kwargs["status"] = args.status
    if args.notes:
        kwargs["notes"] = args.notes

    if not kwargs:
        print("No updates specified", file=sys.stderr)
        sys.exit(1)

    client.update_goal(args.goal_gid, **kwargs)

    if args.json:
        print(json.dumps({"updated": True, "gid": args.goal_gid}, indent=2))
        return

    print(f"Updated goal {args.goal_gid}")


def cmd_goal_metric(client: AsanaClient, args):
    """Update goal metric progress."""
    result = client.update_goal_metric(args.goal_gid, args.value)

    if args.json:
        print(json.dumps(result, indent=2))
        return

    print(f"Updated goal {args.goal_gid} metric to {args.value}")


def cmd_goal_links(client: AsanaClient, args):
    """List the work linked to a goal."""
    links = client.get_goal_links(args.goal_gid)

    if args.json:
        print(json.dumps(links, indent=2))
        return

    if not links:
        print("No supporting work linked")
        return

    for link in links:
        item = link.get("supporting_resource") or {}
        print(f"{item.get('gid', ''):<20} {item.get('resource_type', ''):<12} {item.get('name', 'Untitled')}")


def cmd_link_goal(client: AsanaClient, args):
    """Link a task to a goal as supporting work."""
    link = client.add_goal_link(args.goal_gid, args.task_gid)
    if args.json:
        print(json.dumps(link, indent=2))
        return
    print(f"Linked {args.task_gid} to goal {args.goal_gid}")


def cmd_unlink_goal(client: AsanaClient, args):
    """Remove a task's link to a goal."""
    client.remove_goal_link(args.goal_gid, args.task_gid)
    if args.json:
        print(json.dumps({"unlinked": args.task_gid, "goal": args.goal_gid}, indent=2))
        return
    print(f"Unlinked {args.task_gid} from goal {args.goal_gid}")


# =============================================================================
# Tables & Records Commands
# =============================================================================


def _parse_field_args(args) -> Dict[str, Any]:
    """Collect --fields-json then --field "Column=value" pairs (later wins)."""
    values: Dict[str, Any] = {}
    if getattr(args, "fields_json", None):
        loaded = json.loads(args.fields_json)
        if not isinstance(loaded, dict):
            raise AsanaError("--fields-json must be a JSON object of {column: value}")
        values.update(loaded)
    for pair in getattr(args, "field", None) or []:
        column, sep, value = pair.partition("=")
        if not sep or not column.strip():
            raise AsanaError(f"--field must look like 'Column=value', got {pair!r}")
        values[column.strip()] = value.strip()
    return values


def _print_record_line(record: dict, verbose: bool) -> None:
    values = "  ·  ".join(
        f"{k}: {v}" for k, v in AsanaClient.record_values(record).items() if v not in (None, "")
    )
    prefix = f"{record.get('gid', ''):<20} " if verbose else ""
    print(f"{prefix}{record.get('name', 'Untitled')}" + (f"  —  {values}" if values else ""))


def _print_record(record: dict) -> None:
    print(f"Record: {record.get('name')}")
    print(f"GID: {record.get('gid')}")
    if record.get("permalink_url"):
        print(f"URL: {record['permalink_url']}")
    table = record.get("table") or {}
    if table:
        print(f"Table: {table.get('name')} ({table.get('gid')})")
    for column, value in AsanaClient.record_values(record).items():
        print(f"  {column}: {value if value not in (None, '') else '-'}")


def cmd_tables(client: AsanaClient, args):
    """List tables in the workspace."""
    tables = client.get_tables()
    if args.json:
        print(json.dumps(tables, indent=2))
        return
    for t in tables:
        archived = " (archived)" if t.get("archived") else ""
        prefix = f"{t['gid']:<20} " if args.verbose else ""
        print(f"{prefix}{t.get('name')}{archived}")
    print(f"\n({len(tables)} tables)")


def cmd_table(client: AsanaClient, args):
    """Show a table and its columns."""
    table = client.get_table(args.table_gid)
    if args.json:
        print(json.dumps(table, indent=2))
        return
    print(f"Table: {table.get('name')}")
    print(f"GID: {table.get('gid')}")
    print(f"\nColumns ({len(table['columns'])}):")
    for c in table["columns"]:
        kind = c.get("resource_subtype") or c.get("type") or "?"
        print(f"  {c.get('name')} ({c.get('gid')}) [{kind}]")
        for option in c.get("enum_options") or []:
            if option.get("enabled", True):
                print(f"      {option.get('name', ''):<30} {option.get('gid')}")


def cmd_create_table(client: AsanaClient, args):
    """Create a table."""
    table = client.create_table(args.name)
    if args.json:
        print(json.dumps(table, indent=2))
        return
    print(f"Created table: {table.get('name')}")
    print(f"GID: {table.get('gid')}")


def cmd_delete_table(client: AsanaClient, args):
    """Delete a table."""
    client.delete_table(args.table_gid)
    if args.json:
        print(json.dumps({"deleted": True, "gid": args.table_gid}, indent=2))
        return
    print(f"Deleted table {args.table_gid} (its columns remain as workspace custom fields)")


def cmd_add_column(client: AsanaClient, args):
    """Add a column to a table."""
    if not args.name and not args.custom_field:
        raise AsanaError("Give a column name, or --custom-field to reuse an existing field")
    field = client.add_table_column(
        args.table_gid,
        name=args.name,
        field_type=args.type,
        options=args.option,
        precision=args.precision,
        custom_field=args.custom_field,
    )
    if args.json:
        print(json.dumps(field, indent=2))
        return
    print(f"Added column {field.get('name')} ({field.get('gid')}) [{field.get('resource_subtype')}]")
    for option in field.get("enum_options") or []:
        print(f"      {option.get('name', ''):<30} {option.get('gid')}")


def cmd_records(client: AsanaClient, args):
    """List every record in a table."""
    records = client.get_records(args.table_gid, modified_since=args.modified_since)
    _resolve_links(client, records, getattr(args, "resolve_links", False))
    if args.json:
        print(json.dumps(records, indent=2))
        return
    for r in records:
        _print_record_line(r, args.verbose)
    print(f"\n({len(records)} records)")


def cmd_record(client: AsanaClient, args):
    """Show a record with its values and comments."""
    record = client.get_record(args.record_gid)
    _resolve_links(client, [record], not getattr(args, "no_resolve_links", False))
    stories = client.get_record_stories(args.record_gid)
    comments = [s for s in stories if s.get("resource_subtype") == "comment_added"]
    if args.json:
        record["stories"] = stories
        print(json.dumps(record, indent=2))
        return
    _print_record(record)
    if comments:
        print(f"\nComments ({len(comments)}):")
        for s in comments:
            author = (s.get("created_by") or {}).get("name", "System")
            print(f"  [{s.get('created_at', '')[:10]}] {author}: {_story_text(s)}")


def _record_result(record: dict, args, verb: str) -> None:
    if args.json:
        print(json.dumps(record, indent=2))
        return
    print(f"{verb} record: {record.get('name')}")
    print(f"GID: {record.get('gid')}")
    if record.get("permalink_url"):
        print(f"URL: {record['permalink_url']}")


def cmd_create_record(client: AsanaClient, args):
    """Create a record, resolving column and option names."""
    columns = client.get_table_columns(args.table)
    fields = client.resolve_record_fields(columns, _parse_field_args(args))
    record = client.create_record(args.table, args.name, fields, unique_fingerprint=args.fingerprint)
    _record_result(record, args, "Created")


def cmd_update_record(client: AsanaClient, args):
    """Update a record's name or values."""
    values = _parse_field_args(args)
    fields = None
    if values:
        table_gid = (client.get_record(args.record_gid).get("table") or {}).get("gid")
        fields = client.resolve_record_fields(client.get_table_columns(table_gid), values)
    record = client.update_record(args.record_gid, name=args.name, custom_fields=fields)
    _record_result(record, args, "Updated")


def cmd_upsert_record(client: AsanaClient, args):
    """Create a record or update the one with the same key."""
    action, record = client.upsert_record(
        args.table, args.name, _parse_field_args(args), key=args.key, fingerprint=args.fingerprint
    )
    if args.json:
        print(json.dumps({"action": action, "record": record}, indent=2))
        return
    _record_result(record, args, action.capitalize())


def cmd_delete_record(client: AsanaClient, args):
    """Delete a record."""
    client.delete_record(args.record_gid)
    if args.json:
        print(json.dumps({"deleted": True, "gid": args.record_gid}, indent=2))
        return
    print(f"Deleted record {args.record_gid}")


def cmd_search_records(client: AsanaClient, args):
    """Search records across tables."""
    records = client.search_records(text=args.text, tables=args.table, limit=args.limit)
    if args.json:
        print(json.dumps(records, indent=2))
        return
    for r in records:
        _print_record_line(r, args.verbose)
    print(format_count(len(records), args.limit, "records"))


def cmd_record_comment(client: AsanaClient, args):
    """Comment on a record."""
    story = client.add_record_comment(args.record_gid, args.text)
    if args.json:
        print(json.dumps(story, indent=2))
        return
    print(f"Comment added to record {args.record_gid}")


def _read_rows(path: str) -> List[Dict[str, Any]]:
    """Rows from a .csv (header row) or .jsonl/.json file."""
    import csv

    with open(path, newline="", encoding="utf-8") as fh:
        if path.lower().endswith(".csv"):
            return list(csv.DictReader(fh))
        text = fh.read().strip()
    if path.lower().endswith(".json"):
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise AsanaError(f"{path}: expected a JSON array of objects")
        return rows
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def cmd_import_records(client: AsanaClient, args):
    """Bulk upsert records from CSV or JSONL, matched on a key column."""
    rows = _read_rows(args.file)
    columns = client.get_table_columns(args.table_gid)
    existing = client.index_records(args.table_gid, args.key, columns)
    counts = {"created": 0, "updated": 0, "skipped": 0, "failed": 0}
    results = []
    for number, row in enumerate(rows, start=1):
        row = dict(row)
        name = row.pop(args.name_column, None)
        values = {k: v for k, v in row.items() if k and not (args.skip_empty and v in (None, ""))}
        key_value = name if args.key.lower() == "name" else next(
            (v for k, v in values.items() if k.strip().lower() == args.key.strip().lower()), None
        )
        if not name or key_value in (None, ""):
            counts["skipped"] += 1
            results.append({"row": number, "action": "skipped", "error": "missing name or key"})
            continue
        match = existing.get(client._normalize_key(key_value))
        try:
            if args.dry_run:
                client.resolve_record_fields(columns, values)
                action, record = ("updated" if match else "created"), match or {"name": name}
            elif match:
                record = client.update_record(
                    match["gid"], name=name, custom_fields=client.resolve_record_fields(columns, values) or None
                )
                action = "updated"
            else:
                action, record = client.upsert_record(
                    args.table_gid, name, values, key=args.key, columns=columns
                )
                existing[client._normalize_key(key_value)] = record
        except (AsanaError, ValueError) as e:
            counts["failed"] += 1
            results.append({"row": number, "name": name, "action": "failed", "error": str(e)})
            if not args.json:
                print(f"row {number} ({name}): FAILED {e}", file=sys.stderr)
            continue
        counts[action] += 1
        results.append({"row": number, "name": name, "action": action, "gid": record.get("gid")})
        if args.verbose and not args.json:
            print(f"row {number}: {action} {name} {record.get('gid') or ''}")
    if args.json:
        print(json.dumps({"counts": counts, "dry_run": args.dry_run, "results": results}, indent=2))
    else:
        prefix = "Dry run: would have " if args.dry_run else ""
        print(prefix + ", ".join(f"{v} {k}" for k, v in counts.items()))
    if counts["failed"]:
        sys.exit(1)


def main():
    epilog = """\
Examples:
  asana workspaces              List workspaces
  asana projects                List projects in workspace
  asana sections <project>      List sections in project
  asana tasks -p <project>      List tasks in project
  asana tasks -s <section> -i   Incomplete tasks in section
  asana task <gid>              Get task details
  asana search "query"          Search tasks
  asana my-tasks -i             My incomplete tasks
  asana create "Name" -p <gid>  Create task in project
  asana create "Sub" --parent <gid>   Create a subtask (not added to a project)
  asana update <gid> -c true    Mark task complete
  asana comment <gid> "text"    Add comment to task
  asana move <gid> -s <section> Move task to section
  asana set-parent <gid> -p <parent>  Make task a subtask
  asana followers rm <gid> me   Stop following a task
  asana inbox                   List unarchived Inbox notifications
  asana inbox read <gid>...     Mark notifications read
  asana table <table>           Show a table's columns and enum options
  asana records <table>         List every record in a table
  asana upsert-record "Acme" -t <table> -k Domain -f "Domain=acme.example" -f "Stage=Lead"

Environment:
  ASANA_ACCESS_TOKEN   Required. Personal access token.
  ASANA_WORKSPACE      Optional. Default workspace GID.
"""

    parser = argparse.ArgumentParser(
        prog="asana",
        description="Asana CLI - Direct REST API client",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show GIDs in output")

    subparsers = parser.add_subparsers(dest="command", metavar="command")

    # workspaces
    ws = subparsers.add_parser("workspaces", help="List workspaces")
    ws.set_defaults(func=cmd_workspaces)

    # projects
    proj = subparsers.add_parser("projects", help="List projects")
    proj.add_argument("--archived", action="store_true")
    proj.add_argument("-l", "--limit", type=int, default=50)
    proj.set_defaults(func=cmd_projects)

    # task
    task = subparsers.add_parser("task", help="Get task details")
    task.add_argument("task_gid", help="Task GID")
    task.add_argument("-m", "--markdown", action="store_true", default=True,
                      help="Display description as markdown (default: on, use --plain to disable)")
    task.add_argument("--plain", action="store_true", default=False,
                      help="Display raw description without markdown conversion")
    task.add_argument("--subtasks", action="store_true",
                      help="Include subtask list in output")
    task.add_argument("--no-resolve-links", action="store_true",
                      help="Don't look up the names of Asana URLs in custom field values")
    task.set_defaults(func=cmd_task)

    # tasks
    tasks = subparsers.add_parser("tasks", help="List tasks in project/section")
    tasks.add_argument("-p", "--project", help="Project GID")
    tasks.add_argument("-s", "--section", help="Section GID")
    tasks.add_argument("-a", "--assignee", help="Filter by assignee (GID or 'me')")
    tasks.add_argument("-i", "--incomplete", action="store_true")
    tasks.add_argument("-l", "--limit", type=int, default=100)
    tasks.add_argument("--resolve-links", action="store_true",
                       help="Name the Asana URLs in custom field values (batched lookups)")
    tasks.set_defaults(func=cmd_tasks)

    # search
    search = subparsers.add_parser("search", help="Search tasks")
    search.add_argument("query", nargs="?", help="Search text (or use -t)")
    search.add_argument("-t", "--text", help="Search text")
    search.add_argument("-a", "--assignee", help="Assignee filter (GID or 'me')")
    search.add_argument("-p", "--projects", help="Project GIDs (comma-separated)")
    search.add_argument("-w", "--workspace", help="Workspace GID")
    search.add_argument("-i", "--incomplete", action="store_true")
    search.add_argument("-l", "--limit", type=int, default=50)
    search.add_argument("--custom-field", nargs=2, action="append", metavar=("FIELD_GID", "VALUE_GID"),
                        help="Filter by custom field: --custom-field FIELD_GID VALUE_GID (repeatable)")
    search.add_argument("--resolve-links", action="store_true",
                        help="Name the Asana URLs in custom field values (batched lookups)")
    search.set_defaults(func=cmd_search)

    # my-tasks
    my = subparsers.add_parser("my-tasks", help="Get my tasks")
    my.add_argument("-i", "--incomplete", action="store_true")
    my.add_argument("-l", "--limit", type=int, default=50)
    my.set_defaults(func=cmd_my_tasks)

    # create
    create = subparsers.add_parser("create", help="Create task")
    create.add_argument("name", help="Task name")
    create.add_argument("-p", "--project", help="Project GID")
    create.add_argument("--parent", help=(
        "Parent task GID — creates this as a subtask under it. Subtasks are "
        "NOT added to the parent's project; only pass --project too if you "
        "explicitly want the subtask listed in a project."
    ))
    create.add_argument("-a", "--assignee", help="Assignee (GID or 'me')")
    create.add_argument("-d", "--due", help="Due date (YYYY-MM-DD)")
    create.add_argument("--start", help="Start date (YYYY-MM-DD, requires --due)")
    create.add_argument("-n", "--notes", help="Description")
    create.add_argument("-m", "--markdown", nargs="?", const=True, default=True,
                        help="Convert notes from markdown to rich text (default: on). Optionally pass text: -m \"## body\"")
    create.add_argument("--plain", action="store_true", default=False,
                        help="Send notes as plain text without markdown conversion")
    create.add_argument("--custom-fields", help='JSON object mapping field GIDs to values, e.g. \'{"12345": "value"}\'')
    create.add_argument("--recurrence-json", help=(
        'Recurrence rule as JSON, e.g. \'{"type": "weekly", "data": {"frequency": 1}}\' or '
        '\'{"type": "monthly", "data": {"days_of_month": [15], "frequency": 1}}\'. '
        'Requires --due. Undocumented Asana field — shape may evolve.'
    ))
    create.set_defaults(func=cmd_create)

    # update
    update = subparsers.add_parser("update", help="Update task")
    update.add_argument("task_gid", help="Task GID")
    update.add_argument("--name", help="New name")
    update.add_argument("-c", "--completed", help="true/false")
    update.add_argument("-a", "--assignee", help="Assignee")
    update.add_argument("-d", "--due", help="Due date (YYYY-MM-DD)")
    update.add_argument("--start", help="Start date (YYYY-MM-DD, requires due date on task)")
    update.add_argument("-n", "--notes", help="Description/notes")
    update.add_argument("-m", "--markdown", nargs="?", const=True, default=True,
                        help="Convert notes from markdown to rich text (default: on). Optionally pass text: -m \"## body\"")
    update.add_argument("--plain", action="store_true", default=False,
                        help="Send notes as plain text without markdown conversion")
    update.add_argument("--custom-fields", help='JSON object mapping field GIDs to values, e.g. \'{"12345": "value"}\'')
    update.add_argument("--recurrence-json", help=(
        'Recurrence rule as JSON, e.g. \'{"type": "weekly", "data": {"frequency": 1}}\'. '
        'Pass an empty string ("") to clear recurrence. '
        'Undocumented Asana field — shape may evolve.'
    ))

    update.set_defaults(func=cmd_update)

    # comment
    comment = subparsers.add_parser("comment", help="Add comment")
    comment.add_argument("task_gid", help="Task GID")
    comment.add_argument("text", help="Comment text")
    comment.add_argument("-m", "--markdown", action="store_true", default=True,
                         help="Interpret text as markdown and convert to rich text (default: on)")
    comment.add_argument("--plain", action="store_true", default=False,
                         help="Send comment as plain text without markdown conversion")
    comment.set_defaults(func=cmd_comment)

    # subtasks
    subtasks = subparsers.add_parser("subtasks", help="Get subtasks")
    subtasks.add_argument("task_gid", help="Task GID")
    subtasks.set_defaults(func=cmd_subtasks)

    # sections
    sections = subparsers.add_parser("sections", help="List project sections")
    sections.add_argument("project_gid", help="Project GID")
    sections.set_defaults(func=cmd_sections)

    # custom-fields
    cfields = subparsers.add_parser("custom-fields", help="List custom fields for a project")
    cfields.add_argument("project_gid", help="Project GID")
    cfields.set_defaults(func=cmd_custom_fields)

    # stories
    stories = subparsers.add_parser("stories", help="Get task stories (activity)")
    stories.add_argument("task_gid", help="Task GID")
    stories.add_argument("-l", "--limit", type=int, default=50)
    stories.set_defaults(func=cmd_stories)

    # move
    move = subparsers.add_parser("move", help="Move task to section")
    move.add_argument("task_gid", help="Task GID")
    move.add_argument("-s", "--section", required=True, help="Destination section GID")
    move.add_argument("--before", help="Insert before this task GID")
    move.add_argument("--after", help="Insert after this task GID")
    move.set_defaults(func=cmd_move)

    # set-parent
    setparent = subparsers.add_parser("set-parent", help="Set parent of task (make subtask)")
    setparent.add_argument("task_gid", help="Task GID to reparent")
    setparent.add_argument("-p", "--parent", required=True, help="Parent task GID (or 'none' to remove)")
    setparent.add_argument("--before", help="Insert before this sibling subtask GID")
    setparent.add_argument("--after", help="Insert after this sibling subtask GID")
    setparent.set_defaults(func=cmd_set_parent)

    # dep (dependencies)
    dep = subparsers.add_parser("dep", help="Show/manage task dependencies")
    dep_sub = dep.add_subparsers(dest="dep_action")
    dep.set_defaults(func=cmd_dep)

    # dep show <task_gid> — explicit subcommand. Bare `asana dep <gid>` is rewritten to this in main().
    dep_show = dep_sub.add_parser("show", help="Show dependencies for a task")
    dep_show.add_argument("task_gid", help="Task GID")
    dep_show.set_defaults(func=cmd_dep, dep_action="show")

    # dep add <task_gid> --blocked-by/--blocks
    dep_add = dep_sub.add_parser("add", help="Add dependency")
    dep_add.add_argument("task_gid", help="Task GID")
    dep_add.add_argument("--blocked-by", action="append", metavar="GID",
                         help="Task GID that blocks this task (repeat for multiple)")
    dep_add.add_argument("--blocks", action="append", metavar="GID",
                         help="Task GID that this task blocks (repeat for multiple)")
    dep_add.set_defaults(func=cmd_dep, dep_action="add")

    # dep rm <task_gid> --blocked-by/--blocks
    dep_rm = dep_sub.add_parser("rm", help="Remove dependency")
    dep_rm.add_argument("task_gid", help="Task GID")
    dep_rm.add_argument("--blocked-by", action="append", metavar="GID",
                        help="Remove a blocker from this task (repeat for multiple)")
    dep_rm.add_argument("--blocks", action="append", metavar="GID",
                        help="Remove a task this task blocks (repeat for multiple)")
    dep_rm.set_defaults(func=cmd_dep, dep_action="rm")

    # dep chain <gid1> <gid2> ...
    dep_chain = dep_sub.add_parser("chain", help="Chain tasks sequentially")
    dep_chain.add_argument("task_gids", nargs="+", metavar="GID",
                           help="Task GIDs in order (each depends on previous)")
    dep_chain.set_defaults(func=cmd_dep, dep_action="chain")

    # remove
    remove = subparsers.add_parser("remove", help="Remove association from task")
    remove.add_argument("task_gid", help="Task GID")
    remove.add_argument("-p", "--project", help="Project GID to remove from")
    remove.add_argument("-t", "--tag", help="Tag GID to remove")
    remove.set_defaults(func=cmd_remove)

    # status-update
    dup = subparsers.add_parser("duplicate", help="Duplicate a task (or a project with --project)")
    dup.add_argument("gid", help="Task or project GID")
    dup.add_argument("name", help="Name of the copy")
    dup.add_argument("--project", action="store_true", help="The GID is a project")
    dup.add_argument("--include", help="Comma-separated parts to copy (e.g. notes,subtasks,assignee)")
    dup.set_defaults(func=cmd_duplicate)

    templates = subparsers.add_parser("templates", help="List task templates (-p) or project templates")
    templates.add_argument("-p", "--project", help="Project GID whose task templates to list")
    templates.add_argument("-t", "--team", help="Team GID to list project templates for")
    templates.set_defaults(func=cmd_templates)

    from_tpl = subparsers.add_parser("from-template", help="Create a task (or project) from a template")
    from_tpl.add_argument("template_gid", help="Task or project template GID")
    from_tpl.add_argument("name", nargs="?", help="Name (required for projects)")
    from_tpl.add_argument("--project", action="store_true", help="The GID is a project template")
    from_tpl.add_argument("-t", "--team", help="Team GID for the new project")
    from_tpl.set_defaults(func=cmd_from_template)

    psearch = subparsers.add_parser("project-search", help="Search projects (paid plans)")
    psearch.add_argument("text", nargs="?", help="Words in the project name")
    psearch.add_argument("-t", "--team", help="Team GID")
    psearch.add_argument("--owner", help='"me", email, or user GID')
    psearch.add_argument("--member", help='"me", email, or user GID')
    psearch.add_argument("-c", "--completed", type=lambda v: v.lower() == "true", default=None, help="true/false")
    psearch.add_argument("--sort-by", default="modified_at", choices=AsanaClient.PROJECT_SEARCH_SORTS)
    psearch.add_argument("-l", "--limit", type=int, default=50)
    psearch.set_defaults(func=cmd_project_search)

    ooo = subparsers.add_parser("ooo", help="List, add or remove out-of-office entries")
    ooo.add_argument("-u", "--user", default="me", help='"me" or a user GID')
    ooo_sub = ooo.add_subparsers(dest="ooo_action", metavar="action")
    ooo_add = ooo_sub.add_parser("add", help="Mark out of office")
    ooo_add.add_argument("start_date", help="YYYY-MM-DD")
    ooo_add.add_argument("end_date", help="YYYY-MM-DD")
    ooo_rm = ooo_sub.add_parser("rm", help="Delete an entry")
    ooo_rm.add_argument("entry_gid", help="Out-of-office entry GID")
    ooo.set_defaults(func=cmd_ooo)

    fol = subparsers.add_parser("followers", help="Add or remove task followers")
    fol_sub = fol.add_subparsers(dest="followers_action", metavar="action", required=True)
    for name, help_text in (("add", "Add followers"), ("rm", "Remove followers")):
        p = fol_sub.add_parser(name, help=help_text)
        p.add_argument("task_gid", help="Task GID")
        p.add_argument("users", nargs="+", help='"me", email, or user GID')
    fol.set_defaults(func=cmd_followers)

    inbox = subparsers.add_parser("inbox", help="List Inbox notifications or mark them read/unread")
    inbox_sub = inbox.add_subparsers(dest="inbox_action", metavar="action")
    inbox.add_argument("-l", "--limit", type=int, default=50, help="Max notifications (1-100)")
    inbox.add_argument("--offset", help="Page token from a previous listing")
    for name, help_text in (("read", "Mark notifications read"), ("unread", "Mark unread (also unarchives)")):
        p = inbox_sub.add_parser(name, help=help_text)
        p.add_argument("gids", nargs="+", help="Notification GIDs")
    inbox.set_defaults(func=cmd_inbox)

    su = subparsers.add_parser("status-update", help="Manage status updates")
    su_sub = su.add_subparsers(dest="status_action")

    # status-update create <parent_gid> "title" --text "body" --status on_track
    su_create = su_sub.add_parser("create", help="Create status update")
    su_create.add_argument("parent_gid", help="Project or goal GID")
    su_create.add_argument("title", help="Status update title")
    su_create.add_argument("--text", required=True, help="Status update body")
    su_create.add_argument("--status", help="Status type (on_track, at_risk, off_track, on_hold, complete, achieved, partial, missed, dropped)",
                           default="on_track")
    su_create.set_defaults(func=cmd_status_update, status_action="create")

    # status-update list <parent_gid>
    su_list = su_sub.add_parser("list", help="List status updates")
    su_list.add_argument("parent_gid", help="Project or goal GID")
    su_list.add_argument("-l", "--limit", type=int, default=5)
    su_list.set_defaults(func=cmd_status_update, status_action="list")

    # status-update delete <status_update_gid>
    su_delete = su_sub.add_parser("delete", help="Delete status update")
    su_delete.add_argument("status_gid", help="Status update GID")
    su_delete.set_defaults(func=cmd_status_update, status_action="delete")

    # markdown (preview converter - no client needed)
    markdown = subparsers.add_parser("markdown", help="Preview markdown to Asana HTML conversion")
    markdown.add_argument("text", nargs="?", help="Markdown text (or pipe via stdin)")
    markdown.add_argument("--unwrap", action="store_true", help="Output without <body> wrapper")
    markdown.set_defaults(func=cmd_markdown, no_client=True)

    # goals
    goals = subparsers.add_parser("goals", help="List goals in workspace")
    goals.add_argument("-t", "--team", help="Filter by team GID")
    goals.add_argument("-p", "--time-period", dest="time_period", help="Filter by time period GID (e.g., Q1 FY26)")
    goals.add_argument("-l", "--limit", type=int, help="Show at most this many (default: all)")
    goals.add_argument("--fields", help="Comma-separated API fields to return, for --json (replaces the defaults)")
    goals.set_defaults(func=cmd_goals)

    # goal
    goal = subparsers.add_parser("goal", help="Get goal details")
    goal.add_argument("goal_gid", help="Goal GID")
    goal.add_argument("--subgoals", action="store_true", help="Include sub-goals")
    goal.set_defaults(func=cmd_goal)

    # create-goal
    create_goal = subparsers.add_parser("create-goal", help="Create a goal")
    create_goal.add_argument("name", help="Goal name")
    create_goal.add_argument("-o", "--owner", help="Owner user GID")
    create_goal.add_argument("-d", "--due", help="Due date (YYYY-MM-DD)")
    create_goal.add_argument("-s", "--start", help="Start date (YYYY-MM-DD)")
    create_goal.add_argument("--status", choices=["green", "yellow", "red", "achieved", "partial", "missed", "dropped"],
                             help="Goal status (requires metric to be set first)")
    create_goal.add_argument("-n", "--notes", help="Description")
    create_goal.set_defaults(func=cmd_create_goal)

    # update-goal
    update_goal = subparsers.add_parser("update-goal", help="Update a goal")
    update_goal.add_argument("goal_gid", help="Goal GID")
    update_goal.add_argument("--name", help="New name")
    update_goal.add_argument("-o", "--owner", help="Owner user GID")
    update_goal.add_argument("-d", "--due", help="Due date (YYYY-MM-DD)")
    update_goal.add_argument("-s", "--start", help="Start date (YYYY-MM-DD)")
    update_goal.add_argument("--status", choices=["green", "yellow", "red", "achieved", "partial", "missed", "dropped"],
                             help="Goal status (requires metric to be set first)")
    update_goal.add_argument("-n", "--notes", help="Description")
    update_goal.set_defaults(func=cmd_update_goal)

    # goal-metric
    goal_metric = subparsers.add_parser("goal-metric", help="Update goal metric progress")
    goal_metric.add_argument("goal_gid", help="Goal GID")
    goal_metric.add_argument("value", type=float, help="Current metric value")
    goal_metric.set_defaults(func=cmd_goal_metric)

    # goal-links / link-goal / unlink-goal
    goal_links = subparsers.add_parser("goal-links", help="List the work linked to a goal")
    goal_links.add_argument("goal_gid", help="Goal GID")
    goal_links.set_defaults(func=cmd_goal_links)

    link_goal = subparsers.add_parser("link-goal", help="Link a task to a goal as supporting work")
    link_goal.add_argument("goal_gid", help="Goal GID")
    link_goal.add_argument("task_gid", help="Task GID")
    link_goal.set_defaults(func=cmd_link_goal)

    unlink_goal = subparsers.add_parser("unlink-goal", help="Remove a task's link to a goal")
    unlink_goal.add_argument("goal_gid", help="Goal GID")
    unlink_goal.add_argument("task_gid", help="Task GID")
    unlink_goal.set_defaults(func=cmd_unlink_goal)

    # tables & records
    tables_p = subparsers.add_parser("tables", help="List tables in workspace")
    tables_p.set_defaults(func=cmd_tables)

    table_p = subparsers.add_parser("table", help="Show a table's columns (names, GIDs, types, enum options)")
    table_p.add_argument("table_gid", help="Table GID")
    table_p.set_defaults(func=cmd_table)

    ctable = subparsers.add_parser("create-table", help="Create a table")
    ctable.add_argument("name", help="Table name")
    ctable.set_defaults(func=cmd_create_table)

    dtable = subparsers.add_parser("delete-table", help="Delete a table and its records")
    dtable.add_argument("table_gid", help="Table GID")
    dtable.set_defaults(func=cmd_delete_table)

    acol = subparsers.add_parser("add-column", help="Add a column (workspace custom field) to a table")
    acol.add_argument("table_gid", help="Table GID")
    acol.add_argument("name", nargs="?", help="New column name")
    acol.add_argument("--type", default="text", choices=COLUMN_TYPES, help="Column type (default: text)")
    acol.add_argument("-o", "--option", action="append", help="Enum option name (repeat for each)")
    acol.add_argument("--precision", type=int, help="Decimal places for number columns (default: 0)")
    acol.add_argument("--custom-field", help="Reuse an existing global custom field GID instead")
    acol.set_defaults(func=cmd_add_column)

    def _field_args(p):
        p.add_argument("-f", "--field", action="append", metavar="COLUMN=VALUE",
                       help="Column value by column name; enum options by name (repeatable)")
        p.add_argument("--fields-json", help='JSON object of {column: value}, e.g. \'{"Stage": "Lead"}\'')

    recs = subparsers.add_parser("records", help="List every record in a table, with values")
    recs.add_argument("table_gid", help="Table GID")
    recs.add_argument("--modified-since", help="Only records modified since this ISO timestamp")
    recs.add_argument("--resolve-links", action="store_true",
                      help="Name the Asana URLs in column values (batched lookups)")
    recs.set_defaults(func=cmd_records)

    rec = subparsers.add_parser("record", help="Show a record with values and comments")
    rec.add_argument("record_gid", help="Record GID")
    rec.add_argument("--no-resolve-links", action="store_true",
                     help="Don't look up the names of Asana URLs in column values")
    rec.set_defaults(func=cmd_record)

    crec = subparsers.add_parser("create-record", help="Create a record in a table")
    crec.add_argument("name", help="Record name")
    crec.add_argument("-t", "--table", required=True, help="Table GID")
    _field_args(crec)
    crec.add_argument("--fingerprint", help="unique_fingerprint; a repeat fails with 409")
    crec.set_defaults(func=cmd_create_record)

    urec = subparsers.add_parser("update-record", help="Update a record's name or values")
    urec.add_argument("record_gid", help="Record GID")
    urec.add_argument("--name", help="New name")
    _field_args(urec)
    urec.set_defaults(func=cmd_update_record)

    uprec = subparsers.add_parser("upsert-record", help="Create a record, or update the one with the same key")
    uprec.add_argument("name", help="Record name")
    uprec.add_argument("-t", "--table", required=True, help="Table GID")
    uprec.add_argument("-k", "--key", required=True,
                       help='Column that identifies the object (e.g. "Domain"), or "name"')
    _field_args(uprec)
    uprec.add_argument("--fingerprint", help="unique_fingerprint override (default: the key value)")
    uprec.set_defaults(func=cmd_upsert_record)

    drec = subparsers.add_parser("delete-record", help="Delete a record")
    drec.add_argument("record_gid", help="Record GID")
    drec.set_defaults(func=cmd_delete_record)

    srec = subparsers.add_parser("search-records", help="Search records (Premium; indexing lags 10-60s)")
    srec.add_argument("text", nargs="?", help="Search text")
    srec.add_argument("-t", "--table", action="append", help="Limit to a table GID (repeatable)")
    srec.add_argument("-l", "--limit", type=int, default=100)
    srec.set_defaults(func=cmd_search_records)

    rcom = subparsers.add_parser("record-comment", help="Comment on a record")
    rcom.add_argument("record_gid", help="Record GID")
    rcom.add_argument("text", help="Comment text")
    rcom.set_defaults(func=cmd_record_comment)

    irec = subparsers.add_parser("import-records", help="Bulk upsert records from CSV/JSONL by a key column")
    irec.add_argument("table_gid", help="Table GID")
    irec.add_argument("file", help=".csv (header row), .jsonl, or .json array")
    irec.add_argument("-k", "--key", required=True, help='Key column (e.g. "Domain"), or "name"')
    irec.add_argument("--name-column", default="Name", help="Column holding the record name (default: Name)")
    irec.add_argument("--skip-empty", action="store_true", help="Leave a column alone when the row's cell is empty")
    irec.add_argument("--dry-run", action="store_true", help="Resolve every row, write nothing")
    irec.set_defaults(func=cmd_import_records)

    # help
    help_parser = subparsers.add_parser("help", help="Show help for a command")
    help_parser.add_argument("help_command", nargs="?", help="Command to get help for")

    # Normalize argv: move --json and -v to before the subcommand so they
    # work in any position (e.g. "asana tasks -p X --json" works like
    # "asana --json tasks -p X")
    raw_args = sys.argv[1:]
    global_flags = {"--json", "-v", "--verbose"}
    hoisted = [a for a in raw_args if a in global_flags]
    rest = [a for a in raw_args if a not in global_flags]

    # Backwards compat: rewrite `dep <gid>` -> `dep show <gid>` so the bare
    # show form keeps working alongside `dep add/rm/chain` subcommands.
    _dep_subs = {"show", "add", "rm", "chain", "-h", "--help"}
    if len(rest) >= 2 and rest[0] == "dep" and rest[1] not in _dep_subs:
        rest = [rest[0], "show"] + rest[1:]

    args = parser.parse_args(hoisted + rest)

    # Show help if no command
    if args.command is None:
        parser.print_help()
        sys.exit(0)

    # Handle 'help <command>' by delegating to that command's -h
    if args.command == "help":
        if args.help_command and args.help_command in subparsers.choices:
            subparsers.choices[args.help_command].print_help()
        else:
            parser.print_help()
        sys.exit(0)

    try:
        # Some commands don't need the Asana client
        if getattr(args, "no_client", False):
            args.func(None, args)
        else:
            client = AsanaClient()
            args.func(client, args)
    except (AsanaError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
