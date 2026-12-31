# Historical audit triage (2026-12-31)

ChatGPT's partial audit listed historical findings from earlier PRs without
code-level verification. Each item below was checked against current `main`
(after PRs #34, #35 and #36 merged). “Documented decision” means the behavior is
intentional and documented, not a hidden bug; it still needs an owner decision if
it should change.

| # | Finding | Status | Evidence / follow-up |
|---|---|---|---|
| 1 | Quota waiting releases repository leases; concurrency and restart need verification | Verified | `runner.py` releases the lease while waiting; `tests/test_routing.py` `test_pause_while_waiting_then_resume_creates_one_checkpoint` reacquires the lease during sleep and verifies one checkpoint. |
| 2 | Missing exception import previously crashed provider failover | Fixed | `relaymind/cloud_adapters.py` imports `HTTPException`; connection-error tests cover dropped connections. |
| 3 | Automatic verification was absent at introduction | Fixed / process | ZCD verification is configured (`zcd.config.json`) and used in development; CI now runs the Python suite. |
| 4 | Database migration prevents rollback to older versions | Open design limitation | Additive schema migrations remain in `relaymind/store.py`; rollback to older code is not supported automatically. Needs an owner decision if downgrade support is required. |
| 5 | Successful OpenRouter inference was not verified | Open verification gap | Still no live OpenRouter free-model success recorded; requires a live key and endpoint. |
| 6 | Sampled memory enforcement permits temporary overshoot | Documented limitation | `relaymind/sandbox.py` and README state memory is sampled ten times a second and a burst can briefly exceed the limit. |
| 7 | Rebasing accepted changes triggers testing but not renewed AI review | Documented behavior | README states a parallel task moved onto a newer accepted commit runs the check again and “is not reviewed again.” Changing this is a design decision. |
| 8 | (No finding supplied in the audit) | Not verifiable | Audit listed PRs #8–13 only as needing assessment; no finding text was provided. |
| 9 | (No finding supplied in the audit) | Not verifiable | Same as #8. |
| 10 | (No finding supplied in the audit) | Not verifiable | Same as #8. |
| 11 | (No finding supplied in the audit) | Not verifiable | Same as #8. |
| 12 | (No finding supplied in the audit) | Not verifiable | Same as #8. |
| 13 | (No finding supplied in the audit) | Not verifiable | Same as #8. |
| 14 | Benchmark judging code is not pinned | Addressed | README and `tests/test_benchmark.py` `test_an_update_in_the_middle_does_not_mix_revisions` verify each comparison keeps its own revision copy and records the version. |
| 15 | Consensus falls back to the first proposal if adjudication fails | Documented behavior | README states if nobody gives a usable decision, the first proposal becomes the plan. |
| 16 | Windows installer was not tested on real Windows | Open verification gap | `start.sh` is covered by shell tests, but a real Windows/WSL double-click run was not part of this environment. |
| 17 | Moving a Windows project loses association with saved progress | Documented limitation | README says progress for Windows-drive projects lives in the Linux home keyed by path; moving/renaming starts progress again. |
| 18 | Restarting can duplicate in-flight provider requests | Known limitation | Interrupted reservations are charged conservatively (`Router.recover`); provider-side request idempotency is not available for these APIs. |
| 19 | Replanning discards unfinished work | Documented behavior | README describes replanning replacing open tasks while accepted work stays. |
| 20 | Local model integration was not tested with the real model | Verified | Live Qwen3-Coder 30B via `llama-server` run is recorded in README and the local-model decision. |
| 21 | Final acceptance depends partly on AI judgment | Design decision | Deterministic tests remain authoritative; AI comparison is an additional check and documented as fallible. |
| 22 | Approved phones receive powerful project/service-management permissions | Documented behavior | `HERE_ONLY` blocks stop, phone control, enter/code and folder-window; approved phones can run projects and manage services by design. README documents this. |
| 23 | Gameplay verification requires robust success detection | Addressed | `tryout.py` counts crashes independently and tests cover strategy-independent crash metrics. |
| 24 | New providers introduced without live testing | Open verification gap | Providers from PRs #34/#35 still have no live requests (no keys); README marks this per provider. |
| 25 | Tailscale ownership defect from #22 explicitly addressed | Addressed | `tests/test_phone.py` `OwnershipTests` covers changed/removed/foreign Tailscale rules; phone tests now use a hermetic fake Tailscale. |
| 26 | Gameplay improvements need generalization beyond dungeon crawlers | Open design question | Recipe/rules exist for fights; other game types are not benchmarked broadly. |
| 27 | Reviewer reliability constrained by output quota | Documented limitation | Requesty limits and `only_reviews`/completion guidance are documented; model quality remains a measured limitation. |
| 28 | Expanded privacy tiers require comprehensive routing tests | Addressed | `tests/test_routing.py` covers open/public/private classification rules; provider privacy ceilings are enforced centrally in `provider_registry.py` and tested. |
| 29 | Gemini free-tier data processing must remain restricted to appropriate projects | Addressed | Gemini ceiling is `public` in `provider_registry.py`; private routing is rejected and tested in `tests/test_cloud_adapters.py`. |
| 30 | Growing provider catalog increases policy-maintenance requirements | Mitigated | Central `provider_registry.py` holds privacy ceilings, quota units/windows, pricing mode, review dates and model rules; account-check registry tests keep provider lists in sync. Manual term review still required. |
| 31 | Premature gameplay victory detection explicitly addressed | Addressed | `tryout.py` ignores repeated “victory” text within a game; `tests/test_tryout.py` covers the room-victory case. |
| 32 | One of two completed live gameplay projects had broken doors | Unverifiable from repo | Historical live-run outcome; current `tryout.py`/tests cover rules and crash accounting, not that specific generated game. |
| 33 | Gameplay crash aggregation defect explicitly addressed | Addressed | `tryout.py` `_record_crash` preserves best diagnostic and counts crashes across strategies; tests cover carry-out and merge cases. |

## Prioritized follow-ups

1. Live provider verification for the providers marked “No live request was tried” (#5, #24, #16).
2. Decide whether rebased changes need renewed AI review (#7), whether migration rollback is required (#4), and whether phone permissions should narrow (#22).
3. Generalize gameplay verification beyond dungeon/recipe games (#26) and measure reviewer reliability further (#27).
