"""Bounded, metadata-free source acquisition for uploaded .zip / .tar.gz archives."""
from __future__ import annotations

from gzip import GzipFile
import hashlib
from io import BytesIO
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile

from .config import Settings
from .errors import DeployError
from .manifest import MAX_MANIFEST_BYTES, load_manifest

MAX_ARCHIVE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB hard upload cap
MAX_ARCHIVE_FILES = 20000
MAX_UNPACKED_ARCHIVE_MIB = 64
_ARCHIVE_URI = re.compile(r"^archive://([a-z0-9](?:[a-z0-9-]{0,5}[a-z0-9])?)\Z")
_SHA256 = re.compile(r"^[0-9a-f]{64}\Z")


def is_archive_repository(url: object) -> bool:
    return isinstance(url, str) and url.startswith("archive://")


def validate_archive_repository(url: str) -> str:
    if not isinstance(url, str):
        raise DeployError("INVALID_REPOSITORY", "压缩包来源标识无效。", "repository")
    match = _ARCHIVE_URI.fullmatch(url.strip().lower())
    if not match:
        raise DeployError("INVALID_REPOSITORY", "压缩包来源标识格式不正确。", "repository")
    return f"archive://{match.group(1)}"


def _safe_parts(raw_name: str) -> list[str] | None:
    cleaned = raw_name.replace("\\", "/") if False else raw_name
    if not cleaned or "\\" in cleaned or any(ord(c) < 32 for c in cleaned):
        raise DeployError("UNSAFE_SOURCE", "压缩包包含不安全的文件路径或控制字符。", "archive")
    stripped = cleaned.strip("/")
    if not stripped:
        return None
    if cleaned.startswith("/"):
        raise DeployError("UNSAFE_SOURCE", "压缩包不能包含绝对路径。", "archive")
    parts = stripped.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise DeployError("UNSAFE_SOURCE", "压缩包不能包含上级目录越界路径。", "archive")
    return parts


def _is_ignored_noise(parts: list[str]) -> bool:
    lowered = [p.casefold() for p in parts]
    if any(seg in {"__macosx", ".git", ".gitmodules"} for seg in lowered):
        return True
    leaf = parts[-1]
    if leaf in {".DS_Store", "Thumbs.db"} or leaf.startswith("._"):
        return True
    return False


def _is_forbidden_env_file(parts: list[str]) -> bool:
    leaf = parts[-1].casefold()
    if leaf == ".env":
        return True
    if leaf.startswith(".env.") and leaf not in {
        ".env.example",
        ".env.sample",
        ".env.template",
    }:
        return True
    return False


