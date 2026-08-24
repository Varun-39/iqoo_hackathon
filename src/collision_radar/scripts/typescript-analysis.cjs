const path = require("node:path").posix;
const readline = require("node:readline");
const { createRequire } = require("node:module");

let ts = null;

// Resolve the compiler beside this script first, which is how a checkout with
// `npm ci` provides it, then from each candidate root, which is how an installed
// Radar borrows the TypeScript a Node project already depends on. Several roots are
// tried because `node_modules` is untracked: a linked worktree does not have one,
// so the primary worktree is usually where the compiler actually lives.
function compiler(roots) {
  if (ts) return ts;
  const candidates = [() => require("typescript")];
  for (const root of roots || []) {
    const from = path.join(String(root).replace(/\\/g, "/"), "package.json");
    candidates.push(() => createRequire(from)("typescript"));
  }
  for (const load of candidates) {
    let candidate = null;
    try {
      candidate = load();
    } catch {
      continue;  // not resolvable here; try the next location
    }
    if (usable(candidate)) {
      ts = candidate;
      return ts;
    }
  }
  return null;
}

// A package named "typescript" is not necessarily this compiler API. TypeScript 7 is
// a native port whose npm package exposes none of these, so a project that has moved
// to it would otherwise resolve, then fail deep inside parsing. Checking the surface
// up front lets the search continue to a version that can actually answer.
function usable(candidate) {
  return Boolean(
    candidate &&
    typeof candidate.createSourceFile === "function" &&
    typeof candidate.forEachChild === "function" &&
    candidate.ScriptTarget &&
    candidate.ScriptKind &&
    candidate.SyntaxKind,
  );
}

// One request per input line, one JSON response line per request, so a scan can
// reuse a single process instead of paying Node startup for every worktree.
readline.createInterface({ input: process.stdin }).on("line", line => {
  if (!line.trim()) return;
  let response = null;
  try {
    const request = JSON.parse(line);
    if (!compiler(request.roots)) throw new Error("no TypeScript compiler available");
    response = request.reexports ? reexports(request.reexports) : request.changes.map(analyzeChange);
  } catch {
    response = null;  // the caller degrades to "no TypeScript findings" rather than hanging
  }
  process.stdout.write(JSON.stringify(response) + "\n");
});

function analyzeChange(change) {
  const before = parse(change.file, change.module, change.before);
  const after = parse(change.file, change.module, change.after);
  // An unparsable side is unknown, not empty: reporting its functions as deleted
  // would raise a false alarm every time an agent is mid-keystroke.
  if (!before || !after) return { symbols: [], signatures: [], newCalls: [], newImports: [] };
  const symbols = new Set();
  const signatures = [];
  for (const name of new Set([...before.functions.keys(), ...after.functions.keys()])) {
    const oldFunction = before.functions.get(name);
    const newFunction = after.functions.get(name);
    if (!oldFunction) {
      symbols.add(`${change.module}:${name}`);
    } else if (!newFunction) {
      symbols.add(`${change.module}:${name}`);
      signatures.push({ module: change.module, qualname: name, kind: "deleted", beforeSignature: oldFunction.signature, afterSignature: null, backwardCompatible: false });
    } else {
      if (oldFunction.body !== newFunction.body) symbols.add(`${change.module}:${name}`);
      if (oldFunction.signature !== newFunction.signature) {
        signatures.push({
          module: change.module,
          qualname: name,
          kind: "signature_changed",
          beforeSignature: oldFunction.signature,
          afterSignature: newFunction.signature,
          backwardCompatible: isBackwardCompatible(oldFunction.parameters, newFunction.parameters),
        });
      }
    }
  }
  const newCalls = introduced(before.calls, after.calls, call => call.key)
    .map(call => ({ module: change.module, callee: call.callee, line: call.line, target: call.target }));
  const newImports = introduced(before.imports, after.imports, site => `${site.symbol}:${site.target}`)
    .map(site => ({ module: change.module, symbol: site.symbol, line: site.line, target: site.target }));
  return { symbols: [...symbols], signatures, newCalls, newImports };
}

