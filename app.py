import os
import json
import time
import uuid
import contextlib
import base64
from typing import Any, Dict, Optional, List, Tuple
from urllib.parse import quote, urlparse

import boto3
import requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import Scope, Receive, Send, ASGIApp


# -----------------------
# Config
# -----------------------
MCP_SHARED_TOKEN = os.environ.get("MCP_SHARED_TOKEN", "").strip()

ARTIFACT_BUCKET = os.environ.get("ARTIFACT_BUCKET", "").strip()
STATUS_TABLE = os.environ.get("STATUS_TABLE", "").strip()
STATE_MACHINE_ARN = os.environ.get("STATE_MACHINE_ARN", "").strip()

# Backward-compatible GitLab envs
LEGACY_GIT_API_BASE_URL = os.environ.get("GIT_API_BASE_URL", "").strip().rstrip("/")
LEGACY_GIT_TOKEN = os.environ.get("GIT_TOKEN", "").strip()

GITLAB_API_BASE_URL = os.environ.get("GITLAB_API_BASE_URL", LEGACY_GIT_API_BASE_URL or "https://gitlab.com/api/v4").strip().rstrip("/")
GITLAB_TOKEN = os.environ.get("GITLAB_TOKEN", LEGACY_GIT_TOKEN).strip()

GITHUB_API_BASE_URL = os.environ.get("GITHUB_API_BASE_URL", "https://api.github.com").strip().rstrip("/")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()

BITBUCKET_API_BASE_URL = os.environ.get("BITBUCKET_API_BASE_URL", "https://api.bitbucket.org/2.0").strip().rstrip("/")
BITBUCKET_TOKEN = os.environ.get("BITBUCKET_TOKEN", "").strip()

VCS_DEFAULT_PROVIDER = os.environ.get("VCS_DEFAULT_PROVIDER", "gitlab").strip().lower()

PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip()

allowed_hosts = ["localhost:*", "127.0.0.1:*"]
if PUBLIC_HOST:
    allowed_hosts.append(f"{PUBLIC_HOST}:*")


def _require(value: str, name: str) -> None:
    if not value:
        raise ValueError(f"{name} is not configured")


def _auth_ok(request: Request) -> bool:
    if not MCP_SHARED_TOKEN:
        return True
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    token = auth.split(" ", 1)[1].strip()
    return token == MCP_SHARED_TOKEN


def _s3():
    return boto3.client("s3")


def _ddb():
    return boto3.client("dynamodb")


def _sfn():
    return boto3.client("stepfunctions")


def _extract_repo_hint(repository_hint: str) -> str:
    hint = repository_hint.strip()
    if hint.startswith("http://") or hint.startswith("https://"):
        p = urlparse(hint)
        path = p.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return path
    return hint


def _normalize_provider(provider: str, repository_hint: str = "") -> str:
    p = (provider or "").strip().lower()
    if p in {"", "auto"}:
        hint = (repository_hint or "").strip().lower()
        if "bitbucket.org" in hint:
            return "bitbucket"
        if "github.com" in hint:
            return "github"
        if "/" in hint:
            if "git.epam.com" in hint or VCS_DEFAULT_PROVIDER == "gitlab":
                return VCS_DEFAULT_PROVIDER
        return VCS_DEFAULT_PROVIDER
    return p


def _detect_pipeline_candidates(entries: List[Dict[str, Any]], monorepo_project_path: str = "/") -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    base = (monorepo_project_path or "/").strip()
    normalized_prefix = "" if base in {"", "/"} else base.strip("/") + "/"

    for e in entries:
        path = e.get("path", "")
        etype = e.get("type", "")
        if etype not in {"blob", "file"}:
            continue
        if normalized_prefix and not path.startswith(normalized_prefix):
            continue

        name = path.split("/")[-1]

        if name == "Jenkinsfile":
            candidates.append({
                "path": path,
                "detected_platform": "jenkins",
                "confidence": "high",
                "reason": "Standard Jenkins pipeline file",
            })
        elif path == ".gitlab-ci.yml" or name == ".gitlab-ci.yml":
            candidates.append({
                "path": path,
                "detected_platform": "gitlab_ci",
                "confidence": "high",
                "reason": "Standard GitLab CI file",
            })
        elif path.startswith(".github/workflows/") and (path.endswith(".yml") or path.endswith(".yaml")):
            candidates.append({
                "path": path,
                "detected_platform": "github_actions",
                "confidence": "high",
                "reason": "GitHub Actions workflow file",
            })
        elif name == "azure-pipelines.yml":
            candidates.append({
                "path": path,
                "detected_platform": "azure_pipelines",
                "confidence": "high",
                "reason": "Azure Pipelines file",
            })
        elif name == "bitbucket-pipelines.yml":
            candidates.append({
                "path": path,
                "detected_platform": "bitbucket_pipelines",
                "confidence": "high",
                "reason": "Bitbucket Pipelines file",
            })
        elif name in {"buildspec.yml", "buildspec.yaml"}:
            candidates.append({
                "path": path,
                "detected_platform": "codebuild",
                "confidence": "high",
                "reason": "AWS CodeBuild buildspec",
            })

    return candidates


