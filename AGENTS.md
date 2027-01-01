# Instructions for agents

Octopus Relay follows the rules of ZCD, [Zaffiron's Compounding Development](https://github.com/Zaffiron/zaffirons-compounding-development). Read its `AGENTS.md` before starting. That file has the full rules, and this one says how they apply here.

Commands below are written as `zcd`. With ZCD checked out beside this repository, that is `node ../zaffirons-compounding-development/bin/zcd.js`. The [README](README.md#development-with-zcd) has the setup.

## For every task

Read everything the task concerns in full before acting or reporting: the rules, the design, the code and its tests. Never skim. If something was not read, say so.

1. **Search.** `zcd find <task words>`, then `zcd tools show <id>` for a tool's limits. `zcd memory find "<words>"` shows what was learned before. Try other words before deciding that nothing exists.
2. **Reuse, extend, or create, in that order.** A tool that other projects could use belongs in ZCD, registered there with a test and a guide. One-off work needs no tool.
3. **Test.** Add a test for changed behaviour. Run `zcd verify` before every commit and `python3 -m unittest` before opening a pull request.
4. **Record the decision**: one new file in `docs/decisions/`, written by `zcd pr:open --spec <file> --log-only` or by hand as one table row. Fixes need one too.
5. **Leave something behind.** `zcd memory add` for a lesson, and `zcd wish add` for the one tool that would have saved the most work. If there was none, say so. Do not build a wish without the owner's approval, unless the task itself needs it.

In the final report, say which search you ran, whether you reused, extended or created a tool, what you tested, and what you did not.

## Branch, worktree and pull request workflow

- Never commit directly to `main` or push to `main` from this checkout.
- Create a separate `git worktree` and branch from `main` for every change (for example
  `git worktree add ../OctopusRelay-worktrees/<branch> -b <branch> main`), make and test the
  change there, commit it, push the branch, and open a pull request on GitHub.
- Let the owner merge the pull request on GitHub; do not merge or fast-forward `main` yourself.
- The running app watches clean `main` checkouts and fast-forwards them when GitHub `main`
  advances after a merged pull request, then reloads itself. Keep the main checkout on a clean
  `main` branch for that automatic update to work.

## In this repository

- The code is Python 3.10+ with no dependencies. Only the sandbox needs a program, bubblewrap. Its tests are skipped without it, so install it before changing `sandbox.py`. The package is named `relaymind`.
- `RelayMind_Design_v1.1.docx` is the design. Its invariants on accepted work, secrets, privacy and zero cost bind every change.
- Tests mock provider responses. Do not call live providers from tests.
- `zcd symbol` reads JavaScript only. Use `zcd grep`, `zcd show <file>#<name>` and `zcd context --file <file>` for Python.

## Local verification and optional GitHub Actions

Run the repository's existing applicable tests, builds, lint, type checks, evidence checks, and other required validation in the local checkout or agent execution environment. Local results are authoritative for the checks actually executed; preserve all existing acceptance requirements.

GitHub-hosted Actions are optional and must not be triggered or rerun without the owner's explicit authorization. An absent, skipped, cancelled, quota-blocked or runner-unavailable hosted check is not an executed test failure or an independent merge blocker. Do not repeatedly flag it as unfinished work or attempt to resolve billing or CI configuration merely to obtain a green badge.

Report the commands executed and their actual outcomes in the PR or handoff. Distinguish passed checks, actual failures (including failures from a hosted run that did execute), and requirements that could not be executed. Never claim an unexecuted check passed or ignore an actual regression. If essential verification is unavailable, report the specific missing test and reason once, rather than requiring GitHub Actions itself.

Keep `zcd verify` and `python3 -m unittest` mandatory as already specified. Test supported Python versions 3.10, 3.12 and 3.14 where available; record any compatibility runs not performed.
