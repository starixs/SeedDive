# Connect a local agent to StarDive

The StarDive server exposes 11 tools. The executable is `stardive`. Existing tool identifiers, transport flags and `FREEFALL_*` environment variables remain compatible. The server name in a client configuration is a local label. The examples below keep the label `freefall` for clients with saved permissions or tool references.

| Tool | Use |
|---|---|
| `freefall_status` | Check the session, mode and selected service without asking for a frame. |
| `freefall_observe` | Request a frame and the available element references. Requires access to the screen. |
| `freefall_run_task` | Submit one request and retain its task ID. |
| `freefall_task_status` | Read the state and outcome of that task. |
| `freefall_wait_task` | Wait for one task with a bounded timeout. Query status before retrying. |
| `freefall_tasks` | List tasks. The result can contain private titles. |
| `freefall_act` | Submit command lines to the current client and its permission gates. |
| `freefall_point` | Locate a target for an instruction. |
| `freefall_decide` | Submit structured decision questions. |
| `freefall_stop` | Request a stop. Already executed actions cannot be undone. |
| `freefall_set_mode` | Choose a supported mode. Real foreground input still requires app consent. |

Start with `freefall_status`. Source builds can use a local model or a provider key without a Raixis account. For example, start Ollama, load a vision model, and launch `FREEFALL_PROVIDER=ollama:qwen3-vl:4b-instruct .venv/bin/stardive mcp`. For a hosted model, set the provider and its key in the server environment. Keep credentials out of shared configuration files.

Official builds require a Raixis account. While signed out, only `freefall_status` is available. Sign in with `stardive login` or through the app to use Raixis. Before observing or acting, verify the app, mode and recipient. A stopped desktop service and a second standalone MCP session do not share task history. An empty task list alone cannot identify a session. Never resubmit an action simply because a wait timed out.

If the app connects during a local dry run, `freefall_tasks` lists the busy local session.
Use `freefall_task_status` or `freefall_wait_task` with the original ID for the outcome.
`freefall_status` describes the connected app. Once local work and its waiters have finished,
a successful app status, list or other app task lookup can close the idle local session.
Read the outcome before switching tasks. A stop or disconnect can still end the session.

## Local transports

Use `make venv` and `source .venv/bin/activate` from a checkout. Prefer stdio. Replace `/absolute/path/to/stardive` with the output of `command -v stardive`. For the Linux AppImage, supply `mcp` as a separate argument. Windows source installs use the executable in `.venv\Scripts`.

For streamable HTTP on the same machine, start the server in a shell that holds the token. Keep the address on loopback and the token out of project files and logs. A cloud process has its own loopback interface.
```bash
export FREEFALL_MCP_TOKEN="$(openssl rand -hex 32)"
stardive mcp --http 127.0.0.1:8766 &
freefall_mcp_pid=$!
```

If authentication fails, check that the client and server have the same token. After testing, run `kill "$freefall_mcp_pid"` and `unset FREEFALL_MCP_TOKEN freefall_mcp_pid` in that shell.

## Client reference

The examples below build on upstream client tests against Freefall v0.3.0 with nine tools. Those historic checks describe the named client versions. The commands now point to StarDive. Recheck the negotiated list on your installation. Prior test outcomes do not establish compatibility with a newer client.

## ZCode Preview 4.2.0

