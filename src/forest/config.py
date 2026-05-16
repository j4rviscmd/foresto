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
    """Validated list of glob-style exclusion patterns.

    Patterns must be basename-level (no path separators).  Each pattern
    is matched against directory and file names at every depth.
    """

    _patterns: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        seen: set[str] = set()
        deduped: list[str] = []
        for p in self._patterns:
            if not p:
                _config_error("exclude pattern must not be empty")
            if "/" in p or "\\" in p:
                _config_error(f"exclude pattern must not contain path separators: {p!r}")
            if p.startswith("!"):
                _config_error(f"exclude pattern must not start with '!': {p!r}")
            if p not in seen:
                seen.add(p)
                deduped.append(p)
        self._patterns = deduped

    @property
    def patterns(self) -> list[str]:
        """Return a defensive copy of the validated exclusion patterns."""
        return list(self._patterns)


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
