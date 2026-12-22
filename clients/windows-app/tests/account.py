"""Exercise the packaged account bridge without a real session or network."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge


class AccountTests(unittest.TestCase):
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
                dict(signed=True, name="Sample", email="", realtime=False, credits=0, debt=0),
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
