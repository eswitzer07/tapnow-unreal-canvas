# TapNow for Unreal Canvas

Send an Unreal Canvas viewport snapshot to ByteDance Seedream 5.0 through your TapNow account, and put the generated image back on the canvas. Generation uses the Tapies on that TapNow account. This plugin does not call fal or BytePlus.

It needs Unreal Canvas 0.21.0 or later (plugin API 1). You need Git, a network connection, and a TapNow account. The worker uses only the Python standard library, so Canvas installs no Python packages for it.

## Install in Unreal Canvas

1. Open **Settings → Extensions → Install → From a git repository**.
2. Paste this repository URL:

   `https://origin.cursor.com/git/mattew-mcline/tmp-80dfdc505ac64591.git`

3. Set **Release tag** to `v0.1.1` and select **Install**.
4. Under **Installed → Plugins**, find **TapNow for Unreal Canvas** and select **Allow**.

The repository is a private draft. The machine that runs Unreal Canvas needs Git credentials that can read it. An empty release tag follows the default branch. Until the install tag is what you intend, enter `v0.1.1`.

To try a copy without Git, put this folder in the plugins folder that **Settings → Extensions** names under **Plugins** (`%APPDATA%\com.epicgames.unrealcanvas\plugins` on Windows), then select **Allow**.

## Sign in

The first Seedream run opens TapNow's sign-in page in your browser. You can also sign in ahead of time with **Insert → TapNow for Unreal Canvas → TapNow Sign In**. Approve **TapNow for Unreal Canvas**. The session stays on this operating-system account: DPAPI on Windows, the login Keychain on macOS, and the Secret Service (`secret-tool`) on Linux. Tokens are not written into the plugin folder.

On Linux, install `secret-tool` (`libsecret-tools` on Ubuntu) and unlock the desktop keyring. On macOS, allow Keychain access when prompted.

**TapNow Account Status** shows whether this computer is signed in and how many Tapies the account can spend, when TapNow returns a balance.

To sign out, open the plugin folder from its row in **Settings → Extensions** and run:

```bash
python scripts/tapnow_auth.py logout
```

For automation, set `TAPNOW_ACCESS_TOKEN` to a bearer. It is read from the environment only and never saved. If the browser cannot return to this computer, run `python scripts/tapnow_auth.py token` and paste a bearer when asked. That value is saved in the same OS store. TapNow does not document a personal access token; the paste path is only a fallback.

## Generate

Use **Toolbox → Viewport Snapshot**. It captures the current viewport and does not start Play In Editor. **Viewport Render** does start Play In Editor by default, so leave it unused for this workflow.

Inside a graph:

1. Create a graph and open it.
2. Add **Viewport Snapshot** and run it so it has an image.
3. Add **TapNow Seedream** (right-click, or **Insert → TapNow for Unreal Canvas**).
4. Connect the snapshot's image output to **Viewport snapshot**.
5. Optionally connect up to three more images to the extra reference pins.
6. Write a prompt. Choose **Seedream 5.0 Pro** or **Seedream 5.0 Lite**, a resolution, an aspect ratio, and how many images (1 to 4).
7. Run the node.

From the Image toolshelf:

1. Choose **TapNow Seedream (TapNow account)**.
2. Add the Viewport Snapshot as the image input, and any extra references in the other slots.
3. Write a prompt, set the model, resolution, aspect ratio, and count, then Generate.

Pro accepts 1K or 2K and up to 10 reference images. Lite accepts 2K or 3K and up to 14. This card exposes the snapshot plus three extra references. Free TapNow accounts can use Lite only; Pro returns an error that says so. Each run spends Tapies. If you select **Stop**, Canvas stops waiting, but TapNow may still finish the job and charge for it.

The Image toolshelf path is the one that places each result on the canvas as an image card. The graph node puts the first image on its image output (and further files beside it when Canvas accepts them).

## What was checked, and what was not

Checked against TapNow on 2026-12-14, without a TapNow user session:

