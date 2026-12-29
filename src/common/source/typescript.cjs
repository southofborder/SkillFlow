// Run the official compiler against the supplied text and its own standard library.
// Compiling a Skill never imports, executes or fetches that Skill's dependencies.
const fs = require("node:fs");
const path = require("node:path");
let ts;
try { ts = require("typescript"); }
catch (error) { if (error.code === "MODULE_NOT_FOUND") process.exit(2); throw error; }

const files = JSON.parse(fs.readFileSync(0, "utf8"));
const virtual = new Map(Object.entries(files).map(([name, text]) => ["/pkg/" + name, text]));
const roots = [...virtual.keys()].filter(file => /\.(?:[cm]?ts|tsx)$/.test(file));
const config = [...virtual.keys()].find(file => file.endsWith("/tsconfig.json"));
const settings = config ? ts.parseConfigFileTextToJson(config, virtual.get(config)).config || {} : {};
const options = {
    target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.NodeNext, strict: true,
    ...ts.convertCompilerOptionsFromJson(settings.compilerOptions || {}, config ? path.posix.dirname(config) : "/pkg").options,
    types: [], noEmit: true, skipLibCheck: true,
};
const lib = path.dirname(ts.getDefaultLibFilePath(options));
function readFile(file) {
    file = path.posix.normalize(file);
    if (/^\/lib\/lib(\.[\w.-]+)?\.d\.ts$/.test(file))
        return ts.sys.readFile(path.join(lib, path.posix.basename(file)));
    return virtual.get(file);
}
const program = ts.createProgram(roots, options, {
    getSourceFile(file, language) {
        const text = readFile(file);
        if (text !== undefined) return ts.createSourceFile(file, text, language, true);
    },
    getDefaultLibFileName: () => "/lib/" + ts.getDefaultLibFileName(options),
    getCurrentDirectory: () => "/pkg", getCanonicalFileName: f => f,
    useCaseSensitiveFileNames: () => true, getNewLine: () => "\n",
    fileExists: f => readFile(f) !== undefined, readFile,
    writeFile() { throw Error("Static analysis cannot emit code"); }
});
const checker = program.getTypeChecker();
const result = {functions: [], calls: [], members: [], conditions: []};
const fileOf = n => n.getSourceFile().fileName.slice("/pkg/".length);
const id = n => fileOf(n) + ":" + n.getStart();
const line = (n, position) => n.getSourceFile().getLineAndCharacterOfPosition(position).line + 1;
function source(n) {
    return {file: fileOf(n), start_line: line(n, n.getStart()), end_line: line(n, n.end - 1)};
}
function location(n, owner) { return {source: source(n), start: n.getStart(), end: n.end, owner}; }
function constant(n) {
    if (ts.isStringLiteralLike(n)) return n.text;
    if (ts.isNumericLiteral(n)) return Number(n.text);
    if (n.kind === ts.SyntaxKind.TrueKeyword) return true;
    if (n.kind === ts.SyntaxKind.FalseKeyword) return false;
    if (n.kind === ts.SyntaxKind.NullKeyword) return null;
    if (ts.isPrefixUnaryExpression(n) && n.operator === ts.SyntaxKind.MinusToken && ts.isNumericLiteral(n.operand))
        return -Number(n.operand.text);
    if (ts.isArrayLiteralExpression(n)) {
        const values = n.elements.map(constant);
        if (!values.includes(undefined)) return values;
    }
    if (ts.isObjectLiteralExpression(n)) {
        const pairs = [];
        for (const p of n.properties) {
            if (!ts.isPropertyAssignment(p) || ts.isComputedPropertyName(p.name)) return;
            const value = constant(p.initializer);
            if (value === undefined) return;
            pairs.push([p.name.text, value]);
        }
        return Object.fromEntries(pairs);
    }
}

const choices = type => type.isUnion() ? type.types : [type];
const array = t => checker.isArrayType(t) || checker.isTupleType(t);
const object = t => !!(t.flags & ts.TypeFlags.Object || t.isIntersection()) && !array(t);
const propType = prop => checker.getTypeOfSymbolAtLocation(prop, prop.valueDeclaration || prop.declarations[0]);
function localFields(type) {
    return checker.getPropertiesOfType(type).filter(prop =>
        prop.declarations?.some(d => (ts.isPropertySignature(d) || ts.isPropertyDeclaration(d)) &&
                                 virtual.has(d.getSourceFile().fileName)));
}
function discriminant(variants) {
    if (variants.length < 2) return;
    for (const key of variants[0].keys()) {
        const fields = variants.map(v => v.get(key));
        if (fields.some(f => !f || f.flags & ts.SymbolFlags.Optional)) continue;
        const values = fields.map(f => propType(f).value);
        if (values.every(v => typeof v === "string" || typeof v === "number") &&
                new Set(values).size === fields.length) return {key, values};
    }
}
// A required argument slot is distinct from a required member on one possible type.
function requirements(parameters, params) {
    const rows = [];
    parameters.forEach((p, index) => {
        const spec = params[index];
        if (!spec.optional) rows.push({index, path: [], property: "presence", type: spec.type, source: source(p)});
        function visit(types, path, parentGuard, optional, ancestors) {
            const all = [...new Set(types.flatMap(choices))];
            if (spec.resultType) {
                const arrays = all.filter(t => checker.isArrayType(t));
                if (arrays.length && !arrays.some(t => ancestors.has(t))) {
                    visit(arrays.map(t => t.getNumberIndexType()), [...path, {kind:"each"}], parentGuard,
                          optional || arrays.length < all.length, new Set([...ancestors, ...arrays]));
                }
            }
            const parts = all.filter(object);
            if (!parts.length || parts.some(t => ancestors.has(t))) return;
            const next = new Set([...ancestors, ...parts]);
            const variants = parts.map(t => new Map(localFields(t).map(f => [f.name, f])));
            const tag = discriminant(variants);
            const objectGuard = {input_index: index, path, test: "object"};
            const guard = optional || parts.length < all.length ? objectGuard : parentGuard;
            const keys = new Set(variants.flatMap(v => [...v.keys()]));
            for (const key of keys) {
                const fields = variants.map(v => v.get(key));
                const required = f => f && !(f.flags & ts.SymbolFlags.Optional);
                const member = [...path, key];
                function emit(props, when, uncertain = false) {
                    const names = props.map(f => checker.typeToString(propType(f)));
                    rows.push({index, path: member, property: "presence", type: [...new Set(names)].join(" | "),
                        source: source(props[0].declarations[0]), when, ...(uncertain && {uncertain})});
                }
                const common = fields.every(required);
                if (common) emit(fields, guard);
                if (tag) {
                    fields.forEach((f, i) => {
                        if (!f) return;
                        const when = {input_index: index, path: [...path, tag.key], test: "equals", value: tag.values[i]};
                        if (!common && required(f)) emit([f], when);
                        visit([propType(f)], member, when, !required(f), next);
                    });
                } else if (common || !fields.some(required)) {
                    visit(fields.filter(Boolean).map(propType), member, guard, !common, next);
                } else {
                    emit(fields.filter(required), objectGuard, true);
                }
            }
        }
        if (p.type || spec.resultType)
            visit([spec.resultType ?? checker.getTypeAtLocation(p)], [], undefined, spec.optional, new Set());
    });
    return rows;
}

