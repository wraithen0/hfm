"""hfm CLI — manage multiple Hugging Face accounts and their repos."""

import json
import sys
from pathlib import Path

import typer

from . import accounts, config, hub

app = typer.Typer(help="Multi-account Hugging Face Hub manager.", no_args_is_help=True)
account_app = typer.Typer(help="Manage linked HF accounts.", no_args_is_help=True)
repos_app = typer.Typer(help="Repo operations across accounts.", no_args_is_help=True)
app.add_typer(account_app, name="account")
app.add_typer(repos_app, name="repos")

AccountOpt = typer.Option(None, "--account", "-a", help="Account name (default: configured default).")
RepoTypeOpt = typer.Option("model", "--type", "-t", help="Repo type: model|dataset|space.")


def _client(account: str | None):
    return accounts.get_client(account)


# ---------- account ----------

@account_app.command("register-oauth")
def register_oauth(client_id: str):
    """Store the client ID of your public OAuth app (create one at huggingface.co/settings/applications/new)."""
    cfg = config.load_config()
    cfg["oauth_client_id"] = client_id
    config.save_config(cfg)
    typer.echo("OAuth client ID saved.")


@account_app.command("add")
def add(
    name: str = typer.Argument(..., help="Local alias for this account."),
    scopes: str = typer.Option(config.DEFAULT_SCOPES, help="OAuth scopes to request."),
    set_default: bool = typer.Option(False, "--default", help="Make this the default account."),
):
    """Link a HF account via the OAuth device flow."""
    cfg = config.load_config()
    if not cfg.get("oauth_client_id"):
        typer.secho(
            "No OAuth client ID configured. Run: hfm account register-oauth <client_id>\n"
            "Create a public OAuth app (no secret) at https://huggingface.co/settings/applications/new",
            fg=typer.colors.RED,
        )
        raise typer.Exit(1)
    payload = accounts.device_flow_login(cfg["oauth_client_id"], scopes)
    accounts.store_account(name, payload)
    typer.echo(f"Account '{name}' linked.")
    if set_default or not cfg.get("default_account"):
        cfg["default_account"] = name
        config.save_config(cfg)
        typer.echo(f"Default account set to '{name}'.")


@account_app.command("list")
def list_accounts():
    """List linked accounts."""
    tokens = config.load_tokens()
    cfg = config.load_config()
    if not tokens:
        typer.echo("No accounts linked. Use `hfm account add`.")
        return
    for name, payload in sorted(tokens.items()):
        default = " (default)" if cfg.get("default_account") == name else ""
        scopes = payload.get("scope", "")
        typer.echo(f"{name}{default}  scopes=[{scopes}]")


@account_app.command("remove")
def remove(name: str):
    """Remove a linked account's tokens locally."""
    if accounts.remove_account(name):
        typer.echo(f"Account '{name}' removed.")
    else:
        typer.secho(f"Unknown account '{name}'.", fg=typer.colors.RED)
        raise typer.Exit(1)


@account_app.command("default")
def set_default(name: str):
    """Set the default account."""
    cfg = config.load_config()
    cfg["default_account"] = name
    config.save_config(cfg)
    typer.echo(f"Default account set to '{name}'.")


# ---------- repos ----------

@repos_app.command("list")
def list_repos(account: str = AccountOpt, repo_type: str = RepoTypeOpt):
    """List repos owned by the account and its orgs."""
    name, api = _client(account)
    for r in hub.list_repos(api, repo_type):
        vis = "private" if r["private"] else "public "
        typer.echo(f"{r['id']}  [{vis}]  {r['last_modified']}")


@repos_app.command("create")
def create(
    repo_id: str,
    account: str = AccountOpt,
    repo_type: str = RepoTypeOpt,
    private: bool = typer.Option(True, "--private/--public"),
):
    """Create (or confirm) a repo."""
    name, api = _client(account)
    typer.echo(hub.create_repo(api, repo_id, repo_type, private))


