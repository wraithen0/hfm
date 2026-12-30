"""Thin Hugging Face Hub API client using requests — no heavy SDK dependency.

Covers the subset of the HF API that hfm needs: whoami, repo listing,
create/delete/upload/download/move, and space secrets.
All endpoints are stable REST calls documented at https://huggingface.co/docs/hub/api.
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import quote

import requests

HF_API_BASE = "https://huggingface.co/api"
REPO_TYPES = ("model", "dataset", "space")
REPO_TYPE_PLURAL = {"model": "models", "dataset": "datasets", "space": "spaces"}


class HFClientError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HF API error {status}: {body}")
        self.status = status
        self.body = body


def _repo_path(path: str) -> str:
    if "\\" in path or any(part in ("", ".", "..") for part in path.split("/")):
        raise PermissionError("Expected a relative path within the repository.")
    return quote(path, safe="/")


class HFClient:
    def __init__(self, token: str, timeout: int = 60):
        self.token = token
        self.timeout = timeout
        self.exact_repos = False
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}"})

    def _url(self, path: str) -> str:
        return f"{HF_API_BASE}/{path.lstrip('/')}"

    def _request(self, method: str, path: str, **kwargs) -> Any:
        kwargs.setdefault("timeout", self.timeout)
        if self.exact_repos:
            kwargs["allow_redirects"] = False
        resp = self.session.request(method, self._url(path), **kwargs)
        if self.exact_repos and 300 <= resp.status_code < 400:
            raise PermissionError("Repository redirects are disabled by this MCP server.")
        if resp.status_code >= 400:
            raise HFClientError(resp.status_code, resp.text)
        if resp.status_code == 204:
            return None
        return resp.json() if resp.content else None

    def get(self, path: str, **kwargs) -> Any:
        return self._request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> Any:
        return self._request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> Any:
        return self._request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs) -> Any:
        return self._request("DELETE", path, **kwargs)

    def patch(self, path: str, **kwargs) -> Any:
        return self._request("PATCH", path, **kwargs)

    # --- identity ---

    def whoami(self) -> dict:
        return self.get("/whoami-v2")

    # --- repos ---

    def list_repos(self, repo_type: str = "model", author: str | None = None) -> list[dict]:
        plural = REPO_TYPE_PLURAL[repo_type]
        if author:
            data = self.get(f"/{plural}", params={"author": author, "limit": 500})
        else:
            data = self.get(f"/{plural}", params={"limit": 500})
        if isinstance(data, list):
            return data
        return data.get("items", []) if isinstance(data, dict) else []

    def create_repo(self, repo_id: str, repo_type: str = "model", private: bool = True) -> dict:
        plural = REPO_TYPE_PLURAL[repo_type]
        return self.post(
            f"/repos/create",
            json={"name": repo_id.split("/")[-1], "repo_type": repo_type, "private": private, "organization": repo_id.split("/")[0] if "/" in repo_id else None},
        )

    def delete_repo(self, repo_id: str, repo_type: str = "model") -> None:
        self.delete(f"/repos/{repo_id}", params={"repo_type": repo_type})

    def repo_info(self, repo_id: str, repo_type: str = "model") -> dict:
        info = self.get(f"/{repo_type}s/{repo_id}")
        if self.exact_repos and info.get("id") != repo_id:
            raise PermissionError("Hub returned a different repository.")
        return info

    def move_repo(self, from_id: str, to_id: str, repo_type: str = "model") -> dict:
        return self.post(f"/repos/{from_id}/move", json={"toRepo": to_id, "repoType": repo_type})

    # --- uploads (delegated to huggingface_hub-style endpoints) ---

    def upload_file(self, repo_id: str, local_path: str, path_in_repo: str, repo_type: str = "model") -> str:
        """Upload via the HF upload endpoint (PUT /repos/{type}/{repo}/upload/{path})."""
        plural = REPO_TYPE_PLURAL[repo_type]
        if self.exact_repos:
            path_in_repo = _repo_path(path_in_repo)
        with open(local_path, "rb") as f:
            self.put(
                f"/repos/{plural}/{repo_id}/upload/{path_in_repo}",
                data=f,
                headers={"Content-Type": "application/octet-stream"},
            )
        return f"{repo_id}:{path_in_repo}"

    # --- space secrets ---

    def add_space_secret(self, repo_id: str, key: str, value: str) -> None:
        self.post(f"/spaces/{repo_id}/secrets", json={"key": key, "value": value})


def get_token_from_env() -> str | None:
    return os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_TOKEN")
