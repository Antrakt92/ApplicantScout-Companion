"""Configuration loading and persistence for the companion."""

from __future__ import annotations

import os
import sys
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path

from dotenv.parser import Binding, parse_stream

from .atomic_io import (
    apply_private_directory_mode,
    apply_private_file_mode,
    atomic_write_text,
)
from .constants import REGION_ID_TO_WCL
from .metric_preferences import DEFAULT_METRIC_PREFERENCES, MetricPreferences
from .screenshots_path_probe import (
    WOW_CLIENT_ROOT_NAMES,
    _looks_like_wow_client_root,
    screenshots_path_health_warning,
)


MAX_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
CONFIG_ENV_FILENAME = "config.env"
CONFIG_SCHEMA_VERSION = 1
CONFIG_SCHEMA_KEY = "APSCOUT_CONFIG_SCHEMA"
VALID_WCL_REGIONS = frozenset(REGION_ID_TO_WCL.values())
_BOOL_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_BOOL_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})
_BOOL_TOKEN_HELP = "1, 0, true, false, yes, no, on, off"
CONFIG_WRITE_LOCK = threading.RLock()
_CONFIG_WRITE_GENERATION = 0


def config_write_generation() -> int:
    """Observe completed writes without doing disk work on the GUI thread."""
    return _CONFIG_WRITE_GENERATION


def _record_config_write() -> None:
    """Advance ownership after a write; caller holds CONFIG_WRITE_LOCK."""
    global _CONFIG_WRITE_GENERATION
    _CONFIG_WRITE_GENERATION += 1


def saved_config_source(config_path: Path | None = None) -> Path | None:
    target = config_path or user_config_path()
    return target if target.is_file() else _legacy_env_path()


@dataclass
class Config:
    wcl_client_id: str
    wcl_client_secret: str
    chatlog_path: Path
    region: str
    cache_dir: Path
    config_dir: Path
    # Optional override for Screenshots/ folder used by screenshot-transport.
    # If None, resolve_screenshots_path() derives from the legacy chatlog_path.
    # Override via APSCOUT_SCREENSHOTS_PATH env.
    screenshots_path: Path | None = None
    # Optional CharacterCache TTL override. None keeps the cache default.
    cache_ttl_seconds: int | None = None
    config_path: Path | None = None
    log_dir: Path | None = None
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES
    sync_with_wow: bool = True
    draft_wcl_client_id: str = ""
    draft_wcl_client_secret: str = ""
    # Explicit empty Screenshots choice: the user cleared the field on purpose.
    # screenshots_path stays None (same validation as unset), but reload shows
    # an empty field instead of re-deriving the default path.
    screenshots_path_explicit_empty: bool = False
    # Initial load ownership for asynchronous startup repair; never persisted.
    config_source_path: Path | None = field(default=None, repr=False, compare=False)
    config_generation: int | None = field(default=None, repr=False, compare=False)


class ConfigError(RuntimeError):
    """Actionable configuration/setup error shown before app startup."""


COMMON_WOW_RETAIL_ROOTS = (
    Path(r"C:\Games\World of Warcraft\_retail_"),
    Path(r"C:\Program Files (x86)\World of Warcraft\_retail_"),
    Path.home() / "World of Warcraft" / "_retail_",
)


def _screenshots_setup_message(details: str) -> str:
    return (
        f"{details}. Set APSCOUT_SCREENSHOTS_PATH to the Screenshots folder "
        "in the active _retail_, _ptr_, or _xptr_ client."
    )


def _default_chatlog_path() -> Path:
    """Default WoW retail chatlog path."""
    candidates = [root / "Logs" / "WoWChatLog.txt" for root in COMMON_WOW_RETAIL_ROOTS]
    for p in candidates:
        if p.parent.exists():
            return p
    return candidates[0]


def _client_root_from_legacy_path(path: Path) -> Path:
    """Infer a WoW client root from a legacy chatlog path or Logs directory."""
    if path.name.lower() == "wowchatlog.txt" and path.parent.name.lower() == "logs":
        client_root = path.parent.parent
    elif path.name.lower() == "logs":
        client_root = path.parent
    else:
        raise ConfigError(
            _screenshots_setup_message(
                f"Cannot infer Screenshots folder from legacy path {path}"
            )
        )
    if client_root.name.casefold() not in WOW_CLIENT_ROOT_NAMES:
        raise ConfigError(
            _screenshots_setup_message(
                f"Legacy path {path} is not under a supported WoW client folder"
            )
        )
    return client_root


