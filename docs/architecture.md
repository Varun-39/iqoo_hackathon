# Architecture decisions

## Product boundary

Collision Radar is a pre-merge risk detector for parallel Git worktrees. It reports narrow, evidence-backed collision patterns. It does not claim to prove semantic correctness, coordinate agents, or resolve conflicts.

## Current pipeline

1. **Discover:** call `git worktree list --porcelain -z` to find every linked worktree and its committed `HEAD`.
2. **Observe:** take the merge base of every worktree `HEAD` with `git merge-base --octopus`, or the fork point from a caller-supplied `--base`, then list each worktree's changes against it with one `git diff --name-status -M -z <base>`, which reports renames as renames, plus untracked files from `git status --porcelain=v1 --untracked-files=all -z`. Read the working copy and the same file at the base; no agent declaration is required. Committed work is therefore analyzed, not only dirty work.
3. **Parse:** use Python's built-in `ast` module for changed `.py` files, Go's standard-library `go/ast` for `.go` files, and TypeScript's compiler API for the JavaScript family (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`), where the extension selects only a `ScriptKind`. Every parser produces the same four lists: changed functions, signature changes and deletions, and the calls and imports newly introduced in that worktree. Explicit imports, CommonJS `require` bindings, direct named barrel re-exports, and receiver bindings from a directly written type are resolved to module-qualified call targets. Barrel chains are followed on demand: each round reads only the modules the current call targets name, so alias resolution never walks the worktree. Reassignment clears a receiver binding rather than guessing its runtime type.
4. **Compare:** open one temporary object directory for the scan, materialize each dirty worktree into it once — each through its own index file, so snapshots do not queue behind one another — and reuse those snapshot commits for every pair, simulating the merges concurrently. Then apply four deterministic rules: textual conflict, shared changed symbol, changed/deleted signature versus introduced calls, and removed module or name versus an introduced import of it, with Git's own rename detection naming where a moved module went.
5. **Order:** keep only the findings that name a side which must land first (`SERIALIZE` signature-to-caller risks), topologically sort the worktrees they name, and report cycles as cycles instead of choosing one arbitrarily. Worktrees no constraint names get no position.
6. **Explain:** render evidence, a compatibility-first migration plan, and the merge order. CLI JSON, polling watch output, and the MCP tool share the same detector output.
7. **Gate:** `check` compares the findings against a severity threshold and exits 2 when one reaches it. `status` and `watch` report without judging, so a developer's read never fails a script.
8. **Pair:** `serve` puts that same report on the local network as a mobile-first page, prints a QR code the phone's camera opens, and optionally hands each finding to a local open-weights model for a plain-language explanation. Nothing is added to the report; it is rendered somewhere a supervisor is actually looking.

## Why this stack

| Choice | Reason |
| --- | --- |
| Python 3.11+ | Fastest way to ship the first detector and already contains a Python parser. |
| Git CLI | Git's porcelain output, `merge-base`, and `merge-tree` are authoritative; adding a Git library would not improve the MVP. Scans are subprocess-bound, so the adapter is shaped to issue fewer Git calls rather than to parse less. |
| Python `ast` | No parser dependency, exact signatures for supported Python syntax, and safe failure on incomplete files. |
| Go `go/ast` | A standard-library parser, like Python's, so Go support adds a sidecar and no dependency. Its module names are directories and its import paths carry the `go.mod` prefix, the two facts the shared protocol could not express. |
| TypeScript compiler API | Parses the whole JavaScript family with language-aware AST nodes and import declarations instead of regex, so JavaScript cost a dialect switch and CommonJS binding rather than a second parser. |
| Long-lived sidecar | Starting a parser toolchain costs more than a whole worktree's analysis, so each language keeps one process answering newline-delimited requests for every worktree and watch poll. |
| One protocol per language | An analyzer joins by emitting four lists — changed symbols, signature changes, introduced calls, introduced imports — over stdio JSON. Go proved this needs no detector changes; what it did need was a way to say that its modules are directories and its import paths carry a module prefix. |
| CLI + JSON + stdio MCP | Useful to a developer immediately and directly callable by an agent without duplicating detector logic. |
| `http.server` for the dashboard | The page is three read-only routes over a report the detector already produces. A web framework would be a dependency, a build step and a larger attack surface for a server that must answer only the machine's own network. |
| A QR encoder in the package | Pairing is the whole point of the mobile view, and a dependency for it would mean a network fetch at install time. The encoder is a closed, specified algorithm, so it is written out and verified by decoding rather than trusted. |
| Ollama's `/api/generate` shape | Several local runtimes, llama.cpp's server included, already speak it, so any quantized open-weights model answers without Radar knowing which. The endpoint is required to be loopback. |

## Intentional exclusions

