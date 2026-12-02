"""Resolve QuickKV's data location before any service opens user files."""

import configparser
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, time
from uuid import uuid4


DATA = "用户数据"
LIBRARIES = "MD词库-需自动载入的请放入"
MANIFEST = "profile.json"


class ProfileError(ValueError):
    pass


def canonical(path):
    return Path(path).resolve()


def path_key(path):
    return os.path.normcase(os.fspath(canonical(path)))


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ProfileError("资料库记录格式错误")
    return data


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def has_legacy_data(root):
    for folder in (DATA, LIBRARIES):
        path = root / folder
        if path.is_dir() and any(item.is_file() and item.name.casefold() not in
                                 {".gitkeep", ".gitignore", "desktop.ini", "thumbs.db"} for item in path.rglob("*")):
            return True
    return False


@dataclass(frozen=True)
class Profile:
    root: Path
    name: str
    kind: str
    origin: str = ""
    blank: bool = False
    migrated_at: float = 0


class DataProfiles:
    def __init__(self, local_root, program_root, *, isolated=False):
        self.home = canonical(local_root) / "QuickKV"
        self.isolated = isolated
        self.managed = self.home / "Profiles"
        self.program_root = canonical(program_root)
        entry_id = hashlib.sha256(path_key(program_root).encode("utf-8")).hexdigest()
        self.entry = self.home / "Entries" / (entry_id + ".json")
        self.links = self.home / "Custom"

    def preferences(self):
        return read_json(self.entry) or {}

    def profile(self, root):
        root = canonical(root)
        if not root.is_dir():
            raise ProfileError(f"资料库位置不可用：{root}")
        record = read_json(root / MANIFEST)
        if record is None:
            if root == self.managed / "initial":
                return Profile(root, "初始配置", "Windows 数据目录")
            if not has_legacy_data(root):
                raise ProfileError(f"没有找到 QuickKV 资料：{root}")
            kind = "旧版目录" if root == self.program_root else "自定义目录"
            return Profile(root, "旧版目录" if kind == "旧版目录" else root.name, kind)
        name = record.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ProfileError(f"资料库名称无效：{root}")
        origin = record.get("origin", "")
        if not isinstance(origin, str) or (origin and not Path(origin).is_absolute()):
            raise ProfileError(f"资料库来源路径无效：{root}")
        migrated_at = record.get("migrated_at", 0)
        return Profile(root, name, "Windows 数据目录" if root.parent == self.managed else "自定义目录",
                       origin, record.get("blank", False) is True,
                       migrated_at if type(migrated_at) in (int, float) else 0)

    def resolve(self):
        chosen = self.preferences().get("selected")
        if chosen is not None:
            if not isinstance(chosen, str) or not Path(chosen).is_absolute():
                raise ProfileError("当前资料库路径无效")
            return self.profile(chosen)
        if has_legacy_data(self.program_root):
            return Profile(self.program_root, "旧版目录", "旧版目录")
        root = self.managed / "initial"
        root.mkdir(parents=True, exist_ok=True)
        return self.profile(root)

    def list_profiles(self):
        roots = [self.program_root] if has_legacy_data(self.program_root) else []
        if (self.managed / "initial").is_dir():
            roots.append(self.managed / "initial")
        roots.extend(path.parent for path in self.managed.glob("*/" + MANIFEST))
        for link in self.links.glob("*.json"):
            try:
                record = read_json(link)
                if record and isinstance(record.get("root"), str) and Path(record["root"]).is_absolute():
                    roots.append(Path(record["root"]))
            except (OSError, ValueError):
                continue
        result = {}
        for root in roots:
            try:
                item = self.profile(root)
            except (OSError, ValueError):
                continue
            result[path_key(root)] = item
        return sorted(result.values(), key=lambda item: (item.name.casefold(), str(item.root).casefold()))

    def choose(self, profile, *, recover=False):
        try:
            previous = self.preferences()
        except ValueError:
            if not recover:
                raise
            previous = {}
        root = self.profile(profile.root).root
        for directory in (root, root / DATA, root / LIBRARIES):
            if directory.exists():
                with NamedTemporaryFile(dir=directory):
                    pass
        updated = dict(previous, selected=os.fspath(root))
        write_json(self.entry, updated)

        def rollback():
            if self.preferences() == updated:
                write_json(self.entry, previous)

        return rollback

    def pin(self, profile, enabled):
        settings = self.preferences()
        pinned = [path for path in self.pinned_paths(settings) if path != str(profile.root)]
        if enabled:
            pinned.append(str(profile.root))
        write_json(self.entry, dict(settings, pinned=pinned))

    @staticmethod
    def pinned_paths(settings):
        paths = settings.get("pinned", [])
        return [path for path in paths if isinstance(path, str)] if isinstance(paths, list) else []

    def pinned(self):
        try:
            paths = self.pinned_paths(self.preferences())
        except (OSError, ValueError):
            return []
        if not paths:
            return []
        return [item for item in self.list_profiles() if str(item.root) in paths]

    def _custom_path(self, path):
        root = canonical(path)
        if root == self.home or root.is_relative_to(self.home) or self.home.is_relative_to(root):
            raise ProfileError("请选择 Windows 默认资料库目录之外的自定义位置")
        if any((parent / ".git").exists() for parent in (root, *root.parents)):
            raise ProfileError("自定义资料库须放在 Git 工作区之外")
        if root == self.program_root or self.program_root.is_relative_to(root):
            raise ProfileError("请选择独立的资料库目录")
        for existing in self.list_profiles():
            if root != existing.root and (root.is_relative_to(existing.root) or existing.root.is_relative_to(root)):
                raise ProfileError("资料库目录不能互相嵌套")
        return root

    def _register(self, root):
        identity = hashlib.sha256(path_key(root).encode("utf-8")).hexdigest()
        write_json(self.links / (identity + ".json"), {"root": str(root)})

    def add_existing(self, path):
        root = self._custom_path(path)
        item = self.profile(root)
        self._register(root)
        return item

    def create(self, name, *, path=None, blank=False):
        name = name.strip()
        if not name:
            raise ProfileError("请输入资料库名称")
        root = self.managed / uuid4().hex if path is None else self._custom_path(path)
        root.mkdir(parents=True, exist_ok=True)
        if any(root.iterdir()):
            raise ProfileError("新建资料库需要空文件夹；已有资料请使用「添加已有资料库」")
        write_json(root / MANIFEST, {"name": name, "blank": blank})
        if path is not None:
            self._register(root)
        return self.profile(root)

    def rename(self, profile, name):
        name = name.strip()
        if not name or profile.kind == "旧版目录":
            raise ProfileError("请输入名称；旧版资料可在迁移后命名")
        record = read_json(profile.root / MANIFEST) or {}
        write_json(profile.root / MANIFEST, dict(record, name=name))

    def migrations(self, profile):
        source = path_key(profile.root)
        matches = [item for item in self.list_profiles() if item.origin and path_key(item.origin) == source]
        return sorted(matches, key=lambda item: item.migrated_at, reverse=True)

    def migrate(self, profile, name):
        if not name.strip() or not has_legacy_data(profile.root):
            raise ProfileError("没有可迁移的资料，或未填写名称")
        self.managed.mkdir(parents=True, exist_ok=True)
        target = self.managed / uuid4().hex
        with TemporaryDirectory(dir=self.managed, prefix=".migration-") as folder:
            staged = Path(folder) / "data"
            staged.mkdir()
            files = migration_files(profile.root)
            verified = {}
            for relative in files:
                source, destination = profile.root / relative, staged / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if source.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
                    copy_database(source, destination)
                else:
                    shutil.copy2(source, destination)
                    verified[relative] = digest(destination)
            if files != migration_files(profile.root) or any(
                    digest(profile.root / relative) != value for relative, value in verified.items()):
                raise ProfileError("迁移期间资料发生变化，请关闭正在编辑词库的程序后重试")
            rewrite_references(staged, profile.root, target)
            rewrite_ranking(staged, profile.root, target, files)
            write_json(staged / MANIFEST, {
                "name": name.strip(), "origin": str(profile.root), "blank": True, "migrated_at": time(),
            })
            staged.rename(target)
        return self.profile(target)


