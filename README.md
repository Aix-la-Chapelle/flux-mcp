# flux-mcp

[![tests](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/Aix-la-Chapelle/flux-mcp/actions/workflows/tests.yml)

Lets AI agents make images without surprise bills or leaked files. It is an MCP server that connects
Claude, Cursor or any other MCP client to the [Black Forest Labs FLUX API](https://docs.bfl.ai), and
puts a budget, size limits and file access rules between the agent and your money and data.

*One of three projects with one idea: AI does the work, code sets the limits, a person decides, and I measure whether it works. [1. Make it useful (upfitter-visualizer)](https://github.com/Aix-la-Chapelle/upfitter-visualizer) · **2. Make it safe (flux-mcp)** · [3. Make it allowed (ai-act-gdpr-check)](https://github.com/Aix-la-Chapelle/ai-act-gdpr-check)*

> **Status (0.4.0):** `check_credits`, `generate_image` and `edit_image` ran live in Claude
> Code (2.1.347, Linux) against the BFL API on 15 December 2026, with version 0.1.0;
> `list_images` only reads the local manifest. Versions 0.2 to 0.4 came out of those live runs
> and two independent reviews; they are covered by 43 automated tests against a mocked API,
> not by a new live run. See [What the live runs showed](#what-the-live-runs-showed).

## Why guardrails

An agent that can call a paid image API can also spend money in a loop, send a private file
to an external service, or retry a blocked prompt again and again. The model cannot be
trusted to avoid that on its own, so the server enforces it:

| Risk | What the server does |
|---|---|
| Runaway spending | A credit budget per session (`FLUX_MCP_MAX_CREDITS`), checked before every paid call, plus a size limit per image (`FLUX_MCP_MAX_MP`, default 4.2 MP) that caps what a single call can cost. Each task counts with its settled cost if the API returns one, otherwise with the cost in the submit response. A task that fails after it was submitted still counts, except moderation: BFL's pricing page says "Failed or moderated requests are not charged". The drop in the account balance is a second check (top-ups are taken into account), and the budget counts whichever total is larger. |
| Charging twice | A submit is retried only when it cannot have created a task: a rate limit (429) or a connection that was never made. After a read timeout or a server error the task may exist, so the server stops, tells the user to check the dashboard, and refuses further paid calls in that session. This puts safety before availability: BFL's error docs suggest retrying a 503 after a moment, but without an idempotency key the server cannot tell whether the first attempt created a task. |
| Uploading private files | `edit_image` reads local files only from the output folder and folders listed in `FLUX_MCP_INPUT_DIRS`, and accepts only https URLs. Any other path is refused. |
| Data location | Endpoint `global`, `eu` or `us` per call or per server. The EU endpoint is refused for models BFL does not yet host in EU/EEA regions (FLUX 3.1, per its integration guide); the check looks at the actual endpoint URL, so `BFL_BASE_URL` cannot route around it. Every result records the endpoint used and the hosts that processed and delivered it. |
| Leaking the API key | The key can live in its own file (`BFL_API_KEY_FILE`), so the MCP client's config holds only a path; a key file that other users can read is refused, as SSH does. The key is sent only to BFL hosts (`*.bfl.ai`) over https: the base URL, including one set with `BFL_BASE_URL`, must be such a host, and so must every polling URL a response names. Result downloads use a separate HTTP client without the key, and request URLs are not logged. |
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
pytest -q            # 43 tests, no API key or credits needed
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
| `FLUX_MCP_MAX_MP` | `4.2` | Largest image one call may request, in megapixels (`none` for no limit). `auto` and other unknown sizes count as 4K (16.8 MP) |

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
regardless. Five things came out of it, measured afterwards with
[`flux-mcp-cost-check`](#measuring-cost-yourself) on `flux-3.1-image`, one call at a time on
an otherwise idle account, with one prompt at 16:9:

**1. The settled cost was not returned.** The `get_result` reference documents a response
variant with a `cost` field, "Settled cost in credits for this request". For FLUX 3 Video,
BFL's release notes (4 August 2026) describe the same design: the final polling response
includes the settled cost. For images, none of the 8 calls that checked for it returned one,
including 4 that read the result again after the charge had appeared in the balance. Without
it, the only per-task figure is the one in the submit response.

**2. With `resolution: auto`, the submit figure is the 4K price.** The API reference describes
the `cost` in the submit response as "Cost in credits for this request".

| `resolution` | Mode | Calls | `cost` in submit response | Charged (balance drop) | `output_mp` in submit response | Image size measured |
|---|---|---|---|---|---|---|
| not set (`auto`, the default) | fast | 9 | 5.5 | 0.75 | none | 1.0 MP (1 call) |
| not set (`auto`, the default) | quality | 8 | 14 | 1.5 | none | 1.0 MP (1 call) |
| `1MP` | fast | 1 | 0.75 | 0.75 | 1.0 | not measured |
| `1MP` | quality | 1 | 1.5 | 1.5 | 1.0 | not measured |
| `2MP` | fast | 1 | 1.2 | 1.2 | 2.0 | 2.0 MP |
| `4k` | fast | 1 | 5.5 | 5.5 | 16.8 | 16.8 MP |

With an explicit resolution, the figure and the charge were identical, and both match BFL's
pricing page during the launch discount (1.2 credits is the 1.5K tier, about 2 MP; 5.5 the 4K
tier). With `auto`, the figure was exactly the 4K price (5.5 fast, 14 quality) and the
response gave no output size; the images that were measured came out at 1 MP, and every
`auto` call was charged the 1 MP price. For the first 13 calls, the dashboard's usage export
shows the same charges. So the billing was right; what is undocumented is the meaning of the
submit figure with `auto`, most likely an upper bound quoted before the size is chosen (my
reading; only BFL can confirm it). With one prompt, this does not show what `auto` does for
prompts that call for larger images. Since 0.3.0 the server sends `resolution: 1MP` for the
default model unless the request sets a size, and prefers the settled cost whenever the API
returns it.

**3. The balance shows a charge 67 to 85 seconds later.** In all 21 measured calls,
`/v1/credits` first showed the charge 67 to 85 seconds after the image was delivered, polled
every 10 seconds (so the true delay is up to 10 seconds shorter). A first version compared the
balance right before and after each call and saw "0 charged" every time. The balance is
therefore only a session-level safety net, not a per-call measurement.

**4. Agents leave the defaults alone.** As documented, a request without `mode` runs as
quality, and without `resolution` as `auto`. An agent rarely sets either, so the server sets
fast and 1MP for the default model unless the request says otherwise. In the
[upfitter-visualizer evaluation](https://github.com/Aix-la-Chapelle/upfitter-visualizer/blob/main/EVALUATION.md),
fast and quality were hard to tell apart at 1 MP, and fast costs half.

**5. The EU endpoint accepted FLUX 3.1.** The demo used `api.eu.bfl.ai` with `flux-3.1-image`.
The requests completed, processed and delivered by hosts named `isr`, although BFL's
integration guide says FLUX 3.1 is not yet hosted in EU/EEA regions. A hostname shows a
cluster, not a country, so where `isr` is remains open; but a user who sets the EU endpoint
for data residency gets no warning. Since 0.3.0 the server refuses that combination and names
the alternatives.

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
BFL_API_KEY_FILE=~/.config/flux-mcp/bfl.key flux-mcp-cost-check                        # fast+quality x global+us x 3, 1MP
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
  submitted, so the call that crosses the limit still runs. The overshoot is at most one image
  of up to `FLUX_MCP_MAX_MP` megapixels: with the default 4.2 MP, a 2K image, $0.06 at list
  price in quality mode (half that during the launch discount).
- A submit whose outcome is unknown (a read timeout or a server error after sending) ends the
  session's paid calls, even where a retry would have been safe; restart the server after
  checking the dashboard.
- The balance-based check counts everything charged to the account since the session's first
  call, including other programs using the same account, which makes the budget stricter,
  not looser. A charge that settles in several steps is still counted, but late.
- The list of models not hosted in the EU is taken from BFL's integration guide as of
  15 December 2026 and has to be kept up to date by hand.
- `bfl.py` is a copy of the client in upfitter-visualizer; fixes are made in both. A shared
  package would be cleaner.
- The preview is the full image. For large outputs, set `return_preview: false` and open the
  saved file.
- The server does not list available models; pass any BFL endpoint name as `model`.

## Tests

Run `pytest -q`. No API key or credits are needed. The mocks encode the API behaviour observed
in the live runs; they test this code, not the API.

- `tests/test_server.py` runs every tool through a real MCP client connected in-process, with
  the BFL API mocked by `httpx.MockTransport`. It covers: tool listing and annotations; saving
  an image and reporting its cost, endpoint and hosts; settled vs. submit cost; the budget
  stopping a call before it reaches the API, including after a failure following a submit, a
  failed file write, a top-up, and a balance that shows more than was reported; the size limit
  per image (`4k`, `auto`, large width × height); no retry of a submit that may have been
  accepted (read timeout, 5xx), a retry when no connection was made; parallel calls; the
  default mode and resolution, for the default model only; the EU endpoint refused for
  FLUX 3.1, also via `BFL_BASE_URL`; base URLs and polling hosts limited to https `*.bfl.ai`; a
  redirect on download treated as an error; `No Card Generated` as a final status; moderation
  messages; the folder allowlist, including `..` and symlink escapes and `http://` URLs; paths
  without the home folder; credits; the image list, including an unreadable manifest line; a
  missing key; and the key file.
- `tests/test_cost_check.py` runs the cost check against mocked APIs whose balance shows each
  charge late, with and without a settled cost; checks that a charge that never appears is
  reported as unknown, not as 0, that a balance that never settles stops the measurement, that
  `--resolution auto` sends no resolution, and that image sizes are read correctly.
- `tests/conftest.py` removes `BFL_*` variables from the environment and blocks real network
  access, so the tests cannot spend credits even with a key loaded in your shell.

GitHub Actions runs the tests on Python 3.10 to 3.13 for every push, with no secrets
configured.

## Disclaimer

Personal project, not affiliated with or endorsed by Black Forest Labs. FLUX and other names belong to
their owners. The limits reduce the risk of unwanted costs and uploads but cannot rule it out (see
[Limitations](#limitations)), so keep an eye on your account. Prices and API behaviour can change.

## License

MIT
