import json
from threading import Thread
from wsgiref.simple_server import make_server

import pytest
from typer.testing import CliRunner

from hfm import config, hf_client
from hfm.cli import app
from hfm.mcp_server import build_server


@pytest.fixture(autouse=True)
def profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(config, "TOKENS_FILE", tmp_path / "tokens.json")
    monkeypatch.setattr(config, "AUDIT_LOG", tmp_path / "audit.log")
    monkeypatch.setattr(hf_client, "HF_API_BASE", "offline://hub")
    monkeypatch.delenv("HFM_READ_ONLY", raising=False)
    monkeypatch.delenv("HFM_ALLOW_DESTRUCTIVE", raising=False)
    config.save_config({"default_account": "work"})
    config.save_tokens({alias: {"access_token": alias} for alias in ("personal", "work")})


def call(server, name, **arguments):
    return server._handle_tools_call({"name": name, "arguments": arguments})


def test_scoped_and_unscoped_identities_are_independent(monkeypatch):
    def identity(environ, start_response):
        assert environ["PATH_INFO"] == "/whoami-v2"
        alias = environ["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
        start_response("200 OK", [("Content-Type", "application/json")])
        return [json.dumps({"name": alias}).encode()]

    personal = build_server(read_only=True, account="personal")
    unrestricted = build_server(read_only=True)
    with make_server("127.0.0.1", 0, identity) as endpoint:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setattr(hf_client, "HF_API_BASE", f"http://127.0.0.1:{endpoint.server_port}")
        thread = Thread(target=endpoint.serve_forever, args=(0.01,))
        thread.start()
        try:
            for server, args, expected in [
                (personal, {}, "personal"),
                (unrestricted, {}, "work"),
                (personal, {"account": "personal"}, "personal"),
                (unrestricted, {"account": "personal"}, "personal"),
            ]:
                result = call(server, "whoami", **args)
                assert json.loads(result["content"][0]["text"])["name"] == expected
        finally:
            endpoint.shutdown()
            thread.join()
    assert config.load_config()["default_account"] == "work"
    assert call(unrestricted, "list_accounts")["content"][0]["text"] == "personal, work"
    audit = [json.loads(line) for line in config.AUDIT_LOG.read_text().splitlines()]
    assert [entry["account"] for entry in audit] == ["personal", "work", "personal", "personal"]


def test_every_account_tool_rejects_overrides_before_use(monkeypatch, tmp_path):
    monkeypatch.setenv("HFM_ALLOW_DESTRUCTIVE", "1")
    server = build_server(account="personal")
    tools = server._handle_tools_list()["tools"]
    assert "delete_repo" in {tool["name"] for tool in tools}
    for tool in tools:
        if tool["name"] == "list_accounts":
            continue
        schema = tool["inputSchema"]
        assert schema["properties"]["account"]["enum"] == ["personal"]
        args = {key: "example" for key in schema.get("required", [])}
        if tool["name"] == "download_repo":
            args["local_dir"] = str(tmp_path / "download")
        for alias in ("work", "unknown", "", "Personal", False, ["personal"]):
            result = call(server, tool["name"], account=alias, **args)
            assert result["isError"] is True
            assert result["content"][0]["text"] == "Account not allowed by this MCP server."
    assert not config.AUDIT_LOG.exists()
    assert not (tmp_path / "download").exists()


def test_unlink_does_not_fall_back_or_reveal_other_aliases():
    server = build_server(account="personal")
    config.save_tokens({"work": {"access_token": "work"}})
    assert call(server, "list_accounts")["content"][0]["text"] == "No accounts linked."
    result = call(server, "whoami")
    assert result["isError"] is True
    assert "unavailable" in result["content"][0]["text"]
    assert "work" not in json.dumps(result)
    assert not config.AUDIT_LOG.exists()


@pytest.mark.parametrize("flag", ["-a", "--account"])
def test_cli_read_only_discovery(flag, monkeypatch):
    monkeypatch.setenv("HFM_ALLOW_DESTRUCTIVE", "1")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_accounts"}},
    ]
    result = CliRunner().invoke(
        app, ["mcp", "--read-only", flag, "personal"],
        input="".join(json.dumps(req) + "\n" for req in requests),
    )
    assert result.exit_code == 0, result.output
    tools, aliases = [json.loads(line)["result"] for line in result.stdout.splitlines()]
    assert {tool["name"] for tool in tools["tools"]} == {"list_accounts", "whoami", "list_repos", "repo_info"}
    assert aliases["content"][0]["text"] == "personal"
    assert "work" not in result.stdout


@pytest.mark.parametrize("alias", ["missing", "", "   "])
def test_invalid_scope_stops_startup(alias):
    result = CliRunner().invoke(app, ["mcp", "-a", alias])
    assert result.exit_code == 2
    assert "linked account alias" in result.output
    assert "work" not in result.output
    assert "personal" not in result.output
