# macOS Developer ID 签名与苹果公证指南（智码星图）

SeedDive macOS 分发包复用北京智码星图科技有限公司（`beijing starixs technology co ltd`，Team ID `2AR7MGAGB6`）的 **Developer ID Application** 证书与苹果公证（Notarization）凭据，与 `raixis-desktop` 保持同一套本地与 CI 约定。所有证书与私钥均**不入库**。

## 1. 本机一次性配置（每台打包 Mac 一次）

1. **导入 Developer ID Application 证书**（`.p12` + 密码）到「登录」钥匙串并确认：
   ```bash
   security find-identity -v -p codesigning
   # 应看到：
   # "Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)"
   ```
2. **配置 App Store Connect 公证 Profile**（与 `raixis-desktop` 共用 `raixis-notary` 名称）：
   ```bash
   xcrun notarytool store-credentials raixis-notary \
     --key /绝对路径/AuthKey_<KeyID>.p8 \
     --key-id <KeyID> \
     --issuer <IssuerID>
   xcrun notarytool history --keychain-profile raixis-notary
   ```
   若不使用钥匙串 Profile，也可在执行前设置环境变量 `FREEFALL_NOTARY_KEY` / `FREEFALL_NOTARY_KEY_ID` / `FREEFALL_NOTARY_ISSUER`（或兼容 `raixis-desktop` 的 `APPLE_API_KEY` / `APPLE_API_KEY_ID` / `APPLE_API_ISSUER`）。

## 2. 常用签名与发版命令

- **本地开发构建（使用正式 Developer ID 签名，重编后保留 macOS 隐私权限）**：
  ```bash
  make app-signed
  ```
- **正式分发 DMG（预检证书与公证凭据 → Developer ID 签名 → 公证装订 App 与 DMG → Gatekeeper 验收）**：
  ```bash
  make dmg-signed
  ```
- **仅验签不公证（本地快速自测，不提交苹果服务器）**：
  ```bash
  scripts/build_signed_dmg.sh --no-notarize
  ```
- **仅运行预检（不触发编译，数秒内验证证书与公证凭据）**：
  ```bash
  FREEFALL_SIGN_ID="Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)" \
    FREEFALL_NOTARY_PROFILE=raixis-notary \
    .venv/bin/python scripts/dmg_brain.py preflight --expected-team 2AR7MGAGB6
  ```

## 3. GitHub Actions 自动发版（`release` Environment Secrets）

在仓库 **Settings → Environments → `release`** 中配置以下 5 项 Secret（同时兼容 `raixis-desktop` 命名）：

| 用途 | SeedDive 变量名 | 兼容 `raixis-desktop` 变量名 | 说明 |
|---|---|---|---|
| Developer ID `.p12` | `MACOS_CERT_P12` | `CSC_LINK` | `.p12` 的单行 base64 |
| `.p12` 导入密码 | `MACOS_CERT_PASSWORD` | `CSC_KEY_PASSWORD` | 导出 `.p12` 时设置的密码 |
| 公证私钥 `.p8` | `NOTARY_KEY` | `APPLE_API_KEY` | 支持原样 PEM 或单行 base64 |
| 公证 Key ID | `NOTARY_KEY_ID` | `APPLE_API_KEY_ID` | 10 位 App Store Connect Key ID |
| 公证 Issuer ID | `NOTARY_ISSUER` | `APPLE_API_ISSUER` | App Store Connect Issuer UUID |
| 团队校验（可选） | `APPLE_TEAM_ID` | `APPLE_TEAM_ID` | 建议设为 `2AR7MGAGB6`，发版时强制校验 Team ID 与 Gatekeeper |
