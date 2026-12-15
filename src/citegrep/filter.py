"""Pre-index filtering: decide which files may enter the index.

Everything here is pure and deterministic. The indexer calls
:meth:`FileFilter.check_path` before reading a file (name, type and size
rules) and :meth:`FileFilter.check_content` after reading it (empty, binary
and secret rules). Rejections are tallied in :class:`FilterStats` so build
summaries can report exactly why files were left out.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import asdict, dataclass, field

DEFAULT_MAX_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB: never read anything larger
DEFAULT_FTS_MAX_BYTES = 1024 * 1024  # 1 MiB: never put anything larger in FTS
BINARY_SNIFF_BYTES = 8192

# Directory names whose contents are treated as secrets (pruned during
# indexing and denied by span retrieval).
SECRET_DIRS = frozenset(
    {
        "secrets",
        # Home Assistant's internal state: auth refresh tokens and integration
        # credentials (core.config_entries) live here in plain JSON.
        ".storage",
    }
)

# Directory names that are pruned wholesale (never descended into).
DENY_DIRS = SECRET_DIRS | frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "dist",
        "build",
        "target",
        ".venv",
        "venv",
        "__pycache__",
        ".direnv",
        ".terraform",
        ".next",
        ".nuxt",
        "coverage",
        "vendor",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)

# Exact basenames that are always denied (private SSH keys and friends).
DENY_BASENAMES = frozenset(
    {
        "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".netrc", ".pgpass", ".htpasswd",
        # Home Assistant (and ESPHome) keep passwords and API keys here as
        # plain `name: value` lines that no content pattern can recognize.
        "secrets.yaml", "secrets.yml",
    }
)

# Lower-cased fnmatch patterns applied to the basename.
DENY_NAME_PATTERNS = (
    # dotenv files: .env, .env.local, .envrc, prod.env
    ".env*",
    "*.env",
    # key material and keystores
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.p8",
    "*.ppk",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    # databases
    "*.sqlite",
    "*.sqlite3",
    "*.sqlite-*",
    "*.sqlite3-*",
    "*.db",
    "*.db-*",
    "*.mdb",
    # archives and packages
    "*.zip",
    "*.tar",
    "*.gz",
    "*.tgz",
    "*.bz2",
    "*.xz",
    "*.zst",
    "*.7z",
    "*.rar",
    "*.jar",
    "*.war",
    "*.whl",
    "*.egg",
    "*.deb",
    "*.rpm",
    "*.apk",
    "*.dmg",
    "*.iso",
    # media and fonts
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.bmp",
    "*.ico",
    "*.webp",
    "*.tif",
    "*.tiff",
    "*.psd",
    "*.mp3",
    "*.mp4",
    "*.m4a",
    "*.mov",
    "*.avi",
    "*.mkv",
    "*.webm",
    "*.wav",
    "*.flac",
    "*.ogg",
    "*.pdf",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.otf",
    "*.ttc",
    "*.eot",
    # compiled binaries and bytecode
    "*.exe",
    "*.dll",
    "*.so",
    "*.dylib",
    "*.o",
    "*.a",
    "*.lib",
    "*.obj",
    "*.class",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.wasm",
    "*.bin",
)

# Content sniffing. These are Python regular expressions, so ``\s`` is a real
# whitespace class. (In POSIX ERE, ``[^:/\s]`` means "not colon, slash,
# backslash or the letter s", which let ``postgres://postgres:secret@host``
# slip through because the user name contains an ``s``.)
#
# ``url_credentials`` only fires for database and message-broker DSN schemes.
# ``user:password@host`` in an ``http(s)://`` URL is almost always an example
# in docs, tests or URL-handling code (httpx's ``_urls.py`` is one), and
# flagging it dropped whole source files. Real API credentials are still
# caught by the dedicated token/key patterns below, and any match still drops
# the whole file (fail closed).
DSN_SCHEMES = (
    "postgres",
    "postgresql",
    "mysql",
    "redis",
    "rediss",
    "mongodb",
    "mssql",
    "amqp",
    "amqps",
)
SECRET_PATTERNS = (
    (
        "url_credentials",
        re.compile(
            r"(?<![a-z0-9+.\-])(?:%s)(?:\+[a-z0-9]+)?://[^\s:/@'\"<>]*:[^\s/@'\"<>]+@[^\s/@'\"<>]+"
            % "|".join(DSN_SCHEMES),
            re.IGNORECASE,
        ),
    ),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
    ("slack_token", re.compile(r"\bxox[abceoprs]-[A-Za-z0-9\-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_\-]{19,}")),
    ("stripe_live_key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{16,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    # PEM ("BEGIN RSA PRIVATE KEY") and OpenPGP armor ("BEGIN PGP PRIVATE KEY BLOCK").
    ("private_key_block", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
)


# Paths decoded with errors="surrogateescape" carry undecodable bytes as
# lone surrogates.
_SURROGATE = re.compile("[\udc80-\udcff]")


@dataclass
class FilterStats:
    """Why files were or were not indexed. All counters are file counts,
    except ``filtered_dir`` which counts pruned directories."""

    files_seen: int = 0
    files_indexed: int = 0
    filtered_dir: int = 0
    filtered_symlink: int = 0
    filtered_name: int = 0
    filtered_size: int = 0
    filtered_empty: int = 0
    filtered_binary: int = 0
    filtered_secret: int = 0
    filtered_special: int = 0
    # Files whose path is not valid UTF-8 (a raw byte name on Linux). Such a
    # path cannot be stored as SQLite text or returned as JSON.
    filtered_encoding: int = 0
    # Relative paths of files dropped by the secret rules. Only the path is
    # kept, never the matched text.
    filtered_secret_files: list[str] = field(default_factory=list)

    def add(self, other: "FilterStats", prefix: str = "") -> None:
        """Add ``other``'s counters to this one. ``prefix`` is prepended to
        ``other``'s secret file paths (used for multi-repo totals)."""
        for key, value in asdict(other).items():
            if key == "filtered_secret_files":
                self.filtered_secret_files.extend(prefix + p for p in value)
            else:
                setattr(self, key, getattr(self, key) + value)

    def as_dict(self) -> dict:
        out = asdict(self)
        out["filtered_secret_files"] = sorted(set(self.filtered_secret_files))
        return out


