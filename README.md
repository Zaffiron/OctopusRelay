# RelayMind

Local controller for RelayMind Design v1.1. Requires Python 3.10+,
Git and a POSIX filesystem with advisory locks. No dependencies or API keys.
Only `check` needs one more program, bubblewrap.
Use a trusted local Git repository with at least one commit.

From this checkout, try a disposable project:

```sh
demo=$(mktemp -d)
git init -q "$demo"
git -C "$demo" -c user.name=Demo -c user.email=demo@example.org commit --allow-empty -qm base
python3 -m relaymind --repo "$demo" plan "Demo" --step "First" --step "Second"
python3 -m relaymind --repo "$demo" run 1
python3 -m relaymind --repo "$demo" events 1
git -C "$demo" log --all --oneline --stat
```

Use `list` to recover project IDs. Use `status 1`, `pause 1` or `resume 1`
with the same repo option. Pause takes effect between batches. Repeating
`run 1` after interruption reconciles pending work. Repeating `plan` creates
a new project. Inspect results with `git show <revision>` using the reported
checkpoint hash.

The supplied steps become a dependency chain, defaulting to the goal. The mock worker writes each objective plus a newline
to a new `relaymind-output/task-<id>.txt`. The controller checks exact bytes
and the changed path. No AI, repository tests, shell commands from workers,
or cloud requests are involved in offline projects. Keep secrets out of inputs. Objectives are
stored in plaintext and committed to Git.

## AI supervisor

A zero-cost project planned without `--step` gets its tasks from an AI
supervisor. `plan` only stores the goal. The next `run` sends the goal to the
preferred eligible route, under the same privacy, pricing and quota rules as
any other request, then runs the accepted tasks. Pass `--step` to set the tasks
yourself and spend no request on planning.

The supervisor returns a JSON proposal with a plan version, tasks, dependencies,
acceptance criteria, rationale and risks. The controller rejects a proposal with
missing or extra fields, a wrong version, more than 20 tasks, an objective that
is over 1024 bytes or not a single line, a credential pattern, or a dependency
on anything but an earlier task. It then accepts the plan and its tasks in one
transaction. A supervisor out of quota is replaced by the next eligible route,
and so is one whose proposal is rejected. After three rejected proposals the
project stops with `NEEDS_REVIEW`. Rejected text stays in local SQLite. Once a
plan is accepted, its tasks need no supervisor.

`status` shows the accepted proposal. The controller does not check the
supervisor's own acceptance criteria yet: workers still return the objective
as text, and that is what it verifies. Plan revision, escalation and consensus
belong to Phase 3.

## Zero-cost routing simulation

In the disposable repository above, create a second project to exercise Phase 2.

```sh
python3 -m relaymind --repo "$demo" plan "Routing demo" --routing zero-cost
python3 -m relaymind --repo "$demo" run 2 --simulate-providers
python3 -m relaymind --repo "$demo" events 2
```

The primary simulator returns a 429. The backup plans the project and completes
its task from the same Git checkpoint. Both adapters run locally. Existing projects and new plans
default to offline execution. Zero-cost projects require eligible routes on each
run. The Python controller accepts trusted adapters through its `routes` argument.

The router requires an explicitly approved free model, current pricing and
privacy reviews, disabled paid fallback, and a known request budget. Projects
default to private. Private and confidential objectives require approval for their
classification and documented data handling. The router rejects secret
classifications and common credential patterns. Use accurate classifications and
keep secrets out of objectives. Only the objective and classification go to the
adapter.

The SQLite ledger reserves capacity before dispatch and reconciles actual usage
when reported. Quotas are rolling windows scoped to a route within a repository,
with one configured route per provider. Interrupted requests consume their
estimated usage conservatively. Partial provider output stays in local SQLite
as a bounded draft and stays outside checkpoints and events.

