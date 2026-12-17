"""Cross-process locking and detached update-worker launch."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import subprocess

from .config import DEFAULT_CONFIG, UpdateConfig, UpdatePaths
from .errors import Busy, UpdateError


def start_update(root: Path, config: UpdateConfig = DEFAULT_CONFIG) -> subprocess.Popen | None:
    """Detach before slow work so the server/terminal never owns the update."""
    from .installation import prepare_installation
    from .soundbar import ensure_panel_idle, panel_port

    paths = UpdatePaths(root)
    try:
        with lock(root) as fd:
            if paths.transaction.exists():
                import sys
                python = sys.executable
            else:
                python = prepare_installation(paths).python
                ensure_panel_idle(paths, panel_port(paths, config), config)
            return launch_worker(paths, python, fd)
    except Busy:
        return None


def launch_worker(paths: UpdatePaths, python: str, fd: int) -> subprocess.Popen:
    with paths.log.open("a") as log:
        return subprocess.Popen(
            [python, "-B", str(paths.root / "update.py"), "_run", "--lock-fd", str(fd)],
            cwd=paths.root, start_new_session=True, pass_fds=(fd,),
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        )


@contextmanager
def install_lock(root: Path, inherited: int | None, reinstall: bool):
    """A flat updater passes its own lock and still owns the outer update."""
    if not reinstall:
        with lock(root, inherited=inherited):
            yield
        return
    previous = UpdatePaths(root).version_state / "update.lock"
    if previous.is_symlink():
        raise UpdateError("Invalid installation lock.")
    # Serialize with both an old updater and a concurrent new installer.
    with lock(root), _file_lock(previous, inherited, wait=False):
        yield


@contextmanager
def lock(root: Path, name: str = "update", inherited: int | None = None, wait: bool = False, mutation: bool = False):
    root = root.resolve()
    path = root.parent / ("." + root.name.lstrip(".") + ".lock") if name == "update" else UpdatePaths(root).version_state / (name + ".lock")
    with _file_lock(path, inherited, wait) as fd:
        if mutation and UpdatePaths(root).transaction.exists():
            raise Busy("Installation recovery is pending. Retry the installer or Update first.")
        yield fd


@contextmanager
def _file_lock(path: Path, inherited: int | None, wait: bool):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if inherited is not None:
        # Only the independent updater passes this descriptor to its installer.
        if not os.path.samestat(os.fstat(inherited), path.stat()):
            raise UpdateError("Invalid inherited update lock.")
        yield inherited
        return
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Busy("An installation or update is already running. Wait for it to finish.") from None
        # Closing releases the lock, unless a detached worker/installer inherited
        # this same descriptor. Explicit LOCK_UN would also unlock its copy.
        yield stream.fileno()


def is_busy(root: Path) -> bool:
    try:
        with lock(root):
            return False
    except Busy:
        return True
