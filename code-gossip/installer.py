#!/usr/bin/env python3
"""Shared install/uninstall flow for Code Gossip's local agent integrations."""

import argparse
import copy
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid

from hooks import codex, cursor
from updates.errors import UpdateError
from updates.process import install_lock
from updates.storage import record_installation, write_json, write_text, load_installation, installed_version, sync_tree, read_json
from updates.config import UpdatePaths
from updates import recovery


AGENTS = ("codex", "cursor", "claude")
USER_FILES = ("config.json", "phrases.json", "narrator_styles.json")
TAGS = {
    "codex": ("code-gossip/hooks/codex.py",),
    "cursor": ("code-gossip/hooks/cursor.py",),
    "claude": ("code-gossip/hooks/claude.py", "code-gossip/engine/play.sh"),
}


def targets(home):
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser().absolute()
    return {"codex": codex_home / "hooks.json",
            "cursor": home / ".cursor/hooks.json",
            "claude": home / ".claude/settings.json"}


def detected_agents(home, paths):
    commands = {"codex": ("codex",), "cursor": ("cursor", "cursor-agent"), "claude": ("claude",)}
    apps = {"codex": "Codex.app", "cursor": "Cursor.app", "claude": "Claude.app"}
    return [agent for agent in AGENTS if paths[agent].parent.is_dir()
            or any(shutil.which(cmd) for cmd in commands[agent])
            or any((root / apps[agent]).is_dir()
                   for root in (Path("/Applications"), home / "Applications"))]


def read_document(path):
    document = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(document, dict) or not isinstance(document.get("hooks", {}), dict):
        raise ValueError(f"{path}: expected a JSON object with a hooks object")
    for groups in document.get("hooks", {}).values():
        if not isinstance(groups, list) or any(not isinstance(g, dict) for g in groups):
            raise ValueError(f"{path}: hook events must contain arrays of objects")
        for group in groups:
            if "hooks" in group and (not isinstance(group["hooks"], list)
                    or any(not isinstance(h, dict) for h in group["hooks"])):
                raise ValueError(f"{path}: invalid hook handlers")
    return document


def owned(handler, agent):
    command = handler.get("command", "")
    if not isinstance(command, str) or not any(tag in command for tag in TAGS[agent]):
        return False
    # Match a complete adapter invocation. A hook may log a path, run a
    # similarly named script, or do additional work that we must preserve.
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if words[:3] == ["if", "[", "-f"]:
        if (len(words) not in (11, 12) or words[4:6] != ["];", "then"]
                or words[-3:] != ["||", "true;", "fi"] or words[3] != words[7]):
            return False
        # The configured Python executable may have a custom name.
        words = words[7:-3]
    elif words and re.fullmatch(r"python(?:3(?:\.\d+)?)?|bash|sh", Path(words[0]).name):
        words = words[1:]
    if not words or not any(words[0].endswith("/." + tag) for tag in TAGS[agent]):
        return False
    if agent == "cursor" or words[0].endswith("/play.sh"):
        return len(words) == 2 and words[1].isidentifier()
    return len(words) == 1


def merge_hooks(document, agent, new_hooks):
    """Remove only our commands, preserving unrelated handlers in shared groups."""
    updated = copy.deepcopy(document)
    merged = {}
    for event, groups in updated.get("hooks", {}).items():
        kept = []
        for group in groups:
            if agent == "cursor":
                if not owned(group, agent):
                    kept.append(group)
            else:
                handlers = group.get("hooks", [])
                remaining = [handler for handler in handlers if not owned(handler, agent)]
                if remaining or not handlers:
                    kept.append({**group, "hooks": remaining} if handlers else group)
        if kept:
            merged[event] = kept
    for event, groups in new_hooks.items():
        merged.setdefault(event, []).extend(groups)
    if merged:
        updated["hooks"] = merged
    else:
        updated.pop("hooks", None)
    if agent == "cursor" and new_hooks:
        updated.setdefault("version", 1)
    return updated


def is_connected(document, agent):
    return any(owned(handler, agent)
               for groups in document.get("hooks", {}).values()
               for group in groups
               for handler in ([group] if agent == "cursor" else group.get("hooks", [])))