// Items in `after` that `before` does not already account for, counting duplicates.
function introduced(before, after, key) {
  const counts = new Map();
  for (const item of before) counts.set(key(item), (counts.get(key(item)) || 0) + 1);
  const result = [];
  for (const item of after) {
    const count = counts.get(key(item)) || 0;
    if (count) counts.set(key(item), count - 1);
    else result.push(item);
  }
  return result;
}

function parse(file, module, source) {
  if (!source) return { functions: new Map(), calls: [], imports: [] };
  const sourceFile = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, scriptKind(file));
  if (sourceFile.parseDiagnostics.length) return null;
  const importSites = importTargets(sourceFile, file);
  const imports = new Map(importSites.map(site => [site.symbol, site.target]));
  const functions = new Map();
  const calls = [];
  visit(sourceFile, [], new Map());
  return { functions, calls, imports: importSites };

  function visit(node, scope, bindings) {
    if (ts.isClassDeclaration(node) && node.name) {
      ts.forEachChild(node, child => visit(child, [...scope, node.name.text], new Map(bindings)));
      return;
    }
    if (ts.isFunctionDeclaration(node) && node.name) {
      register(node.name.text, node, scope);
      ts.forEachChild(node, child => visit(child, [...scope, node.name.text], new Map(bindings)));
      return;
    }
    if (ts.isMethodDeclaration(node) && node.name && ts.isIdentifier(node.name)) {
      register(node.name.text, node, scope);
      ts.forEachChild(node, child => visit(child, [...scope, node.name.text], new Map(bindings)));
      return;
    }
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer && (ts.isArrowFunction(node.initializer) || ts.isFunctionExpression(node.initializer))) {
      register(node.name.text, node.initializer, scope);
      ts.forEachChild(node.initializer, child => visit(child, [...scope, node.name.text], new Map(bindings)));
      return;
    }
    updateConstructorBinding(node, imports, bindings);
    // A require() is an import, already recorded as one; counting it as a call too
    // would add a second, targetless piece of evidence for the same line.
    if (ts.isCallExpression(node) && !(ts.isIdentifier(node.expression) && node.expression.text === "require")) {
      const target = callTarget(node.expression, imports, bindings);
      if (target) calls.push({ ...target, line: sourceFile.getLineAndCharacterOfPosition(node.getStart(sourceFile)).line + 1, key: `${target.callee}:${node.getText(sourceFile)}` });
    }
    ts.forEachChild(node, child => visit(child, scope, bindings));
  }

  function register(name, node, scope) {
    const parameters = node.parameters.map(parameter => ({
      name: parameter.name.getText(sourceFile),
      optional: Boolean(parameter.questionToken || parameter.initializer),
      rest: Boolean(parameter.dotDotDotToken),
    }));
    functions.set([...scope, name].join("."), {
      signature: parameters.map(parameter => `${parameter.rest ? "..." : ""}${parameter.name}${parameter.optional ? "?" : ""}`).join(", "),
      parameters,
      body: node.getText(sourceFile),
    });
  }
}

// Every imported binding with the module-qualified name it points at.
function importTargets(sourceFile, file) {
  const sites = [];
  for (const statement of sourceFile.statements) {
    const line = () => sourceFile.getLineAndCharacterOfPosition(statement.getStart(sourceFile)).line + 1;
    if (ts.isVariableStatement(statement)) {
      sites.push(...requireTargets(statement, file, line()));
      continue;
    }
    if (!ts.isImportDeclaration(statement) || !ts.isStringLiteral(statement.moduleSpecifier) || !statement.importClause) continue;
    const base = resolveSpecifier(file, statement.moduleSpecifier.text);
    const clause = statement.importClause;
    if (clause.name) sites.push({ symbol: clause.name.text, target: `${base}.default`, line: line() });
    if (clause.namedBindings && ts.isNamespaceImport(clause.namedBindings)) sites.push({ symbol: clause.namedBindings.name.text, target: base, line: line() });
    if (clause.namedBindings && ts.isNamedImports(clause.namedBindings)) {
      for (const item of clause.namedBindings.elements) sites.push({ symbol: item.name.text, target: `${base}.${item.propertyName?.text || item.name.text}`, line: line() });
    }
  }
  return sites;
}

