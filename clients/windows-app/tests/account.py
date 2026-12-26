"""Exercise the packaged account bridge without a real session or network."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if sys.platform == "win32":
    sys.path.insert(0, str(Path(sys.executable).parents[2]))
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.modules["native"] = Mock()
import bridge  # noqa: E402


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(bridge.sp, "CREATE_NO_WINDOW", 0, create=True))

    @patch.object(bridge, "saved_key", side_effect=AssertionError("unexpected key lookup"))
    def test_official_rejects_overrides_before_key_access(self, _):
        with patch.dict(os.environ, STARDIVE_EDITION="official"):
            for provider in (
                "ollama",
                "ark",
                "deepseek",
                "bailian",
                "openai",
                "anthropic",
                "gemini",
                "openrouter",
                "openai-compatible",
                "invalid",
            ):
                with self.assertRaisesRegex(bridge.Failure, "锐识账号"):
                    bridge.task_service(provider, {"edition": "opensource", "ollamaModel": "sample"})
            for op in (
                "ark_status",
                "deepseek_save",
                "ark_verify",
                "deepseek_remove",
                "bailian_status",
                "openai_save",
                "anthropic_verify",
                "gemini_remove",
                "openrouter_status",
                "openai-compatible_verify",
            ):
                with self.assertRaisesRegex(bridge.Failure, "不支持"):
                    bridge.run(dict(op=op, edition="opensource"))

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_no_implicit_fallback(self, _):
        with patch.object(bridge, "saved_key", return_value=None):
            for provider in (
                "ark",
                "deepseek",
                "bailian",
                "openai",
                "anthropic",
                "gemini",
                "openrouter",
                "invalid",
                None,
            ):
                with self.assertRaises(bridge.Failure):
                    bridge.task_service(provider, {"key": "synthetic"})
            # openai-compatible allows missing key, but requires both model ID and Base URL.
            with self.assertRaisesRegex(bridge.Failure, "模型 ID"):
                bridge.task_service("openai-compatible", {"baseUrl": "http://127.0.0.1:8000/v1"})
            with self.assertRaisesRegex(bridge.Failure, "接口地址"):
                bridge.task_service("openai-compatible", {"model": "qwen3-vl"})
        for model in ("", "https://not-a-model.invalid", "abc:cloud", "abc:4b-cloud", "one\ntwo", [], None):
            with self.assertRaisesRegex(bridge.Failure, "Ollama"):
                bridge.task_service("ollama", {"ollamaModel": model})
        for bad_model in ("bad model", "line1\nline2", "x" * 129, 123):
            with self.assertRaisesRegex(bridge.Failure, "模型 ID"):
                bridge.check_model_id("openai", bad_model)
        for bad_url in (
            "http://remote.example.test/v1",
            "https://user:pass@example.com/v1",
            "ftp://example.test/v1",
            "https://example.test/v1\nfoo",
            "https://example.test/v1 bad",
        ):
            with self.assertRaisesRegex(bridge.Failure, "接口地址"):
                bridge.check_custom_base_url("openai", bad_url)

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_model_and_key_reach_only_the_selected_service(self, _):
        for provider, spec, key in (
            ("ollama", "ollama:sample:4b", None),
            ("ark", bridge.ARK_SEED, "ARK_API_KEY"),
            ("deepseek", bridge.DEEPSEEK_FLASH, "DEEPSEEK_API_KEY"),
        ):
            probe = "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
            self.assertFalse(bridge.verified(probe + bridge.RECIPIENT, provider))
            result = SimpleNamespace(returncode=0, stdout=(probe + bridge.RECIPIENTS[provider]).encode())
            service, client = Mock(), Mock()
            service.poll.return_value = None
            client.poll.return_value = client.wait.return_value = 0
            client.stdout = [b"SD verified\n", b"SD terminal done\n"]
            with (
                tempfile.TemporaryDirectory() as home,
                patch.dict(
                    os.environ,
                    HOME=home,
                    USERPROFILE=home,
                    STARDIVE_ISLAND_INPUT="1",
                    STARDIVE_DESKTOP_UI="1",
                    clear=True,
                ),
                patch.object(bridge, "allowed_account", side_effect=AssertionError("unexpected account lookup")),
                patch.object(bridge, "saved_key", return_value="synthetic") as saved,
                patch.object(bridge, "screens", return_value=[dict(key="1,0,0,10,10", label="fixture", pointer=True)]),
                patch.object(bridge.threading, "Thread"),
                patch.object(bridge.threading, "Timer"),
                patch.object(bridge.socket, "socket") as sock,
                patch.object(bridge.socket, "create_connection"),
                patch.object(bridge.sp, "run", return_value=result) as probe_call,
                patch.object(bridge.sp, "Popen", side_effect=[service, client]) as spawn,
                patch.object(bridge, "emit"),
            ):
                sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
                bridge.run(
                    dict(
                        op="task",
                        scope="screen",
                        target="pointer",
                        text="Sample",
                        mode="drive",
                        tolerance="standard",
                        pace=1,
                        provider=provider,
                        ollamaModel="sample:4b",
                    )
                )
                start, capture = spawn.call_args_list
                self.assertIn("--only-named-hosted", start.args[0])
                self.assertEqual(start.args[0][-4:], ["--stt", "off", "--provider", spec])
                self.assertNotIn("synthetic", str((start.args, capture, probe_call.call_args)))
                if key:
                    saved.assert_called_once_with(provider)
                    self.assertEqual(start.kwargs["env"][key], "synthetic")
                else:
                    saved.assert_not_called()
                    self.assertEqual(start.kwargs["env"]["FREEFALL_OLLAMA_BASE_URL"], "http://localhost:11434/v1")
                client.stdin.write.assert_called_once_with(b"drive\tSample\n")

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_open_source_all_providers_custom_model_and_base_url(self, _):
        probe_head = "brain verified: it is the brain this launch started\nconnected, no screen sent\n"
        cases = [
            (
                "ollama",
                {"model": "qwen3-vl:8b", "baseUrl": "https://ollama.example.test/v1"},
                "ollama:qwen3-vl:8b",
                None,
                "FREEFALL_OLLAMA_BASE_URL",
                "https://ollama.example.test/v1",
                "hosted services the brain sends screen, text or audio to: the Ollama server at ollama.example.test (planner)",
            ),
            (
                "openai-compatible",
                {"model": "my-vlm", "baseUrl": "http://127.0.0.1:8000/v1"},
                "openai-compatible:my-vlm",
                None,
                "FREEFALL_OPENAI_COMPATIBLE_BASE_URL",
                "http://127.0.0.1:8000/v1",
                bridge.LOCAL_RECIPIENT,
            ),
            (
                "openai-compatible",
                {"model": "my-vlm", "baseUrl": "https://Gateway.Example.test/v1"},
                "openai-compatible:my-vlm",
                "OPENAI_COMPATIBLE_API_KEY",
                "FREEFALL_OPENAI_COMPATIBLE_BASE_URL",
                "https://Gateway.Example.test/v1",
                "hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at Gateway.Example.test (planner)",
            ),
            (
                "bailian",
                {"model": "qwen3-vl-max"},
                "bailian:qwen3-vl-max",
                "DASHSCOPE_API_KEY",
                None,
                None,
                bridge.BAILIAN_RECIPIENT,
            ),
            (
                "openai",
                {"model": "gpt-4o-mini", "baseUrl": "https://proxy.example.test/v1"},
                "openai:gpt-4o-mini",
                "OPENAI_API_KEY",
                "FREEFALL_OPENAI_BASE_URL",
                "https://proxy.example.test/v1",
                "hosted services the brain sends screen, text or audio to: OpenAI (proxy.example.test) (planner)",
            ),
            (
                "anthropic",
                {"model": "claude-sonnet-5", "baseUrl": "https://claude-proxy.example.test/v1"},
                "anthropic:claude-sonnet-5",
                "ANTHROPIC_API_KEY",
                "FREEFALL_ANTHROPIC_BASE_URL",
                "https://claude-proxy.example.test/v1",
                "hosted services the brain sends screen, text or audio to: Anthropic (claude-proxy.example.test) (planner)",
            ),
            (
                "gemini",
                {"model": "gemini-2.5-pro"},
                "gemini:gemini-2.5-pro",
                "GEMINI_API_KEY",
                None,
                None,
                bridge.GEMINI_RECIPIENT,
            ),
            (
                "openrouter",
                {"model": "anthropic/claude-haiku-5.5"},
                "openrouter:anthropic/claude-haiku-5.5",
                "OPENROUTER_API_KEY",
                None,
                None,
                "hosted services the brain sends screen, text or audio to: OpenRouter (Anthropic model) (planner)",
            ),
        ]
        for provider, extra_req, spec, key_env, url_env, expected_url, expected_line in cases:
            with self.subTest(provider=provider, extra_req=extra_req):
                result = SimpleNamespace(returncode=0, stdout=(probe_head + expected_line).encode())
                service, client = Mock(), Mock()
                service.poll.return_value = None
                client.poll.return_value = client.wait.return_value = 0
                client.stdout = [b"SD verified\n", b"SD terminal done\n"]
                with (
                    tempfile.TemporaryDirectory() as home,
                    patch.dict(
                        os.environ,
                        HOME=home,
                        USERPROFILE=home,
                        STARDIVE_ISLAND_INPUT="1",
                        STARDIVE_DESKTOP_UI="1",
                        FREEFALL_APP_BASE_URLS="stale-inherited",
                        clear=True,
                    ),
                    patch.object(bridge, "allowed_account", side_effect=AssertionError("unexpected account lookup")),
                    patch.object(bridge, "saved_key", return_value="synthetic" if key_env else None),
                    patch.object(
                        bridge, "screens", return_value=[dict(key="1,0,0,10,10", label="fixture", pointer=True)]
                    ),
                    patch.object(bridge.threading, "Thread"),
                    patch.object(bridge.threading, "Timer"),
                    patch.object(bridge.socket, "socket") as sock,
                    patch.object(bridge.socket, "create_connection"),
                    patch.object(bridge.sp, "run", return_value=result) as probe_call,
                    patch.object(bridge.sp, "Popen", side_effect=[service, client]) as spawn,
                    patch.object(bridge, "emit"),
                ):
                    sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
                    bridge.run(
                        dict(
                            op="task",
                            scope="screen",
                            target="pointer",
                            text="Sample",
                            mode="drive",
                            tolerance="standard",
                            pace=1,
                            provider=provider,
                            **extra_req,
                        )
                    )
                    start, capture = spawn.call_args_list
                    self.assertEqual(start.args[0][-4:], ["--stt", "off", "--provider", spec])
                    self.assertNotIn("synthetic", str((start.args, capture, probe_call.call_args)))
                    start_env = start.kwargs["env"]
                    if key_env:
                        self.assertEqual(start_env[key_env], "synthetic")
                    if url_env:
                        self.assertEqual(start_env[url_env], expected_url)
                        self.assertEqual(start_env["FREEFALL_APP_BASE_URLS"], provider)
                    else:
                        self.assertNotIn("FREEFALL_APP_BASE_URLS", start_env)
                    if provider == "bailian" and not url_env:
                        self.assertEqual(start_env["FREEFALL_BAILIAN_PLATFORM"], "qianwen")

    def test_expected_recipient_matches_routed_and_self_hosted_rules(self):
        self.assertEqual(
            bridge.expected_recipient("openrouter", spec="openrouter:google/gemini-3.1-flash-lite"),
            "hosted services the brain sends screen, text or audio to: OpenRouter (Google model) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient(
                "openrouter",
                spec="openrouter:anthropic/claude-haiku-5.5",
                base_url="https://gw.example.com/api/v1",
            ),
            "hosted services the brain sends screen, text or audio to: OpenRouter (Anthropic model, gw.example.com) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient("openai", spec="openai:gpt-6-luna", base_url="https://api.openai.com/v1"),
            bridge.OPENAI_RECIPIENT,
        )
        self.assertEqual(
            bridge.expected_recipient("openai", spec="openai:qwen/qwen3-vl"),
            "hosted services the brain sends screen, text or audio to: OpenAI (Alibaba Cloud model) (planner)",
        )
        self.assertEqual(
            bridge.expected_recipient("openai-compatible", base_url="http://[::1]:8000/v1"),
            bridge.LOCAL_RECIPIENT,
        )
        self.assertEqual(
            bridge.expected_recipient("openai-compatible", base_url="https://MyProxy.Example.test:8443/v1"),
            "hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at MyProxy.Example.test (planner)",
        )
        self.assertIsNone(bridge.expected_recipient("openai-compatible", base_url=None))

    def test_ark_task_not_found_points_to_settings_without_echoing_the_endpoint(self):
        note = bridge.problem("Model call failed (ark:ep-private): Ark HTTP 404", "ark")
        self.assertIn("404", note)
        self.assertIn("模型与语音", note)
        self.assertIn("接入点 ID", note)
        self.assertNotIn("ep-private", note)
        self.assertNotIn("404", bridge.problem("Ark HTTP 403", "ark"))
        self.assertIn("401", bridge.problem("Ark HTTP 401", "ark"))

    def test_check_catalog_headers_custom_base_url_and_parsers(self):
        import httpx

        seen = []

        def fake_client(**kwargs):
            client = Mock()
            client.__enter__ = Mock(return_value=client)
            client.__exit__ = Mock(return_value=False)

            def get(url, headers=None):
                seen.append((url, headers, kwargs.get("trust_env")))
                if "generativelanguage" in url:
                    return SimpleNamespace(
                        status_code=200, json=lambda: {"models": [{"name": "models/gemini-2.5-pro"}]}
                    )
                return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "custom-vl"}]})

            client.get.side_effect = get
            return client

        with patch.object(httpx, "Client", side_effect=fake_client):
            res_anthropic = bridge.check_catalog(
                "anthropic",
                "sk-ant-sample",
                model="custom-vl",
                base_url="https://proxy.example.test/v1/",
            )
            self.assertEqual(res_anthropic, dict(status=200, visible=True, count=1))
            res_gemini = bridge.check_catalog("gemini", "g-sample", model="gemini-2.5-pro")
            self.assertEqual(res_gemini, dict(status=200, visible=True, count=1))
            res_compat = bridge.check_catalog(
                "openai-compatible",
                None,
                model="custom-vl",
                base_url="http://127.0.0.1:8000/v1/chat/completions",
            )
            self.assertEqual(res_compat, dict(status=200, visible=True, count=1))

        self.assertEqual(seen[0][0], "https://proxy.example.test/v1/models")
        self.assertEqual(seen[0][1]["x-api-key"], "sk-ant-sample")
        self.assertEqual(seen[0][1]["anthropic-version"], "2023-06-01")
        self.assertTrue(seen[0][2])
        self.assertEqual(seen[1][0], "https://generativelanguage.googleapis.com/v1beta/models")
        self.assertEqual(seen[1][1]["x-goog-api-key"], "g-sample")
        self.assertEqual(seen[2][0], "http://127.0.0.1:8000/v1/models")
        self.assertNotIn("Authorization", seen[2][1])
        self.assertFalse(seen[2][2])

    def test_compatible_catalog_keeps_gateway_query_out_of_the_path(self):
        import httpx

        origin = "http://127.0.0.1:8080"
        for configured, expected in (
            ("/proxy/v1/?version=2", "/proxy/v1/models?version=2"),
            ("/v1/chat/completions/?prefix=/demo/", "/v1/models?prefix=/demo/"),
            ("/v1?route=/chat/completions", "/v1/models?route=/chat/completions"),
        ):
            with (
                self.subTest(configured=configured),
                patch.object(bridge, "saved_key", return_value=None),
                patch.object(bridge, "confirm", return_value=True) as confirm,
                patch.object(httpx, "Client") as client,
            ):
                get = client.return_value.__enter__.return_value.get
                get.return_value = httpx.Response(200, json={"data": [{"id": "custom-vl"}]})
                result = bridge.key_settings(
                    {"op": "openai-compatible_verify", "model": "custom-vl", "baseUrl": origin + configured}
                )
                confirm.assert_called_once()
                get.assert_called_once_with(origin + expected, headers={"Accept": "application/json"})
                self.assertTrue(result["visible"])

    def cli(self, **reply):
        result = SimpleNamespace(returncode=0 if reply.get("ok") else 3, stdout=json.dumps(reply).encode())
        return patch.object(bridge.sp, "run", return_value=result)

    def test_missing_or_expired_session(self):
        for error, expired in [
            ("not signed in to Raixis; run `stardive login`", False),
            ("Raixis session expired; run `stardive login` again", True),
        ]:
            with self.cli(ok=False, authenticated=False, error=error):
                account = bridge.run({"op": "whoami"})
                self.assertFalse(account["signed"])
                self.assertEqual(account.get("expired", False), expired)
                with self.assertRaisesRegex(bridge.Failure, "登录"):
                    bridge.allowed_account()

    def test_lookup_failure_is_not_logout(self):
        with self.cli(ok=False, authenticated=False, error="connection timeout"):
            with self.assertRaisesRegex(bridge.Failure, "未能验证"):
                bridge.run({"op": "whoami"})

    def test_zero_balance_still_signed_in_but_cannot_submit(self):
        with self.cli(ok=True, authenticated=True, display_name="Sample", credits=0):
            self.assertEqual(
                bridge.run({"op": "whoami"}),
                dict(signed=True, name="Sample", email="", realtime=False, qwenRealtime=False, credits=0, debt=0),
            )
            with self.assertRaisesRegex(bridge.Failure, "积分不足"):
                bridge.allowed_account()

    def test_positive_balance(self):
        with self.cli(ok=True, authenticated=True, display_name="Sample", credits=321):
            self.assertEqual(bridge.run({"op": "whoami"})["credits"], 321)
            bridge.allowed_account()

    def test_windows_installer_is_separate_from_brain_hotfix(self):
        from freefall import hotfix, update

        asset = {"name": "StarDive-windows-x64.exe", "publisher": "Beijing Starixs Technology Co., Ltd"}
        available = dict(status="available", version="2.0.0", asset=asset)
        with (
            patch.object(update, "check", return_value=available) as check,
            patch.object(hotfix, "check_hotfix", return_value={"status": "up_to_date"}) as patches,
        ):
            self.assertEqual(bridge.run({"op": "update_check"})["kind"], "installer")
            self.assertEqual(check.call_args.kwargs["feed"].api_base, update.OFFICIAL_OSS_BASE + "/windows")
            self.assertIsNone(patches.call_args.kwargs["feed"])
            check.side_effect = [update.UpdateError("offline", recoverable=True), available]
            self.assertEqual(bridge.run({"op": "update_check"})["version"], "2.0.0")
            self.assertEqual(check.call_args.kwargs["feed"].api_base, update.OFFICIAL_MIRROR_BASE + "/windows")
            check.reset_mock()
            check.side_effect = update.UpdateError("bad signature")
            with self.assertRaisesRegex(bridge.Failure, "bad signature"):
                bridge.run({"op": "update_check"})
            check.assert_called_once()
            check.side_effect = None
            for bad in ({"name": "StarDive-windows-x64.msi"}, {"publisher": None}):
                check.return_value = dict(available, asset={**asset, **bad})
                with self.assertRaisesRegex(bridge.Failure, "installer"):
                    bridge.run({"op": "update_check"})

    def test_login_cancel_reaches_browser_wait(self):
        import io
        from freefall import raixis_auth

        def wait(*, cancel, **_):
            self.assertTrue(cancel.wait(1))
            raise raixis_auth.RaixisAuthError("canceled")

        with (
            patch.object(raixis_auth, "login_via_browser", side_effect=wait),
            patch.object(bridge.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"cancel_login":true}\n'))),
            self.assertRaisesRegex(bridge.Failure, "已取消登录"),
        ):
            bridge.run({"op": "login"})

    def test_qwen_requires_exact_model_in_authenticated_string_array(self):
        model = "qwen3.8-omni-flash-realtime"
        for models in (model, {model: True}, [model, None], [model + " "], [model.upper()], ["1.3.0.0"], []):
            with self.subTest(models=models), self.cli(ok=True, authenticated=True, credits=30, realtime_models=models):
                self.assertEqual(bridge.live_route("raixis-live", bridge.allowed_account()), "Raixis-Live")
        for available in (True, False):
            with self.cli(
                ok=True,
                authenticated=True,
                credits=30,
                realtime_models=["1.3.0.0", model],
                realtime_available=available,
                api_key="private",
            ):
                profile = bridge.allowed_account()
                self.assertTrue(profile["realtime"])
                self.assertTrue(profile["qwenRealtime"])
                self.assertNotIn("private", str(profile))
                self.assertNotIn("realtime_models", profile)
                self.assertEqual(bridge.live_route("raixis-live", profile), "Raixis-Qwen")
                self.assertEqual(bridge.live_route("local-live", profile), "Raixis-Live")

    def test_realtime_requires_explicit_account_capability(self):
        for available in (False, None, "true", 1):
            with self.cli(ok=True, authenticated=True, credits=30, realtime_available=available):
                self.assertEqual(bridge.live_route("raixis-live", bridge.allowed_account()), "Raixis-Live")
        with self.cli(ok=True, authenticated=True, credits=30, realtime_available=True):
            profile = bridge.allowed_account()
            self.assertEqual(bridge.live_route("raixis-live", profile), "Raixis-Realtime")
            self.assertEqual(bridge.live_route("local-live", profile), "Raixis-Live")
        with self.cli(ok=True, authenticated=True, credits=30, credit_debt=1, realtime_available=True):
            with self.assertRaisesRegex(bridge.Failure, "欠费"):
                bridge.allowed_account()


if __name__ == "__main__":
    unittest.main()