def screenshots_path_validation_error(path: Path) -> str | None:
    """Return a blocking validation error for user-provided watcher paths."""
    return screenshots_path_health_warning(path)


def screenshots_path_candidate(cfg: Config) -> Path:
    """Derive the configured Screenshots path without touching the filesystem."""
    if cfg.screenshots_path is not None:
        return Path(cfg.screenshots_path)
    client_root = _client_root_from_legacy_path(Path(cfg.chatlog_path))
    return client_root / "Screenshots"


def resolve_screenshots_path(cfg: Config) -> Path:
    """Return the Screenshots directory without creating inferred bogus roots."""
    if cfg.screenshots_path is not None:
        screenshots_path = screenshots_path_candidate(cfg)
        if screenshots_path.exists() and screenshots_path.is_file():
            raise ConfigError(
                f"APSCOUT_SCREENSHOTS_PATH points to a file, not a folder: "
                f"{screenshots_path}"
            )
        warning = screenshots_path_validation_error(screenshots_path)
        if warning is not None:
            raise ConfigError(warning)
        return screenshots_path

    screenshots_path = screenshots_path_candidate(cfg)
    client_root = screenshots_path.parent
    if not client_root.exists() or not client_root.is_dir():
        raise ConfigError(
            _screenshots_setup_message(
                f"Inferred WoW client root does not exist: {client_root}"
            )
        )
    if not _looks_like_wow_client_root(client_root):
        raise ConfigError(
            _screenshots_setup_message(
                f"Inferred WoW client root does not look like a WoW install: {client_root}"
            )
        )
    return screenshots_path


