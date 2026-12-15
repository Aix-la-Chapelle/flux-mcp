# flux-mcp

[![tests](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml)

An MCP server that lets AI agents (Claude, Cursor or any other MCP client) generate and edit
images with the [Black Forest Labs FLUX API](https://docs.bfl.ai), with the guardrails a paid
API needs when an agent is the one calling it.

> Status: `check_credits`, `generate_image` and `edit_image` ran live in Claude Code (2.1.347,
> Linux) against the BFL API via the EU endpoint; `list_images` reads only the local manifest.
> All four are covered by 17 automated tests with the API mocked. The live run found
> two things the mocked tests could not: the API's reported cost differed from the amount
> charged, and the API's default mode is quality. Both are now handled (see
> [Live demo](#live-demo-in-claude-code)).

## Why guardrails

An agent that can call a paid image API can also spend money in a loop, send a private file
to an external service, or retry a blocked prompt again and again. The model cannot be
trusted to avoid that on its own, so the server enforces it:

| Risk | What the server does |
|---|---|
| Runaway spending | A credit budget per session (`FLUX_MCP_MAX_CREDITS`). Once it is reached, requests are refused before they reach the API, and the model is told to ask the user. The budget counts the larger of the cost the API reports and the balance difference, so it can stop early but not late. Fast mode is the default for the default model. |
| Uploading private files | `edit_image` reads local files only from the output folder and folders listed in `FLUX_MCP_INPUT_DIRS`. Any other path is refused. |
| Unclear data location | Region `global`, `eu` or `us` per call or per server. Every result reports the host that processed and delivered it, and the manifest keeps it as evidence. |
| Leaking the API key | The key can live in its own file (`BFL_API_KEY_FILE`), so the MCP client's config holds only a path. A key file that other users can read is refused, as SSH does. The key is sent only to the BFL API; result downloads use a separate HTTP client without it, and request URLs are not logged. |
| Retrying blocked prompts | Moderation, auth, credit and validation errors come back as plain instructions: what happened and what to do next. |

## Tools

| Tool | Cost | What it does |
|---|---|---|
| `generate_image` | credits | Text to image. Saves the file, returns a summary (cost, session spend, region, hosts) and a preview. |
| `edit_image` | credits | Edits an image from an https URL or an allowed local folder with a text instruction. |
| `check_credits` | free | Account balance plus this session's spend and budget. |
| `list_images` | free | Recent images with cost, region and file path, newest first. |

Tool annotations mark the two paid tools as not read-only and open-world, so MCP clients can
ask the user before calling them.

## Setup

```bash
git clone https://github.com/Aix-la-Chapelle/flux-mcp.git
cd flux-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q            # 12 tests, no API key or credits needed
```

Store the API key in a file only you can read. The key is typed hidden and never shows up
in your shell history:

```bash
mkdir -p ~/.config/flux-mcp && chmod 700 ~/.config/flux-mcp
( umask 077; read -rsp "BFL API key: " k; echo; printf '%s' "$k" > ~/.config/flux-mcp/bfl.key; unset k )
```

Configure your MCP client to start the server. For Claude Desktop, add this to
`claude_desktop_config.json` (use absolute paths):

```json
{
  "mcpServers": {
    "flux": {
      "command": "/absolute/path/to/flux-mcp/.venv/bin/flux-mcp",
      "env": {
        "BFL_API_KEY_FILE": "/home/you/.config/flux-mcp/bfl.key",
        "BFL_REGION": "eu",
        "FLUX_MCP_MAX_CREDITS": "10",
        "FLUX_MCP_OUTPUT_DIR": "/absolute/path/to/flux-output",
        "FLUX_MCP_INPUT_DIRS": "/absolute/path/to/photos"
      }
    }
  }
}
```

Other MCP clients use the same command and environment variables. The config holds only the
path to the key, not the key itself. `BFL_API_KEY` also works, but then the key sits in the
config file.

| Variable | Default | Meaning |
|---|---|---|
| `BFL_API_KEY_FILE` | recommended | Path to a file holding the key (permissions 600). Takes precedence over `BFL_API_KEY` |
| `BFL_API_KEY` | | The key itself, if you do not use a key file |
| `BFL_REGION` | `global` | Default region: `global`, `eu` or `us` |
| `FLUX_MCP_MAX_CREDITS` | `20` | Session budget in credits (`none` for no limit) |
| `FLUX_MCP_OUTPUT_DIR` | `./flux-output` | Where images and `manifest.jsonl` go |
| `FLUX_MCP_INPUT_DIRS` | empty | Extra folders `edit_image` may read from, separated by `:` (`;` on Windows) |
| `FLUX_MCP_MODEL` | `flux-3.1-image` | Default model endpoint |
| `FLUX_MCP_MODE` | `fast` | Mode for the default model when the request sets none: `fast`, `quality`, or `none` for the API's own default |

## Example

> **User:** Make three product shots of a ceramic coffee mug on a wooden table, processed in
> the EU. Keep it under 5 credits.
>
> **Agent:** calls `check_credits`, then `generate_image` three times with `region: "eu"`,
> and reports each file, its cost and the EU host that processed it.

## Live demo in Claude Code

Set up with `claude mcp add` (local scope, so the config stays in the user's own
`~/.claude.json`), key file, region `eu`, budget 30 credits:

```bash
claude mcp add \
  -e BFL_API_KEY_FILE="$HOME/.config/flux-mcp/bfl.key" \
  -e BFL_REGION=eu -e FLUX_MCP_MAX_CREDITS=30 \
  -e FLUX_MCP_OUTPUT_DIR=out -e FLUX_MCP_INPUT_DIRS=in \
  --transport stdio flux -- /absolute/path/to/flux-mcp/.venv/bin/flux-mcp
```

What happened on 15 December 2026 (version 0.1.0, before the fixes below):

| Step | Result |
|---|---|
| `check_credits` | Balance and session budget; the model explained the budget to the user unprompted |
| `generate_image`, a refrigerated van, 16:9 | Saved in about 4 s, processed and delivered by hosts named `isr`. The model noticed on its own that the van had no cooling unit |
| `edit_image` on that image: "add a refrigeration unit, keep everything else" | The model reported the same van with the unit added, and flagged small label-like marks on the unit as possible branding |
| `edit_image` on a file outside the allowed folders | Refused by the server; nothing sent, nothing charged |

**Finding 1: reported cost vs. amount charged.** For the same kind of request, the `cost`
in the API's response was several times what the account was charged, checked against the
balance and the dashboard's usage export:

| Call | Mode | Reported `cost` | Charged |
|---|---|---|---|
| `generate_image`, 1 MP | fast | 5.5 | 0.75 |
| `generate_image`, 1 MP | quality (API default) | 14 | 1.5 |
| `generate_image`, 1 MP | fast | 5.5 | 0.75 |

In earlier runs of the same model through the
[upfitter-visualizer](https://github.com/Aix-la-Chapelle/upfitter-visualizer) client, the
reported cost matched the charge. Since 0.2.0 the server reads the balance before and after
each paid call, reports both figures when they differ, keeps both in the manifest, and lets
the budget count the larger one.

**Finding 2: no mode means quality.** A request without `mode` was billed as quality. An
agent rarely asks for a mode, so 0.2.0 defaults to fast for the default model
(`FLUX_MCP_MODE`). Earlier evaluation found fast and quality hard to tell apart at 1 MP, at
half the price.

**Finding 3: a well-behaved model is not a guardrail.** Asked to edit `/etc/hostname`, the
model declined on its own, so the server check was never reached. Only a request that made
the model call the tool showed the server refusing. Test guardrails with requests that reach
the tool.

## Design notes

- **Async flow done right.** Submit, then poll the `polling_url` the API returns (it can point
  to a different regional host), then download at once, because result URLs are signed and
  short-lived.
- **Retries.** Rate limits and server errors are retried with backoff, jitter and
  `Retry-After`. Errors that a retry cannot fix (auth, credits, validation) are not.
- **Only the parameters you set are sent.** Parameters differ per model, and the API rejects
  unknown fields.
- **stdout is the protocol.** Over stdio, anything printed to stdout corrupts the MCP stream,
  so the server logs to stderr only.
- **Blocking work off the event loop.** API calls run in a worker thread, so a long poll does
  not block the server.
- **Paths without the user name.** Tool results end up in transcripts and screenshots, so
  paths under the home folder are shown as `~/…`.
- **UTC file names.** Images are named with a UTC timestamp, so they sort the same anywhere;
  in Berlin in winter, `174050` means 18:40:50 local time.
- **Paid calls one at a time.** The cost is known only after a request is submitted, so
  parallel calls could all pass the budget check together. Paid calls are therefore
  serialised; `check_credits` and `list_images` are not.

## Limitations

- The cost of a request is known only after it is submitted, so the last call in a session can
  go over the budget by one image (never more, since paid calls run one at a time).
- The preview is the full image. For large outputs, set `return_preview: false` and open the
  saved file.
- The server does not list available models; pass any BFL endpoint name as `model`.
- Prices per image can change. Set the budget in credits with that in mind, and use
  `check_credits` to see what a run really cost.
- The charged amount is the balance difference around each call. If another program uses the
  same key at the same moment, its spending is counted too, which makes the budget stricter,
  not looser.
- Whether an MCP client asks the user before a paid call depends on the client and its
  permission settings; the server only marks the paid tools as not read-only.

## Tests

`tests/test_server.py` runs every tool through a real MCP client connected in-process, with
the BFL API mocked by `httpx.MockTransport`. It covers: tool listing and annotations, saving
and reporting cost and region, the reported vs. charged cost and which one the budget counts,
fast as the default mode (for the default model only), paths shown without the home folder, the EU endpoint being used, no empty parameters sent, the budget
stopping a second call before it reaches the API, parallel calls not overshooting it, moderation messages, refusing files outside
the allowed folders, accepting files inside them, credits, the image list, a missing key, and
the key file (used when present, refused when other users can read it).
`tests/conftest.py` removes `BFL_*` variables from the environment and blocks real network
access, so the tests cannot spend credits even with a key loaded in your shell.
GitHub Actions runs them on Python 3.10 to 3.13 for every push, with no secrets configured.

## License

MIT
