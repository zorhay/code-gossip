"""Narrator tests.

Tests narrate.py functions without making network calls or playing audio.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SOUNDBAR_DIR = REPO_ROOT / "code-gossip"

if str(SOUNDBAR_DIR) not in sys.path:
    sys.path.insert(0, str(SOUNDBAR_DIR))


@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize("change", ["mute", "zero", "profile", "engine", "voice", "volume", "unchanged"])
def test_live_phrase_rechecks_settings_before_kokoro_speech(monkeypatch, subagent, change):
    import narrate
    from engine import speech

    saved = dict(voice_on=True, voice_profile="senior", tts_engine="kokoro", voice_volume=78,
                 kokoro_voice="bf_emma", kokoro_voice_sub="am_adam")
    key = "kokoro_voice_sub" if subagent else "kokoro_voice"
    selected = saved[key]
    calls = []

    def send(command, **kwargs):
        calls.append(command)
        if command == "prepare":
            assert kwargs["voices"] == [selected]
            saved.update({"mute": {"voice_on": False}, "zero": {"voice_volume": 0},
                          "profile": {"voice_profile": "narrator"}, "engine": {"tts_engine": "say"},
                          "voice": {key: "af_heart"}, "volume": {"voice_volume": 34}, "unchanged": {}}[change])
            return {"ok": True, "ready": change not in ("mute", "unchanged")}
        if command == "speak":
            assert kwargs["volume"] == 78 and kwargs["voice"] == selected
        return {"ok": True, "ready": True}

    monkeypatch.setattr(narrate, "read_config", lambda: saved.copy())
    monkeypatch.setattr(speech, "_ensure_kokoro_daemon", lambda: True)
    monkeypatch.setattr(speech, "_kokoro_request", send)
    monkeypatch.setattr(speech.time, "sleep", lambda _: None)
    assert narrate.live_phrase("Line", subagent) == (change == "unchanged")
    assert calls == (["prepare", "health", "speak"] if change == "unchanged" else ["prepare"])


class TestNarrateImport:
    """narrate.py must import cleanly."""

    def test_import_narrate(self):
        import narrate
        assert hasattr(narrate, "build_context")
        assert hasattr(narrate, "PROVIDERS")
        assert hasattr(narrate, "read_styles")
        assert hasattr(narrate, "style_prompt")


class TestProviders:
    """PROVIDERS dict completeness."""

    def test_has_all_six_providers(self):
        from narrate import PROVIDERS
        expected = {"claude_cli", "codex_cli", "anthropic", "gemini", "openai", "ollama"}
        assert set(PROVIDERS.keys()) == expected

    def test_providers_have_required_keys(self):
        from narrate import PROVIDERS
        required = {"name", "description", "needs_key", "default_model"}
        for name, meta in PROVIDERS.items():
            missing = required - set(meta.keys())
            assert not missing, f"Provider '{name}' missing keys: {missing}"

    def test_providers_needs_key_types(self):
        from narrate import PROVIDERS
        # CLI providers and Ollama do not need API keys
        assert PROVIDERS["claude_cli"]["needs_key"] is False
        assert PROVIDERS["codex_cli"]["needs_key"] is False
        assert PROVIDERS["ollama"]["needs_key"] is False
        assert PROVIDERS["anthropic"]["needs_key"] is True
        assert PROVIDERS["gemini"]["needs_key"] is True
        assert PROVIDERS["openai"]["needs_key"] is True


class TestCloudRequests:
    """Default models must produce speakable text within the caller's budget."""

    @pytest.mark.parametrize("budget", [8, 80, 160])
    @pytest.mark.parametrize("provider,model,response", [
        ("anthropic", "claude-haiku-5-5", {"content": [
            {"type": "thinking", "thinking": "Private reasoning"},
            {"type": "text", "text": " Ready"},
            {"type": "text", "text": " to go. "},
        ]}),
        ("gemini", "gemini-3.5-flash-lite", {"candidates": [{"content": {"parts": [
            {"thought": True, "text": "Private reasoning"},
            {"text": " Ready"}, {"text": " to go. "},
        ]}}]}),
        ("openai", "gpt-6-luna", {"choices": [{"message": {"content": " Ready to go. "}}]}),
    ])
    def test_default_requests(self, provider, model, response, budget):
        from engine import llm
        from server import NARRATOR_PROVIDERS

        with patch.object(llm, "_http_json", return_value=response) as request:
            text = llm._dispatch(provider, "", "test-key", "Speak briefly", "Edited app.py",
                                     max_tokens=budget, timeout=4)
        assert text == "Ready to go."
        assert NARRATOR_PROVIDERS[provider]["default_model"] == model
        url, headers, body = request.call_args.args
        assert request.call_args.kwargs["timeout"] == 4
        if provider == "anthropic":
            assert body["model"] == model
            assert body["max_tokens"] == budget
            assert body["thinking"] == {"type": "disabled"}
            assert body["output_config"] == {"effort": "low"}
        elif provider == "gemini":
            assert f"/models/{model}:generateContent" in url
            assert body["generationConfig"] == {
                "maxOutputTokens": budget, "thinkingConfig": {"thinkingLevel": "MINIMAL"}}
        else:
            assert body["model"] == model
            assert body["max_completion_tokens"] == budget
            assert body["reasoning_effort"] == "none"
            assert "max_tokens" not in body

    @pytest.mark.parametrize("provider,model,response", [
        ("anthropic", "claude-haiku-4-5-20251001", {"content": [{"type": "text", "text": "OK"}]}),
        ("gemini", "gemini-2.5-flash-lite", {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}),
        ("openai", "gpt-4o-mini", {"choices": [{"message": {"content": "OK"}}]}),
    ])
    def test_explicit_models_keep_their_request_settings(self, provider, model, response):
        from engine import llm

        with patch.object(llm, "_http_json", return_value=response) as request:
            assert llm._dispatch(provider, model, "test-key", "System", "User") == "OK"
        url, headers, body = request.call_args.args
        assert "thinking" not in body and "output_config" not in body
        assert "reasoning_effort" not in body
        if provider == "gemini":
            assert f"/models/{model}:generateContent" in url
            assert body["generationConfig"] == {"maxOutputTokens": 80}
        else:
            assert body["model"] == model
            assert body["max_tokens"] == 80

    @pytest.mark.parametrize("provider,response", [
        ("anthropic", {"content": [{"type": "thinking", "thinking": "Private reasoning"}]}),
        ("anthropic", {"content": [], "stop_reason": "refusal"}),
        ("gemini", {"candidates": [{"content": {"parts": [{"thought": True, "text": "Private reasoning"}]}}]}),
        ("gemini", {"candidates": []}),
        ("openai", {"choices": [{"message": {"content": None, "refusal": "Declined"}}]}),
    ])
    def test_no_answer_returns_no_speech(self, provider, response):
        from engine import llm

        with patch.object(llm, "_http_json", return_value=response):
            assert llm._dispatch(provider, "", "test-key", "System", "User") is None


