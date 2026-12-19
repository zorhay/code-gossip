"""Shared package paths, resolved from this checkout or installed copy."""

from pathlib import Path

RUNTIME = Path(__file__).resolve().parent
ROOT = RUNTIME.parents[2] if RUNTIME.parent.name == "releases" and RUNTIME.parent.parent.name == "version_state" else RUNTIME
CONFIGS = ROOT / "configs"
DATA = RUNTIME / "data"
ENGINE = RUNTIME / "engine"
STATE = ROOT / "state"
VERSION_STATE = ROOT / "version_state"
SOUNDBAR = RUNTIME / "soundbar"


def executable(name):
    """Find runtime tools even when a hook or launcher has a restricted PATH."""
    return next(executables(name), None)


def executables(name):
    """Yield candidates in search order so callers can check compatibility."""
    import os
    directories = [*os.get_exec_path(), "/usr/bin", "/opt/homebrew/bin", "/usr/local/bin"]
    if name in ("codex", "claude"):
        directories.append(Path.home() / ".local/bin")
    if name == "codex":
        directories.append("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS")
    for directory in dict.fromkeys(directories):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            yield str(candidate.absolute())