def _read_bounded_stream(reader, max_remaining: int) -> bytes:
    chunks = []
    size = 0
    while True:
        chunk = reader.read(65536)
        if not chunk:
            break
        size += len(chunk)
        if size > max_remaining:
            raise DeployError("SOURCE_TOO_LARGE", "压缩包解压后的总大小超过平台上限。", "archive")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_raw_archive(raw_bytes: bytes, unpacked_limit: int) -> dict[str, tuple[str, int, bytes]]:
    """Return mapping path -> (kind: 'dir'|'file', mode, data)."""
    entries: dict[str, tuple[str, int, bytes]] = {}
    total_bytes = 0
    count = 0

    bio = BytesIO(raw_bytes)
    if zipfile.is_zipfile(bio):
        bio.seek(0)
        try:
            with zipfile.ZipFile(bio, "r") as zf:
                for info in zf.infolist():
                    count += 1
                    if count > MAX_ARCHIVE_FILES:
                        raise DeployError("SOURCE_TOO_LARGE", "压缩包内文件数量超过平台上限。", "archive")
                    parts = _safe_parts(info.filename)
                    if parts is None or _is_ignored_noise(parts):
                        continue
                    unix_mode = (info.external_attr >> 16) & 0xFFFF
                    file_type = unix_mode & 0o170000
                    if file_type == 0o120000:
                        raise DeployError("UNSAFE_SOURCE", "压缩包中不能包含符号链接。", "archive")
                    if file_type not in (0, 0o100000, 0o040000):
                        raise DeployError("UNSAFE_SOURCE", "压缩包中包含不支持的特殊文件类型。", "archive")
                    rel = "/".join(parts)
                    if info.is_dir() or file_type == 0o040000:
                        entries.setdefault(rel, ("dir", 0o755, b""))
                        continue
                    if _is_forbidden_env_file(parts):
                        raise DeployError(
                            "UNSAFE_SOURCE",
                            "压缩包中检测到 .env 明文配置文件，请移除后重新打包；运行密钥请在下一步安全填写。",
                            "archive",
                        )
                    if info.file_size > unpacked_limit - total_bytes:
                        raise DeployError("SOURCE_TOO_LARGE", "压缩包解压后的总大小超过平台上限。", "archive")
                    with zf.open(info, "r") as stream:
                        data = _read_bounded_stream(stream, unpacked_limit - total_bytes)
                    total_bytes += len(data)
                    mode = 0o755 if (unix_mode & 0o111) else 0o644
                    if rel in entries and entries[rel][0] == "file":
                        raise DeployError("UNSAFE_SOURCE", "压缩包内存在重复文件路径。", "archive")
                    entries[rel] = ("file", mode, data)
        except DeployError:
            raise
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError) as exc:
            raise DeployError("INVALID_ARCHIVE", "无法解析 .zip 压缩包，请确认文件完整且未加密。", "archive") from exc
        return entries

    bio.seek(0)
    try:
        with tarfile.open(fileobj=bio, mode="r:*") as tf:
            for member in tf:
                count += 1
                if count > MAX_ARCHIVE_FILES:
                    raise DeployError("SOURCE_TOO_LARGE", "压缩包内文件数量超过平台上限。", "archive")
                if member.name in {".", "./"}:
                    continue
                clean_name = member.name[2:] if member.name.startswith("./") else member.name
                parts = _safe_parts(clean_name)
                if parts is None or _is_ignored_noise(parts):
                    continue
                if not (member.isfile() or member.isdir()):
                    raise DeployError("UNSAFE_SOURCE", "压缩包中不能包含符号链接或硬链接文件。", "archive")
                rel = "/".join(parts)
                if member.isdir():
                    entries.setdefault(rel, ("dir", 0o755, b""))
                    continue
                if _is_forbidden_env_file(parts):
                    raise DeployError(
                        "UNSAFE_SOURCE",
                        "压缩包中检测到 .env 明文配置文件，请移除后重新打包；运行密钥请在下一步安全填写。",
                        "archive",
                    )
                if member.size < 0 or member.size > unpacked_limit - total_bytes:
                    raise DeployError("SOURCE_TOO_LARGE", "压缩包解压后的总大小超过平台上限。", "archive")
                reader = tf.extractfile(member)
                if reader is None:
                    raise DeployError("INVALID_ARCHIVE", "压缩包内文件无法读取。", "archive")
                with reader:
                    data = _read_bounded_stream(reader, unpacked_limit - total_bytes)
                total_bytes += len(data)
                mode = 0o755 if (member.mode & 0o111) else 0o644
                if rel in entries and entries[rel][0] == "file":
                    raise DeployError("UNSAFE_SOURCE", "压缩包内存在重复文件路径。", "archive")
                entries[rel] = ("file", mode, data)
    except DeployError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        raise DeployError("INVALID_ARCHIVE", "请上传有效的 .zip 或 .tar.gz 代码压缩包。", "archive") from exc

    return entries


def _strip_single_root_folder(entries: dict[str, tuple[str, int, bytes]]) -> dict[str, tuple[str, int, bytes]]:
    if not entries:
        raise DeployError("INVALID_ARCHIVE", "代码压缩包为空。", "archive")
    if "awesome.yaml" in entries and entries["awesome.yaml"][0] == "file":
        return entries
    top_names = {path.split("/", 1)[0] for path in entries}
    if len(top_names) != 1:
        return entries
    prefix = next(iter(top_names))
    has_nested_file = any(path.startswith(prefix + "/") and kind == "file" for path, (kind, _, _) in entries.items())
    if not has_nested_file or (prefix in entries and entries[prefix][0] == "file"):
        return entries
    stripped: dict[str, tuple[str, int, bytes]] = {}
    for path, value in entries.items():
        if path == prefix:
            continue
        if path.startswith(prefix + "/"):
            sub = path[len(prefix) + 1:]
            if sub:
                stripped[sub] = value
    return stripped or entries


