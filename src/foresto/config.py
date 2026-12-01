import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def _config_error(msg: str) -> None:
    """Report a configuration error and exit."""
    print(f"error: .foresto.toml: {msg}", file=sys.stderr)
    sys.exit(13)


@dataclass
class SharePatterns:
    """Validated list of share patterns for non-git-managed files.

    Patterns are classified into two categories based on whether they
    contain a path separator (``/``):

    - **Basename patterns** (no ``/``): matched against directory and file
      names at every depth (e.g. ``.env``, ``node_modules``).
    - **Path patterns** (contains ``/``): matched as relative paths from
      the project root (e.g. ``secrets/local.env``).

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
                _config_error("share pattern must not be empty")
            if p.startswith("!"):
                _config_error(f"share pattern must not start with '!': {p!r}")

            normalized = p.replace("\\", "/").rstrip("/")

            if not normalized:
                _config_error("share pattern must not be empty")

            if ".." in normalized.split("/"):
                _config_error(f"share pattern must not contain '..': {p!r}")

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
        """All patterns combined (basename + path)."""
        return self._basename_patterns + self._path_patterns


@dataclass
class StepConfig:
    """Configuration for a single workflow step (``start`` or ``finish``).

    Attributes:
        commands: Shell commands to execute during the step.
        share: Patterns for non-git-managed files to copy into the worktree.
    """

    commands: list[str] = field(default_factory=list)
    share: SharePatterns = field(default_factory=SharePatterns)


@dataclass
class Config:
    """Top-level configuration loaded from ``.foresto.toml``.

    Attributes:
        start: Configuration applied when creating a new worktree.
        finish: Configuration applied when removing a worktree.
    """

    start: StepConfig = field(default_factory=StepConfig)
    finish: StepConfig = field(default_factory=StepConfig)


def load_config(base_path: Path) -> Config:
    """Load project configuration from ``.foresto.toml``.

    Reads the TOML file at ``base_path / .foresto.toml`` and returns a
    validated :class:`Config` object.  If the file does not exist, returns
    a default (empty) configuration.

    Args:
        base_path: Project root directory.

    Returns:
        Parsed configuration, or defaults when the file is absent.
    """
    config_path = base_path / ".foresto.toml"
    if not config_path.is_file():
        return Config()
    with open(config_path, "rb") as f:
        data = tomllib.load(f)
    start_section = data.get("start", {})
    finish_section = data.get("finish", {})
    return Config(
        start=StepConfig(
            commands=start_section.get("commands", []),
            share=SharePatterns(start_section.get("share", [])),
        ),
        finish=StepConfig(
            commands=finish_section.get("commands", []),
        ),
    )
