# Collision Radar — working context

Update this file whenever the product boundary, architecture, implementation state, verification, or next priorities change. It is the handoff document for any developer or agent joining the project.

## Goal

Build a read-only developer CLI that observes parallel Git worktrees and highlights narrow, evidence-backed pre-merge collision risks. The first target is a clean Git merge that joins a changed Python function contract with new callers still using the old contract.

## Product boundary

- **Do:** inspect actual working-tree changes, report deterministic risk signals, and give a compatibility-first merge plan.
- **Do not:** rely on agent declarations, orchestrate agents, resolve conflicts, claim general semantic-conflict detection, or modify repository state.

## Current implementation

- Python 3.11+ core with no Python runtime dependencies; the JavaScript family (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`) is parsed by the project-local `typescript@5.9.3` package through Node.js. The extension selects a `ScriptKind`; every rule downstream is shared.
- Go is supported by a second sidecar built from `src/collision_radar/scripts/go-analysis.go` with the standard-library `go/ast`. It speaks the same newline-delimited JSON protocol, so `sidecar.py` runs both and `sidecar.decode` turns either reply into detector models: a new language emits the four lists and needs no code in the detector. The binary is built into a cache directory under the system temporary directory — never beside its source, which may sit in a read-only `site-packages` — and only when it is missing or older than that source, because compiling costs about ten times starting it. With no Go toolchain on PATH the build fails, the sidecar yields nothing, and scans simply carry no Go findings.
- Go resolves method calls on a directly typed value, the same rule the other two languages apply to an imported class: `v := auth.Verifier{}`, `&auth.Verifier{}`, `var v auth.Verifier`, and `var v = auth.Verifier{}` all bind `v`, so `v.Verify()` resolves to `auth.Verifier.Verify`. A factory return, or any reassignment, clears the binding rather than guessing. Bindings are scoped to one top-level declaration, so a name bound in one function never resolves a call in the next, and a bound value shadows a package of the same name exactly as Go itself resolves it.
- Because a Go module is a directory, a package outlives the loss of any one of its files. A deleted or moved `.go` file only removes or moves its module when no `.go` file remains in that directory; otherwise the individually deleted top-level names carry the signal at their own granularity. Without that check, deleting one file from a multi-file package raised a false `BREAK` against every importer of the names it still defines.
- Adding Go did leak into two places the contract did not cover. Go imports name a package **directory**, not a file, so `_module_name` gives a `.go` file its directory as its module; and import paths are absolute within the Go module, so `go.mod`'s module path is read per worktree and stripped to reach a repository-relative name. Both are language facts the seam had no way to express.
- The TypeScript sidecar is one long-lived Node process per Python process, spoken to with newline-delimited JSON requests. It starts on first use, is reused by every worktree and every watch poll, restarts once if it exits, and is killed at exit. A request Node cannot answer returns `null`, so the caller degrades to no TypeScript findings instead of hanging. On a five-worktree TypeScript repository a scan went from 3194 ms to 60 ms.
- The package version has one source, the installed metadata: `collision_radar.__version__` reads it, `radar --version` prints it, and the MCP `serverInfo` reports it. A test pins all three to `pyproject.toml`.
- CLI: `radar status` reports and always exits 0 unless Git fails; `radar check` prints the same report and exits 2 when a finding reaches its `--fail-on` threshold (default `SERIALIZE`, ordered `WARN < SERIALIZE < BREAK < CONFLICT`), so it can gate a hook or CI job. Both support `--json`.
- CLI watch: `radar watch --repo <repo>` polls every two seconds and redraws the existing report; `--interval` and `--iterations` support demos and automation.
- MCP: `python -m collision_radar.mcp` or `radar-mcp` starts a newline-delimited JSON-RPC stdio server with the read-only `collision_radar_status` tool.
- Git adapter discovers worktrees with porcelain output, reads changed files against a chosen base, and runs merge simulation in a disposable index/object directory. A missing `git` is reported as a plain message, not a traceback.
- Every byte enters through one decoder. Git output is read as UTF-8 with replacement rather than the console locale, because the platform default is `cp1252` on Windows and the same repository would otherwise yield different findings there than on Linux. Source files are read as `utf-8-sig`, so a byte-order mark is accepted and stripped on both the working-tree and the `git show` side — leaving it on either side alone would make every marked file look brand new on every scan. A file that is not UTF-8 text at all, whether legacy-encoded or binary wearing a source extension, is skipped as unreadable: it yields no findings and, critically, is not mistaken for a deletion. One such file used to abort the entire scan with a `UnicodeDecodeError`.
- The scan's temporary storage is removed with cleanup errors ignored. By the time one can happen the report is already complete, and on Windows a Git process that has just exited may still hold a handle; losing a finished scan to a stale handle would be worse than leaving a directory the operating system reclaims anyway. Test fixtures do the same.
- The Go binary's cache directory is keyed by user and installation path. The system temporary directory is shared on Unix, so a fixed name would let whoever scanned first own a directory nobody else could write, and two installations would fight over one binary.
- A scan is dominated by the number of Git invocations, not by parsing: one `worktree_diff` per worktree returns changed paths and Git-detected renames from a single `diff --name-status -M`, because one subprocess costs far more than parsing its output. A three-worktree scan issues 13 Git calls. Millisecond figures below are environment-specific — Windows process spawn measured about 57 ms per call here, so the same scan costs roughly 0.9 s on this machine and far less on Linux; compare call counts, not times, across environments.
- Each scan diffs every worktree against the merge base of all worktree HEADs (`merge-base --octopus`), so committed-but-unmerged work reaches the symbol and signature rules. A single worktree, or histories with no common ancestor, falls back to that worktree's own `HEAD`.
- `--base <revision>` (CLI) and `base` (MCP) replace that shared ancestor, answering "what breaks when these land there?" instead of "what breaks between these peers?". Each worktree is then compared from where it *diverged* from that base, not from the base itself: a worktree that branched earlier would otherwise appear to revert the base's own work and produce false findings. With the default base, already an ancestor of every HEAD, the fork point is the base and nothing changes. An unresolvable revision is a usage error, not a silent fallback.
- One `dirty_snapshots` session per scan holds that temporary storage: each worktree is snapshotted at most once and cached, so N worktrees cost N snapshots instead of one per pair. A clean worktree merges at its own `HEAD` with no snapshot commit.
- A worktree Git cannot snapshot yields no commit instead of an exception, so its pairs answer `unknown` and every other pair still reports; the snapshot cache is guarded by a lock and each snapshot takes an index of its own, so the concurrent and lazy paths are both correct by construction rather than by call order.
- `worktree list` records that Git marks `prunable`, or whose directory is gone, are skipped. Deleting a worktree without running `git worktree prune` is common, and every Git command against such a record fails — one used to abort the entire scan.
- Both halves of that work run concurrently. Snapshots write Git state, so each is given its own index file rather than queueing behind a shared one; merge simulations only read commits and write loose objects, which Git already makes safe to do at once. Snapshots grow with the worktree count and merges with its square, so a wide scan is dominated by merges. Measured on ten worktrees (45 pairs): 2730 ms serial, 632 ms concurrent, a 4.3x improvement producing byte-identical findings. Worker count is capped at 16 so a wide scan cannot start dozens of Git processes at once.
- The analyzer sidecars ship inside the package (`collision_radar/scripts/`), declared as `package-data`. They previously lived in a top-level `scripts/` directory reached with `parents[2]`, which an editable install resolved and a real wheel did not: `pip install collision-radar` produced a Radar that silently analyzed only Python. A wheel built and installed into a clean virtual environment is now verified to report Python, TypeScript, and Go findings on a polyglot repository.
- The Node sidecar resolves the TypeScript compiler beside itself first, which is what a checkout with `npm ci` provides, and otherwise from a list of candidate roots. `node_modules` is untracked, so a linked worktree does not have one: the primary worktree and the repository root are offered too, and that is normally where the compiler lives.
- A resolved package named `typescript` is checked for the API this analyzer actually calls before it is accepted. TypeScript 7 is a native port whose npm package exposes no `createSourceFile`, `forEachChild`, `ScriptTarget`, `ScriptKind`, or `SyntaxKind`, so a project that has moved to it would otherwise resolve and then fail deep inside parsing. Rejecting it lets the search continue to a version that can answer; Radar itself pins 5.9.3.
- Python AST analysis reports changed functions, changed/deleted signatures, and introduced calls. Explicit imports, direct named barrel re-exports, and direct imported-class receiver bindings are resolved before matching; reassignment clears the receiver binding.
- Re-export resolution is demand-driven: only the modules a call target names are read, one round per hop in the barrel chain, so no scan walks a whole worktree. On a 400-file repository with three worktrees this cut a scan from 95 ms to 38 ms, and the gap widens with repository size.
- Severities rank `WARN < SERIALIZE < BREAK < CONFLICT`. `BREAK` outranks `SERIALIZE` because a removed import target is unreachable after either merge, so no order repairs it; the merge-order layer therefore adds no edge for it.
- Rule 4 reads Git's own rename detection (`diff --name-status -M`) because `--name-only` reports only a rename's new path, which previously hid a `git mv` from the rule entirely. A renamed module is reported with its destination (`moved auth to pkg.tokens`); a move Git cannot pair, because the new file is still untracked, degrades to `removed auth`.
- Both parsers now return newly introduced imports alongside newly introduced calls, resolved through the same barrel chain. An import the other worktree also calls is left to rule 3, which reports the same removal with the call site as stronger evidence.
- Signature expansions that only add optional parameters are classified as call-shape compatible and reported as `WARN`; required/reordered/renamed changes remain `SERIALIZE`. Go has no default arguments, so its one compatible expansion is a trailing variadic parameter after an unchanged prefix.
- A source file that exists but cannot be parsed is treated as **unknown**, not empty. Reporting its functions as deleted was a real defect in the Python and TypeScript analyzers, found while writing the Go tests: a half-typed file produced a false `deleted` signature for every function in it, and therefore false `SERIALIZE`/`BREAK` findings exactly when an agent was mid-keystroke. An absent or empty file is still genuinely empty, so real deletions are still reported.
- TypeScript and TSX files receive the same signature-to-caller rule with explicit ES imports, direct named barrel re-exports, and direct imported-class receiver bindings.
- CommonJS barrels reach parity with ES ones: `module.exports = { verifyToken }` re-exporting a name a `require()` bound above, a renamed key, `exports.x = require("./y").x`, and `module.exports.x = require("./y").x` all resolve. A spread barrel and a locally defined name are deliberately left unresolved.
- JavaScript adds CommonJS bindings, which ES import parsing does not cover: `const x = require("./m")` binds the module and resolves `x.fn()`, and `const { a, b: c } = require("./m")` binds each name to its exported name. A `require()` call is recorded only as an import, never also as a targetless call.
- Ordered findings are folded into one merge order: each `SERIALIZE` signature-to-caller finding becomes an edge from the worktree that must land first to the one that must follow, and Kahn's algorithm sorts them with discovery order as the tie-break, so a repository always yields the same plan. Worktrees no constraint names are left out instead of given a position, and mutually blocking constraints are reported as a cycle, with anything downstream listed as blocked.
- Detector rules:
  1. textual merge conflict, including dirty worktrees, via temporary Git snapshots and `git merge-tree --write-tree`;
  2. changed symbol overlap;
  3. changed/deleted signature in one worktree versus newly introduced call sites in another;
  4. module or top-level name removed in one worktree versus a newly introduced import of it in another.

## Key files

| Path | Responsibility |
| --- | --- |
| `src/collision_radar/git.py` | Read-only Git subprocess adapter, revision resolution, the combined changed/renamed diff, and the per-scan snapshot session. |
| `src/collision_radar/python_analysis.py` | Standard-library AST diffing for Python. |
| `src/collision_radar/sidecar.py` | The shared analyzer-process protocol: one long-lived subprocess per language, and the decoding every language shares. |
| `src/collision_radar/typescript_analysis.py` | Adapter for the TypeScript compiler sidecar. |
| `src/collision_radar/go_analysis.py` | Adapter for the Go sidecar, including the `go.mod` module path and the build-once cache. |
| `src/collision_radar/scripts/go-analysis.go` | Standard-library `go/ast` sidecar speaking the same JSON protocol. |
| `src/collision_radar/scripts/typescript-analysis.cjs` | Long-lived TypeScript compiler-AST sidecar: one JSON request per input line. |
| `src/collision_radar/radar.py` | Worktree scan and pairwise detection rules. |
| `src/collision_radar/ordering.py` | Folds ordered findings into one merge order, or a reported cycle. |
| `src/collision_radar/cli.py` | Human-readable and JSON output. |
| `src/collision_radar/mcp.py` | Minimal stdio MCP adapter over the detector. |
| `examples/clean_merge_demo.py` | Self-cleaning end-to-end proof of both failure modes: a changed signature and a moved module. |
| `tests/test_python_analysis.py` | Unit tests plus temporary real-worktree integration tests. |
| `tests/test_mcp.py` | JSON-RPC initialization, tool, and stdio subprocess tests. |
| `tests/test_typescript_analysis.py` | TypeScript AST and dirty-worktree integration tests. |
| `tests/test_ordering.py` | Merge-order unit tests plus real-repository CLI coverage. |
| `tests/test_go_analysis.py` | Go AST and dirty-worktree tests, skipped when no Go toolchain is present. |
| `tests/test_packaging.py` | Pins the sidecars inside the package, the version's single source, the private build cache, and the missing-`git` message. |
| `tests/test_encoding.py` | Byte-order marks, legacy encodings, binary files, and locale-independent Git output. |
| `tests/test_resilience.py` | Stale, detached, and unsnapshotable worktrees, index isolation, and repeated-scan stability. |
| `docs/architecture.md` | Deeper design rationale and cited sources. |
| `docs/gating.md` | Hook and CI recipes, and the two traps that make a gate meaningless. |

## Verify

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
$env:PYTHONPATH='src'
python -m unittest discover -s tests -v
python -m collision_radar --repo . --json
```

Last verified: 100 tests across the Python, TypeScript, ordering, CLI, MCP, and demo suites pass. Method-call resolution has positive and reassignment-negative coverage in both languages, snapshot reuse is asserted against a four-worktree repository, a committed signature change is caught from the merge base with a clean worktree, alias resolution is asserted to read only the modules on the call-target chain, and the sidecar has reuse, restart-after-exit, and bad-request coverage. Merge ordering is covered for chains, unconstrained worktrees, non-ordering findings, and cycles, and end to end through the CLI on a real repository; the demo asserts the order it predicts. Both demo scenarios run in the suite and assert a clean merge followed by the predicted `TypeError` and `ModuleNotFoundError`. JavaScript has CommonJS destructured, renamed, and whole-module binding coverage, all four resolving barrel shapes with the two deliberately unresolved ones, and dirty-worktree integration tests for both a plain require and a barrel chain. `--base` is asserted to narrow a worktree's changed files to the work done after the named revision, to leave a worktree that branched earlier unblamed for the base's own commits, and to reject an unknown revision through both the CLI and the MCP tool. The check gate is covered for the threshold default, both threshold directions, its passing message, and its rejection outside `check`, with `status` asserted to stay 0 on the same repository. The broken-import rule is covered for a deleted module, a deleted name in a surviving module, a surviving import that must not be reported, the hand-off to rule 3 when the import is also called, TypeScript parity, a `git mv` rename reported with its destination, and its deliberate absence from the merge order. Resilience is covered for a deleted worktree directory, a detached worktree, a bare repository, a worktree Git refuses to snapshot, index isolation across concurrent snapshots, and eight repeated scans returning identical reports. Compiler resolution is covered for a package that resolves but lacks the API, and the pinned compiler is asserted to still have it.

Git 2.38+ is required: discovery uses `worktree list -z` and merging uses `merge-tree --write-tree`.

## Current limitations

- Python, the JavaScript family, and Go. Go analysis needs a Go toolchain on PATH; without one those findings are simply absent rather than an error.
- Go receiver bindings cover values whose type is written out. A value returned by a factory, produced by a type assertion, taken from a struct field, or received as a parameter is left unresolved, matching the factory and dynamic-dispatch exclusions in the other two languages.
- No encoding is guessed. A file that is not valid UTF-8 is skipped rather than decoded by trial, because a wrong guess would invent identifiers and produce findings about code that does not exist.
- Wildcard CommonJS barrels (`module.exports = { ...require("./y") }`) are not followed, matching the existing exclusion of star imports and wildcard re-exports.
- Star imports, wildcard re-exports, dynamic aliases, factories, arbitrary receiver types, and type-based dispatch are intentionally unresolved.
- Analysis cost tracks distance from the chosen base: a worktree far ahead of it parses every file it changed since then. `--base` is the lever for bounding that.
- Rename detection needs both sides tracked. An unstaged move — the old file deleted and the new one still untracked — is reported as a removal rather than a move, so the risk is right but the guidance cannot name the destination.
- A gate is only as wide as the worktrees present on the machine running it: one worktree has no pair, so `check` passes unconditionally. `docs/gating.md` documents this and the CI recipe that avoids it.
- Blocking on the default `SERIALIZE` threshold stops the correct first merge as well as the incorrect second one, because that severity names an order rather than a veto. Blocking gates should use `--fail-on break`.
- Only `SERIALIZE` signature-to-caller findings imply an order. A textual conflict or a symbol overlap is real risk with no direction, so it adds no edge and no sequence.
- No filesystem watcher (watch mode polls), TUI, database, or code graph. A minimal read-only stdio MCP server is present.

## Next priority

Nothing is outstanding. Every rule the product boundary claims is implemented in all three languages, proven end to end, and gated; the scan is concurrent; the package installs and works as a wheel. What follows are options, not debts, roughly in order of what would most extend the product's reach:

1. **A fourth language.** The four-list contract has now survived two independent toolchains. The two places Go leaked — modules that are directories, and import paths carrying a module prefix — are documented above and are where a fourth would push first. Rust or Java would test the seam against a language whose parser is not in its own standard library.
2. **Symbol-level renames.** Git detects a moved *file*; nothing detects a renamed *function*. A worktree that renames `verify_token` reads as a deletion plus an unrelated addition, so the guidance says "restore it" rather than "call the new name". Unlike file renames, no external tool supplies the answer, so this needs a similarity heuristic and a deliberate decision about how much inference the boundary permits.
3. **Sustained watch.** `watch` re-scans and redraws from scratch. Nothing is cached between polls, so a long agent session repeats every Git call each interval; keyed on worktree HEADs and dirty-file mtimes, most polls could do almost no work.

The seam question that motivated Go is answered: the four-list contract held — a third analyzer needed no detector changes and shares `sidecar.py` — but it leaked twice, both times on how a language *names* things rather than on what the detector asks for.