def is_denied_dir(name: str) -> bool:
    return name in DENY_DIRS


def is_denied_name(basename: str) -> bool:
    lower = basename.lower()
    if lower in DENY_BASENAMES:
        return True
    return any(fnmatch.fnmatchcase(lower, pattern) for pattern in DENY_NAME_PATTERNS)


def is_binary(data: bytes) -> bool:
    """A file is binary when its first 8 KiB contain a NUL byte."""
    return b"\x00" in data[:BINARY_SNIFF_BYTES]


def find_secret(text: str) -> str | None:
    """Return the name of the first secret pattern found in ``text``."""
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            return name
    return None


def decode_text(data: bytes) -> str:
    """Decode file bytes for indexing as UTF-8, keeping every character the
    file has (a byte-order mark, carriage returns), so a line of the text is
    exactly the line Git shows. Only bytes that are not valid UTF-8, and stray
    NULs past the sniff window, become U+FFFD; search marks snippets that
    contain it as ``lossy``."""
    return data.decode("utf-8", errors="replace").replace("\x00", "\ufffd")


class FileFilter:
    """Applies the pre-index rules and records the outcome in ``stats``."""

    def __init__(
        self,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        fts_max_bytes: int = DEFAULT_FTS_MAX_BYTES,
        stats: FilterStats | None = None,
    ) -> None:
        if max_file_bytes < 1 or fts_max_bytes < 1:
            raise ValueError("size limits must be positive")
        self.max_file_bytes = max_file_bytes
        self.fts_max_bytes = fts_max_bytes
        self.stats = stats if stats is not None else FilterStats()

    @property
    def size_limit(self) -> int:
        """Files larger than either limit are skipped."""
        return min(self.max_file_bytes, self.fts_max_bytes)

    def prune_dir(self, relpath: str, is_symlink: bool) -> bool:
        """True when the directory must not be descended into."""
        name = relpath.rstrip("/").rsplit("/", 1)[-1]
        if is_symlink:
            self.stats.filtered_symlink += 1
            return True
        if is_denied_dir(name):
            self.stats.filtered_dir += 1
            return True
        return False

    def check_path(
        self,
        relpath: str,
        size: int,
        is_symlink: bool = False,
        is_regular: bool = True,
    ) -> str | None:
        """Rules that need no file content. Returns a rejection reason or
        ``None`` when the file should be read."""
        self.stats.files_seen += 1
        if is_symlink:
            self.stats.filtered_symlink += 1
            return "symlink"
        if not is_regular:
            self.stats.filtered_special += 1
            return "special"
        parts = relpath.split("/")
        if any(is_denied_dir(part) for part in parts[:-1]):
            self.stats.filtered_dir += 1
            return "denied_dir"
        if is_denied_name(parts[-1]):
            self.stats.filtered_name += 1
            return "denied_name"
        if _SURROGATE.search(relpath):
            self.stats.filtered_encoding += 1
            return "encoding"
        if size > self.size_limit:
            self.stats.filtered_size += 1
            return "size"
        if size == 0:
            self.stats.filtered_empty += 1
            return "empty"
        return None

    def check_content(self, data: bytes, relpath: str | None = None) -> tuple[str | None, str]:
        """Rules that need the bytes. Returns ``(reason, text)``; ``reason``
        is ``None`` when the file may be indexed. ``relpath``, when given, is
        recorded in ``stats.filtered_secret_files`` if the file is dropped
        for containing a secret."""
        if not data.strip():
            self.stats.filtered_empty += 1
            return "empty", ""
        if len(data) > self.size_limit:
            self.stats.filtered_size += 1
            return "size", ""
        if is_binary(data):
            self.stats.filtered_binary += 1
            return "binary", ""
        text = decode_text(data)
        if find_secret(text) is not None:
            self.stats.filtered_secret += 1
            if relpath is not None:
                self.stats.filtered_secret_files.append(relpath)
            return "secret", ""
        self.stats.files_indexed += 1
        return None, text
