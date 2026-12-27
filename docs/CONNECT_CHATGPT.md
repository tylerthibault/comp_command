# Private ChatGPT connection (owner enrollment)

CompCommand uses the official MCP SDK over stdio. Start with the local test in the README. For remote ChatGPT access, the supported path to evaluate is [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels). It initiates a connection from the owner's computer to OpenAI, rather than exposing the Mac to inbound internet requests.

This is an enrollment checklist, **not a live connection**. No tunnel ID, credentials, account access, charges, or paid subscription are provisioned by this repository. The availability of custom plugin tools in a particular Dot conversation or plan must be verified separately.

1. In your intended OpenAI Platform organization, check Secure MCP Tunnel access, cost/limits, and workspace association. Create a tunnel only if you want to proceed. Restrict it to your own intended workspace. Obtain a runtime credential with only required tunnel permissions. Never paste the credential into chat or commit it.
2. Install OpenAI's official [tunnel-client release](https://github.com/openai/tunnel-client/releases/latest) on the Mac. Follow the current official documentation and verify the binary/installation instructions. Check `tunnel-client help quickstart` locally. Do not open firewall ports or enable remote login for this workflow.
3. In a private Terminal, set the runtime credential via a secure input/environment reference. Do not put the literal key on the command line, in source, or in logs. The following illustrates the documented stdio profile (replace the tunnel identifier and use your actual runtime location):

```bash
CC="$HOME/.local/share/compcommand/current/bin/compcommand"
"$CC" doctor
# In bash: enter the credential locally, without echo or shell-history literal.
read -r -s -p "Tunnel runtime key: " CONTROL_PLANE_API_KEY
echo
export CONTROL_PLANE_API_KEY
tunnel-client init --sample sample_mcp_stdio_local --profile compcommand \
  --tunnel-id YOUR_TUNNEL_ID --mcp-command "\"$CC\" serve"
tunnel-client doctor --profile compcommand --explain
tunnel-client run --profile compcommand
```

If using zsh, start a bash shell for the input command. Confirm that the tunnel client is healthy and polling. Use the official instructions if CLI flags differ. Stop with Ctrl+C; unset the credential after use. No background service or persistence is installed automatically.

4. In [ChatGPT Plugins](https://chatgpt.com/plugins), if the account offers the option, add a private custom MCP server named CompCommand. Choose **Tunnel**, select the matching tunnel, and review transport authentication and access restrictions. Do not distribute or share this plugin. Read the elevated-risk warning. The local server relies on the private tunnel's account/workspace access control and does not implement independent OAuth; if policy requires OAuth or the association permits other users, stop rather than weaken authentication.
5. Open a new eligible conversation, select the plugin and request only `list_workspaces`. Ensure the only workspace is the intended disposable sandbox. Verify an invalid workspace is refused.
6. Request creation of a small disposable text file, approve through the host if prompted, read it back, then request the harmless `verify` task. Confirm it waits for local approval, inspect/approve locally, and check the final status and output from ChatGPT. Then disconnect and verify incoming calls fail.
7. Only after end-to-end verification, consider authorizing the actual ReelForge folder. If this Dot cannot discover/use the custom plugin, use local Codex rather than exposing an unauthenticated public endpoint.

Use the current [connect and test plugin guide](https://developers.openai.com/plugins/deploy/connect-chatgpt). Connection success requires a real tool response through the intended client, not merely a successful local build or online tunnel.

## Existing enrolled installation (v0.2)

After installing a reviewed release, stop the old foreground tunnel and use `compcommand connect` (the installed executable path from README). It uses your existing `compcommand` profile and runtime key; it does not redeclare the tunnel or plugin. Use `compcommand dashboard` in a separate tab for owner-only project and approval management. It must never be made a public service. If ChatGPT's custom plugin still lists old tools, refresh the existing plugin's discovered tools using its authenticated UI and review the added tool permissions. Test `bridge_health` and the disposable sandbox before authorizing real projects.