def _user_data_dir() -> Path:
    """Per-user app data dir (Windows: %LOCALAPPDATA%\\applicant-scout)."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "applicant-scout"


def user_config_dir() -> Path:
    return _user_data_dir() / "config"


def user_cache_dir() -> Path:
    return _user_data_dir() / "cache"


def user_log_dir() -> Path:
    return _user_data_dir() / "logs"


def user_log_dir_candidates() -> tuple[Path, Path]:
    """Preferred and recovery paths for non-authoritative rotating logs."""
    app_data_dir = _user_data_dir()
    return app_data_dir / "logs", app_data_dir / "logs-recovered"


def _prepare_private_log_dir() -> Path:
    failures: list[Path] = []
    for path in user_log_dir_candidates():
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            failures.append(path)
            continue
        if apply_private_directory_mode(path):
            return path
        failures.append(path)
    attempted = ", ".join(str(path) for path in failures)
    raise ConfigError(
        "Could not secure an ApplicantScout log directory. "
        f"Check access permissions for {attempted} and restart the companion."
    )


def user_config_path() -> Path:
    return user_config_dir() / CONFIG_ENV_FILENAME


def _prepare_user_storage() -> tuple[Path, Path, Path, Path]:
    app_data_dir = _user_data_dir()
    config_dir = user_config_dir()
    cache_dir = user_cache_dir()
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        config_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"Could not create ApplicantScout data directories under "
            f"{app_data_dir}: {exc}"
        ) from exc
    for path in (app_data_dir, config_dir, cache_dir):
        if not apply_private_directory_mode(path):
            raise ConfigError(
                "Could not secure an ApplicantScout data directory. "
                f"Check access permissions for {path} and restart the companion."
            )
    log_dir = _prepare_private_log_dir()
    config_path = user_config_path()
    if config_path.exists() and not apply_private_file_mode(config_path):
        raise ConfigError(
            "Could not secure the ApplicantScout settings file. "
            f"Check access permissions for {config_path} and restart the companion."
        )
    return config_dir, cache_dir, log_dir, config_path


def _source_checkout_root() -> Path | None:
    try:
        module_path = Path(__file__).resolve()
        candidate = module_path.parents[2]
    except (IndexError, OSError):
        return None
    if not (candidate / "pyproject.toml").is_file():
        return None
    expected_module = candidate / "src" / "applicant_scout" / "config.py"
    if not expected_module.is_file():
        return None
    try:
        if expected_module.resolve() != module_path:
            return None
    except OSError:
        return None
    return candidate


def _legacy_env_path() -> Path | None:
    """Developer/backcompat .env path.

    Packaged builds must not read a random process CWD. In source/dev runs we
    still accept repo-local `.env` so existing checkouts do not break.
    """
    if getattr(sys, "frozen", False):
        return None
    source_root = _source_checkout_root()
    if source_root is None:
        return None
    candidate = source_root / ".env"
    return candidate if candidate.exists() else None


def _read_env_bindings(path: Path) -> tuple[list[Binding], dict[str, str]]:
    with path.open(encoding="utf-8") as stream:
        bindings = list(parse_stream(stream))
    values: dict[str, str] = {}
    for binding in bindings:
        # A bare key is invalid too. Only report the line number because
        # the original text may contain credentials.
        if binding.error or (binding.key is not None and binding.value is None):
            raise ConfigError(
                f"Could not parse ApplicantScout config at {path}: "
                f"invalid line {binding.original.line}"
            )
        if binding.key is not None and binding.value is not None:
            values[binding.key] = binding.value
    return bindings, values


def _read_env_file(path: Path) -> dict[str, str]:
    return _read_env_bindings(path)[1]


def check_rollback_schema(path: Path) -> None:
    # A failed write can leave incomplete lines or a truncated UTF-8 character.
    # Only the version is relevant when restoring the previous known-good bytes.
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for binding in parse_stream(stream):
                if binding.key == CONFIG_SCHEMA_KEY:
                    _parse_config_schema_version(binding.value)
    except FileNotFoundError:
        return


def _read_config_for_update(path: Path) -> tuple[list[Binding], dict[str, str]]:
    # Another version may have replaced the file since startup. Validate
    # the same contents we will rewrite, independent of process overrides.
    bindings, values = _read_env_bindings(path)
    _parse_config_schema_version(values.get(CONFIG_SCHEMA_KEY))
    return bindings, values


def read_user_config_values(config_path: Path | None = None) -> dict[str, str]:
    """Read persisted values without process environment overrides."""
    target = config_path or user_config_path()
    if target.exists():
        try:
            return _read_env_file(target)
        except (OSError, UnicodeError) as exc:
            raise ConfigError(
                f"Could not read ApplicantScout config at {target}: {exc}"
            ) from exc
    if target != user_config_path():
        return {}
    legacy_path = _legacy_env_path()
    if legacy_path is None:
        return {}
    try:
        return _read_env_file(legacy_path)
    except (OSError, UnicodeError) as exc:
        raise ConfigError(
            f"Could not read ApplicantScout config at {legacy_path}: {exc}"
        ) from exc


def _value(values: dict[str, str], key: str, default: str = "") -> str:
    env_value = os.environ.get(key)
    if env_value is not None:
        return env_value.strip()
    return values.get(key, default).strip()


def is_config_ready(cfg: Config) -> bool:
    return bool(cfg.wcl_client_id.strip() and cfg.wcl_client_secret.strip())


def _env_line(key: str, value: str) -> str:
    clean = value.replace("\r", " ").replace("\n", " ").strip()
    # dotenv decodes quoted backslashes but not JSON's Unicode escapes.
    return f"{key}={json.dumps(clean, ensure_ascii=False)}\n"


def _bool_env_line(key: str, value: bool) -> str:
    return _env_line(key, "1" if value else "0")


_MANAGED_CONFIG_KEYS = frozenset(
    {
        "WCL_CLIENT_ID",
        "WCL_CLIENT_SECRET",
        "APSCOUT_CONFIG_SCHEMA",
        "APSCOUT_DRAFT_WCL_CLIENT_ID",
        "APSCOUT_DRAFT_WCL_CLIENT_SECRET",
        "APSCOUT_REGION",
        "APSCOUT_FETCH_MPLUS",
        "APSCOUT_FETCH_RAID_NORMAL",
        "APSCOUT_FETCH_RAID_HEROIC",
        "APSCOUT_FETCH_RAID_MYTHIC",
        "APSCOUT_SYNC_WITH_WOW",
        "APSCOUT_SCREENSHOTS_PATH",
        "APSCOUT_CACHE_TTL_SECONDS",
        "APSCOUT_CHATLOG_PATH",
    }
)


@dataclass(frozen=True)
class ConfigValues:
    """User-editable settings persisted to the local companion config area.

    screenshots_path=None means "not provided" (the key is cleared);
    "" is an explicit empty choice (persisted as an empty value).
    """

    wcl_client_id: str
    wcl_client_secret: str
    region: str
    draft_wcl_client_id: str = ""
    draft_wcl_client_secret: str = ""
    screenshots_path: str | None = None
    cache_ttl_seconds: int | None = None
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES
    sync_with_wow: bool = True
    chatlog_path: str = ""
    config_path: Path | None = None


def save_config_values(
    values: ConfigValues | None = None,
    *,
    wcl_client_id: str | None = None,
    wcl_client_secret: str | None = None,
    region: str | None = None,
    draft_wcl_client_id: str = "",
    draft_wcl_client_secret: str = "",
    screenshots_path: str | None = None,
    cache_ttl_seconds: int | None = None,
    metric_preferences: MetricPreferences = DEFAULT_METRIC_PREFERENCES,
    sync_with_wow: bool = True,
    chatlog_path: str = "",
    config_path: Path | None = None,
) -> Path:
    """Persist user-editable settings to the local companion config area.

    Pass a `ConfigValues` struct; the legacy keyword args remain as a compat
    wrapper and are folded into `ConfigValues` when `values` is None. When
    both are given, `values` wins.
    """
    if isinstance(values, str):
        raise TypeError(
            "save_config_values() requires a ConfigValues struct (or keywords), "
            "not a plain string: legacy 3-positional-scalar calls such as "
            "save_config_values(client_id, client_secret, region) are rejected "
            "instead of misbinding the first scalar to `values`."
        )
    if values is None:
        if wcl_client_id is None or wcl_client_secret is None or region is None:
            raise TypeError(
                "save_config_values requires values or "
                "wcl_client_id/wcl_client_secret/region"
            )
        values = ConfigValues(
            wcl_client_id=wcl_client_id,
            wcl_client_secret=wcl_client_secret,
            region=region,
            draft_wcl_client_id=draft_wcl_client_id,
            draft_wcl_client_secret=draft_wcl_client_secret,
            screenshots_path=screenshots_path,
            cache_ttl_seconds=cache_ttl_seconds,
            metric_preferences=metric_preferences,
            sync_with_wow=sync_with_wow,
            chatlog_path=chatlog_path,
            config_path=config_path,
        )
    target = values.config_path or user_config_path()
    lines = [
        _env_line(CONFIG_SCHEMA_KEY, str(CONFIG_SCHEMA_VERSION)),
        _env_line("WCL_CLIENT_ID", values.wcl_client_id),
        _env_line("WCL_CLIENT_SECRET", values.wcl_client_secret),
        _env_line("APSCOUT_DRAFT_WCL_CLIENT_ID", values.draft_wcl_client_id),
        _env_line("APSCOUT_DRAFT_WCL_CLIENT_SECRET", values.draft_wcl_client_secret),
        _env_line("APSCOUT_REGION", normalize_wcl_region(values.region)),
        _bool_env_line("APSCOUT_FETCH_MPLUS", values.metric_preferences.mplus),
        _bool_env_line(
            "APSCOUT_FETCH_RAID_NORMAL", values.metric_preferences.raid_normal
        ),
        _bool_env_line(
            "APSCOUT_FETCH_RAID_HEROIC", values.metric_preferences.raid_heroic
        ),
        _bool_env_line(
            "APSCOUT_FETCH_RAID_MYTHIC", values.metric_preferences.raid_mythic
        ),
        _bool_env_line("APSCOUT_SYNC_WITH_WOW", values.sync_with_wow),
    ]
    if values.screenshots_path is not None:
        # None clears the key; "" persists the explicit empty choice so a
        # reload shows an empty field instead of the derived default.
        lines.append(
            _env_line("APSCOUT_SCREENSHOTS_PATH", values.screenshots_path)
        )
    if values.cache_ttl_seconds is not None:
        lines.append(
            _env_line("APSCOUT_CACHE_TTL_SECONDS", str(values.cache_ttl_seconds))
        )
    if values.chatlog_path.strip():
        lines.append(_env_line("APSCOUT_CHATLOG_PATH", values.chatlog_path))
    with CONFIG_WRITE_LOCK:
        if target.is_file():
            try:
                bindings, _ = _read_config_for_update(target)
            except (OSError, UnicodeError) as exc:
                raise ConfigError(
                    f"Could not read ApplicantScout config at {target}: {exc}"
                ) from exc
            lines.extend(
                binding.original.string
                for binding in bindings
                if binding.key not in _MANAGED_CONFIG_KEYS
            )
        atomic_write_text(target, "".join(lines), private=True)
        _record_config_write()
    return target


def save_discovered_screenshots_path(
    path: Path,
    *,
    config_path: Path | None = None,
    expected_path: Path | None = None,
    expected_source: Path | None = None,
    expected_generation: int | None = None,
) -> bool:
    """Save a discovery only if its original binding still owns the saved path."""
    target = config_path or user_config_path()
    with CONFIG_WRITE_LOCK:
        source = saved_config_source(target)
        if (
            (expected_source is not None and source != expected_source)
            or (expected_generation is not None and config_write_generation() != expected_generation)
        ):
            return False
        if source is None:
            if expected_path is not None:
                return False
            raise ConfigError("No saved settings to update with the discovered WoW path")
        try:
            bindings, saved = _read_config_for_update(source)
            if expected_path is not None:
                raw_path = saved.get("APSCOUT_SCREENSHOTS_PATH")
                current_path = Path(raw_path.strip()) if raw_path and raw_path.strip() else None
                # WHY: Settings may commit while discovery probes run. Check
                # and replace under the same lock used by ordinary saves.
                if (
                    current_path != expected_path
                    or os.environ.get("APSCOUT_SCREENSHOTS_PATH") is not None
                ):
                    return False
            replacement = _env_line("APSCOUT_SCREENSHOTS_PATH", str(path))
            lines = []
            matched = False
            for binding in bindings:
                if binding.key == "APSCOUT_SCREENSHOTS_PATH":
                    lines.append(replacement)
                    matched = True
                else:
                    lines.append(binding.original.string)
            if not matched:
                if lines and not lines[-1].endswith(("\n", "\r")):
                    lines.append("\n")
                lines.append(replacement)
            atomic_write_text(target, "".join(lines), private=True)
            _record_config_write()
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f"Could not save discovered WoW Screenshots folder: {exc}") from exc
    return True


def _parse_cache_ttl_seconds(raw: str | None) -> int | None:
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    if not raw.isascii() or not raw.isdecimal():
        raise ConfigError(
            "APSCOUT_CACHE_TTL_SECONDS must be a positive integer number of seconds"
        )
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(
            "APSCOUT_CACHE_TTL_SECONDS must be a positive integer number of seconds"
        ) from None
    if value <= 0 or value > MAX_CACHE_TTL_SECONDS:
        raise ConfigError(
            "APSCOUT_CACHE_TTL_SECONDS must be between 1 and "
            f"{MAX_CACHE_TTL_SECONDS} seconds"
        )
    return value


def normalize_wcl_region(raw: str | None) -> str:
    region = (raw or "EU").strip().upper() or "EU"
    if region not in VALID_WCL_REGIONS:
        allowed = ", ".join(sorted(VALID_WCL_REGIONS))
        raise ConfigError(f"APSCOUT_REGION must be one of: {allowed}")
    return region


def _parse_bool_setting(key: str, raw: str | None, *, default: bool) -> bool:
    if raw is None:
        return default
    value = raw.strip().lower()
    if not value:
        return default
    if value in _BOOL_TRUE_TOKENS:
        return True
    if value in _BOOL_FALSE_TOKENS:
        return False
    raise ConfigError(f"{key} must be one of: {_BOOL_TOKEN_HELP}")


def validate_metric_preferences(metric_preferences: MetricPreferences) -> MetricPreferences:
    if not metric_preferences.any_enabled:
        raise ConfigError("Select at least one WCL data type.")
    return metric_preferences


def _parse_config_schema_version(raw: str | None) -> int | None:
    """Validate the persisted config schema version without breaking old files.

    Files without the key load as today. A newer unknown version fails closed
    because a downgrade may misread newer settings.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        seen = int(text, 10)
    except ValueError:
        raise ConfigError(
            f"{CONFIG_SCHEMA_KEY} must be a positive integer schema version"
        ) from None
    if seen <= 0:
        raise ConfigError(
            f"{CONFIG_SCHEMA_KEY} must be a positive integer schema version"
        )
    if seen > CONFIG_SCHEMA_VERSION:
        raise ConfigError(
            f"ApplicantScout config schema {seen} is newer than supported "
            f"{CONFIG_SCHEMA_VERSION}; config downgrade is not supported "
            "(e.g. 0.20->0.19 breaks PTR users because 0.19 rejects "
            "non-_retail_ paths). Update the companion instead of reusing "
            "this config."
        )
    return seen


