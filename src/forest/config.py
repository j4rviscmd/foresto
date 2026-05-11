from dataclasses import dataclass, field
from pathlib import Path
import tomllib


@dataclass
class StepConfig:
    commands: list[str] = field(default_factory=list)


@dataclass
class Config:
    start: StepConfig = field(default_factory=StepConfig)
    finish: StepConfig = field(default_factory=StepConfig)


def load_config(base_path: Path) -> Config:
    config_path = base_path / ".forest.toml"
    if not config_path.is_file():
        return Config()
    with open(config_path, "rb") as f:
        data = tomllib.load(f)
    start_commands = data.get("start", {}).get("commands", [])
    finish_commands = data.get("finish", {}).get("commands", [])
    return Config(
        start=StepConfig(commands=start_commands),
        finish=StepConfig(commands=finish_commands),
    )
