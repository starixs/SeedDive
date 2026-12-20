---
name: seeddive-mac-guide
description: "Help a user set up, troubleshoot, or evaluate Starixs SeedDive on macOS with Doubao Seed. Use for SeedDive-specific questions about Ark configuration, Chinese voice control, app sharing, permissions and the gallery demonstration. 适用于 SeedDive 的豆包接入、单应用共享和四种操作模式排查。"
license: "PolyForm Noncommercial 1.0.0. See https://github.com/starixs/SeedDive/blob/main/NOTICE.md for scope."
---

# SeedDive for Mac

Answer in the user's language. Use the [Starixs source repository](https://github.com/starixs/SeedDive) to identify the distribution. Version 0.7.0 uses SeedDive.app and the com.starixs.SeedDive identity, with seeddive for the CLI. Older builds can display Freefall. When a user has both versions, check which build and service they mean. Distinguish changes in SeedDive from features accepted upstream.

## Match the user's goal

For an explanation, describe the relevant feature and point to its source. Avoid changing settings, starting the app or calling a model in response to an information request. For a setup or test, use the scope the user authorized. This guide supplies no credentials or permissions.

- [安装与权限](https://github.com/starixs/SeedDive/blob/main/DOUBAO.zh-CN.md) · [Install on macOS](https://github.com/starixs/SeedDive/blob/main/README.en.md)
- [分句、打断和数据去向](https://starixs.github.io/SeedDive/how-it-works/) · [How it works](https://starixs.github.io/SeedDive/en/how-it-works/)
- [Current release](https://github.com/starixs/SeedDive/releases/latest) · [License boundaries](https://github.com/starixs/SeedDive/blob/main/NOTICE.md)

For 0.7.0, check macOS 14+, Swift 6+, and Python 3.12 or 3.13. A one-off local build uses `make app-adhoc`. The stable build may create a dedicated signing keychain. SeedDive uses its own Application Support directory. Existing credentials and grants do not migrate automatically. Follow the guide corresponding to the user's build before suggesting commands.

## Diagnose the smallest failing step

1. **Provider.** Select Doubao in the Mac app. The Beijing-region Volcengine Ark key must have access to `coze-2-2-turbo-261215`. The user enters the key locally in Keychain. Keep it out of chat, logs, screenshots and issues. A ChatGPT subscription does not pay Ark charges.
2. **Scope.** Check the recipient and choose one app before consent. A fresh installation can default to full-screen sharing. Use the sample FixtureApp for a first test. Exclude private material from other windows of the same app.
3. **Screen.** With Screen Recording permission and the fixture visible, use a text-only Guide request such as “请指出搜索按钮，不要点击”. Verify the target is indicated and the fixture is unchanged. A scripted dry run does not validate the online provider.
4. **Actions.** Guide indicates and Dry run previews. For an authorized Background trial, use “在搜索框输入苹果，再点击 Search” and check for `Results for 苹果`. Accessibility is required. Drive uses the physical keyboard and pointer and needs separate consent and working Input Monitoring. Do not switch to Drive to work around a failed test.
5. **Voice.** Check Microphone permission only for a requested voice test. Wait for “正在听” before speaking. The Mac segments utterances locally and can send audio, screen context and control text to Ark. For an immediate stop, the panel's Stop control ends the task and listening. The standalone phrase “请停一下” cancels the turn and can leave listening active.

If a second command seems lost, distinguish the listening state from the state of the screen. After canceling an unfinished sentence, leave about 700 ms of quiet and speak the complete replacement. On a quiet external display, version 0.5.4 requests a fresh picture through the selected app filter. Restore a minimized window and check the previous result before trying again. Keep the original sharing scope.

When reporting a result, identify the mode, observed window change and what was untested. Never infer successful execution from a spoken acknowledgment alone.

## Evaluate the gallery claim

The [captioned recording](https://starixs.github.io/SeedDive/demo/) and [JSON record](https://starixs.github.io/SeedDive/demo/results.json) document one four-turn run with synthetic Mandarin, a native sample gallery and restricted controls. The run filtered five photos to three, opened the second result, marked it as a favorite, then verified exactly one favorite. The video compresses waiting time and the GIF is a reconstruction. Use the recorded timings for this session only. This evidence does not establish live microphone quality, universal app compatibility or an overall success rate.