- No file reservations or agent declarations: the working tree is the source of truth.
- No filesystem watcher: scanning on demand makes the first version deterministic and easy to test.
- Watch mode intentionally polls rather than introducing an OS-specific watcher dependency.
- No code graph: only a narrow signature-to-call heuristic is supported, and alias lookups follow call targets rather than indexing the tree.
- No shared mutable Git state across threads: snapshots each write their own index, and merge simulations only read commits and write loose objects, so concurrency needs no lock and changes no answer.
- No retained Git artifacts: dirty snapshots use a temporary index/object directory that is removed when the scan ends.
- No snapshot cache between scans: reuse is scoped to a single scan, so a later scan can never merge stale working-tree content.
- No worktree creation for gating: a CI job must materialize the branches it wants compared, because doing it inside a read-only tool would write to the repository it promises not to touch.
- No base guessing: an explicit `--base` that does not resolve is an error rather than a quiet fall back to the merge base, because a report against the wrong reference is worse than no report.
- No gate by default: only `check` fails a build, and its threshold is explicit, so adding Radar to a repository cannot silently start breaking `status` callers.
- No inferred ordering: only a finding that identifies which side must merge first becomes an edge, so a `CONFLICT`, a symbol overlap, or a `BREAK` adds risk without inventing a sequence. A `BREAK` in particular has no safe order, and saying so is the finding.
- No duplicate reporting: a removed target the other worktree also calls is reported once, by the signature rule that carries the call site as evidence.
- No module identity beyond what a language actually uses: a Python or JavaScript module is a file, a Go module is a directory, and the removal rules follow that difference rather than assuming one file equals one module.
- No borrowed dependency taken on trust: a resolved `typescript` is checked for the API this analyzer calls before use, because a package of the right name may be a different product.
- No partial failure escalated to total failure: a worktree that cannot be listed, read, or snapshotted costs its own answers, never the report.
- No encoding guessing: source is UTF-8 (a byte-order mark is tolerated and stripped); anything else is skipped as unreadable rather than decoded by trial, since a wrong guess invents identifiers. Git output is decoded as UTF-8 explicitly so findings do not depend on the console locale.
- No signal from unparsable code: a file that exists but does not parse is unknown, never empty, so a half-written function is never reported as deleted.
- No LLM in detection: `--explain` receives findings that are already proven and cited, and can only rephrase them. Nothing a model says changes a severity, an ordering, or whether a finding exists, so a hallucination costs wording and never a wrong merge.
- No remote anything: the dashboard binds the local network and refuses clients on routable addresses, and the model endpoint is required to be loopback. A repository's branch names, paths and symbols are the entire content of both, and there is no outbound call in the codebase.
- No write surface on the dashboard: three GET routes, no POST, no controls. The phone is a display, and `serve` is as read-only as `status`.
- No per-viewer scanning: one scan is shared and reused for the refresh interval, so a page left open on a desk costs what one `watch` poll costs, however many people are looking.
- No MCP framework: the server uses the standard library to implement the small, newline-delimited JSON-RPC surface it needs.
- No sidecar pool or daemon: at most one process per language per Python process, restarted once if it exits and killed at exit, so nothing outlives the command.

## Sources that constrained this design

- Git documents stable porcelain worktree records and the `-z` delimiter, so discovery does not parse human-oriented tables: [git-worktree](https://git-scm.com/docs/git-worktree.html).
- Git documents that `merge-tree --write-tree` performs a true merge without touching a worktree or index; it is the L1 committed-tip signal: [git-merge-tree](https://git-scm.com/docs/git-merge-tree).
- [Clash](https://github.com/clash-sh/clash) already provides live textual-conflict detection for worktrees. Radar therefore earns its scope through L2/L3 risk evidence and coordination guidance, not a TUI or a generic watcher.
- [SafeMerge](https://arxiv.org/abs/1802.06551) and [SAM](https://arxiv.org/abs/2310.02395) show that broad semantic merge verification is a hard research problem. The MVP deliberately makes limited, inspectable claims.
- [TypeScript compiler API](https://github.com/microsoft/TypeScript/wiki/Using-the-Compiler-API) documents the AST source-file interface used by the local sidecar.
- [Go `go/ast` and `go/parser`](https://pkg.go.dev/go/parser) provide the same guarantee for Go from its standard library, so the Go sidecar has no third-party dependency.
- [ISO/IEC 18004](https://www.iso.org/standard/62021.html) specifies QR symbol encoding; the encoder here implements the byte-mode, level-M subset and is verified by an independent decoder in the test suite.
- [Ollama's generate API](https://github.com/ollama/ollama/blob/main/docs/api.md) is the local-model wire format, chosen because other local runtimes implement it too.

## Build sequence

1. Validate the Python detector with real dirty worktrees. **Done.**
2. Add a portable demo fixture/script that creates the two-worktree clean-merge failure scenario. **Done.**
3. Add direct imported-class method-call support without assuming runtime receiver types. **Done.**
4. Reuse dirty snapshots across pairwise comparisons. **Done.**
5. Diff worktrees against the merge base so committed-but-unmerged changes reach the symbol and signature rules. **Done.**
6. Restrict re-export discovery to the modules call targets name. **Done.**
7. Reuse one TypeScript sidecar process instead of spawning per call. **Done.**
8. Derive a single merge order from the pairwise findings. **Done.**
9. Turn `check` into a severity-thresholded pre-merge gate. **Done.**
10. Report a removed module or name against another worktree's new import of it. **Done.**
11. Read Git's rename detection so a moved module is reported as a move, not a disappearance. **Done.**
12. Let the caller name the base every worktree is measured against. **Done.**
13. Document what a `check` gate can and cannot establish, with hook and CI recipes. **Done.**
14. Extend the Node sidecar to the JavaScript family, including CommonJS bindings and barrels. **Done.**
15. Add Go through a second, independent sidecar, and share the protocol between them. **Done.**
16. Resolve Go receiver bindings, and stop treating one file of a package as the whole package. **Done.**
17. Run snapshots and merge simulations concurrently. **Done.**
18. Ship the analyzer sidecars inside the installed package. **Done.**
19. Decode every byte through one path, and survive files that are not UTF-8. **Done.**
20. Survive stale worktrees and unsnapshotable ones, and validate a borrowed TypeScript compiler. **Done.**
21. Serve the report to a phone on the same network, paired by a QR code printed in the terminal, and explain findings with a local open-weights model when one is running. **Done.**