@repos_app.command("info")
def info(repo_id: str, account: str = AccountOpt, repo_type: str = RepoTypeOpt):
    """Show repo metadata and file list."""
    name, api = _client(account)
    typer.echo(json.dumps(hub.repo_info(api, repo_id, repo_type), indent=2))


@repos_app.command("delete")
def delete(repo_id: str, account: str = AccountOpt, repo_type: str = RepoTypeOpt, yes: bool = typer.Option(False, "--yes", "-y")):
    """Delete a repo (requires config allow_destructive=true or HFM_ALLOW_DESTRUCTIVE=1)."""
    cfg = config.load_config()
    import os

    if not (cfg.get("allow_destructive") or os.environ.get("HFM_ALLOW_DESTRUCTIVE") == "1"):
            typer.secho(
                "Refusing to delete. Enable with HFM_ALLOW_DESTRUCTIVE=1 or set allow_destructive=true in config.",
                fg=typer.colors.RED,
            )
            raise typer.Exit(1)
    if not yes and not typer.confirm(f"Delete {repo_type} '{repo_id}'? This cannot be undone."):
        raise typer.Exit(1)
    name, api = _client(account)
    typer.echo(hub.delete_repo(api, repo_id, repo_type))


@repos_app.command("upload")
def upload(
    path: Path,
    repo_id: str,
    account: str = AccountOpt,
    repo_type: str = RepoTypeOpt,
    path_in_repo: str = typer.Option(None, help="Remote path for a single file (defaults to filename)."),
):
    """Upload a file (or a folder, if --dir is a directory) to a repo."""
    if not path.exists():
        typer.secho(f"{path} does not exist", fg=typer.colors.RED)
        raise typer.Exit(1)
    name, api = _client(account)
    if path.is_dir():
        typer.echo(hub.upload_folder(api, repo_id, str(path), repo_type))
    else:
        typer.echo(hub.upload_file(api, repo_id, str(path), path_in_repo or path.name, repo_type))


@repos_app.command("download")
def download(
    repo_id: str,
    account: str = AccountOpt,
    repo_type: str = RepoTypeOpt,
    local_dir: str = typer.Option(None, help="Where to put the snapshot."),
    filename: str = typer.Option(None, help="Download a single file instead of the whole repo."),
):
    """Download a repo snapshot or a single file."""
    name, api = _client(account)
    if filename:
        typer.echo(hub.download_file(api, repo_id, filename, repo_type))
    else:
        typer.echo(hub.download_repo(api, repo_id, repo_type, local_dir))


@repos_app.command("move")
def move(from_id: str, to_id: str, account: str = AccountOpt, repo_type: str = RepoTypeOpt):
    """Rename/transfer a repo."""
    name, api = _client(account)
    typer.echo(hub.move_repo(api, from_id, to_id, repo_type))


@repos_app.command("secret")
def secret(
    repo_id: str,
    key: str,
    value: str = typer.Option(..., prompt=True, hide_input=True),
    account: str = AccountOpt,
):
    """Set a secret on a Space."""
    name, api = _client(account)
    typer.echo(hub.set_space_secret(api, repo_id, key, value))


# ---------- agents / mcp ----------

@app.command("mcp")
def run_mcp(
    read_only: bool = typer.Option(False, "--read-only", envvar="HFM_READ_ONLY"),
    account: str = typer.Option(None, "--account", "-a", help="Restrict this server to one linked alias."),
    allow_repo: list[str] = typer.Option(
        None, "--allow-repo", metavar="TYPE:OWNER/NAME",
        help="Allow one exact model, dataset, or space. Repeat for more repositories.",
    ),
):
    """Run the MCP server for agents (stdio)."""
    from .mcp_server import build_server

    try:
        mcp = build_server(read_only=read_only, account=account, allow_repo=allow_repo or ())
    except accounts.AuthError as exc:
        raise typer.BadParameter(str(exc), param_hint="--account") from exc
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--allow-repo") from exc
    mcp.run()


def main():
    app()


if __name__ == "__main__":
    main()