class TestNarratorStyles:
    """Narrator styles contract, defaults, overrides, and fallback behavior."""

    EXPECTED_STYLES = {
        "pair_programmer": "Pair Programmer",
        "sports": "Sports Commentator",
        "documentary": "Nature Documentary",
        "noir": "Noir Detective",
        "haiku_poet": "Haiku Poet",
        "comedian": "Stand-up Comedian",
        "engineer": "Senior Engineer",
        "casual_guy": "Casual Guy",
        "pirate": "Pirate Captain",
        "gamer": "Twitch Streamer",
        "drill_sergeant": "Drill Sergeant",
        "zen_master": "Zen Master",
    }

    @pytest.fixture
    def default_styles(self, tmp_path, monkeypatch):
        """Read shipped defaults without being affected by a local user styles file."""
        import narrate
        monkeypatch.setattr(narrate, "STYLES_FILE", tmp_path / "absent_user_styles.json")
        return narrate.read_styles()

    def test_defaults_include_existing_twelve_styles_with_preserved_labels(self, default_styles):
        assert set(self.EXPECTED_STYLES.keys()).issubset(set(default_styles.keys()))
        for style_id, label in self.EXPECTED_STYLES.items():
            assert default_styles[style_id]["label"] == label

    def test_default_styles_are_ascii_safe_and_well_formed(self, default_styles):
        import narrate
        from server import STYLE_ID_RE

        raw = narrate.STYLES_DEFAULTS.read_text(encoding="utf-8")
        assert all(ord(ch) < 128 for ch in raw), "defaults JSON should stay ASCII-safe"

        labels = []
        prompts = []
        for style_id, entry in default_styles.items():
            assert STYLE_ID_RE.match(style_id), f"Invalid style ID: {style_id!r}"
            assert isinstance(entry, dict), f"Style '{style_id}' should be a dict"
            label = entry.get("label")
            prompt = entry.get("prompt")
            assert isinstance(label, str) and label.strip() == label and label
            assert isinstance(prompt, str) and len(prompt.strip()) > 10
            assert prompt == prompt.strip()
            assert "\n" not in prompt and "\r" not in prompt
            assert "  " not in prompt
            labels.append(label)
            prompts.append(prompt)

        assert len(set(labels)) == len(labels), "Style labels should be unique"
        assert len(set(prompts)) == len(prompts), "Style prompts should be unique"

    def test_style_prompt_resolves_known_style(self, default_styles):
        from narrate import style_prompt
        for style_id, entry in default_styles.items():
            assert style_prompt(style_id) == entry["prompt"]

    @pytest.mark.parametrize("style_id", ["__definitely_not_a_real_style__", "", None])
    def test_style_prompt_and_system_prompt_fall_back_for_unknown(self, default_styles, style_id):
        import narrate
        default_pp = default_styles["pair_programmer"]["prompt"]
        assert narrate.FALLBACK_STYLE_PROMPT == default_pp
        assert narrate.style_prompt(style_id) == default_pp
        assert narrate.build_system_prompt(style_id) == default_pp + narrate.AUDIO_CLARITY_RULES

    def test_custom_user_styles_override_defaults_and_fallbacks(self, tmp_path, monkeypatch):
        import json
        import narrate

        custom_file = tmp_path / "narrator_styles.json"
        custom_styles = {
            "pair_programmer": {"label": "Custom Pair", "prompt": "Custom fallback voice."},
            "custom_coach": {"label": "Coach", "prompt": "Encouraging coding coach."},
            "empty_prompt": {"label": "Broken", "prompt": ""},
            "non_dict_entry": "just a string",
        }
        custom_file.write_text(json.dumps(custom_styles))
        monkeypatch.setattr(narrate, "STYLES_FILE", custom_file)

        assert narrate.read_styles() == custom_styles
        assert narrate.style_prompt("custom_coach") == "Encouraging coding coach."
        assert narrate.style_prompt("pair_programmer") == "Custom fallback voice."
        assert narrate.style_prompt("empty_prompt") == "Custom fallback voice."
        assert narrate.style_prompt("non_dict_entry") == "Custom fallback voice."
        assert narrate.style_prompt("unknown") == "Custom fallback voice."
        assert narrate.build_system_prompt("custom_coach") == (
            "Encouraging coding coach." + narrate.AUDIO_CLARITY_RULES
        )
        assert narrate.build_system_prompt("non_dict_entry") == (
            "Custom fallback voice." + narrate.AUDIO_CLARITY_RULES
        )

    @pytest.mark.parametrize("payload", ["{not valid json", "[]", "null", '"just text"', "42"])
    def test_invalid_or_non_dict_user_styles_fall_back_to_defaults(self, tmp_path, monkeypatch, payload):
        import narrate

        bad_file = tmp_path / "bad_styles.json"
        bad_file.write_text(payload)
        monkeypatch.setattr(narrate, "STYLES_FILE", bad_file)

        styles = narrate.read_styles()
        assert set(self.EXPECTED_STYLES.keys()).issubset(set(styles.keys()))
        assert narrate.style_prompt("sports") == styles["sports"]["prompt"]

    def test_missing_style_files_fall_back_to_builtin_prompt(self, tmp_path, monkeypatch):
        import narrate

        monkeypatch.setattr(narrate, "STYLES_FILE", tmp_path / "missing_user.json")
        monkeypatch.setattr(narrate, "STYLES_DEFAULTS", tmp_path / "missing_defaults.json")

        assert narrate.read_styles() == {}
        assert narrate.style_prompt("sports") == narrate.FALLBACK_STYLE_PROMPT
        assert narrate.build_system_prompt("sports") == (
            narrate.FALLBACK_STYLE_PROMPT + narrate.AUDIO_CLARITY_RULES
        )

    def test_shared_audio_rules_and_commentary_wrappers_are_compatible(self, default_styles):
        import narrate
        from engine import commentary

        for style_id in default_styles:
            raw_prompt = narrate.style_prompt(style_id)
            system_prompt = narrate.build_system_prompt(style_id)
            assert system_prompt == raw_prompt + narrate.AUDIO_CLARITY_RULES

            lower = raw_prompt.lower()
            # Live commentary wraps styles with SILENT or JSON field instructions.
            assert "respond only" not in lower, f"{style_id} conflicts with SILENT/JSON wrappers"
            assert "no other text" not in lower, f"{style_id} conflicts with SILENT/JSON wrappers"

            for combined in (False, True):
                live_prompt = commentary.instructions(raw_prompt, combined=combined)
                assert live_prompt.endswith("Preferred speaking style: " + raw_prompt)
                if combined:
                    assert '"commentary"' in live_prompt
                else:
                    assert "SILENT" in live_prompt

    def test_haiku_prompt_matches_single_sentence_tts_contract(self, default_styles):
        haiku = default_styles["haiku_poet"]["prompt"].lower()
        assert "5-7-5" in haiku
        assert "comma" in haiku
        assert "preamble" in haiku

    def test_call_provider_sends_combined_system_prompt_and_brief_prefix(self, default_styles):
        import narrate

        with patch.object(narrate, "_dispatch", return_value="Ready.") as dispatch:
            result = narrate.call_provider("openai", "model", "key", "Edited app.ts", "haiku_poet")
        assert result == "Ready."
        provider, model, api_key, system_prompt, user_prompt = dispatch.call_args.args
        assert (provider, model, api_key) == ("openai", "model", "key")
        assert system_prompt == default_styles["haiku_poet"]["prompt"] + narrate.AUDIO_CLARITY_RULES
        assert user_prompt == narrate.PROMPT_PREFIX + "Edited app.ts"

    def test_call_provider_falls_back_cleanly_for_unknown_style(self, default_styles):
        import narrate

        with patch.object(narrate, "_dispatch", return_value="All set.") as dispatch:
            result = narrate.call_provider("openai", "model", "key", "Edited app.ts", "no_such_style")
        assert result == "All set."
        _, _, _, system_prompt, user_prompt = dispatch.call_args.args
        assert system_prompt == default_styles["pair_programmer"]["prompt"] + narrate.AUDIO_CLARITY_RULES
        assert user_prompt == narrate.PROMPT_PREFIX + "Edited app.ts"