// CommonJS: `const x = require("./m")` and `const { a, b: c } = require("./m")`.
// Only a direct top-level require is resolved, matching the ES import boundary.
function requireTargets(statement, file, line) {
  const sites = [];
  for (const declaration of statement.declarationList.declarations) {
    const call = declaration.initializer;
    if (!call || !ts.isCallExpression(call) || !ts.isIdentifier(call.expression) || call.expression.text !== "require") continue;
    const [specifier] = call.arguments;
    if (!specifier || !ts.isStringLiteral(specifier)) continue;
    const base = resolveSpecifier(file, specifier.text);
    if (ts.isIdentifier(declaration.name)) {
      sites.push({ symbol: declaration.name.text, target: base, line });
    } else if (ts.isObjectBindingPattern(declaration.name)) {
      for (const element of declaration.name.elements) {
        if (!ts.isIdentifier(element.name) || element.dotDotDotToken) continue;
        const exported = element.propertyName && ts.isIdentifier(element.propertyName) ? element.propertyName.text : element.name.text;
        sites.push({ symbol: element.name.text, target: `${base}.${exported}`, line });
      }
    }
  }
  return sites;
}

// The TypeScript compiler parses the whole JavaScript family, so the extension only
// selects a dialect; every rule downstream is shared.
function scriptKind(file) {
  if (file.endsWith(".tsx")) return ts.ScriptKind.TSX;
  if (file.endsWith(".jsx")) return ts.ScriptKind.JSX;
  if (/\.(js|mjs|cjs)$/.test(file)) return ts.ScriptKind.JS;
  return ts.ScriptKind.TS;
}

function resolveSpecifier(file, specifier) {
  if (!specifier.startsWith(".")) return specifier;
  return path.normalize(path.join(path.dirname(file), specifier)).replace(/\.(tsx?|jsx?|mts|cts|mjs|cjs)$/, "");
}

function updateConstructorBinding(node, imports, bindings) {
  let name = null;
  let value = null;
  if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name)) {
    name = node.name.text;
    value = node.initializer;
  } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isIdentifier(node.left)) {
    name = node.left.text;
    value = node.right;
  }
  if (!name) return;
  if (value && ts.isNewExpression(value) && ts.isIdentifier(value.expression)) {
    const imported = imports.get(value.expression.text);
    if (imported && value.expression.text[0] === value.expression.text[0].toUpperCase()) {
      bindings.set(name, imported);
      return;
    }
  }
  bindings.delete(name);
}

function callTarget(node, imports, bindings) {
  const dotted = dottedName(node);
  if (!dotted) return null;
  const [root, ...tail] = dotted.split(".");
  const callee = dotted.split(".").at(-1);
  if (bindings.has(root)) return { callee, target: [bindings.get(root), ...tail].join(".") };
  const imported = imports.get(root);
  return { callee, target: imported ? [imported, ...tail].join(".") : null };
}

function dottedName(node) {
  if (ts.isIdentifier(node)) return node.text;
  if (ts.isPropertyAccessExpression(node)) {
    const parent = dottedName(node.expression);
    return parent ? `${parent}.${node.name.text}` : null;
  }
  return null;
}

function isBackwardCompatible(before, after) {
  if (after.length < before.length) return false;
  for (let index = 0; index < before.length; index += 1) {
    if (before[index].name !== after[index].name || before[index].rest !== after[index].rest) return false;
    if (before[index].optional && !after[index].optional) return false;
  }
  return after.slice(before.length).every(parameter => parameter.optional || parameter.rest);
}

