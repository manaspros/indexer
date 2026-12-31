"""Settings in one TOML file, and secrets kept apart from it."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, field, fields
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from .models import AdminRules
from .passages import LONG_PASSAGES, SHORT_PASSAGE_CHARS

SOURCES = ("github", "linear", "slack")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
# Accounts that mean "other people on this machine" in a Windows permission string:
# Everyone, Users, Authenticated Users, Interactive, Guests, Domain Users, Anonymous.
_SHARED_ACCOUNTS = {"WD", "BU", "AU", "IU", "BG", "DU", "AN", "S-1-1-0"}
# System, Administrators, the owner and creator.
_TRUSTED_ACCOUNTS = {"SY", "BA", "OW", "CO"}


class ConfigError(Exception):
    """A setup problem the operator can fix. The message never contains a secret."""


class Secret:
    """A credential that does not show up in logs, tracebacks or printed objects."""

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"


def default_home() -> Path:
    return Path(os.environ.get("INDEXER_HOME") or Path.home() / ".indexer")


@dataclass
class Config:
    home: Path
    server_id: str
    host: str = "127.0.0.1"
    port: int = 8765
    public_url: str = ""                        # required when host is not this machine
    extra_tools: bool = False                   # get_entity and get_history
    web_enabled: bool = False
    web_allow_personal_key: bool = False
    web_send_company_text: bool = False
    web_llm_provider: str = ""
    web_llm_base_url: str = ""
    web_llm_key_env: str = "INDEXER_LLM_API_KEY"
    web_llm_model: str = ""
    web_token_sign_in: bool = True              # sign in to the browser page by pasting an agent token
    web_oidc_issuer: str = ""                   # company sign-in: on when these three are set
    web_oidc_client_id: str = ""
    web_oidc_secret_env: str = ""               # the environment variable holding the client secret
    web_oidc_domains: frozenset[str] = frozenset()  # email domains that may sign in; empty means any
    web_oidc_private: bool = False              # let signed-in people search their private containers
    calls_per_minute: int = 120                 # per agent
    content_minutes: int = 5
    access_minutes: int = 15
    max_age_restricted_minutes: int = 60        # the published staleness limits
    max_age_members_minutes: int = 1440
    excluded_sources: frozenset[str] = frozenset()
    excluded_containers: frozenset[str] = frozenset()
    semantic_search: bool = False               # needs the local-models extra
    rerank: bool = False                        # needs that extra and `indexer download-reranker`
    rerank_depth: int = 30                      # chunks put in a better order for each search
    long_passages: int = LONG_PASSAGES                  # search results shown at full length, from the top
    short_passage_chars: int = SHORT_PASSAGE_CHARS      # length of the others
    github_include: frozenset[str] = frozenset()    # owners or owner/repo; empty means all the token sees
    github_api: str = "https://api.github.com"
    slack_direct_messages: bool = False
    audit_log: bool = True                      # who searched and read what, see audit.py
    audit_days: int = 90                        # records older than this are deleted
    audit_queries: bool = True                  # false leaves out the text of queries and questions
    sources: dict[str, bool] = field(default_factory=dict)

    @property
    def path(self) -> Path:
        return self.home / "config.toml"

    @property
    def db_path(self) -> Path:
        return self.home / "index.db"

    @property
    def reranker_folder(self) -> Path:
        return self.home / "models" / "ettin"

    @property
    def admin_rules(self) -> AdminRules:
        return AdminRules(self.excluded_sources, self.excluded_containers)

    @property
    def max_age_restricted(self) -> timedelta:
        return timedelta(minutes=self.max_age_restricted_minutes)

    @property
    def max_age_members(self) -> timedelta:
        return timedelta(minutes=self.max_age_members_minutes)

    def enabled_sources(self) -> list[str]:
        return [name for name in SOURCES if self.sources.get(name)]

    @classmethod
    def create(cls, home: Path) -> Config:
        """Load the settings in `home`, or write new ones."""
        home.mkdir(parents=True, exist_ok=True)
        # The index holds everything every person can read, so the whole folder is private.
        restrict(home)
        if readable_by_others(home):    # Windows keeps rights given to others by name
            raise ConfigError(f"{home} can be opened by other users of this machine, and the index would "
                              "be too. Remove their access, or choose a new folder with --home.")
        if (home / "config.toml").exists():
            return cls.load(home)
        config = cls(home, server_id=secrets.token_hex(16))
        config.save()
        return config

    @classmethod
    def load(cls, home: Path) -> Config:
        path = home / "config.toml"
        try:
            data = tomllib.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"No settings in {home}. Run `indexer init` first.") from None
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise ConfigError(f"{path} is not valid TOML: {error}") from None
        known = {f.name: f for f in fields(cls) if f.name != "home"}
        if unknown := sorted(set(data) - set(known)):
            raise ConfigError(f"{path} has unknown settings: {', '.join(unknown)}")
        if not isinstance(data.get("server_id"), str) or not data["server_id"]:
            raise ConfigError(f"{path} has no server_id")
        defaults = cls(home, server_id="-")
        for name, value in data.items():
            data[name] = _checked(name, value, getattr(defaults, name))
        config = cls(home, **data)
        config._validate()
        return config

    def _validate(self) -> None:
        for name in ("port", "calls_per_minute", "content_minutes", "access_minutes",
                     "max_age_restricted_minutes", "max_age_members_minutes", "rerank_depth",
                     "audit_days"):
            if getattr(self, name) < 1:
                raise ConfigError(f"{name} must be at least 1")
        if self.long_passages < 0:
            raise ConfigError("long_passages must not be negative")
        if self.short_passage_chars < 100:
            raise ConfigError("short_passage_chars must be at least 100")
        # Two missed runs must fit inside the limit, or one slow sync would hide everything.
        if self.access_minutes * 2 > min(self.max_age_restricted_minutes, self.max_age_members_minutes):
            raise ConfigError("access_minutes must be at most half of the max_age limits")
        if unknown := sorted(self.excluded_sources - set(SOURCES)):
            raise ConfigError(f"excluded_sources has unknown names: {', '.join(unknown)}")
        for container in sorted(self.excluded_containers):
            # A mistyped exclusion would silently exclude nothing.
            if container.partition(":")[0] not in SOURCES or container.count(":") < 2:
                raise ConfigError(f"excluded_containers: {container} is not a full id. "
                                  "See `indexer containers`.")
        if self.public_url and not re.fullmatch(r"https?://[^/\s]+", self.public_url):
            raise ConfigError("public_url must look like https://context.example.com, with no path")
        if self.web_llm_provider not in ("", "anthropic", "openai-compatible"):
            raise ConfigError("web_llm_provider must be anthropic or openai-compatible")
        if self.web_llm_provider and not self.web_llm_base_url:
            raise ConfigError("web_llm_base_url is required when Ask is enabled")
        if self.web_llm_provider and not self.web_llm_model:
            raise ConfigError("web_llm_model is required when Ask is enabled")
        if self.web_llm_base_url and urlsplit(self.web_llm_base_url).scheme not in ("http", "https"):
            raise ConfigError("web_llm_base_url must use http or https")
        if self.web_llm_base_url:
            provider_url = urlsplit(self.web_llm_base_url)
            hostname = provider_url.hostname or ""
            loopback = hostname.lower() == "localhost"
            try:
                loopback = loopback or ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                pass
            if provider_url.scheme == "http" and not loopback:
                raise ConfigError("web_llm_base_url must use https except for a loopback host")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.web_llm_key_env):
            raise ConfigError("web_llm_key_env must be an environment variable name")
        self._validate_sign_in()
        api = urlsplit(self.github_api)
        if api.scheme != "https" and api.hostname not in LOOPBACK:
            raise ConfigError("github_api must start with https://, because the token is sent to it")
        if unknown := sorted(set(self.sources) - set(SOURCES)):
            raise ConfigError(f"Unknown sources: {', '.join(unknown)}")

    def _validate_sign_in(self) -> None:
        given = [self.web_oidc_issuer, self.web_oidc_client_id, self.web_oidc_secret_env]
        if not any(given):
            if not self.web_token_sign_in:
                raise ConfigError("web_token_sign_in = false needs company sign-in, or nobody can sign in")
            return
        if not all(given):
            raise ConfigError("Company sign-in needs web_oidc_issuer, web_oidc_client_id and "
                              "web_oidc_secret_env together")
        issuer = self.web_oidc_issuer
        if not safe_web_address(issuer) or "?" in issuer:
            raise ConfigError("web_oidc_issuer must be an https address with no query")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.web_oidc_secret_env):
            raise ConfigError("web_oidc_secret_env must be an environment variable name, not the secret")
        for domain in sorted(self.web_oidc_domains):
            if not re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", domain):
                raise ConfigError(f"web_oidc_domains: {domain} is not a domain such as example.com")
        if urlsplit(issuer).hostname == "accounts.google.com" and not self.web_oidc_domains:
            raise ConfigError("With Google, set web_oidc_domains to your Workspace domains: "
                              "otherwise any Google account could try to sign in")

    def save(self) -> None:
        self._validate()
        lines, tables = [], []
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name == "home":
                continue
            if isinstance(value, dict):
                tables += ["", f"[{f.name}]", *(f"{key} = {_toml(v)}" for key, v in value.items())]
            else:
                lines.append(f"{f.name} = {_toml(value)}")
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text("\n".join([*lines, *tables, ""]), "utf-8")
        temporary.replace(self.path)

    # Secrets

    @staticmethod
    def secret_variable(name: str) -> str:
        return f"INDEXER_{name.upper()}_TOKEN"

    def secret_path(self, name: str) -> Path:
        return self.home / "secrets" / name

    def secret(self, name: str) -> Secret | None:
        if value := os.environ.get(self.secret_variable(name), "").strip():
            return Secret(value)
        path = self.secret_path(name)
        if not path.exists():
            return None
        if readable_by_others(path):
            raise ConfigError(f"{path} can be read by other users of this machine. "
                              f"Run `indexer connect {name}` again to rewrite it.")
        value = path.read_text("utf-8").strip()
        return Secret(value) if value else None

    def save_secret(self, name: str, value: str) -> None:
        path = self.secret_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        restrict(path.parent)
        path.unlink(missing_ok=True)
        # Permissions are set while the file is still empty.
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        restrict(path)
        path.write_text(value, "utf-8")


def safe_web_address(url: str) -> bool:
    """https, or plain http to this machine only. No user name, password or fragment."""
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return False
    plain = parts.scheme == "http" and parts.hostname in LOOPBACK
    return ((parts.scheme == "https" or plain) and bool(parts.hostname) and "@" not in parts.netloc
            and "#" not in url and url.isascii() and url.isprintable() and " " not in url)


def _checked(name: str, value: object, default: object) -> object:
    if isinstance(default, frozenset):
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            return frozenset(value)
        raise ConfigError(f"{name} must be a list of strings")
    if isinstance(default, dict):
        if isinstance(value, dict) and all(isinstance(v, bool) for v in value.values()):
            return value
        raise ConfigError(f"{name} must be a table of true or false values")
    if type(value) is not type(default):
        raise ConfigError(f"{name} must be a {type(default).__name__}")
    return value


def _toml(value: object) -> str:
    # JSON strings, numbers, booleans and flat lists are also valid TOML.
    return json.dumps(sorted(value) if isinstance(value, frozenset) else value)


def restrict(path: Path) -> None:
    """Leave access to the current user only."""
    if os.name != "nt":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    rights = "(OI)(CI)F" if path.is_dir() else "F"
    user = f"{os.environ.get('USERDOMAIN', '.')}\\{os.environ.get('USERNAME', '')}"
    done = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:{rights}"],
                          capture_output=True)
    if done.returncode != 0:
        raise ConfigError(f"Could not restrict access to {path}")


def readable_by_others(path: Path) -> bool:
    if os.name != "nt":
        return bool(path.stat().st_mode & 0o077)
    with tempfile.TemporaryDirectory() as folder:
        saved = Path(folder) / "acl"
        done = subprocess.run(["icacls", str(path), "/save", str(saved)], capture_output=True)
        if done.returncode != 0:
            return True
        return sddl_is_loose(saved.read_text("utf-16-le").partition("\n")[2].strip())


def sddl_is_loose(sddl: str) -> bool:
    """Whether a Windows permission string lets anyone in besides one account, the system and administrators.
    Unknown forms count as loose."""
    entries = re.findall(r"\(([^)]*)\)", sddl)
    if not entries:
        return True
    allowed = [entry.split(";") for entry in entries if entry.startswith("A;")]
    if any(len(parts) < 6 for parts in allowed):
        return True
    accounts = {parts[5] for parts in allowed} - _TRUSTED_ACCOUNTS
    return len(accounts) > 1 or bool(accounts & _SHARED_ACCOUNTS)
