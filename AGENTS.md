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

## In this repository

- The code is Python 3.10+ with no dependencies. Only the sandbox needs a program, bubblewrap. Its tests are skipped without it, so install it before changing `sandbox.py`. The package is named `relaymind`.
- `RelayMind_Design_v1.1.docx` is the design. Its invariants on accepted work, secrets, privacy and zero cost bind every change.
- Tests mock provider responses. Do not call live providers from tests.
- `zcd symbol` reads JavaScript only. Use `zcd grep`, `zcd show <file>#<name>` and `zcd context --file <file>` for Python.