def _verify_manifest_and_build_paths(entries: dict[str, tuple[str, int, bytes]], settings: Settings, previous: dict | None) -> dict:
    manifest_entry = entries.get("awesome.yaml")
    if not manifest_entry or manifest_entry[0] != "file":
        raise DeployError(
            "INVALID_MANIFEST",
            "压缩包根目录缺少 awesome.yaml 部署配置文件（可参考右上角「下载部署配置 Skill」生成）。",
            "awesome.yaml",
            reason="MANIFEST_MISSING",
        )
    raw_manifest = manifest_entry[2]
    if len(raw_manifest) > MAX_MANIFEST_BYTES:
        raise DeployError("INVALID_MANIFEST", "awesome.yaml 超过 256 KiB 大小限制。", "awesome.yaml", reason="MANIFEST_TOO_LARGE")
    try:
        manifest_text = raw_manifest.decode("utf-8")
    except UnicodeError as exc:
        raise DeployError("INVALID_MANIFEST", "awesome.yaml 必须为 UTF-8 编码文本。", "awesome.yaml", reason="MANIFEST_ENCODING") from exc

    manifest = load_manifest(manifest_text, settings, previous=previous)

    all_dirs = {"."}
    for path, (kind, _, _) in entries.items():
        if kind == "dir":
            all_dirs.add(path)
        parent = PurePosixPath(path).parent.as_posix()
        while parent and parent != ".":
            all_dirs.add(parent)
            parent = PurePosixPath(parent).parent.as_posix()

    for svc_name, service in manifest["services"].items():
        if "build" not in service:
            continue
        build = service["build"]
        ctx = PurePosixPath(build["context"]).as_posix()
        dockerfile_path = (
            PurePosixPath(build["dockerfile"]).as_posix()
            if ctx == "."
            else (PurePosixPath(ctx) / build["dockerfile"]).as_posix()
        )
        if ctx not in all_dirs:
            raise DeployError(
                "INVALID_BUILD_PATH",
                f"压缩包中缺少服务 {svc_name} 声明的构建目录（{ctx}）。",
                f"services.{svc_name}.build",
            )
        df_entry = entries.get(dockerfile_path)
        if not df_entry or df_entry[0] != "file":
            raise DeployError(
                "INVALID_BUILD_PATH",
                f"压缩包中缺少服务 {svc_name} 声明的 Dockerfile（{dockerfile_path}）。",
                f"services.{svc_name}.build",
            )
    return manifest


def _build_canonical_tar_gz(entries: dict[str, tuple[str, int, bytes]]) -> bytes:
    buf = BytesIO()
    with GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for path in sorted(entries):
                kind, mode, data = entries[path]
                info = tarfile.TarInfo(path)
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.mtime = 0
                if kind == "dir":
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    tar.addfile(info)
                else:
                    info.type = tarfile.REGTYPE
                    info.mode = mode
                    info.size = len(data)
                    tar.addfile(info, BytesIO(data))
    return buf.getvalue()


def normalize_uploaded_archive(
    raw_bytes: bytes,
    settings: Settings,
    *,
    previous: dict | None = None,
    max_upload_bytes: int = MAX_ARCHIVE_UPLOAD_BYTES,
) -> dict:
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) == 0:
        raise DeployError("INVALID_ARCHIVE", "请选择非空的 .zip 或 .tar.gz 代码压缩包。", "archive")
    if len(raw_bytes) > max_upload_bytes:
        limit_mb = max_upload_bytes // (1024 * 1024)
        raise DeployError("ARCHIVE_TOO_LARGE", f"代码压缩包大小不能超过 {limit_mb} MB。", "archive")

    unpacked_limit = min(settings.repo_size_limit_mib, MAX_UNPACKED_ARCHIVE_MIB) * 1024 * 1024
    raw_entries = _parse_raw_archive(bytes(raw_bytes), unpacked_limit)
    normalized = _strip_single_root_folder(raw_entries)
    manifest = _verify_manifest_and_build_paths(normalized, settings, previous)
    canonical_bytes = _build_canonical_tar_gz(normalized)
    commit = hashlib.sha256(canonical_bytes).hexdigest()
    subdomain = manifest["app"]["subdomain"]
    return {
        "repository": f"archive://{subdomain}",
        "commit": commit,
        "subdomain": subdomain,
        "manifest": manifest,
        "archive_bytes": canonical_bytes,
    }


