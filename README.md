# RelayMind

Local controller for RelayMind Design v1.1. Requires Python 3.10+,
Git and a POSIX filesystem with advisory locks. No dependencies or API keys.
Only `check` and projects that change code need one more program, bubblewrap.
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

## Open it with a double-click

| System | Double-click | First time |
| --- | --- | --- |
| Windows | `Octopus Relay.bat` | It runs in WSL, the Linux inside Windows. If that or Ubuntu is missing, the window installs it after you press Enter. Have at least 5 GB free on drive C |
| Mac | `Octopus Relay.command` | If macOS refuses, allow it under System Settings, Privacy & Security, Open Anyway. AI models cannot change code on a Mac yet, because the sandbox needs Linux |
| Linux | `Octopus Relay.command`, with "Run as a program" in its menu | |

It opens a page in your browser. Keep the other window open while you use it. On Ubuntu and Debian, also
inside WSL, it offers to install missing programs. Double-clicking again restarts it:
the old window ends, accepted work stays, and projects that were running go on.
The window shows each step with its time, everything that Linux and the installer say, and what went wrong if something does.
Only the Linux start was tested, so tell us if another one fails.

On the page you can:

- **Choose a folder:** a Git repository on this computer, or a new empty one. On Windows the usual folder window opens.
- **Create a project:** say what should be done, how private it is, and which command tests the code.
- **Follow it:** the progress, the order of the tasks, who works on each and who approved it. You can run, pause and resume it.
- **Choose what happens when an AI gets a task wrong twice:** a different model takes over, or it stops for you.
- **Try a stopped task again**, with a hint that the AI models get to read.
- **Do a task in any AI chat, or approve a change yourself.** See [below](#use-your-own-ai-chat-or-approve-a-change-yourself).
- **Read the result and put it into your files.** That merges it into the folder's current branch, and changes nothing if it does not fit
  or would replace a file that Git does not keep, such as one that `.gitignore` lists. Move or rename that file first then.
- **Manage AI services:** add, change, turn off or remove them, and see whether each is ready, which data it may see
  and what is left of its quotas. These count the use in the chosen folder only. You confirm the free plan and the terms yourself, for 90 days at a time.
- **Compare the AI models** with the same exercises. See [below](#compare-the-ai-models).
- **Use it from your phone.** See [below](#use-it-from-your-phone).

On Windows, projects can stay where they are, such as in `Documents\GitHub`. Their progress is kept in your Linux home folder,
in `~/.local/share/octopus-relay`, because a database is not safe on a Windows drive there. If you move or rename such a
project, its files stay but its progress starts again.

`python3 -m relaymind app` does the same as the double-click. `python3 -m relaymind --repo /path dashboard` shows
one folder and opens no browser. `--provider-config PATH` uses your own file of services, and
`--simulate-providers` pretends to have some.

Folders, services and keys are kept in `~/.config/octopus-relay`, which only you can open. API keys are in
`keys.json` as plain text and never go back to the page. A saved key goes before one in the environment.

The page is served on `127.0.0.1` only and answers nothing without a key that is new at each start. That keeps out
other websites and other users of the computer. The browser is opened with a code that works once.

## AI supervisor

A zero-cost project planned without `--step` gets its tasks from an AI
supervisor. `plan` only stores the goal. The next `run` sends the goal to the
preferred eligible route, under the same privacy, pricing and quota rules as
any other request, then runs the accepted tasks. Pass `--step` to set the tasks
yourself and spend no request on planning.

The supervisor returns a JSON proposal with a plan version, tasks, dependencies,
acceptance criteria, rationale and risks. The controller rejects a proposal with
missing or extra fields, a wrong version, more than 20 tasks, an objective that
is over 4096 bytes or has control characters (line breaks become spaces), a credential pattern, or a dependency
on anything but an earlier task. It then accepts the plan and its tasks in one
transaction. A supervisor out of quota is replaced by the next eligible route,
and so is one whose proposal is rejected. After three rejected proposals the
project stops with `NEEDS_REVIEW`. Rejected text stays in local SQLite. Once a
plan is accepted, its tasks need no supervisor.

`status` shows the accepted proposal. The controller does not check the
supervisor's own acceptance criteria. Without `--check`, workers return the
objective as text and that is what it verifies. With `--check`, the criteria go to
the worker and the check command decides.

#### Ask several models for a plan

A wrong split of a big goal costs more than any single task. With "Ask several AI models for a plan, and let one decide"
in the New project form (under More settings), or `plan --consensus`, up to three different models each propose a plan
without seeing the others. Then one more model picks the best or combines them, and says why. It gets the
proposals without the names of their authors. If there is no other model left, one of the authors decides.

- It takes 3 or 4 requests instead of 1, so it is off unless you choose it.
- The final plan has to pass the same checks as any other, and quotas and privacy rules stay the same.
- Every proposal is kept, so a restart does not ask for it again. The project page shows them under "How this plan came about".
- A model that is not available soon is left out. With one model it works as without this choice. If nobody gives a usable
  decision, the first proposal becomes the plan.
- Whether the plans get better was not measured.

#### The result is compared with your request

Reviews look at one task at a time, and a planner can make a request smaller than it was. So in projects that an AI plans,
and where a second model has to approve each change:

- Before the plan, one AI writes down what your request means, as things that you can see or do. It sees no code. The
  page shows this list under "How your request was understood". The planner has to cover all of it, and whoever writes code sees it.
- If your goal calls itself tiny, small, little or minimal, Relay joins the steps of the first plan into one task. If they are too long for that, your goal itself is the task.
- If your goal has fights and you say nothing else about them, the coder gets a ready set of rules and numbers for them, because free
  models forget what makes a fight worth playing. In a simulation, careful players nearly always won, and random choices about 1 in 100.
- When all tasks are done, Relay starts the result in the sandbox, without network. An AI says how: once like a user who knows
  what they do, once like one who does not think, and once with wrong entries.
- A game or quiz is also played 30 times with random entries, for up to a minute. If players who do not think win
  most of the time, if nobody ever wins, or if an entry breaks the program, then it is not done. A third player reads what the
  game shows and reacts to it as an AI suggests, for 10 more games, so a game that only careful players win is not called too hard. If a menu names every move on each turn,
  the text that comes up more often than usual counts. Relay counts that itself, and no AI can overrule it.
  This works only for programs that read typed lines, and if the AI names a text from the code that is shown only after a win. A text that comes up twice in one game,
  such as "Victory!" after each room, does not count. If there is no better one, the game has to say clearly who won.
- An AI that did not write the work, if there is one, then compares the result and what happened with the list, point by
  point. The page shows it all under "How it was tried out".
- What you change, add, remove or ask for later counts more than the list and the first plan. The AI that compares gets it in
  your words, oldest first, and a change to a task is a point of its own. What an AI wrote into a plan is never shown as your decision.
- What is missing goes back to the planner, up to two times in a row. After that the project stops and you decide:
  "Let an AI plan what is missing", "It is fine like this", or add a task yourself. On the command line these are `replan`, `keep-plan` and `add`.
- This costs at least three more requests for each project. Windows, web pages and graphics are not looked at, and the AI can
  be wrong. Try the result yourself.

#### Change the plan on the way

In projects that change code you can change everything that is not done yet. Accepted work always stays.

- **By hand:** "Add a task", "Change" and "Remove" on the project page. You also choose which tasks have to be done first.
  A task with a new text starts again with new tries. When a task is removed, those that waited for it wait for what it waited for.
- **With an AI:** "Let an AI plan the rest again". Say what should be different. The planner sees what is done, what is open and what
  went wrong with it. Its plan replaces all open tasks and has to pass the same checks as the first one. If the project asks
  several models for a plan, it does so again.
- Until a new plan is there, no other task starts. If none comes back, or you change your mind, choose "Keep the old plan".
- A task that an AI is working on, or that is in your own chat, cannot be changed at that moment. If you ask for a new plan
  during a run, the requests on their way are finished first.
- The page keeps every plan with what you asked for, under "How this plan came about".

The commands are `add`, `change`, `remove`, `replan` and `keep-plan`. `status` shows the ids of the tasks:

```sh
python3 -m relaymind --repo /path/to/project add 1 "Write the README" --done-when "It explains the setup" --after 3
python3 -m relaymind --repo /path/to/project change 4 --after 2 3
python3 -m relaymind --repo /path/to/project replan 1 "Leave out the coupons for now"
```

## Workers that write code

Add `--check` to let AI workers change the project's files. The command you give
decides whether a change is accepted.

```sh
python3 -m relaymind --repo /path/to/project plan "Add discount codes" \
  --routing zero-cost --privacy public --check "python3 -m unittest"
python3 -m relaymind --repo /path/to/project run 1 --provider-config routes.json
```

**Contents of your files go to the AI service.** The project's `--privacy`
classification covers them as well as the goal. It defaults to private, which only
routes with a matching review accept. Use `public` only for code that may be public.

There are two public levels:

- `public` uses only services that promise not to sell data. They may train on it.
- `open` also uses services that make no such promise, such as Z.ai, Kilo and Zro. Use it for code that anyone may have, sell or train on.

A service without the promise gets `open` projects and nothing else. Its review says `"no_sale": false` and `"approved_classification": "open"`.

For each task the controller:

1. Runs a trivial command in the [sandbox](#sandboxed-checks), so that no request
   is spent if the sandbox does not work.
2. Sends the task with the list of files and the contents of those that match the
   task best, whole files only, up to the route's `context_bytes`. A file with a
   name or content that looks like a secret stays local, and a `FILES_WITHHELD`
   event names it. This goes by patterns and can miss a secret.
3. Accepts edits only in a strict format: exact text to replace, or a whole file.
   Deleting and renaming files is not supported.
4. Builds a commit from the edits and runs your check on it in the sandbox. If it
   fails, the reason and the end of its output go into the next request. That request builds on the
   answer that failed, so a small fault takes a small edit. If the answer is too long for a model's `context_bytes`, it starts again.
5. Asks a [second model](#review-by-a-second-model) to review a change that passed.
   If it finds a problem, that goes into the next request as well.
6. Puts the approved commit on the project's own ref. Your branch, index and
   working files stay as they are.

After two wrong changes, whether the check or the reviewer turned them down, a
[different model takes over](#when-a-task-goes-wrong-twice). After six, the task stops with `NEEDS_REVIEW`. `status` then shows each of them with its revision and
the reviewer's reasons. `retry <task> --hint "..."` gives the task six new tries, and the models read your hint.

A worker can never change `.github`, other Git and CI settings, editor settings or
agent instructions. Tests and test settings that existed before the project, such
as `tests/`, `package.json` or `conftest.py`, are protected too, because changing them
could fake a pass. `--edit-tests` lifts that. `--allow PATH` limits changes to a
folder or file, and `--read-only PATH` shows the check one more path. Read the result
before you merge it: a passing check only proves what the check tests, and a reviewer
can be wrong.

```sh
git log -p HEAD..refs/relaymind/<uuid>     # "ref" in the output of status
git merge refs/relaymind/<uuid>
```

**`git merge` replaces files that `.gitignore` lists without asking**, if the result brings files with the same names.
The "Put into my files" button does not. Unrelated uncommitted edits stay in place. If an unstaged edit is in a file
that the result replaces, the button saves your bytes in a `.local-backup` file beside it and then merges.

`run --simulate-providers` tries all this without AI: it writes the objective to
`relaymind-simulated.txt`. Try it with a check such as
`--check "test -f relaymind-simulated.txt"`.

### Review by a second model

A change needs the approval of a model other than the one that wrote it. The same
model at another provider does not count. So configure routes with at least two
different models, for example two Groq models. With only one, `run` stops with an error
before it spends a request. You can also [approve a change yourself](#use-your-own-ai-chat-or-approve-a-change-yourself). `--no-review` leaves the review out.

- The reviewer gets the task, the changes, the end of the check's output and the
  matching files. If the goal has fights, it also gets the ready rules and numbers for them. A plan that you changed yourself counts more than those. The privacy, price and quota rules are those of any other request.
  Files that look like they hold secrets are left out, and the reviewer is told how many.
- The check stays decisive. A review can turn down a change that passed, and can never
  accept one that failed.
- If no reviewer is available, the task waits. The checked change is kept, also after a
  restart, and is not written or checked again.
- An answer that is not a clear verdict never counts as approval. After three of those the
  task stops with `NEEDS_REVIEW`.
- A review costs at least one more request per task.
- Reviewers miss faults and raise false alarms. Give the stronger model a lower priority, so that
  it usually reviews and the other one writes.

### When a task goes wrong twice

You choose this for each project, in the form "New project" or with `plan --when-stuck`:

- **A different AI model takes over** (`switch`, the default, also for older projects). It gets the third try, works on the last
  answer, and sees what was wrong with the last two. Its change is checked and reviewed like any other, and may be reviewed by the model that failed.
  The same model at another provider does not count as different.
- **Stop, so that you can use your own AI chat** (`ask`). The task stops with `NEEDS_REVIEW` after two wrong changes instead of six.

If the other model is busy or will be back within 10 minutes, the task waits for it. If none is available, or it refused three
times in a row, the first model gets the third try. A different model is not always a better one, so this may not help either.
[Your own AI chat](#use-your-own-ai-chat-or-approve-a-change-yourself) stays available for every open task, whatever you chose.

When several wrong answers stop a task, the page now explains the last failure directly in the note and on the
task. A failed check names the failing test, what was expected and what happened, and the source line where it
went wrong, for example: "Test `test_subprocess_graphics_play` failed: expected 0 but got 1, because the program
tried to read another input line after the test's input had ended (EOFError at `wasd_dungeon.py:221`)." It reads
Python `unittest` and `pytest`, Node/Jest tests, Python tracebacks (including import and syntax errors), and
compiler/lint locations. Unusable answers, unreadable plans, reviews and goal comparisons, and reviewer rejections
are explained the same way: for example a plan with wrong fields tells the next model the required shape. The
output is shortened and lines that look like secrets are removed; the full list of turned-down answers stays
under "turned down".

**Try again** fills the hint box from that failure automatically, for example telling the next model to treat
end of input as quit and exit cleanly instead of letting `input()` raise `EOFError`, or which fields a plan JSON
must have. You can edit or clear the hint, or call retry without one and Relay writes the same hint itself.
When a task stops after wrong answers and the project uses the default "a different AI model takes over" choice,
Relay automatically gives it one more cycle with that generated hint before stopping for you (projects set to
"Stop, so that I can use your own AI chat" do not auto-retry). The same explanation and hint appear in **Use your
own AI chat**: the prompt to copy includes why the last answer was refused and how to repair it, and a wrong
answer pasted back is reported with the same explanation, hint and check output.

### Use your own AI chat, or approve a change yourself

The page has two more buttons on a task. Both work without any AI service set up, as long as the project was
created with your own tasks (under "More settings"): splitting a goal into tasks still needs a service.

**Use your own AI chat** gives you the task as a prompt. Copy it into any chat, paste the whole answer back and
name the model that wrote it.

- No service works on the task until you paste an answer or choose "Give it back". Other tasks go on.
- The prompt has the goal, the task and matching files. Files that look like they hold secrets are left out. What
  the chat does with the rest is up to you: the privacy and price rules only cover the services that you set up.
- The answer is treated like any other. It is checked in the sandbox and then reviewed by a model with another name.
- If it does not work, the page says why and gives you a text for the chat. Wrong answers do not count
  towards the limit of six.
- You name the model, so nothing can prove it. A wrong name can let a model review its own work.

**Review it yourself** appears while a checked change waits for its review. It shows the change, and your
approval replaces that review. It is recorded as yours. A change that failed its check cannot be approved.

### Compare the AI models

"Compare the models", at the end of the page AI services, gives every service that is ready the same 12 exercises:
6 to write code, and 6 to review a change, of which 3 have a planted fault. The page shows how many each model
solved, how long an answer took, how many tokens it cost, and how each did in your real projects in this folder.

- The answers are checked on this computer, in the sandbox, with tests that the models do not see. The model's
  own new tests have to pass too, as in a real project.
- It sends 12 requests to each service, within the quotas and privacy rules that apply to projects. Small per-minute
  limits make it take several minutes. You can pause it, and it goes on after a restart.
- The exercises are public and part of this program (`relaymind/exercises.py`). Nothing of yours is sent, and your files are not touched.
- Each comparison keeps its own copy of the exercises and their tests. An update of Octopus Relay in the middle of it changes nothing, so its
  results never mix two versions. The page shows the version. Compare results only if it is the same.
- There are few exercises, all small and in Python. A difference of one or two is chance. Each model gets one try at each.
- A service that does not answer is not counted as wrong. An answer in the wrong format is, because it is of no use.
- Nothing is changed by itself. Use the results to set the priority of your services. Splitting goals into tasks is not compared.

First live comparison, on 2026-12-29 with Groq's free plan: `openai/gpt-oss-20b` solved 3 of 6 code exercises, and twice wrote
only the tests. `openai/gpt-oss-120b` solved 1, because 5 answers lacked required fields. That came from
the setting `json_schema`: with `json_object` it solved 3, and 1 answer was in the wrong format. Both gave the right verdict in
every review that was answered but one, where the text of the exercise could be read in two ways. It is clearer now, and the model then judged it right. The page now chooses `json_object` for new services with this model. If you added it earlier,
choose Change, then More settings, and set "Form of its answers" to "Only asked for". OpenRouter's free GLM model answered nothing but 429.

On 2026-12-30 with Google's free plan and the same exercises: `gemini-helium` and `gemini-4-hydrogen` solved 6 of 6 code exercises,
and `gemini-3.5-flash-lite` 5 of 6. All three gave the right verdict in all 6 reviews.

### What each AI has done across your folders

Under "What each AI has done across your folders" the page groups every kept attempt in all configured folders by
AI service and kind of task: writing code, reviewing, planning tasks, reading the goal, planning a try-out,
checking the result and writing text. Failed answers stay on record by reason: a failed check, rejected review,
unusable answer, timeout, and so on. Rate limits, outages, denied access and interruptions are kept too, but
shown separately as "No answer" because they do not show that a model is worse at the task.

A success rate and a 95% confidence range appear only after 20 judged answers for that service and kind, pooled
across all folders. Before that the page shows how many answers worked and how many more are needed. The
controlled comparison exercises are left out of this history. Each repository keeps its own raw records, and the
page combines them without copying them.

Under **Suggested priority changes** Relay compares those records. It suggests raising a service's priority only
when both services have enough judged answers for a task, their 95% ranges do not overlap, another task does not
clearly favor the other direction, and the current priority puts the stronger service behind. Each suggestion
shows the exact priority change and the statistics behind it: successes, answers judged, rate, confidence range
and failure breakdown for both services. Nothing is changed automatically; choose **Use this priority** to apply
that suggestion, or change the service yourself. Applying checks that the old priority is still current, so a stale
suggestion changes nothing and asks you to look again.

### Several tasks at the same time

`run` and `resume` work on up to two independent tasks at a time. `--parallel N` sets another
limit from 1 to 8, and `--parallel 1` turns this off. Only projects with `--check` do this.

- The supervisor names, for each task, which earlier ones it depends on and which it is
  independent of. A task waits for every earlier one that is not clearly called independent, so a
  careless plan costs time and not correctness. Steps given with `--step` always run in order.
- Each route answers one request at a time, so more routes allow more tasks to overlap.
- Each task starts from the newest accepted commit. If another task was accepted in the meantime,
  its change is moved on top of that and the check runs again. It is not reviewed again.
- If both changed the same lines, or the check fails for the combination, the task is done again
  on top of the accepted work. That does not count as a wrong answer.
- A task that stops with `NEEDS_REVIEW` holds up only the tasks that need it. `status` lists
  those needs for each task.
- `pause`, `status`, `list` and `events` work at once, also from another terminal. After `pause`, a
  request that is on its way may finish and its work is kept, but no other request is sent.
- Each check may use up to 2 GiB of memory. On a small computer, use `--parallel 1`.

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
when reported. Quotas are rolling windows scoped to a route within a repository.
Interrupted requests consume their estimated usage conservatively. A request refused with a 429 counts as a request but
uses no tokens. Partial provider output stays in local SQLite
as a bounded draft and stays outside checkpoints and events.

When every route is unavailable, the CLI exits with a pending task. A
`RETRY_WAIT` task reports `retry_at` as Unix seconds in `status`. Run the project
again at or after that time, or pass `--wait-for-quota` to `run` or `resume` to
stay in the foreground and recheck at the next known reset. The wait releases
the repository lease. A separate `pause` command ends the wait, and Ctrl-C
leaves the pending task available for the next run. `BLOCKED` indicates that
currently configured routes offer no known retry time, so the foreground
command returns. Inspect `events` for the reasons. Access denials and
429s with unknown reset times park the affected route persistently. "Use it again" on
the page clears that once you solved the cause.

## Use it from your phone

Your phone can open the same page while your computer is awake and Octopus Relay is open on it. The way there is
[Tailscale](https://tailscale.com/download), an app that connects only your own devices, with everything encrypted.

1. Install Tailscale on the computer and on the phone, and sign in to the same account on both. On Windows, install it in
   Windows, not in WSL.
2. On the computer, choose **Phone** and **Turn it on**. The page shows an address, such as `http://my-pc:8765`.
3. Open that address on the phone. On the computer, choose **Show a code**, and type the code on the phone.

After that, the phone only needs the address. Being in your Tailscale network is not enough: each device needs a code, which
works once, for ten minutes, and ends after five wrong tries. **Phone** lists the approved devices, and **Remove** ends the
access of one at once. **Turn it off** closes the way for all. An approved phone can do nearly everything the page can, also run
projects, merge results and change AI services. It cannot approve other devices or stop Octopus Relay.

Octopus Relay itself still listens on the computer only, and refuses requests that come through Tailscale's Funnel, which
would open it to the internet. It sets one rule in Tailscale, which `tailscale serve status` shows. Before it replaces
or removes that rule, it asks Tailscale whether it is still its own. A rule that you changed, and any other rule, stays.
The phone cannot wake the computer or start Octopus Relay.

## Use the AI of your coder

With AI-Companion-Z beside the Octopus Relay folder or beside one of your project folders, **AI services** offers the
Qwen4 model of its coder. Name, port and sizes come from the coder's own settings.

1. Choose **Add Qwen4 Local**, tick the box and choose **Add**.
2. The model starts by itself when a project needs it, or when you choose **Start the model**. This opens the coder's
   `run-qwen4-ud-iq2_xs.bat` in a window of its own. Close that window to stop the model. A project that still runs opens it
   again, so pause the project or turn the service off first. After a start that did not work, only the button tries again.
   If the model runs already, for the coder, both use the same one, and requests wait their turn.
3. Add a second, different model, such as a free one from Groq, or approve changes yourself. No model reviews its own work.
   On a private project, only a service that may see private data can help.

Only the model is used, not the coder's agent, which changes files directly. Here every change still has to pass
the check and a review. The coder has to be set up first, as its README says.

The model server runs in Windows, and Octopus Relay in WSL, which by default has a `127.0.0.1` of its own. If nothing
listens on the port in WSL, requests go through `curl.exe`, a part of Windows. The server stays closed to
the network. This also works for any other local model server in Windows.

### Account identity checks

`python3 -m relaymind.account_checks` lists the account checks each provider documents and
how collaborators can keep accounts separate on shared machines and buildings. The
**AI services** page shows the same counts, shared-machine rules and each provider's
checks under **Account checks**. Use `--provider ID` for one service, `--methods` to group
by method, `--json` for machine-readable data, or `--current` / `--proposed` to filter.
The generated reference is [docs/provider-account-checks.md](docs/provider-account-checks.md).

## Browser workers (experimental)

Browser workers are an opt-in way for the controller to use a reviewed chat
website's ordinary interface when a supported API is not available. They work
alongside API routes, using the same privacy, per-request quota, priority,
retry, validation and review rules. They cannot solve CAPTCHAs, switch accounts,
buy credits, or select a different model to continue after a limit. No website
is enabled by default: the owner must verify that its free account cannot be
charged and satisfies the project's privacy classification.

### Browser and setup

For Windows, install Python 3.10 or newer **in Windows** (not just in WSL).
In a Windows terminal, run `py -3 -m pip install playwright` once. Relay itself
still starts normally from its usual batch file; it invokes the worker on
Windows through `py.exe` and exchanges data over a pipe. On native Linux or
macOS, use `python3 -m pip install playwright` in the Python environment that runs
Relay. Playwright is optional for everything else.

Choose **Add a browser worker** under AI services. Automatic browser selection
looks for Brave first, then Edge, then Chrome. Select Edge explicitly if Brave
is unstable. Hardware acceleration is off by default for Chromium browsers;
switch it on only if wanted. Other Chromium browsers can use the local
`OCTOPUS_RELAY_BROWSER_EXECUTABLE` environment variable and the custom option.
For Playwright's bundled Chromium, Firefox or WebKit, install the corresponding
browser with `py -3 -m playwright install chromium` (or `firefox` / `webkit`).
Their availability and GPU preferences vary by OS. Installed Brave and Edge are
found without downloading Chromium.

Each origin and browser has its own persistent profile in the local
`octopus-relay/browser-profiles` config directory (on Windows under LocalAppData).
It never uses the person's everyday tabs or copies their cookies. After saving
a valid reviewed configuration, run the following in WSL (or the native
terminal where Relay runs), substituting your configured provider ID:

```sh
python3 -m relaymind.browser_adapter browser-example
```

A separate browser window opens on the reviewed site. Sign in yourself using
the approved free account, then close the window. For a different browser,
sign in again in its separate profile. Login is never automated and is not
a request to the AI. Avoid any other activity in this dedicated profile while a
worker is answering. Turn the route on in Relay once its UI review is complete.

### Site-specific recipe

A recipe describes the **visible** interface of one reviewed site; it is not a
private API endpoint. It must point to a fresh conversation and use selectors
that unambiguously identify the composer, send button, one final answer, an
explicit completion indicator (absent until the new answer completes), a busy
indicator, quota, login/challenge, paid-plan, free-plan and exact model
indicators. All must be checked against the actual website. The answer selector
must target the final answer alone, not thinking or the entire transcript.

The following placeholder is deliberately disabled, unreviewed and unusable
until completed; no real provider is implied:

```json
{
  "provider": "browser-example",
  "account": "main",
  "model": "Exact model ID",
  "enabled": false,
  "priority": 0,
  "pricing": {
    "reference": "Actual free-only account and pricing evidence",
    "valid_until": 1,
    "provider_enforced_free_only": false
  },
  "privacy": {
    "reference": "Actual terms and privacy review",
    "valid_until": 1,
    "approved_classification": "public",
    "no_sale": false
  },
  "context_bytes": 16000,
  "token_limits": {"prompt": 16000, "completion": 16000},
  "quotas": {"requests": {"limit": 1, "window_seconds": 3600}},
  "browser": {
    "browser": "auto",
    "hardware_acceleration": false,
    "url": "https://example.com/new-chat",
    "model_label": "Exact displayed free model",
    "timeout_seconds": 900,
    "selectors": {
      "composer": "#example-composer",
      "send": "#example-send",
      "answer": "#example-final-answer",
      "complete": "#example-new-answer-complete",
      "busy": "#example-generating",
      "quota": "#example-quota",
      "blocked": "#example-login-or-challenge",
      "paid": "#example-paid",
      "free": "#example-free",
      "model": "#example-model"
    }
  }
}
```

A browser route uses a reviewed request quota only; token usage is not visible
reliably, so token-based provider quotas are not supported. The context bound
must be no larger than the conservative prompt limit. The completion setting
bounds how much output Relay accepts, not how many tokens the site generates.
The worker checks the origin, exact model, free status, and refusal indicators
before submitting and during generation. It requires one new visible answer,
positive completion evidence, no busy signal, and a stable answer for three
seconds; hidden or offscreen copies of an answer or model label are ignored.
Timeouts never return an unfinished answer as completed work. An unknown quota
reset parks the route until you use it again. A failed safety check keeps the
short safe reason in the project event (for example a changed model label, an
old answer, a popup, or a paid-plan indicator), and the route stays stopped until
you choose **Use it again**.

Each controller request starts a fresh chat so that unrelated projects cannot
leak into each other. Follow-up work is sent as the next controller request with
its durable context, rather than relying on a website conversation as the
source of truth. Browser support is experimental; website changes require a
new recipe, and the account's free allowance must be re-reviewed.
Do not add credentials or session URLs to the JSON; query strings and fragments
are refused in the browser URL. Each profile is locked so two workers cannot use
it at the same time, and unexpected dialogs, popups or cross-origin redirects
stop the request.


## Free AI services and local models

Live routes require a trusted local JSON file passed to `run` or `resume` with
`--provider-config /path/to/routes.json`. The controller ships with an empty
live registry. Each entry covers the exact account, model and, for OpenRouter,
downstream provider or endpoint slug. The operator verifies availability,
provider-enforced free-only billing, quotas and applicable privacy terms, and
records references and expiry timestamps. The controller
checks that evidence before dispatch. Keep the API keys in your runtime secret
`api.groq.com`, `openrouter.ai`, `router.requesty.ai`, `vaaya.ai`, `api.eu.munito.ai`, `generativelanguage.googleapis.com`, `api.z.ai`, `ai-gateway.kilo.ai`, `zro.moonmath.ai`, `api.dl.new`, `api.cloudflare.com`, `api.orcarouter.ai`, `api.opentyphoon.ai`, `api.runcrate.ai`, `flopmesh.com`, `api.axforge.ai`, `api.aionlabs.ai`, `proxy.gonkabroker.com` respectively. `CLOUDFLARE_API_KEY`, `CLOUDFLARE_AUTH_TOKEN`, `DLNEW_API_KEY` and `FLOPMESH_API_KEY` are also accepted. deRouter's free messages need no key.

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

### Services by tier

A service can always be used for the levels below its own too. You decide at each service what it may see. Allow no more than its terms do.

| Tier | What their terms say | Services |
| --- | --- | --- |
| Private (`private`) | no sale, no training | Groq, OpenRouter, Requesty, Vaaya, Munito, dl.new, OrcaRouter, AxForge, Aion Labs, models on your computer |
| Public, never sold (`public`) | no sale, but may train | Google Gemini, OpenTyphoon |
| Public, may be sold (`open`) | no promise about sale | Z.ai, Kilo, Zro, Runcrate, FLOPMesh, deRouter, Cloudflare Workers AI, Gonka Broker |

#### Private

- Groq has no request-level zero-price setting. The API key must belong to the
  reviewed organization with provider-enforced free-only access. Remove the
  route if that organization's billing changes. Compound models are excluded.
- `qwen/qwen3.8-27b` is free on Groq with the same key, and of another maker than the GPT models. Groq's free plan lets it write only
  1,000 tokens a minute (seen in its refusals on 2026-12-30, and not on its page of limits), so it may answer with at most that much. That is too little for
  most changes and enough for a review. So give it `"only_reviews": true` and `completion` 1000. The page does both by itself.
  Relay tells it to think a little. Tried live with the 6 review exercises: 5 right, and 1 answer contradicted itself, which counts as
  unreadable and is asked again. With `json_object` it was 4, and 2 answers were not valid JSON. Without thinking it approved all 3 planted faults.
  As a writer, without thinking, it solved 3 of 6. It manages about one review a minute and 100 requests a day. Groq calls it a preview, so it can disappear.
- OpenRouter requires an exact `:free` model, one reviewed downstream slug,
  zero price caps, collection denied and zero data retention. Verify that the
  reviewed account has paid add-ons disabled. An unexpected model or cost
  response parks the route and discards the output.
- [Requesty](https://docs.requesty.ai/features/free-models.md) needs an account, and no card. Only `google/gemma-4-31b-it`
  is accepted. Its other free models let their provider train on requests, and all others cost money. Terms read on
  2026-12-30: 200 free requests a day and 20 a minute, no sale of data, no training for this model, and Google keeps
  requests for 30 days. Requesty keeps them for up to 30 days too, unless you switch off logging for the key. An answer
  without a cost of zero parks the route. Check at every review that the model is still free and not labelled "Training Permitted".
- Requesty was tried live on 2026-12-30: answers take about half a minute, long ones several, and report a cost of 0. A free account
  gets one answer at a time, also from two projects together, and a request goes on after the caller has hung up. Relay therefore
  waits up to 15 minutes for an answer, and 30 seconds when the account is busy. Vaaya accepted a key, but opens its free models
  only after you connect GitHub there once, so no answer was tried yet. After any other 429 that names no time, Requesty
  is asked again after 2 minutes, and Vaaya after 10.
- The model on Requesty is good for short answers, such as plans and reviews, and weak at writing whole programs. Its entry in Requesty's
  list of models (read on 2026-12-30) names a compressed version (fp4), answers of at most 8,192 tokens, and no enforced form of
  answers. Its thinking counts as part of the answer and took 6,400 tokens in one test, so long code is cut off. With the
  enforced form it repeated one letter until the end in 2 of 3 tries. So give it a lower priority than a model that writes code, choose
  "Only asked for" as the form of its answers, and use `completion` 8192 with `prompt` 14000 and `context_bytes` 40000, because it can
  read a lot. The page uses these numbers if you leave them empty.
- [Vaaya](https://vaaya.ai/free-llm-api) needs a GitHub account that is at least 90 days old, and no card. Use an exact
  `:free` model, such as `deepseek/deepseek-v4.1-flash:free`. Terms read on 2026-12-30: 200,000 free tokens a day and 30
  requests a minute for all models together, no sale of data and no training. DeepInfra runs the models and does not keep
  requests. Vaaya keeps the first 200 characters of your text without contact details and keys. It promises no uptime.
  Buy no credit there and leave "Keep going on credit" off. An answer that does not say how many free tokens are left parks the route.
- [Munito](https://munito.ai) needs an account with a phone number, and no card. Only `deepseek-ai/deepseek-v4.1-flash-1214` is accepted: from
  2027-01-05 its older version is another name for this one. Terms read on 2026-12-30: no sale of data, no training, and requests are not
  kept by default. It is a French company, and Relay uses its address for requests that stay in Europe. Its other companies are listed at
  `trust.munito.ai/subprocessors`. Free are 1,000,000 tokens a day, until 00:00 UTC, and 2.5 requests a minute. It promises only 2,000 tokens of answers a minute.
  More than that works while it has spare capacity, and otherwise Relay waits for the time that Munito names. Relay tells the model to think little. Buy no credit there: that ends the free use.
- [dl.new](https://dl.new/free) is an OpenAI-compatible router at `https://api.dl.new/v1/chat/completions`, with a `dl_sk_` key. Only
  `deepseek/deepseek-v4.1-flash-1214` is free. Terms read on 2026-12-30: the Free plan gives 10M DeepSeek tokens a week, counted with 95.5%
  caching applied and reset Monday 00:00 UTC; no card and no overage. Sign in with GitHub, one Free account per person. It says it does not
  store prompts or completions, keeps usage counts and a short safety summary for 90 days, and routes to independent providers whose terms
  also apply. Relay counts raw tokens against the weekly limit, which is conservative when caching is lower. No free per-minute request
  number is published; Relay uses its reviewed quota and the provider's refusal. No live request was tried.
- [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/platform/pricing/) is an OpenAI-compatible endpoint at
  `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1/chat/completions`. Put the Cloudflare account ID in the route's
  `account` field. It is `open` only: its Workers AI terms say zero data retention and no training of models, while its general privacy
  policy has advertising-sharing exceptions, so Relay rejects any privacy classification above `open`. Use a Workers Free account with no
  paid billing method; the free allocation is 10,000 neurons a day, reset at 00:00 UTC, and finite per model. Models Cloudflare marks as
  requiring Workers Paid, such as DeepSeek V4.1 Flash, GLM 5.3 and Kimi K2, are excluded from the allowlist. Only one Cloudflare route is
  allowed per account because the neurons are shared across models. No live request was tried.
- [OrcaRouter](https://www.orcarouter.ai) is an OpenAI-compatible gateway at `https://api.orcarouter.ai/v1/chat/completions`. Free models
  end in `-free` and never fall back to a paid model; the lineup rotates. Terms and privacy policy read on 2026-12-30: no prompt or output
  content is stored or trained on, only usage metadata is kept, and upstream providers process the request under their own policies. The
  free tier has 50 requests a day and per-minute limits; an account that never topped up also has a small undocumented per-request prompt
  cap, returned as a 400 `err_free_prompt_cap`, so keep prompts short. Relay asks for the inline cost with `X-OrcaRouter-Include-Cost` and
  rejects any answer whose cost is absent or not zero. Only one OrcaRouter route is allowed. No live request was tried.
- [AxForge](https://axforge.ai/free-llm-api/) is OpenAI-compatible at `https://api.axforge.ai/v1/chat/completions`, with an `AXFORGE_API_KEY`.
  Accepted are its ten free chat models: `qwen3.8-27b`, `deepseek-v4.1-flash`, `glm-5.3-flash`, `mimo-v2.6-flash`,
  `qwen3.8-flash-next`, `qwen4-35b-a3b`, `gemma-4-26b-a4b`, `inkling-2-mini`, `nemotron-3.5-lightning` and `phi-4`.
  Terms, privacy policy and trust pages read on 2026-12-31: every new account gets 3M serverless tokens every 30 days after a
  card check that charges nothing, and one card unlocks the allowance once in 12 months. It is prepaid: there is no automatic
  top-up, and requests stop with 402 `insufficient_quota` when the allowance and balance are used up. So keep no balance there;
  Relay reports the 402 as a 30-day wait. No sale, no training, and prompts and completions are processed in memory in the EU
  (Stockholm and Málaga), never written to disk, logs or backups. A model server may keep recent prompts and answers in memory
  per account until overwritten or its nightly restart (05:00–08:15 UTC). Token counts and timestamps are kept for billing, with
  operational metadata for 90 days. It reports no cost. Free accounts run one call at a time, share eight seats per model and
  may make 120 calls a minute per key; answers may be up to 65,536 tokens. Relay supports `json_object` and `json_schema`, and
  asks again after a minute or a `Retry-After` when the API refuses. Only one AxForge route is allowed because the 3M tokens are
  shared across models. No live request was tried.
- [Aion Labs](https://www.aionlabs.ai/pricing/) is OpenAI-compatible at `https://api.aionlabs.ai/v1/chat/completions`, with an
  `AIONLABS_API_KEY` from its dashboard. Accepted are `aion-labs/aion-3.5`, `aion-labs/aion-3.5-mini`, `aion-labs/aion-3.0`,
  `aion-labs/aion-3.0-mini`, `aion-labs/aion-2.0` and `aion-labs/aion-rp-llama-3.1-8b`. Terms, privacy policy and rate limits
  read on 2026-12-31: the free tier gives 20,000 tokens a day and 20,000 a minute, with 15 requests a minute; all six models share
  them. Activate it with a card verification that never charges, one card per account. Wait for the daily renewal or add credit;
  any top-up removes the daily token cap and switches to prepaid billing, so keep no credit there. No sale, no training, and
  prompts and completions are not stored; usage metadata is recorded, technical logs are kept up to 12 months. The company is
  Deep Forge sp. z o.o. in Poland, with some providers outside the EEA, mainly the United States, under DPF or standard contractual
  clauses. It reports no cost. Its API reference lists no `response_format`, so Relay omits it and asks reasoning models for low
  effort; `aion-rp-llama-3.1-8b` has no reasoning. Non-streaming calls time out at the edge after 120 seconds, and the generation
  may still finish and be billed, so keep answers short. A 429 without a time waits 10 minutes. Only one Aion Labs route is allowed.
  No live request was tried.
- A model on your own computer needs no account or key. Start any server that speaks the
  OpenAI chat protocol, such as llama.cpp's `llama-server` or Ollama, and add a route with
  `"provider": "local"`, its `port`, and the model name that the server reports. Requests go only to
  `127.0.0.1` and never through a proxy. A server could still pass them on, so check that yours
  does not. Ollama does that for models with `cloud` in their name, which are refused. Requests may
  take up to 30 minutes, because a computer without a graphics card is slow.
- The model of the coder in [AI-Companion-Z](https://github.com/Zaffiron/ai-companion-z) can be added on the page.
  See [below](#use-the-ai-of-your-coder).

#### Public, never sold

- [Google Gemini](https://aistudio.google.com/docs/pricing) needs a Google account and no billing. Accepted are only the text models that its price list
  calls free of charge, such as `gemini-helium`, `gemini-4-hydrogen` and `gemini-3.5-flash-lite`. Terms read on 2026-12-30:
  [Google does not sell personal information](https://policies.google.com/privacy). It [uses free requests to improve its products, and people may read
  them](https://aistudio.google.com/docs/terms), except in the European Economic Area, Switzerland and the United Kingdom. So approve it for public projects
  only. You have to be 18, and use it as a developer and not as a consumer. Never link billing to its project: from then on, requests
  cost money, and Google reports no cost that Relay could check. Google shows your limits only [in your account](https://aistudio.google.com/rate-limit), and they
  can be as low as 20 requests a day for one model. Each model has its own, so you can add several. When it refuses, Relay
  waits for the time that Google names, and 10 minutes at the daily limit. Some projects must first be verified with a phone. Until then Google refuses the key.
- Google Gemini was tried live on 2026-12-30. Its refusals name the limit that was reached and "Free Tier", so you can see there that the account is
  free. `gemini-3.1-flash-lite` took 15 requests a minute. All models were often overloaded (error 503) for a moment. `gemini-helium` and
  `gemini-4-hydrogen` solved every exercise of the [comparison](#compare-the-ai-models), so one can write and the other review. An answer took from a few
  seconds to almost three minutes. `gemini-3.5-flash-lite` usually needs about 3 seconds, and suits as a third model.
  A project with `gemini-3.5-flash-lite` and `gemini-3.1-flash-lite` alone went from the plan to an accepted change. The daily limit was not reached.
- [OpenTyphoon](https://docs.opentyphoon.ai/en/) is OpenAI-compatible at `https://api.opentyphoon.ai/v1/chat/completions`, with an API key
  from its playground. Accepted free text models are `typhoon-v2.5-30b-a3b-instruct` and `typhoon-v2.1-12b-instruct`; OCR and speech
  models are excluded. Terms and FAQ read on 2026-12-30: the API is free and collects usage data to improve the model and API, and says
  it never shares data with third parties. So it is approved for public projects only. Free limits are 200 requests a minute and 5 a
  second per model. It reports tokens but no cost. A refusal may name a retry time in its message; Relay reads it or waits a minute.
  No live request was tried.

#### Public, may be sold

- [Z.ai](https://docs.z.ai/guides/overview/pricing) is for `open` projects only. Accepted are `glm-4.7-flash` and `glm-4.5-flash`, the text models that
  its price list calls free. Terms read on 2026-12-30: it does not train on API requests, except to prevent abuse, keep the service safe or handle
  feedback. It does not promise not to sell data. It publishes no limits for the free models and reports no cost, so put no credit
  on the account. Relay asks again after a minute when it refuses without a time. It was not tried live, because no key exists.
- [Kilo](https://kilo.ai/docs/gateway/models-and-providers) needs an account. Use an exact `:free` model, such as `prime-intellect/intellect-4:free`,
  `particle-ai/particle-1:free` or `recursive/flint-v1.1:free`. The [list](https://kilo.ai/api/gateway/models) changes often. Nvidia's are refused, because Nvidia allows them for trials only.
  Terms read on 2026-12-30: you have to be 18, all its free models may train on requests, and it shares data in a way that it says "might be deemed a sale".
  It bills nothing for `:free` models, and publishes no number for the limit that they share. Buy no credit there. If it answers that a model
  needs consent, give it in your account there.
- [Zro](https://zro.moonmath.ai/docs) lets you use `deepseek-v4.1-flash` for free every day, and does not say how much. Terms read on 2026-12-30: free requests may be
  kept, and its promise not to train covers only paid ones. It says nothing about selling data. Nothing is charged without a plan or a usage pack. Error 402
  means that the budget is used up, so Relay asks again after an hour. With a plan or a pack, requests would cost money unnoticed, so buy none.
- Munito, Kilo and Zro were not tried live, because no keys exist.
- [Runcrate](https://www.runcrate.ai/inference/free) is OpenAI-compatible at `https://api.runcrate.ai/v1/chat/completions`. Accepted free
  models are `deepseek-ai/DeepSeek-V4.1-Flash`, `zai-org/GLM-5.3-Flash`, `zai-org/GLM-5.3`, `openai/gpt-oss-120b` and
  `Qwen/Qwen3.8-Flash`. Terms read on 2026-12-30: the free allowance is counted by the week, resets Monday 00:00 UTC, needs a GitHub
  account at least 30 days old, and its amount is shown only in the dashboard. Free requests go to third-party providers under their own
  terms; Runcrate says it does not train on or store prompts by default, but offers no upstream zero-retention, no-training or region
  guarantee. So it is `open`. Relay requires zero cost from `X-LLM-Cost` or `usage.cost`. Turn Extra usage off and keep no balance there,
  or requests after the free allowance would be billed. A 429 `free_allowance_used` carries a reset time and `Retry-After`; a 529
  `overloaded` carries a short `Retry-After`; a very large free prompt is 413 `free_prompt_too_large`. Only one Runcrate route is allowed.
  No live request was tried.
- [FLOPMesh](https://flopmesh.com/broker) is an OpenAI-compatible testnet broker at `https://flopmesh.com/v1/chat/completions`, with a
  free key from its index (`FLOPMESH_KEY`). Accepted are the zero-priced Qwen models on its live list: `qwen/qwen3-14b`,
  `qwen/qwen2.5-14b-instruct`, `qwen/qwen3-32b-fp8`, `qwen/qwen3-4b` and `qwen/qwen3-8b`. It takes `max_tokens` and fixes sampling.
  The broker allows 30 requests a minute but answers may take several minutes. Testnet sessions leave public traces: turn times,
  amounts of work and fingerprints of prompts and replies, so keep private data out and use it only for `open` projects. Only one
  FLOPMesh route is allowed. No live request was tried.
- [deRouter](https://derouter.app/docs) is OpenAI-compatible at `https://api.derouter.app/v1/chat/completions` and needs no key for its
  anonymous free messages. Only its default model `coder3101/gemma-4-31B-it-heretic-TEE` may be used, with no system prompt of
  deRouter's and no web search. Terms and docs read on 2026-12-30: 10 messages a day per IP address and 6 a minute, at most 1,024 answer
  tokens, from a shared daily budget that resets 00:00 UTC. It omits `Authorization` so a saved key cannot spend credit. The supplier
  sees the whole message and answer, and deRouter does not promise not to sell, so it is `open`. A 429 `rate_limited` carries
  `Retry-After`; anonymous quota refusals were observed in the docs without a time, for which Relay waits 10 minutes. Relay checks
  `x-derouter-model`. deRouter reports a nonzero shadow cost (`usage.cost` or `x-derouter-cost-usd`) even for anonymous messages; Relay
  accepts it for deRouter only because the anonymous request carries no key, account or payment information that could be charged. Relay's
  route quota uses the daily 10-message window; the 6-a-minute provider limit is left to one request at a time and the provider's 429.
  Only one deRouter route per account is allowed. A live anonymous request was tried on 2026-12-31: HTTP 200, correct model, nonzero
  shadow cost accepted.
- [Gonka Broker](https://gonkabroker.com/free-llm-api/) is OpenAI-compatible at `https://proxy.gonkabroker.com/v1/chat/completions`, with a
  `gnk-prx-` key (`GONKABROKER_API_KEY`). Every account gets at least 1M free tokens a month, renewed at 00:00 UTC on the 1st of
  each calendar month; cheaper models yield more than 1M. It needs a verified mobile phone number with an SMS code, one free tier per
  number, and no card. Accepted are its three chat models, `MiniMaxAI/MiniMax-M2.7`,
  `deepseek-ai/DeepSeek-V4-Flash-0731` and `zai-org/GLM-5.3-Flash`; the BGE-M3 embedding model is excluded. Terms and privacy policy
  read on 2026-12-31: the broker does not log or store prompts and completions, but forwards requests to nodes of the decentralized
  Gonka network and disclaims control over their behavior; it makes no sale promise for inference data. Usage metadata and phone
  verification data are shared with providers including Twilio, and data may be processed in the United States. So it is `open`.
  Free tokens are spent before a paid balance; if you top up, paid usage takes over automatically after them, so keep no balance and
  leave auto top-up off. It reports no cost. A 429 `insufficient_quota` names its reset time or means the balance is exhausted, in
  which case Relay waits for the next month; `rate_limit_error` uses `Retry-After` or waits a minute. Relay asks GLM-5.3-Flash to
  think at low effort. Its free per-key requests-per-minute limit is not published, so Relay uses 5 a minute. Only one Gonka Broker
  route per account is allowed. No live request was tried.

### Settings of a route

- `"only_reviews": true` keeps any route for reviews: it never plans or writes. On the page this is "What may it do?" under
  More settings. A project then still needs another model that writes. A model whose review was unreadable gets the next try only if no other can take it.
- `"plan_format": "json_schema"` makes the provider enforce the shape of a
  plan. The default, `json_object`, works with more models. An OpenRouter endpoint
  must list `response_format`, or `structured_outputs` for `json_schema`, among
  its supported parameters to act as supervisor.
- On Groq, prefer `json_schema` with `openai/gpt-oss-20b`. In the live test of
  2026-12-29 one of its 7 plans in `json_object` mode left out required fields and
  was rejected. All 6 plans in `json_schema` mode were valid. The sample is small.
- A planning request reserves about 1,700 tokens more than the configured
  limits, for its longer instructions. Reasoning models spend part of the
  completion limit on thinking, so 2048 is a safer value for them than 128.
- Workers that change code need more room than the text example above, such as
  `context_bytes` 20000 with `prompt` 6000 and `completion` 10000. Reasoning alone
  can take over 6,000 tokens (seen with `openai/gpt-oss-120b` on 2026-12-30), and an answer that is cut off counts as a wrong one. Gemini needs more:
  a `completion` of 60000, because a small game was cut off at 16,000. A request reserves
  about 1,500 tokens more for its instructions. If that exceeds a per-minute token
  quota, set the daily quota instead and let the provider's 429 pace the requests.
- Groq may have several entries, one per model, because it counts each model's limits
  separately (seen in its response headers on 2026-12-29). OpenRouter, Requesty and Vaaya may have one per account, because
  their free models share a limit. Larger priority values are preferred. Set quotas
  conservatively for the account's other usage. A route may carry more than one window for the
  same unit, using a key such as `"requests@60"` with `"window_seconds": 60` beside the main
  `"requests"` quota; unsupported units (for example tokens on Cloudflare, which bills in neurons)
  are rejected by the provider metadata. Set the prompt token limit to a verified upper bound for
  the allowed input bytes, including the system message and chat framing. The adapter reserves that
  bound plus the configured completion limit and reconciles provider token usage.
- For private or confidential data, the review also needs explicit approval for
  that classification, `no_training: true`, and reviewed `retention_days`,
  `subprocessors`, `region` and `deletion` values. OpenRouter review covers
  the router and downstream service. Secret objectives are blocked.

In projects without `--check` the adapters use the Phase 1 text contract. They ask for
the objective verbatim and add the final newline if the model leaves it out. The
controller validates every byte before creating a checkpoint. Cloud tests use mocked HTTP responses.

First live coding run on 2026-12-29, on a small public demo: Groq's `openai/gpt-oss-20b`
planned "add discount codes" as 4 tasks and completed them in about two minutes, waiting for
its per-minute limit and correcting one cut-off answer. The existing test passed on every
commit. The result still had faults: the task that asked for more tests was accepted without
any, and the cart and the receipt round one total differently. A check catches only
what it tests, so give it good tests and review the result. OpenRouter answered every
request with a 429.

Live reviews on the same day, with `openai/gpt-oss-20b` and `openai/gpt-oss-120b` taking turns
as writer and reviewer: a new run of the demo completed 3 tasks, each approved by the other
model. Because nothing was rejected there, both models were also given the 4 changes that the first
run had accepted. The 120b model rejected all 4. The 20b model rejected 2, got a 429 for one, and
approved the last at first but rejected it when asked again with clearer instructions. Both named
the rounding fault. Neither said that the requested tests were missing. Both wrongly called an
import missing until the request showed more lines around each change. The sample is small.

Live runs with two tasks at a time, on the same day and with the same two models: a goal with
three modules took about two minutes, twice. Much of that was waiting for Groq's per-minute
limits. In the first run one clash was redone and one rejected change was repaired, but the planner
had missed a dependency, so two modules passed every test and did not fit together. Since then a
task waits unless the plan clearly calls it independent, and the second run fitted together.

First project across two providers, on the same day: Groq's two models and a local
Qwen3-Coder 30B, compressed to 12 GB and run by `llama-server` on 4 processor cores with 16 GB of
memory (`--no-repack` was needed to fit). They completed a shop with four new modules in just over
3 minutes. Groq wrote three modules and the local model one, and each reviewed work of the other.
The 7 tests passed in 5 repeated sandbox runs of the final commit. Checks by hand then found
faults that tests and reviews had missed: the coupon is one cent too low for some amounts, an
order that lists one item twice can fail after part of the stock was taken, and the stock module
lacks the tests that its task asked for.

Live status on 2026-12-29, with free accounts and public text: Groq planned and
completed projects. OpenRouter accepted the key, but the only free text model with
zero data retention (`z-ai/glm-5.3:free` at `decart/fp4`) answered every request with
a 429, so its answers and cost evidence are not confirmed live.

## Sandboxed checks

`check` runs one command on a copy of a commit, cut off from the rest of the
computer. Code written by AI workers is tested the same way before it is accepted.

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
pass.

## Recovery

Each repository has one local controller lease (flock), released on exit.
SQLite WAL state lives under the common Git directory in `relaymind/state.db`. For a Windows drive in WSL it lives in
`~/.local/share/octopus-relay`.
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
across models and repositories, and the rest of the desktop interface. The current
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

Changes go in a separate Git worktree and branch, pushed as a pull request; do not commit
directly to `main`. When a pull request is merged into GitHub `main`, the running app
fast-forwards a clean `main` checkout and replaces its Python process to load the new code. Already open
browser tabs reload in place instead of opening a new browser window. Keep the main checkout on a clean
`main` branch for automatic updates.
Environment-dependent tests skip when their prerequisite is absent (Tailscale is
mocked in phone tests, the folder-window test patches the WSL check, and the
sandbox suite skips without bubblewrap). Run the applicable tests directly in
your development or agent environment and report the results. GitHub Actions is
optional and manual-only; when explicitly requested, it repeats the suite on
Linux for Python 3.10, 3.12 and 3.14.

To run the real browser checks on Windows, install Playwright once and point the
fixture at an installed Chromium browser:

```powershell
py -3 -m pip install playwright
$env:OCTOPUS_RELAY_TEST_CHROMIUM = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
py -3 -m unittest tests.test_browser_worker -v
```

On WSL with Windows Python and Playwright, the worker pipe check runs with
`OCTOPUS_RELAY_TEST_WINDOWS_WORKER=1` in the environment.