def select_agents(selection, available):
    tokens = re.split(r"[\s,]+", selection.strip().lower())
    aliases = {"1": "all", "2": "codex", "3": "cursor", "4": "claude"}
    tokens = [aliases.get(token, token) for token in tokens]
    if not tokens or any(token not in (*AGENTS, "all") for token in tokens):
        raise ValueError("Select all, codex, cursor, or claude (names or numbers, separated by spaces or commas).")
    chosen = set(available if "all" in tokens else ()) | (set(tokens) - {"all"})
    return [agent for agent in AGENTS if agent in chosen]


def choose(args, available):
    if args.all:
        return list(AGENTS) if args.action == "uninstall" else list(available)
    if args.agents:
        return select_agents(" ".join(args.agents), AGENTS if args.action == "uninstall" else available)
    print(f"Detected {'integrations' if args.action == 'uninstall' else 'agents'}: {', '.join(available) or 'none'}")
    print("  1) all\n  2) codex\n  3) cursor\n  4) claude")
    print("Choose one or more (e.g. 2,4 or codex claude). Explicit names also work if detection missed an agent.")
    while True:
        try:
            selection = input(f"Agents to {args.action}: ")
        except EOFError:
            raise ValueError("No selection received. Use --agents codex,cursor,claude or --all for noninteractive use.") from None
        try:
            return select_agents(selection, AGENTS if args.action == "uninstall" else available)
        except ValueError as exc:
            print(exc)


def definitions(agent, source, dest):
    if agent == "codex":
        return codex.hook_definitions(dest / "hooks/codex.py")
    if agent == "cursor":
        return cursor.hook_definitions(dest / "hooks/cursor.py")
    hooks = json.loads((source / "hooks/claude-hooks.json").read_text())
    for groups in hooks.values():
        for group in groups:
            for handler in group["hooks"]:
                path = shlex.quote(str(dest / "hooks/claude.py"))
                handler["command"] = f"if [ -f {path} ]; then {shlex.quote(sys.executable)} {path} || true; fi"
    return hooks


def write_hooks(path, original, updated):
    if read_document(path) != original:
        raise ValueError(f"{path}: hooks changed during installation; retry.")
    if original != updated:
        if path.exists():
            write_text(path.with_name(path.name + ".code-gossip-backup"), path.read_text())
        write_json(path, updated)


RUNTIME_DIRS = "hooks engine soundbar data updates".split()
PUBLIC_FILES = "VERSION paths.py installer.py update.py update.sh uninstall.sh switch.sh".split() + RUNTIME_DIRS
DEFAULT_FILES = ["configs/" + name.replace(".json", ".defaults.json") for name in USER_FILES]
RUNTIME_LINKS = {name: "current/" + name for name in PUBLIC_FILES}
RUNTIME_LINKS.update({name: "../current/" + name for name in DEFAULT_FILES})


def needs_reinstall(paths):
    """Recognize an installed flat release, never infer ownership from a collision."""
    root = paths.root
    occupied = linked = False
    for name, target in RUNTIME_LINKS.items():
        path = root / name
        if path.is_symlink():
            if os.readlink(path) != target:
                raise ValueError(f"Unexpected runtime link: {path}")
            linked = True
        elif path.exists():
            if not (path.is_dir() if name in RUNTIME_DIRS else path.is_file()):
                raise ValueError(f"Unexpected runtime entry: {path}")
            occupied = True
    # A stopped reinstall can leave a mixture of originals and new links.
    pending = read_json(paths.transaction)
    if isinstance(pending, dict) and pending.get("flat_backup"):
        return True
    if not occupied:
        return False
    if linked:
        raise ValueError("Unexpected mix of runtime links and flat installation files.")
    verify_flat_installation(paths)
    return True


