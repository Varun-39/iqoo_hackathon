// Long-lived Go analysis sidecar: one JSON request per input line, one JSON
// response line per request, matching the contract the Node sidecar speaks.
// A request it cannot answer returns null, so the caller degrades to "no Go
// findings" instead of hanging.
package main

import (
	"bufio"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path"
	"strings"
)

type change struct {
	File   string  `json:"file"`
	Module string  `json:"module"`
	Before *string `json:"before"`
	After  *string `json:"after"`
}

type request struct {
	Changes    []change `json:"changes"`
	ModulePath string   `json:"modulePath"`
}

type signature struct {
	Module             string  `json:"module"`
	Qualname           string  `json:"qualname"`
	Kind               string  `json:"kind"`
	BeforeSignature    *string `json:"beforeSignature"`
	AfterSignature     *string `json:"afterSignature"`
	BackwardCompatible bool    `json:"backwardCompatible"`
}

type call struct {
	Module string  `json:"module"`
	Callee string  `json:"callee"`
	Line   int     `json:"line"`
	Target *string `json:"target"`
}

type importSite struct {
	Module string  `json:"module"`
	Symbol string  `json:"symbol"`
	Line   int     `json:"line"`
	Target *string `json:"target"`
}

type result struct {
	Symbols    []string     `json:"symbols"`
	Signatures []signature  `json:"signatures"`
	NewCalls   []call       `json:"newCalls"`
	NewImports []importSite `json:"newImports"`
}

func main() {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 0, 64*1024), 64*1024*1024)
	writer := bufio.NewWriter(os.Stdout)
	defer writer.Flush()
	for scanner.Scan() {
		line := scanner.Bytes()
		if len(strings.TrimSpace(string(line))) == 0 {
			continue
		}
		encoded, err := json.Marshal(answer(line))
		if err != nil {
			encoded = []byte("null")
		}
		writer.Write(encoded)
		writer.WriteByte('\n')
		writer.Flush()
	}
}

// nil becomes JSON null, the agreed "I cannot answer that" reply.
func answer(line []byte) any {
	var req request
	if err := json.Unmarshal(line, &req); err != nil || req.Changes == nil {
		return nil
	}
	results := make([]result, 0, len(req.Changes))
	for _, item := range req.Changes {
		results = append(results, analyze(item, req.ModulePath))
	}
	return results
}

func analyze(item change, modulePath string) result {
	before, okBefore := parse(item.File, item.Before, modulePath)
	after, okAfter := parse(item.File, item.After, modulePath)
	out := result{Symbols: []string{}, Signatures: []signature{}, NewCalls: []call{}, NewImports: []importSite{}}
	// An unparsable side is unknown, not empty: reporting its functions as deleted
	// would raise a false alarm every time an agent is mid-keystroke.
	if !okBefore || !okAfter {
		return out
	}
	seen := map[string]bool{}
	for name := range before.functions {
		seen[name] = true
	}
	for name := range after.functions {
		seen[name] = true
	}
	for name := range seen {
		old, hadOld := before.functions[name]
		fresh, hasNew := after.functions[name]
		symbol := item.Module + ":" + name
		switch {
		case !hadOld:
			out.Symbols = append(out.Symbols, symbol)
		case !hasNew:
			out.Symbols = append(out.Symbols, symbol)
			out.Signatures = append(out.Signatures, signature{item.Module, name, "deleted", &old.signature, nil, false})
		default:
			if old.body != fresh.body {
				out.Symbols = append(out.Symbols, symbol)
			}
			if old.signature != fresh.signature {
				out.Signatures = append(out.Signatures, signature{
					item.Module, name, "signature_changed", &old.signature, &fresh.signature,
					backwardCompatible(old.parameters, fresh.parameters),
				})
			}
		}
	}
	for _, item2 := range introducedCalls(before.calls, after.calls) {
		out.NewCalls = append(out.NewCalls, call{item.Module, item2.callee, item2.line, item2.target})
	}
	for _, item2 := range introducedImports(before.imports, after.imports) {
		out.NewImports = append(out.NewImports, importSite{item.Module, item2.symbol, item2.line, item2.target})
	}
	return out
}

type function struct {
	signature  string
	body       string
	parameters []parameter
}