const definitions = new Map(), reassigned = new Set();
function definition(n) {
    if (ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n)) return n.name && n;
    if ((ts.isArrowFunction(n) || ts.isFunctionExpression(n)) &&
            ts.isVariableDeclaration(n.parent) && ts.isIdentifier(n.parent.name)) return n.parent;
}
function declare(n, owner) {
    const decl = definition(n);
    if (!decl || !n.body) return;
    const sourceNode = ts.isVariableDeclaration(decl) ? decl.parent.parent : decl;
    // TypeScript erases its explicit 'this' parameter. Only runtime arguments
    // participate in arity, defaults and field paths.
    const parameters = n.parameters.filter(p => p.name.getText() !== "this");
    const lastRequired = parameters.reduce((k, p, i) =>
        p.questionToken || p.dotDotDotToken || p.initializer ? k : i, -1);
    const params = parameters.map((p, i) => ({
        name: p.name.getText(), type: p.type?.getText() ?? null,
        optional: i > lastRequired,
        ...(p.initializer ? {initializer:p.initializer.getText(), default:constant(p.initializer)} : {})
    }));
    const body = sourceNode.getSourceFile();
    const declarations = body.symbol ? checker.getExportsOfModule(body.symbol) : [];
    const fn = {
        ...location(sourceNode, owner), id: id(decl), name: decl.name.getText(),
        public: declarations.some(sym => unalias(sym)?.declarations?.includes(decl)),
        params, variadic: n.parameters.some(p => !!p.dotDotDotToken),
        requirements: requirements(parameters, params), body_end: line(n, n.end - 1)
    };
    const close = n.getChildren().find(c => c.kind === ts.SyntaxKind.CloseParenToken);
    fn.source.end_line = line(n,close ? close.getStart() : n.parameters.end);
    // An exported signature can carry declared types through a returned local.
    // Keep private inferred returns and ordinary literal keys out of the contract.
    const signature = (n.type || fn.public) && checker.getSignatureFromDeclaration(n);
    if (signature) {
        const declared = checker.getReturnTypeOfSignature(signature);
        const resultType = n.modifiers?.some(m => m.kind === ts.SyntaxKind.AsyncKeyword)
            ? checker.getAwaitedType(declared) ?? declared : declared;
        const element = checker.isArrayType(resultType) && resultType.getNumberIndexType();
        if (element) fn.scalar_array = scalarType(element);
        const fields = requirements([n], [{resultType}]).filter(r => r.path.length);
        if (fields.length || n.type) fn.return_requirements = fields;
    }
    result.functions.push(fn);
    definitions.set(decl,fn.id);
    return fn.id;
}

function unalias(sym) {
    return sym && sym.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(sym) : sym;
}
function importOf(n) {
    while (ts.isPropertyAccessExpression(n)) n = n.expression;
    let decl = checker.getSymbolAtLocation(n)?.declarations?.[0];
    const name = decl && ts.isImportSpecifier(decl) ? (decl.propertyName || decl.name).text : undefined;
    while (decl && !ts.isImportDeclaration(decl)) decl = decl.parent;
    return {module:decl?.moduleSpecifier.text ?? null, imported_name:name};
}
function route(n) {
    let active = n, cleanup = null;
    while (active.parent && !ts.isFunctionLike(active.parent)) {
        const t = active.parent;
        if (ts.isTryStatement(t) && t.finallyBlock !== active) {
            if (active === t.tryBlock && t.catchClause) return {
                catch: source(t.catchClause), error: t.catchClause.variableDeclaration?.name.getText() ?? null,
                finally: cleanup || (t.finallyBlock ? source(t.finallyBlock) : null)
            };
            if (t.finallyBlock) cleanup ||= source(t.finallyBlock);
        }
        active = t;
    }
    return {catch:null, error:null, finally:cleanup};
}
function outer(n) {
    while (ts.isParenthesizedExpression(n.parent) || ts.isAsExpression(n.parent) ||
           ts.isNonNullExpression(n.parent) || ts.isTypeAssertionExpression(n.parent))
        n = n.parent;
    return n;
}
function explicitUndefined(expr) {
    const x = ts.skipParentheses(expr);
    return ts.isIdentifier(x) && x.text === "undefined" &&
        !!(checker.getTypeAtLocation(x).flags & ts.TypeFlags.Undefined);
}
const firstRead = new Map(), exposed = new Set();

