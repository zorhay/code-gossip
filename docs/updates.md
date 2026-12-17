# Updates and removal

[README](../README.md) · [Installation options](installation.md) · [Using Code Gossip](usage.md)

## Updates

Soundbar checks GitHub for a newer stable release on startup when its last check is more than 24 hours old, then about once a day while the server runs. A badge on **Settings** signals available updates or update problems without moving the panel. **Settings → Updates** shows the installed version, release notes, **Check for updates**, and **Update**. Updates install only when you choose them; closing the browser tab does not stop the server or its checks.

Both actions are also available from the installed runtime:

```bash
~/.code-gossip/update.sh check          # check GitHub immediately
~/.code-gossip/update.sh update         # download the release package, then run its installer
~/.code-gossip/update.sh status         # cached result and update progress
```

Updates use the release's `code-gossip.zip` asset in a temporary directory, so no Git checkout or Git executable is needed. Saved preferences, existing integrations, and custom samples referenced by `configs/sounds.json` are preserved. Use a distinct directory such as `data/sounds/custom/`; edits to shipped sample paths are replaced by the package. See [audio ownership rules](../ARCHITECTURE.md#sound-manifest). Soundbar restarts and reconnects. Installation and verification failures switch back to the retained previous release and restore settings and owned hooks. If recovery itself fails, the previous release and journal stay available; retry **Update** or the installer after resolving the reported error. Settings edits are blocked while an install/update is running or recovery is pending. Progress and diagnostic logs live in `~/.code-gossip/version_state/`. Changed hook commands may require review in Codex CLI `/hooks` and a new agent session.

## Existing flat installations

Starting with `1.0.1`, the installer can reinstall a recorded normal installation that has no `~/.code-gossip/current` link. You can keep the existing installation in place.

- **From `0.9.2` through `0.10.2`**, choose **Settings → Updates → Check for updates**, then **Update**.
- **From `0.9.0` or `0.9.1`**, [run the latest installer](installation.md#manual-installation) with your existing agents and `CODEX_HOME`. Those updaters download a source archive that lacks the generated version file. The `0.9.0` installation may report `0.8.0`.

The one-time reinstall keeps your settings, Kokoro environment, registered custom audio and unrelated hooks. Subsequent updates use the usual release switch. If the reinstall is interrupted, retry the same step for your version.

If the installer cannot verify the files against `version_state/installation.json`, it stops before replacing them. Check the recorded location and version against your installation. **Back up custom audio before any manual uninstall.** Removing the last integration deletes the audio, logs, caches and Kokoro environment even when you keep your settings.

## Development installations

Development installations continue to update from their checkout; release checks and installation are disabled in Soundbar's Updates section:

```bash
git pull
bash ./install.sh --dev                # select your existing integrations
```

## Uninstall

Uninstall from the installed runtime:

```bash
~/.code-gossip/uninstall.sh            # select integrations to remove
~/.code-gossip/uninstall.sh --all       # remove all without questions
~/.code-gossip/uninstall.sh --all --purge # also remove saved settings
```

Partial removal keeps the runtime for remaining integrations. Dev removal only unlinks the installation; checkout files and settings remain even with `--purge`. Codex may require review of changed hooks in `/hooks` and a new chat after an update.