The bundled CLI 0.18.4 reads `~/.zcode/cli/config.json`. Check [Settings → MCP Servers](https://zcode.z.ai/en/docs/mcp-services). The CLI's `app-server` reported nine tools via `mcp/list` on both transports.

In Plan mode, even `freefall_tasks` can require [approval](https://github.com/zai-org/ZCode/blob/82a618d43999f50b22115cfba5d602ec2c6b9e8b/apps/zcode-cli/docs/usage/05-permissions.md). In our noninteractive stdio check, the CLI exited with code 0 after a permission error and Freefall received no call. Check the tool result. In an interactive session, choose **Allow once** only if you intend to share the task list.

```json
{
  "features": { "mcp": true },
  "mcp": {
    "servers": {
      "freefall": {
        "type": "stdio",
        "command": "/absolute/path/to/stardive",
        "args": ["mcp"],
        "enabled": true,
        "timeoutMs": 15000
      }
    }
  }
}
```

Prefer stdio to avoid storing a token. For HTTP, replace `<token>` in a private user config with the value of `FREEFALL_MCP_TOKEN` and remove it after testing. A wrong token and the literal placeholder `${FREEFALL_MCP_TOKEN}` both returned HTTP 401 in this version.

```json
{
  "features": { "mcp": true },
  "mcp": {
    "servers": {
      "freefall": {
        "type": "http",
        "url": "http://127.0.0.1:8766/mcp",
        "headers": { "Authorization": "Bearer <token>" },
        "enabled": true,
        "timeoutMs": 15000
      }
    }
  }
}
```

## Pi Coding Agent 1.10.0

Edit [`~/.pi/agent/mcp.json`](https://docs.pi.dev/latest/mcp) and run `pi mcp list --json`. Both transports listed nine tools. A wrong token produced an authentication error.

Pi uses [`codemode` by default](https://github.com/earendil-works/pi/blob/23b38e60d3506a7fefc2b31db65e680f4d7a8350/packages/coding-agent/docs/mcp.md#L218-L259). A tool can appear in this list without being declared directly to the model. Use Pi's `toolExposure` setting if you need direct access to a specific tool.

```json
{
  "mcpServers": {
    "freefall": { "command": "/absolute/path/to/stardive", "args": ["mcp"] }
  }
}
```

```json
{
  "mcpServers": {
    "freefall": {
      "url": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer ${FREEFALL_MCP_TOKEN}" }
    }
  }
}
```

## OpenClaw 2026.12.13

Edit [`~/.openclaw/openclaw.json`](https://docs.openclaw.ai/tools/mcp) and run `openclaw mcp probe freefall --json`. Both transports listed nine tools. A wrong token returned HTTP 401.

```json
{
  "mcp": {
    "servers": {
      "freefall": { "command": "/absolute/path/to/stardive", "args": ["mcp"] }
    }
  }
}
```

For stdio on a non-default brain port, add `"env": {"FREEFALL_PORT": "8766"}` next to `"args"` in `mcp.servers.freefall`. Replace `8766` with the brain's port. When we set the variable only on the OpenClaw parent process, the probe still listed nine tools, but a separate `freefall_tasks` call reached the default port (8765).

```json
{
  "mcp": {
    "servers": {
      "freefall": {
        "transport": "streamable-http",
        "url": "http://127.0.0.1:8766/mcp",
        "headers": { "Authorization": "Bearer ${FREEFALL_MCP_TOKEN}" }
      }
    }
  }
}
```

## OpenCode 1.19.6 and 2.6.0

Run `opencode --version` and edit [`~/.config/opencode/opencode.json`](https://opencode.ai/docs/mcp-servers/). Both versions connected with the examples below. They use the V1 layout, `mcp.freefall`. The [native V2 layout](https://opencode.ai/docs/migrate-v1/#mcp-servers) puts the same server under `mcp.servers.freefall`. Choose one layout.

Run `opencode mcp list` and look for Freefall to show `connected`. On 2.6.0 the first check could show an empty list while the server was starting. Check again on the same running server. On 1.19.6 a wrong token returned HTTP 401 even though the command exited successfully.

**Windows CLI, source install.** In PowerShell with the Python environment active, run `(Get-Command stardive.exe).Source`. Use that path as the first item in `command`, doubling each backslash in JSON. The MSI launcher [`stardive-brain.cmd`](clients/windows/packaging/stardive-brain.cmd) starts `serve`, so it cannot replace the CLI here. The [Windows command-line client](clients/windows/README.md) defaults to dry-run, which plans without clicking or typing. Background mode needs a named private app. The headless client cannot grant Drive consent.

```json
{
  "mcp": {
    "freefall": {
      "type": "local",
      "command": ["/absolute/path/to/stardive", "mcp"],
      "enabled": true,
      "timeout": 15000
    }
  }
}
```

```json
{
  "mcp": {
    "freefall": {
      "type": "remote",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer {env:FREEFALL_MCP_TOKEN}" },
      "oauth": false,
      "enabled": true,
      "timeout": 15000
    }
  }
}
```

### MiMo Code 0.1.18

Put either OpenCode V1 example above in [`~/.config/mimocode/mimocode.jsonc`](https://github.com/XiaomiMiMo/MiMo-Code/blob/v0.1.18/README.md) or `$XDG_CONFIG_HOME/mimocode/mimocode.jsonc` if set. Run `mimo mcp list` and look for `freefall connected`. With a missing, empty or incorrect HTTP token the CLI showed `401` and still exited 0. Freefall returned all nine tools over both transports. The CLI shows the connection status without listing the tool names.

## VS Code 1.151.0 (editor-managed servers)

For an existing [editor-managed configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#editor-managed-configuration-for-local-harness-compatibility), edit the profile's `mcp.json` (`User/mcp.json` under the user data directory for the default profile). The Local harness is deprecated. For a new native Copilot setup, use [Copilot's own configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration) with `mcpServers`. The examples below use the editor's `servers` format.

```json
{
  "servers": {
    "freefall": {
      "type": "stdio",
      "command": "/absolute/path/to/stardive",
      "args": ["mcp"]
    }
  }
}
```

For HTTP, start a fresh VS Code process from the shell where you exported `FREEFALL_MCP_TOKEN`. An already running instance may have a different environment.

```json
{
  "servers": {
    "freefall": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer ${env:FREEFALL_MCP_TOKEN}" }
    }
  }
}
```

Run **MCP: List Servers** in the Command Palette, choose **freefall**, then **Start Server** if stopped. Open **Show Configuration** from the same server menu and check the tool count. In our tests **9 tools** appeared on a successful connection. With a wrong token, VS Code still showed **Running**, but the server returned HTTP 401 and the tool count was absent. Both examples passed discovery without a tool call or a signed-in Copilot session.

## Qwen Code 0.30.6

Edit [`~/.qwen/settings.json`](https://qwenlm.github.io/qwen-code-docs/en/users/features/mcp/). For Streamable HTTP, use `httpUrl` and start Qwen Code from the shell where you exported `FREEFALL_MCP_TOKEN`. Leave the variable reference in the file.

```json
{
  "mcpServers": {
    "freefall": { "command": "/absolute/path/to/stardive", "args": ["mcp"] }
  }
}
```

```json
{
  "mcpServers": {
    "freefall": {
      "httpUrl": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer ${FREEFALL_MCP_TOKEN}" }
    }
  }
}
```

Run `qwen mcp list` and look for **Connected**. A missing or wrong token showed **Disconnected** even though the command exited with code 0. To check discovery, run `/mcp` in a Qwen Code session, select **freefall**, then **View tools**. Both setups listed nine Freefall tools. No tool was called.

## Kimi Code CLI 2.10.1

Edit [`~/.kimi-code/mcp.json`](https://moonshotai.github.io/kimi-code/en/customization/mcp.html) or `$KIMI_CODE_HOME/mcp.json` if you set that directory. For HTTP, launch `kimi` from the shell where you exported `FREEFALL_MCP_TOKEN`. Put the variable name in `bearerTokenEnvVar` and keep the token itself out of the file.

```json
{
  "mcpServers": {
    "freefall": { "command": "/absolute/path/to/stardive", "args": ["mcp"] }
  }
}
```

```json
{
  "mcpServers": {
    "freefall": {
      "url": "http://127.0.0.1:8766/mcp",
      "bearerTokenEnvVar": "FREEFALL_MCP_TOKEN"
    }
  }
}
```

Run `/mcp` at the Kimi Code prompt. Look for **freefall**, **connected**, the chosen transport and the tool count. We saw **9 tools** before signing in or starting a model session. An empty or missing variable produced a local error. A wrong token reached Freefall and returned HTTP 401. In all three cases the panel showed **failed** and **0 tools**.

## GitHub Copilot CLI 1.0.129

Edit [`~/.copilot/mcp-config.json`](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers) or `$COPILOT_HOME/mcp-config.json` if you set that directory. For HTTP, start Copilot from the shell where you exported `FREEFALL_MCP_TOKEN`. Leave the variable reference in the file.

```json
{
  "mcpServers": {
    "freefall": { "command": "/absolute/path/to/stardive", "args": ["mcp"], "tools": ["*"] }
  }
}
```

```json
{
  "mcpServers": {
    "freefall": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": { "Authorization": "Bearer $FREEFALL_MCP_TOKEN" },
      "tools": ["*"]
    }
  }
}
```

Use a Copilot CLI setup that can already open an interactive session. In a folder you trust, start `COPILOT_MCP_TOOL_CACHE=false copilot` for a [fresh tool list](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference#tool-snapshot-caching). Keep Manual Approval on.

Enter `/mcp get freefall` at the interactive prompt and compare the names with the server's tool list. We saw all nine names. A missing, empty or incorrect HTTP token produced `requires authentication`. The shell commands `copilot mcp list` and `copilot mcp get freefall` showed the configuration without contacting Freefall in our checks.
