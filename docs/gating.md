# Gating on Collision Radar

`radar check` exits `2` when a finding reaches its threshold, which is enough to fail a hook or a CI job. This page is about the two decisions that make such a gate mean something: **what it can see**, and **what it should block on**.

The exit-code contract is in the [README](../README.md#run).

## A single worktree can never fail

Every rule compares one worktree against another. A repository with one worktree has no pair, so `check` reports `SAFE` and exits `0` — even when the tree in front of it is plainly incompatible:

```text
$ radar check --repo .          # one checkout, auth.py tightened, admin.py calling the old shape
CHECK PASSED - no finding at or above SERIALIZE.
```

This is the failure mode to design against. A CI job that checks out one branch and runs `radar check` passes unconditionally and reports safety it never established. The branches you want compared have to exist as worktrees on the machine running the check.

## Block on what no order can repair

`check` defaults to `--fail-on serialize`, which is right for *reporting* and wrong for *blocking*.

A `SERIALIZE` finding says the two changes must land in a given order, and the report already names that order. Blocking on it stops the correct first merge just as firmly as the incorrect second one, so the gate punishes the developer for doing the right thing.

| Severity | What it means | Should it block? |
| --- | --- | --- |
| `WARN` | Both sides touched the same symbol; worth a look | No |
| `SERIALIZE` | Land them in the order the report gives | No — follow the order |
| `BREAK` | The import target is missing after either merge | Yes |
| `CONFLICT` | Git predicts a textual conflict | Yes |

So a blocking gate uses `--fail-on break`, and an advisory report uses the default.

## Local: advise, do not block

```bash
git config alias.radar '!radar status --repo .'
```

`radar status` always exits `0`, so it can be run freely while agents work. `radar watch` gives the same report on a loop.

If you do want a hook, block only on the severities nothing can sequence away:

```sh
#!/bin/sh
# .git/hooks/pre-merge-commit
exec radar check --fail-on break
```

## CI: materialize the branches you are comparing

The job must create a worktree per candidate branch before checking. This example compares two in-flight branches against the trunk:

```bash
git clone "$REPO" ci && cd ci
for branch in agent-auth agent-admin; do
  git worktree add --detach "../$branch" "origin/$branch"
done
radar check --repo . --base origin/main --fail-on break
```

Name each directory after its branch: a detached worktree has no branch, so Radar labels it by directory name and the report reads `agent-auth` rather than `wt-3`.

With the branches present, the same repository that passed unconditionally above now reports the real risk:

```text
SERIALIZE - agent-auth changed verify_token's signature while agent-admin introduced 1 call site(s).

Merge order
  1. agent-auth
  2. agent-admin (after agent-auth)

CHECK FAILED - 1 finding(s) at or above SERIALIZE.
```

## What a gate does not tell you

- **It compares in-flight branches with each other, not a branch against the trunk.** Work already merged into the base is not a competing worktree.
- **It sees only the worktrees on that machine.** A branch nobody checked out is invisible, so a green check means "no collision among what was present", never "no collision exists".
- **Creating those worktrees is the caller's job.** Radar never modifies repository state, so it will not materialize branches for you.