// Only a fresh, unaliased local can be updated by replacing its value version.
// A call used as an expression may expose a different result (push returns a
// length and Date setters return a number). Leave those results to the author.
function localUpdate(n) {
    const expr = n.expression;
    const call = ts.isCallExpression(expr);
    const left = call ? expr.expression :
        ts.isBinaryExpression(expr) && expr.operatorToken.kind === ts.SyntaxKind.EqualsToken && expr.left;
    if (!left || !ts.isPropertyAccessExpression(left) || !ts.isIdentifier(left.expression)) return;
    const sym = checker.getSymbolAtLocation(left.expression);
    const decl = sym?.valueDeclaration;
    if (!decl || !ts.isVariableDeclaration(decl) || !decl.initializer || exposed.has(decl) || reassigned.has(sym)) return;
    const body = ts.findAncestor(decl, ts.isFunctionLike);
    if (!body || body !== ts.findAncestor(n, ts.isFunctionLike)) return;
    const init = ts.skipParentheses(decl.initializer);
    const row = {source:source(n), declaration:source(decl)};
    if (call) {
        const method = checker.getResolvedSignature(expr)?.declaration;
        if (!method || !program.isSourceFileDefaultLibrary(method.getSourceFile()) ||
                expr.arguments.length !== 1 || ts.isSpreadElement(expr.arguments[0])) return;
        const type = method.parent.name?.text;
        if (type === "Array" && method.name.text === "push" && ts.isArrayLiteralExpression(init)) {
            row.op = "append";
        } else if (type === "Date" && method.name.text.startsWith("set") && ts.isNewExpression(init)) {
            const ctor = checker.getResolvedSignature(init)?.declaration;
            if (!ctor || !program.isSourceFileDefaultLibrary(ctor.getSourceFile()) ||
                    ctor.parent.name?.text !== "DateConstructor") return;
            row.op = "relate";
        } else return;
    } else {
        if (!ts.isObjectLiteralExpression(init) || left.name.text === "__proto__" ||
            init.properties.some(p => !ts.isPropertyAssignment(p) && !ts.isShorthandPropertyAssignment(p))) return;
        row.op = "update_fields";
        row.field = left.name.text;
    }
    (result.local_updates ??= []).push(row);
}
function freshClock(receiver) {
    if (!receiver) return false;
    if (ts.isIdentifier(receiver)) {
        const decl = checker.getSymbolAtLocation(receiver)?.valueDeclaration;
        if (!decl || firstRead.get(decl) !== receiver || !decl.initializer) return false;
        receiver = decl.initializer;
    }
    if (!ts.isNewExpression(receiver) || receiver.arguments?.length) return false;
    const signature = checker.getResolvedSignature(receiver)?.declaration;
    return signature && program.isSourceFileDefaultLibrary(signature.getSourceFile()) &&
        signature.parent.name?.text === "DateConstructor";
}
// Domain-limited conversions are ordinary value computations that can interrupt
// the enclosing statement. Match a standard-library declaration, never spelling alone.
function fallibleValue(decl, receiver, args) {
    if (!decl || !program.isSourceFileDefaultLibrary(decl.getSourceFile())) return false;
    const name = decl.name?.text, owner = decl.parent.name?.text;
    if (owner === "Date" && name === "toISOString") return !freshClock(receiver);
    if (owner === "Number" && ["toFixed","toExponential","toPrecision","toString"].includes(name))
        return args.length > 0 && constant(args[0]) === undefined;
    return ts.isSourceFile(decl.parent) && ["encodeURI","decodeURI","encodeURIComponent","decodeURIComponent"].includes(name);
}
function pathJoin(n, parent, args, imported) {
    if (!["path", "node:path"].includes(imported.module) ||
        (imported.imported_name ?? n.expression.name?.text) !== "join") return;
    let field;
    if (ts.isPropertyAssignment(parent)) {
        const obj = parent.parent;
        if (!ts.isReturnStatement(outer(obj).parent) || ts.isComputedPropertyName(parent.name) ||
            obj.properties.some(p => ts.isSpreadAssignment(p) || ts.isComputedPropertyName(p.name) ||
                (p !== parent && p.name.text === parent.name.text))) return;
        field = parent.name.text;
    } else if (!ts.isVariableDeclaration(parent) && !ts.isReturnStatement(parent)) return;
    const parts = args.map(a => {
        if (ts.isStringLiteralLike(a)) return {literal:a.text};
        if (ts.isCallExpression(a) && !a.arguments.length && ts.isPropertyAccessExpression(a.expression) &&
            a.expression.name.text === "cwd" && a.expression.expression.getText() === "process" &&
            !checker.getSymbolAtLocation(a.expression.expression)?.valueDeclaration) return {cwd:true};
        if (!field) return projection(a);
    });
    if (parts.every(Boolean)) return {field, parts};
}
// The emitted value and the declared object can have different shapes.
function jsonEncoding(method, args) {
    if (!method || !program.isSourceFileDefaultLibrary(method.getSourceFile()) ||
        method.parent.name?.text !== "JSON" || method.name.text !== "stringify" ||
        !args.length || args.some(ts.isSpreadElement) ||
        (args[1] && constant(args[1]) !== null && !explicitUndefined(args[1]))) return;
    const arg = ts.skipParentheses(args[0]);
    const shape = jsonShape(checker.getTypeAtLocation(arg));
    const decl = ts.isCallExpression(arg) ? checker.getResolvedSignature(arg)?.declaration :
        unalias(checker.getSymbolAtLocation(arg))?.valueDeclaration;
    // A constructed object, inferred return type or assertion is not a key contract.
    if (!decl?.type || !virtual.has(decl.getSourceFile().fileName)) return {...shape, open_paths:[[]]};
    const required_paths = [], optional_paths = [], open_paths = [], member_types = [];
    function visit(type, path, seen) {
        const parts = choices(type).filter(t => !(t.flags & (ts.TypeFlags.Undefined | ts.TypeFlags.Null)));
        if (parts.every(t => t.flags & (ts.TypeFlags.StringLike | ts.TypeFlags.NumberLike | ts.TypeFlags.BooleanLike))) {
            // Optional keys constrain defined values. Don't widen literal types or drop null.
            if (path.length && (options.strictNullChecks ?? options.strict) &&
                !choices(type).some(t => t.flags & ts.TypeFlags.Null)) {
                const flags = checker.getNonNullableType(type).flags;
                const scalar = flags & ts.TypeFlags.String ? "string" : flags & ts.TypeFlags.Number ? "number" :
                    flags & ts.TypeFlags.Boolean ? "boolean" : null;
                if (scalar) member_types.push({path, type:scalar});
            }
            return;
        }
        const t = parts[0];
        if (parts.length !== 1 || !object(t) || t.getProperty("toJSON")) return open_paths.push(path);
        const fields = localFields(t).filter(f => {
            const decl = f.valueDeclaration || f.declarations[0];
            return decl.type && !ts.isPrivateIdentifier(decl.name) &&
                (!ts.isComputedPropertyName(decl.name) || ts.isStringLiteralLike(decl.name.expression));
        });
        if (!fields.length || fields.length !== t.getProperties().length || checker.getIndexInfosOfType(t).length)
            open_paths.push(path);
        for (const field of fields) {
            const node = field.valueDeclaration || field.declarations[0];
            const key = [...path, field.name];
            (field.flags & ts.SymbolFlags.Optional ? optional_paths : required_paths).push(key);
            if (seen.has(node)) open_paths.push(key);
            else visit(propType(field), key, new Set([...seen,node]));
        }
    }
    // Key presence applies at the declaring parent only. JSON can still omit undefined.
    visit(checker.getTypeFromTypeNode(decl.type), [], new Set());
    return {...shape, ...(required_paths.length && {required_paths}), ...(member_types.length && {member_types}),
            ...(optional_paths.length && {optional_paths}), ...(open_paths.length && {open_paths})};
}
function jsonShape(root, arrays) {
    const scalars = [], optional_scalars = [], custom = [], booleans = [];
    const scalar = ts.TypeFlags.StringLike | ts.TypeFlags.NumberLike | ts.TypeFlags.BooleanLike | ts.TypeFlags.Null;
    function visit(type, path, seen) {
        if (choices(type).some(t => t.getProperty("toJSON"))) {
            custom.push(path);
            return;
        }
        if (arrays && choices(type).every(array)) {
            const element = type.getNumberIndexType();
            const scalars = element ? jsonShape(element).scalars.filter(p => p.length) : [];
            arrays.push({path, scalars});
            return;
        }
        // For emitted fields only. An optional declaration cannot establish presence.
        if ((options.strictNullChecks ?? options.strict) &&
            choices(type).some(t => t.flags & ts.TypeFlags.BooleanLike) &&
            choices(type).every(t => t.flags & (ts.TypeFlags.BooleanLike | ts.TypeFlags.Undefined)))
            booleans.push(path);
        if (choices(type).every(t => t.flags & scalar)) {
            scalars.push(path);
            return;
        }
        // A declared T | undefined only identifies T when the key is emitted.
        if (choices(type).some(t => t.flags & scalar)
            && choices(type).every(t => t.flags & (scalar | ts.TypeFlags.Undefined))) {
            optional_scalars.push(path);
            return;
        }
        if (seen.has(type) || !object(type)) return;
        for (const field of type.getProperties()) {
            const decl = field.valueDeclaration || field.declarations?.[0];
            if (!decl || !virtual.has(decl.getSourceFile().fileName) || seen.has(decl)) continue;
            visit(checker.getTypeOfSymbolAtLocation(field, decl), [...path,field.name],
                  new Set([...seen,type,decl]));
        }
    }
    visit(root, [], new Set());
    return {scalars, custom, optional_scalars, ...(booleans.length && {booleans})};
}
// Keep evidence about the value when a member is actually built. An optional
// property on the completed object may have a narrower type inside its spread.
function recordObject(n) {
    if (!ts.isVariableDeclaration(n) || !n.initializer || !ts.isObjectLiteralExpression(n.initializer)) return;
    const shape = jsonShape(checker.getTypeAtLocation(n));
    // An own property exists even if JSON might omit its value. Only a
    // fixed literal, without computed names or spreads, closes the key set.
    const props = n.initializer.properties;
    if (props.length && props.every(p => (ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p)) &&
        (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)) && p.name.text !== "__proto__"))
        shape.keys = props.map(p => p.name.text);
    function visit(obj, path) {
        for (const p of obj.properties) {
            if (ts.isSpreadAssignment(p)) {
                const e = ts.skipParentheses(p.expression);
                if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken &&
                    ts.isObjectLiteralExpression(ts.skipParentheses(e.right))) {
                    const branch = ts.skipParentheses(e.right);
                    for (const field of jsonShape(checker.getTypeAtLocation(branch)).scalars) {
                        if (obj.properties.every(q => q === p || q.name && !ts.isComputedPropertyName(q.name)
                                && q.name.text !== field[0])) shape.scalars.push([...path, ...field]);
                    }
                }
            } else if (ts.isPropertyAssignment(p) && !ts.isComputedPropertyName(p.name) &&
                       ts.isObjectLiteralExpression(p.initializer)) {
                visit(p.initializer, [...path, p.name.text]);
            }
        }
    }
    visit(n.initializer, []);
    if (shape.keys || shape.scalars.length || shape.custom.length)
        (result.json_objects ??= []).push({source:source(n.parent.parent), ...shape});
}
// Only explicit, bodyless declarations describe external parameters. An inferred
// type at the call site would promote every supplied extra to a requirement.
function declaredInputs(method, args) {
    if (!method || method.body || !virtual.has(method.getSourceFile().fileName) ||
        !method.parameters || args.some(ts.isSpreadElement)) return;
    const rows = [], scalars = [];
    const params = method.parameters.filter(p => p.name.getText() !== "this");
    for (const [input_index, p] of params.slice(0, args.length).entries()) {
        if (!p.type || p.dotDotDotToken) break;
        function add(node, type, path, optional, seen) {
            const t = checker.getNonNullableType(type);
            const content = ts.getJSDocTags(node).some(tag => tag.tagName.text === "content");
            const container = !!(t.flags & (ts.TypeFlags.Unknown | ts.TypeFlags.Any |
                ts.TypeFlags.NonPrimitive | ts.TypeFlags.TypeParameter)) || object(t) && !array(t);
            rows.push({input_index, path, property:content || container ? "presence" : "value",
                       ...(optional && {if_present:true})});
            if (!content && path.length && choices(t).every(v => v.flags &
                (ts.TypeFlags.StringLike | ts.TypeFlags.NumberLike | ts.TypeFlags.BooleanLike)))
                scalars.push(rows.length - 1);
            if (content || !container || seen.has(t)) return;
            for (const f of localFields(t)) {
                const decl = f.valueDeclaration || f.declarations[0];
                if (decl.type) add(decl, propType(f), [...path, f.name],
                                   optional || !!(f.flags & ts.SymbolFlags.Optional), new Set([...seen, t]));
            }
        }
        add(p, checker.getTypeAtLocation(p), [], false, new Set());
    }
    if (rows.length) return {declaration:source(method), declared_inputs:rows,
                             ...(scalars.length && {declared_scalars:scalars})};
}
// Follow only immutable bindings that return this exact value or a fixed
// projection. A cast can be transparent here but never supplies a contract.
function returnedPath(expr, call, seen = new Set()) {
    if (!expr || seen.has(expr)) return;
    seen.add(expr);
    if (expr === call) return [];
    if (ts.isParenthesizedExpression(expr) || ts.isAsExpression(expr) ||
        ts.isTypeAssertionExpression(expr) || ts.isNonNullExpression(expr) || ts.isAwaitExpression(expr))
        return returnedPath(expr.expression, call, seen);
    if (ts.isPropertyAccessExpression(expr) || ts.isElementAccessExpression(expr)) {
        if (ts.isOptionalChain(expr)) return;
        const key = ts.isPropertyAccessExpression(expr) ? expr.name.text : constant(expr.argumentExpression);
        const path = returnedPath(expr.expression, call, seen);
        if (path && (typeof key === "string" || Number.isInteger(key) && key >= 0)) return [...path, key];
    }
    if (!ts.isIdentifier(expr)) return;
    let decl = checker.getSymbolAtLocation(expr)?.valueDeclaration, key;
    if (decl && ts.isBindingElement(decl)) {
        if (decl.initializer || decl.dotDotDotToken || !ts.isIdentifier(decl.name)) return;
        const pattern = decl.parent;
        if (ts.isArrayBindingPattern(pattern)) key = pattern.elements.indexOf(decl);
        else if (ts.isComputedPropertyName(decl.propertyName || decl.name)) return;
        else key = (decl.propertyName || decl.name).text;
        decl = pattern.parent;
    }
    if (decl && ts.isVariableDeclaration(decl) && decl.parent.flags & ts.NodeFlags.Const) {
        const path = returnedPath(decl.initializer, call, seen);
        if (path) return key === undefined ? path : [...path, key];
    }
}

