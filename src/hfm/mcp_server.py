"""MCP server exposing hfm operations to agents.

Run with `hfm mcp` (stdio transport). Safety rails:
  --account ALIAS / -a ALIAS         -> restrict discovery and calls to one alias
  --allow-repo TYPE:OWNER/NAME       -> allow only these exact repositories (repeatable)
  --read-only / HFM_READ_ONLY=1      -> only read tools are registered
  HFM_ALLOW_DESTRUCTIVE=1 or
  allow_destructive=true in config   -> enables the delete_repo tool
Account-backed operations are logged to ~/.config/hfm/audit.log.
"""

import json
import os
import re
from collections.abc import Sequence

from . import accounts, config, hub
from .minimal_mcp import MCPServer


def _repo_scope(entries: Sequence[str]) -> dict[str, set[str]]:
    allowed: dict[str, set[str]] = {}
    component = r"\w(?:[\w.-]*\w)?"
    for entry in entries:
        kind, _, repo_id = entry.partition(":")
        if (
            kind not in hub.REPO_TYPES
            or not re.fullmatch(f"{component}/{component}", repo_id, re.ASCII)
            or ".." in repo_id or "--" in repo_id or repo_id.endswith(".git")
        ):
            raise ValueError("Expected model:OWNER/NAME, dataset:OWNER/NAME or space:OWNER/NAME (no wildcards).")
        allowed.setdefault(kind, set()).add(repo_id)
    return allowed


