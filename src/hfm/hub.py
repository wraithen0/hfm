"""Hub operations using the thin HF API client."""

import shutil
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .hf_client import HFClient, HFClientError, _repo_path

REPO_TYPES = ("model", "dataset", "space")
HUB_ORIGIN = "https://huggingface.co"


def whoami(client: HFClient) -> dict:
    user = client.whoami()
    return {
        "name": user.get("name"),
        "fullname": user.get("fullname"),
        "type": user.get("type"),
        "orgs": [o.get("name") for o in user.get("orgs", [])],
    }


def list_repos(
    client: HFClient, repo_type: str = "model", *, allowed_ids: set[str] | None = None
) -> list[dict]:
    """List repos owned by the account (personal + orgs it belongs to)."""
    user = client.whoami()
    owners = [user["name"]] + [o.get("name") for o in user.get("orgs", [])]
    out: list[dict] = []
    def add(owner: str, repo: dict) -> None:
        out.append({
            "id": repo.get("id") or repo.get("name", ""),
            "owner": owner,
            "private": repo.get("private"),
            "last_modified": str(repo.get("lastModified") or ""),
        })

    if allowed_ids is None:
        for owner in owners:
            for repo in client.list_repos(repo_type, author=owner):
                add(owner, repo)
    else:
        # Do not fetch the entire private inventory just to discard it.
        for repo_id in sorted(allowed_ids):
            owner = repo_id.split("/", 1)[0]
            if owner not in owners:
                continue
            try:
                add(owner, client.repo_info(repo_id, repo_type))
            except HFClientError as exc:
                if exc.status not in (401, 403, 404):
                    raise
    return out


def create_repo(client: HFClient, repo_id: str, repo_type: str = "model", private: bool = True) -> str:
    client.create_repo(repo_id, repo_type, private)
    return f"Repo ready: {repo_id}"


def delete_repo(client: HFClient, repo_id: str, repo_type: str = "model") -> str:
    client.delete_repo(repo_id, repo_type)
    return f"Deleted {repo_type} {repo_id}"


def repo_info(client: HFClient, repo_id: str, repo_type: str = "model") -> dict:
    info = client.repo_info(repo_id, repo_type)
    siblings = info.get("siblings", []) or []
    return {
        "id": info.get("id"),
        "private": info.get("private"),
        "sha": info.get("sha"),
        "files": [s.get("rfilename") for s in siblings][:200],
    }


def upload_file(
    client: HFClient, repo_id: str, local_path: str, path_in_repo: str, repo_type: str = "model"
) -> str:
    client.upload_file(repo_id, local_path, path_in_repo, repo_type)
    return f"Uploaded {local_path} -> {repo_id}:{path_in_repo}"


def upload_folder(client: HFClient, repo_id: str, folder_path: str, repo_type: str = "model") -> str:
    """Upload a folder by walking it and uploading each file."""
    from pathlib import Path

    folder = Path(folder_path)
    if not folder.is_dir():
        raise ValueError(f"{folder_path} is not a directory")
    for f in folder.rglob("*"):
        if f.is_file():
            rel = f.relative_to(folder).as_posix()
            client.upload_file(repo_id, str(f), rel, repo_type)
    return f"Uploaded folder {folder_path} -> {repo_id}"


def download_repo(client: HFClient, repo_id: str, repo_type: str = "model", local_dir: str | None = None) -> str:
    """Download a repo snapshot by fetching file list and downloading each."""
    target = Path(local_dir or str(Path(tempfile.gettempdir()) / "hfm-downloads" / repo_id.replace("/", "--")))
    target.mkdir(parents=True, exist_ok=True)

    info = client.repo_info(repo_id, repo_type)
    files = [s.get("rfilename") for s in info.get("siblings", []) if s.get("rfilename")]

    for fname in files:
        _download_file(client, repo_id, fname, repo_type, str(target))
    return f"Downloaded {repo_id} -> {target}"


def download_file(client: HFClient, repo_id: str, filename: str, repo_type: str = "model") -> str:
    """Download a single file to the temp cache dir."""
    target = Path(tempfile.gettempdir()) / "hfm-downloads" / repo_id.replace("/", "--")
    target.mkdir(parents=True, exist_ok=True)
    _download_file(client, repo_id, filename, repo_type, str(target))
    return f"Downloaded to cache: {target / filename}"


def _download_file(client: HFClient, repo_id: str, filename: str, repo_type: str, local_dir: str) -> None:
    """Download a single file via the HF download endpoint."""
    from .hf_client import REPO_TYPE_PLURAL

    plural = REPO_TYPE_PLURAL[repo_type]
    path = _repo_path(filename) if client.exact_repos else filename
    prefix = "" if client.exact_repos and repo_type == "model" else f"{plural}/"
    url = f"{HUB_ORIGIN}/{prefix}{repo_id}/resolve/main/{path}"

    def check_redirect(response, **kwargs):
        if not response.is_redirect:
            return
        target = urlsplit(urljoin(response.url, response.headers["Location"]))
        # Signed storage URLs and the Hub's per-repo cache serve file bytes, not repo moves.
        if target.netloc == urlsplit(HUB_ORIGIN).netloc:
            if target.path.startswith(f"/api/resolve-cache/{plural}/{repo_id}/"):
                return
        elif target.scheme == "https" and (target.hostname or "").endswith((".hf.co", ".huggingface.co")):
            return
        response.close()
        raise PermissionError("Download redirected outside the allowed repository.")

    hooks = {"response": check_redirect} if client.exact_repos else None
    resp = client.session.get(url, stream=True, timeout=120, hooks=hooks)
    resp.raise_for_status()

    out = Path(local_dir) / filename
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as f:
        shutil.copyfileobj(resp.raw, f)


def set_space_secret(client: HFClient, repo_id: str, key: str, value: str) -> str:
    client.add_space_secret(repo_id, key, value)
    return f"Secret '{key}' set on Space {repo_id}"


def move_repo(client: HFClient, from_id: str, to_id: str, repo_type: str = "model") -> str:
    client.move_repo(from_id, to_id, repo_type)
    return f"Moved {from_id} -> {to_id}"