function reexports(sources) {
  const aliases = {};
  for (const source of sources) {
    const sourceFile = ts.createSourceFile(source.file, source.content, ts.ScriptTarget.Latest, true, scriptKind(source.file));
    if (sourceFile.parseDiagnostics.length) continue;
    // What a require() bound in this file, so a CommonJS barrel can re-export it by name.
    const required = new Map(importTargets(sourceFile, source.file).map(site => [site.symbol, site.target]));
    for (const statement of sourceFile.statements) {
      if (ts.isExpressionStatement(statement)) {
        for (const [name, target] of commonjsReexports(statement, source.file, required)) aliases[`${source.module}.${name}`] = target;
        continue;
      }
      if (!ts.isExportDeclaration(statement) || !statement.moduleSpecifier || !ts.isStringLiteral(statement.moduleSpecifier) || !statement.exportClause || !ts.isNamedExports(statement.exportClause)) continue;
      const base = resolveSpecifier(source.file, statement.moduleSpecifier.text);
      for (const item of statement.exportClause.elements) aliases[`${source.module}.${item.name.text}`] = `${base}.${item.propertyName?.text || item.name.text}`;
    }
  }
  return aliases;
}

// The two direct CommonJS barrel shapes, mirroring `export { x } from "./y"`:
//   module.exports = { verifyToken }   re-exporting a name a require() bound above
//   exports.verifyToken = require("./core").verifyToken
// A spread, a computed key, or a value that is not one of these is left unresolved.
function commonjsReexports(statement, file, required) {
  const assignment = statement.expression;
  if (!ts.isBinaryExpression(assignment) || assignment.operatorToken.kind !== ts.SyntaxKind.EqualsToken) return [];
  const exported = exportedName(assignment.left);
  if (exported === null) return [];
  if (exported) {
    const target = requiredMember(assignment.right, file);
    return target ? [[exported, target]] : [];
  }
  if (!ts.isObjectLiteralExpression(assignment.right)) return [];
  const pairs = [];
  for (const property of assignment.right.properties) {
    if (!property.name || !ts.isIdentifier(property.name)) continue;
    const local = ts.isShorthandPropertyAssignment(property) ? property.name.text
      : ts.isPropertyAssignment(property) && ts.isIdentifier(property.initializer) ? property.initializer.text
      : null;
    const target = local !== null ? required.get(local) : ts.isPropertyAssignment(property) ? requiredMember(property.initializer, file) : null;
    if (target) pairs.push([property.name.text, target]);
  }
  return pairs;
}

/** "" for a whole-module `module.exports =`, the property name for `exports.x =`, null otherwise. */
function exportedName(target) {
  if (ts.isIdentifier(target)) return target.text === "exports" ? "" : null;
  if (!ts.isPropertyAccessExpression(target) || !ts.isIdentifier(target.name)) return null;
  if (ts.isIdentifier(target.expression) && target.expression.text === "exports") return target.name.text;
  const parent = target.expression;
  if (ts.isPropertyAccessExpression(parent) && ts.isIdentifier(parent.expression) && parent.expression.text === "module" && parent.name.text === "exports") {
    return target.name.text;
  }
  if (ts.isIdentifier(parent) && parent.text === "module" && target.name.text === "exports") return "";
  return null;
}

/** The module-qualified target of `require("./x").name`. */
function requiredMember(node, file) {
  if (!node || !ts.isPropertyAccessExpression(node) || !ts.isIdentifier(node.name)) return null;
  const call = node.expression;
  if (!ts.isCallExpression(call) || !ts.isIdentifier(call.expression) || call.expression.text !== "require") return null;
  const [specifier] = call.arguments;
  if (!specifier || !ts.isStringLiteral(specifier)) return null;
  return `${resolveSpecifier(file, specifier.text)}.${node.name.text}`;
}
