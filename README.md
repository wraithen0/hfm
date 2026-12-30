# hfm — multi-account Hugging Face manager

<!-- mcp-name: io.github.wraithen0/hfm -->

Choose the Hugging Face account **per command** without switching the default. List work datasets and personal models side by side, or use the same aliases in a local MCP client.

```sh
hfm repos list -a work -t dataset
hfm repos list -a personal -t model
```

Use the [official `hf` CLI](https://huggingface.co/docs/huggingface_hub/en/guides/cli) if switching the active account with `hf auth switch` is enough. hfm is an independent [PulseOnix](https://pulseonix.xyz/about/) project, not a replacement for every Hub command. It keeps its own aliases and requires a public OAuth app to connect accounts.

[Try the browser walkthrough](https://pulseonix.xyz/projects/hfm/) · [Two-account guide](https://pulseonix.xyz/blog/hugging-face-multiple-accounts/) · [PyPI](https://pypi.org/project/hfm/)

## Try it without an account

Use Python 3.10 or newer. With [uv](https://docs.astral.sh/uv/), run it once without a permanent install:

```sh
uvx hfm account list
```

For a standalone command, use [pipx](https://pipx.pypa.io/stable/installation/):

```sh
pipx install hfm
hfm account list
hfm repos list --help
```

A fresh configuration prints `No accounts linked.` You can also inspect the MCP tools before connecting to the Hub. This Bash example sends two requests to the local server; it does not call a tool.

```bash
hfm mcp --read-only <<'JSON'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"quickstart","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
JSON
```

The second response lists `list_accounts`, `whoami`, `list_repos` and `repo_info`. For a source install, run `pipx install .` from the repository root.

## Setup

1. Create a **public OAuth app** (no client secret) at <https://huggingface.co/settings/applications/new>. It needs the device-code flow; no redirect URI is required for device flow. Copy the **Client ID**.

2. In Bash, register the public client ID and link your two accounts with read permissions. Check which account is signed into the browser before approving each prompt.

```bash
read -r -p 'Public client ID: ' client_id
hfm account register-oauth "$client_id"
hfm account add personal --scopes 'openid profile read-repos read-memberships'
hfm account add work --scopes 'openid profile read-repos read-memberships' --default
```

`personal` and `work` are local labels. Without `-a`, hfm uses the default (`work` here). With `-a personal`, only that command uses the other account. The default scopes without `--scopes` are broader and include write access.

3. Verify the aliases and compare the Space owners. Shared organization repositories can appear in both lists.

```sh
hfm account list
hfm repos list -a personal -t space
hfm repos list -a work -t space
```

## Repository management

These are separate examples, not setup steps. Write operations require additional permissions on the target repository.

```sh
hfm repos create myorg/my-model -a work
hfm repos upload ./checkpoints myorg/my-model -a work
hfm repos download myorg/my-model -t dataset --local-dir ./ds
hfm repos secret myorg/my-space MY_KEY        # prompts for value
hfm repos move old-id new-id                  # rename / transfer
```

## Agents (MCP)

Run the MCP server over stdio:

```sh
hfm mcp                          # full mode, all linked accounts
hfm mcp --read-only              # read tools, all linked accounts
hfm mcp --read-only -a personal  # read tools, personal only
```

### Restrict an agent to one account (0.1.3+)

Link `personal` first. Start the server with `-a personal` (or `--account personal`) even if your CLI default is `work`. This does not change that default.

- `list_accounts` returns only `personal`. Omit `account` on a tool call to use it automatically.
- Explicitly requesting `personal` works. Any other alias is rejected before a Hub request, including on write tools.
- An unknown or blank alias stops startup. If the alias is removed while the server runs, calls fail rather than switching accounts.

This restricts which login hfm uses, not which repositories that login can access. Shared organizations remain visible. It does not sandbox local files or other tools the agent can use. Pair it with `--read-only` to disable uploads, downloads and other write tools.

Example configuration for a stdio MCP client:

```json
{
  "mcpServers": {
    "hfm": {
      "command": "hfm",
      "args": ["mcp", "--read-only", "-a", "personal"]
    }
  }
}
```

### Limit the server to specific repositories (0.1.5+)

```sh
hfm mcp --read-only -a personal \
  --allow-repo model:username/my-model \
  --allow-repo dataset:username/my-dataset
```

Repeat `--allow-repo TYPE:OWNER/NAME` for each `model`, `dataset`, or `space`. Both the type and the full ID must match exactly, including case. Wildcards and malformed entries stop startup. Omit the flag to keep the usual account-wide access.

`list_repos` only looks up allowed repositories of the requested type owned by the account or its organizations. Ask for `repo_type: "dataset"` to list datasets; the default is `model`. Direct requests outside the list fail before the client contacts the Hub. If writes are enabled, the same limits apply to creation, transfers, Space secrets and deletion. Use the current canonical ID: scoped API calls do not follow repository redirects.

The three controls are independent: `-a` selects a login, `--allow-repo` limits repository targets and `--read-only` removes write and download tools. An allowlist does not change account discovery, `whoami`, local filesystem access or the permissions granted to the login. Use narrow Hub permissions too; [fine-grained tokens](https://huggingface.co/docs/hub/security-tokens) are a separate Hub-side control. hfm continues to use its linked OAuth accounts.

### Tools exposed

`list_accounts`, `whoami`, `list_repos`, `repo_info`; in write mode also `create_repo`, `upload_file`, `upload_folder`, `download_repo`, `set_space_secret`.

### Safety rails

- `--read-only` / `HFM_READ_ONLY=1` — write tools are not registered at all.
- `delete_repo` is only exposed when `HFM_ALLOW_DESTRUCTIVE=1` (or `allow_destructive: true` in the config file). The CLI's `hfm repos delete` requires the same.
- Account-backed MCP operations write to `~/.config/hfm/audit.log`. Keep that local log private.

Config lives in `~/.config/hfm/` (override with `HFM_CONFIG_DIR`): `config.json` (default account, OAuth client id), `tokens.json` (0600), `audit.log`.

## Notes

- OAuth access tokens are short-lived (~8 h); hfm refreshes them automatically using the stored refresh token.
- Deleting an account locally (`hfm account remove`) removes the local tokens; revoke the app authorization in your HF settings to kill server-side access.
- Only 2 dependencies: `typer` and `requests`. No heavy SDKs.
