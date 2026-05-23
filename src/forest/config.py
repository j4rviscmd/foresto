import sys
from dataclasses import dataclass, field
from pathlib import Path
import tomllib


def _config_error(msg: str) -> None:
    """Report a configuration error and exit."""
    print(f"error: .forest.toml: {msg}", file=sys.stderr)
    sys.exit(13)


@dataclass
class ExcludePatterns:
    """Validated list of exclusion patterns.

    Patterns are classified into two categories based on whether they
    contain a path separator (``/``):

    - **Basename patterns** (no ``/``): matched against directory and file
      names at every depth (e.g. ``node_modules``, ``dist``).
    - **Path patterns** (contains ``/``): matched as relative paths from
      the project root (e.g. ``src-tauri/target``).

    This follows the same semantics as ``.gitignore``: a pattern containing
    a slash is anchored to the root, otherwise it matches anywhere.
    """

    _basename_patterns: list[str] = field(default_factory=list)
    _path_patterns: list[str] = field(default_factory=list)

    def __init__(self, raw_patterns: list[str] | None = None) -> None:
        basename: list[str] = []
        path: list[str] = []
        seen: set[str] = set()

        for p in raw_patterns or []:
            if not p:
                _config_error("exclude pattern must not be empty")
            if p.startswith("!"):
                _config_error(f"exclude pattern must not start with '!': {p!r}")

            # Normalize backslashes to forward slashes for cross-platform support
            normalized = p.replace("\\", "/")
            # Strip trailing slash (cosmetic, e.g. "src-tauri/target/")
            normalized = normalized.rstrip("/")

            if not normalized:
                _config_error("exclude pattern must not be empty")

            if normalized in seen:
                continue
            seen.add(normalized)

            if "/" in normalized:
                path.append(normalized)
            else:
                basename.append(normalized)

        self._basename_patterns = basename
        self._path_patterns = path

    @property
    def basename_patterns(self) -> list[str]:
        """Basename-only patterns matched at any directory level."""
        return list(self._basename_patterns)

    @property
    def path_patterns(self) -> list[str]:
        """Path patterns matched relative to the project root."""
        return list(self._path_patterns)

    @property
    def patterns(self) -> list[str]:
        """All patterns combined (basename + path, for backward compatibility)."""
        return self._basename_patterns + self._path_patterns


@dataclass
class StepConfig:
    """Configuration for a single workflow step (``start`` or ``finish``).

    Attributes:
        commands: Shell commands to execute during the step.
        exclude: Glob-style patterns for directories and files to exclude
            when copying the project.
    """

    commands: list[str] = field(default_factory=list)
    exclude: ExcludePatterns = field(default_factory=ExcludePatterns)


@dataclass
class Config:
    """Top-level configuration loaded from ``.forest.toml``.

    Attributes:
        start: Configuration applied when creating a new worktree.
        finish: Configuration applied when removing a worktree.
    """

    start: StepConfig = field(default_factory=StepConfig)
    finish: StepConfig = field(default_factory=StepConfig)


def load_config(base_path: Path) -> Config:
    """Load project configuration from ``.forest.toml``.

    Reads the TOML file at ``base_path / .forest.toml`` and returns a
    validated :class:`Config` object.  If the file does not exist, returns
    a default (empty) configuration.

    Args:
        base_path: Project root directory.

    Returns:
        Parsed configuration, or defaults when the file is absent.
    """
    config_path = base_path / ".forest.toml"
    if not config_path.is_file():
        return Config()
    with open(config_path, "rb") as f:
        data = tomllib.load(f)
    start_section = data.get("start", {})
    finish_section = data.get("finish", {})
    return Config(
        start=StepConfig(
            commands=start_section.get("commands", []),
            exclude=ExcludePatterns(start_section.get("exclude", [])),
        ),
        finish=StepConfig(
            commands=finish_section.get("commands", []),
        ),
    )
