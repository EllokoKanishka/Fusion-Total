from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fusion_reader_v2 import (
    ConversationCore,
    NullChatProvider,
    OpenClawChatProvider,
    SelectableChatProvider,
)
from fusion_reader_v2.config import ConfigurationError, create_settings
from fusion_reader_v2.web.context import WebContext
from scripts import setup_fusion_openai_dialogue
from tests.helpers import close_test_app, test_app


class OpenAIProviderTests(unittest.TestCase):
    def test_usage_reports_openai_quota_windows_and_the_last_registered_tokens(self) -> None:
        provider = OpenClawChatProvider(command="/test/openclaw")
        chat = {
            "result": {
                "payloads": [{"text": "OK"}],
                "meta": {"agentMeta": {"usage": {"total": 170, "cacheRead": 120, "private": 10}}},
            }
        }
        snapshot = {
            "usage": {
                "providers": [
                    {"provider": "anthropic", "windows": [{"label": "5h", "usedPercent": 20}]},
                    {
                        "provider": "openai",
                        "accountEmail": "belongs-in-provider-only@example.org",
                        "windows": [
                            {"label": "5h", "usedPercent": 42, "resetAt": 1795502068000},
                            {"label": "Week", "usedPercent": 95.5},
                            {"label": "other", "usedPercent": 6},
                            {"label": "5h", "usedPercent": True},
                        ],
                    },
                ]
            }
        }
        with mock.patch.object(provider, "available", return_value=True), mock.patch(
            "fusion_reader_v2.conversation.run_owned",
            side_effect=[
                subprocess.CompletedProcess([], 0, json.dumps(chat), ""),
                subprocess.CompletedProcess([], 0, json.dumps(snapshot), ""),
            ],
        ) as run:
            self.assertTrue(provider.chat([{"role": "user", "content": "Hola"}]).ok)
            self.assertEqual(
                provider.usage_status(),
                {
                    "ok": True,
                    "windows": [
                        {"label": "5 horas", "remaining_percent": 58, "reset_at": 1795502068000},
                        {"label": "Semanal", "remaining_percent": 4.5, "reset_at": None},
                    ],
                    "last_call": {"total": 170, "cacheRead": 120},
                },
            )
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ["/test/openclaw", "status", "--usage", "--agent", "fusion-dialogue"])

    def test_openclaw_provider_uses_isolated_agent_and_parses_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / "openclaw"
            command.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            prompt_seen = ""

            def fake_run(cmd, **kwargs):
                nonlocal prompt_seen
                prompt_path = Path(cmd[cmd.index("--message-file") + 1])
                prompt_seen = prompt_path.read_text(encoding="utf-8")
                payload = {
                    "result": {
                        "payloads": [{"text": "Respuesta desde OpenAI."}],
                        "meta": {"agentMeta": {"model": "gpt-5.6-sol"}},
                    }
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

            provider = OpenClawChatProvider(
                command=str(command),
                agent="fusion-dialogue",
                default_model="openai/gpt-5.6-sol",
                environment={"PATH": ""},
            )
            with mock.patch("fusion_reader_v2.conversation.run_owned", side_effect=fake_run) as run:
                result = provider.chat(
                    [{"role": "system", "content": "Sos Lucy."}, {"role": "user", "content": "Hola"}],
                    think=True,
                )

            self.assertTrue(result.ok, result.detail)
            self.assertEqual(result.answer, "Respuesta desde OpenAI.")
            self.assertEqual(result.model, "gpt-5.6-sol")
            command_line = run.call_args.args[0]
            self.assertNotIn("--local", command_line)
            self.assertNotIn("--deliver", command_line)
            self.assertEqual(command_line[command_line.index("--agent") + 1], "fusion-dialogue")
            session_id = command_line[command_line.index("--session-id") + 1]
            self.assertRegex(session_id, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
            self.assertEqual(command_line[command_line.index("--model") + 1], "openai/gpt-5.6-sol")
            self.assertIn("No uses herramientas", prompt_seen)
            self.assertIn("<SYSTEM>\nSos Lucy.\n</SYSTEM>", prompt_seen)
            self.assertIn("<USER>\nHola\n</USER>", prompt_seen)

    def test_openclaw_provider_uses_stateless_infer_with_isolated_auth_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = root / "openclaw"
            command.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            agent_dir = root / "agents" / "fusion-dialogue" / "agent"
            agent_dir.mkdir(parents=True)

            def fake_run(cmd, **kwargs):
                payload = {
                    "ok": True,
                    "capability": "model.run",
                    "transport": "local",
                    "provider": "openai",
                    "model": "gpt-5.6-sol",
                    "attempts": [],
                    "outputs": [{"text": "Respuesta rápida."}],
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

            provider = OpenClawChatProvider(
                command=str(command),
                agent="fusion-dialogue",
                default_model="openai/gpt-5.6-sol",
                environment={"PATH": ""},
                execution_mode="infer",
                agent_dir=str(agent_dir),
            )
            with mock.patch("fusion_reader_v2.conversation.run_owned", side_effect=fake_run) as run:
                result = provider.chat(
                    [
                        {"role": "system", "content": "Sos Lucy."},
                        {"role": "user", "content": "Respondé rápido"},
                    ]
                )

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.answer, "Respuesta rápida.")
        self.assertEqual(result.model, "gpt-5.6-sol")
        command_line = run.call_args.args[0]
        self.assertEqual(command_line[1:4], ["infer", "model", "run"])
        self.assertEqual(command_line[command_line.index("--agent") + 1], "fusion-dialogue")
        self.assertNotIn("--session-id", command_line)
        self.assertIn("<USER>\nRespondé rápido\n</USER>", command_line[command_line.index("--prompt") + 1])
        self.assertEqual(run.call_args.kwargs["env"]["OPENCLAW_AGENT_DIR"], str(agent_dir))
        health = provider.health()
        self.assertEqual(health["execution_mode"], "infer")
        self.assertEqual(health["session_mode"], "stateless")
        self.assertEqual(health["prompt_transport"], "argv")

    def test_openclaw_provider_uses_a_fresh_session_for_each_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / "openclaw"
            command.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            session_ids: list[str] = []

            def fake_run(cmd, **kwargs):
                del kwargs
                session_ids.append(cmd[cmd.index("--session-id") + 1])
                payload = {"result": {"payloads": [{"text": "OK"}]}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

            provider = OpenClawChatProvider(
                command=str(command),
                agent="fusion-dialogue",
                default_model="openai/gpt-5.6-sol",
                environment={"PATH": ""},
            )
            with mock.patch("fusion_reader_v2.conversation.run_owned", side_effect=fake_run):
                first = provider.chat([{"role": "user", "content": "Uno"}])
                second = provider.chat(
                    [
                        {"role": "user", "content": "Uno"},
                        {"role": "assistant", "content": "OK"},
                        {"role": "user", "content": "Dos"},
                    ]
                )

        self.assertTrue(first.ok, first.detail)
        self.assertTrue(second.ok, second.detail)
        self.assertEqual(len(session_ids), 2)
        self.assertNotEqual(session_ids[0], session_ids[1])

    def test_openclaw_structured_chat_serializes_the_schema_and_stays_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / "openclaw"
            command.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            prompt_seen = ""

            def fake_run(cmd, **kwargs):
                del kwargs
                nonlocal prompt_seen
                prompt_path = Path(cmd[cmd.index("--message-file") + 1])
                prompt_seen = prompt_path.read_text(encoding="utf-8")
                payload = {"result": {"payloads": [{"text": '{"kind":"noop"}'}]}}
                return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

            provider = OpenClawChatProvider(command=str(command), environment={"PATH": ""})
            schema = {
                "type": "object",
                "properties": {"kind": {"type": "string", "enum": ["noop"]}},
                "required": ["kind"],
                "additionalProperties": False,
            }
            with mock.patch("fusion_reader_v2.conversation.run_owned", side_effect=fake_run):
                result = provider.chat_structured(
                    [{"role": "user", "content": "clasificá"}],
                    schema=schema,
                    think=False,
                    keep_alive="10m",
                )

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.answer, '{"kind":"noop"}')
        self.assertIn('"additionalProperties":false', prompt_seen)
        self.assertIn("no uses Markdown", prompt_seen)

    def test_openclaw_provider_parses_new_root_payload_format(self) -> None:
        payload = {
            "payloads": [{"text": "Respuesta desde OpenClaw nuevo."}],
            "meta": {"agentMeta": {"model": "gpt-5.6-sol"}},
            "stopReason": "stop",
        }

        answer, model, detail = OpenClawChatProvider._extract_answer(json.dumps(payload))

        self.assertEqual(answer, "Respuesta desde OpenClaw nuevo.")
        self.assertEqual(model, "gpt-5.6-sol")
        self.assertEqual(detail, "")

    def test_openclaw_provider_ignores_cli_diagnostics_around_json(self) -> None:
        payload = {"result": {"payloads": [{"text": '{"kind":"noop"}'}]}}
        raw = f"[plugins] optional plugin unavailable\n{json.dumps(payload)}\nopenclaw finished\n"

        answer, model, detail = OpenClawChatProvider._extract_answer(raw)

        self.assertEqual(answer, '{"kind":"noop"}')
        self.assertEqual(model, "")
        self.assertEqual(detail, "")

    def test_openclaw_provider_uses_stderr_json_when_stdout_is_only_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / "openclaw"
            command.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            payload = {"result": {"payloads": [{"text": '{"kind":"noop"}'}]}}
            completed = subprocess.CompletedProcess(
                [str(command)],
                0,
                "[plugins] optional plugin unavailable",
                json.dumps(payload),
            )
            provider = OpenClawChatProvider(command=str(command), environment={"PATH": ""})

            with mock.patch("fusion_reader_v2.conversation.run_owned", return_value=completed):
                result = provider.chat([{"role": "user", "content": "clasificá"}])

        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.answer, '{"kind":"noop"}')

    def test_openclaw_provider_reports_infer_error_without_fallback(self) -> None:
        payload = {
            "ok": False,
            "capability": "model.run",
            "model": "gpt-5.6-sol",
            "error": {"message": "auth failed"},
            "outputs": [],
        }

        answer, model, detail = OpenClawChatProvider._extract_answer(json.dumps(payload))

        self.assertEqual(answer, "")
        self.assertEqual(model, "gpt-5.6-sol")
        self.assertEqual(detail, "openclaw_infer_error")

    def test_cli_auth_config_and_schema_errors_are_reported_without_secret_output(self) -> None:
        cases = [
            ("OAuth token refresh failed (HTTP 401; code=refresh_token_reused)", "openclaw_auth_required"),
            ("OpenClaw config is invalid", "openclaw_config_invalid"),
            ("database uses newer schema version 15", "openclaw_version_mismatch"),
            ("A Gateway is running for this state directory", "openclaw_runtime_conflict"),
            ("rate limit 429", "openclaw_rate_limit"),
            ("fetch failed: ECONNRESET", "openclaw_network_error"),
        ]
        for message, detail in cases:
            with self.subTest(detail=detail):
                envelope = {"ok": False, "error": {"type": "cli_error", "message": message}}
                for raw in (json.dumps(envelope), "[warning]\n" + json.dumps(envelope), message):
                    self.assertEqual(OpenClawChatProvider._extract_answer(raw)[2], detail)

    def test_agent_stop_error_preserves_subscription_rate_limit(self) -> None:
        for message in (
            "You've reached your Codex subscription usage limit.",
            "Provider openai is in cooldown (rate_limit)",
        ):
            with self.subTest(message=message):
                envelope = {"result": {"stopReason": "error", "payloads": [], "error": {"message": message}}}
                self.assertEqual(OpenClawChatProvider._extract_answer(json.dumps(envelope))[2], "openclaw_rate_limit")

    def test_health_tracks_failure_and_recovers_on_success_without_local_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            command = Path(tmp) / "openclaw"
            command.touch()
            provider = OpenClawChatProvider(command=str(command))
            failed = subprocess.CompletedProcess(
                [], 1, json.dumps({"ok": False, "error": {"message": "refresh_token_reused"}}), ""
            )
            succeeded = subprocess.CompletedProcess([], 0, json.dumps({"payloads": [{"text": "OK"}]}), "")
            with mock.patch("fusion_reader_v2.conversation.run_owned", side_effect=[failed, succeeded]) as run:
                self.assertFalse(provider.chat([{"role": "user", "content": "Test"}]).ok)
                self.assertFalse(provider.health()["ok"])
                self.assertEqual(provider.health()["detail"], "openclaw_auth_required")
                self.assertTrue(provider.chat([{"role": "user", "content": "Test"}]).ok)
                self.assertTrue(provider.health()["connection_verified"])
                self.assertEqual(run.call_count, 2)

    def test_binary_resolution_prefers_maintained_install_and_respects_override(self) -> None:
        from fusion_reader_v2.config import resolve_openclaw_command

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = home / ".openclaw/bin/openclaw"
            current = home / ".npm-global/bin/openclaw"
            for path in (old, current):
                path.parent.mkdir(parents=True)
                path.touch()
            env = {"HOME": tmp, "PATH": str(old.parent)}
            self.assertEqual(resolve_openclaw_command(env), str(current))
            self.assertEqual(create_settings(environ=env).providers.openclaw_command, str(current))
            self.assertEqual(
                resolve_openclaw_command({**env, "FUSION_READER_OPENCLAW_BIN": "/custom/openclaw"}), "/custom/openclaw"
            )

    def test_openclaw_provider_rejects_unknown_execution_mode(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid_openclaw_execution_mode"):
            OpenClawChatProvider(execution_mode="automatic")

    def test_openclaw_provider_reports_disabled_health(self) -> None:
        provider = OpenClawChatProvider(command="openclaw", enabled=False)

        health = provider.health()

        self.assertFalse(health["ok"])
        self.assertEqual(health["detail"], "disabled")
        self.assertEqual(health["session_mode"], "fresh_per_turn")

    def test_openclaw_provider_reports_agent_error_stop_reason(self) -> None:
        payload = {
            "result": {
                "payloads": [{"text": "No debe devolverse"}],
                "stopReason": "error",
            }
        }

        answer, model, detail = OpenClawChatProvider._extract_answer(json.dumps(payload))

        self.assertEqual(answer, "")
        self.assertEqual(model, "")
        self.assertEqual(detail, "openclaw_agent_error")

    def test_openclaw_provider_rejects_invalid_or_empty_responses(self) -> None:
        cases = [
            ("not-json", "openclaw_invalid_json"),
            (json.dumps([]), "openclaw_invalid_json"),
            (json.dumps({"payloads": []}), "empty_answer"),
        ]

        for raw, expected_detail in cases:
            with self.subTest(expected_detail=expected_detail, raw=raw):
                answer, model, detail = OpenClawChatProvider._extract_answer(raw)
                self.assertEqual(answer, "")
                self.assertEqual(model, "")
                self.assertEqual(detail, expected_detail)

    def test_openclaw_provider_fails_closed_when_agent_is_not_isolated(self) -> None:
        provider = OpenClawChatProvider(command="openclaw", agent="main")
        self.assertFalse(provider.available())
        self.assertEqual(provider.chat([{"role": "user", "content": "Hola"}]).detail, "openclaw_unavailable")

    def test_selectable_provider_switches_without_leaking_local_model_override(self) -> None:
        local = NullChatProvider("local")
        cloud = NullChatProvider("cloud")
        cloud.default_model = "openai/gpt-5.6-sol"
        provider = SelectableChatProvider({"local": local, "openai": cloud})

        local_result = provider.chat([{"role": "user", "content": "uno"}], model="qwen3:14b-q8_0")
        provider.select("openai")
        cloud_result = provider.chat([{"role": "user", "content": "dos"}], model="qwen3:14b-q8_0")

        self.assertEqual(local_result.answer, "local")
        self.assertEqual(cloud_result.answer, "cloud")
        self.assertEqual(local.calls[-1][1], "qwen3:14b-q8_0")
        self.assertEqual(cloud.calls[-1][1], "")
        with self.assertRaises(ValueError):
            provider.select("unknown")

    def test_settings_default_local_and_require_isolated_agent(self) -> None:
        settings = create_settings(environ={})
        self.assertEqual(settings.providers.chat_provider, "local")
        self.assertEqual(settings.providers.openai_chat_agent, "fusion-dialogue")
        self.assertEqual(settings.providers.openai_chat_execution_mode, "agent")
        self.assertEqual(settings.providers.openai_chat_agent_dir.name, "agent")
        self.assertEqual(settings.providers.openai_chat_agent_dir.parent.name, "fusion-dialogue")
        with self.assertRaises(ConfigurationError):
            create_settings(environ={"FUSION_READER_OPENAI_CHAT_AGENT": "main"})
        with self.assertRaises(ConfigurationError):
            create_settings(environ={"FUSION_READER_CHAT_PROVIDER": "unknown"})
        with self.assertRaises(ConfigurationError):
            create_settings(environ={"FUSION_READER_OPENAI_EXECUTION_MODE": "automatic"})
        with self.assertRaises(ConfigurationError):
            create_settings(environ={"FUSION_READER_OPENAI_CHAT_AGENT_DIR": "/tmp/main/agent"})

    def test_facade_switches_dialogue_provider_and_media_stays_local(self) -> None:
        local = NullChatProvider("local")
        cloud = NullChatProvider("cloud")
        provider = SelectableChatProvider({"local": local, "openai": cloud})
        app = test_app()
        app.conversation = ConversationCore(provider)
        app._dialogue_service.conversation = app.conversation
        changed = app.set_chat_provider("openai")
        self.assertTrue(changed["ok"])
        self.assertEqual(changed["id"], "openai")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = create_settings(
                repository_root=Path.cwd(),
                environ={
                    "HOME": str(root),
                    "FUSION_READER_RUNTIME_ROOT": str(root / "runtime"),
                    "FUSION_READER_LIBRARY_ROOT": str(root / "library"),
                    "FUSION_READER_DOWNLOADS_ROOT": str(root / "downloads"),
                },
            )
            context = WebContext(app=app, settings=settings, runtime_info={})
            self.assertIs(context.media.chat, local)

    def test_selected_provider_persists_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_provider = SelectableChatProvider(
                {"local": NullChatProvider("local"), "openai": NullChatProvider("cloud")}
            )
            first = test_app(
                root=root,
                conversation=ConversationCore(first_provider),
                register_cleanup=False,
            )
            try:
                self.assertTrue(first.set_chat_provider("openai")["ok"])
            finally:
                close_test_app(first)

            second_provider = SelectableChatProvider(
                {"local": NullChatProvider("local"), "openai": NullChatProvider("cloud")}
            )
            second = test_app(
                root=root,
                conversation=ConversationCore(second_provider),
                register_cleanup=False,
            )
            try:
                self.assertEqual(second.chat_provider_status()["id"], "openai")
            finally:
                close_test_app(second)

    def test_setup_restricts_only_fusion_dialogue_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "openclaw.json"
            original = {
                "gateway": {"port": 1234},
                "agents": {
                    "list": [
                        {"id": "main", "model": "local/model", "tools": {"profile": "full"}},
                        {"id": "fusion-research", "tools": {"allow": ["web_search"]}},
                        {"id": "fusion-dialogue", "model": "openai/gpt-5.6-sol"},
                    ]
                },
            }
            config.write_text(json.dumps(original), encoding="utf-8")

            backup = setup_fusion_openai_dialogue.restrict_agent(config)
            updated = json.loads(config.read_text(encoding="utf-8"))

            self.assertTrue(backup.is_file())
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), original)
            self.assertEqual(updated["gateway"], original["gateway"])
            self.assertEqual(updated["agents"]["list"][0], original["agents"]["list"][0])
            self.assertEqual(updated["agents"]["list"][1], original["agents"]["list"][1])
            dialogue = updated["agents"]["list"][2]
            self.assertEqual(dialogue["tools"]["profile"], "minimal")
            self.assertIn("exec", dialogue["tools"]["deny"])

    def test_setup_supports_current_agent_entries_without_touching_other_agents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "openclaw.json"
            original = {
                "gateway": {"port": 18789},
                "agents": {
                    "entries": {
                        "main": {"model": "local/model"},
                        "fusion-dialogue": {"model": "openai/gpt-5.6-sol"},
                    }
                },
            }
            config.write_text(json.dumps(original))
            backup = setup_fusion_openai_dialogue.restrict_agent(config)
            updated = json.loads(config.read_text())
            self.assertEqual(json.loads(backup.read_text()), original)
            self.assertEqual(updated["gateway"], original["gateway"])
            self.assertEqual(updated["agents"]["entries"]["main"], original["agents"]["entries"]["main"])
            self.assertEqual(updated["agents"]["entries"]["fusion-dialogue"]["tools"]["profile"], "minimal")

    def test_local_openclaw_provider_respects_resource_guard_scope_and_prefix(self) -> None:
        from contextlib import contextmanager
        from fusion_reader_v2.composition import create_providers
        from fusion_reader_v2.resources import ResourceController, dedicated_settings

        provider = OpenClawChatProvider(
            command="/test/openclaw",
            default_model="ollama-fusion/gemma4:26b-a4b-it-q4_K_M",
            cloud=False,
            base_url="http://127.0.0.1:11435",
            context_length=8192,
        )
        self.assertEqual(provider._resolve_model(""), "ollama-fusion/gemma4:26b-a4b-it-q4_K_M")
        self.assertEqual(provider._resolve_model("qwen3:14b-q8_0"), "ollama-fusion/qwen3:14b-q8_0")
        self.assertEqual(provider.input_character_budget(1024), 2 * (8192 - 1024 - 256))

        provider.availability_guard = lambda: False
        with mock.patch("fusion_reader_v2.conversation.run_owned") as run:
            blocked = provider.chat([{"role": "user", "content": "Hola"}])
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.detail, "dedicated_ollama_unavailable")
        self.assertFalse(provider.health()["ok"])
        run.assert_not_called()

        scoped_models: list[tuple[str, float]] = []

        @contextmanager
        def fake_scope(model_name: str, timeout: float):
            scoped_models.append((model_name, timeout))
            yield

        provider.availability_guard = lambda: True
        provider.resource_scope = fake_scope
        payload = {"result": {"payloads": [{"text": "Respuesta local vía OpenClaw."}], "meta": {"agentMeta": {"model": "gemma4:26b-a4b-it-q4_K_M"}}}}
        with mock.patch.object(provider, "available", return_value=True), mock.patch(
            "fusion_reader_v2.conversation.run_owned",
            return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
        ) as run:
            ok_res = provider.chat([{"role": "user", "content": "Hola"}])
        self.assertTrue(ok_res.ok)
        self.assertEqual(scoped_models, [("gemma4:26b-a4b-it-q4_K_M", 180.0)])
        self.assertIn("gemma4:26b-a4b-it-q4_K_M", provider.used_models)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "ollama-fusion/gemma4:26b-a4b-it-q4_K_M")

        with tempfile.TemporaryDirectory() as tmp:
            settings = dedicated_settings(
                create_settings(
                    repository_root=Path.cwd(),
                    environ={"HOME": tmp, "FUSION_READER_RUNTIME_ROOT": f"{tmp}/runtime"},
                )
            )
            bundle = create_providers(settings)
            app = test_app(root=Path(tmp), conversation=bundle.conversation, register_cleanup=False)
            try:
                daemon = type("DummyDaemon", (), {"ready": lambda self: False})()
                ResourceController(settings, daemon).bind(app)
                for pid in ("local", "deepseek", "gemma", "lfm", "inkling"):
                    bound = app.conversation.provider.providers[pid]
                    self.assertEqual(bound.base_url, "http://127.0.0.1:11435")
                    self.assertFalse(bound.availability_guard())
                self.assertTrue(app.conversation.provider.providers["openai"].cloud)
            finally:
                close_test_app(app)


if __name__ == "__main__":
    unittest.main()