def verify_flat_installation(paths):
    """Require an explicit regular-install record before replacing physical files."""
    root = paths.root
    record = {} if paths.installation.is_symlink() else read_json(paths.installation)
    if (paths.current.is_symlink() or paths.current.exists()
            or not isinstance(record, dict) or record.get("mode") != "regular"
            or record.get("root") != str(root.resolve())
            or not (root / "configs").is_dir()
            or not all((root / name).is_file() for name in ("VERSION", "installer.py", "engine/play.sh"))
            or not record.get("version") or record["version"] != installed_version(root)):
        raise ValueError("Flat installation could not be verified. Check the installation files and version_state/installation.json.")


def validate_layout(source, dest, dev):
    if dev:
        if dest.exists() and (not dest.is_symlink() or dest.resolve() != source):
            raise ValueError("Uninstall the existing installation before changing development checkouts or modes.")
    elif dest.is_symlink():
        raise ValueError(f"{dest} is a dev symlink; use --dev or uninstall it first.")
    root = source if dev else dest
    for name in ("configs", "state", "version_state", "version_state/releases"):
        if (root / name).is_symlink():
            raise ValueError(f"{root / name}: installation directories must not be symlinks.")
    if not dev:
        current = root / "current"
        if current.is_symlink():
            recovery.validate_target(UpdatePaths(root), os.readlink(current))
        elif current.exists():
            raise ValueError("The current release pointer must be a symbolic link.")
    config = root / "configs/config.json"
    if config.exists() and not isinstance(json.loads(config.read_text()), dict):
        raise ValueError(f"{config}: expected a JSON object")
    return root, not dev and needs_reinstall(UpdatePaths(root))


def sound_files(manifest):
    for layer in ("effects", "voice"):
        for profile in manifest.get(layer, {}).values():
            for spec in profile.get("events", {}).values():
                names = ([spec["file"]] if "file" in spec else spec.get("files", []))
                names = names + [name for sequence in spec.get("sequence", []) for name in sequence]
                yield from (Path(profile.get("dir", "")) / name for name in names)


def preserve_audio(root, candidate):
    """Carry manifest-referenced audio forward without overriding shipped updates."""
    runtime = (root / "current").resolve() if (root / "current").is_symlink() else root
    data = runtime / "data"
    if not data.is_dir():
        return
    shipped = set(sound_files(read_json(data / "sounds.json")))
    for name in sorted(set(sound_files(read_json(root / "configs/sounds.json")))):
        if name.is_absolute():
            if name.is_relative_to(root / "data"):
                name = name.relative_to(root / "data")
            elif name.resolve().is_relative_to((root / "version_state").resolve()):
                raise ValueError(f"Use the stable data path for custom audio: {name}")
            else:
                continue
        if name.parts[:1] != ("sounds",) or ".." in name.parts:
            raise ValueError(f"Custom audio must stay under data/sounds: {name}")
        original, target = data / name, candidate / "data" / name
        if not original.resolve().is_relative_to(data / "sounds"):
            raise ValueError(f"Custom audio link escapes data/sounds: {name}")
        if target.exists():
            if not target.is_file() or (name not in shipped and original.read_bytes() != target.read_bytes()):
                raise ValueError(f"Custom audio conflicts with the release package; rename it: {name}")
            continue
        if not original.exists() and name in shipped:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)


def install_files(source, dest, dev):
    """Prepare a complete generation; never copy over executable runtime files."""
    if any(not (source / name).exists() for name in PUBLIC_FILES if name != "VERSION"):
        raise ValueError("Installation source is missing required runtime files.")
    candidate = source if dev else UpdatePaths(dest).releases / uuid.uuid4().hex
    try:
        if not dev:
            candidate.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            ignored = shutil.ignore_patterns(*USER_FILES, "__pycache__",
                ".venv", ".pytest_cache", ".DS_Store", "*.log", "*.sock", "*.code-gossip-backup", "state", "version_state")
            def ignore_local(directory, names):
                return ignored(directory, names) | ({"sounds.json"} if Path(directory) == source / "configs" else set())
            shutil.copytree(source, candidate, ignore=ignore_local)
        if shutil.which("say"):
            subprocess.run(["/bin/bash", str(candidate / "data/sounds/generals/generate.sh")], check=True, timeout=120)
        if not dev:
            preserve_audio(dest, candidate)
            sync_tree(candidate)
    except BaseException:
        if not dev:
            recovery.remove_path(candidate)
        raise
    return candidate