# -----------------------
# VCS Providers
# -----------------------
class VcsProvider:
    name = "base"

    def resolve_repository(self, repository_hint: str) -> Dict[str, Any]:
        raise NotImplementedError

    def list_repositories(self, owner_or_group: str, include_subgroups: bool = True, search: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def get_repository_tree(self, repo_id: str, ref: str = "", path: str = "", recursive: bool = True) -> Dict[str, Any]:
        raise NotImplementedError

    def get_repository_file(self, repo_id: str, file_path: str, ref: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def discover_pipeline_files(self, repo_id: str, ref: str = "", monorepo_project_path: str = "/") -> Dict[str, Any]:
        tree = self.get_repository_tree(repo_id=repo_id, ref=ref or "", path="", recursive=True)
        candidates = _detect_pipeline_candidates(tree["entries"], monorepo_project_path)
        return {"repo": tree["repo"], "ref": tree["ref"], "candidates": candidates}

    def create_or_update_branch(self, repo_id: str, source_ref: str, working_branch: str) -> Dict[str, Any]:
        raise NotImplementedError

    def commit_files(self, repo_id: str, working_branch: str, commit_message: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
        raise NotImplementedError

    def upsert_pull_request_or_merge_request(
        self,
        repo_id: str,
        working_branch: str,
        target_base_branch: str,
        title: str,
        body: str,
        mode: str = "auto",
    ) -> Dict[str, Any]:
        raise NotImplementedError


class GitLabProvider(VcsProvider):
    name = "gitlab"

    def __init__(self, api_base_url: str, token: str):
        self.api_base_url = api_base_url.rstrip("/")
        self.token = token

    def _require(self) -> None:
        _require(self.api_base_url, "GITLAB_API_BASE_URL")
        _require(self.token, "GITLAB_TOKEN")

    def _headers(self) -> Dict[str, str]:
        self._require()
        return {"PRIVATE-TOKEN": self.token}

    def _host(self) -> str:
        if "/api/" in self.api_base_url:
            return self.api_base_url.split("/api/")[0]
        return self.api_base_url

    def _api_get(self, path: str, params: Optional[Dict[str, Any]] = None, allow_404: bool = False) -> requests.Response:
        r = requests.get(f"{self.api_base_url}{path}", headers=self._headers(), params=params or {}, timeout=30)
        if allow_404 and r.status_code == 404:
            return r
        r.raise_for_status()
        return r

    def _api_post(self, path: str, json_body: Optional[Dict[str, Any]] = None, form_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        r = requests.post(
            f"{self.api_base_url}{path}",
            headers=self._headers(),
            json=json_body if form_body is None else None,
            data=form_body,
            timeout=30,
        )
        r.raise_for_status()
        return r

    def _api_put(self, path: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        r = requests.put(f"{self.api_base_url}{path}", headers=self._headers(), json=json_body or {}, timeout=30)
        r.raise_for_status()
        return r

    def _paginate(self, path: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        page = 1
        items: List[Dict[str, Any]] = []
        while True:
            merged = dict(params or {})
            merged.update({"page": page, "per_page": 100})
            r = self._api_get(path, merged)
            batch = r.json()
            if not isinstance(batch, list):
                break
            items.extend(batch)
            next_page = r.headers.get("X-Next-Page", "")
            if not next_page:
                break
            page = int(next_page)
        return items

    def _project_identity(self, project: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "platform": "gitlab",
            "host": self._host(),
            "owner_or_group": (project.get("namespace") or {}).get("full_path") or "",
            "repo_name": project.get("path") or "",
            "repo_full_name": project.get("path_with_namespace") or "",
            "repo_id": str(project.get("id")),
            "default_branch": project.get("default_branch") or "main",
            "visibility": project.get("visibility") or "unknown",
        }

    def _get_project(self, repo_id_or_path: str) -> Dict[str, Any]:
        r = self._api_get(f"/projects/{quote(repo_id_or_path, safe='')}")
        return r.json()

    def resolve_repository(self, repository_hint: str) -> Dict[str, Any]:
        hint = _extract_repo_hint(repository_hint)
        if hint.isdigit():
            r = self._api_get(f"/projects/{quote(hint, safe='')}", allow_404=True)
            if r.status_code != 404:
                project = r.json()
                return {"status": "exact_match", "matches": [{**self._project_identity(project), "match_reason": "exact_id", "confidence": "high"}]}

        if "/" in hint:
            r = self._api_get(f"/projects/{quote(hint, safe='')}", allow_404=True)
            if r.status_code != 404:
                project = r.json()
                return {"status": "exact_match", "matches": [{**self._project_identity(project), "match_reason": "exact_full_name", "confidence": "high"}]}

        results = self._paginate("/projects", {"search": hint, "simple": True})
        matches = []
        for p in results:
            full_name = (p.get("path_with_namespace") or "").lower()
            repo_name = (p.get("path") or "").lower()
            reason = "fuzzy_match"
            confidence = "low"
            if full_name == hint.lower():
                reason = "exact_full_name"
                confidence = "high"
            elif repo_name == hint.lower():
                reason = "name_match"
                confidence = "medium"
            matches.append({**self._project_identity(p), "match_reason": reason, "confidence": confidence})

        exact = [m for m in matches if m["confidence"] == "high"]
        if len(exact) == 1:
            return {"status": "exact_match", "matches": exact}
        if matches:
            return {"status": "multiple_matches", "matches": matches[:20]}
        return {"status": "not_found", "matches": []}

    def list_repositories(self, owner_or_group: str, include_subgroups: bool = True, search: str = "") -> Dict[str, Any]:
        params: Dict[str, Any] = {"include_subgroups": str(include_subgroups).lower(), "simple": True}
        if search.strip():
            params["search"] = search.strip()
        projects = self._paginate(f"/groups/{quote(owner_or_group, safe='')}/projects", params)
        return {"owner_or_group": owner_or_group, "repositories": [self._project_identity(p) for p in projects]}

    def get_repository_tree(self, repo_id: str, ref: str = "", path: str = "", recursive: bool = True) -> Dict[str, Any]:
        project = self._get_project(repo_id)
        branch = ref or project.get("default_branch") or "main"
        params: Dict[str, Any] = {"ref": branch, "recursive": str(recursive).lower()}
        if path.strip():
            params["path"] = path.strip()
        entries = self._paginate(f"/projects/{quote(repo_id, safe='')}/repository/tree", params)
        normalized = [{"path": e.get("path"), "type": "dir" if e.get("type") == "tree" else "blob"} for e in entries]
        return {"repo": self._project_identity(project), "ref": branch, "entries": normalized}

    def get_repository_file(self, repo_id: str, file_path: str, ref: str = "") -> Dict[str, Any]:
        project = self._get_project(repo_id)
        branch = ref or project.get("default_branch") or "main"
        r = self._api_get(
            f"/projects/{quote(repo_id, safe='')}/repository/files/{quote(file_path, safe='')}",
            {"ref": branch},
        )
        payload = r.json()
        content = payload.get("content", "")
        encoding = payload.get("encoding", "utf-8")
        if encoding == "base64":
            content = base64.b64decode(content).decode("utf-8", errors="replace")
            encoding = "utf-8"
        return {"repo": self._project_identity(project), "ref": branch, "file_path": file_path, "content": content, "encoding": encoding}

    def _branch_exists(self, repo_id: str, branch: str) -> bool:
        r = self._api_get(f"/projects/{quote(repo_id, safe='')}/repository/branches/{quote(branch, safe='')}", allow_404=True)
        return r.status_code != 404

    def create_or_update_branch(self, repo_id: str, source_ref: str, working_branch: str) -> Dict[str, Any]:
        project = self._get_project(repo_id)
        src = source_ref or project.get("default_branch") or "main"
        if self._branch_exists(repo_id, working_branch):
            return {"repo": self._project_identity(project), "working_branch": working_branch, "action": "already_exists"}
        self._api_post(
            f"/projects/{quote(repo_id, safe='')}/repository/branches",
            form_body={"branch": working_branch, "ref": src},
        )
        return {"repo": self._project_identity(project), "working_branch": working_branch, "action": "created"}

    def _file_exists(self, repo_id: str, file_path: str, ref: str) -> bool:
        r = self._api_get(
            f"/projects/{quote(repo_id, safe='')}/repository/files/{quote(file_path, safe='')}",
            {"ref": ref},
            allow_404=True,
        )
        return r.status_code != 404

    def commit_files(self, repo_id: str, working_branch: str, commit_message: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
        project = self._get_project(repo_id)
        actions = []
        for f in files:
            path = f["path"]
            content = f["content"]
            mode = (f.get("mode") or "upsert").lower()
            if mode == "upsert":
                action = "update" if self._file_exists(repo_id, path, working_branch) else "create"
            elif mode in {"create", "update"}:
                action = mode
            else:
                action = "update"
            actions.append({"action": action, "file_path": path, "content": content})
        r = self._api_post(
            f"/projects/{quote(repo_id, safe='')}/repository/commits",
            json_body={"branch": working_branch, "commit_message": commit_message, "actions": actions},
        )
        payload = r.json()
        return {
            "repo": self._project_identity(project),
            "working_branch": working_branch,
            "commit_sha": payload.get("id") or payload.get("short_id") or "",
            "files_changed": len(actions),
        }

    def upsert_pull_request_or_merge_request(
        self, repo_id: str, working_branch: str, target_base_branch: str, title: str, body: str, mode: str = "auto"
    ) -> Dict[str, Any]:
        project = self._get_project(repo_id)
        target = target_base_branch or project.get("default_branch") or "main"
        existing = self._paginate(
            f"/projects/{quote(repo_id, safe='')}/merge_requests",
            {"state": "opened", "source_branch": working_branch, "target_branch": target},
        )
        draft_prefix = "Draft: "
        normalized_title = title
        if mode == "draft" and not title.startswith(draft_prefix):
            normalized_title = draft_prefix + title

        if existing:
            mr = existing[0]
            iid = mr["iid"]
            r = self._api_put(
                f"/projects/{quote(repo_id, safe='')}/merge_requests/{iid}",
                {"title": normalized_title, "description": body},
            )
            payload = r.json()
            return {
                "repo": self._project_identity(project),
                "pr": {
                    "id": str(payload.get("iid")),
                    "url": payload.get("web_url"),
                    "state": "updated",
                },
            }

        if mode == "none":
            return {"repo": self._project_identity(project), "pr": {"id": "", "url": "", "state": "skipped"}}

        r = self._api_post(
            f"/projects/{quote(repo_id, safe='')}/merge_requests",
            json_body={
                "source_branch": working_branch,
                "target_branch": target,
                "title": normalized_title,
                "description": body,
                "remove_source_branch": False,
            },
        )
        payload = r.json()
        return {
            "repo": self._project_identity(project),
            "pr": {
                "id": str(payload.get("iid")),
                "url": payload.get("web_url"),
                "state": "draft" if normalized_title.startswith(draft_prefix) else "opened",
            },
        }


class GitHubProvider(VcsProvider):
    name = "github"

    def __init__(self, api_base_url: str, token: str):
        self.api_base_url = api_base_url.rstrip("/")
        self.token = token

    def _require(self) -> None:
        _require(self.api_base_url, "GITHUB_API_BASE_URL")
        _require(self.token, "GITHUB_TOKEN")

    def _headers(self) -> Dict[str, str]:
        self._require()
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _api_get(self, path: str, params: Optional[Dict[str, Any]] = None, allow_404: bool = False) -> requests.Response:
        r = requests.get(f"{self.api_base_url}{path}", headers=self._headers(), params=params or {}, timeout=30)
        if allow_404 and r.status_code == 404:
            return r
        r.raise_for_status()
        return r

    def _api_post(self, path: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        r = requests.post(f"{self.api_base_url}{path}", headers=self._headers(), json=json_body or {}, timeout=30)
        r.raise_for_status()
        return r

    def _api_patch(self, path: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        r = requests.patch(f"{self.api_base_url}{path}", headers=self._headers(), json=json_body or {}, timeout=30)
        r.raise_for_status()
        return r

    def _api_put(self, path: str, json_body: Optional[Dict[str, Any]] = None) -> requests.Response:
        r = requests.put(f"{self.api_base_url}{path}", headers=self._headers(), json=json_body or {}, timeout=30)
        r.raise_for_status()
        return r

    def _paginate(self, path: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        page = 1
        items: List[Dict[str, Any]] = []
        while True:
            merged = dict(params or {})
            merged.update({"per_page": 100, "page": page})
            r = self._api_get(path, merged)
            batch = r.json()
            if not isinstance(batch, list) or not batch:
                break
            items.extend(batch)
            if "rel=\"next\"" not in r.headers.get("Link", ""):
                break
            page += 1
        return items

    def _repo_identity(self, repo: Dict[str, Any]) -> Dict[str, Any]:
        owner = (repo.get("owner") or {}).get("login") or ""
        return {
            "platform": "github",
            "host": "https://github.com",
            "owner_or_group": owner,
            "repo_name": repo.get("name") or "",
            "repo_full_name": repo.get("full_name") or "",
            "repo_id": str(repo.get("id")),
            "default_branch": repo.get("default_branch") or "main",
            "visibility": repo.get("visibility") or ("private" if repo.get("private") else "public"),
        }

    def _get_repo(self, repo_id_or_full_name: str) -> Dict[str, Any]:
        if "/" in repo_id_or_full_name:
            r = self._api_get(f"/repos/{repo_id_or_full_name}")
        else:
            r = self._api_get(f"/repositories/{repo_id_or_full_name}")
        return r.json()

    def resolve_repository(self, repository_hint: str) -> Dict[str, Any]:
        hint = _extract_repo_hint(repository_hint)
        if hint.isdigit():
            r = self._api_get(f"/repositories/{hint}", allow_404=True)
            if r.status_code != 404:
                repo = r.json()
                return {"status": "exact_match", "matches": [{**self._repo_identity(repo), "match_reason": "exact_id", "confidence": "high"}]}

        if "/" in hint:
            r = self._api_get(f"/repos/{hint}", allow_404=True)
            if r.status_code != 404:
                repo = r.json()
                return {"status": "exact_match", "matches": [{**self._repo_identity(repo), "match_reason": "exact_full_name", "confidence": "high"}]}

        matches = []
        # Search repositories requires q=
        r = self._api_get("/search/repositories", {"q": hint, "per_page": 20})
        for repo in r.json().get("items", []):
            full_name = (repo.get("full_name") or "").lower()
            repo_name = (repo.get("name") or "").lower()
            reason = "fuzzy_match"
            confidence = "low"
            if full_name == hint.lower():
                reason = "exact_full_name"
                confidence = "high"
            elif repo_name == hint.lower():
                reason = "name_match"
                confidence = "medium"
            matches.append({**self._repo_identity(repo), "match_reason": reason, "confidence": confidence})

        exact = [m for m in matches if m["confidence"] == "high"]
        if len(exact) == 1:
            return {"status": "exact_match", "matches": exact}
        if matches:
            return {"status": "multiple_matches", "matches": matches}
        return {"status": "not_found", "matches": []}

    def list_repositories(self, owner_or_group: str, include_subgroups: bool = True, search: str = "") -> Dict[str, Any]:
        repos = self._paginate(f"/orgs/{owner_or_group}/repos", {"type": "all"})
        if not repos:
            repos = self._paginate(f"/users/{owner_or_group}/repos", {"type": "all"})
        if search.strip():
            needle = search.strip().lower()
            repos = [r for r in repos if needle in (r.get("name") or "").lower() or needle in (r.get("full_name") or "").lower()]
        return {"owner_or_group": owner_or_group, "repositories": [self._repo_identity(r) for r in repos]}

    def get_repository_tree(self, repo_id: str, ref: str = "", path: str = "", recursive: bool = True) -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        branch = ref or repo.get("default_branch") or "main"
        owner = repo["owner"]["login"]
        name = repo["name"]
        # Trees API supports recursive tree listing
        r = self._api_get(f"/repos/{owner}/{name}/git/trees/{quote(branch, safe='')}", {"recursive": 1 if recursive else 0})
        tree = r.json().get("tree", [])
        entries = []
        prefix = path.strip("/")

        for entry in tree:
            entry_path = entry.get("path", "")
            if prefix and not entry_path.startswith(prefix + "/") and entry_path != prefix:
                continue
            entries.append({"path": entry_path, "type": "dir" if entry.get("type") == "tree" else "blob"})

        return {"repo": self._repo_identity(repo), "ref": branch, "entries": entries}

    def get_repository_file(self, repo_id: str, file_path: str, ref: str = "") -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        branch = ref or repo.get("default_branch") or "main"
        owner = repo["owner"]["login"]
        name = repo["name"]
        r = self._api_get(f"/repos/{owner}/{name}/contents/{quote(file_path, safe='/')}", {"ref": branch})
        payload = r.json()
        content = payload.get("content", "")
        encoding = payload.get("encoding", "utf-8")
        if encoding == "base64":
            content = base64.b64decode(content).decode("utf-8", errors="replace")
            encoding = "utf-8"
        return {"repo": self._repo_identity(repo), "ref": branch, "file_path": file_path, "content": content, "encoding": encoding}

    def _get_ref_sha(self, owner: str, repo: str, branch: str) -> str:
        r = self._api_get(f"/repos/{owner}/{repo}/git/ref/heads/{quote(branch, safe='')}")
        return r.json()["object"]["sha"]

    def create_or_update_branch(self, repo_id: str, source_ref: str, working_branch: str) -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        owner = repo["owner"]["login"]
        name = repo["name"]
        src = source_ref or repo.get("default_branch") or "main"
        existing = self._api_get(f"/repos/{owner}/{name}/git/ref/heads/{quote(working_branch, safe='')}", allow_404=True)
        if existing.status_code != 404:
            return {"repo": self._repo_identity(repo), "working_branch": working_branch, "action": "already_exists"}
        sha = self._get_ref_sha(owner, name, src)
        self._api_post(f"/repos/{owner}/{name}/git/refs", {"ref": f"refs/heads/{working_branch}", "sha": sha})
        return {"repo": self._repo_identity(repo), "working_branch": working_branch, "action": "created"}

    def _get_file_sha(self, owner: str, repo: str, path: str, branch: str) -> str:
        r = self._api_get(f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}", {"ref": branch}, allow_404=True)
        if r.status_code == 404:
            return ""
        return r.json().get("sha", "")

    def commit_files(self, repo_id: str, working_branch: str, commit_message: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        owner = repo["owner"]["login"]
        name = repo["name"]
        last_commit_sha = ""
        for f in files:
            path = f["path"]
            content = f["content"]
            sha = self._get_file_sha(owner, name, path, working_branch)
            body = {
                "message": commit_message,
                "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
                "branch": working_branch,
            }
            if sha:
                body["sha"] = sha
            r = self._api_put(f"/repos/{owner}/{name}/contents/{quote(path, safe='/')}", body)
            payload = r.json()
            last_commit_sha = ((payload.get("commit") or {}).get("sha")) or last_commit_sha
        return {
            "repo": self._repo_identity(repo),
            "working_branch": working_branch,
            "commit_sha": last_commit_sha,
            "files_changed": len(files),
        }

    def upsert_pull_request_or_merge_request(
        self, repo_id: str, working_branch: str, target_base_branch: str, title: str, body: str, mode: str = "auto"
    ) -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        owner = repo["owner"]["login"]
        name = repo["name"]
        target = target_base_branch or repo.get("default_branch") or "main"

        open_prs = self._paginate(
            f"/repos/{owner}/{name}/pulls",
            {"state": "open", "head": f"{owner}:{working_branch}", "base": target},
        )
        if open_prs:
            pr = open_prs[0]
            updated = self._api_patch(
                f"/repos/{owner}/{name}/pulls/{pr['number']}",
                {"title": title, "body": body},
            ).json()
            return {
                "repo": self._repo_identity(repo),
                "pr": {
                    "id": str(updated.get("number")),
                    "url": updated.get("html_url"),
                    "state": "updated",
                },
            }

        if mode == "none":
            return {"repo": self._repo_identity(repo), "pr": {"id": "", "url": "", "state": "skipped"}}

        body_json = {"title": title, "body": body, "head": working_branch, "base": target}
        if mode == "draft":
            body_json["draft"] = True
        created = self._api_post(f"/repos/{owner}/{name}/pulls", body_json).json()
        return {
            "repo": self._repo_identity(repo),
            "pr": {
                "id": str(created.get("number")),
                "url": created.get("html_url"),
                "state": "draft" if created.get("draft") else "opened",
            },
        }


class BitbucketProvider(VcsProvider):
    name = "bitbucket"

    def __init__(self, api_base_url: str, token: str):
        self.api_base_url = api_base_url.rstrip("/")
        self.token = token

    def _require(self) -> None:
        _require(self.api_base_url, "BITBUCKET_API_BASE_URL")
        _require(self.token, "BITBUCKET_TOKEN")

    def _headers(self) -> Dict[str, str]:
        self._require()
        return {"Authorization": f"Bearer {self.token}"}

    def _api_get(self, path: str, params: Optional[Dict[str, Any]] = None, allow_404: bool = False) -> requests.Response:
        r = requests.get(f"{self.api_base_url}{path}", headers=self._headers(), params=params or {}, timeout=30)
        if allow_404 and r.status_code == 404:
            return r
        r.raise_for_status()
        return r

    def _paginate(self, path: str, params: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        url = f"{self.api_base_url}{path}"
        collected: List[Dict[str, Any]] = []
        query = params or {}
        while url:
            r = requests.get(url, headers=self._headers(), params=query if url.endswith(path) else None, timeout=30)
            r.raise_for_status()
            payload = r.json()
            values = payload.get("values", [])
            if isinstance(values, list):
                collected.extend(values)
            url = payload.get("next")
            query = None
        return collected

    def _repo_identity(self, repo: Dict[str, Any]) -> Dict[str, Any]:
        workspace = ((repo.get("workspace") or {}).get("slug")) or ""
        slug = repo.get("slug") or ""
        full_name = repo.get("full_name") or f"{workspace}/{slug}"
        mainbranch = (repo.get("mainbranch") or {}).get("name") or "main"
        return {
            "platform": "bitbucket",
            "host": "https://bitbucket.org",
            "owner_or_group": workspace,
            "repo_name": slug,
            "repo_full_name": full_name,
            "repo_id": full_name,
            "default_branch": mainbranch,
            "visibility": "private" if repo.get("is_private") else "public",
        }

    def _split_repo(self, repo_id_or_full_name: str) -> Tuple[str, str]:
        value = _extract_repo_hint(repo_id_or_full_name)
        if "/" not in value:
            raise ValueError("Bitbucket repository must be workspace/repo_slug")
        workspace, slug = value.split("/", 1)
        return workspace, slug

    def _get_repo(self, repo_id_or_full_name: str) -> Dict[str, Any]:
        workspace, slug = self._split_repo(repo_id_or_full_name)
        return self._api_get(f"/repositories/{workspace}/{slug}").json()

    def resolve_repository(self, repository_hint: str) -> Dict[str, Any]:
        hint = _extract_repo_hint(repository_hint)
        if "/" in hint:
            workspace, slug = self._split_repo(hint)
            r = self._api_get(f"/repositories/{workspace}/{slug}", allow_404=True)
            if r.status_code != 404:
                repo = r.json()
                return {"status": "exact_match", "matches": [{**self._repo_identity(repo), "match_reason": "exact_full_name", "confidence": "high"}]}
        # Fallback search is workspace scoped in Bitbucket; return not_found or ambiguous only if exact not supplied
        return {"status": "not_found", "matches": []}

    def list_repositories(self, owner_or_group: str, include_subgroups: bool = True, search: str = "") -> Dict[str, Any]:
        repos = self._paginate(f"/repositories/{owner_or_group}")
        if search.strip():
            needle = search.strip().lower()
            repos = [r for r in repos if needle in (r.get("slug") or "").lower() or needle in (r.get("full_name") or "").lower()]
        return {"owner_or_group": owner_or_group, "repositories": [self._repo_identity(r) for r in repos]}

    def get_repository_tree(self, repo_id: str, ref: str = "", path: str = "", recursive: bool = True) -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        branch = ref or (repo.get("mainbranch") or {}).get("name") or "main"
        workspace, slug = self._split_repo(repo["full_name"])
        start = path.strip("/")
        # Bitbucket src endpoint returns directory listing for a path
        pending = [start]
        seen = set()
        entries = []
        while pending:
            current = pending.pop(0)
            if current in seen:
                continue
            seen.add(current)
            endpoint = f"/repositories/{workspace}/{slug}/src/{quote(branch, safe='')}/"
            if current:
                endpoint += quote(current, safe='/')
            values = self._paginate(endpoint)
            for item in values:
                item_path = item.get("path") or ""
                item_type = item.get("type") or ""
                if item_type == "commit_file":
                    entries.append({"path": item_path, "type": "blob"})
                elif item_type == "commit_directory":
                    entries.append({"path": item_path, "type": "dir"})
                    if recursive:
                        pending.append(item_path)
        return {"repo": self._repo_identity(repo), "ref": branch, "entries": entries}

    def get_repository_file(self, repo_id: str, file_path: str, ref: str = "") -> Dict[str, Any]:
        repo = self._get_repo(repo_id)
        branch = ref or (repo.get("mainbranch") or {}).get("name") or "main"
        workspace, slug = self._split_repo(repo["full_name"])
        url = f"{self.api_base_url}/repositories/{workspace}/{slug}/src/{quote(branch, safe='')}/{quote(file_path, safe='/')}"
        r = requests.get(url, headers=self._headers(), timeout=30)
        r.raise_for_status()
        return {"repo": self._repo_identity(repo), "ref": branch, "file_path": file_path, "content": r.text, "encoding": "utf-8"}

    def create_or_update_branch(self, repo_id: str, source_ref: str, working_branch: str) -> Dict[str, Any]:
        raise NotImplementedError("Bitbucket write operations are not yet implemented in this MCP build.")

    def commit_files(self, repo_id: str, working_branch: str, commit_message: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
        raise NotImplementedError("Bitbucket write operations are not yet implemented in this MCP build.")

    def upsert_pull_request_or_merge_request(
        self, repo_id: str, working_branch: str, target_base_branch: str, title: str, body: str, mode: str = "auto"
    ) -> Dict[str, Any]:
        raise NotImplementedError("Bitbucket write operations are not yet implemented in this MCP build.")


def get_provider(provider: str, repository_hint: str = "") -> VcsProvider:
    normalized = _normalize_provider(provider, repository_hint)
    if normalized == "gitlab":
        return GitLabProvider(GITLAB_API_BASE_URL, GITLAB_TOKEN)
    if normalized == "github":
        return GitHubProvider(GITHUB_API_BASE_URL, GITHUB_TOKEN)
    if normalized == "bitbucket":
        return BitbucketProvider(BITBUCKET_API_BASE_URL, BITBUCKET_TOKEN)
    raise ValueError(f"Unsupported provider: {normalized}")


# -----------------------
# MCP Server
# -----------------------
mcp = FastMCP(
    name="CodeMe-MCP-EC2",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    ),
)


@mcp.tool(description="Echo (connectivity test).")
def echo(message: str) -> str:
    return f"echo: {message}"


@mcp.tool(description="Resolve a repository hint into an exact canonical repository identity.")
def resolve_repository(provider: str, repository_hint: str) -> Dict[str, Any]:
    return get_provider(provider, repository_hint).resolve_repository(repository_hint)


@mcp.tool(description="List repositories under an owner/group/workspace.")
def list_repositories(provider: str, owner_or_group: str, include_subgroups: bool = True, search: str = "") -> Dict[str, Any]:
    return get_provider(provider).list_repositories(owner_or_group, include_subgroups=include_subgroups, search=search)


@mcp.tool(description="Get the exact file tree for a repository.")
def get_repository_tree(provider: str, repo_id: str, ref: str = "", path: str = "", recursive: bool = True) -> Dict[str, Any]:
    return get_provider(provider).get_repository_tree(repo_id=repo_id, ref=ref, path=path, recursive=recursive)


@mcp.tool(description="Get one file from an exact repository.")
def get_repository_file(provider: str, repo_id: str, file_path: str, ref: str = "") -> Dict[str, Any]:
    return get_provider(provider).get_repository_file(repo_id=repo_id, file_path=file_path, ref=ref)


@mcp.tool(description="Discover candidate pipeline files in an exact repository.")
def discover_pipeline_files(provider: str, repo_id: str, ref: str = "", monorepo_project_path: str = "/") -> Dict[str, Any]:
    return get_provider(provider).discover_pipeline_files(repo_id=repo_id, ref=ref, monorepo_project_path=monorepo_project_path)


@mcp.tool(description="Create or confirm a working branch for a repository.")
def create_or_update_branch(provider: str, repo_id: str, source_ref: str, working_branch: str) -> Dict[str, Any]:
    return get_provider(provider).create_or_update_branch(repo_id=repo_id, source_ref=source_ref, working_branch=working_branch)


@mcp.tool(description="Commit one or more files to a repository branch.")
def commit_files(provider: str, repo_id: str, working_branch: str, commit_message: str, files: List[Dict[str, str]]) -> Dict[str, Any]:
    return get_provider(provider).commit_files(
        repo_id=repo_id,
        working_branch=working_branch,
        commit_message=commit_message,
        files=files,
    )


@mcp.tool(description="Open or update a pull request / merge request.")
def upsert_pull_request_or_merge_request(
    provider: str,
    repo_id: str,
    working_branch: str,
    target_base_branch: str,
    title: str,
    body: str,
    mode: str = "auto",
) -> Dict[str, Any]:
    return get_provider(provider).upsert_pull_request_or_merge_request(
        repo_id=repo_id,
        working_branch=working_branch,
        target_base_branch=target_base_branch,
        title=title,
        body=body,
        mode=mode,
    )


# Backward-compatible GitLab helpers
@mcp.tool(description="List projects under a GitLab group (backward-compatible helper).")
def gitlab_list_projects(group_id_or_path: str, per_page: int = 100) -> List[Dict[str, Any]]:
    provider = GitLabProvider(GITLAB_API_BASE_URL, GITLAB_TOKEN)
    result = provider.list_repositories(group_id_or_path)
    return result["repositories"][:per_page]


@mcp.tool(description="Get a repository file from GitLab (backward-compatible helper).")
def gitlab_get_file(project_id: str, file_path: str, ref: str = "main") -> Dict[str, Any]:
    provider = GitLabProvider(GITLAB_API_BASE_URL, GITLAB_TOKEN)
    return provider.get_repository_file(project_id, file_path, ref)


# Existing AWS batch helper tools preserved
@mcp.tool(description="Stage a per-repo artifact JSON to S3 under prefix/repo_key/artifact.json.")
def stage_repo_artifact(prefix: str, repo_key: str, artifact: Dict[str, Any]) -> Dict[str, Any]:
    _require(ARTIFACT_BUCKET, "ARTIFACT_BUCKET")
    key = f"{prefix.rstrip('/')}/{repo_key}/artifact.json"
    body = json.dumps(artifact, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    _s3().put_object(Bucket=ARTIFACT_BUCKET, Key=key, Body=body, ContentType="application/json")
    return {"bucket": ARTIFACT_BUCKET, "key": key, "bytes": len(body)}


@mcp.tool(description="Start a Step Functions batch apply execution for a given prefix.")
def start_batch_apply(prefix: str, batch_id: Optional[str] = None) -> Dict[str, Any]:
    _require(STATE_MACHINE_ARN, "STATE_MACHINE_ARN")
    if not batch_id:
        batch_id = f"batch-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    payload = {"prefix": prefix, "batchId": batch_id, "artifactBucket": ARTIFACT_BUCKET}
    r = _sfn().start_execution(stateMachineArn=STATE_MACHINE_ARN, name=batch_id, input=json.dumps(payload))
    return {"batchId": batch_id, "executionArn": r["executionArn"]}


@mcp.tool(description="Get batch status summary from DynamoDB (BatchId partition).")
def get_batch_status(batch_id: str, limit: int = 200) -> Dict[str, Any]:
    _require(STATUS_TABLE, "STATUS_TABLE")
    resp = _ddb().query(
        TableName=STATUS_TABLE,
        KeyConditionExpression="BatchId = :b",
        ExpressionAttributeValues={":b": {"S": batch_id}},
        Limit=limit,
    )
    items = resp.get("Items", [])
    summary = {"SUCCESS": 0, "FAILED": 0, "STARTED": 0, "OTHER": 0}
    for it in items:
        if it.get("RepoKey", {}).get("S") == "__BATCH__":
            continue
        st = it.get("Status", {}).get("S", "OTHER")
        summary[st] = summary.get(st, 0) + 1
    return {"batchId": batch_id, "counts": summary, "itemsReturned": len(items)}


# -----------------------
# FastAPI app
# -----------------------
@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan, redirect_slashes=False)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        if not _auth_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/healthz")
def healthz():
    return {"ok": True, "time": int(time.time())}


@app.get("/")
@app.post("/")
def root():
    return {"ok": True, "mcp": "/mcp", "health": "/healthz"}


# IMPORTANT:
# Mount MCP app at "/" so the internal default streamable_http_path "/mcp" is reachable as "/mcp"
app.mount("/", mcp.streamable_http_app())


# Handle CodeMe trailing slash behavior: rewrite /mcp/ -> /mcp at ASGI level
class StripMcpSlash:
    def __init__(self, inner: ASGIApp):
        self.inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and scope.get("path") == "/mcp/":
            scope = dict(scope)
            scope["path"] = "/mcp"
            scope["raw_path"] = b"/mcp"
        await self.inner(scope, receive, send)


app = StripMcpSlash(app)