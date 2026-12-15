# flux-mcp

[![tests](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml)

An MCP server that lets AI agents (Claude, Cursor or any other MCP client) generate and edit
images with the [Black Forest Labs FLUX API](https://docs.bfl.ai), with the guardrails a paid
API needs when an agent is the one calling it.

> **Status:** `check_credits`, `generate_image` and `edit_image` ran live in Claude Code
> (2.1.347, Linux) against the BFL API; `list_images` only reads the local manifest. All four
> tools and the cost check are covered by 20 automated tests with the API mocked. The live run
> found what the mocks could not: the API reports a cost several times higher than it charges,
> and the balance shows a charge about 80 seconds late. The server handles both, and uses fast
> mode unless asked otherwise; see [Live demo](#live-demo-in-claude-code).

## Why guardrails

An agent that can call a paid image API can also spend money in a loop, send a private file
to an external service, or retry a blocked prompt again and again. The model cannot be
trusted to avoid that on its own, so the server enforces it:

| Risk | What the server does |
|---|---|
| Runaway spending | A credit budget per session (`FLUX_MCP_MAX_CREDITS`). Once it is reached, requests are refused before they reach the API, and the model is told to ask the user. The budget counts the larger of two session totals, the cost the API reported and the drop in the account balance, so it can stop early but not late. |
| Uploading private files | `edit_image` reads local files only from the output folder and folders listed in `FLUX_MCP_INPUT_DIRS`. Any other path is refused. |
| Unclear data location | Region `global`, `eu` or `us` per call or per server. Every result reports the host that processed and delivered it, and the manifest keeps it as evidence. |
| Leaking the API key | The key can live in its own file (`BFL_API_KEY_FILE`), so the MCP client's config holds only a path. A key file that other users can read is refused, as SSH does. The key is sent only to the BFL API; result downloads use a separate HTTP client without it, and request URLs are not logged. |
| Retrying blocked prompts | Moderation, auth, credit and validation errors come back as plain instructions: what happened and what to do next. |

## Tools

| Tool | Cost | What it does |
|---|---|---|
| `generate_image` | credits | Text to image. Saves the file, returns a summary (cost, session spend, region, hosts) and a preview. |
| `edit_image` | credits | Edits an image from an https URL or an allowed local folder with a text instruction. |
| `check_credits` | free | Account balance, this session's reported cost, what the balance was actually charged, and the budget. |
| `list_images` | free | Recent images with cost, region and file path, newest first. |

Tool annotations mark the two paid tools as not read-only and open-world, so MCP clients can
ask the user before calling them.

## Setup

```bash
git clone https://github.com/Aix-la-Chapelle/flux-mcp.git
cd flux-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q            # 20 tests, no API key or credits needed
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
        "FLUX_MCP_MAX_CREDITS": "30",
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

Set the budget with [Finding 1](#live-demo-in-claude-code) in mind: while the API reports
5.5 credits for a fast image that costs 0.75, a budget of 30 allows six fast images (the sixth goes over, see Limitations) that cost 4.5 in total.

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
> the EU.
>
> **Agent:** calls `check_credits`, then `generate_image` three times with `region: "eu"`,
> and reports each file, its cost, the session spend against the budget and the host that
> processed it.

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

What happened on 15 December 2026 (version 0.1.0, before the fixes below). The client ran in
auto mode, so it did not ask before paid calls; the server's limits applied regardless:

| Step | Result |
|---|---|
| `check_credits` | Balance and session budget; the model explained the budget to the user unprompted |
| `generate_image`, a refrigerated van, 16:9 | Saved in about 4 s, processed and delivered by hosts named `isr`. The model noticed on its own that the van had no cooling unit |
| `edit_image` on that image: "add a refrigeration unit, keep everything else" | The model reported the same van with the unit added, and flagged small label-like marks on the unit as possible branding |
| `edit_image` on a file outside the allowed folders | Refused by the server; nothing sent, nothing charged |

**Finding 1: reported cost vs. amount charged.** The API reference describes the `cost` in the
submit response as "Cost in credits for this request". It was several times what the account
was charged. First seen in the demo, then measured with
[`flux-mcp-cost-check`](#measuring-cost-yourself): 13 calls on 15 December 2026, one at a
time, same prompt, 16:9 (about 1 MP), `flux-3.1-image`:

| Mode | Region | Calls | Reported `cost` (each) | Charged (each) |
|---|---|---|---|---|
| fast | eu | 4 | 5.5 | 0.75 |
| fast | global | 3 | 5.5 | 0.75 |
| quality | eu | 3 | 14 | 1.5 |
| quality | global | 3 | 14 | 1.5 |

13 of 13 calls showed the same gap, on both endpoints. The charges match the discounted 1 MP
prices in BFL's release notes and the dashboard's usage export; the reported figures match no
documented price. In earlier runs of the same model and client code through
[upfitter-visualizer](https://github.com/Aix-la-Chapelle/upfitter-visualizer) (13 and 14
December), the reported cost matched the charge.

**Finding 2: the balance shows a charge about 80 seconds later.** In all 13 measured
calls, `/v1/credits` showed the charge 76 to 81 seconds after the image was delivered
(polled every 10 seconds). Version 0.2.0 compared the balance right before and right after
each call and therefore reported "0 charged" for every image. Since 0.2.1 the charge is
measured per session (balance at the first call minus the latest balance) and shown by
`check_credits`; right after a call it says "no charge visible in the balance yet" instead
of 0. The budget counts the larger of the reported total and the charged total.

**Finding 3: agents leave the mode at its default.** As the API reference documents, a request
without `mode` runs, and is billed, as quality. An agent rarely sets a mode, so since 0.2.0 the
server uses fast for the default model unless the request says otherwise (`FLUX_MCP_MODE`). In the
[upfitter-visualizer evaluation](https://github.com/Aix-la-Chapelle/upfitter-visualizer/blob/main/EVALUATION.md),
fast and quality were hard to tell apart at 1 MP, and fast costs half.

**Finding 4: a well-behaved model is not a guardrail.** Asked to edit `/etc/hostname`, the
model declined on its own, so the server check was never reached. Only a request that made
the model call the tool showed the server refusing. Test guardrails with requests that reach
the tool.

## Measuring cost yourself

`flux-mcp-cost-check` repeats the measurement behind Findings 1 and 2 under fixed
conditions: one call at a time, same prompt and size, only mode and region varied,
interleaved repetitions. For each call it records the reported cost, then polls the free
`/v1/credits` endpoint until the balance drops and holds, which gives the amount charged and
how long the balance took to show it.

```bash
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check            # fast+quality x eu+global x 3
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check --modes fast --regions eu --reps 1
```

It shows the expected charge and asks before spending. The balance belongs to the whole
account, so nothing else may use the account during a run. Results go to `cost-check/`
(ignored by git) as a CSV without URLs or keys; cross-check the total with the usage export
in the BFL dashboard.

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
- The charged amount is the drop in the account balance since the session's first call. If
  another program uses the same key meanwhile, its spending is counted too, which makes the
  budget stricter, not looser.
- Whether an MCP client asks the user before a paid call depends on the client and its
  permission settings; the server only marks the paid tools as not read-only.

## Tests

Run `pytest -q`. No API key or credits are needed.

- `tests/test_server.py` runs every tool through a real MCP client connected in-process, with
  the BFL API mocked by `httpx.MockTransport`. It covers tool listing and annotations; saving
  an image and reporting its cost, region and hosts; the EU endpoint; no empty parameters
  sent; fast as the default mode, for the default model only; the budget stopping a call
  before it reaches the API, also when the balance shows more than was reported; parallel
  calls not overshooting it; reported vs. charged cost, including a balance that updates
  late; moderation messages; the folder allowlist; paths shown without the home folder;
  credits; the image list; a missing key; and the key file.
- `tests/test_cost_check.py` runs the cost check against a mocked API whose balance shows each
  charge late, and checks that a charge that never appears is reported as unknown, not as 0.
- `tests/conftest.py` removes `BFL_*` variables from the environment and blocks real network
  access, so the tests cannot spend credits even with a key loaded in your shell.

GitHub Actions runs the tests on Python 3.10 to 3.13 for every push, with no secrets
configured.

## License

MIT