class TestBuildContext:
    """build_context() extracts narration-relevant context from event JSON."""

    def test_codex_turn_completion_is_not_task_completion(self):
        from narrate import build_context
        ctx = build_context({"soundbar_agent": "codex", "soundbar_event": "stop",
                             "last_assistant_message": "The first step is complete."})
        assert "finished this turn" in ctx
        assert "first step" in ctx
        assert "Task finished" not in ctx

    def test_codex_command_and_search_context(self):
        from narrate import build_context
        data = {"soundbar_agent": "codex", "soundbar_event": "test", "tool_name": "Bash",
                "tool_input": {"command": "uv run pytest -q"},
                "tool_response": {"exitCode": 0, "stdout": "All passed"}}
        ctx = build_context(data)
        assert "ran tests" in ctx and "All passed" in ctx
        data.update(soundbar_event="search", soundbar_no_matches=True)
        assert "normal search result" in build_context(data)
        data.update(soundbar_event="bash", soundbar_no_matches=False)
        data["tool_response"]["exitCode"] = None
        assert "Exit code None" not in build_context(data)

    def test_codex_lifecycle_and_tools_have_useful_context(self):
        from narrate import build_context
        cases = {
            "pre_compact": "preparing", "interrupt": "interrupted", "session_end": "closed",
            "plan": "planning", "read": "inspecting", "tool": "using",
        }
        for event, word in cases.items():
            ctx = build_context({"soundbar_agent": "codex", "soundbar_event": event,
                                 "tool_name": "mcp__docs__read_page", "tool_input": {"path": "src/app.py"}})
            assert word in ctx

    def test_session_start(self):
        from narrate import build_context
        ctx = build_context({"hook_event_name": "SessionStart"})
        assert "session" in ctx.lower() or "started" in ctx.lower()

    def test_edit_tool(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "/home/user/src/components/App.tsx"},
        })
        assert "Editing" in ctx
        assert "App.tsx" in ctx

    def test_write_tool(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": "/home/user/README.md"},
        })
        assert "Writing" in ctx

    def test_bash_tool_with_description(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "npm test", "description": "Run the test suite"},
        })
        assert "Run the test suite" in ctx

    def test_bash_tool_without_description(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        })
        assert "git status" in ctx

    def test_grep_tool(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Grep",
            "tool_input": {"pattern": "TODO"},
        })
        assert "TODO" in ctx

    def test_read_tool(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": "/project/src/main.py"},
        })
        assert "Reading" in ctx
        assert "main.py" in ctx

    def test_stop_event(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "Stop",
            "stop_reason": "end_turn",
        })
        assert "finished" in ctx.lower() or "done" in ctx.lower() or "end_turn" in ctx

    def test_error_event(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "StopFailure",
            "error_message": "Rate limit exceeded",
        })
        assert "error" in ctx.lower() or "Rate limit" in ctx

    def test_subagent_start(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "SubagentStart",
            "agent_type": "research",
        })
        assert "agent" in ctx.lower() or "spawned" in ctx.lower()

    def test_subagent_stop(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "SubagentStop",
            "agent_type": "research",
        })
        assert "returned" in ctx.lower() or "agent" in ctx.lower()

    def test_compact_event(self):
        from narrate import build_context
        ctx = build_context({"hook_event_name": "PostCompact"})
        assert "compact" in ctx.lower()

    def test_permission_event(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
        })
        assert "permission" in ctx.lower() or "Bash" in ctx

    def test_unknown_tool(self):
        from narrate import build_context
        ctx = build_context({
            "hook_event_name": "PreToolUse",
            "tool_name": "CustomTool",
            "tool_input": {},
        })
        assert "CustomTool" in ctx

    def test_empty_event(self):
        from narrate import build_context
        ctx = build_context({})
        assert ctx == ""


class TestCheckKokoro:
    """check_kokoro() returns correctly typed results."""

    def test_returns_dict_with_ok_and_message(self):
        from narrate import check_kokoro
        result = check_kokoro()
        assert isinstance(result, dict)
        assert "ok" in result
        assert "message" in result
        assert isinstance(result["ok"], bool)
        assert isinstance(result["message"], str)


class TestKokoroPaths:
    """Kokoro paths are under ~/.code-gossip/."""

    def test_kokoro_sock_path(self):
        from narrate import KOKORO_SOCK
        assert str(KOKORO_SOCK).endswith("code-gossip/state/kokoro.sock")
        assert KOKORO_SOCK.parent == SOUNDBAR_DIR / "state"

    def test_kokoro_venv_path(self):
        from narrate import KOKORO_VENV
        assert "code-gossip/state/.venv" in str(KOKORO_VENV)
