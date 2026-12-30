import json
from threading import Thread
from wsgiref.simple_server import make_server

import pytest
from typer.testing import CliRunner

from hfm import config, hf_client, hub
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


@pytest.fixture
def hub_requests(monkeypatch):
    seen = []

    def handle(environ, start_response):
        path = environ["PATH_INFO"]
        seen.append((environ["REQUEST_METHOD"], path))
        status = "200 OK"
        headers = [("Content-Type", "application/json")]
        if path == "/whoami-v2":
            data = {"name": "username", "orgs": [{"name": "team"}]}
        elif path == "/models":
            owner = environ["QUERY_STRING"].split("&")[0].removeprefix("author=")
            data = [{"id": f"{owner}/other", "private": True}]
        elif path == "/models/username/moved":
            status = "307 Temporary Redirect"
            headers.append(("Location", "/models/team/other"))
            data = {}
        elif path == "/models/username/gone":
            status = "404 Not Found"
            data = {}
        elif path == "/models/username/renamed":
            data = {"id": "team/other"}
        elif path in ("/models/username/files", "/models/username/redirect"):
            data = {"id": path.split("/", 2)[-1], "siblings": [{"rfilename": "file.txt"}]}
        elif path.startswith("/username/"):
            status = "302 Found"
            location = ("/api/resolve-cache/models/username/files/ref/file.txt"
                        if path.startswith("/username/files/") else "/team/other/resolve/main/file.txt")
            headers.append(("Location", location))
            data = {}
        elif path == "/api/resolve-cache/models/username/files/ref/file.txt":
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"contents"]
        else:
            data = {"id": path.split("/", 2)[-1], "private": True, "siblings": []}
        start_response(status, headers)
        return [json.dumps(data).encode()]

    with make_server("127.0.0.1", 0, handle) as endpoint:
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setattr(hf_client, "HF_API_BASE", f"http://127.0.0.1:{endpoint.server_port}")
        monkeypatch.setattr(hub, "HUB_ORIGIN", hf_client.HF_API_BASE)
        thread = Thread(target=endpoint.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield seen
        finally:
            endpoint.shutdown()
            thread.join()


def test_cli_typed_inventory_and_direct_lookup(hub_requests):
    calls = [
        ("list_repos", {}),
        ("list_repos", {"repo_type": "dataset"}),
        ("list_repos", {"repo_type": "space"}),
        ("repo_info", {"repo_id": "username/my-dataset"}),
        ("repo_info", {"repo_id": "username/my-dataset", "repo_type": "dataset"}),
        ("repo_info", {"repo_id": "username/my-model", "account": "work"}),
    ]
    requests = [
        {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
        for i, (name, args) in enumerate(calls, 1)
    ]
    result = CliRunner().invoke(
        app, ["mcp", "--read-only", "-a", "personal",
              "--allow-repo", "model:username/my-model", "--allow-repo", "dataset:username/my-dataset"],
        input="".join(json.dumps(req) + "\n" for req in requests),
    )
    assert result.exit_code == 0, result.output
    results = [json.loads(line)["result"] for line in result.stdout.splitlines()]
    texts = [r["content"][0]["text"] for r in results]
    assert [row["id"] for row in json.loads(texts[0])] == ["username/my-model"]
    assert [row["id"] for row in json.loads(texts[1])] == ["username/my-dataset"]
    assert json.loads(texts[2]) == []
    assert results[3]["isError"] and "Repository not allowed" in texts[3]
    assert json.loads(texts[4])["id"] == "username/my-dataset"
    assert results[5]["isError"] and "Account not allowed" in texts[5]
    assert hub_requests == [
        ("GET", "/whoami-v2"), ("GET", "/models/username/my-model"),
        ("GET", "/whoami-v2"), ("GET", "/datasets/username/my-dataset"),
        ("GET", "/datasets/username/my-dataset"),
    ]


def test_inventory_is_server_local_and_deduplicated(hub_requests):
    scoped = build_server(allow_repo=["model:team/shared", "model:team/shared", "model:username/gone"])
    rows = json.loads(call(scoped, "list_repos")["content"][0]["text"])
    assert rows == [{"id": "team/shared", "owner": "team", "private": True, "last_modified": ""}]
    assert hub_requests.count(("GET", "/models/team/shared")) == 1
    unrestricted = build_server()
    rows = json.loads(call(unrestricted, "list_repos")["content"][0]["text"])
    assert [r["id"] for r in rows] == ["username/other", "team/other"]
    result = call(unrestricted, "repo_info", repo_id="team/other")
    assert json.loads(result["content"][0]["text"])["id"] == "team/other"


def test_all_repo_tools_reject_before_refresh_or_local_io(monkeypatch, tmp_path):
    from hfm import accounts

    monkeypatch.setenv("HFM_ALLOW_DESTRUCTIVE", "1")
    config.save_tokens({"personal": {"expires_at": 0, "refresh_token": "expired"}})
    monkeypatch.setattr(accounts, "refresh_token", lambda _: pytest.fail("Denied repository refreshed credentials"))
    server = build_server(account="personal", allow_repo=["model:team/demo"])
    assert call(server, "list_repos", repo_type="dataset")["content"][0]["text"] == "[]"
    assert call(server, "list_repos", repo_type="models")["isError"]
    for tool in server._handle_tools_list()["tools"]:
        schema = tool["inputSchema"]
        if "repo_id" not in schema["properties"]:
            continue
        args = {key: "example" for key in schema["required"] if key != "repo_id"}
        if tool["name"] == "download_repo":
            args["local_dir"] = str(tmp_path / "output")
        cases = [{"repo_id": rid} for rid in ("team/Demo", "team/demo2", "other/demo", "team/*", None, [])]
        if tool["name"] == "set_space_secret":
            cases.append({"repo_id": "team/demo"})
        else:
            cases.extend({"repo_id": "team/demo", "repo_type": kind} for kind in ("dataset", "space", None, []))
        for target in cases:
            result = call(server, tool["name"], **target, **args)
            assert result["isError"] and result["content"][0]["text"] == "Repository not allowed by this MCP server."
    assert not (tmp_path / "output").exists()


def test_allowed_operations_preserve_tool_gates(hub_requests, monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    file = source / "example.txt"
    file.write_text("example")
    options = ["space:team/demo"]
    assert "delete_repo" not in build_server(allow_repo=options)._tools
    monkeypatch.setenv("HFM_ALLOW_DESTRUCTIVE", "1")
    assert "upload_file" not in build_server(read_only=True, allow_repo=options)._tools
    server = build_server(allow_repo=options)
    target = {"repo_id": "team/demo", "repo_type": "space"}
    for tool, args in [
        ("create_repo", target),
        ("upload_file", dict(target, local_path=str(file), path_in_repo="a/b.txt")),
        ("upload_folder", dict(target, folder_path=str(source))),
        ("download_repo", dict(target, local_dir=str(tmp_path / "dest"))),
        ("set_space_secret", {"repo_id": "team/demo", "key": "test", "value": "example"}),
        ("delete_repo", target),
    ]:
        result = call(server, tool, **args)
        assert not result.get("isError"), result
    assert hub_requests == [
        ("POST", "/repos/create"), ("PUT", "/repos/spaces/team/demo/upload/a/b.txt"),
        ("PUT", "/repos/spaces/team/demo/upload/example.txt"), ("GET", "/spaces/team/demo"),
        ("POST", "/spaces/team/demo/secrets"), ("DELETE", "/repos/team/demo"),
    ]


def test_download_accepts_own_cache_but_not_another_repository(hub_requests, tmp_path):
    server = build_server(allow_repo=["model:username/files", "model:username/redirect"])
    result = call(server, "download_repo", repo_id="username/files", local_dir=str(tmp_path / "ok"))
    assert not result.get("isError"), result
    assert (tmp_path / "ok/file.txt").read_bytes() == b"contents"
    result = call(server, "download_repo", repo_id="username/redirect", local_dir=str(tmp_path / "blocked"))
    assert result["isError"] and "outside the allowed repository" in result["content"][0]["text"]
    assert not (tmp_path / "blocked/file.txt").exists()
    assert ("GET", "/team/other/resolve/main/file.txt") not in hub_requests


def test_only_canonical_repo_and_relative_file_paths(hub_requests, tmp_path):
    server = build_server(allow_repo=["model:username/moved", "model:username/renamed"])
    for repo_id in ("username/moved", "username/renamed"):
        result = call(server, "repo_info", repo_id=repo_id)
        assert result["isError"] and "team/other" not in json.dumps(result)
    result = call(server, "upload_file", repo_id="username/moved", local_path=str(tmp_path), path_in_repo="../other")
    assert result["isError"] and "relative path" in result["content"][0]["text"]
    assert hub_requests == [("GET", "/models/username/moved"), ("GET", "/models/username/renamed")]


@pytest.mark.parametrize("entry", [
    "", "model", "model:demo", "team/demo", "model:team/", "model:/demo", "model:team/demo/sub",
    "models:team/demo", "model:team/*", "space:*/demo", "dataset:team/de?o", "model:team/..",
    "model:team/demo ", "model:team/demo.git", "model:team/demo#main", "model:team/a%2Fb",
])
def test_invalid_repo_fails_even_after_valid_entry(entry):
    result = CliRunner().invoke(app, ["mcp", "--allow-repo", "model:team/demo", "--allow-repo", entry])
    assert result.exit_code == 2
    assert "OWNER/NAME" in result.output