- `POST` to `https://mcp.tapnow.ai/api/agent-gateway/mcp/general/mcp` without a bearer returns HTTP 401. `WWW-Authenticate` points at `https://mcp.tapnow.ai/.well-known/oauth-protected-resource/api/agent-gateway/mcp/general/mcp` and names scopes `mcp.tools.invoke` and `mcp.tools.read`.
- That protected-resource document names the authorization server `https://oauth.tapnow.ai`.
- The authorization server metadata advertises authorization-code and refresh-token grants, PKCE `S256`, dynamic client registration at `https://oauth.tapnow.ai/oauth/register`, and token and revocation endpoints. It does not advertise a device-code grant.
- Dynamic registration of a public client (`token_endpoint_auth_method: none`) with redirect `http://127.0.0.1/callback` and with `http://127.0.0.1:8765/callback` returned HTTP 201. A custom URI scheme was rejected with `invalid_redirect_uri`.
- Opening the authorize URL for that loopback client returned TapNow's sign-in page (`app.tapnow.ai`, with a flow ticket). So TapNow's registration and authorize endpoints accept this non-chat client and a loopback redirect, at least as far as the sign-in page.

Not checked, because they need a signed-in TapNow account or Unreal Editor, neither of which this environment has:

- The browser approval, the redirect back to `127.0.0.1` with a code, and the token exchange. Registration and the sign-in page succeeded. If approval or the redirect fails, use `python scripts/tapnow_auth.py token` or `TAPNOW_ACCESS_TOKEN`, described above.
- A live `tools/list`. The argument names in `tests/fixtures/hosted-tools.json` are reconstructed from TapNow's public connector listing and its server instructions (`upload_image`, `create_image`, `get_production_result`, `get_tapies_balance`, `estimate_generation_cost`; Seedream Pro at 1K/2K with up to 10 references, Lite at 2K/3K with up to 14; free accounts get Lite only). At run time the worker reads `tools/list` and uses the live names when it recognizes them. If it does not recognize a reference-image or local-file argument, it stops before uploading or spending Tapies and says so.
- The exact upload response. A live run on 2026-12-14 showed that `local_file` must be an object `{file_name, file_size}`, not a path. What TapNow returns after that (the upload address, headers, and the id `create_image` should use) is still unconfirmed. The worker uploads bytes to an HTTPS address it finds in the response, then calls `upload_image` again with `upload_id` when one is present. It does not run a shell command. The card logs the response shape (keys and types, not token values) so the next mismatch is visible.
- Download hosts other than `*.tapnow.ai`, `*.tapnow.media`, `*.tapnow.art`, `*.tapnow.tv`, and `*.tapnow.top`. Any other host is refused. Set `TAPNOW_DOWNLOAD_HOST_SUFFIXES` (comma-separated) only for a host you trust. Redirects are followed only when the target is also allowed.
- A full run inside Unreal Editor 5.9. The manifest, schemas, worker spec, and card module follow the same plugin API 1 layout as the Meshy and Rodin Canvas extensions. They were not loaded by the editor here.
- Wiring on the outer canvas. Epic's docs say canvas cards are not wired to each other; connect **Viewport Snapshot** to **TapNow Seedream** inside a graph. The toolshelf model is the path that creates result cards.

`python scripts/tapnow_mcp.py tools` prints the live tools after you are signed in. If TapNow renames an argument, the worker follows `tools/list` when the new name is one it already understands; otherwise update the worker and the fixture.

## Develop

```text
manifest.json                 plugin manifest (Canvas plugin API 1)
schemas/                      provider, model, and services Canvas lists
worker-specs/                 the Python worker Canvas runs
scripts/tapnow_worker.py      image, login, and status jobs
scripts/tapnow_mcp.py         MCP client for the hosted server
scripts/tapnow_auth.py        OAuth 2.1 sign-in, refresh, sign-out, pasted token
scripts/tapnow_store.py       the OS-protected session store
dist/index.js                 Seedream, Sign In, and Account Status cards
tests/                        offline tests, including a mock TapNow MCP server
tests/fixtures/               reconstructed tool schemas (not a live tools/list)
```

```bash
python -m unittest discover -s tests -v
node --check dist/index.js
```
