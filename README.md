# flux-mcp

[![tests](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml)

An MCP server that lets AI agents (Claude, Cursor or any other MCP client) generate and edit
images with the [Black Forest Labs FLUX API](https://docs.bfl.ai), with the guardrails a paid
API needs when an agent is the one calling it.

> **Status (0.3.0):** `check_credits`, `generate_image` and `edit_image` ran live in Claude
> Code (2.1.347, Linux) against the BFL API on 15 December 2026, with version 0.1.0;
> `list_images` only reads the local manifest. 34 automated tests run against a mocked API.
> The live runs and an independent review led to the changes in 0.2 and 0.3; see
> [What the live runs showed](#what-the-live-runs-showed).

## Why guardrails

An agent that can call a paid image API can also spend money in a loop, send a private file
to an external service, or retry a blocked prompt again and again. The model cannot be
trusted to avoid that on its own, so the server enforces it:

| Risk | What the server does |
|---|---|
| Runaway spending | A credit budget per session (`FLUX_MCP_MAX_CREDITS`), checked before every paid call. Each task counts with its settled cost if the API returns one, otherwise with the cost in the submit response; a task that fails after it was submitted still counts (except moderation, which BFL documents as not charged). The drop in the account balance is a second check, and the budget counts whichever total is larger. |
| Charging twice | A submit is retried only when it cannot have created a task: a rate limit (429) or a connection that was never made. After a read timeout or a server error the task may exist, so the server stops, tells the user to check the dashboard, and refuses further paid calls in that session. |
| Uploading private files | `edit_image` reads local files only from the output folder and folders listed in `FLUX_MCP_INPUT_DIRS`, and accepts only https URLs. Any other path is refused. |
| Data location | Endpoint `global`, `eu` or `us` per call or per server. `eu` is refused for models BFL does not yet host in EU/EEA regions (FLUX 3.1, per its integration guide). Every result records the endpoint used and the hosts that processed and delivered it. |
| Leaking the API key | The key can live in its own file (`BFL_API_KEY_FILE`), so the MCP client's config holds only a path; a key file that other users can read is refused, as SSH does. The key is sent only to BFL hosts (`*.bfl.ai`) over https, even if a response names another host; result downloads use a separate HTTP client without it, and request URLs are not logged. |
| Retrying blocked prompts | Moderation, auth, credit and validation errors come back as plain instructions: what happened and what to do next. |

## Tools

| Tool | Cost | What it does |
|---|---|---|
| `generate_image` | credits | Text to image. Saves the file, returns a summary (cost, session spend, endpoint, hosts) and a preview. |
| `edit_image` | credits | Edits an image from an https URL or an allowed local folder with a text instruction. |
| `check_credits` | free | Account balance, this session's per-task costs, what the balance shows as charged, and the budget. |
| `list_images` | free | Recent images with cost, endpoint, processing host and file path, newest first. |

Tool annotations mark the two paid tools as not read-only and open-world, so MCP clients can
ask the user before calling them. Whether they do depends on the client and its settings.

## Setup

```bash
git clone https://github.com/Aix-la-Chapelle/flux-mcp.git
cd flux-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q            # 34 tests, no API key or credits needed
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
        "BFL_REGION": "global",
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
config file. For EU/EEA-only processing, set `BFL_REGION` to `eu` together with an EU-hosted
model in `FLUX_MCP_MODEL`; BFL's integration guide names FLUX 3 and FLUX.2 as examples.

| Variable | Default | Meaning |
|---|---|---|
| `BFL_API_KEY_FILE` | recommended | Path to a file holding the key (permissions 600). Takes precedence over `BFL_API_KEY` |
| `BFL_API_KEY` | | The key itself, if you do not use a key file |
| `BFL_REGION` | `global` | Default endpoint: `global`, `eu` or `us` |
| `FLUX_MCP_MAX_CREDITS` | `20` | Session budget in credits (`none` for no limit) |
| `FLUX_MCP_OUTPUT_DIR` | `./flux-output` | Where images and `manifest.jsonl` go |
| `FLUX_MCP_INPUT_DIRS` | empty | Extra folders `edit_image` may read from, separated by `:` (`;` on Windows) |
| `FLUX_MCP_MODEL` | `flux-3.1-image` | Default model endpoint |
| `FLUX_MCP_MODE` | `fast` | Mode for the default model when the request sets none: `fast`, `quality`, or `none` for the API's default (quality) |
| `FLUX_MCP_RESOLUTION` | `1MP` | Resolution for the default model when the request sets no size; `auto` leaves it to the API |

## Example

> **User:** Make three product shots of a ceramic coffee mug on a wooden table.
>
> **Agent:** calls `check_credits`, then `generate_image` three times, and reports each file,
> its cost, the session spend against the budget and the host that processed it.

## What the live runs showed

**Setup.** Claude Code with `claude mcp add` (local scope, so the config stays in the user's own
`~/.claude.json`), the key file and a 30-credit budget. On 15 December 2026, version 0.1.0:

| Step | Result |
|---|---|
| `check_credits` | Balance and session budget; the model explained the budget to the user unprompted |
| `generate_image`, a refrigerated van, 16:9 | Saved in about 4 s. The model noticed on its own that the van had no cooling unit |
| `edit_image` on that image: "add a refrigeration unit, keep everything else" | The model reported the same van with the unit added, and flagged small label-like marks on the unit as possible branding |
| `edit_image` on a file outside the allowed folders | Refused by the server; nothing sent, nothing charged |

The client ran in auto mode, so it did not ask before paid calls; the server's limits applied
regardless. Four things came out of it, measured afterwards with
[`flux-mcp-cost-check`](#measuring-cost-yourself):

**1. With `resolution: auto`, the submit response quotes the 4K price.** The API reference
describes the `cost` in the submit response as "Cost in credits for this request". For
`flux-3.1-image` at 16:9, one call at a time on the same account:

| `resolution` | Mode | Calls | `cost` in submit response | Charged (balance drop) | Image size |
|---|---|---|---|---|---|
| not set (`auto`, the default) | fast | 9 | 5.5 | 0.75 | 1.0 MP (measured in 1 call) |
| not set (`auto`, the default) | quality | 8 | 14 | 1.5 | 1.0 MP (measured in 1 call) |
| `1MP` | fast | 1 | 0.75 | 0.75 | 1.0 MP (`output_mp`) |
| `1MP` | quality | 1 | 1.5 | 1.5 | 1.0 MP (`output_mp`) |
| `2MP` | fast | 1 | 1.2 | 1.2 | 2.0 MP (measured) |
| `4k` | fast | 1 | 5.5 | 5.5 | 16.8 MP (measured) |

With an explicit resolution, the quote and the charge were identical: 1.2 credits is the
discounted fast price of BFL's 1.5K tier (about 2 MP), 5.5 the 4K price. With `auto`, the
quote was exactly the 4K price (5.5 fast, 14 quality), while the images came out at 1 MP and
were charged the 1 MP price (0.75 and 1.5). For the first 13 calls, the dashboard's usage
export shows the same charges. Why `auto` quotes the top tier is not documented; an upper
bound quoted before the size is chosen is the obvious reading, but only BFL can confirm it.
`get_result` documents a settled cost ("Settled cost in credits for this request"), but none
of the 8 calls that checked for it returned one, including 4 that read the result again after
the charge had appeared in the balance. Since 0.3.0 the server sends `resolution: 1MP` for the
default model unless the request sets a size, and prefers the settled cost whenever the API
returns it.

**2. The balance shows a charge 67 to 85 seconds later.** In all 21 measured calls,
`/v1/credits` first showed the charge 67 to 85 seconds after the image was delivered, polled
every 10 seconds (so the true delay is up to 10 seconds shorter). A first version compared the
balance right before and after each call and saw "0 charged" every time. The balance is
therefore only a session-level safety net, not a per-call measurement.

**3. Agents leave the defaults alone.** As documented, a request without `mode` runs as
quality, and without `resolution` as `auto`. An agent rarely sets either, so the server sets
fast and 1MP for the default model unless the request says otherwise. In the
[upfitter-visualizer evaluation](https://github.com/Aix-la-Chapelle/upfitter-visualizer/blob/main/EVALUATION.md),
fast and quality were hard to tell apart at 1 MP, and fast costs half.

**4. The EU endpoint accepted FLUX 3.1.** The demo used `api.eu.bfl.ai` with `flux-3.1-image`.
The requests completed, processed and delivered by hosts named `isr`, although BFL's
integration guide says FLUX 3.1 is not yet hosted in EU/EEA regions. A user who sets the EU
endpoint for data residency gets no warning, so since 0.3.0 the server refuses that
combination and names the alternatives.

**And a lesson about testing guardrails:** asked to edit `/etc/hostname`, the model declined on
its own, so the server check was never reached. Only a request that made the model call the
tool showed the server refusing. Guardrails have to be tested with requests that reach them.

## Measuring cost yourself

`flux-mcp-cost-check` repeats the measurement under fixed conditions: one call at a time, the
same prompt, aspect ratio and resolution, only mode and region varied, interleaved
repetitions. For each call it records the cost in the submit response, the settled cost in
`get_result` if present (at "Ready" and again after the charge appears), the image's measured
pixel size, and the amount charged, by polling the free `/v1/credits` endpoint until the
balance drops and holds.

```bash
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check                        # fast+quality x eu+global x 3, 1MP
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check --regions global --reps 1 --resolution auto
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check --modes fast --regions global --reps 1 --resolution 4k
```

It shows the expected charge and asks before spending. The balance belongs to the whole
account, so nothing else may use the account during a run, and a charge that settles in
several steps would not be measured correctly. Results go to `cost-check/` (ignored by git)
as a CSV without URLs or keys; cross-check the total with the usage export in the BFL
dashboard. The model version is left at the API's default.

## Design notes

- **Async flow done right.** Submit, then poll the `polling_url` the API returns (it can point
  to a different regional host), then download at once, because result URLs are signed and
  short-lived.
- **Retries.** Reads are retried on rate limits, server errors and network errors, with
  backoff, jitter and `Retry-After`. A paid submit is retried only when it cannot have
  created a task (see the table above). Errors that a retry cannot fix (auth, credits,
  validation) are never retried.
- **Only the parameters you set are sent**, plus the mode and resolution defaults for the
  default model. Parameters differ per model, and the API rejects unknown fields.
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

- The budget is checked before each paid call, and a task's cost is known only after it is
  submitted, so the call that crosses the limit still runs: a session can end up to one task
  over the budget.
- A submit whose outcome is unknown (a read timeout or a server error after sending) ends the
  session's paid calls; restart the server after checking the dashboard.
- The balance-based check counts everything charged to the account since the session's first
  call, including other programs using the same account, which makes the budget stricter,
  not looser.
- The list of models not hosted in the EU is taken from BFL's integration guide as of
  15 December 2026 and has to be kept up to date by hand.
- The preview is the full image. For large outputs, set `return_preview: false` and open the
  saved file.
- The server does not list available models; pass any BFL endpoint name as `model`.

## Tests

Run `pytest -q`. No API key or credits are needed. The mocks encode the API behaviour observed
in the live runs; they test this code, not the API.

- `tests/test_server.py` runs every tool through a real MCP client connected in-process, with
  the BFL API mocked by `httpx.MockTransport`. It covers: tool listing and annotations; saving
  an image and reporting its cost, endpoint and hosts; settled vs. submit cost; the budget
  stopping a call before it reaches the API, including after a failure following a submit and
  when the balance shows more than was reported; no retry of a submit that may have been
  accepted (read timeout, 5xx), a retry when no connection was made; parallel calls; the
  default mode and resolution, for the default model only; `eu` refused for FLUX 3.1; the key
  never sent to a non-BFL host; `No Card Generated` as a final status; moderation messages; the
  folder allowlist, including `..` and symlink escapes and `http://` URLs; paths without the
  home folder; credits; the image list, including an unreadable manifest line; a missing key;
  and the key file.
- `tests/test_cost_check.py` runs the cost check against a mocked API whose balance shows each
  charge late, checks that a charge that never appears is reported as unknown, not as 0, and
  that `--resolution auto` sends no resolution.
- `tests/conftest.py` removes `BFL_*` variables from the environment and blocks real network
  access, so the tests cannot spend credits even with a key loaded in your shell.

GitHub Actions runs the tests on Python 3.10 to 3.13 for every push, with no secrets
configured.

## License

MIT