type parameter struct {
	name     string
	variadic bool
}

type callRecord struct {
	callee string
	line   int
	target *string
	key    string
}

type importRecord struct {
	symbol string
	line   int
	target *string
}

type parsed struct {
	functions map[string]function
	calls     []callRecord
	imports   []importRecord
}

// A parse failure yields no semantic signal, matching the other analyzers: Radar
// must warn less rather than claim certainty about half-written code.
func parse(file string, source *string, modulePath string) (parsed, bool) {
	empty := parsed{functions: map[string]function{}}
	if source == nil || *source == "" {
		return empty, true // an absent or empty file really is empty
	}
	fset := token.NewFileSet()
	tree, err := parser.ParseFile(fset, file, *source, 0)
	if err != nil {
		return empty, false // a half-written one is unknown
	}
	out := parsed{functions: map[string]function{}}
	packages := map[string]string{}
	for _, spec := range tree.Imports {
		target := packageTarget(strings.Trim(spec.Path.Value, `"`), modulePath)
		symbol := path.Base(strings.Trim(spec.Path.Value, `"`))
		if spec.Name != nil {
			symbol = spec.Name.Name
		}
		if symbol == "_" || symbol == "." {
			continue // blank and dot imports bind no resolvable name
		}
		packages[symbol] = target
		bound := target
		out.imports = append(out.imports, importRecord{symbol, fset.Position(spec.Pos()).Line, &bound})
	}
	for _, declaration := range tree.Decls {
		declared, ok := declaration.(*ast.FuncDecl)
		if !ok {
			continue
		}
		name := declared.Name.Name
		if declared.Recv != nil && len(declared.Recv.List) > 0 {
			name = receiverName(declared.Recv.List[0].Type) + "." + name
		}
		parameters := parameters(declared.Type)
		out.functions[name] = function{signatureOf(parameters), slice(*source, fset, declared.Pos(), declared.End()), parameters}
	}
	// Receiver bindings are scoped to one declaration, so a name bound in one
	// function never resolves a call in the next.
	for _, declaration := range tree.Decls {
		bindings := map[string]string{}
		ast.Inspect(declaration, func(node ast.Node) bool {
			updateBinding(node, packages, bindings)
			expression, ok := node.(*ast.CallExpr)
			if !ok {
				return true
			}
			if callee, target := callTarget(expression.Fun, packages, bindings); callee != "" {
				key := callee + ":" + slice(*source, fset, expression.Pos(), expression.End())
				out.calls = append(out.calls, callRecord{callee, fset.Position(expression.Pos()).Line, target, key})
			}
			return true
		})
	}
	return out, true
}

// Import paths are absolute within the Go module; Radar names modules by repository
// path, so the module prefix is stripped to line the two up.
func packageTarget(importPath string, modulePath string) string {
	if modulePath == "" || importPath != modulePath && !strings.HasPrefix(importPath, modulePath+"/") {
		return importPath // standard library or a third-party module
	}
	return strings.TrimPrefix(strings.TrimPrefix(importPath, modulePath), "/")
}

func callTarget(fun ast.Expr, packages map[string]string, bindings map[string]string) (string, *string) {
	switch expression := fun.(type) {
	case *ast.Ident:
		return expression.Name, nil
	case *ast.SelectorExpr:
		receiver, ok := expression.X.(*ast.Ident)
		if !ok {
			return expression.Sel.Name, nil
		}
		// A bound value shadows a package of the same name, as Go itself resolves it.
		if bound, known := bindings[receiver.Name]; known {
			qualified := bound + "." + expression.Sel.Name
			return expression.Sel.Name, &qualified
		}
		if target, known := packages[receiver.Name]; known {
			qualified := target + "." + expression.Sel.Name
			return expression.Sel.Name, &qualified
		}
		return expression.Sel.Name, nil
	}
	return "", nil
}