When every route is unavailable, the CLI exits with a pending task. A
`RETRY_WAIT` task reports `retry_at` as Unix seconds in `status`. Run the project
again at or after that time, or pass `--wait-for-quota` to `run` or `resume` to
stay in the foreground and recheck at the next known reset. The wait releases
the repository lease. A separate `pause` command ends the wait, and Ctrl-C
leaves the pending task available for the next run. `BLOCKED` indicates that
currently configured routes offer no known retry time, so the foreground
command returns. Inspect `events` for the reasons. Access denials and
429s with unknown reset times park the affected route persistently. Operator
controls for clearing those conditions are pending.

## Groq and OpenRouter

Live routes require a trusted local JSON file passed to `run` or `resume` with
`--provider-config /path/to/routes.json`. The controller ships with an empty
live registry. Each entry covers the exact account, model and, for OpenRouter,
downstream provider or endpoint slug. The operator verifies availability,
provider-enforced free-only billing, quotas, allowed automation and applicable
privacy terms, and records references and expiry timestamps. The controller
checks that evidence before dispatch. Keep the API keys in your runtime secret
bindings as `GROQ_API_KEY` and `OPENROUTER_API_KEY`, scoped to
`api.groq.com` and `openrouter.ai` respectively.

The following example deliberately uses placeholders and expired reviews.
Replace them only after verifying the actual route. To configure Groq, use
`"provider": "groq"`, the exact model ID and omit `endpoint`.

```json
[
  {
    "provider": "openrouter",
    "account": "reviewed-account-id",
    "model": "publisher/model:free",
    "endpoint": "reviewed-provider/endpoint",
    "priority": 10,
    "pricing": {
      "reference": "Reference for the account and endpoint billing review",
      "valid_until": 1,
      "provider_enforced_free_only": true
    },
    "privacy": {
      "reference": "Reference for the provider and downstream privacy review",
      "valid_until": 1,
      "no_sale": true,
      "automation_allowed": true,
      "approved_classification": "public"
    },
    "context_bytes": 1024,
    "token_limits": {"prompt": 2048, "completion": 128},
    "quotas": {
      "requests": {"limit": 5, "window_seconds": 60},
      "tokens": {"limit": 20000, "window_seconds": 60}
    }
  }
]
```

- Groq has no request-level zero-price setting. The API key must belong to the
  reviewed organization with provider-enforced free-only access. Remove the
  route if that organization's billing changes. Compound models are excluded.
- OpenRouter requires an exact `:free` model, one reviewed downstream slug,
  zero price caps, collection denied and zero data retention. Verify that the
  reviewed account has paid add-ons disabled. An unexpected model or cost
  response parks the route and discards the output.
- `"plan_format": "json_schema"` makes the provider enforce the shape of a
  plan. The default, `json_object`, works with more models. An OpenRouter endpoint
  must list `response_format`, or `structured_outputs` for `json_schema`, among
  its supported parameters to act as supervisor.
- On Groq, prefer `json_schema` with `openai/gpt-oss-20b`. In the live test of
  2026-12-29 one of its 7 plans in `json_object` mode left out required fields and
  was rejected. All 6 plans in `json_schema` mode were valid. The sample is small.
- A planning request reserves about 1,300 tokens more than the configured
  limits, for its longer instructions. Reasoning models spend part of the
  completion limit on thinking, so 2048 is a safer value for them than 128.
- Use one entry per provider. Larger priority values are preferred. Set quotas
  conservatively for the account's other usage. Set the prompt token limit to
  a verified upper bound for the allowed input bytes, including the system
  message and chat framing. The adapter reserves that bound plus the configured
  completion limit and reconciles provider token usage.
- For private or confidential data, the review also needs explicit approval for
  that classification, `no_training: true`, and reviewed `retention_days`,
  `subprocessors`, `region` and `deletion` values. OpenRouter review covers
  the router and downstream service. Secret objectives are blocked.

The adapters exercise the current Phase 1 text acceptance contract. They ask for
the objective verbatim and add the final newline if the model leaves it out. The
controller validates every byte before creating a checkpoint. Cloud tests use mocked HTTP responses.

