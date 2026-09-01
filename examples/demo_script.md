# Collision Radar — Live Demo Script

Total time: ~6 minutes. Everything runs from a normal terminal in the repo root.
No setup needed if `pip install -e .` and `npm ci` have already been run once.

---

## 0. Cold open (30s, no terminal yet)

Say this before touching the keyboard:

> "Two coding agents each work in their own Git worktree on the same repo.
> Each one's diff looks clean on its own. Git merges them without a conflict.
> The merged app still crashes — because agent A changed a function signature,
> and agent B, working blind in a different worktree, just wrote a new call to
> the *old* signature. Git can't see this: it only diffs text, not behavior.
> Collision Radar is a read-only CLI that watches live worktrees and catches
> this class of bug *before* the merge. Let me show you, live, not in slides."

---

## 1. Run the proof suite (3 min)

```powershell
python examples/clean_merge_demo.py
```

This builds real, disposable Git repos and worktrees on the fly — nothing here
is canned output. Narrate each scenario as it prints:

**Scenario 1 — changed signature + new caller**
- Point out step 1: Radar reports `SERIALIZE` and tells you the exact merge
  order (`agent-admin (after agent-auth)`) that would have avoided the bug.
- Step 2: Git merges both branches cleanly — no conflict, by design.
- Step 3: the merged app raises `TypeError` at runtime — exactly what Radar
  predicted before the merge happened.

**Scenario 2 — moved module + new import**
- Radar reports `BREAK` and names *where the module moved to*
  (`moved auth to pkg.tokens`), not just that something broke.
- Clean merge, then `ModuleNotFoundError` at import time — again, predicted.

**Scenario 3 — polyglot, one scan**
- The same collision shape, caught simultaneously across Python, TypeScript,
  and Go in a single scan under one merge order. Mention this step is skipped
  gracefully (not an error) if `node` or `go` isn't on PATH — Radar degrades
  per-language, not all-or-nothing.

Closing line for this section:
> "Every one of those was a real `git merge` on a real filesystem. Radar isn't
> guessing — it's running `git merge-tree` and a lightweight AST cross-check,
> then telling you what breaks before you find out the hard way."

---

## 2. The CLI you'd actually run day-to-day (1.5 min)

Show the plain report against this very repo (or whatever repo you're in):

```powershell
radar status --repo .
```

Then show the CI-gating form:

```powershell
radar check --repo . --fail-on serialize
echo $LASTEXITCODE
```

Narrate:
> "`status` is for a human watching a terminal. `check` is the same report,
> but it exits 2 when something crosses your severity threshold, so it can
> fail a pre-merge hook or a CI job. Severities run WARN < SERIALIZE < BREAK
> < CONFLICT — SERIALIZE is the default gate, because an ordering fix is
> almost always cheap; a CONFLICT is one Git would've caught anyway."

Optional, if there's more time — show live watch mode:

```powershell
radar watch --repo . --interval 1 --iterations 3
```

> "This redraws every N seconds while agents are actively working — you see
> a collision the moment it appears, not after someone's already merged."

---

## 2.5 Put it on the phone (1.5 min) — the part people remember

Have a phone out and on the same Wi-Fi before you start. Then:

```powershell
radar serve --repo .
```

A QR code prints in the terminal. Scan it with the phone camera, hold the phone
up, and let the dashboard load while you talk:

> "Agents are something you *watch*, not something you drive. Nobody sits at
> the terminal for twenty minutes waiting. So the report goes where you
> actually are — same scan, same findings, same merge order, refreshing every
> couple of seconds. That QR code was drawn by Radar itself, not fetched from
> a chart service. There's no dependency behind it and no internet behind any
> of this: the server binds your local network and refuses any client on a
> routable address. Nothing about this repo leaves the room."

Things worth pointing at on the screen, in this order:
- the verdict and worst severity at the top — the decision, before any scrolling;
- the merge order;
- one finding expanded, showing its evidence and plan;
- a worktree marked **uncommitted** — Radar is reading work that isn't committed yet.

If you have a model pulled (`ollama pull qwen2.5-coder:1.5b`), run it with
explanations instead:

```powershell
radar serve --repo . --explain
```

> "Each finding now gets a plain-language sentence from an open-weights model
> running on this laptop — nothing hosted, nothing sent anywhere. And the model
> can't change a verdict: severity, ordering and whether a finding exists are
> all decided before it sees anything. It rephrases; it never judges. With no
> model installed at all, you still get an explanation — Radar writes it from
> the finding itself."

Fallback if the Wi-Fi is hostile or a projector is all you have: `--no-qr`
prints the URL alone, and everything above still works over `localhost` in a
browser on the laptop.

---

## 3. Why it's trustworthy, not just clever (45s)

Hit these three points, don't over-explain:

- **Conservative by design**: a file that fails to parse is treated as
  *unknown*, never as *deleted* — so an agent mid-keystroke never triggers a
  false BREAK.
- **No agent cooperation required**: it reads actual Git worktrees and dirty
  diffs, not task declarations or reservations another team's agent might
  forget to file.
- **Scoped, not oversold**: it's a risk detector, not a semantic proof —
  dynamic dispatch, star imports, and factories are explicitly out of scope,
  and the README says so.
- **Offline by construction, not by promise**: there is no outbound call
  anywhere in the codebase. The QR encoder ships in the package, the dashboard
  binds the LAN, and the optional model endpoint is required to be loopback.

---

## 4. Close (15s)

> "That's the whole loop: catch the collision while it's still cheap to fix,
> before Git hides it behind a clean merge. It's `pip install collision-radar`,
> read-only, offline, and it drops into a pre-merge hook, a CI job, or the
> phone in your pocket today."

---

## Fallback / troubleshooting

- If `node`/`typescript` or `go` aren't installed, Scenario 3's polyglot part
  auto-skips with a message — don't apologize for it, just note it inline.
- If the terminal shows "cannot draw the pairing code" instead of a QR code,
  the console code page can't render half blocks — read out the URL, or run
  `chcp 65001` first. Radar refuses to print a half-drawn code on purpose: one
  that looks scannable and isn't would be worse on stage than none.
- If the venue Wi-Fi isolates clients from each other, the phone won't reach
  the laptop. Use a hotspot from the phone itself and connect the laptop to it —
  same effect, and it makes the "no internet" point for you.
- If you want a shorter (3 min) version: run only Scenario 1 from
  `clean_merge_demo.py`, then jump straight to `radar check --fail-on serialize`.
- Everything in `clean_merge_demo.py` uses temp directories and cleans up
  after itself — safe to re-run as many times as you like before the real demo.