def load_config() -> Config:
    """Load config values without prompting or depending on process CWD."""
    config_dir, cache_dir, log_dir, config_path = _prepare_user_storage()
    with CONFIG_WRITE_LOCK:
        values = read_user_config_values()
        config_source_path = saved_config_source(config_path)
        config_generation = config_write_generation()
    _parse_config_schema_version(values.get(CONFIG_SCHEMA_KEY))
    _parse_config_schema_version(os.environ.get(CONFIG_SCHEMA_KEY))
    client_id = _value(values, "WCL_CLIENT_ID")
    client_secret = _value(values, "WCL_CLIENT_SECRET")
    draft_client_id = _value(values, "APSCOUT_DRAFT_WCL_CLIENT_ID")
    draft_client_secret = _value(values, "APSCOUT_DRAFT_WCL_CLIENT_SECRET")

    chatlog_override = _value(values, "APSCOUT_CHATLOG_PATH")
    chatlog_path = (
        Path(chatlog_override) if chatlog_override else _default_chatlog_path()
    )

    screenshots_env_raw = os.environ.get("APSCOUT_SCREENSHOTS_PATH")
    if screenshots_env_raw is not None:
        screenshots_override = screenshots_env_raw.strip()
        screenshots_explicit_empty = screenshots_override == ""
    else:
        screenshots_file_raw = values.get("APSCOUT_SCREENSHOTS_PATH")
        screenshots_override = (screenshots_file_raw or "").strip()
        screenshots_explicit_empty = (
            screenshots_file_raw is not None and screenshots_override == ""
        )
    screenshots_path = Path(screenshots_override) if screenshots_override else None

    region = normalize_wcl_region(_value(values, "APSCOUT_REGION", "EU"))
    cache_ttl_seconds = _parse_cache_ttl_seconds(_value(values, "APSCOUT_CACHE_TTL_SECONDS", ""))
    metric_preferences = validate_metric_preferences(
        MetricPreferences(
            mplus=_parse_bool_setting(
                "APSCOUT_FETCH_MPLUS",
                _value(values, "APSCOUT_FETCH_MPLUS", ""),
                default=DEFAULT_METRIC_PREFERENCES.mplus,
            ),
            raid_normal=_parse_bool_setting(
                "APSCOUT_FETCH_RAID_NORMAL",
                _value(values, "APSCOUT_FETCH_RAID_NORMAL", ""),
                default=DEFAULT_METRIC_PREFERENCES.raid_normal,
            ),
            raid_heroic=_parse_bool_setting(
                "APSCOUT_FETCH_RAID_HEROIC",
                _value(values, "APSCOUT_FETCH_RAID_HEROIC", ""),
                default=DEFAULT_METRIC_PREFERENCES.raid_heroic,
            ),
            raid_mythic=_parse_bool_setting(
                "APSCOUT_FETCH_RAID_MYTHIC",
                _value(values, "APSCOUT_FETCH_RAID_MYTHIC", ""),
                default=DEFAULT_METRIC_PREFERENCES.raid_mythic,
            ),
        )
    )
    sync_with_wow = _parse_bool_setting(
        "APSCOUT_SYNC_WITH_WOW",
        _value(values, "APSCOUT_SYNC_WITH_WOW", ""),
        default=True,
    )

    return Config(
        wcl_client_id=client_id,
        wcl_client_secret=client_secret,
        chatlog_path=chatlog_path,
        region=region,
        cache_dir=cache_dir,
        config_dir=config_dir,
        screenshots_path=screenshots_path,
        cache_ttl_seconds=cache_ttl_seconds,
        config_path=config_path,
        log_dir=log_dir,
        metric_preferences=metric_preferences,
        sync_with_wow=sync_with_wow,
        draft_wcl_client_id=draft_client_id,
        draft_wcl_client_secret=draft_client_secret,
        screenshots_path_explicit_empty=screenshots_explicit_empty,
        config_source_path=config_source_path,
        config_generation=config_generation,
    )