def initialize_files(source, root, dev):
    configs = root / "configs"
    configs.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in USER_FILES:
        target = configs / name
        if not target.exists():
            write_json(target, json.loads((source / "configs" / name.replace(".json", ".defaults.json")).read_text()))
    config = json.loads((configs / "config.json").read_text())
    if config.get("python3_path") != sys.executable:
        write_json(configs / "config.json", {**config, "python3_path": sys.executable})
    if not dev:
        for name, target in RUNTIME_LINKS.items():
            path = root / name
            if not path.is_symlink():
                path.symlink_to(target)


def owned_process(pid, script):
    if pid <= 1:
        return False
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    generations = script.parents[1] / "version_state/releases"
    scripts = (script, script.resolve(), *generations.glob("*/" + script.parent.name + "/" + script.name))
    return any(result.stdout.strip().endswith(" " + str(path)) for path in scripts)


def stop_process(pid, script):
    """Only terminate an identity-checked process, including a retained generation."""
    if owned_process(pid, script):
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except ProcessLookupError:
            pass


def stop_processes(dest):
    state = dest / "state"
    if state.is_symlink():
        return
    stop_trajectory_workers(dest)
    server_script = dest / "soundbar/server.py"
    daemon_script = dest / "engine/kokoro_server.py"
    pid_file = state / ".server.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
        except ValueError:
            pid = 0
        stop_process(pid, server_script)
        pid_file.unlink()
    # Some generation-based releases also predate the lifetime lock. A stale
    # lock can coexist with a live socket, and a live lock can outlast a socket.
    lock, sock = state / "kokoro.lock", state / "kokoro.sock"
    daemon_files = []
    if not lock.is_symlink() and lock.is_file():
        daemon_files.append(str(lock))
    if not sock.is_symlink() and sock.is_socket():
        daemon_files.append(str(sock))
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if daemon_files and Path(lsof).is_file():
        result = subprocess.run([lsof, "-t", *daemon_files], capture_output=True, text=True)
        for value in set(result.stdout.split()):
            stop_process(int(value), daemon_script)


def stop_trajectory_workers(dest):
    """Stop only locked, identity-checked workers belonging to this runtime."""
    import fcntl
    script = dest / "engine/trajectory/runtime.py"
    scripts = (script, script.resolve(), *(dest / "version_state/releases").glob("*/engine/trajectory/runtime.py"))
    for path in (dest / "state/trajectory-locks").glob("*.lock"):
        if path.is_symlink():
            continue
        try:
            with path.open() as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    continue  # Stale PID; no worker owns this lock.
                except BlockingIOError:
                    pid = int(stream.read().strip())
            if pid <= 1:
                continue
            if path.name == "speaker.lock":
                action = "deliver"
                suffix = ""
            elif match := re.fullmatch(r"(session|rollup)-(\d+)", path.stem):
                action = "work" if match[1] == "session" else "rollup"
                suffix = " " + match[2]
            else:
                continue
            result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
            if any(result.stdout.strip().endswith(f" {candidate} {action} {root}{suffix}")
                   for candidate in scripts for root in (dest, dest.resolve())):
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGTERM)
                else:
                    os.kill(pid, signal.SIGTERM)
        except (ValueError, ProcessLookupError, FileNotFoundError):
            continue


def remove_files(dest, purge):
    stop_processes(dest)
    if dest.is_symlink():
        dest.unlink()  # Never remove a development checkout.
    elif dest.exists():
        # Keep unrelated files alongside the installation and in configs,
        # including backups a user may have made before uninstalling.
        configs = {Path(name).name for name in DEFAULT_FILES}
        if purge:
            configs.update((*USER_FILES, "sounds.json"))
        for child in dest.iterdir():
            if child.name == "configs" and child.is_dir() and not child.is_symlink():
                for config in child.iterdir():
                    if config.name in configs and (config.is_file() or config.is_symlink()):
                        recovery.remove_path(config)
                if not any(child.iterdir()):
                    child.rmdir()
            elif child.name in (*PUBLIC_FILES, "current", "state", "version_state", "configs"):
                recovery.remove_path(child)
        if not any(dest.iterdir()):
            dest.rmdir()


