"""Import GitHub originals and invoke editable local Skill directories."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time
from pathlib import Path
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from functools import wraps
from threading import Event, RLock, Thread, current_thread
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field

from creatoros.skills.loader import SkillLoader, parse_skill_frontmatter


_SKILL_EDIT_LOCK = RLock()
# Local extraction may retain twenty 4 MiB references plus supporting resources.
MAX_LOCAL_SKILL_BYTES = 96 * 1024 * 1024


def _skill_io_locked(action):
    """Exclude the short shared-directory publication gap, never a model call."""
    @wraps(action)
    def locked(*args, **kwargs):
        with _SKILL_EDIT_LOCK:
            return action(*args, **kwargs)
    return locked


class SkillDigestConflict(ValueError):
    def __init__(self, current_digest: str):
        super().__init__("Skill 已被其他编辑更新，请重新读取后再保存。")
        self.current_digest = current_digest


class SkillWriteOutcomeUnknown(RuntimeError):
    """A Skill mutation may have taken effect, but its receipt is unavailable."""

    def __init__(self, skill_id: str, path: str | None = None):
        super().__init__("Skill 写入可能已生效，请先重新读取该版本及目标文件核对，不要自动重试。")
        self.skill_id = skill_id
        self.path = path

    def response(self) -> dict:
        result = {"code": "studio_outcome_unknown", "message": str(self),
                  "skill_id": self.skill_id, "outcome_unknown": True, "retryable": False}
        if self.path is not None:
            result["path"] = self.path
        return result


@contextmanager
def skill_write_outcome(skill_id: str, path: str | None = None):
    """Enter immediately before a mutation or while reading its final receipt."""
    try:
        yield
    except SkillWriteOutcomeUnknown:
        raise
    except Exception as error:
        raise SkillWriteOutcomeUnknown(skill_id, path) from error


def _validate_skill_frontmatter(content: str) -> dict:
    return parse_skill_frontmatter(content)


def declared_skill_outputs(directory: Path) -> list[str]:
    """Output claims from frozen Skill metadata, independent from its use role."""
    metadata = parse_skill_frontmatter((Path(directory) / "SKILL.md").read_text(encoding="utf-8"))
    return _declared_outputs(metadata)


def _declared_outputs(metadata: dict) -> list[str]:
    outputs = metadata.get("creatoros-outputs", [])
    if isinstance(outputs, str):
        outputs = [outputs]
    if not isinstance(outputs, list) or any(not isinstance(value, str) or value not in {"image", "video"} for value in outputs):
        raise ValueError("creatoros-outputs 只能声明 image、video。")
    if metadata.get("creatoros-output") == "social-content-pack.image-carousel":
        outputs = [*outputs, "image"]
    return sorted(set(outputs))


def _with_display_name(content: str, display_name: str) -> str:
    if not isinstance(display_name, str):
        raise ValueError("显示名称必须是字符串。")
    metadata = parse_skill_frontmatter(content)
    metadata["creatoros-display-name"] = display_name.strip()
    lines = content.splitlines(keepends=True)
    closing = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == "---")
    # The naming form only normalizes YAML; preserve the complete Markdown body.
    header = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
    renamed = "---\n" + header + "---\n" + "".join(lines[closing + 1:])
    parse_skill_frontmatter(renamed)
    return renamed


def skills_root_for(database) -> Path:
    name = database.engine.url.database
    if not name or name == ":memory:":
        raise ValueError("生产 Skill 注册需要持久化数据库或显式 skills_root。")
    path = Path(name).resolve()
    return path.parent / ("producer-skills" if path.name == "creatoros.db" else path.stem + "-producer-skills")


def github_url(value: str) -> str:
    value = value.strip().rstrip("/")
    p = urlsplit(value)
    parts = p.path.strip("/").split("/")
    if (p.scheme != "https" or p.netloc != "github.com" or p.query or p.fragment
            or len(parts) < 2 or any(not re.fullmatch(r"[\w.\-]+", s) or s in {".", ".."} for s in parts)
            or (len(parts) > 2 and (len(parts) < 4 or parts[2] != "tree"))):
        raise ValueError("请提供 https://github.com/owner/repo 或 /tree/ref/skill-path 链接。")
    if len(parts) > 3 and parts[3].startswith("-"):
        raise ValueError("Git ref 不能以 - 开头。")
    return value


def _write(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _local_registration_id(source: Path, name: str, digest: str) -> str:
    identity = os.path.normcase(str(source))
    suffix = hashlib.sha256(f"local:{identity}:{digest}".encode("utf-8")).hexdigest()[:16]
    return f"{name}--{suffix}"


def _digest(directory: Path) -> str:
    digest = hashlib.sha256()
    try:
        resolved_root = directory.resolve()
    except RuntimeError as error:
        raise ValueError("Skill 目录无法解析。") from error
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(resolved_root):
            raise ValueError("Skill 不允许符号链接或越界文件。")
        if path.is_file():
            digest.update(path.relative_to(directory).as_posix().encode())
            digest.update(b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def inherit_copy_permissions(directory: Path) -> None:
    """A published copy inherits its destination ACL, not tempfile's private ACL."""
    if os.name == "nt":
        subprocess.run(["icacls", str(directory), "/reset", "/T", "/Q"],
                       check=True, capture_output=True, timeout=30)