function declaredOutputs(n, method, awaited) {
    // An explicit package declaration takes precedence, including an optional
    // or unknown result. A local adapter is a separate EM19 assumption.
    if (!(options.strictNullChecks ?? options.strict)) return;
    if (method && program.isSourceFileDefaultLibrary(method.getSourceFile())) return;
    const external = method?.type && !method.body && virtual.has(method.getSourceFile().fileName);
    const fn = external ? method : ts.findAncestor(n, ts.isFunctionLike);
    if (!fn?.type) return;
    let prefix = [];
    if (!external) {
        const block = fn.body;
        if (!block) return;
        const last = ts.isBlock(block) ? block.statements.at(-1) : block;
        if (!last || ts.isBlock(block) && !ts.isReturnStatement(last)) return;
        prefix = returnedPath(ts.isReturnStatement(last) ? last.expression : last, n);
        if (!prefix) return;
        // An early exit can filter out missing results. A write can create the
        // returned member locally. Neither establishes a service guarantee.
        function intervenes(node) {
            if (node.end <= n.end || node === last || ts.isFunctionLike(node)) return;
            if (ts.isReturnStatement(node) || ts.isThrowStatement(node)) return true;
            if ((ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) &&
                (ts.isAssignmentTarget(node) || ts.isDeleteExpression(node.parent)) &&
                returnedPath(node.expression, n)) return true;
            if (ts.isCallExpression(node)) {
                if (returnedPath(node.expression, n)) return true;
                const target = checker.getResolvedSignature(node)?.declaration;
                if (target && program.isSourceFileDefaultLibrary(target.getSourceFile()) &&
                    target.parent.name?.text === "ObjectConstructor" &&
                    ["assign", "defineProperty", "defineProperties"].includes(target.name?.text) &&
                    returnedPath(node.arguments[0], n)) return true;
            }
            return ts.forEachChild(node, intervenes);
        }
        if (ts.isBlock(block) && ts.forEachChild(block, intervenes)) return;
    }
    const declared = checker.getTypeFromTypeNode(fn.type);
    const root = (external ? awaited : fn.modifiers?.some(m => m.kind === ts.SyntaxKind.AsyncKeyword))
        ? checker.getAwaitedType(declared) : declared;
    const paths = [], members = [];
    function visit(t, path, seen, conditional = false) {
        if (!t || seen.has(t)) return;
        const scalar = ts.TypeFlags.StringLike | ts.TypeFlags.NumberLike | ts.TypeFlags.BooleanLike | ts.TypeFlags.Null;
        if (choices(t).some(x => !(x.flags & scalar) && !(array(x) || object(x) && !x.isClass() &&
                !x.getProperty("toJSON") && !x.getCallSignatures().length &&
                x.symbol?.declarations?.some(d => virtual.has(d.getSourceFile().fileName))))) return;
        // Optional containers and positional projections describe the value
        // when emitted. Neither the container nor any row is guaranteed.
        if (!conditional) paths.push(path);
        else if (array(t)) members.push({path, property:"cardinality"});
        else if (choices(t).every(x => x.flags & scalar)) members.push({path, property:"value"});
        const next = new Set([...seen, t]);
        if (checker.isTupleType(t)) {
            const types = checker.getTypeArguments(t);
            for (let i = 0; i < t.target.fixedLength; i++)
                if (t.target.elementFlags[i] & ts.ElementFlags.Required) visit(types[i], [...path, i], next, conditional);
        } else if (array(t)) {
            visit(t.getNumberIndexType(), [...path, {kind:"each"}], next, true);
        } else if (object(t)) {
            for (const f of localFields(t)) {
                const optional = !!(f.flags & ts.SymbolFlags.Optional);
                const field = propType(f);
                if (optional && choices(field).some(x => x.flags & ts.TypeFlags.Null)) continue;
                visit(optional ? checker.getNonNullableType(field) : field, [...path, f.name], next,
                      conditional || optional);
            }
        }
    }
    visit(root, prefix, new Set());
    if (paths.length) return {output_paths:paths, ...(members.length && {output_members:members}), output_source:source(fn.type),
                              output_basis:external ? "signature" : "adapter"};
}
// A local adapter can supply evidence for a query even without an SDK
// signature. Keep this separate from declared_inputs and output guarantees.
function adapterInputs(n, args) {
    if (args.length !== 1) return;
    const fn = ts.findAncestor(n, ts.isFunctionLike);
    if (!fn?.type || !fn.body || !ts.isBlock(fn.body)) return;
    const exit = fn.body.statements.at(-1);
    if (!exit || !ts.isReturnStatement(exit) || !exit.expression) return;
    const fields = localFields(checker.getAwaitedType(checker.getTypeFromTypeNode(fn.type)));
    if (!fields.length) return;
    function binding(expr) {
        expr = ts.skipOuterExpressions(expr);
        if (!ts.isIdentifier(expr)) return expr;
        const symbol = ts.isShorthandPropertyAssignment(expr.parent)
            ? checker.getShorthandAssignmentValueSymbol(expr.parent) : checker.getSymbolAtLocation(expr);
        const d = symbol?.valueDeclaration;
        return d && ts.isVariableDeclaration(d) && d.parent.flags & ts.NodeFlags.Const && d.initializer || expr;
    }
    // A fresh request object may be named just before the call. A const
    // binding by itself says nothing about writes through aliases in between.
    const packet = binding(args[0]);
    if (!ts.isObjectLiteralExpression(packet)) return;
    if (packet !== ts.skipOuterExpressions(args[0])) {
        const statement = ts.findAncestor(n, ts.isStatement);
        const declaration = ts.findAncestor(packet, ts.isVariableStatement);
        if (!statement || !declaration || !ts.isBlock(statement.parent) ||
            statement.parent.statements[statement.parent.statements.indexOf(statement) - 1] !== declaration ||
            declaration.declarationList.declarations.at(-1).initializer !== packet) return;
    }
    // A defaulted projection uses this reply without guaranteeing that
    // the projected member was present in the reply.
    let result = returnedPath(exit.expression, n);
    const out = binding(exit.expression);
    if (!result && ts.isObjectLiteralExpression(out) && out.properties.length === 1) {
        const p = out.properties[0];
        if (!ts.isPropertyAssignment(p) || !fields.some(f => f.name === p.name.text)) return;
        let expr = p.initializer;
        if (ts.isBinaryExpression(expr) &&
            [ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken].includes(expr.operatorToken.kind)
            && constant(expr.right) !== undefined) expr = expr.left;
        result = returnedPath(expr, n);
        if (result?.at(-1) !== p.name.text) return;
    }
    if (!result) return;
    // Identify a dedicated resource constructor in the package. A bare
    // literal string, arbitrary text or untyped expression is insufficient.
    function resource(expr) {
        let v = binding(expr);
        if (ts.isTemplateExpression(v) && v.templateSpans.length === 1 &&
            !v.head.text && /^\/[^\s]+$/.test(v.templateSpans[0].literal.text))
            v = binding(v.templateSpans[0].expression);
        if (!ts.isCallExpression(v)) return;
        const helper = checker.getResolvedSignature(v)?.declaration;
        if (!helper?.body || !virtual.has(helper.getSourceFile().fileName)) return;
        const last = ts.isBlock(helper.body) ? helper.body.statements.at(-1) : helper.body;
        const path = last && ts.isReturnStatement(last) ? last.expression : last;
        if (path && ts.isTemplateExpression(path) && /^[^\s/]+\/$/.test(path.head.text))
            return source(path);
    }
    // One typed collection per role. Put the actual reply paths in the facts
    // so demand transfer never matches a spelling on an unrelated branch.
    const vector = f => {
        const t = checker.getNonNullableType(propType(f));
        return array(t) && t.getNumberIndexType();
    };
    const collections = fields.filter(vector);
    const each = {kind:"each"};
    const inputs = [];
    for (const p of packet.properties) {
        if (!(ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p)) ||
            ts.isComputedPropertyName(p.name)) return;
        const name = p.name.text;
        const v = p.initializer || p.name;
        const route = resource(v);
        if (route) {
            inputs.push({path:[name], source:route, role:"resource",
                members:fields.map(f => f.name)});
            continue;
        }
        // Require a matching typed vector of named descriptors in the
        // result. Never infer arbitrary switches or extra descriptor keys.
        if (!ts.isArrayLiteralExpression(v)) continue;
        const column = name.replace(/s$/, "");
        const sameFamily = f => f.name.startsWith(column) &&
            (f.name === column || /^[A-Z_]/.test(f.name.slice(column.length)));
        const headers = collections.filter(sameFamily);
        const values = collections.flatMap(parent => localFields(vector(parent))
            .filter(f => sameFamily(f) && vector(f))
            .map(f => [parent.name, each, f.name]));
        for (const [i, member] of v.elements.entries()) {
            if (!ts.isObjectLiteralExpression(member) || member.properties.length !== 1) continue;
            const cell = member.properties[0];
            if (!ts.isPropertyAssignment(cell) || ts.isComputedPropertyName(cell.name) ||
                !ts.isStringLiteralLike(cell.initializer) || !cell.initializer.text) continue;
            const matching = headers.filter(f => vector(f).getProperty(cell.name.text));
            if (matching.length !== 1) continue;
            const field = matching[0];
            const vectors = [[field.name]];
            if (values.length === 1) vectors.push(values[0]);
            // Count the original elements, including unrecognised descriptors.
            // One statically named column does not imply a one-column request.
            inputs.push({path:[name, i, cell.name.text], source:source(field.declarations[0]),
                         role:"column", vectors,
                         ...(v.elements.length === 1 && values.length === 1 && {sole:cell.initializer.text})});
        }
    }
    if (!inputs.length) return;
    // A path-shaped argument alone cannot disambiguate multiple locators.
    const roles = inputs.filter(r => r.role === "resource");
    const adapter_inputs = roles.length === 1 && (packet.properties.length === 1 || inputs.length > 1)
        ? inputs : inputs.filter(r => r.role !== "resource");
    if (adapter_inputs.length) return {adapter_inputs, adapter_result:result};
}
// A required handle can depend on configuration without exposing that
// configuration in a later request. Index checks by declaration, not spelling.
const checkedFields = new Map();
function factoryInputs(n, args) {
    const parent = outer(n).parent;
    if (!ts.isReturnStatement(parent)) {
        const assigned = ts.isVariableDeclaration(parent) ? parent.name :
            ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken && parent.left;
        if (!assigned || !ts.isIdentifier(assigned)) return;
        const statement = ts.findAncestor(n, ts.isStatement);
        const block = statement?.parent;
        if (!block || !ts.isBlock(block)) return;
        const next = block.statements[block.statements.indexOf(statement) + 1];
        if (!next || !ts.isReturnStatement(next) || !next.expression || !ts.isIdentifier(next.expression) ||
            checker.getSymbolAtLocation(next.expression) !== checker.getSymbolAtLocation(assigned)) return;
    }
    function handle(expr) {
        if (ts.isIdentifier(expr)) {
            const sym = ts.isShorthandPropertyAssignment(expr.parent)
                ? checker.getShorthandAssignmentValueSymbol(expr.parent) : checker.getSymbolAtLocation(expr);
            const d = sym?.valueDeclaration;
            if (!d || !ts.isVariableDeclaration(d) || !(d.parent.flags & ts.NodeFlags.Const) || !d.initializer) return;
            expr = d.initializer;
        }
        if (ts.isCallExpression(expr)) {
            const body = checker.getResolvedSignature(expr)?.declaration?.body;
            if (!body || !ts.isBlock(body) || !body.statements.slice(0,-1).every(ts.isVariableStatement)) return;
            const last = body.statements.at(-1);
            if (!last || !ts.isReturnStatement(last) || !last.expression) return;
            expr = last.expression;
        }
        if (ts.isNewExpression(expr) && importOf(expr.expression).module) return source(expr);
    }
    const inputs = [];
    function visit(value, input_index, path) {
        if (ts.isObjectLiteralExpression(value)) {
            const entries = new Map();
            for (const p of value.properties) {
                if (!(ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p))
                    || ts.isComputedPropertyName(p.name)) return;
                entries.set(p.name.text, p.initializer || p.name);
            }
            for (const [name, child] of entries) visit(child, input_index, [...path, name]);
        } else if (ts.isNewExpression(n) && ts.isPropertyAccessExpression(value) && scalarValue(value)) {
            const prop = checker.getSymbolAtLocation(value.name);
            const check = checkedFields.get(prop?.valueDeclaration);
            if (check && !(prop.flags & ts.SymbolFlags.Optional))
                inputs.push({input_index, path, role:"configuration", source:source(value), check});
        } else {
            const created = handle(value);
            if (created) inputs.push({input_index, path, role:"handle", source:created});
        }
    }
    args.forEach((arg, i) => visit(arg, i, []));
    if (inputs.length) return {factory_inputs:inputs};
}
function call(n, owner) {
    const e = n.expression;
    const receiver = ts.isPropertyAccessExpression(e) ? e.expression : null;
    const symbol = unalias(checker.getSymbolAtLocation(receiver ? e.name : e));
    const args = Array.from(n.arguments || []);
    const invocation = outer(n), awaited = ts.isAwaitExpression(invocation.parent);
    const value = awaited ? outer(invocation.parent) : invocation;
    const parent = value.parent;
    const assignment = ts.isVariableDeclaration(parent) ? parent.name : undefined;
    const assignedMember = ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
        parent.right === value && ts.isPropertyAccessExpression(parent.left) && ts.isIdentifier(parent.left.expression)
        ? parent.left.name.text : undefined;
    const direct = assignment ? ts.isIdentifier(assignment) :
        ts.isReturnStatement(parent) || ts.isExpressionStatement(parent) ||
        ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken &&
            parent.right === value && !ts.isObjectLiteralExpression(parent.left) && !ts.isArrayLiteralExpression(parent.left);
    const matches = symbol?.declarations?.filter(d => definitions.has(d)) || [];
    const target = matches.length === 1 && !reassigned.has(symbol) ? definitions.get(matches[0]) : null;
    const method = checker.getResolvedSignature(n)?.declaration;
    const arrayMethod = method && program.isSourceFileDefaultLibrary(method.getSourceFile()) &&
        ["Array", "ReadonlyArray"].includes(method.parent.name?.text);
    const imported = importOf(e);
    const array_inputs = [];
    if (!target && awaited && (options.strictNullChecks ?? options.strict) && !args.some(ts.isSpreadElement)) {
        args.forEach((arg, input_index) => {
            while (ts.isParenthesizedExpression(arg)) arg = arg.expression;
            if (ts.isAsExpression(arg) || ts.isTypeAssertionExpression(arg)) return;
            const paths = [];
            jsonShape(checker.getTypeAtLocation(arg), paths);
            for (const field of paths) array_inputs.push({input_index, ...field});
        });
    }
    result.calls.push({...location(n, owner), ...route(n), awaited, construct:ts.isNewExpression(n),
        callee: receiver ? e.name.getText() : e.getText(), receiver:receiver?.getText() ?? null,
        args:args.map(a=>a.getText()), arg_sources:args.map(a=>location(a,owner)),
        whole_args:args.flatMap((a,i) => {
            const parameter = parameterName(a);
            return parameter ? [[i,parameter]] : [];
        }),
        object_args:args.flatMap((a,i) => {
            if (!ts.isIdentifier(a)) return [];
            const decl = checker.getSymbolAtLocation(a)?.valueDeclaration;
            if (!decl || !ts.isVariableDeclaration(decl) || !decl.initializer ||
                !ts.isObjectLiteralExpression(decl.initializer) || firstRead.get(decl) !== a ||
                !(decl.parent.flags & ts.NodeFlags.Const) ||
                ts.findAncestor(decl, ts.isFunctionLike) !== ts.findAncestor(a, ts.isFunctionLike)) return [];
            return [[i,decl.initializer.getStart()]];
        }),
        strings:args.flatMap((a,i) => ts.isStringLiteralLike(a) ? [[i,a.text]] : []),
        ...(arrayMethod && {array_method: true}),
        ...(array_inputs.length && {array_inputs}),
        ...(arrayMethod && method.name?.text === "push" && args.length === 1 &&
            (ts.isIdentifier(args[0]) || ts.isObjectLiteralExpression(args[0])) &&
            {json_item:jsonShape(checker.getTypeAtLocation(args[0]))}),
        undefined_args: args.flatMap((arg,i) => explicitUndefined(arg) ? [i] : []),
        ...imported, direct, target, path_join:pathJoin(n, parent, args, imported),
        json_encoding:jsonEncoding(method, args),
        ...(!target && declaredInputs(method, args)),
        ...(!target && !method && imported.module && direct && factoryInputs(n, args)),
        ...(!target && !method && awaited && receiver && adapterInputs(n, args)),
        ...(!target && ts.isCallExpression(n) && declaredOutputs(n, method, awaited)),
        async: !!target && !!(ts.getCombinedModifierFlags(matches[0].initializer ?? matches[0]) & ts.ModifierFlags.Async),
        assigned: assignment?.getText(), assignedMember, tail: ts.isReturnStatement(value.parent),
        ...(fallibleValue(method,receiver,args) && {fallible_value:true}),
    });
}
function projection(n) {
    const keys = [];
    const array_length = ts.isPropertyAccessExpression(n) && n.name.text === "length" &&
        choices(checker.getNonNullableType(checker.getTypeAtLocation(n.expression))).every(array);
    while (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n)) {
        const key = ts.isPropertyAccessExpression(n) ? n.name.text : constant(n.argumentExpression);
        if (typeof key !== "string" && typeof key !== "number") return;
        keys.unshift(key);
        n = n.expression;
    }
    if (ts.isIdentifier(n)) return {operand:n.text, path:keys, array_length};
}
function parameterName(n) {
    if (!ts.isIdentifier(n)) return;
    const sym = ts.isShorthandPropertyAssignment(n.parent)
        ? checker.getShorthandAssignmentValueSymbol(n.parent) : checker.getSymbolAtLocation(n);
    const decl = sym?.valueDeclaration;
    if (decl && ts.isParameter(decl) && decl.parent === ts.findAncestor(n, ts.isFunctionLike) &&
        !reassigned.has(sym)) return n.text;
}
function formatted(parts) {
    return parts.every(x => x.literal !== undefined)
        ? {literal:parts.map(x => String(x.literal)).join("")} : {parts};
}
function scalarType(type) {
    return choices(type).every(t => t.flags &
        (ts.TypeFlags.StringLike | ts.TypeFlags.BooleanLike | ts.TypeFlags.NumberLike));
}
function scalarValue(n) {
    return scalarType(checker.getTypeAtLocation(n));
}
function textPart(n) {
    const item = sourceValue(n);
    if (item?.operand && !scalarValue(n)) item.opaque = true;
    return item;
}
// Describe the written value, independent of what a later consumer reads.
// An incomplete expression stays with the ordinary processing rule.
function sourceValue(n) {
    n = ts.skipParentheses(n);
    if (ts.isAsExpression(n) || ts.isSatisfiesExpression(n)) return sourceValue(n.expression);
    if (ts.isObjectLiteralExpression(n)) {
        const fields = [];
        let base;
        for (const item of n.properties) {
            if (ts.isSpreadAssignment(item) && !base && !fields.length) {
                base = sourceValue(item.expression);
                if (!base?.operand) return;
                continue;
            }
            if (!(ts.isPropertyAssignment(item) || ts.isShorthandPropertyAssignment(item)) ||
                ts.isComputedPropertyName(item.name) || item.name.text === "__proto__") return;
            const key = item.name.text;
            const value = sourceValue(item.initializer || item.name);
            if (!value || fields.some(f => f.key === key)) return;
            fields.push({key, value});
        }
        return {fields, base};
    }
    if (ts.isTemplateExpression(n)) {
        const parts = [{literal:n.head.text}];
        for (const span of n.templateSpans) {
            const value = textPart(span.expression);
            if (!value || value.fields || value.index) return;
            parts.push(...(value.parts || [value]), {literal:span.literal.text});
        }
        return formatted(parts);
    }
    if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.PlusToken &&
            choices(checker.getTypeAtLocation(n)).every(t => t.flags & ts.TypeFlags.StringLike)) {
        const a = textPart(n.left), b = textPart(n.right);
        if (a && b && !a.fields && !b.fields && !a.index && !b.index)
            return formatted([...(a.parts || [a]), ...(b.parts || [b])]);
        return;
    }
    const literal = constant(n);
    if (literal !== undefined) return {literal};
    if (ts.isOptionalChain(n) || explicitUndefined(n)) return;
    const ref = projection(n);
    if (ref) {
        let root = n;
        while (ts.isPropertyAccessExpression(root) || ts.isElementAccessExpression(root)) root = root.expression;
        return ref.array_length ? undefined : {...ref, parameter:parameterName(root)};
    }
    if (ts.isElementAccessExpression(n) && array(checker.getTypeAtLocation(n.expression)) &&
            checker.getTypeAtLocation(n.argumentExpression).flags & ts.TypeFlags.NumberLike) {
        const collection = projection(n.expression), index = projection(n.argumentExpression);
        if (collection && index) return {collection, index};
    }
}
function recordValue(n, owner) {
    const declaration = ts.isVariableDeclaration(n) && ts.isIdentifier(n.name);
    const expr = declaration ? n.initializer : ts.isReturnStatement(n) ? n.expression : n;
    if (!expr) return;
    const value = sourceValue(expr);
    if (!value || !value.fields && !value.parts && !value.index && !value.path?.length) return;
    const statement = declaration ? n.parent.parent : n;
    (result.values ??= []).push({...location(statement,owner), value, start:expr.getStart(),
        name:declaration ? n.name.text : undefined, argument:n === expr});
}
function comparison(n, owner) {
    const op = n.operatorToken.getText();
    if (!["===", "==", "!==", "!=", ">", ">=", "<", "<="].includes(op)) return;
    const ref = projection(n.left);
    if (!ref) return;
    const undef = explicitUndefined(n.right);
    const value = undef ? "undefined" : constant(n.right);
    if (value === undefined || value !== null && typeof value === "object") return;
    const x = outer(n), parent = x.parent;
    const predicate = ts.isIfStatement(parent) || ts.isWhileStatement(parent) || ts.isDoStatement(parent) ||
                      ts.isVariableDeclaration(parent) || ts.isReturnStatement(parent) ||
                      ts.isConditionalExpression(parent) && parent.condition === x ||
                      ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    const member = ts.isPropertyAssignment(parent) && parent.initializer === x &&
        !ts.isComputedPropertyName(parent.name) ? parent.name.text : undefined;
    result.conditions.push({...location(n,owner), ...ref, op, value, undefined:!!undef, text:n.getText(), predicate, member});
}
function walk(n, owner, index) {
    if (index && ts.isIfStatement(n) && ts.isPrefixUnaryExpression(n.expression) &&
        n.expression.operator === ts.SyntaxKind.ExclamationToken && ts.isPropertyAccessExpression(n.expression.operand)) {
        const decl = checker.getSymbolAtLocation(n.expression.operand.name)?.valueDeclaration;
        if (decl && ts.isPropertySignature(decl) && virtual.has(decl.getSourceFile().fileName))
            checkedFields.set(decl, source(n.expression));
    }
    if (index && ts.isIdentifier(n) && n.parent.name !== n) {
        const decl = checker.getSymbolAtLocation(n)?.valueDeclaration;
        if (decl && ts.isVariableDeclaration(decl) && !firstRead.has(decl)) firstRead.set(decl,n);
    }
    if (ts.isFunctionLike(n)) owner = (index ? declare(n,owner) : definitions.get(definition(n))) || owner;
    if (index && ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken)
        reassigned.add(unalias(checker.getSymbolAtLocation(n.left)));
    ts.forEachChild(n, child => walk(child, owner, index));
    if (index) return;
    // Record the maximal read, including bare uses. A method call can observe
    // its receiver, and a dynamic access can observe any member of its base.
    if (ts.isIdentifier(n) && (n.parent.name !== n || ts.isShorthandPropertyAssignment(n.parent))) {
        let x = n;
        while ((ts.isPropertyAccessExpression(x.parent) || ts.isElementAccessExpression(x.parent)) &&
               x.parent.expression === x && projection(x.parent)) x = x.parent;
        if (x !== n && ts.isCallExpression(x.parent) && x.parent.expression === x) x = x.expression;
        (result.operand_reads ??= []).push({source:source(n), ...projection(x)});
    }
    if (ts.isShorthandPropertyAssignment(n)) {
        const decl = checker.getShorthandAssignmentValueSymbol(n)?.valueDeclaration;
        if (decl) exposed.add(decl);
    } else if (ts.isIdentifier(n) && n.parent.name !== n &&
            !(ts.isPropertyAccessExpression(n.parent) && n.parent.expression === n)) {
        const decl = checker.getSymbolAtLocation(n)?.valueDeclaration;
        if (decl && ts.isVariableDeclaration(decl)) exposed.add(decl);
    }
    if (ts.isExpressionStatement(n)) localUpdate(n);
    if (ts.isVariableDeclaration(n)) recordObject(n);
    if (ts.isCallExpression(n) || ts.isNewExpression(n)) {
        call(n,owner);
        for (const arg of n.arguments || []) recordValue(arg,owner);
    }
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) || ts.isReturnStatement(n))
        recordValue(n,owner);
    if (ts.isBinaryExpression(n)) comparison(n,owner);
    if (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n)) {
        // A meta-property has a runtime value. Only attach it to an unconditional
        // scalar comparison, never lift a read out of a short circuit or branch.
        if (ts.isMetaProperty(n.expression)) {
            let x = n;
            while (ts.isPropertyAccessExpression(x.parent) || ts.isParenthesizedExpression(x.parent) ||
                   ts.isNewExpression(x.parent) || ts.isCallExpression(x.parent)) x = x.parent;
            const test = x.parent;
            if (ts.isBinaryExpression(test) && ["===", "!==", "==", "!=", "<", "<=", ">", ">="].includes(test.operatorToken.getText()))
                (result.runtime_reads ??= []).push({source:source(test), name:n.getText()});
        }
        const ref = projection(n);
        if (ref) result.members.push({...location(n,owner), ...ref, text:n.getText(),
            ...(scalarValue(n) && {scalar:true}),
            ...(ref.path.length > 1 && !ts.isOptionalChain(n) && route(n))});
    }
}
const sources = program.getSourceFiles().filter(f => !f.isDeclarationFile && virtual.has(f.fileName));
// An instruction can cover multiple statements, even on the same physical line.
// Keep bare side-effect imports and real module statements distinct from bindings.
result.module_statements = {};
for (const f of sources) {
    result.module_statements[fileOf(f)] = f.statements.map(s => {
        const clause = ts.isImportDeclaration(s) && s.importClause;
        const names = clause?.namedBindings;
        const bound = clause?.name || names?.name || names?.elements?.length;
        const span = source(s);
        return [span.start_line, span.end_line, !!bound];
    });
    walk(f,null,true);
}
for (const f of sources) walk(f,null,false);
process.stdout.write(JSON.stringify(result));
