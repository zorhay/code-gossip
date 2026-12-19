# Using Code Gossip

[README](../README.md) · [Installation options](installation.md) · [Updates and removal](updates.md)

## Soundbar

Installation opens Soundbar automatically. To open it again:

```bash
~/.code-gossip/soundbar/panel.sh
```

At [localhost:8111](http://localhost:8111), browse **Effects**, **Clips**, **Phrases**, or **AI commentary**. Browsing sound packs, phrases, and commentary styles leaves the sounds agents play unchanged; previews audition the current selection. The header shows what is in use. **Sound on/off** and volume apply to agent audio and previews. **Settings** holds appearance, pacing, Codex approval cues, and updates.

| Category | Controls | Setup |
|---|---|---|
| **Effects** | Sound pack, event, and sample preview | Checks bundled files; generated packs require SoX |
| **Clips** | Generals recorded responses | Checks the bundled collection |
| **Phrases** | Editable Senior phrases, main-agent and subagent voices | Built-in macOS speech or optional Kokoro |
| **AI commentary** | Style, voice, and session context | Provider, model, optional API key, connection check, and speech engine |

The Play button beside a sound pack runs a short example session: start, read, edit, test, and completion, skipping cues the pack does not provide. It shows the pack and highlights each playing event without saving or activating it. Browsing another pack or section cancels the remaining cues after the current sound. Event-level previews play only the selected event and alternative. The clicked button shows a waveform until playback finishes, then returns to the play icon. If you browse or edit during playback, the indicator stays associated with the original content and voices. Long AI samples scroll within the preview area, keeping speaker controls in place. Phrases also have per-row playback. AI commentary’s **Play sample** generates and plays a sample on the first click; replaying the displayed text does not make another AI request.

Across all sections, browsing and activation are separate. Choose an effect pack or commentary style, then press **Use profile** in the header to apply it—even when that mode is already active. **In use** identifies the active selection. Browsing packs, styles, or phrase events does not create unsaved edits.

For editable content, **Save** and **Discard** sit below the editor, separate from **Use** in the header. In Phrases, they appear below the phrase rows. Save writes the edits without applying a browsed pack or style or switching modes; saving settings used by active audio requires its playback dependencies to be available. Discard reverts edits while preserving the browsed selection. Use saves any edits and activates that selection. A dot marks unsaved edits; the tab in use is labeled.

In AI commentary, the speech engine, speaker, and provider save immediately when selected. Switching providers clears the previous API key. Model and API-key edits save when you leave the field. The speech engine and voices are shared with Phrases. Existing phrase edits are preserved. Failed saves restore the previous setting. Use **Save** or **Discard** for session history, even when speech or provider setup is incomplete. Choose **Use profile** to apply a style.

Kokoro has two setup stages: installing its packages and preparing the speech model. After installation and on page load, Soundbar prepares the model and configured voices. Phrases and AI commentary share ready voices, so changing between loaded voices needs no check. Selecting a missing Kokoro voice prepares it automatically. A failed voice does not block other voices; **Retry model loading** retries the failed selection while keeping ready voices available. The speech drawer shows the current file, prepared bytes and total when known, and received bytes when reported by the downloader. Received bytes can advance before the model file is written. Previews remain disabled until the model and selected voices are ready. Progress checks stop once preparation succeeds or fails; reloading the panel starts fresh checks. A model-download failure offers **Retry model loading**; it does not require reinstalling the packages.

Each tab keeps setup in a details drawer. Readiness results are cached until page reload; Kokoro voices share that cache across both spoken sections. Browsing sections, packs, styles, or events uses those results without repeating checks. Page load refreshes audio, speech, and the selected local provider (Claude CLI, Codex CLI, or Ollama). Use **Check** to verify other changed settings or retry a cached failure. Cloud provider checks run only when you ask, because they can be billed. **Play sample** also verifies the provider. Kokoro installs only when you click **Install Kokoro**. During installation, the speech drawer shows recent package activity, elapsed time, and time since the last output. Package setup has a 20-minute limit; large downloads can be quiet between updates. After a failure, the latest output remains visible beside **Retry installation**. Speech errors appear beside Use (or the In use label); the bottom **Details** button opens installation and repair controls. SoX setup shows the installation command to run in your terminal. Using a tab selects one channel and preserves mute. Existing combined Effects + Voice settings remain unchanged until you use a tab; the CLI still supports independent channels.

**Settings** groups Appearance, Playback, Codex, and Updates in one dialog. Theme, pacing, and approval-cue changes save immediately. **Appearance** switches between Amber and Mint; the choice stays in this browser. **Close Soundbar** stops the panel server; closing the browser tab alone leaves it running. Hook audio continues either way. **?** opens Getting started. Choosing a topic jumps to that part of the panel and does not save, play, or check anything.

The narrator supports Claude CLI, Codex CLI, Anthropic, Gemini, OpenAI, and Ollama. It follows the current goal and can speak up when a discovery changes the plan, a problem comes back, or the agent needs your attention. When summaries fall behind, current work and outstanding approvals take priority. Quiet reads and tool results still inform later commentary.

Kokoro shuts down after ten idle minutes. On startup, AI and Phrases wait up to 30 seconds for the model and selected voice. Muting during that wait cancels the line. AI skips commentary for a request you have moved on from. Phrases skips queued speech if you switch modes or change its engine, voice or volume.

**Use context from earlier requests in this session** is off by default. Enable it and press **Save** to keep local history across profiles for Codex, Claude Code, and Cursor. For example, if tests fail while you use Effects, you can switch back to AI commentary and ask whether the release is ready. Effects, Clips, and Phrases collect hook events locally without starting AI commentary.

On the next event in AI mode, the narrator can use recent history immediately and summarize older work in the background. For Codex, it can also recover missing prompts, tool results, and final messages from the recent part of the same session’s transcript. This may include work from before you enabled the option. Recovery depends on the agent providing a readable transcript. The selected provider can receive this context, and background summaries can incur charges. Switching profiles does not replay missed announcements.

Save the option as off to stop collection outside AI mode and limit new commentary to the current request. Code Gossip skips queued lines that used history. Turning the option off does not erase saved history or recall data already sent to a provider.

In AI mode, Code Gossip stores observations, summaries, and speech history locally. It sends bounded task inputs and results to the selected provider, which may charge even when nothing is spoken. Muting silences playback while summaries continue. Switch to another mode to stop new model requests. Inactive sessions expire after seven days. Previews use separate sample data. A cloud connection check also makes a small generation request, and it runs only when you ask. Fixed phrases and sound effects need no LLM.

For **Codex CLI**, install a recent CLI and sign in with `codex login`, then choose it in AI commentary’s provider drawer. Generation uses your existing Codex authentication and its usage limits or billing. Soundbar needs no API key. **Check CLI** verifies the required options and confirms that the CLI can disable hooks, shell tools, apps, plugins and subagents. This check runs locally without sending task details. If an older copy comes first on `PATH`, Code Gossip looks for a compatible installation, including the CLI bundled with the ChatGPT desktop app. If the check fails, upgrade the CLI shown in the drawer and check again. **Play sample** verifies sign-in and model access. Leave Model blank for the CLI’s built-in default, or enter a model available to your account.

Live commentary can reuse a Codex process for up to 10 minutes between requests in the same session. Each request starts a fresh temporary thread with hooks disabled. Code Gossip checks whether your Codex configuration supports isolated reuse and falls back to individual CLI runs if needed. Your settings stay unchanged. The timeout is 15 seconds for previews and 30 seconds for live commentary.

## Commands

```bash
~/.code-gossip/switch.sh                          # status and available controls
~/.code-gossip/switch.sh voice-profile senior     # the demo's profile
~/.code-gossip/switch.sh voice on                 # enable spoken cues
~/.code-gossip/switch.sh effects-profile paper    # choose effects
~/.code-gossip/switch.sh effects off              # mute effects
~/.code-gossip/switch.sh voice off                # mute voice
```

To mute everything in Soundbar, turn **Sound off**. From the CLI, disable both channels. Saved preferences, phrases, and narrator styles live in `~/.code-gossip/configs/`; narrator API keys are stored in `config.json`.

## No sound?

Try a Soundbar preview first. Check Sound on/off, volume, and your output device. If previews work but agent events are silent, review the selected integration; for Codex, trust the hooks in `/hooks` and start a new chat. For narration, open the provider and speech drawers, then **Play sample**.

From a source checkout, validate the installed runtime and speech setup:

```bash
bash ./test-install.sh
python3 ~/.code-gossip/engine/narrate.py --check-tts
bash ~/.code-gossip/data/sounds/generals/generate.sh  # regenerate missing clips
```

Only mapped events play. A completion cue means the current turn ended; it does not certify the whole task is complete.
