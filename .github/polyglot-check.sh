#!/bin/sh
# Build a throwaway repository whose worktrees collide in Python, TypeScript, and Go
# at once, then require the given radar to report all three and exit 2.
#
# This is the end-to-end proof that an *installed* Radar keeps every analyzer: the
# sidecars once lived outside the package, so a wheel silently analyzed Python only.
set -eu

RADAR="${1:?usage: polyglot-check.sh /path/to/radar}"
ROOT="$(mktemp -d)/proj"
mkdir -p "$ROOT/auth"
cd "$ROOT"

git init -q -b main
git config user.email radar@example.test
git config user.name "Radar CI"

printf 'module example.com/app\n\ngo 1.26\n' > go.mod
printf 'package auth\n\nfunc VerifyToken(t string) string { return t }\n' > auth/tokens.go
printf 'def verify_token(token):\n    return token\n' > pyauth.py
printf 'export function verifyToken(token: string) { return token; }\n' > tsauth.ts
# TypeScript 5.x specifically: 7.x is the native port and ships none of the compiler
# API this analyzer uses, so borrowing it would resolve and then answer nothing.
printf '{"name":"proj","dependencies":{"typescript":"^5"}}\n' > package.json
npm install --silent --no-audit --no-fund "typescript@^5" >/dev/null 2>&1

git add -A
git commit -qm base
git worktree add -q -b agent-api ../agent-api
git worktree add -q -b agent-callers ../agent-callers

printf 'package auth\n\nfunc VerifyToken(t string, clock int) string { return t }\n' > ../agent-api/auth/tokens.go
printf 'def verify_token(token, clock):\n    return token\n' > ../agent-api/pyauth.py
printf 'export function verifyToken(token: string, clock: Date) { return token; }\n' > ../agent-api/tsauth.ts

mkdir -p ../agent-callers/admin
printf 'package admin\n\nimport "example.com/app/auth"\n\nfunc A(t string) string { return auth.VerifyToken(t) }\n' \
  > ../agent-callers/admin/admin.go
printf 'from pyauth import verify_token\n\ndef admin(t):\n    return verify_token(t)\n' > ../agent-callers/pyadmin.py
printf "import { verifyToken } from './tsauth';\nexport const a = (t: string) => verifyToken(t);\n" > ../agent-callers/tsadmin.ts

set +e
"$RADAR" check --repo . --base main > report.txt 2>&1
STATUS=$?
set -e
cat report.txt

test "$STATUS" -eq 2 || { echo "expected exit 2 from a failing gate, got $STATUS"; exit 1; }
for evidence in pyauth.verify_token tsauth.verifyToken auth.VerifyToken; do
  grep -q "$evidence" report.txt || { echo "no finding for $evidence"; exit 1; }
done
grep -q "Merge order" report.txt || { echo "no merge order in the report"; exit 1; }
echo "all three analyzers reported, gate exited 2"
