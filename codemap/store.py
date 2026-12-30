from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from codemap.parsers import EXTENSION_LANGUAGES, ParseResult, detect_language, parse_source

SCHEMA_VERSION = "2"
DEFAULT_MAX_FILE_BYTES = 512 * 1024
DEFAULT_MAX_FILES = 25000
AUTO_SYNC_MAX_AGE_SECONDS = 2.0
BINARY_SNIFF_BYTES = 4096
RACY_CLEAN_NS = 2_000_000_000
FRESH_DB_GRACE_SECONDS = 60.0
CODEMAP_DB_NAME_RE = re.compile(r"^.+-[0-9a-f]{16}\.db$")
JAVA_KT_STDLIB_PREFIXES = ("java.", "javax.", "kotlin.", "kotlinx.", "android.", "scala.")
SCHEMA_DDL_STATEMENTS: Tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY,
        path TEXT UNIQUE NOT NULL,
        language TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        lines INTEGER NOT NULL,
        parse_warning TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS symbols (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        qualified_name TEXT NOT NULL,
        kind TEXT NOT NULL,
        start_line INTEGER NOT NULL,
        end_line INTEGER NOT NULL,
        signature TEXT NOT NULL,
        doc TEXT NOT NULL,
        parent_qualified_name TEXT,
        is_exported INTEGER NOT NULL,
        metadata_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_name_lower ON symbols(lower(name))",
    "CREATE INDEX IF NOT EXISTS idx_symbols_qname ON symbols(qualified_name)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_qname_lower ON symbols(lower(qualified_name))",
    "CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind)",
    """
    CREATE TABLE IF NOT EXISTS imports (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        imported_name TEXT,
        alias TEXT,
        level INTEGER NOT NULL,
        line INTEGER NOT NULL,
        resolved_file_id INTEGER REFERENCES files(id) ON DELETE SET NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_imports_file ON imports(file_id)",
    "CREATE INDEX IF NOT EXISTS idx_imports_resolved ON imports(resolved_file_id)",
    """
    CREATE TABLE IF NOT EXISTS edges (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
        source_qualified_name TEXT,
        target_name TEXT NOT NULL,
        receiver TEXT,
        target_symbol_id INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
        kind TEXT NOT NULL,
        line INTEGER NOT NULL,
        confidence REAL NOT NULL,
        is_extra_candidate INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_edges_file ON edges(file_id)",
    "CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_symbol_id)",
    "CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_symbol_id)",
    "CREATE INDEX IF NOT EXISTS idx_edges_kind ON edges(kind)",
    "CREATE INDEX IF NOT EXISTS idx_edges_target_name ON edges(target_name)",
    "CREATE INDEX IF NOT EXISTS idx_edges_extra ON edges(id) WHERE is_extra_candidate = 1",
)

PRUNED_DIRS: Set[str] = {
    ".git",
    "node_modules",
    "dist",
    "build",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".next",
    "vendor",
    "coverage",
}

BUILTIN_CALLEES: Set[str] = {
    "abs", "all", "any", "ascii", "bin", "bool", "breakpoint", "bytearray", "bytes",
    "callable", "chr", "classmethod", "compile", "complex", "delattr", "dict", "dir",
    "divmod", "enumerate", "eval", "exec", "filter", "float", "format", "frozenset",
    "getattr", "globals", "hasattr", "hash", "help", "hex", "id", "input", "int",
    "isinstance", "issubclass", "iter", "len", "list", "locals", "map", "max",
    "memoryview", "min", "next", "object", "oct", "open", "ord", "pow", "print",
    "property", "range", "repr", "reversed", "round", "set", "setattr", "slice",
    "sorted", "staticmethod", "str", "sum", "super", "tuple", "type", "vars", "zip",
    "Exception", "ValueError", "TypeError", "KeyError", "RuntimeError", "OSError",
    "AttributeError", "IndexError", "NotImplementedError", "FileNotFoundError",
    "append", "extend", "pop", "items", "keys", "values", "strip", "lstrip", "rstrip",
    "split", "rsplit", "splitlines", "join", "replace", "startswith", "endswith",
    "lower", "upper", "find", "rfind", "encode", "decode", "setdefault", "discard",
    "log", "warn", "error", "info", "debug", "push", "shift", "unshift", "splice",
    "concat", "includes", "indexOf", "forEach", "reduce", "some", "every", "flat",
    "flatMap", "toString", "valueOf", "stringify", "assign", "entries", "freeze",
    "Promise", "Error", "Array", "Object", "String", "Number", "Boolean", "Date",
    "setTimeout", "clearTimeout", "setInterval", "clearInterval", "require", "then",
    "catch", "finally",
    "Println", "Printf", "Sprintf", "Errorf", "Fprintf", "make", "new", "cap",
    "delete", "panic", "recover", "unwrap", "expect", "clone", "into", "to_string",
    "to_owned", "as_str", "as_ref", "into_iter", "collect", "is_empty", "contains",
    "and_then", "unwrap_or", "unwrap_or_else", "println", "equals", "hashCode",
    "size", "isEmpty", "stream", "substring", "trim", "length",
}

BUILTIN_RECEIVERS: Set[str] = {
    "console", "Math", "JSON", "Object", "Array", "String", "Number", "Promise",
    "fmt", "strings", "strconv", "os", "sys", "re", "json", "time", "math",
    "logging", "unittest", "itertools", "functools", "collections", "pathlib",
    "subprocess", "shutil", "tempfile", "hashlib", "sqlite3", "argparse",
    "System", "System.out", "System.err", "Arrays", "Collections", "Objects",
}

CODE_EXTENSION_CANDIDATES: Tuple[str, ...] = (
    ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".py", ".pyi", ".go", ".rs", ".java", ".kt", ".kts",
)

INDEX_FILE_NAMES: Tuple[str, ...] = (
    "__init__.py",
    "index.ts",
    "index.tsx",
    "index.mts",
    "index.cts",
    "index.js",
    "index.jsx",
    "index.mjs",
    "index.cjs",
    "mod.rs",
)

_LANGUAGE_FAMILIES: Dict[str, frozenset[str]] = {
    "typescript": frozenset({"typescript", "javascript"}),
    "javascript": frozenset({"typescript", "javascript"}),
    "java": frozenset({"java", "kotlin"}),
    "kotlin": frozenset({"java", "kotlin"}),
    "c": frozenset({"c", "cpp"}),
    "cpp": frozenset({"c", "cpp"}),
}

_SEARCH_CHUNK_RE = re.compile(r"[A-Za-z0-9]+")
_CAMEL_PART_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")


def _compatible_languages(lang: str) -> frozenset[str]:
    return _LANGUAGE_FAMILIES.get(lang, frozenset({lang}))


def _build_search_tokens(name: str, qualified_name: str, path: str) -> str:
    seen: Set[str] = set()
    tokens: List[str] = []
    for text in (name, qualified_name, path):
        if not text:
            continue
        for chunk in _SEARCH_CHUNK_RE.findall(text):
            low = chunk.lower()
            if low not in seen:
                seen.add(low)
                tokens.append(low)
            for part in _CAMEL_PART_RE.findall(chunk):
                part_low = part.lower()
                if part_low not in seen:
                    seen.add(part_low)
                    tokens.append(part_low)
    return " ".join(tokens)

ESM_JS_TO_TS_EXTS: Dict[str, Tuple[str, ...]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx", ".ts"),
    ".mjs": (".mts", ".ts"),
    ".cjs": (".cts", ".ts"),
}


def _is_lock_error(err: sqlite3.Error) -> bool:
    msg = str(err).lower()
    return "locked" in msg or "busy" in msg


def _is_readonly_error(err: sqlite3.Error) -> bool:
    msg = str(err).lower()
    return "readonly" in msg or "permission" in msg or "unable to open" in msg


def _begin_immediate(conn: sqlite3.Connection, retries: int = 8) -> None:
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as err:
            if not _is_lock_error(err) or attempt == retries - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


@contextmanager
def _db_file_lock(db_path: Path, exclusive: bool = True, blocking: bool = True) -> Iterator[bool]:
    if fcntl is None:
        yield True
        return
    lock_path = db_path.with_name(db_path.name + ".lock")
    fd: Optional[int] = None
    acquired = False
    try:
        try:
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            if not blocking:
                yield False
                return
            yield True
            return
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
            acquired = True
        except BlockingIOError:
            yield False
            return
        except OSError:
            yield blocking
            return
        yield True
    finally:
        if fd is not None:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass


def _canonical_fs_path(path: Path) -> str:
    real = os.path.realpath(str(path))
    if sys.platform == "darwin" and fcntl is not None and hasattr(fcntl, "F_GETPATH"):
        fd: Optional[int] = None
        try:
            fd = os.open(real, os.O_RDONLY)
            buf = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(4096))
            raw = buf.split(b"\x00", 1)[0]
            if raw:
                return raw.decode("utf-8", errors="surrogateescape")
        except OSError:
            pass
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return real