@_skill_io_locked
def freeze_skill(source: Path, target: Path, expected_digest: str) -> None:
    """Publish a complete copy, rejecting edits that race the copy operation."""
    source, target = Path(source), Path(target)
    if not source.is_dir() or source.is_symlink() or _digest(source) != expected_digest:
        raise ValueError("Skill 文件与本次快照不一致。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".skill-copy-", dir=target.parent) as temporary:
        staging = Path(temporary) / "copy"
        shutil.copytree(source, staging)
        if _digest(staging) != expected_digest or _digest(source) != expected_digest:
            raise ValueError("复制期间 Skill 已变化，请重新开始本次调用。")

        def matching_target_exists() -> bool:
            if not target.exists():
                return False
            if not target.is_dir() or target.is_symlink() or _digest(target) != expected_digest:
                raise ValueError("已有 Skill 快照与本次输入不一致。")
            return True

        # A Windows handle on a child without FILE_SHARE_DELETE can transiently
        # reject a directory rename with ERROR_ACCESS_DENIED (5). Limit retries
        # to this operation/code; permanent denial retains its original error.
        waits = (0.05, 0.1, 0.2)
        for attempt in range(len(waits) + 1):
            try:
                staging.rename(target)
            except OSError as error:
                if matching_target_exists():
                    return
                if os.name != "nt" or getattr(error, "winerror", None) != 5 or attempt == len(waits):
                    raise
                time.sleep(waits[attempt])
                if matching_target_exists():
                    return
                if (not staging.is_dir() or staging.is_symlink() or not source.is_dir() or source.is_symlink()
                        or _digest(staging) != expected_digest or _digest(source) != expected_digest):
                    raise ValueError("复制期间 Skill 已变化，请重新开始本次调用。")
            else:
                inherit_copy_permissions(target)
                return


class InstallReceipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    skill_path: str = Field(description="source 仓库内含 SKILL.md 的相对文件夹；根目录为 .")
    carousel_compatible: bool = Field(description="原技能是否本身要求生成图片轮播，而非 HTML/PDF/纯文本")
    compatibility_note: str = Field(min_length=1)


def _git_command(*args: str) -> list[str]:
    # Git for Windows otherwise rejects deep Skill workspaces even when
    # Python can access them. Scope this to the child process only.
    return ["git", *(["-c", "core.longpaths=true"] if os.name == "nt" else []), *args]


def _inspect_checkout(source: Path, requested_path: str | None) -> InstallReceipt:
    if requested_path:
        candidates = [source / requested_path / "SKILL.md"]
    else:
        candidates = [path for path in source.rglob("SKILL.md") if ".git" not in path.parts]
    candidates = [path for path in candidates if path.is_file()]
    if len(candidates) != 1:
        detail = "未找到 SKILL.md" if not candidates else "仓库包含多个 Skill，请提供具体 tree 路径"
        raise ValueError(detail)
    skill_file = candidates[0].resolve()
    if not skill_file.is_relative_to(source.resolve()):
        raise ValueError("Skill 路径不在下载仓库内。")
    text = skill_file.read_text(encoding="utf-8")
    compatible = bool(re.search(
        r"(?mi)^creatoros-output\s*:\s*['\"]?social-content-pack\.image-carousel['\"]?\s*$", text
    ))
    path = skill_file.parent.relative_to(source).as_posix() or "."
    note = ("声明 CreatorOS 图片轮播产物契约。" if compatible else
            "未声明 creatoros-output: social-content-pack.image-carousel；可安装但不可绑定生产。")
    return InstallReceipt(skill_path=path, carousel_compatible=compatible, compatibility_note=note)


class GitSkillInstaller:
    """Download committed GitHub files and inspect a declared production contract."""

    def __init__(self, timeout_seconds: float = 120):
        self.timeout_seconds = timeout_seconds

    def _git(self, args: list[str], cwd: Path | None = None):
        try:
            subprocess.run(_git_command(*args), cwd=cwd, check=True, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=self.timeout_seconds)
        except FileNotFoundError as error:
            raise ValueError("未找到 git CLI。") from error
        except subprocess.TimeoutExpired as error:
            raise ValueError("下载 GitHub Skill 超时。") from error
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or error.stdout or "Git 命令失败").strip()[-1000:]
            raise ValueError(detail) from error

    def install(self, url: str, directory: Path, cancel: Event) -> InstallReceipt:
        url = github_url(url)
        parts = url.split("/")
        repo_url = "/".join(parts[:5])
        ref = parts[6] if len(parts) > 5 else None
        requested_path = "/".join(parts[7:]) if len(parts) > 7 else None
        source = directory / "source"
        if cancel.is_set():
            raise ValueError("安装已中断。")
        source.mkdir()
        self._git(["init", str(source)])
        self._git(["remote", "add", "origin", repo_url], cwd=source)
        requested = f"+{ref}:refs/remotes/origin/{ref}" if ref else "HEAD"
        self._git(["fetch", "--depth", "1", "origin", requested], cwd=source)
        self._git(["checkout", "--detach", "FETCH_HEAD"], cwd=source)
        if cancel.is_set():
            raise ValueError("安装已中断。")
        return _inspect_checkout(source, requested_path)


