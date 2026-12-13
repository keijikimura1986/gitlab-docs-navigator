"""GitLab Docs Navigator: dependency-free GitLab document index and web server."""

from __future__ import annotations

import json
import hashlib
import ntpath
import os
import re
import stat
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
SHARED_FILE_TYPES = {
    ".pdf": "application/pdf",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
is_reserved_windows_path = getattr(ntpath, "isreserved", lambda part: PureWindowsPath(part).is_reserved())


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Load KEY=VALUE pairs without overriding variables from the environment."""
    if not path.is_file():
        return

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_dotenv()


class GitLabError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def configured_link_branch() -> str:
    value = os.getenv("GITLAB_LINK_BRANCH", "main").strip().lower()
    return value if value in {"main", "draft"} else "main"


@dataclass(frozen=True)
class Settings:
    gitlab_url: str = os.getenv("GITLAB_URL", "").rstrip("/")
    token: str = os.getenv("GITLAB_TOKEN", "")
    group: str = os.getenv("GITLAB_GROUP", "")
    link_branch: str = field(default_factory=configured_link_branch)
    extensions: tuple[str, ...] = tuple(
        x.strip().lower()
        for x in os.getenv("DOC_EXTENSIONS", ".md,.mdx,.txt,.rst,.adoc").split(",")
        if x.strip()
    )
    max_bytes: int = int(os.getenv("DOC_MAX_BYTES", "1000000"))
    cache_ttl: int = int(os.getenv("CACHE_TTL_SECONDS", "300"))
    cache_dir: Path = field(default_factory=lambda: Path(os.getenv("CACHE_DIR", str(ROOT / ".cache"))))

    @property
    def configured(self) -> bool:
        return bool(self.gitlab_url and self.group)


class GitLabClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        query = urllib.parse.urlencode(params or {})
        url = f"{self.settings.gitlab_url}/api/v4/{path.lstrip('/')}"
        if query:
            url += "?" + query
        headers = {"User-Agent": "gitlab-docs-navigator/1.0"}
        if self.settings.token:
            headers["PRIVATE-TOKEN"] = self.settings.token
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise GitLabError(f"GitLab API {exc.code}: {detail}", status_code=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise GitLabError(f"GitLab APIへの接続に失敗しました: {exc}") from exc

    def pages(self, path: str, params: dict[str, Any] | None = None) -> list[Any]:
        result: list[Any] = []
        page = 1
        while True:
            values = self.get(path, {**(params or {}), "per_page": 100, "page": page})
            if not isinstance(values, list):
                raise GitLabError("GitLab APIから不正な一覧応答を受信しました")
            result.extend(values)
            if len(values) < 100:
                return result
            page += 1


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def heading(content: str, fallback: str) -> str:
    match = re.search(r"^\s*#\s+(.+?)\s*$", content, re.MULTILINE)
    return match.group(1).strip() if match else fallback.rsplit("/", 1)[-1]


def plain_text(content: str) -> str:
    value = re.sub(r"```.*?```", " ", content, flags=re.DOTALL)
    value = re.sub(r"`([^`]+)`", r"\1", value)
    value = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"[#>*_~|=-]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def build_document_tree(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build a stable directory tree from flat repository document paths."""
    root: dict[str, Any] = {"directories": {}, "documents": []}
    for document in documents:
        parts = [part for part in document["path"].split("/") if part]
        node = root
        for directory in parts[:-1]:
            node = node["directories"].setdefault(
                directory, {"directories": {}, "documents": []}
            )
        node["documents"].append(document)

    def serialize(node: dict[str, Any]) -> list[dict[str, Any]]:
        sorted_documents = sorted(
            node["documents"], key=lambda item: normalize(item["path"].rsplit("/", 1)[-1])
        )
        readmes = [
            {"type": "document", **document}
            for document in sorted_documents
            if normalize(document["path"].rsplit("/", 1)[-1]).startswith("readme.")
        ]
        directories = [
            {
                "type": "directory",
                "name": name,
                "children": serialize(child),
            }
            for name, child in sorted(
                node["directories"].items(), key=lambda item: normalize(item[0])
            )
        ]
        files = [
            {"type": "document", **document}
            for document in sorted_documents
            if not normalize(document["path"].rsplit("/", 1)[-1]).startswith("readme.")
        ]
        return [*readmes, *directories, *files]

    return serialize(root)


def find_group_readme(
    root_path: str, projects: list[dict[str, Any]]
) -> str | None:
    """Return the document ID used by GitLab as the top-level group README."""
    profile_path = f"{root_path}/gitlab-profile"
    profile = next(
        (
            project
            for project in projects
            if normalize(project["path"]) == normalize(profile_path)
            and normalize(project["groupPath"]) == normalize(root_path)
        ),
        None,
    )
    if not profile:
        return None
    readmes = [
        document
        for document in profile["documents"]
        if "/" not in document["path"]
        and normalize(document["path"]).startswith("readme.")
    ]
    if not readmes:
        return None
    readmes.sort(
        key=lambda document: (
            normalize(document["path"]) != "readme.md",
            normalize(document["path"]),
        )
    )
    return readmes[0]["id"]


class DocumentStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._data: dict[str, Any] | None = None
        self._branch = "main"

    def load(self, force: bool = False, branch: str | None = None) -> dict[str, Any]:
        with self._lock:
            requested_branch = branch or self._branch
            if (
                not force
                and self._data is not None
                and requested_branch == self._branch
                and time.time() - self._loaded_at < self.settings.cache_ttl
            ):
                return self._data
            if not force and self.settings.configured:
                cached = self._load_disk_cache(requested_branch)
                if cached:
                    self._data, self._loaded_at = cached
                    self._branch = requested_branch
                    return self._data
            self._data = self._fetch_gitlab(requested_branch) if self.settings.configured else self._demo(requested_branch)
            self._data["fetchedAt"] = datetime.now(timezone.utc).isoformat()
            self._branch = requested_branch
            self._loaded_at = time.time()
            if self.settings.configured:
                self._save_disk_cache(requested_branch, self._data)
            return self._data

    def _cache_signature(self) -> str:
        value = json.dumps(
            {
                "url": self.settings.gitlab_url,
                "group": self.settings.group,
                "extensions": self.settings.extensions,
                "maxBytes": self.settings.max_bytes,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _cache_file(self, branch: str) -> Path:
        return self.settings.cache_dir / f"documents-{branch}.json"

    def _load_disk_cache(self, branch: str) -> tuple[dict[str, Any], float] | None:
        path = self._cache_file(branch)
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            saved_at = float(cached["savedAt"])
            if cached["signature"] != self._cache_signature():
                return None
            if time.time() - saved_at >= self.settings.cache_ttl:
                return None
            return cached["data"], saved_at
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            return None

    def _save_disk_cache(self, branch: str, data: dict[str, Any]) -> None:
        path = self._cache_file(branch)
        temporary = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(
                    {"signature": self._cache_signature(), "savedAt": self._loaded_at, "data": data},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError:
            # A read-only filesystem should not prevent GitLab data from loading.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _fetch_gitlab(self, branch: str) -> dict[str, Any]:
        client = GitLabClient(self.settings)
        root = client.get(f"groups/{urllib.parse.quote(self.settings.group, safe='')}")
        groups = client.pages(f"groups/{root['id']}/descendant_groups")
        groups_by_id = {g["id"]: g for g in [root, *groups]}
        projects: dict[int, dict[str, Any]] = {}
        for group in groups_by_id.values():
            for project in client.pages(
                f"groups/{group['id']}/projects", {"include_subgroups": "false", "with_shared": "false"}
            ):
                projects[project["id"]] = project

        docs: dict[str, dict[str, Any]] = {}
        project_nodes: list[dict[str, Any]] = []
        for project in sorted(projects.values(), key=lambda x: x["path_with_namespace"].lower()):
            try:
                files = client.pages(
                    f"projects/{project['id']}/repository/tree",
                    {"recursive": "true", "ref": branch},
                )
            except GitLabError as exc:
                # GitLab returns 404 Tree Not Found when this repository does not
                # have the requested branch. Other repositories can still be used.
                if exc.status_code == 404:
                    continue
                raise
            project_docs = []
            for item in files:
                path = item.get("path", "")
                if item.get("type") != "blob" or not path.lower().endswith(self.settings.extensions):
                    continue
                if int(item.get("size", 0) or 0) > self.settings.max_bytes:
                    continue
                encoded_path = urllib.parse.quote(path, safe="")
                raw = client.get(
                    f"projects/{project['id']}/repository/files/{encoded_path}",
                    {"ref": branch},
                )
                import base64

                content = base64.b64decode(raw["content"]).decode("utf-8", errors="replace")
                doc_id = f"{project['id']}:{path}"
                doc = {
                    "id": doc_id,
                    "title": heading(content, path),
                    "path": path,
                    "project": project["name"],
                    "projectPath": project["path_with_namespace"],
                    "groupPath": project["namespace"]["full_path"],
                    "content": content,
                    "renderHash": hashlib.sha256(f"{branch}\0{project['path_with_namespace']}\0{content}".encode("utf-8")).hexdigest(),
                    "text": plain_text(content),
                    "webUrl": f"{project['web_url']}/-/blob/{urllib.parse.quote(branch)}/{urllib.parse.quote(path)}",
                    "linkBranch": branch,
                    "updatedAt": project.get("last_activity_at"),
                }
                docs[doc_id] = doc
                project_docs.append(self._doc_summary(doc))
            project_nodes.append(
                {
                    "id": project["id"],
                    "name": project["name"],
                    "path": project["path_with_namespace"],
                    "groupPath": project["namespace"]["full_path"],
                    "webUrl": project["web_url"],
                    "documents": project_docs,
                    "documentTree": build_document_tree(project_docs),
                }
            )
        return self._assemble(root["full_path"], root["name"], groups_by_id.values(), project_nodes, docs, "gitlab", branch)

    @staticmethod
    def _doc_summary(doc: dict[str, Any]) -> dict[str, Any]:
        return {k: doc.get(k) for k in ("id", "title", "path", "webUrl", "updatedAt")}

    def _assemble(
        self,
        root_path: str,
        root_name: str,
        groups: Any,
        projects: list[dict[str, Any]],
        docs: dict[str, dict[str, Any]],
        source: str,
        branch: str,
    ) -> dict[str, Any]:
        nodes = {
            g["full_path"]: {
                "id": g.get("id"),
                "name": g["name"],
                "path": g["full_path"],
                "groups": [],
                "projects": [],
            }
            for g in groups
        }
        nodes.setdefault(root_path, {"id": None, "name": root_name, "path": root_path, "groups": [], "projects": []})
        for path, node in sorted(nodes.items()):
            if path == root_path:
                continue
            parent = path.rsplit("/", 1)[0]
            if parent in nodes:
                nodes[parent]["groups"].append(node)
        for project in projects:
            if project["groupPath"] in nodes:
                nodes[project["groupPath"]]["projects"].append(project)
        return {
            "source": source,
            "branch": branch,
            "root": nodes[root_path],
            "homeDocumentId": find_group_readme(root_path, projects),
            "documents": docs,
            "stats": {"groups": len(nodes), "projects": len(projects), "documents": len(docs)},
        }

    def _demo(self, branch: str = "main") -> dict[str, Any]:
        samples = [
            ("100:README.md", "はじめに", "README.md", "platform", "company/platform", "# はじめに\n\nこのポータルでは社内文書を横断して確認できます。\n\n## 使い方\n\n左のナビゲーションか検索を利用してください。"),
            ("101:guides/deploy.md", "デプロイ手順", "guides/deploy.md", "operations", "company/platform/operations", "# デプロイ手順\n\n1. テストを実行します。\n2. 承認後に本番環境へデプロイします。\n\n> 障害時はロールバック手順を確認してください。"),
            ("102:policy/security.md", "セキュリティポリシー", "policy/security.md", "governance", "company/governance", "# セキュリティポリシー\n\nアクセストークンを文書やソースコードに記載しないでください。\n\n## レビュー\n\n四半期ごとに権限を見直します。"),
        ]
        docs, projects = {}, []
        for index, (doc_id, title, path, project, group_path, content) in enumerate(samples):
            doc = {"id": doc_id, "title": title, "path": path, "project": project, "projectPath": f"{group_path}/{project}", "groupPath": group_path, "content": content, "renderHash": hashlib.sha256(f"{branch}\0{group_path}/{project}\0{content}".encode("utf-8")).hexdigest(), "text": plain_text(content), "webUrl": "", "linkBranch": branch, "updatedAt": None}
            docs[doc_id] = doc
            summary = self._doc_summary(doc)
            projects.append({"id": 100 + index, "name": project, "path": doc["projectPath"], "groupPath": group_path, "webUrl": "", "documents": [summary], "documentTree": build_document_tree([summary])})
        groups = [
            {"id": 1, "name": "Company Docs", "full_path": "company"},
            {"id": 2, "name": "Platform", "full_path": "company/platform"},
            {"id": 3, "name": "Operations", "full_path": "company/platform/operations"},
            {"id": 4, "name": "Governance", "full_path": "company/governance"},
        ]
        return self._assemble("company", "Company Docs", groups, projects, docs, "demo", branch)

    def tree(self) -> dict[str, Any]:
        data = self.load()
        return {k: data[k] for k in ("source", "branch", "fetchedAt", "root", "homeDocumentId", "stats")}

    def document(self, doc_id: str) -> dict[str, Any] | None:
        return self.load()["documents"].get(doc_id)

    def search(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        terms = [normalize(x) for x in re.findall(r'"([^"]+)"|(\S+)', query) for x in x if x]
        if not terms:
            return []
        results = []
        for doc in self.load()["documents"].values():
            fields = normalize(" ".join([doc["title"], doc["path"], doc["projectPath"], doc["text"]]))
            if not all(term in fields for term in terms):
                continue
            title_field = normalize(doc["title"])
            score = sum(8 if term in title_field else 2 for term in terms)
            pos = min((fields.find(term) for term in terms if term in fields), default=0)
            text = doc["text"]
            start = max(0, min(len(text), pos) - 80)
            excerpt = text[start : start + 240]
            results.append({**self._doc_summary(doc), "project": doc["project"], "projectPath": doc["projectPath"], "excerpt": excerpt, "score": score})
        return sorted(results, key=lambda x: (-x["score"], x["title"].lower()))[:limit]


SETTINGS = Settings()
STORE = DocumentStore(SETTINGS)


app = FastAPI(title="GitLab Docs Navigator")


@app.middleware("http")
async def cache_control(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
    return response


@app.exception_handler(GitLabError)
async def gitlab_error_handler(_request: Request, exc: GitLabError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, status_code=502)


@app.exception_handler(Exception)
async def internal_error_handler(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse({"error": "サーバー内部でエラーが発生しました"}, status_code=500)


@app.get("/api/health")
def health() -> dict[str, bool]:
    return {"ok": True, "configured": SETTINGS.configured}


@app.get("/api/tree")
def tree() -> dict[str, Any]:
    return STORE.tree()


@app.get("/api/doc")
def document(id: str = Query(default="")) -> Any:
    doc = STORE.document(id)
    return doc if doc else JSONResponse({"error": "文書が見つかりません"}, status_code=404)


@app.get("/api/search")
def search(q: str = Query(default="")) -> dict[str, Any]:
    query = q.strip()
    return {"query": query, "results": STORE.search(query)}


@app.post("/api/refresh")
def refresh(branch: str = Query(default="main", pattern="^(main|draft)$")) -> dict[str, Any]:
    STORE.load(force=True, branch=branch)
    return STORE.tree()


@app.api_route("/api/shared-file", methods=["GET", "HEAD"])
def shared_file(share: str, path: str) -> FileResponse:
    shares = json.loads(os.getenv("DOC_SMB_SHARES", "{}"))
    location = shares.get(share.lower())
    parts = path.split("/")
    extension = Path(parts[-1]).suffix.lower()
    if (
        not location
        or extension not in SHARED_FILE_TYPES
        or any(
            not part
            or part.endswith((".", " "))
            or re.search(r'[\\:<>"|?*\x00-\x1f\x7f]', part)
            or is_reserved_windows_path(part)
            for part in parts
        )
    ):
        raise HTTPException(status_code=404, detail="Shared file not found")

    try:
        root = Path(location)
        if not root.is_absolute():
            raise ValueError("Expected an absolute share path")
        root = root.resolve(strict=True)
        file = root.joinpath(*parts).resolve(strict=True)
        if not file.is_relative_to(root) or file.suffix.lower() != extension:
            raise ValueError("File outside the configured share or unexpected file type")
        file_stat = file.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("Expected a regular file")
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=404, detail="Shared file not found") from None

    return FileResponse(
        file,
        stat_result=file_stat,
        media_type=SHARED_FILE_TYPES[extension],
        filename=parts[-1],
        content_disposition_type="inline" if extension == ".pdf" else "attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_not_found(path: str) -> JSONResponse:
    return JSONResponse({"error": "APIが見つかりません"}, status_code=404)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    print(f"GitLab Docs Navigator: http://{host}:{port} ({'GitLab' if SETTINGS.configured else 'demo'} mode)")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