def open_panel(dest):
    try:
        subprocess.run([sys.executable, str(dest / "soundbar/launcher.py"), "--background"], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Installation succeeded; open Soundbar later: {dest / 'soundbar/panel.sh'} ({exc})", file=sys.stderr)


def install_documents(paths, targets_by_agent, requested):
    """Refresh still-connected observation adapters in the same transaction."""
    documents = {agent: read_document(targets_by_agent[agent]) for agent in requested}
    record = load_installation(paths)
    if record:
        # Claude and Cursor gained observation hooks. Leave disconnected
        # integrations, unrecorded targets and custom Codex homes alone.
        for agent in ("claude", "cursor"):
            path = targets_by_agent[agent]
            if agent in documents or record.integrations.get(agent) != path:
                continue
            document = read_document(path)
            if is_connected(document, agent):
                documents[agent] = document
    return documents


def uninstall_targets(paths, home):
    targets_by_agent = targets(home)
    record = load_installation(paths)
    codex_hooks = record and record.integrations.get("codex")
    if codex_hooks:
        if record.root != paths.root.resolve() or not codex_hooks.is_absolute() or codex_hooks.name != "hooks.json":
            raise UpdateError("Invalid recorded Codex installation. Check version_state/installation.json.")
        targets_by_agent["codex"] = codex_hooks
    return targets_by_agent


def run(args):
    from updates.soundbar import ensure_panel_idle, panel_port, restart_and_verify, stop_panel

    home = Path.home()
    source = Path(__file__).resolve().parent
    dest = home / ".code-gossip"
    uninstall = args.action == "uninstall"
    targets_by_agent = uninstall_targets(UpdatePaths(dest.resolve()), home) if uninstall else targets(home)
    documents = {agent: read_document(path) for agent, path in targets_by_agent.items()} if uninstall else {}
    available = [agent for agent in documents if is_connected(documents[agent], agent)] if uninstall else detected_agents(home, targets_by_agent)
    selected = choose(args, available)
    if not selected:
        raise ValueError("No agents detected or selected. Specify --agents codex, cursor, or claude.")
    root, reinstall = (dest.resolve(), False) if uninstall else validate_layout(source, dest, args.dev)
    paths = UpdatePaths(root)
    if paths.version_state.is_symlink():
        raise ValueError("Installation metadata must not be a symbolic link.")
    if not uninstall and not shutil.which("jq"):
        raise ValueError("jq is required for sound playback. Install jq and try again.")
    requested = selected
    if not uninstall:
        selected = list(install_documents(paths, targets_by_agent, requested))
    action = "Reinstall" if reinstall else args.action.capitalize()
    print(f"{'Preview: would ' if args.dry_run else ''}{action} for {', '.join(selected)}")
    for agent in selected:
        print(f"  {'Remove' if uninstall else 'Merge'} Code Gossip hooks: {targets_by_agent[agent]}")
    if args.dry_run:
        print("No changes made.")
        return
    inherited = getattr(args, "update_lock_fd", None)
    with install_lock(root, inherited, reinstall):
        recovery.recover(paths)
        if not uninstall:
            if validate_layout(source, dest, args.dev) != (root, reinstall):
                raise UpdateError("Installation layout changed. Retry the installer.")
        else:
            # Recovery may have restored a different set of integrations.
            if targets_by_agent != uninstall_targets(paths, home):
                raise UpdateError("Installation targets changed. Retry uninstall.")
            documents = {agent: read_document(path) for agent, path in targets_by_agent.items()}
            remaining = [agent for agent in documents if agent not in selected and is_connected(documents[agent], agent)]
        port = panel_port(paths)
        verify = not uninstall and (not args.no_panel or inherited is not None or paths.panel_pid.exists())
        running = ensure_panel_idle(paths, port) if verify else False
        if uninstall and not remaining and paths.panel_pid.exists():
            pid = paths.panel_pid.read_text().strip()
            if pid.isdigit() and owned_process(int(pid), root / "soundbar/server.py"):
                ensure_panel_idle(paths, port)
        candidate = install_files(source, root, args.dev) if not uninstall else None
        if not uninstall:
            documents = install_documents(paths, targets_by_agent, requested)
            selected = list(documents)
        updated = {agent: merge_hooks(documents[agent], agent, {} if uninstall else definitions(agent, source, dest)) for agent in selected}
        new_target = str(candidate.relative_to(root)) if candidate and not args.dev else None
        dev_link = dest if not uninstall and args.dev and not dest.is_symlink() else None
        files = [paths.installation] + ([] if uninstall else [root / "configs" / name for name in USER_FILES])
        journal = recovery.begin(paths, {agent: targets_by_agent[agent] for agent in selected}, files,
                                 new_target, dev_link, port if running else None, runtime=not uninstall, reinstall=reinstall)
        try:
            if not uninstall:
                stop_panel(paths)
                stop_processes(dest)
                if dev_link:
                    dev_link.symlink_to(root, target_is_directory=True)
                if reinstall:
                    recovery.save_flat_runtime(paths, journal)
                initialize_files(candidate, root, args.dev)
                if new_target:
                    recovery.activate(paths, new_target)
            record_installation(root, targets_by_agent, selected, dev=dest.is_symlink(), uninstall=uninstall)
            if verify:
                restart_and_verify(paths, load_installation(paths), port, installed_version(root))
            # Older updaters cannot identify newer Claude hooks on rollback.
            # Keep the original commands until the replacement is healthy.
            for agent in selected:
                write_hooks(targets_by_agent[agent], documents[agent], updated[agent])
            recovery.commit(paths)
        except BaseException:
            recovery.recover(paths)
            raise
        if uninstall and not remaining:
            remove_files(dest, args.purge)
        elif not uninstall and not args.dev:
            try:
                recovery.collect_releases(paths, journal.get("flat_backup") or journal["previous"])
            except OSError as error:
                print(f"Installed; old release cleanup can be retried: {error}", file=sys.stderr)
        elif uninstall:
            print("Keep shared Code Gossip files and processes for: " + ", ".join(remaining))
    print(f"Code Gossip {'uninstalled' if uninstall else 'installed'} for {', '.join(selected)}.")
    if not uninstall:
        if "codex" in selected:
            print("Open /hooks in Codex CLI to review and trust the commands, then start a new chat.")
        if not args.no_panel:
            open_panel(dest)


def install_latest(arguments):
    """A source checkout installs the same published package as the updater."""
    from updates.github import latest_release
    from updates.source import fetch_source

    release = latest_release()
    print(f"Installing Code Gossip {release.version} from its release package…", flush=True)
    with tempfile.TemporaryDirectory(prefix="code-gossip-install-") as temporary:
        source = fetch_source(release, Path(temporary))
        subprocess.run([sys.executable, "-B", str(source / "code-gossip/installer.py"),
                        "install", *arguments], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("install", "uninstall"))
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--agents", nargs="+", metavar="AGENT", help="agent names separated by spaces or commas; skips the prompt")
    selection.add_argument("--all", action="store_true", help="skip questions; install detected agents or uninstall every integration")
    parser.add_argument("--dry-run", action="store_true", help="preview without changing files or processes")
    parser.add_argument("--dev", action="store_true", help="install using a symlink to this checkout")
    parser.add_argument("--no-panel", action="store_true", help="install without starting Soundbar or opening a browser")
    parser.add_argument("--purge", action="store_true", help="delete user settings when the last integration is uninstalled")
    parser.add_argument("--update-lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.no_panel and args.action != "install":
        parser.error("--no-panel applies only to install")
    if args.dev and args.action != "install" or args.purge and args.action != "uninstall":
        parser.error("--dev applies only to install; --purge applies only to uninstall")
    try:
        if args.action == "install" and not args.dev and not Path(__file__).with_name("VERSION").is_file():
            install_latest(sys.argv[2:])
        else:
            run(args)
    except (OSError, ValueError, UpdateError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Code Gossip: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "\nCancelled.\n")


if __name__ == "__main__":
    main()