def _is_valid_utf8_path(path_text: str) -> bool:
    try:
        path_text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _validate_cache_dir(cache_dir: Path) -> Path:
    if os.path.islink(cache_dir):
        raise CodeMapError(f"Refusing to use symlinked cache directory: {cache_dir}")
    if os.path.lexists(cache_dir):
        if not cache_dir.is_dir():
            raise CodeMapError(f"Cache path exists and is not a directory: {cache_dir}")
        if hasattr(os, "getuid"):
            try:
                st = os.lstat(cache_dir)
                if st.st_uid != os.getuid():
                    raise CodeMapError(f"Cache directory {cache_dir} is not owned by the current user")
            except OSError as err:
                raise CodeMapError(f"Cannot stat cache directory {cache_dir}: {err}") from err
    else:
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(cache_dir, 0o700)
        except OSError:
            pass
    return cache_dir


class CodeMapError(Exception):
    pass


@dataclass
class SyncStats:
    added: int = 0
    modified: int = 0
    deleted: int = 0
    unchanged: int = 0
    skipped: int = 0
    duration_ms: int = 0
    truncated: bool = False
    total_discovered: int = 0


def is_test_path(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/").lower()
    parts = normalized.split("/")
    filename = parts[-1]
    if any(part in ("test", "tests", "__tests__", "spec", "specs") for part in parts[:-1]):
        return True
    if filename in ("test", "tests") or filename.startswith("test_"):
        return True
    stem = filename.rsplit(".", 1)[0]
    if re.search(r"(?:_test|\.test|_spec|\.spec)(?:\.[^.]+)*$", stem):
        return True
    if re.search(r"(?:^|/)(?:test_[^/]+|[^/]+(?:_test|\.test|_spec|\.spec|Test|Tests)\.[^/.]+)$", rel_path):
        return True
    return False


def resolve_repo_root(path: Optional[Path] = None) -> Path:
    target = (path if path is not None else Path.cwd()).expanduser()
    if not target.exists():
        raise CodeMapError(f"Path does not exist: {target}")
    resolved = target.resolve()
    search_dir = resolved.parent if resolved.is_file() else resolved
    try:
        proc = subprocess.run(
            ["git", "-C", str(search_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return search_dir


def get_cache_dir() -> Path:
    override = os.environ.get("CLAUDE_CODEMAP_CACHE_DIR", "").strip()
    if override:
        cache_dir = Path(override).expanduser()
    else:
        xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
        cache_dir = base / "claude-codemap"
    return _validate_cache_dir(cache_dir)


def get_db_path(repo_root: Path, cache_dir: Optional[Path] = None) -> Path:
    resolved_cache = _validate_cache_dir(cache_dir) if cache_dir is not None else get_cache_dir()
    real_root = _canonical_fs_path(repo_root)
    digest = hashlib.sha256(real_root.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", repo_root.name or "repo").strip("._") or "repo"
    return resolved_cache / f"{safe_name}-{digest}.db"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


@dataclass
class _GitignoreRule:
    regex: re.Pattern[str]
    base_dir: str
    negated: bool
    dir_only: bool


def _gitignore_pattern_to_regex(pattern: str, anchored: bool, dir_only: bool) -> re.Pattern[str]:
    out: List[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        if ch == "[":
            end = pattern.find("]", i + 1)
            if end != -1:
                cls = pattern[i + 1 : end]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                if cls and cls != "^":
                    try:
                        re.compile(f"[{cls}]")
                        out.append(f"[{cls}]")
                        i = end + 1
                        continue
                    except re.error:
                        pass
        out.append(re.escape(ch))
        i += 1
    body = "".join(out)
    prefix = "^" if anchored else "(?:^|/)"
    suffix = "(?:/.*)?$" if dir_only else "(?:/.*)?$"
    try:
        return re.compile(prefix + body + suffix)
    except re.error:
        return re.compile(prefix + re.escape(pattern) + suffix)


def _load_gitignore_rules(directory: Path, base_dir: str = "") -> List[_GitignoreRule]:
    gitignore = directory / ".gitignore"
    if not gitignore.is_file() or gitignore.is_symlink():
        return []
    rules: List[_GitignoreRule] = []
    try:
        raw_lines = gitignore.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []
    for raw in raw_lines:
        line = raw.rstrip("\r")
        # Strip unescaped trailing spaces per gitignore spec
        while line.endswith(" ") and not line.endswith("\\ "):
            line = line[:-1]
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:]
        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        anchored = line.startswith("/") or "/" in line
        if line.startswith("/"):
            line = line.lstrip("/")
        if not line:
            continue
        rules.append(
            _GitignoreRule(
                regex=_gitignore_pattern_to_regex(line, anchored=anchored, dir_only=dir_only),
                base_dir=base_dir,
                negated=negated,
                dir_only=dir_only,
            )
        )
    return rules


def _matches_gitignore(rel_path: str, is_dir: bool, rules: Sequence[_GitignoreRule]) -> bool:
    if not rules:
        return False
    ignored = False
    for rule in rules:
        if rule.base_dir:
            prefix = rule.base_dir + "/"
            if not rel_path.startswith(prefix):
                continue
            target = rel_path[len(prefix) :]
        else:
            target = rel_path
        if rule.dir_only and not is_dir:
            if rule.negated:
                continue
            if "/" not in target:
                continue
            parent = target.rsplit("/", 1)[0]
            if not rule.regex.search(parent):
                continue
            ignored = True
            continue
        if rule.regex.search(target):
            ignored = not rule.negated
    return ignored


class CodeMapStore:
    def __init__(
        self,
        repo_root: Optional[Path] = None,
        cache_dir: Optional[Path] = None,
        enable_fts5: Optional[bool] = None,
    ) -> None:
        self.repo_root = resolve_repo_root(repo_root)
        self.cache_dir = _validate_cache_dir(cache_dir) if cache_dir is not None else get_cache_dir()
        self.db_path = get_db_path(self.repo_root, self.cache_dir)
        self.max_file_bytes = _env_int("CODEMAP_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES)
        self.max_files = _env_int("CODEMAP_MAX_FILES", DEFAULT_MAX_FILES)
        self._fts5_override = enable_fts5
        self._fts5_enabled: bool = False
        self.conn: sqlite3.Connection = None  # type: ignore[assignment]
        self._open_and_init()

    def _unlink_db_and_sidecars(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = self.db_path.with_name(self.db_path.name + suffix)
            try:
                if os.path.lexists(p):
                    p.unlink()
            except OSError:
                pass

    def _open_and_init(self) -> None:
        for attempt in range(2):
            try:
                self.conn = self._open_connection()
                self._init_schema()
                return
            except sqlite3.DatabaseError as err:
                self.close()
                if _is_lock_error(err) or attempt == 1:
                    raise
                with _db_file_lock(self.db_path, exclusive=True):
                    self._unlink_db_and_sidecars()
            except BaseException:
                self.close()
                raise

    def __enter__(self) -> CodeMapStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None  # type: ignore[assignment]

    def _open_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        existed = os.path.lexists(self.db_path)
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            if not existed:
                try:
                    os.chmod(self.db_path, 0o600)
                except OSError:
                    pass
            for attempt in range(8):
                try:
                    conn.execute("PRAGMA journal_mode = WAL")
                    break
                except sqlite3.OperationalError as err:
                    if not _is_lock_error(err) or attempt == 7:
                        raise
                    time.sleep(0.02 * (attempt + 1))
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.create_function("is_test_path", 1, lambda p: 1 if (p and is_test_path(str(p))) else 0)
            return conn
        except BaseException:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise

    def _schema_is_current(self) -> Tuple[bool, bool]:
        try:
            tables = {
                str(r[0])
                for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        except sqlite3.DatabaseError:
            raise
        if "meta" not in tables or "files" not in tables or "symbols" not in tables or "imports" not in tables or "edges" not in tables:
            return False, False
        meta_rows = self.conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('schema_version', 'repo_root', 'fts5_enabled')"
        ).fetchall()
        meta = {str(r["key"]): str(r["value"]) for r in meta_rows}
        if meta.get("schema_version") != SCHEMA_VERSION:
            return False, False
        if meta.get("repo_root") != str(self.repo_root):
            return False, False
        has_fts_table = "symbols_fts" in tables
        fts_meta = meta.get("fts5_enabled") == "1"
        if self._fts5_override is False:
            if has_fts_table or fts_meta:
                return False, False
            return True, False
        if not has_fts_table or not fts_meta:
            return False, False
        has_fts = self.conn.execute("SELECT 1 FROM symbols_fts LIMIT 1").fetchone()
        if has_fts is None:
            has_symbols = self.conn.execute("SELECT 1 FROM symbols LIMIT 1").fetchone()
            if has_symbols is not None:
                return False, True
        return True, True

    def _init_schema(self) -> None:
        is_current, cached_fts = self._schema_is_current()
        if is_current:
            self._fts5_enabled = cached_fts
            return

        with _db_file_lock(self.db_path, exclusive=True):
            is_current, cached_fts = self._schema_is_current()
            if is_current:
                self._fts5_enabled = cached_fts
                return

            _begin_immediate(self.conn)
            try:
                has_meta = (
                    self.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
                    ).fetchone()
                    is not None
                )
                existing_version = self.get_meta("schema_version") if has_meta else None
                if existing_version is not None and existing_version != SCHEMA_VERSION:
                    self._drop_all_tables()

                for ddl in SCHEMA_DDL_STATEMENTS:
                    self.conn.execute(ddl)

                if self._fts5_override is False:
                    self.conn.execute("DROP TABLE IF EXISTS symbols_fts")
                    fts_enabled = False
                else:
                    try:
                        self.conn.execute(
                            "CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5("
                            "name, qualified_name, signature, doc, path, search_tokens)"
                        )
                        fts_enabled = True
                    except sqlite3.OperationalError:
                        fts_enabled = False

                desired_meta = {
                    "schema_version": SCHEMA_VERSION,
                    "repo_root": str(self.repo_root),
                    "fts5_enabled": "1" if fts_enabled else "0",
                }
                for mkey, mval in desired_meta.items():
                    if self.get_meta(mkey) != mval:
                        self.set_meta(mkey, mval)

                if fts_enabled:
                    has_fts = self.conn.execute("SELECT 1 FROM symbols_fts LIMIT 1").fetchone()
                    if has_fts is None:
                        symbol_rows = self.conn.execute(
                            "SELECT s.id, s.name, s.qualified_name, s.signature, s.doc, f.path "
                            "FROM symbols s JOIN files f ON f.id = s.file_id"
                        ).fetchall()
                        if symbol_rows:
                            self.conn.executemany(
                                "INSERT INTO symbols_fts (rowid, name, qualified_name, signature, doc, path, search_tokens) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                [
                                    (
                                        r["id"],
                                        r["name"],
                                        r["qualified_name"],
                                        r["signature"],
                                        r["doc"],
                                        r["path"],
                                        _build_search_tokens(r["name"], r["qualified_name"], r["path"]),
                                    )
                                    for r in symbol_rows
                                ],
                            )

                self.conn.execute("COMMIT")
                self._fts5_enabled = fts_enabled
            except BaseException:
                try:
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def _drop_all_tables(self) -> None:
        for table in ("symbols_fts", "edges", "imports", "symbols", "files", "meta"):
            self.conn.execute(f"DROP TABLE IF EXISTS {table}")

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @property
    def fts5_enabled(self) -> bool:
        return self._fts5_enabled

    def ensure_synced(self, sync: bool = True, max_age_seconds: float = AUTO_SYNC_MAX_AGE_SECONDS) -> Optional[SyncStats]:
        if not sync:
            return None
        last_sync_raw = self.get_meta("last_sync_ts")
        if last_sync_raw is None:
            return self.sync()
        try:
            age = time.time() - float(last_sync_raw)
        except ValueError:
            return self.sync()
        if age > max_age_seconds:
            return self.sync()
        return None

    def _discover_files(self) -> Tuple[List[str], bool, int]:
        git_files = self._discover_via_git()
        if git_files is not None:
            candidates = git_files
        else:
            candidates = self._discover_via_walk()
        filtered: List[str] = []
        for rel in candidates:
            suffix = Path(rel).suffix.lower()
            if not suffix or suffix in EXTENSION_LANGUAGES:
                filtered.append(rel)
        total = len(filtered)
        truncated = total > self.max_files
        if truncated:
            filtered = filtered[: self.max_files]
        return filtered, truncated, total

    def _discover_via_git(self) -> Optional[List[str]]:
        try:
            check = subprocess.run(
                ["git", "-C", str(self.repo_root), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=5,
            )
            if check.returncode != 0 or check.stdout.strip() != "true":
                return None
            proc = subprocess.run(
                ["git", "-C", str(self.repo_root), "ls-files", "-co", "--exclude-standard", "-z"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15,
            )
            if proc.returncode != 0:
                return None
        except (OSError, subprocess.SubprocessError):
            return None

        paths: List[str] = []
        seen: Set[str] = set()
        for raw_entry in proc.stdout.split(b"\x00"):
            if not raw_entry:
                continue
            try:
                rel = raw_entry.decode("utf-8").replace("\\", "/")
            except UnicodeDecodeError:
                continue
            if rel in seen:
                continue
            parts = rel.split("/")
            if any(part in PRUNED_DIRS for part in parts[:-1]):
                continue
            seen.add(rel)
            paths.append(rel)
        paths.sort()
        return paths

    def _discover_via_walk(self) -> List[str]:
        rules_by_dir: Dict[str, List[_GitignoreRule]] = {"": _load_gitignore_rules(self.repo_root, "")}
        paths: List[str] = []
        for dirpath, dirnames, filenames in os.walk(self.repo_root):
            try:
                rel_dir = Path(dirpath).relative_to(self.repo_root).as_posix()
            except ValueError:
                continue
            if not _is_valid_utf8_path(rel_dir):
                dirnames[:] = []
                continue
            norm_dir = "" if rel_dir == "." else rel_dir
            if norm_dir not in rules_by_dir:
                parent_dir = "" if "/" not in norm_dir else norm_dir.rsplit("/", 1)[0]
                inherited = list(rules_by_dir.get(parent_dir, []))
                inherited.extend(_load_gitignore_rules(Path(dirpath), norm_dir))
                rules_by_dir[norm_dir] = inherited
            active_rules = rules_by_dir[norm_dir]

            kept_dirs: List[str] = []
            for dname in sorted(dirnames):
                if dname in PRUNED_DIRS or not _is_valid_utf8_path(dname):
                    continue
                if os.path.islink(os.path.join(dirpath, dname)):
                    continue
                rel_sub = dname if not norm_dir else f"{norm_dir}/{dname}"
                if _matches_gitignore(rel_sub, True, active_rules):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                if not _is_valid_utf8_path(fname):
                    continue
                if os.path.islink(os.path.join(dirpath, fname)):
                    continue
                rel_file = fname if not norm_dir else f"{norm_dir}/{fname}"
                if _matches_gitignore(rel_file, False, active_rules):
                    continue
                paths.append(rel_file)
        return paths

    def _delete_file_record(self, file_id: int) -> None:
        if self.fts5_enabled:
            self.conn.execute(
                "DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?)",
                (file_id,),
            )
        self.conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

    def _replace_file_contents(
        self,
        file_id: int,
        rel_path: str,
        parsed: ParseResult,
    ) -> None:
        if self.fts5_enabled:
            self.conn.execute(
                "DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?)",
                (file_id,),
            )
        self.conn.execute("DELETE FROM edges WHERE file_id = ?", (file_id,))
        self.conn.execute("DELETE FROM imports WHERE file_id = ?", (file_id,))
        self.conn.execute("DELETE FROM symbols WHERE file_id = ?", (file_id,))

        qname_to_symbol_id: Dict[str, int] = {}
        symbols_by_qname: Dict[str, List[Tuple[int, int, int]]] = {}
        fts_rows: List[Tuple[int, str, str, str, str, str, str]] = []

        for sym in parsed.symbols:
            cur = self.conn.execute(
                """
                INSERT INTO symbols (
                    file_id, name, qualified_name, kind, start_line, end_line,
                    signature, doc, parent_qualified_name, is_exported, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_id,
                    sym.name,
                    sym.qualified_name,
                    sym.kind,
                    sym.start_line,
                    sym.end_line,
                    sym.signature,
                    sym.doc,
                    sym.parent_qualified_name,
                    1 if sym.is_exported else 0,
                    json.dumps(sym.metadata, separators=(",", ":")),
                ),
            )
            sym_id = int(cur.lastrowid)
            qname_to_symbol_id[sym.qualified_name] = sym_id
            symbols_by_qname.setdefault(sym.qualified_name, []).append((sym.start_line, sym.end_line, sym_id))
            if self.fts5_enabled:
                fts_rows.append(
                    (
                        sym_id,
                        sym.name,
                        sym.qualified_name,
                        sym.signature,
                        sym.doc,
                        rel_path,
                        _build_search_tokens(sym.name, sym.qualified_name, rel_path),
                    )
                )

        def pick_source_symbol_id(qname: Optional[str], line: int) -> Optional[int]:
            if not qname:
                return None
            spans = symbols_by_qname.get(qname)
            if not spans:
                return None
            if len(spans) == 1:
                return spans[0][2]
            containing = [sid for s_line, e_line, sid in spans if s_line <= line <= e_line]
            if containing:
                return containing[-1]
            return qname_to_symbol_id.get(qname)

        if fts_rows:
            self.conn.executemany(
                "INSERT INTO symbols_fts (rowid, name, qualified_name, signature, doc, path, search_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                fts_rows,
            )

        if parsed.imports:
            self.conn.executemany(
                """
                INSERT INTO imports (file_id, source, imported_name, alias, level, line, resolved_file_id)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                [
                    (file_id, imp.source, imp.imported_name, imp.alias, imp.level, imp.line)
                    for imp in parsed.imports
                ],
            )

        if parsed.edges:
            self.conn.executemany(
                """
                INSERT INTO edges (
                    file_id, source_symbol_id, source_qualified_name, target_name,
                    receiver, target_symbol_id, kind, line, confidence, is_extra_candidate
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 0.0, 0)
                """,
                [
                    (
                        file_id,
                        pick_source_symbol_id(edge.source_qualified_name, edge.line),
                        edge.source_qualified_name,
                        edge.target_name,
                        edge.receiver,
                        edge.kind,
                        edge.line,
                    )
                    for edge in parsed.edges
                ],
            )

    def sync(self, full: bool = False) -> SyncStats:
        started = time.monotonic()
        now_ns = time.time_ns()
        stats = SyncStats()

        with _db_file_lock(self.db_path, exclusive=True):
            discovered, truncated, total_discovered = self._discover_files()
            stats.truncated = truncated
            stats.total_discovered = total_discovered
            discovered_set = set(discovered)

            _begin_immediate(self.conn)
            try:
                if full:
                    if self.fts5_enabled:
                        self.conn.execute("DELETE FROM symbols_fts")
                    self.conn.execute("DELETE FROM edges")
                    self.conn.execute("DELETE FROM imports")
                    self.conn.execute("DELETE FROM symbols")
                    self.conn.execute("DELETE FROM files")

                existing: Dict[str, Tuple[int, int, int, str]] = {
                    row["path"]: (row["id"], row["mtime_ns"], row["size"], row["sha256"])
                    for row in self.conn.execute("SELECT id, path, mtime_ns, size, sha256 FROM files")
                }

                for old_path, (old_id, _, _, _) in existing.items():
                    if old_path not in discovered_set:
                        self._delete_file_record(old_id)
                        stats.deleted += 1

                for rel_path in discovered:
                    if not _is_valid_utf8_path(rel_path):
                        stats.skipped += 1
                        continue
                    abs_path = self.repo_root / rel_path
                    if abs_path.is_symlink():
                        if rel_path in existing:
                            self._delete_file_record(existing[rel_path][0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue
                    try:
                        abs_path.resolve().relative_to(self.repo_root)
                    except (OSError, ValueError):
                        if rel_path in existing:
                            self._delete_file_record(existing[rel_path][0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue

                    prev = existing.get(rel_path)
                    suffix = abs_path.suffix.lower()
                    quick_lang = detect_language(abs_path) if suffix else None
                    if suffix and quick_lang is None:
                        if prev is not None:
                            self._delete_file_record(prev[0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue

                    fd: Optional[int] = None
                    try:
                        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                        fd = os.open(abs_path, open_flags)
                        st = os.fstat(fd)
                        is_reg = (st.st_mode & 0o170000) == 0o100000
                        if not is_reg or st.st_size > self.max_file_bytes:
                            if prev is not None:
                                self._delete_file_record(prev[0])
                                stats.deleted += 1
                            stats.skipped += 1
                            continue

                        if (
                            prev is not None
                            and prev[1] == st.st_mtime_ns
                            and prev[2] == st.st_size
                            and abs(now_ns - st.st_mtime_ns) >= RACY_CLEAN_NS
                        ):
                            stats.unchanged += 1
                            continue

                        chunks: List[bytes] = []
                        while True:
                            buf = os.read(fd, 65536)
                            if not buf:
                                break
                            chunks.append(buf)
                        raw_bytes = b"".join(chunks)
                    except OSError:
                        if prev is not None:
                            self._delete_file_record(prev[0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue
                    finally:
                        if fd is not None:
                            try:
                                os.close(fd)
                            except OSError:
                                pass

                    if b"\x00" in raw_bytes[:BINARY_SNIFF_BYTES]:
                        if prev is not None:
                            self._delete_file_record(prev[0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue

                    stripped_bytes = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
                    first_nl = stripped_bytes.find(b"\n", 0, 256)
                    first_line_bytes = stripped_bytes[:first_nl] if first_nl != -1 else stripped_bytes[:256]
                    first_line = first_line_bytes.decode("utf-8", errors="replace")
                    language = quick_lang or detect_language(abs_path, first_line)
                    if language is None:
                        if prev is not None:
                            self._delete_file_record(prev[0])
                            stats.deleted += 1
                        stats.skipped += 1
                        continue

                    sha = hashlib.sha256(raw_bytes).hexdigest()
                    if prev is not None and prev[3] == sha:
                        self.conn.execute(
                            "UPDATE files SET mtime_ns = ?, size = ? WHERE id = ?",
                            (st.st_mtime_ns, st.st_size, prev[0]),
                        )
                        stats.unchanged += 1
                        continue

                    source = stripped_bytes.decode("utf-8", errors="replace")
                    line_count = source.count("\n") + (1 if source and not source.endswith("\n") else 0)
                    parsed = parse_source(source, rel_path, language)

                    if prev is None:
                        cur = self.conn.execute(
                            """
                            INSERT INTO files (path, language, size, mtime_ns, sha256, lines, parse_warning)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (rel_path, language, st.st_size, st.st_mtime_ns, sha, line_count, parsed.warning),
                        )
                        file_id = int(cur.lastrowid)
                        stats.added += 1
                    else:
                        file_id = prev[0]
                        self.conn.execute(
                            """
                            UPDATE files
                            SET language = ?, size = ?, mtime_ns = ?, sha256 = ?, lines = ?, parse_warning = ?
                            WHERE id = ?
                            """,
                            (language, st.st_size, st.st_mtime_ns, sha, line_count, parsed.warning, file_id),
                        )
                        stats.modified += 1

                    self._replace_file_contents(file_id, rel_path, parsed)

                if full or (stats.added + stats.modified + stats.deleted) > 0:
                    self._resolve_imports()
                    self._resolve_edges()

                elapsed_ms = int((time.monotonic() - started) * 1000)
                stats.duration_ms = elapsed_ms
                self.set_meta("last_sync_ts", f"{time.time():.6f}")
                self.set_meta("last_sync_ms", str(elapsed_ms))
                self.set_meta("truncated_files", "1" if truncated else "0")
                self.set_meta("total_discovered_files", str(total_discovered))
                self.set_meta("file_cap", str(self.max_files))
                self.conn.execute("COMMIT")
            except BaseException:
                try:
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return stats

    def _resolve_imports(self) -> None:
        files_rows = self.conn.execute("SELECT id, path, language FROM files").fetchall()
        path_to_id: Dict[str, int] = {}
        stem_to_id: Dict[str, int] = {}
        dotted_to_id: Dict[str, int] = {}
        go_dir_to_files: Dict[str, List[int]] = {}
        java_kt_by_leaf: Dict[str, List[int]] = {}
        file_meta: Dict[int, Tuple[str, str]] = {}

        for row in files_rows:
            fid = int(row["id"])
            rel = row["path"]
            lang = row["language"]
            file_meta[fid] = (rel, lang)
            path_to_id[rel] = fid
            pure = Path(rel)
            stem_path = pure.with_suffix("").as_posix()
            stem_to_id.setdefault(stem_path, fid)
            parent = pure.parent.as_posix()
            if parent == ".":
                parent = ""
            if lang == "go" and not is_test_path(rel):
                go_dir_to_files.setdefault(parent, []).append(fid)
            if lang in ("java", "kotlin"):
                java_kt_by_leaf.setdefault(pure.stem, []).append(fid)
            if pure.name in INDEX_FILE_NAMES:
                if parent:
                    stem_to_id.setdefault(parent, fid)
            dotted = stem_path.replace("/", ".")
            dotted_to_id.setdefault(dotted, fid)
            if pure.name == "__init__.py" and parent:
                dotted_to_id.setdefault(parent.replace("/", "."), fid)

        def lookup_candidate(candidate_rel: str) -> Optional[int]:
            norm = os.path.normpath(candidate_rel).replace("\\", "/")
            if norm.startswith("./"):
                norm = norm[2:]
            if norm in path_to_id:
                return path_to_id[norm]
            for js_ext, ts_exts in ESM_JS_TO_TS_EXTS.items():
                if norm.endswith(js_ext):
                    base_no_ext = norm[: -len(js_ext)]
                    for ts_ext in ts_exts:
                        if (base_no_ext + ts_ext) in path_to_id:
                            return path_to_id[base_no_ext + ts_ext]
            if norm in stem_to_id:
                return stem_to_id[norm]
            for ext in CODE_EXTENSION_CANDIDATES:
                if (norm + ext) in path_to_id:
                    return path_to_id[norm + ext]
            for idx_name in INDEX_FILE_NAMES:
                candidate_idx = f"{norm}/{idx_name}" if norm else idx_name
                if candidate_idx in path_to_id:
                    return path_to_id[candidate_idx]
            return None

        updates: List[Tuple[Optional[int], int]] = []
        import_rows = self.conn.execute(
            "SELECT id, file_id, source, imported_name, level, resolved_file_id FROM imports"
        ).fetchall()

        go_module_path = ""
        go_mod = self.repo_root / "go.mod"
        if go_mod.is_file() and not go_mod.is_symlink():
            try:
                for line in go_mod.read_text(encoding="utf-8", errors="replace").split("\n"):
                    stripped = line.strip()
                    if stripped.startswith("module "):
                        go_module_path = stripped[len("module ") :].strip().strip('"')
                        break
            except OSError:
                pass

        for row in import_rows:
            imp_id = int(row["id"])
            fid = int(row["file_id"])
            source = row["source"] or ""
            imported_name = row["imported_name"]
            level = int(row["level"])
            old_resolved = int(row["resolved_file_id"]) if row["resolved_file_id"] is not None else None
            rel, lang = file_meta[fid]
            file_dir = Path(rel).parent.as_posix()
            if file_dir == ".":
                file_dir = ""

            resolved: Optional[int] = None
            if lang == "python":
                if level > 0:
                    parts = file_dir.split("/") if file_dir else []
                    up = level - 1
                    if up > len(parts):
                        resolved = None
                    else:
                        base_parts = parts[: len(parts) - up]
                        src_parts = [p for p in source.split(".") if p]
                        base_rel = "/".join([*base_parts, *src_parts])
                        if imported_name and imported_name != "*":
                            sub_rel = f"{base_rel}/{imported_name}" if base_rel else imported_name
                            resolved = lookup_candidate(sub_rel)
                        if resolved is None and base_rel:
                            resolved = lookup_candidate(base_rel)
                else:
                    if source and imported_name and imported_name != "*":
                        sub_dotted = f"{source}.{imported_name}"
                        resolved = dotted_to_id.get(sub_dotted) or lookup_candidate(sub_dotted.replace(".", "/"))
                    if resolved is None and source:
                        resolved = dotted_to_id.get(source) or lookup_candidate(source.replace(".", "/"))
            elif lang in ("typescript", "javascript"):
                if source.startswith("."):
                    joined = f"{file_dir}/{source}" if file_dir else source
                    resolved = lookup_candidate(joined)
                else:
                    resolved = lookup_candidate(source)
            elif lang == "rust":
                cleaned = source.replace("::", "/")
                if cleaned.startswith("crate/"):
                    sub = cleaned[len("crate/") :]
                    resolved = lookup_candidate(f"src/{sub}") or lookup_candidate(sub)
                elif cleaned.startswith("self/"):
                    sub = cleaned[len("self/") :]
                    joined = f"{file_dir}/{sub}" if file_dir else sub
                    resolved = lookup_candidate(joined)
                elif cleaned.startswith("super/"):
                    parts = file_dir.split("/") if file_dir else []
                    sub = cleaned
                    too_high = False
                    while sub.startswith("super/"):
                        if not parts:
                            too_high = True
                            break
                        parts.pop()
                        sub = sub[len("super/") :]
                    if not too_high:
                        parent_dir = "/".join(parts)
                        joined = f"{parent_dir}/{sub}" if parent_dir else sub
                        resolved = lookup_candidate(joined)
            elif lang == "go":
                if go_module_path and (source == go_module_path or source.startswith(go_module_path + "/")):
                    sub_dir = source[len(go_module_path) :].lstrip("/")
                    if sub_dir in go_dir_to_files:
                        resolved = go_dir_to_files[sub_dir][0]
                elif "." not in source.split("/", 1)[0]:
                    parts = [p for p in source.split("/") if p]
                    for i in range(len(parts)):
                        suffix_dir = "/".join(parts[i:])
                        if suffix_dir in go_dir_to_files:
                            resolved = go_dir_to_files[suffix_dir][0]
                            break
                else:
                    parts = [p for p in source.split("/") if p]
                    for i in range(len(parts) - 1):
                        suffix_dir = "/".join(parts[i:])
                        if suffix_dir in go_dir_to_files:
                            resolved = go_dir_to_files[suffix_dir][0]
                            break
            elif lang in ("java", "kotlin"):
                if not source.startswith(JAVA_KT_STDLIB_PREFIXES):
                    rel_guess = source.replace(".", "/")
                    resolved = lookup_candidate(rel_guess)
                    if resolved is None:
                        leaf = source.rsplit(".", 1)[-1]
                        leaf_candidates = java_kt_by_leaf.get(leaf)
                        if leaf_candidates and len(leaf_candidates) == 1:
                            resolved = leaf_candidates[0]

            if resolved != old_resolved:
                updates.append((resolved, imp_id))

        if updates:
            self.conn.executemany("UPDATE imports SET resolved_file_id = ? WHERE id = ?", updates)

    def _resolve_edges(self) -> None:
        self.conn.execute("DELETE FROM edges WHERE is_extra_candidate = 1")

        file_paths: Dict[int, str] = {}
        file_dirs: Dict[int, str] = {}
        file_langs: Dict[int, str] = {}
        file_is_test: Dict[int, bool] = {}
        go_dir_files: Dict[str, List[int]] = {}
        for row in self.conn.execute("SELECT id, path, language FROM files"):
            fid = int(row["id"])
            rel = row["path"]
            lang = row["language"]
            file_paths[fid] = rel
            file_langs[fid] = lang
            parent = Path(rel).parent.as_posix()
            norm_dir = "" if parent == "." else parent
            file_dirs[fid] = norm_dir
            is_tst = is_test_path(rel)
            file_is_test[fid] = is_tst
            if lang == "go" and not is_tst:
                go_dir_files.setdefault(norm_dir, []).append(fid)

        sym_by_id: Dict[int, sqlite3.Row] = {}
        sym_by_file_qname: Dict[Tuple[int, str], int] = {}
        sym_by_file_name: Dict[Tuple[int, str], List[int]] = {}
        sym_by_name: Dict[str, List[int]] = {}
        sym_by_dir_name: Dict[Tuple[str, str], List[int]] = {}

        for row in self.conn.execute(
            "SELECT id, file_id, name, qualified_name, kind, parent_qualified_name, is_exported FROM symbols"
        ):
            sid = int(row["id"])
            fid = int(row["file_id"])
            sym_by_id[sid] = row
            sym_by_file_qname[(fid, row["qualified_name"])] = sid
            sym_by_file_name.setdefault((fid, row["name"]), []).append(sid)
            sym_by_name.setdefault(row["name"], []).append(sid)
            sym_by_dir_name.setdefault((file_dirs[fid], row["name"]), []).append(sid)

        file_alias_imports: Dict[int, Dict[str, Tuple[int, Optional[str]]]] = {}
        for row in self.conn.execute(
            "SELECT file_id, imported_name, alias, resolved_file_id FROM imports WHERE resolved_file_id IS NOT NULL"
        ):
            fid = int(row["file_id"])
            rfid = int(row["resolved_file_id"])
            alias = row["alias"]
            imported_name = row["imported_name"]
            if alias:
                file_alias_imports.setdefault(fid, {})[alias] = (rfid, imported_name)

        def pick_in_file(fid: int, name: str, prefer_method: bool = False) -> Optional[int]:
            candidates = sym_by_file_name.get((fid, name))
            if not candidates:
                return None
            if len(candidates) == 1:
                return candidates[0]
            scored = sorted(
                candidates,
                key=lambda s: (
                    1 if (sym_by_id[s]["kind"] == "method") == prefer_method else 0,
                    1 if sym_by_id[s]["parent_qualified_name"] is None else 0,
                ),
                reverse=True,
            )
            return scored[0]

        def pick_in_go_package(rfid: int, name: str) -> Optional[int]:
            pkg_dir = file_dirs.get(rfid, "")
            for pkg_fid in go_dir_files.get(pkg_dir, [rfid]):
                hit = pick_in_file(pkg_fid, name)
                if hit is not None:
                    return hit
            return None

        # Resolve inherits/implements first so self/this/super method lookup can walk bases
        class_bases: Dict[int, List[int]] = {}
        inherit_updates: List[Tuple[Optional[int], float, int]] = []
        inherit_edges = self.conn.execute(
            "SELECT id, file_id, source_symbol_id, target_name, receiver, target_symbol_id, confidence "
            "FROM edges WHERE kind IN ('inherits', 'implements')"
        ).fetchall()

        for edge in inherit_edges:
            eid = int(edge["id"])
            fid = int(edge["file_id"])
            src_sid = edge["source_symbol_id"]
            target_name = edge["target_name"]
            receiver = edge["receiver"]
            old_target = int(edge["target_symbol_id"]) if edge["target_symbol_id"] is not None else None
            old_conf = float(edge["confidence"])
            target_sid: Optional[int] = None
            conf = 0.0

            aliases = file_alias_imports.get(fid, {})
            if receiver and receiver in aliases:
                rfid, _ = aliases[receiver]
                target_sid = pick_in_go_package(rfid, target_name) if file_langs.get(fid) == "go" else pick_in_file(rfid, target_name)
                conf = 0.95
            elif receiver is None and target_name in aliases:
                rfid, imp_name = aliases[target_name]
                target_sid = pick_in_file(rfid, imp_name or target_name)
                conf = 0.95
            if target_sid is None:
                target_sid = pick_in_file(fid, target_name)
                conf = 0.92
            if target_sid is None:
                caller_compat = _compatible_languages(file_langs.get(fid, ""))
                repo_matches = [
                    sid
                    for sid in sym_by_name.get(target_name, [])
                    if sym_by_id[sid]["kind"] in ("class", "interface", "struct", "trait")
                    and file_langs.get(int(sym_by_id[sid]["file_id"]), "") in caller_compat
                ]
                if len(repo_matches) == 1:
                    target_sid = repo_matches[0]
                    conf = 0.80
                elif 1 < len(repo_matches) <= 3:
                    target_sid = repo_matches[0]
                    conf = 0.60

            final_conf = conf if target_sid is not None else 0.0
            if target_sid != old_target or abs(final_conf - old_conf) > 1e-9:
                inherit_updates.append((target_sid, final_conf, eid))
            if target_sid is not None and src_sid is not None:
                class_bases.setdefault(int(src_sid), []).append(target_sid)

        if inherit_updates:
            self.conn.executemany(
                "UPDATE edges SET target_symbol_id = ?, confidence = ? WHERE id = ?",
                inherit_updates,
            )

        def find_method_on_class(class_sid: int, method_name: str, include_self: bool) -> Optional[Tuple[int, float]]:
            visited: Set[int] = set()
            queue: deque[Tuple[int, int]] = deque()
            if include_self:
                queue.append((class_sid, 0))
            else:
                for base_sid in class_bases.get(class_sid, []):
                    queue.append((base_sid, 1))
            while queue:
                curr_sid, hop = queue.popleft()
                if curr_sid in visited:
                    continue
                visited.add(curr_sid)
                curr_row = sym_by_id.get(curr_sid)
                if curr_row is None:
                    continue
                candidate = sym_by_file_qname.get((int(curr_row["file_id"]), f"{curr_row['qualified_name']}.{method_name}"))
                if candidate is not None:
                    return candidate, (0.98 if hop == 0 else 0.92)
                for base_sid in class_bases.get(curr_sid, []):
                    if base_sid not in visited:
                        queue.append((base_sid, hop + 1))
            return None

        primary_updates: List[Tuple[Optional[int], float, int]] = []
        extra_inserts: List[Tuple[int, Optional[int], Optional[str], str, Optional[str], int, str, int, float]] = []

        call_edges = self.conn.execute(
            "SELECT id, file_id, source_symbol_id, source_qualified_name, target_name, receiver, "
            "target_symbol_id, confidence, kind, line "
            "FROM edges WHERE kind = 'calls'"
        ).fetchall()

        for edge in call_edges:
            eid = int(edge["id"])
            fid = int(edge["file_id"])
            src_sid = edge["source_symbol_id"]
            target_name = edge["target_name"]
            receiver = edge["receiver"]
            old_target = int(edge["target_symbol_id"]) if edge["target_symbol_id"] is not None else None
            old_conf = float(edge["confidence"])
            caller_is_test = file_is_test[fid]
            is_go_file = file_langs.get(fid) == "go"

            resolved_candidates: List[Tuple[int, float]] = []

            if receiver in ("self", "this", "cls", "super") and src_sid is not None:
                src_row = sym_by_id.get(int(src_sid))
                if src_row is not None:
                    cur_qname: Optional[str] = (
                        src_row["qualified_name"]
                        if src_row["kind"] in ("class", "struct", "interface", "trait")
                        else src_row["parent_qualified_name"]
                    )
                    class_sid: Optional[int] = None
                    visited_anc: Set[str] = set()
                    fallback_qname = cur_qname
                    while cur_qname and cur_qname not in visited_anc:
                        visited_anc.add(cur_qname)
                        cand_sid = sym_by_file_qname.get((fid, cur_qname))
                        if cand_sid is None:
                            cand_sid = pick_in_file(fid, cur_qname)
                        if cand_sid is not None and sym_by_id[cand_sid]["kind"] in ("class", "struct", "interface", "trait"):
                            class_sid = cand_sid
                            break
                        if cand_sid is not None:
                            cur_qname = sym_by_id[cand_sid]["parent_qualified_name"]
                        elif "." in cur_qname:
                            cur_qname = cur_qname.rsplit(".", 1)[0]
                        else:
                            break
                    if class_sid is not None:
                        found = find_method_on_class(
                            class_sid, target_name, include_self=(receiver != "super")
                        )
                        if found is not None:
                            resolved_candidates.append(found)
                    elif fallback_qname:
                        direct_qname = sym_by_file_qname.get((fid, f"{fallback_qname}.{target_name}"))
                        if direct_qname is not None and receiver != "super":
                            resolved_candidates.append((direct_qname, 0.96))

            if not resolved_candidates and receiver != "<expr>":
                aliases = file_alias_imports.get(fid, {})
                if receiver:
                    top_recv = receiver.split(".", 1)[0]
                    if receiver in aliases:
                        rfid, imp_name = aliases[receiver]
                        if is_go_file:
                            hit = pick_in_go_package(rfid, target_name)
                            if hit is not None:
                                resolved_candidates.append((hit, 0.95))
                        else:
                            if imp_name and imp_name != "default":
                                hit = sym_by_file_qname.get((rfid, f"{imp_name}.{target_name}"))
                                if hit is not None:
                                    resolved_candidates.append((hit, 0.93))
                            if not resolved_candidates:
                                hit = pick_in_file(rfid, target_name)
                                if hit is not None:
                                    resolved_candidates.append((hit, 0.95))
                    elif top_recv in aliases:
                        rfid, _ = aliases[top_recv]
                        hit = pick_in_go_package(rfid, target_name) if is_go_file else pick_in_file(rfid, target_name)
                        if hit is not None:
                            resolved_candidates.append((hit, 0.85))
                elif target_name in aliases:
                    rfid, imp_name = aliases[target_name]
                    lookup_name = target_name if (not imp_name or imp_name == "default") else imp_name
                    hit = pick_in_file(rfid, lookup_name)
                    if hit is not None:
                        resolved_candidates.append((hit, 0.95))

            skip_heuristic = receiver == "<expr>"
            if not resolved_candidates and not skip_heuristic:
                top_recv = receiver.split(".", 1)[0] if receiver else None
                if top_recv in BUILTIN_RECEIVERS or target_name in BUILTIN_CALLEES:
                    skip_heuristic = True

            if not resolved_candidates and not skip_heuristic:
                if receiver:
                    direct_class_method = sym_by_file_qname.get((fid, f"{receiver}.{target_name}"))
                    if direct_class_method is not None:
                        resolved_candidates.append((direct_class_method, 0.90))
                else:
                    same_file_hit = pick_in_file(fid, target_name, prefer_method=False)
                    if same_file_hit is not None:
                        resolved_candidates.append((same_file_hit, 0.90))

            if not resolved_candidates and not skip_heuristic:
                caller_compat = _compatible_languages(file_langs.get(fid, ""))
                dir_hits = [
                    s
                    for s in sym_by_dir_name.get((file_dirs[fid], target_name), [])
                    if file_langs.get(int(sym_by_id[s]["file_id"]), "") in caller_compat
                ]
                if dir_hits:
                    if receiver:
                        method_hits = [s for s in dir_hits if sym_by_id[s]["kind"] == "method"]
                        if method_hits:
                            dir_hits = method_hits
                    else:
                        non_method_hits = [s for s in dir_hits if sym_by_id[s]["kind"] != "method"]
                        if non_method_hits:
                            dir_hits = non_method_hits
                    if len(dir_hits) == 1:
                        resolved_candidates.append((dir_hits[0], 0.78))
                    elif len(dir_hits) <= 5:
                        ranked = _rank_candidates(dir_hits, sym_by_id, file_is_test, caller_is_test, bool(receiver))
                        resolved_candidates.extend((sid, 0.62) for sid in ranked[:3])

            if not resolved_candidates and not skip_heuristic:
                caller_compat = _compatible_languages(file_langs.get(fid, ""))
                repo_hits = [
                    s
                    for s in sym_by_name.get(target_name, [])
                    if file_langs.get(int(sym_by_id[s]["file_id"]), "") in caller_compat
                ]
                if repo_hits:
                    if receiver:
                        method_hits = [s for s in repo_hits if sym_by_id[s]["kind"] == "method"]
                        if method_hits:
                            repo_hits = method_hits
                    else:
                        non_method_hits = [s for s in repo_hits if sym_by_id[s]["kind"] != "method"]
                        if non_method_hits:
                            repo_hits = non_method_hits
                    if len(repo_hits) == 1:
                        conf = 0.82 if receiver is None else 0.75
                        resolved_candidates.append((repo_hits[0], conf))
                    elif len(repo_hits) <= 5:
                        ranked = _rank_candidates(repo_hits, sym_by_id, file_is_test, caller_is_test, bool(receiver))
                        resolved_candidates.extend((sid, 0.55) for sid in ranked[:3])

            if resolved_candidates:
                first_sid, first_conf = resolved_candidates[0]
                if first_sid != old_target or abs(first_conf - old_conf) > 1e-9:
                    primary_updates.append((first_sid, first_conf, eid))
                for extra_sid, extra_conf in resolved_candidates[1:]:
                    extra_inserts.append(
                        (
                            fid,
                            src_sid,
                            edge["source_qualified_name"],
                            target_name,
                            receiver,
                            extra_sid,
                            edge["kind"],
                            int(edge["line"]),
                            extra_conf,
                        )
                    )
            elif old_target is not None or old_conf != 0.0:
                primary_updates.append((None, 0.0, eid))

        if primary_updates:
            self.conn.executemany(
                "UPDATE edges SET target_symbol_id = ?, confidence = ? WHERE id = ?",
                primary_updates,
            )
        if extra_inserts:
            self.conn.executemany(
                """
                INSERT INTO edges (
                    file_id, source_symbol_id, source_qualified_name, target_name,
                    receiver, target_symbol_id, kind, line, confidence, is_extra_candidate
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                extra_inserts,
            )


def _rank_candidates(
    candidate_ids: Sequence[int],
    sym_by_id: Dict[int, sqlite3.Row],
    file_is_test: Dict[int, bool],
    caller_is_test: bool,
    has_receiver: bool,
) -> List[int]:
    return sorted(
        candidate_ids,
        key=lambda sid: (
            1 if (sym_by_id[sid]["kind"] == "method") == has_receiver else 0,
            1 if sym_by_id[sid]["is_exported"] else 0,
            1 if (not caller_is_test and not file_is_test[int(sym_by_id[sid]["file_id"])]) else 0,
        ),
        reverse=True,
    )


def gc_caches(
    max_age_days: int = 30,
    dry_run: bool = False,
    cache_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    target_dir = _validate_cache_dir(cache_dir) if cache_dir is not None else get_cache_dir()
    now = time.time()
    max_age_seconds = max(0, max_age_days) * 86400
    checked = 0
    removed: List[Dict[str, Any]] = []
    kept = 0
    freed_bytes = 0

    if not target_dir.is_dir():
        return {
            "cache_dir": str(target_dir),
            "checked": 0,
            "removed": [],
            "kept": 0,
            "freed_bytes": 0,
            "dry_run": dry_run,
        }

    for db_file in sorted(target_dir.glob("*.db")):
        if os.path.islink(db_file):
            kept += 1
            continue
        checked += 1
        reason: Optional[str] = None
        repo_root_str: Optional[str] = None

        wal_file = db_file.with_name(db_file.name + "-wal")
        shm_file = db_file.with_name(db_file.name + "-shm")
        journal_file = db_file.with_name(db_file.name + "-journal")
        try:
            latest_ts = db_file.stat().st_mtime
        except OSError:
            kept += 1
            continue
        for side in (wal_file, journal_file):
            if side.exists():
                try:
                    latest_ts = max(latest_ts, side.stat().st_mtime)
                except OSError:
                    pass

        conn: Optional[sqlite3.Connection] = None
        skip_entry = False
        try:
            ro_uri = f"{db_file.absolute().as_uri()}?mode=ro"
            if not wal_file.exists() and not shm_file.exists():
                ro_uri += "&immutable=1"
            conn = sqlite3.connect(ro_uri, uri=True, timeout=0.2)
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "meta" not in tables:
                is_fresh = (now - latest_ts) < FRESH_DB_GRACE_SECONDS
                has_other_tables = bool(tables)
                looks_like_codemap = bool(CODEMAP_DB_NAME_RE.match(db_file.name))
                if is_fresh or has_other_tables or not looks_like_codemap:
                    skip_entry = True
                else:
                    reason = "corrupt_db"
            else:
                rows = conn.execute(
                    "SELECT key, value FROM meta WHERE key IN ('repo_root', 'last_sync_ts')"
                ).fetchall()
                meta_map = {str(k): str(v) for k, v in rows}
                repo_root_str = meta_map.get("repo_root")
                if "last_sync_ts" in meta_map:
                    try:
                        latest_ts = max(latest_ts, float(meta_map["last_sync_ts"]))
                    except ValueError:
                        pass
        except sqlite3.OperationalError as err:
            if _is_lock_error(err) or _is_readonly_error(err):
                skip_entry = True
            else:
                reason = "corrupt_db"
        except sqlite3.Error:
            if CODEMAP_DB_NAME_RE.match(db_file.name) and (now - latest_ts) >= FRESH_DB_GRACE_SECONDS:
                reason = "corrupt_db"
            else:
                skip_entry = True
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        if skip_entry:
            kept += 1
            continue

        age_seconds = now - latest_ts
        if reason is None:
            if repo_root_str and not Path(repo_root_str).exists():
                reason = "missing_repo"
            elif age_seconds > max_age_seconds:
                reason = f"older_than_{max_age_days}d"

        if reason is None:
            kept += 1
            continue

        sidecars = [db_file, wal_file, shm_file, journal_file]
        if dry_run:
            with _db_file_lock(db_file, exclusive=True, blocking=False) as got_lock:
                if not got_lock:
                    kept += 1
                    continue
            entry_bytes = 0
            for path in sidecars:
                if path.exists():
                    try:
                        entry_bytes += path.stat().st_size
                    except OSError:
                        pass
            freed_bytes += entry_bytes
            removed.append(
                {
                    "db": str(db_file),
                    "repo_root": repo_root_str,
                    "reason": reason,
                    "bytes": entry_bytes,
                }
            )
            continue

        if reason in ("missing_repo", f"older_than_{max_age_days}d"):
            probe_conn: Optional[sqlite3.Connection] = None
            probe_skip = False
            try:
                probe_conn = sqlite3.connect(str(db_file), timeout=0.2, isolation_level=None)
                probe_conn.execute("BEGIN IMMEDIATE")
                probe_conn.execute("ROLLBACK")
            except sqlite3.OperationalError as err:
                if _is_lock_error(err) or _is_readonly_error(err):
                    probe_skip = True
                else:
                    reason = "corrupt_db"
            except sqlite3.Error:
                probe_skip = True
            finally:
                if probe_conn is not None:
                    try:
                        if probe_conn.in_transaction:
                            probe_conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    try:
                        probe_conn.close()
                    except sqlite3.Error:
                        pass
            if probe_skip:
                kept += 1
                continue

        with _db_file_lock(db_file, exclusive=True, blocking=False) as got_lock:
            if not got_lock:
                kept += 1
                continue
            entry_bytes = 0
            main_deleted = False
            db_size = 0
            try:
                db_size = db_file.stat().st_size
            except OSError:
                pass
            try:
                db_file.unlink()
                main_deleted = True
                entry_bytes += db_size
            except OSError:
                pass
            if not main_deleted:
                kept += 1
                continue
            for path in (wal_file, shm_file, journal_file):
                if path.exists():
                    sz = 0
                    try:
                        sz = path.stat().st_size
                    except OSError:
                        pass
                    try:
                        path.unlink()
                        entry_bytes += sz
                    except OSError:
                        pass
            freed_bytes += entry_bytes
            removed.append(
                {
                    "db": str(db_file),
                    "repo_root": repo_root_str,
                    "reason": reason,
                    "bytes": entry_bytes,
                }
            )

    if not dry_run:
        for lock_file in sorted(target_dir.glob("*.db.lock")):
            if os.path.islink(lock_file):
                continue
            corresponding_db = lock_file.with_name(lock_file.name[: -len(".lock")])
            if os.path.lexists(corresponding_db):
                continue
            with _db_file_lock(corresponding_db, exclusive=True, blocking=False) as got_lock:
                if not got_lock:
                    continue
                if not os.path.lexists(corresponding_db):
                    try:
                        lock_file.unlink()
                    except OSError:
                        pass

    return {
        "cache_dir": str(target_dir),
        "checked": checked,
        "removed": removed,
        "kept": kept,
        "freed_bytes": freed_bytes,
        "dry_run": dry_run,
    }