def build_server(
    read_only: bool | None = None, *, account: str | None = None, allow_repo: Sequence[str] = ()
) -> MCPServer:
    allowed = _repo_scope(allow_repo)
    if read_only is None:
        read_only = os.environ.get("HFM_READ_ONLY") == "1"
    cfg = config.load_config()
    allow_destructive = cfg.get("allow_destructive") or os.environ.get("HFM_ALLOW_DESTRUCTIVE") == "1"

    scope = account
    account_schema: dict[str, object] = {"type": "string", "description": "Account alias (optional)"}
    if scope is not None:
        if not scope.strip() or scope not in config.load_tokens():
            raise accounts.AuthError("Choose a linked account alias. See `hfm account list`.")
        account_schema["enum"] = [scope]

    def _account(requested: str | None) -> str | None:
        if scope is None:
            return requested
        if requested is not None and requested != scope:
            raise PermissionError("Account not allowed by this MCP server.")
        return scope

    def _client(requested: str | None):
        try:
            name, client = accounts.get_client(_account(requested))
            client.exact_repos = bool(allowed)
            return name, client
        except accounts.AuthError:
            if scope is None:
                raise
            # The normal resolver lists other aliases if the selected one was unlinked.
            raise PermissionError("The selected MCP account is unavailable.") from None

    def _repo_client(requested: str | None, repo_type: str, repo_id: str):
        if allowed and (
            not isinstance(repo_type, str) or not isinstance(repo_id, str)
            or repo_id not in allowed.get(repo_type, ())
        ):
            raise PermissionError("Repository not allowed by this MCP server.")
        return _client(requested)

    mcp = MCPServer("hfm")

    def _audited(tool: str, account: str | None, args: dict):
        config.audit(tool, account, args)

    @mcp.tool(
        "list_accounts",
        "List linked Hugging Face account aliases. Use one as `account` in other tools.",
        params_schema={"type": "object", "properties": {}},
    )
    def list_accounts() -> str:
        if scope is not None:
            return scope if scope in config.load_tokens() else "No accounts linked."
        return ", ".join(accounts.list_accounts()) or "No accounts linked."

    @mcp.tool(
        "whoami",
        "Show the HF identity behind an account (username, orgs).",
        params_schema={
            "type": "object",
            "properties": {"account": account_schema},
        },
    )
    def whoami(account: str | None = None) -> str:
        name, client = _client(account)
        _audited("whoami", name, {})
        return json.dumps(hub.whoami(client))

    @mcp.tool(
        "list_repos",
        "List repos (model|dataset|space) owned by the account and its orgs. Returns JSON.",
        params_schema={
            "type": "object",
            "properties": {
                "account": account_schema,
                "repo_type": {"type": "string", "description": "model, dataset, or space"},
            },
        },
    )
    def list_repos(account: str | None = None, repo_type: str = "model") -> str:
        if allowed and repo_type not in hub.REPO_TYPES:
            raise PermissionError("Repository type not allowed by this MCP server.")
        if allowed and repo_type not in allowed:
            # An empty inventory must not refresh credentials or contact the Hub.
            alias = _account(account)
            if scope is not None and scope not in config.load_tokens():
                raise PermissionError("The selected MCP account is unavailable.")
            _audited("list_repos", accounts.resolve_account(alias), {"repo_type": repo_type})
            return "[]"
        name, client = _client(account)
        _audited("list_repos", name, {"repo_type": repo_type})
        return json.dumps(hub.list_repos(client, repo_type, allowed_ids=allowed.get(repo_type)), indent=2)

    @mcp.tool(
        "repo_info",
        "Get repo metadata and file list. Returns JSON.",
        params_schema={
            "type": "object",
            "properties": {
                "repo_id": {"type": "string", "description": "Repository ID (e.g. user/repo)"},
                "account": account_schema,
                "repo_type": {"type": "string", "description": "model, dataset, or space"},
            },
            "required": ["repo_id"],
        },
    )
    def repo_info(repo_id: str, account: str | None = None, repo_type: str = "model") -> str:
        name, client = _repo_client(account, repo_type, repo_id)
        _audited("repo_info", name, {"repo_id": repo_id, "repo_type": repo_type})
        return json.dumps(hub.repo_info(client, repo_id, repo_type), indent=2)

    if not read_only:
        @mcp.tool(
            "create_repo",
            "Create (or confirm existence of) a repo. Defaults to private.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo_id": {"type": "string"},
                    "account": account_schema,
                    "repo_type": {"type": "string"},
                    "private": {"type": "boolean"},
                },
                "required": ["repo_id"],
            },
        )
        def create_repo(repo_id: str, account: str | None = None, repo_type: str = "model", private: bool = True) -> str:
            name, client = _repo_client(account, repo_type, repo_id)
            _audited("create_repo", name, {"repo_id": repo_id, "repo_type": repo_type, "private": private})
            return hub.create_repo(client, repo_id, repo_type, private)

        @mcp.tool(
            "upload_file",
            "Upload one local file to a repo.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo_id": {"type": "string"},
                    "local_path": {"type": "string"},
                    "path_in_repo": {"type": "string"},
                    "account": account_schema,
                    "repo_type": {"type": "string"},
                },
                "required": ["repo_id", "local_path", "path_in_repo"],
            },
        )
        def upload_file(
            repo_id: str, local_path: str, path_in_repo: str, account: str | None = None, repo_type: str = "model"
        ) -> str:
            name, client = _repo_client(account, repo_type, repo_id)
            _audited("upload_file", name, {"repo_id": repo_id, "local_path": local_path, "path_in_repo": path_in_repo})
            return hub.upload_file(client, repo_id, local_path, path_in_repo, repo_type)

        @mcp.tool(
            "upload_folder",
            "Upload a local folder to a repo.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo_id": {"type": "string"},
                    "folder_path": {"type": "string"},
                    "account": account_schema,
                    "repo_type": {"type": "string"},
                },
                "required": ["repo_id", "folder_path"],
            },
        )
        def upload_folder(repo_id: str, folder_path: str, account: str | None = None, repo_type: str = "model") -> str:
            name, client = _repo_client(account, repo_type, repo_id)
            _audited("upload_folder", name, {"repo_id": repo_id, "folder_path": folder_path})
            return hub.upload_folder(client, repo_id, folder_path, repo_type)

        @mcp.tool(
            "download_repo",
            "Download a repo snapshot to a local directory.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo_id": {"type": "string"},
                    "local_dir": {"type": "string"},
                    "account": account_schema,
                    "repo_type": {"type": "string"},
                },
                "required": ["repo_id"],
            },
        )
        def download_repo(
            repo_id: str, local_dir: str | None = None, account: str | None = None, repo_type: str = "model"
        ) -> str:
            name, client = _repo_client(account, repo_type, repo_id)
            _audited("download_repo", name, {"repo_id": repo_id, "local_dir": local_dir})
            return hub.download_repo(client, repo_id, repo_type, local_dir)

        @mcp.tool(
            "set_space_secret",
            "Set a secret on a Space.",
            params_schema={
                "type": "object",
                "properties": {
                    "repo_id": {"type": "string"},
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                    "account": account_schema,
                },
                "required": ["repo_id", "key", "value"],
            },
        )
        def set_space_secret(repo_id: str, key: str, value: str, account: str | None = None) -> str:
            name, client = _repo_client(account, "space", repo_id)
            _audited("set_space_secret", name, {"repo_id": repo_id, "key": key})
            return hub.set_space_secret(client, repo_id, key, value)

        if allow_destructive:
            @mcp.tool(
                "delete_repo",
                "Permanently delete a repo. Only available when HFM_ALLOW_DESTRUCTIVE=1.",
                params_schema={
                    "type": "object",
                    "properties": {
                        "repo_id": {"type": "string"},
                        "account": account_schema,
                        "repo_type": {"type": "string"},
                    },
                    "required": ["repo_id"],
                },
            )
            def delete_repo(repo_id: str, account: str | None = None, repo_type: str = "model") -> str:
                name, client = _repo_client(account, repo_type, repo_id)
                _audited("delete_repo", name, {"repo_id": repo_id, "repo_type": repo_type})
                return hub.delete_repo(client, repo_id, repo_type)

    return mcp


if __name__ == "__main__":
    build_server().run()