def migration_files(root):
    files = []

    def visit(path):
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ProfileError(f"资料目录包含链接或重解析点，无法安全迁移：{path}")
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            relative = path.relative_to(root)
            suffix = next((ending for ending in ("-wal", "-shm", "-journal") if path.name.endswith(ending)), None)
            database = path.with_name(path.name[:-len(suffix)]) if suffix else None
            if database and database.suffix.lower() in (".sqlite", ".sqlite3", ".db") and database.is_file():
                return
            if relative != Path(DATA) / "cache.json":
                files.append(relative)
        else:
            raise ProfileError(f"无法迁移非常规文件：{path}")

    for subfolder in (DATA, LIBRARIES):
        path = root / subfolder
        if path.exists() or path.is_symlink():
            visit(path)
    return sorted(files)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def copy_database(source, destination):
    busy_since = None

    def progress(status, _remaining, _total):
        nonlocal busy_since
        if status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            busy_since = None
        elif busy_since is None:
            busy_since = monotonic()
        elif monotonic() - busy_since >= 8:
            raise ProfileError(f"数据库正在被其他进程使用：{source.name}")

    with (closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as original,
          closing(sqlite3.connect(destination)) as copied):
        original.backup(copied, pages=256, progress=progress, sleep=0.05)
        if copied.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ProfileError("资料库数据库完整性校验失败")
        if copied.execute("SELECT 1 FROM sqlite_master WHERE name='library_intent'").fetchone() and copied.execute(
                "SELECT 1 FROM library_intent LIMIT 1").fetchone():
            raise ProfileError("词库存在待恢复操作，请先完成恢复再迁移")