class ProducerSkillCatalog:
    """已安装 Skill 目录：角色（mind/production/legacy_end_to_end）与产物能力分离。

    旧注册记录没有 role 键，读取时映射为 legacy_end_to_end；不回写历史文件。
    """

    ROLES = frozenset({"mind", "production", "legacy_end_to_end"})
    PRODUCIBLE_ROLES = frozenset({"production", "legacy_end_to_end"})
    BUILTIN_ID = "knowledge-to-carousel"
    MAX_BROWSE_FILES = 500
    MAX_BROWSE_ENTRIES = 2_000
    MAX_TEXT_BYTES = 512 * 1024
    MAX_IMAGE_BYTES = 16 * 1024 * 1024
    MAX_IMAGE_PIXELS = 40_000_000
    _TEXT_SUFFIXES = frozenset({".txt", ".py", ".sh", ".bash", ".ps1", ".js", ".ts", ".jsx",
                                ".tsx", ".sql", ".css", ".html", ".json", ".yaml", ".yml",
                                ".toml", ".ini", ".csv", ".xml", ".md"})
    _IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
    _IMAGE_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp",
                         "GIF": "image/gif"}

    def __init__(self, root: Path, project_root: Path | None = None):
        from creatoros.config import PROJECT_ROOT
        self.root = Path(root).resolve()
        self.project_root = project_root or PROJECT_ROOT

    @classmethod
    def _role(cls, data: dict):
        # 键缺失 = 0005 之前的旧记录；键存在但为 None = 安装时明确未分类。
        if "role" not in data:
            return "legacy_end_to_end"
        role = data["role"]
        if role is not None and role not in cls.ROLES:
            raise ValueError(f"Skill 角色无效：{role}")
        return role

    @classmethod
    def _producible(cls, data: dict) -> bool:
        # 当前执行/验收器只支持图片轮播；新制作 Skill 未接入适配前不可生产。
        return bool(data["carousel_compatible"]) and cls._role(data) in cls.PRODUCIBLE_ROLES

    @_skill_io_locked
    def reference_metadata(self, reference: str) -> dict:
        """Small version label for exact IDs, without hashing assets/scripts."""
        from .skill_versions import version_metadata

        if reference == self.BUILTIN_ID:
            return {"id": reference, "name": "知识点轮播", "version_number": None, "version_status": None}
        data = self._record(reference)
        version = version_metadata(data)
        directory = self.root / "working" / data["id"]
        if directory.is_symlink() or not directory.resolve().is_relative_to(self.root):
            raise ValueError("本地 Skill 路径越界。")
        path = directory / "SKILL.md"
        if path.is_symlink():
            raise ValueError("本地 Skill 文件不可为符号链接。")
        frontmatter = parse_skill_frontmatter(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return {"id": reference, "name": frontmatter.get("creatoros-display-name") or frontmatter.get("name") or data.get("name", reference),
                "version_number": version["version_number"], "version_status": version["version_status"]}

    @_skill_io_locked
    def summary(self, reference: str) -> dict:
        """Browse one exact edition without resolving or hashing its assets."""
        from .skill_versions import version_metadata

        if reference == self.BUILTIN_ID:
            item = self._builtin_summary()
            if not (Path(item["local_path"]) / "SKILL.md").is_file():
                raise ValueError("内置 Skill 正文不可用。")
            return {**item, "family_id": reference, "version_number": 1,
                    "version_status": "released"}

        data = self._record(reference)
        edition = version_metadata(data)
        directory = self.root / "working" / data["id"]
        if not directory.exists() and not self._is_link_or_reparse(directory):
            directory = self.root / "versions" / data["id"]
            baseline = data.get("release_digest", data["digest"])
            if (not directory.exists() and not self._is_link_or_reparse(directory)
                    and isinstance(baseline, str) and re.fullmatch(r"[a-f0-9]{64}", baseline)):
                directory = self.root / "version-baselines" / data["id"] / baseline
        path = directory / "SKILL.md"
        if (self._is_link_or_reparse(directory) or self._is_link_or_reparse(path)
                or not path.resolve().is_relative_to(self.root) or not path.is_file()):
            raise ValueError("本地 Skill 正文不可用。")
        metadata = parse_skill_frontmatter(path.read_text(encoding="utf-8"))
        compatible = metadata.get("creatoros-output") == "social-content-pack.image-carousel"
        outputs = _declared_outputs(metadata)
        role = self._role(data)
        return {"id": data["id"], **edition, "name": metadata["name"],
                "display_name": metadata.get("creatoros-display-name") or metadata["name"],
                "description": metadata["description"], "role": role, "carousel_compatible": compatible,
                "compatibility_note": data.get("compatibility_note", ""),
                "commit": data.get("commit"), "github_url": data.get("github_url"), "outputs": outputs,
                "capabilities": {"outputs": outputs},
                "producible": compatible and role in self.PRODUCIBLE_ROLES and edition["version_status"] == "released"}

    def check_research_reference(self, skill_id: str, *, require_production: bool) -> None:
        """Observe availability without restoring or hashing the Skill checkout."""
        item = self.summary(skill_id)
        if require_production and not item["producible"]:
            raise ValueError("当前栏目绑定的 Skill 不可用于生产。")

    @_skill_io_locked
    def describe(self, reference: str) -> dict:
        """An ID names one exact released version or an editable candidate."""
        from .skill_versions import version_metadata

        data = self._record(reference)
        directory, initial_digest = self._checked_working_directory(data)
        skill = next((s for s in SkillLoader([directory]).discover()
                      if s.path == directory / "SKILL.md"), None)
        if skill is None:
            raise ValueError("本地 Skill 缺少有效 name/description 的 SKILL.md。")
        receipt = _inspect_checkout(directory, ".")
        outputs = declared_skill_outputs(directory)
        current_digest = _digest(directory)
        if current_digest != initial_digest:
            raise ValueError("Skill 读取期间已变化，请先重新读取后再操作。")
        current = {**data, **version_metadata(data), "name": skill.name, "display_name": skill.display_name or skill.name, "description": skill.description,
                   "source_digest": data["digest"], "digest": current_digest,
                   "local_path": str(directory), "role": self._role(data),
                   "carousel_compatible": receipt.carousel_compatible,
                   "compatibility_note": receipt.compatibility_note}
        # Existing carousel contracts retain their image capability. Output
        # declarations do not change the legacy carousel binding gate.
        outputs = sorted(set(outputs) | ({"image"} if self._producible(current) else set()))
        return {**current, "outputs": outputs, "capabilities": {"outputs": outputs},
                "producible": self._producible(current) and current["version_status"] == "released"}

    def _builtin_summary(self):
        return {"id": self.BUILTIN_ID, "name": self.BUILTIN_ID,
                "description": "把知识点转成图片轮播", "carousel_compatible": True,
                "compatibility_note": "内置生产技能", "commit": None, "github_url": None,
                "role": "legacy_end_to_end", "producible": True,
                "outputs": ["image"], "capabilities": {"outputs": ["image"]},
                "local_path": str(self.project_root / "creatoros" / "skills" / self.BUILTIN_ID)}

    def list(self, *, _described=None):
        items = [self._builtin_summary()]
        families = {}
        for path in sorted((self.root / "registry").glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            try:
                described = self.describe(data["id"])
                if _described is not None:
                    _described[data["id"]] = described
                if described["version_status"] == "candidate":
                    continue
                family = described["family_id"]
                previous = families.get(family)
                if previous is None or described["version_number"] > previous["version_number"]:
                    families[family] = described
            except (ValueError, OSError) as error:
                items.append({**data, "role": self._role(data), "producible": False,
                              "local_path": str(self.root / "working" / data["id"]),
                              "local_error": str(error)})
        return [*items, *families.values()]

    @_skill_io_locked
    def list_all_skill_versions(self):
        """Enumerate once per request; no result survives the catalog read."""
        from .skill_versions import _records, list_versions

        described = {}
        representatives = self.list(_described=described)
        records = list(_records(self))
        items = {}
        for representative in representatives:
            identity = representative["id"]
            if identity == self.BUILTIN_ID:
                items[identity] = {**representative, "family_id": identity,
                    "version_number": 1, "version_status": "released",
                    "digest": self.list_skill_files(identity)["digest"]}
            else:
                for item in list_versions(self, identity, _described=described, _registry_records=records)["items"]:
                    items[item["id"]] = item
        return list(items.values())

    @_skill_io_locked
    def create_skill_candidate(self, skill_id: str, expected_digest: str, request_id: str, *, creator_id: str | None = None) -> dict:
        from .skill_versions import create_candidate
        return create_candidate(self, skill_id, expected_digest, request_id, creator_id=creator_id)

    @_skill_io_locked
    def list_skill_versions(self, skill_id: str) -> dict:
        from .skill_versions import list_versions
        return list_versions(self, skill_id)

    @_skill_io_locked
    def publish_skill_candidate(self, skill_id: str, expected_digest: str) -> dict:
        """Keep an explicitly confirmed immutable edition; trial is optional."""
        from .skill_versions import publish_candidate
        return publish_candidate(self, skill_id, expected_digest)

    @_skill_io_locked
    def create_skill_candidate_from_directory(self, skill_id: str, expected_digest: str,
                                              source_directory: Path, request_id: str) -> dict:
        from .skill_versions import create_candidate_from_directory
        return create_candidate_from_directory(self, skill_id, expected_digest, source_directory, request_id)

    @_skill_io_locked
    def same_skill_family(self, first_id: str, second_id: str) -> bool:
        from .skill_versions import version_metadata
        if self.BUILTIN_ID in {first_id, second_id}:
            return first_id == second_id
        # Identity checks must not rehash every asset in every bound version.
        return (version_metadata(self._record(first_id))["family_id"]
                == version_metadata(self._record(second_id))["family_id"])

    def read_skill_page(self, skill_id: str, *, offset: int = 0, limit: int = 2000) -> dict:
        """Read one bounded page of a registered Skill's SKILL.md without repairing files."""
        if offset < 0 or not 1 <= limit <= 4000:
            raise ValueError("Skill 正文分页参数无效。")
        directory, item, skill = self._readable_skill_directory(skill_id)
        skill_file = directory / "SKILL.md"
        content = skill_file.read_text(encoding="utf-8")
        page = content[offset:offset + limit]
        has_more = offset + len(page) < len(content)
        return {**item, "name": skill.name, "display_name": skill.display_name or skill.name, "description": skill.description,
                "content": page, "page": {"offset": offset, "limit": limit,
                                             "total_chars": len(content), "has_more": has_more,
                                             "next_offset": offset + len(page) if has_more else None}}

    @staticmethod
    def _is_link_or_reparse(path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)

    @staticmethod
    def _sensitive_skill_path(relative: Path) -> bool:
        parts = relative.parts
        if any(part.startswith(".") or part.lower() in {"secrets", "credentials"} for part in parts):
            return True
        name = parts[-1].lower()
        return (name in {"id_rsa", "id_ed25519", "credentials", "secrets.json"}
                or name.startswith(".env")
                or Path(name).suffix in {".pem", ".key", ".p12", ".pfx", ".sqlite", ".db"})

    @_skill_io_locked
    def _readable_skill_directory(self, skill_id: str):
        """Resolve only an explicitly registered working copy or the fixed built-in Skill."""
        if skill_id == self.BUILTIN_ID:
            base = self.project_root.resolve()
            managed_root = self.project_root / "creatoros" / "skills"
            directory = managed_root / skill_id
            item = {"id": skill_id, "role": "legacy_end_to_end", "editable": False}
            if self._is_link_or_reparse(self.project_root / "creatoros"):
                raise ValueError("Skill 受管目录路径无效。")
        else:
            if not isinstance(skill_id, str) or not re.fullmatch(r"[a-z0-9-]+--[a-f0-9]{16}", skill_id):
                raise ValueError("请提供目录返回的 Skill ID。")
            base = self.root
            registry_root = self.root / "registry"
            if (self._is_link_or_reparse(registry_root) or not registry_root.is_dir()
                    or not registry_root.resolve().is_relative_to(self.root)):
                raise ValueError("Skill 注册目录路径无效。")
            record_path = registry_root / f"{skill_id}.json"
            if (self._is_link_or_reparse(record_path) or not record_path.is_file()
                    or record_path.stat().st_size > 128 * 1024):
                raise ValueError("生产 Skill 未登记。")
            try:
                data = json.loads(record_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeError) as error:
                raise ValueError("Skill 注册记录无效。") from error
            if (not isinstance(data, dict) or data.get("id") != skill_id
                    or not isinstance(data.get("digest"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", data["digest"])):
                raise ValueError("Skill 注册记录与 ID 不匹配。")
            directory = self.root / "working" / skill_id
            managed_root = self.root / "working"
            from .skill_versions import version_metadata
            item = {"id": skill_id, "role": self._role(data), "editable": True, **version_metadata(data)}

        if (self._is_link_or_reparse(managed_root) or not managed_root.is_dir()
                or not managed_root.resolve().is_relative_to(base)):
            raise ValueError("Skill 受管目录不存在或路径无效。")
        if (self._is_link_or_reparse(directory) or not directory.is_dir()
                or not directory.resolve().is_relative_to(managed_root.resolve())):
            raise ValueError("Skill 工作目录不存在或路径无效。")
        skill_file = directory / "SKILL.md"
        if (self._is_link_or_reparse(skill_file) or not skill_file.is_file()
                or skill_file.resolve().parent != directory.resolve()):
            raise ValueError("Skill 正文文件不存在或路径无效。")
        from creatoros.skills.loader import SkillLoader
        skill = SkillLoader([directory])._read_metadata(skill_file)
        if skill is None:
            raise ValueError("本地 Skill 缺少有效 name/description 的 SKILL.md。")
        return directory, item, skill

    def list_skill_files(self, skill_id: str) -> dict:
        with _SKILL_EDIT_LOCK:
            return self._list_skill_files_locked(skill_id)

    def _list_skill_files_locked(self, skill_id: str) -> dict:
        directory, item, skill = self._readable_skill_directory(skill_id)
        files = []
        entries = 0
        for current, dirs, names in os.walk(directory, topdown=True, followlinks=False):
            parent = Path(current)
            visible_dirs = []
            for name in dirs:
                relative = (parent / name).relative_to(directory)
                if self._sensitive_skill_path(relative):
                    continue
                entries += 1
                if entries > self.MAX_BROWSE_ENTRIES:
                    raise ValueError("Skill 文件过多，无法安全展示。")
                child = parent / name
                if self._is_link_or_reparse(child) or not child.resolve().is_relative_to(directory.resolve()):
                    raise ValueError("Skill 包含不支持的链接或越界目录。")
                visible_dirs.append(name)
            dirs[:] = visible_dirs
            for name in names:
                path = parent / name
                relative = path.relative_to(directory)
                if self._sensitive_skill_path(relative):
                    continue
                entries += 1
                if entries > self.MAX_BROWSE_ENTRIES:
                    raise ValueError("Skill 文件过多，无法安全展示。")
                if self._is_link_or_reparse(path) or not path.is_file() or not path.resolve().is_relative_to(directory.resolve()):
                    raise ValueError("Skill 包含不支持的链接或越界文件。")
                suffix = path.suffix.lower()
                kind = "markdown" if suffix == ".md" else (
                    "text" if suffix in self._TEXT_SUFFIXES else
                    "image" if suffix in self._IMAGE_SUFFIXES else "unsupported")
                files.append({"path": relative.as_posix(), "kind": kind, "size": path.stat().st_size})
                if len(files) > self.MAX_BROWSE_FILES:
                    raise ValueError("Skill 文件过多，无法安全展示。")
        files.sort(key=lambda entry: entry["path"].casefold())
        return {**item, "name": skill.name, "display_name": skill.display_name or skill.name, "description": skill.description,
                "digest": _digest(directory), "files": files}

    def read_skill_file(self, skill_id: str, relative_path: str, *, text_only: bool = False) -> dict:
        with _SKILL_EDIT_LOCK:
            return self._read_skill_file_locked(skill_id, relative_path, text_only=text_only)

    def _read_skill_file_locked(self, skill_id: str, relative_path: str, *, text_only: bool = False) -> dict:
        if (not isinstance(relative_path, str) or not relative_path or len(relative_path) > 512
                or "\\" in relative_path or ":" in relative_path or "\x00" in relative_path):
            raise ValueError("Skill 文件路径无效。")
        if any(part in {"", ".", ".."} for part in relative_path.split("/")):
            raise ValueError("Skill 文件路径无效。")
        relative = Path(relative_path)
        if relative.is_absolute():
            raise ValueError("Skill 文件路径无效。")
        if self._sensitive_skill_path(relative):
            raise ValueError("Skill 文件不可读取。")
        directory, item, _skill = self._readable_skill_directory(skill_id)
        path = directory.joinpath(*relative.parts)
        resolved_root = directory.resolve()
        for parent in [directory, *(directory / Path(*relative.parts[:index])
                                    for index in range(1, len(relative.parts) + 1))]:
            if self._is_link_or_reparse(parent) or not parent.resolve().is_relative_to(resolved_root):
                raise ValueError("Skill 文件路径越界或无效。")
        if not path.is_file():
            raise ValueError("Skill 文件不存在。")
        suffix = path.suffix.lower()
        if text_only and suffix not in self._TEXT_SUFFIXES:
            raise TypeError("当前工具只能读取 Markdown/UTF-8 文本，不能读取图片或其他二进制文件；"
                            "文件路径或列表不代表已实际看图。")
        if suffix in self._IMAGE_SUFFIXES:
            size = path.stat().st_size
            if size > self.MAX_IMAGE_BYTES:
                raise OverflowError("图片超过 16 MiB，无法预览。")
            with path.open("rb") as stream:
                content = stream.read(self.MAX_IMAGE_BYTES + 1)
            if len(content) > self.MAX_IMAGE_BYTES:
                raise OverflowError("图片超过 16 MiB，无法预览。")
            from PIL import Image, UnidentifiedImageError
            try:
                with Image.open(io.BytesIO(content)) as image:
                    if (image.format not in self._IMAGE_MIME_TYPES
                            or image.width * image.height > self.MAX_IMAGE_PIXELS):
                        raise ValueError("图片格式或尺寸无效。")
                    media_type = self._IMAGE_MIME_TYPES[image.format]
                    frames = getattr(image, "n_frames", 1)
                    if frames > 100:
                        raise ValueError("图片动画帧数过多，无法预览。")
                    for index in range(frames):
                        image.seek(index)
                        if image.width * image.height > self.MAX_IMAGE_PIXELS:
                            raise ValueError("图片尺寸过大，无法预览。")
                        image.load()
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
                raise ValueError("图片内容无效，无法预览。") from error
            return {"path": relative.as_posix(), "kind": "image", "content": content,
                    "media_type": media_type, "digest": _digest(directory),
                    "editable": item["editable"]}
        if suffix in self._TEXT_SUFFIXES:
            size = path.stat().st_size
            if size > self.MAX_TEXT_BYTES:
                raise OverflowError("文本文件超过 512 KiB，无法预览。")
            try:
                with path.open("rb") as stream:
                    raw_content = stream.read(self.MAX_TEXT_BYTES + 1)
                if len(raw_content) > self.MAX_TEXT_BYTES:
                    raise OverflowError("文本文件超过 512 KiB，无法预览。")
                content = raw_content.decode("utf-8")
            except UnicodeError as error:
                raise ValueError("文本文件不是有效 UTF-8。") from error
            return {"path": relative.as_posix(), "digest": _digest(directory),
                    "editable": item["editable"],
                    "kind": "markdown" if suffix == ".md" else "text", "content": content}
        raise TypeError("此文件类型不支持预览。")

    def update_skill_file(self, skill_id: str, relative_path: str, content: str,
                          expected_digest: str, *, display_name: str | None = None, creator_id: str | None = None) -> dict:
        with _SKILL_EDIT_LOCK:
            from .skill_versions import edit_result, edit_target
            if skill_id == self.BUILTIN_ID:
                raise PermissionError("内置 Skill 只读。")
            # Check invalid input before creating a visible candidate. The same
            # checks still run inside the final atomic text writer.
            normalized = _with_display_name(content, display_name) if display_name is not None else content
            if display_name is not None and Path(relative_path).as_posix().casefold() != "skill.md":
                raise ValueError("显示名称只能在 SKILL.md 中修改。")
            if not isinstance(normalized, str) or len(normalized.encode("utf-8")) > self.MAX_TEXT_BYTES:
                raise OverflowError("Skill 文本文件最多 512 KiB。")
            readable = self.read_skill_file(skill_id, relative_path)
            if readable["kind"] not in {"markdown", "text"}:
                raise TypeError("只支持编辑已列出的 Markdown 或文本文件。")
            if Path(relative_path).as_posix().casefold() == "skill.md":
                _validate_skill_frontmatter(normalized)
            target_id, replayed = edit_target(self, skill_id, expected_digest,
                {"operation": "text", "path": relative_path, "content": normalized}, creator_id=creator_id)
            # A released source may already have created a visible candidate.
            candidate_outcome = (skill_write_outcome(target_id, relative_path)
                                 if target_id != skill_id and not replayed else nullcontext())
            with candidate_outcome:
                if replayed:
                    updated = self.read_skill_file(target_id, relative_path)
                    if updated["content"] != normalized:
                        raise SkillDigestConflict(updated["digest"])
                    described = self.describe(target_id)
                    result = {**updated, "name": described["name"], "description": described["description"],
                              "display_name": described["display_name"]}
                else:
                    result = self._update_skill_file_locked(target_id, relative_path, normalized, expected_digest)
                with skill_write_outcome(target_id, relative_path):
                    return edit_result(self, target_id, result)

    def save_skill_image(self, skill_id: str, path: str, raw: bytes,
                         expected_digest: str, overwrite: bool = False, *, creator_id: str | None = None) -> dict:
        from .skill_assets import (SkillAssetExistsError, _target, _check_digest, _validate_image,
                                   _projected_size, save_skill_image)
        from .skill_versions import edit_result, edit_target

        with _SKILL_EDIT_LOCK:
            directory, relative, target = _target(self, skill_id, path)
            _check_digest(directory, expected_digest)
            if target.exists() != overwrite:
                raise SkillAssetExistsError("新增路径已存在；请明确选择替换。" if target.exists()
                                            else "替换目标不存在；请先刷新文件列表。")
            _validate_image(self, relative, raw)
            _projected_size(self, directory, target, len(raw))
            if not target.exists() and len(self._list_skill_files_locked(skill_id)["files"]) >= self.MAX_BROWSE_FILES:
                raise ValueError("Skill 文件数量已达上限。")
            target_id, replayed = edit_target(self, skill_id, expected_digest,
                {"operation": "image", "path": path, "sha256": hashlib.sha256(raw).hexdigest(), "overwrite": overwrite}, creator_id=creator_id)
            candidate_outcome = (skill_write_outcome(target_id, path)
                                 if target_id != skill_id and not replayed else nullcontext())
            with candidate_outcome:
                if replayed:
                    updated = self.read_skill_file(target_id, path)
                    if updated["content"] != raw:
                        raise SkillDigestConflict(updated["digest"])
                    result = {"path": path, "kind": "image", "digest": updated["digest"], "editable": True,
                              "operation": "replace" if overwrite else "add"}
                else:
                    result = save_skill_image(self, target_id, path, raw, expected_digest, overwrite=overwrite)
                with skill_write_outcome(target_id, path):
                    return edit_result(self, target_id, result)

    def delete_skill_image(self, skill_id: str, path: str, expected_digest: str, *, creator_id: str | None = None) -> dict:
        from .skill_assets import (SkillAssetExistsError, SkillReferencedError, _target,
                                   _check_digest, _referencing_files, delete_skill_image)
        from .skill_versions import edit_result, edit_target

        with _SKILL_EDIT_LOCK:
            directory, relative, target = _target(self, skill_id, path)
            _check_digest(directory, expected_digest)
            if not target.is_file():
                raise SkillAssetExistsError("图片不存在，请刷新文件列表。")
            referenced = _referencing_files(self, directory, relative)
            if referenced:
                raise SkillReferencedError(referenced)
            target_id, replayed = edit_target(self, skill_id, expected_digest,
                {"operation": "delete_image", "path": path}, creator_id=creator_id)
            candidate_outcome = (skill_write_outcome(target_id, path)
                                 if target_id != skill_id and not replayed else nullcontext())
            with candidate_outcome:
                if replayed:
                    candidate_path = self.locate(target_id) / relative
                    if candidate_path.exists():
                        raise SkillDigestConflict(self.describe(target_id)["digest"])
                    result = {"path": path, "kind": "image", "digest": self.describe(target_id)["digest"],
                              "editable": True, "operation": "delete"}
                else:
                    result = delete_skill_image(self, target_id, path, expected_digest)
                with skill_write_outcome(target_id, path):
                    return edit_result(self, target_id, result)

    def remove_unused_skill(self, skill_id: str, expected_digest: str, database) -> dict:
        from .skill_removal import remove_unused_skill

        with _SKILL_EDIT_LOCK:
            return remove_unused_skill(self, skill_id, expected_digest, database)

    def _update_skill_file_locked(self, skill_id: str, relative_path: str, content: str,
                                  expected_digest: str, *, display_name: str | None = None) -> dict:
        """Atomically update one listed UTF-8 text file in an installed working copy."""
        if skill_id == self.BUILTIN_ID:
            raise ValueError("内置 Skill 只读，不能通过已安装 Skill 编辑入口修改。")
        if display_name is not None:
            if Path(relative_path).as_posix().casefold() != "skill.md":
                raise ValueError("显示名称只能在 SKILL.md 中修改。")
            content = _with_display_name(content, display_name)
        if not isinstance(content, str) or len(content.encode("utf-8")) > self.MAX_TEXT_BYTES:
            raise OverflowError("Skill 文本文件最多 512 KiB。")
        if not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest):
            raise ValueError("expected_digest 必须是文件列表返回的 Skill digest。")
        # Reuse the reader's strict relative-path, symlink, UTF-8, size, and
        # extension checks. Images and unsupported files are never writable.
        readable = self.read_skill_file(skill_id, relative_path)
        if readable["kind"] not in {"markdown", "text"}:
            raise TypeError("只支持编辑已列出的 Markdown 或文本文件。")
        directory, _item, _skill = self._readable_skill_directory(skill_id)
        target = directory.joinpath(*Path(relative_path).parts)
        if self._is_link_or_reparse(target) or not target.is_file():
            raise ValueError("Skill 文件路径无效。")

        current_digest = _digest(directory)
        if current_digest != expected_digest:
            raise SkillDigestConflict(current_digest)
        temporary = None
        try:
            # Validate SKILL.md metadata before publishing the replacement.
            if Path(relative_path).as_posix().casefold() == "skill.md":
                _validate_skill_frontmatter(content)
                from tempfile import NamedTemporaryFile
                with NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                        prefix=".skill-edit-", suffix=".md",
                                        dir=directory, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(content)
            else:
                from tempfile import NamedTemporaryFile
                with NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                        prefix=".skill-edit-", suffix=target.suffix,
                                        dir=target.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(content)
            # Confirm the target is still the file inspected above, then atomically replace.
            if self._is_link_or_reparse(target) or target.resolve().parent != target.parent.resolve():
                raise ValueError("Skill 文件路径越界或无效。")
            with skill_write_outcome(skill_id, relative_path):
                temporary.replace(target)
                temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

        with skill_write_outcome(skill_id, relative_path):
            updated = self.read_skill_file(skill_id, relative_path)
            described = self.describe(skill_id)
            return {"skill_id": skill_id, "path": updated["path"], "content": updated["content"],
                    "kind": updated["kind"],
                    "digest": described["digest"], "name": described["name"],
                    "display_name": described["display_name"],
                    "description": described["description"], "editable": True}

    def _record(self, skill_id: str) -> dict:
        if not re.fullmatch(r"[a-z0-9-]+--[a-f0-9]{16}", skill_id):
            directory = Path(skill_id)
            if (not directory.is_absolute() or directory.is_symlink()
                    or directory.resolve().parent != self.root / "working"):
                raise ValueError("请提供已安装 Skill 的目录条目或 working 本地路径。")
            skill_id = directory.name
            if not re.fullmatch(r"[a-z0-9-]+--[a-f0-9]{16}", skill_id):
                raise ValueError("未知本地 Skill 路径。")
        record = self.root / "registry" / f"{skill_id}.json"
        if not record.is_file():
            raise ValueError("生产 Skill 未安装。")
        return json.loads(record.read_text(encoding="utf-8"))

    def original(self, reference: str, expected_digest: str) -> Path:
        data = self._record(reference)
        directory = self.root / "versions" / data["id"]
        if directory.is_symlink() or not directory.resolve().is_relative_to(self.root):
            raise ValueError("Skill 目录不在受管理的安装范围内。")
        if not directory.is_dir() or _digest(directory) != expected_digest:
            from .skill_versions import baseline_original
            baseline = baseline_original(self, data["id"], expected_digest)
            if baseline is not None:
                return baseline
            raise ValueError("原 Run 的 Skill 快照缺失，导入原件也不匹配。")
        return directory

    def _checked_working_directory(self, data: dict) -> tuple[Path, str]:
        directory = self.root / "working" / data["id"]
        if directory.is_symlink() or not directory.resolve().is_relative_to(self.root / "working"):
            raise ValueError("本地 Skill 路径越界。")
        if not directory.exists():
            digest = data.get("release_digest", data["digest"])
            freeze_skill(self.original(data["id"], digest), directory, digest)
        if not directory.is_dir():
            raise ValueError("本地 Skill 目录不存在。")
        digest = _digest(directory)
        if data.get("version_status") == "released" and data.get("release_digest") not in {None, digest}:
            raise ValueError("已发布 Skill 的文件已变化；请恢复版本原件，不能覆盖历史版本。")
        return directory, digest

    def locate(self, skill_id: str) -> Path:
        """Read the editable local directory; no import-digest content lock."""
        if skill_id == self.BUILTIN_ID:
            return self.project_root / "creatoros" / "skills" / skill_id
        return Path(self.describe(skill_id)["local_path"])

    def resolve(self, skill_id: str) -> Path:
        """生产门禁：只有声明为可生产角色且满足当前轮播产物契约的 Skill 可绑定/生产。"""
        return self._resolve_production(skill_id, allow_candidate=False)

    def resolve_selected_version(self, skill_id: str, *, expected_digest: str) -> Path:
        """Explicit one-run selection may freeze a candidate, not bind it globally."""
        directory = self._resolve_production(skill_id, allow_candidate=True)
        if _digest(directory) != expected_digest:
            raise SkillDigestConflict(_digest(directory))
        return directory

    @_skill_io_locked
    def resolve_for_task(self, skill_id: str, expected_digest: str, kind: str,
                         primary: bool | None = None, *, role: str | None = None) -> Path:
        """Resolve an explicit task edition; callers freeze the complete directory."""
        if role is not None:
            if role not in {"primary", "supporting"} or (primary is not None and primary != (role == "primary")):
                raise ValueError("任务 Skill 角色无效。")
            primary = role == "primary"
        if kind not in {"image", "video"} or not isinstance(primary, bool):
            raise ValueError("任务 kind 或 Skill 角色无效。")
        if not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest):
            raise ValueError("expected_digest 必须是当前完整 Skill 摘要。")
        directory = self.locate(skill_id)
        current_digest = _digest(directory)
        if current_digest != expected_digest:
            raise SkillDigestConflict(current_digest)
        data = ({"outputs": ["image"]} if skill_id == self.BUILTIN_ID else self.describe(skill_id))
        if primary and kind not in data["outputs"]:
            raise ValueError(f"主 Skill 没有声明 {kind} 输出能力。")
        return directory

    def _resolve_production(self, skill_id: str, *, allow_candidate: bool) -> Path:
        if skill_id == self.BUILTIN_ID:
            return self.project_root / "creatoros" / "skills" / skill_id
        data = self.describe(skill_id)
        if not allow_candidate and data["version_status"] != "released":
            raise ValueError("请先保存候选版本，或明确指定此版本用于本次生产。")
        role = self._role(data)
        if role is None:
            raise ValueError("该 Skill 尚未声明内容/制作角色，先完成配置再绑定生产。")
        if role == "mind":
            raise ValueError("该 Skill 是内容 Skill（mind），不能单独承担图片轮播生产。")
        if not data["carousel_compatible"]:
            raise ValueError("该 Skill 不是图片轮播生产技能，请先改造产物契约再绑定。")
        return Path(data["local_path"])

    def register(self, workspace: Path, url: str, receipt: InstallReceipt, role: str | None = None) -> dict:
        if role is not None and role not in self.ROLES:
            raise ValueError(f"Skill 角色必须是 {sorted(self.ROLES)} 之一，或省略表示暂不分类。")
        source = workspace / "source"
        def git(*args, binary=False):
            result = subprocess.run(_git_command("-C", str(source), *args), check=True,
                                    capture_output=True, timeout=30)
            return result.stdout if binary else result.stdout.decode("utf-8").strip()
        expected = "/".join(url.split("/")[:5]).removesuffix(".git")
        if git("remote", "get-url", "origin").rstrip("/").removesuffix(".git").lower() != expected.lower():
            raise ValueError("下载的仓库与请求不一致。")
        commit = git("rev-parse", "HEAD")
        path = receipt.skill_path.replace("\\", "/").strip("/")
        # Some real receipts include the explicitly named checkout directory.
        if path.startswith("source/") and not (source / path / "SKILL.md").is_file():
            path = path.removeprefix("source/")
        if path != "." and (not path or any(p in {"", ".", ".."} for p in path.split("/")) or ":" in path):
            raise ValueError("Skill 路径必须位于下载仓库内。")
        parts = url.split("/")
        if len(parts) > 5:
            ref = parts[6]
            try:
                requested_commit = git("rev-parse", "--verify", f"refs/remotes/origin/{ref}^{{commit}}")
            except subprocess.CalledProcessError:
                # Historical checked-out workspaces may have only a local ref.
                requested_commit = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
            if requested_commit != commit or (len(parts) > 7 and path != "/".join(parts[7:])):
                raise ValueError("安装回执与指定 Git ref/Skill 路径不一致。")
        # Use committed bytes, never modified working-tree content or model-provided source code.
        archive = git("archive", "--format=tar", "HEAD" if path == "." else f"HEAD:{path}", binary=True)
        if len(archive) > 32 * 1024 * 1024:
            raise ValueError("Skill 超过 32 MiB，请提供具体 Skill 子目录。")
        staging = workspace / "verified"
        staging.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members = tar.getmembers()
            if len(members) > 2000:
                raise ValueError("Skill 文件过多，请提供具体 Skill 子目录。")
            for member in members:
                target = staging / member.name
                if not target.resolve().is_relative_to(staging.resolve()) or not (member.isfile() or member.isdir()):
                    raise ValueError("Skill 包含不支持的链接或路径。")
                if member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as stream:
                        target.write_bytes(stream.read())
        loader = SkillLoader([staging])
        skills = loader.discover()
        skill = next((s for s in skills if s.path == staging / "SKILL.md"), None)
        if skill is None:
            raise ValueError("选定目录缺少有效 name/description 的 SKILL.md。")
        digest = _digest(staging)
        suffix = hashlib.sha256(f"{expected}:{commit}:{path}:{digest}".encode()).hexdigest()[:16]
        skill_id = f"{skill.name}--{suffix}"
        if len(skill_id) > 120:
            raise ValueError("Skill 名称太长。")
        record = {"id": skill_id, "name": skill.name, "description": skill.description,
                  "github_url": url, "commit": commit, "skill_path": path, "digest": digest,
                  "carousel_compatible": receipt.carousel_compatible,
                  "compatibility_note": receipt.compatibility_note,
                  "role": role}
        destination = self.root / "versions" / skill_id
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if _digest(destination) != digest:
                raise ValueError("同版本目录已被修改；不会覆盖。")
        else:
            staging.rename(destination)
        record_path = self.root / "registry" / f"{skill_id}.json"
        if not record_path.exists():
            _write(record_path, record)
        return self.describe(skill_id)

    @_skill_io_locked
    def has_local_registration(self, source: Path, name: str) -> bool:
        """Check publication evidence after a rejected local registration."""
        source = source.resolve(strict=True)
        skill_id = _local_registration_id(source, name, _digest(source))
        record = self.root / "registry" / f"{skill_id}.json"
        return record.is_symlink() or record.exists()

    @_skill_io_locked
    def register_local(self, directory: Path, *, role: str, source_note: str | None = None) -> dict:
        """Register a local Skill folder without downloading it or invoking a model."""
        if role not in self.ROLES:
            raise ValueError(f"Skill 角色必须是 {sorted(self.ROLES)} 之一。")

        source = Path(directory)
        if source.is_symlink() or not source.is_dir():
            raise ValueError("本地 Skill 必须是普通目录，不能是符号链接。")
        source = source.resolve(strict=True)

        # Local extraction has a larger byte budget; linked/escaping entries stay forbidden.
        entries, total_bytes = 0, 0
        for path in source.rglob("*"):
            entries += 1
            if entries > 2_000:
                raise ValueError("Skill 文件过多，请拆分目录后再导入。")
            if path.is_symlink():
                raise ValueError("Skill 不允许符号链接或越界文件。")
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(source):
                raise ValueError("Skill 路径不在本地源目录内。")
            if path.is_file():
                total_bytes += path.stat().st_size
            elif not path.is_dir():
                raise ValueError("Skill 只允许普通文件和目录。")
            if total_bytes > MAX_LOCAL_SKILL_BYTES:
                raise ValueError("Skill 超过 96 MiB，请拆分目录后再导入。")

        initial_digest = _digest(source)
        loader = SkillLoader([source])
        skill = next((item for item in loader.discover() if item.path == source / "SKILL.md"), None)
        if skill is None:
            raise ValueError("本地 Skill 缺少有效 name/description 的 SKILL.md。")
        receipt = _inspect_checkout(source, ".")
        if _digest(source) != initial_digest:
            raise ValueError("导入期间本地 Skill 已变化，请重新开始。")

        skill_id = _local_registration_id(source, skill.name, initial_digest)
        if len(skill_id) > 120:
            raise ValueError("Skill 名称太长。")

        # Keep one immutable source copy per identity/content pair. freeze_skill
        # verifies the source before and after copying and never replaces an existing target.
        versions = self.root / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        if versions.is_symlink() or not versions.resolve().is_relative_to(self.root):
            raise ValueError("版本目录路径越界。")
        original = versions / skill_id
        if original.is_symlink():
            raise ValueError("原始 Skill 目录不能是符号链接。")
        if original.exists():
            if not original.is_dir() or _digest(original) != initial_digest:
                raise ValueError("同版本目录已被修改；不会覆盖。")
        else:
            freeze_skill(source, original, initial_digest)

        record = {"id": skill_id, "name": skill.name, "description": skill.description,
                  "github_url": None, "commit": None, "skill_path": ".",
                  "digest": initial_digest, "carousel_compatible": receipt.carousel_compatible,
                  "compatibility_note": receipt.compatibility_note, "role": role,
                  "source_kind": "local"}
        if source_note is not None:
            record["source_note"] = source_note

        registry = self.root / "registry"
        registry.mkdir(parents=True, exist_ok=True)
        if registry.is_symlink() or not registry.resolve().is_relative_to(self.root):
            raise ValueError("注册表目录路径越界。")
        record_path = registry / f"{skill_id}.json"
        if record_path.is_symlink():
            raise ValueError("Skill 注册记录不能是符号链接。")
        if record_path.exists():
            existing = json.loads(record_path.read_text(encoding="utf-8"))
            if (existing.get("id") != skill_id or existing.get("source_kind") != "local"
                    or existing.get("digest") != initial_digest or existing.get("github_url") is not None
                    or existing.get("commit") is not None):
                raise ValueError("本地 Skill ID 与已有注册记录冲突。")
        else:
            _write(record_path, record)
        return self.describe(skill_id)


class SkillInstallService:
    """Durable serial downloads; no autonomous retry or production."""
    def __init__(self, catalog: ProducerSkillCatalog, installer=None):
        self.catalog = catalog
        self.installer = installer or GitSkillInstaller()
        self.lock, self.cancel = RLock(), Event()
        self.thread = None
        self._draining = False

    def _path(self, job_id):
        if not re.fullmatch(r"[a-f0-9]{64}", job_id):
            raise ValueError("无效安装任务 ID。")
        return self.catalog.root / "jobs" / f"{job_id}.json"

    def get(self, job_id):
        path = self._path(job_id)
        if not path.exists():
            raise ValueError("安装任务不存在。")
        return json.loads(path.read_text(encoding="utf-8"))

    def start(self):
        with self.lock:
            if self._draining:
                return
            self.cancel.clear()
            for data in self._jobs():
                if data["status"] == "installing":
                    try:
                        _write(self._path(data["id"]), {**data, "status": "interrupted",
                                                       "message": "宿主已重启；未自动重试安装。"})
                    except OSError:
                        # Still installing on disk, so the queue will not replay
                        # this uncertain operation. Other queued jobs can start.
                        logging.getLogger(__name__).exception("Cannot persist interrupted install %s", data["id"])
            self._kick()

    def _jobs(self):
        jobs = []
        for path in (self.catalog.root / "jobs").glob("*.json"):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(job, dict) or not all(key in job for key in ("id", "status", "github_url", "attempt")):
                    raise ValueError("invalid install record")
                jobs.append(job)
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("Skipping unreadable install job %s", path.name)
        return jobs

    def _kick(self):
        if self.cancel.is_set() or self._draining or not any(j["status"] == "queued" for j in self._jobs()):
            return
        self._draining = True
        self.thread = Thread(target=self._drain, daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.thread = None
            self._draining = False
            logging.getLogger(__name__).exception("Installer consumer did not start; queued jobs retained")

    def _drain(self):
        unreadable = set()
        try:
            while True:
                with self.lock:
                    pending = sorted((j for j in self._jobs() if j["status"] == "queued" and j["id"] not in unreadable),
                                     key=lambda j: (j.get("submitted_at", ""), j["id"]))
                    if self.cancel.is_set() or not pending:
                        self._draining = False
                        return
                    job = {**pending[0], "status": "installing",
                           "message": "CreatorOS 正在下载和核验，尚未绑定栏目。"}
                    try:
                        _write(self._path(job["id"]), job)
                    except OSError:
                        unreadable.add(job["id"])
                        logging.getLogger(__name__).exception("Cannot claim queued installation")
                        continue
                try:
                    self._run(job)
                except Exception:
                    # Keep the persisted installing state for explicit recovery;
                    # one unwritable job must not prevent later downloads.
                    logging.getLogger(__name__).exception("Cannot finalize installation %s", job["id"])
        finally:
            with self.lock:
                if self.thread is current_thread():
                    self._draining = False

    def submit(self, url, *, retry=False, role=None):
        url = github_url(url)
        if role is not None and role not in ProducerSkillCatalog.ROLES:
            raise ValueError(f"Skill 角色必须是 {sorted(ProducerSkillCatalog.ROLES)} 之一，或省略表示暂不分类。")
        job_id = hashlib.sha256(url.encode()).hexdigest()
        with self.lock:
            previous = self.get(job_id) if self._path(job_id).exists() else None
            if previous and not (retry and previous["status"] in {"failed", "interrupted"}):
                self._kick()
                return previous
            if self.cancel.is_set():
                raise ValueError("安装服务正在关闭。")
            job = {"id": job_id, "github_url": url, "status": "queued", "skill": None,
                   "attempt": (previous or {}).get("attempt", 0) + 1,
                   "role": role if previous is None else previous.get("role"),
                   "submitted_at": datetime.now(timezone.utc).isoformat(),
                   "message": "已排队，轮到后自动下载和核验。"}
            _write(self._path(job_id), job)
            self._kick()
            return job

    def _run(self, job):
        workspace = self.catalog.root / "work" / job["id"] / f"attempt-{job['attempt']}"
        failure = None
        try:
            workspace.mkdir(parents=True, exist_ok=False)
            receipt = self.installer.install(job["github_url"], workspace, self.cancel)
            if self.cancel.is_set():
                raise ValueError("安装已中断。")
            record = self.catalog.register(workspace, job["github_url"], receipt, role=job.get("role"))
            job = {**job, "status": "installed", "skill": record, "message": "已安装，尚未绑定栏目。"}
        except Exception as error:
            failure = str(error)
            job = {**job, "status": "interrupted" if self.cancel.is_set() else "failed",
                   "message": "安装未完成；请核对仓库链接、Git ref、Skill 路径或网络连接。未修改栏目。"}
        _write(self._path(job["id"]), job)
        if failure is not None:
            from .atomic_file import write_diagnostic_text
            write_diagnostic_text(workspace / "error.txt", failure)

    def shutdown(self):
        self.cancel.set()
        if self.thread:
            self.thread.join(timeout=10)
            if self.thread.is_alive():
                raise RuntimeError("Skill 安装执行器尚未停止，不能安全释放宿主。")