// A value whose type is written out directly — `v := auth.Verifier{}`, `&auth.Verifier{}`,
// or `var v auth.Verifier` — resolves later method calls on it. Anything else clears the
// binding rather than guessing the value's type, so factories stay unresolved.
func updateBinding(node ast.Node, packages map[string]string, bindings map[string]string) {
	switch statement := node.(type) {
	case *ast.AssignStmt:
		paired := len(statement.Lhs) == len(statement.Rhs)
		for index, target := range statement.Lhs {
			name, ok := target.(*ast.Ident)
			if !ok {
				continue
			}
			if bound := ""; paired {
				bound = literalType(statement.Rhs[index], packages)
				if bound != "" {
					bindings[name.Name] = bound
					continue
				}
			}
			delete(bindings, name.Name)
		}
	case *ast.ValueSpec:
		for index, name := range statement.Names {
			bound := qualifiedType(statement.Type, packages)
			if bound == "" && index < len(statement.Values) {
				bound = literalType(statement.Values[index], packages)
			}
			if bound == "" {
				delete(bindings, name.Name)
				continue
			}
			bindings[name.Name] = bound
		}
	}
}

func literalType(value ast.Expr, packages map[string]string) string {
	switch expression := value.(type) {
	case *ast.UnaryExpr:
		if expression.Op == token.AND {
			return literalType(expression.X, packages)
		}
	case *ast.CompositeLit:
		return qualifiedType(expression.Type, packages)
	}
	return ""
}

// The package-qualified name of a written-out type, empty when it is not one.
func qualifiedType(declared ast.Expr, packages map[string]string) string {
	switch expression := declared.(type) {
	case *ast.StarExpr:
		return qualifiedType(expression.X, packages)
	case *ast.SelectorExpr:
		receiver, ok := expression.X.(*ast.Ident)
		if !ok {
			return ""
		}
		if target, known := packages[receiver.Name]; known {
			return target + "." + expression.Sel.Name
		}
	}
	return ""
}

func receiverName(expression ast.Expr) string {
	switch typed := expression.(type) {
	case *ast.StarExpr:
		return receiverName(typed.X)
	case *ast.Ident:
		return typed.Name
	case *ast.IndexExpr: // a generic receiver such as Box[T]
		return receiverName(typed.X)
	}
	return ""
}

func parameters(signature *ast.FuncType) []parameter {
	out := []parameter{}
	if signature.Params == nil {
		return out
	}
	for _, field := range signature.Params.List {
		_, variadic := field.Type.(*ast.Ellipsis)
		if len(field.Names) == 0 {
			out = append(out, parameter{"_", variadic})
			continue
		}
		for _, name := range field.Names {
			out = append(out, parameter{name.Name, variadic})
		}
	}
	return out
}

func signatureOf(parameters []parameter) string {
	pieces := make([]string, 0, len(parameters))
	for _, item := range parameters {
		if item.variadic {
			pieces = append(pieces, "..."+item.name)
			continue
		}
		pieces = append(pieces, item.name)
	}
	return strings.Join(pieces, ", ")
}

// Go has no default arguments, so the only expansion existing calls survive is a
// trailing variadic parameter added after an unchanged prefix.
func backwardCompatible(before []parameter, after []parameter) bool {
	if len(after) < len(before) {
		return false
	}
	for index := range before {
		if before[index].name != after[index].name || before[index].variadic != after[index].variadic {
			return false
		}
	}
	for _, added := range after[len(before):] {
		if !added.variadic {
			return false
		}
	}
	return true
}

func slice(source string, fset *token.FileSet, start token.Pos, end token.Pos) string {
	from, to := fset.Position(start).Offset, fset.Position(end).Offset
	if from < 0 || to > len(source) || from > to {
		return ""
	}
	return source[from:to]
}

func introducedCalls(before []callRecord, after []callRecord) []callRecord {
	counts := map[string]int{}
	for _, item := range before {
		counts[item.key]++
	}
	out := []callRecord{}
	for _, item := range after {
		if counts[item.key] > 0 {
			counts[item.key]--
			continue
		}
		out = append(out, item)
	}
	return out
}

func introducedImports(before []importRecord, after []importRecord) []importRecord {
	counts := map[string]int{}
	key := func(item importRecord) string {
		if item.target == nil {
			return item.symbol
		}
		return item.symbol + ":" + *item.target
	}
	for _, item := range before {
		counts[key(item)]++
	}
	out := []importRecord{}
	for _, item := range after {
		if counts[key(item)] > 0 {
			counts[key(item)]--
			continue
		}
		out = append(out, item)
	}
	return out
}