def rewrite_references(staged, original, target):
    def remap(raw):
        path = Path(raw)
        if not path.is_absolute():
            return raw
        for folder in (DATA, LIBRARIES):
            try:
                relative = canonical(path).relative_to(original / folder)
            except ValueError:
                continue
            return str(target / folder / relative)
        return raw

    config_file = staged / DATA / "config.ini"
    if config_file.exists():
        config = configparser.ConfigParser()
        with config_file.open(encoding="utf-8") as stream:
            config.read_file(stream)
        changed = False
        for key in ("libraries", "auto_libraries"):
            if config.has_option("General", key):
                try:
                    raw = config.get("General", key)
                except configparser.InterpolationError:
                    raw = config.get("General", key, raw=True)
                items = json.loads(raw)
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        relocated = remap(item["path"])
                        changed |= relocated != item["path"]
                        item["path"] = relocated
                config.set("General", key, json.dumps(items, ensure_ascii=False).replace("%", "%%"))
        if changed:
            with config_file.open("w", encoding="utf-8") as stream:
                config.write(stream)

    database = staged / DATA / "组合输入.sqlite3"
    if database.exists():
        with closing(sqlite3.connect(database)) as connection:
            row = connection.execute("SELECT data FROM records WHERE key='catalog'").fetchone()
            if row:
                catalog = json.loads(row[0])
                for group in catalog.get("groups", []):
                    for option in group.get("options", []):
                        if option.get("source"):
                            option["source"] = remap(option["source"])
                connection.execute("UPDATE records SET data=? WHERE key='catalog'",
                                   (json.dumps(catalog, ensure_ascii=False),))
                connection.commit()


def rewrite_ranking(staged, original, target, files):
    ranking_file = staged / DATA / "ranking_state.json"
    state = read_json(ranking_file)
    if state is None:
        return
    favorites = state.get("favorites", {})
    usage = state.get("usage_stats", {})
    if not isinstance(favorites, dict) or not isinstance(usage, dict):
        raise ProfileError("收藏和使用记录格式错误")
    if not favorites and not usage:
        return
    from core.ranking_state import RankingStateManager
    from core.word_source import WordSource

    changed = False
    for relative in files:
        if relative.suffix.lower() != ".md":
            continue
        for block in WordSource(str(staged / relative)).word_blocks:
            old = RankingStateManager.make_entry_id(original / relative, block["full_content"])
            if old in favorites or old in usage:
                new = RankingStateManager.make_entry_id(target / relative, block["full_content"])
                for entries in (favorites, usage):
                    if old in entries:
                        entries[new] = entries.pop(old)
                changed = True
    if changed:
        write_json(ranking_file, state)