def _archives_directory(state_dir: Path, *, create: bool = False) -> Path:
    base = state_dir.resolve()
    for component in [base, *base.parents]:
        if component.is_symlink():
            raise DeployError("UNSAFE_SOURCE", "部署状态路径不能包含符号链接。")
    archives = base / "archives"
    if archives.is_symlink():
        raise DeployError("UNSAFE_SOURCE", "压缩包存储目录不能为符号链接。")
    if create:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        parent_mode = stat.S_IMODE(base.stat().st_mode)
        dir_mode = (
            0o2770
            if (parent_mode & stat.S_ISGID)
            else (0o770 if (parent_mode & 0o070) else 0o700)
        )
        archives.mkdir(exist_ok=True, mode=dir_mode)
        try:
            os.chmod(archives, dir_mode)
        except OSError:
            pass
    return archives


def store_normalized_archive(state_dir: Path, commit: str, archive_bytes: bytes) -> Path:
    if not _SHA256.fullmatch(commit):
        raise DeployError("INVALID_SNAPSHOT", "压缩包版本摘要格式无效。")
    archives = _archives_directory(state_dir, create=True)
    target = archives / f"{commit}.tar.gz"
    if target.is_symlink():
        raise DeployError("UNSAFE_SOURCE", "目标压缩包路径不安全。")
    if target.is_file():
        return target
    file_mode = 0o660 if (stat.S_IMODE(archives.stat().st_mode) & 0o070) else 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=f".archive-{commit[:12]}-", dir=archives)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(archive_bytes)
            handle.flush()
            os.fchmod(handle.fileno(), file_mode)
        os.replace(tmp_path, target)
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise DeployError("UNSAFE_SOURCE", "无法安全保存代码压缩包。") from exc
    return target


def inspect_stored_archive(
    state_dir: Path,
    repository: str,
    commit: str,
    settings: Settings,
    *,
    previous: dict | None = None,
) -> dict:
    repository = validate_archive_repository(repository)
    if not isinstance(commit, str) or not _SHA256.fullmatch(commit):
        raise DeployError("INVALID_SNAPSHOT", "压缩包版本标识无效，请重新上传检查。")
    archive_path = _archives_directory(state_dir) / f"{commit}.tar.gz"
    if not archive_path.is_file() or archive_path.is_symlink():
        raise DeployError("ARCHIVE_NOT_FOUND", "压缩包缓存已过期或不存在，请重新上传代码压缩包。", "archive")
    actual_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    if actual_digest != commit:
        raise DeployError("INVALID_SNAPSHOT", "已存储的代码压缩包完整性校验未通过，请重新上传。")
    unpacked_limit = min(settings.repo_size_limit_mib, MAX_UNPACKED_ARCHIVE_MIB) * 1024 * 1024
    entries = _parse_raw_archive(archive_path.read_bytes(), unpacked_limit)
    manifest = _verify_manifest_and_build_paths(entries, settings, previous)
    if f"archive://{manifest['app']['subdomain']}" != repository:
        raise DeployError("SUBDOMAIN_MISMATCH", "压缩包内的 app.subdomain 与目标应用不一致。", "app.subdomain")
    return {"repository": repository, "commit": commit, "manifest": manifest}