Live status on 2026-12-29, with free accounts and public text: Groq planned and
completed projects. OpenRouter accepted the key, but the only free text model with
zero data retention (`z-ai/glm-5.3:free` at `decart/fp4`) answered every request with
a 429, so its answers and cost evidence are not confirmed live.

## Sandboxed checks

`check` runs one command on a copy of a commit, cut off from the rest of the
computer. It is the first part of Phase 3: code written by an AI worker will be
tested this way before it is accepted. Workers do not write code yet.

```sh
python3 -m relaymind --repo /path/to/project check "python3 -m unittest"
```

It prints the result as JSON and exits with 0 only if the command passed.
`status` is `passed`, `failed`, `timeout` or `memory`. A sandbox that cannot start
is an error, never a test result. You choose the command. It is split into words
and no shell reads it.

The sandbox needs [bubblewrap](https://github.com/containers/bubblewrap) 0.8 or
newer (`sudo apt install bubblewrap` on Ubuntu 24.04 or Debian 12, also inside WSL) on
an x86-64 or 64-bit ARM Linux. Without it, `check` refuses to run. If Ubuntu blocks
it with a "uid map" error, install `apparmor-profiles`, copy
`/usr/share/apparmor/extra-profiles/bwrap-userns-restrict` to `/etc/apparmor.d/`
and load it with `sudo apparmor_parser -r`.

What the command can use:

- A throwaway copy of the commit in `/work`, without Git history, and an empty
  `/tmp`. Uncommitted changes are not included. Submodules are empty folders.
- Programs installed under `/usr`, read-only. Show anything else, such as a
  virtual environment, with `--read-only PATH`. A path that contains the home
  folder or the repository's Git data is refused.
- Its own `localhost`. There is no other network, so dependencies must be
  installed beforehand.

It has no access to the home folder, the repository, API keys, environment
variables or kernel keyrings. Limits are 300 seconds (`--timeout`), 2048 MiB of memory
(`--memory`), 512 MiB each for `/work` and `/tmp`, 256 processes, and the last
64 KiB of output.

Know its limits. The sandbox shares the kernel, so it does not stop a kernel
exploit. Total memory is sampled ten times a second, so a burst can briefly exceed
it. The run also stops when the computer has less than 256 MiB available. A
passing exit code comes from the code under test, so hostile code can claim to
pass: changes to tests need their own check.

## Recovery

Each repository has one local controller lease (flock), released on exit.
SQLite WAL state lives under the common Git directory in `relaymind/state.db`.
The controller fences attempts, builds commits using an isolated temporary
Git index, persists PREPARED evidence, then advances a dedicated
`refs/relaymind/<uuid>` ref with compare-and-swap. HEAD, the user's index
and working files stay untouched. Completion and its event share a transaction.
Interrupted pre-prepare attempts are requeued. An already published revision
is recognized by ancestry. A conflicting ref stops execution for manual
inspection. Keep the database and refs together. Normal clones omit local
state. Avoid pruning Git objects during interrupted work, since a prepared
commit can still be unreachable.

Run `python3 -m unittest -v` from this checkout. Tests use temporary Git
repositories and SIGKILL to exercise crash boundaries. These cover process
termination, not disk loss or power failure.

Future work includes live account qualification, account-wide quota enforcement
across models and repositories, workers that write code and are checked in the
sandbox, automated conflict resolution and the desktop interface. The current
lease serializes local batches and does not support distributed workers or timeout-based takeover.

## Development with ZCD

With the ZCD toolkit checked out beside OctopusRelay and Node.js 22 or newer,
install the toolkit's locked dependencies once. Run these commands from the
OctopusRelay root.

```sh
npm --prefix ../zaffirons-compounding-development ci --ignore-scripts
node ../zaffirons-compounding-development/bin/zcd.js check:config
node ../zaffirons-compounding-development/bin/zcd.js verify --base main
python3 -m unittest -v
```

The project configuration runs each affected Python test file with
`python3 -m unittest`. Run the full discovery suite before opening a PR.
