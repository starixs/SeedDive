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
            for provider in ("ollama", "ark", "deepseek", "invalid"):
                with self.assertRaisesRegex(bridge.Failure, "锐识账号"):
                    bridge.task_service(
                        provider, {"edition": "opensource", "ollamaModel": "sample", "arkModel": "ep-demo"}
                    )
            for op in ("ark_status", "deepseek_save", "ark_verify", "deepseek_remove"):
                with self.assertRaisesRegex(bridge.Failure, "不支持"):
                    bridge.run(dict(op=op, edition="opensource"))

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_no_implicit_fallback(self, _):
        with patch.object(bridge, "saved_key", return_value=None):
            for provider in ("ark", "deepseek", "invalid", None):
                with self.assertRaises(bridge.Failure):
                    bridge.task_service(provider, {"key": "synthetic"})
        for model in ("", "https://not-a-model.invalid", "abc:cloud", "abc:4b-cloud", "one\ntwo", [], None):
            with self.assertRaisesRegex(bridge.Failure, "Ollama"):
                bridge.task_service("ollama", {"ollamaModel": model})

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_ark_model_is_an_id_not_a_route_or_credential(self, _):
        with patch.object(bridge, "saved_key", return_value="synthetic") as saved:
            for model in (
                "ark:ep-demo",
                "https://example.invalid",
                "ep-a/b",
                "ep-x\ny",
                "sk-sample",
                "ep-",
                "ep-" + "a" * 151,
                None,
                [],
                "",
            ):
                with self.subTest(model=model), self.assertRaises(bridge.Failure):
                    bridge.task_service("ark", {"arkModel": model})
            saved.assert_not_called()
            self.assertEqual(bridge.task_service("deepseek", {"arkModel": "ep-demo"})[0], bridge.DEEPSEEK_FLASH)
            self.assertEqual(
                bridge.task_service("ark", {"arkModel": "doubao-seed-2.0-test"})[0], "ark:doubao-seed-2.0-test"
            )

    def test_ark_not_found_hint_keeps_endpoint_private(self):
        note = bridge.problem("Model call failed (ark:ep-private): Ark HTTP 404", "ark")
        self.assertIn("404", note)
        self.assertIn("接入点", note)
        self.assertNotIn("ep-private", note)

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_ark_catalog_checks_the_selected_id_without_sending_it(self, _):
        with (
            patch.object(bridge, "saved_key", return_value="synthetic"),
            patch.object(bridge, "confirm", return_value=True),
            patch("httpx.Client") as client,
        ):
            get = client.return_value.__enter__.return_value.get
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"data": [{"id": "ep-demo"}]}
            self.assertTrue(bridge.run(dict(op="ark_verify", arkModel="ep-demo"))["visible"])
            get.assert_called_once_with(
                bridge.DEFAULT_BASE_URLS["ark"] + "/models", headers={"Authorization": "Bearer synthetic"}
            )
            self.assertFalse(bridge.run(dict(op="ark_verify"))["visible"])
            with self.assertRaises(bridge.Failure):
                bridge.run(dict(op="ark_verify", arkModel="ep-bad?query"))
            self.assertEqual(get.call_count, 2)

    @patch.object(bridge, "is_official_build", return_value=False)
    def test_model_and_key_reach_only_the_selected_service(self, _):
        for provider, spec, key in (
            ("ollama", "ollama:sample:4b", None),
            ("ark", bridge.ARK_SEED, "ARK_API_KEY"),
            ("ark", "ark:ep-demo", "ARK_API_KEY"),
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
                        mode="dry-run",
                        tolerance="standard",
                        pace=1,
                        provider=provider,
                        ollamaModel="sample:4b",
                        **({"arkModel": "ep-demo"} if spec == "ark:ep-demo" else {}),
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
                client.stdin.write.assert_called_once_with(b"dry-run\tSample\n")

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

        def wait(*, cancel):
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