def prepare_stored_archive(state_dir: Path, job: dict, settings: Settings, checkpoint) -> dict:
    from .source import GitSource

    inputs = job.get("input", job)
    repository = validate_archive_repository(inputs["repository"])
    expected_commit = inputs.get("expectedCommit")
    if expected_commit is not None and (not isinstance(expected_commit, str) or not _SHA256.fullmatch(expected_commit)):
        raise DeployError("INVALID_SNAPSHOT", "压缩包预期版本哈希格式无效。")
    execution = job.get("execution", {})
    commit = execution.get("commit") or expected_commit
    if not isinstance(commit, str) or not _SHA256.fullmatch(commit):
        raise DeployError("INVALID_SNAPSHOT", "压缩包部署缺少固定版本摘要。")
    if expected_commit and commit != expected_commit:
        raise DeployError("PREFLIGHT_STALE", "固定的压缩包版本与预检版本不一致。")

    job_id = job["id"]
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
        raise DeployError("INVALID_JOB", "任务编号格式不安全。")

    archive_path = _archives_directory(state_dir) / f"{commit}.tar.gz"
    if not archive_path.is_file() or archive_path.is_symlink():
        raise DeployError("ARCHIVE_NOT_FOUND", "部署所需的压缩包文件不存在，请重新上传提交。", "archive")
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != commit:
        raise DeployError("INVALID_SNAPSHOT", "部署压缩包完整性校验失败。")

    if not execution.get("commit"):
        checkpoint({"commit": commit})

    base = state_dir.absolute()
    source = base / "sources" / job_id
    GitSource._safe_directory(source.parent)
    staging = source.parent / (job_id + ".partial")
    limit = min(settings.repo_size_limit_mib, MAX_UNPACKED_ARCHIVE_MIB) * 1024 * 1024
    try:
        GitSource._safe_directory(staging)
        shutil.rmtree(staging)
        staging.mkdir(mode=0o700)
        total = count = 0
        seen: set[str] = set()
        with tarfile.open(archive_path, "r:gz") as archive:
            for item in archive:
                count += 1
                name = item.name.rstrip("/")
                parts = name.split("/")
                if (
                    not name
                    or PurePosixPath(name).is_absolute()
                    or "\\" in name
                    or any(p in {"", ".", ".."} or p.casefold() in {".git", ".gitmodules"} for p in parts)
                    or any(ord(c) < 32 for c in name)
                    or name in seen
                    or not (item.isfile() or item.isdir())
                ):
                    raise DeployError("UNSAFE_SOURCE", "压缩包包含不安全路径或不支持的文件类型。")
                seen.add(name)
                total += item.size
                if total > limit or count > 100000:
                    raise DeployError("SOURCE_TOO_LARGE", "压缩包解压内容超出配额。")
                path = staging.joinpath(*parts)
                if item.isdir():
                    path.mkdir(parents=True, exist_ok=True, mode=0o755)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                    with archive.extractfile(item) as reader, path.open("xb") as writer:
                        shutil.copyfileobj(reader, writer, length=64 * 1024)
                    path.chmod(0o755 if item.mode & 0o111 else 0o644)
                directory = path if item.isdir() else path.parent
                while directory != staging:
                    directory.chmod(0o755)
                    directory = directory.parent

        manifest_path = staging / "awesome.yaml"
        if not manifest_path.is_file():
            raise DeployError("INVALID_MANIFEST", "缺少 awesome.yaml 文件。", "awesome.yaml", reason="MANIFEST_MISSING")
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise DeployError("INVALID_MANIFEST", "awesome.yaml 体积超限。", "awesome.yaml", reason="MANIFEST_TOO_LARGE")
        try:
            manifest = load_manifest(
                manifest_path.read_text(encoding="utf-8"),
                settings,
                previous=execution.get("previous_manifest"),
            )
        except UnicodeError as exc:
            raise DeployError("INVALID_MANIFEST", "awesome.yaml 必须为 UTF-8 编码。", "awesome.yaml", reason="MANIFEST_ENCODING") from exc
        if manifest["app"]["subdomain"] != inputs["subdomain"]:
            raise DeployError("SUBDOMAIN_MISMATCH", "项目名称与 awesome.yaml 不一致。", "app.subdomain")
        GitSource._check_build_paths(staging, manifest)
        if source.is_symlink():
            raise DeployError("UNSAFE_SOURCE", "目标源码目录不能为符号链接。")
        if source.exists():
            shutil.rmtree(source)
        staging.rename(source)
    except (tarfile.TarError, OSError) as exc:
        raise DeployError("UNSAFE_SOURCE", "压缩包源码无法安全解压导出。") from exc
    finally:
        if staging.exists() and not staging.is_symlink():
            shutil.rmtree(staging)

    return {"repository": repository, "commit": commit, "source_dir": str(source), "manifest": manifest}
