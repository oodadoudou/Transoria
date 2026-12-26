import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';
import { classifyToolFailure, withoutExceptionName } from '../src/pages/general-tools/toolFailure.ts';

const root = fileURLToPath(new URL('../src/', import.meta.url));

function sources(folder = root) {
  return readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(folder, entry.name);
    if (entry.isDirectory()) return sources(file);
    if (!/\.tsx?$/.test(entry.name)) return [];
    const kind = file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
    return [[file, ts.createSourceFile(file, readFileSync(file, 'utf8'), ts.ScriptTarget.Latest, true, kind)]];
  });
}

function inlineCallback(argument, source) {
  if (!ts.isIdentifier(argument)) return argument;
  let found = argument;
  const visit = (node) => {
    if (ts.isVariableDeclaration(node) && node.name.getText() === argument.text) found = node.initializer;
    ts.forEachChild(node, visit);
  };
  visit(source);
  return found && ts.isCallExpression(found) ? found.arguments[0] : found;
}

function returnedValues(callback) {
  if (!ts.isBlock(callback.body)) return [callback.body];
  const values = [];
  const visit = (node) => {
    if (ts.isFunctionLike(node)) return;
    if (ts.isReturnStatement(node) && node.expression) values.push(node.expression);
    ts.forEachChild(node, visit);
  };
  ts.forEachChild(callback.body, visit);
  return values;
}

// React calls whatever an effect returns when the page is left. A browser method that starts
// returning a Promise then takes the whole app down, so only real cleanups may be returned.
test('effects return nothing but a cleanup function', () => {
  // Setters return nothing; ``watch`` and a plain name hand back a cleanup.
  const allowed = /^(?:[a-z]\w*$|set[A-Z]\w*\(|\w+Store\.setState\(|watch\()/;
  const problems = [];
  let effects = 0;
  for (const [file, source] of sources()) {
    const visit = (node) => {
      if (ts.isCallExpression(node) && /^(React\.)?use(Layout|Insertion)?Effect$/.test(node.expression.getText())) {
        effects++;
        const callback = inlineCallback(node.arguments[0], source);
        assert.ok(ts.isFunctionLike(callback), `${file}: effect callback must be readable here`);
        if (callback.modifiers?.some((modifier) => modifier.kind === ts.SyntaxKind.AsyncKeyword)) problems.push(`${file}: async effect`);
        for (const value of returnedValues(callback)) {
          if (ts.isFunctionLike(value) || allowed.test(value.getText())) continue;
          problems.push(`${file}: ${value.getText().slice(0, 100)}`);
        }
      }
      ts.forEachChild(node, visit);
    };
    visit(source);
  }
  assert.ok(effects > 150, 'the scan reads the real sources');
  assert.deepEqual(problems, []);
});

test('no tool page lets a failed request pass without telling the user', () => {
  for (const [file, source] of sources(path.join(root, 'pages/general-tools'))) {
    assert.doesNotMatch(source.getText(), /throw error;/, file);
    assert.doesNotMatch(source.getText(), /if \(BridgeError\.isBridgeError\(error\)\) set\w*Error\(error\);\n\s*\}/, file);
  }
});

test('every page and the app itself sit inside an error boundary', () => {
  assert.match(readFileSync(path.join(root, 'App.tsx'), 'utf8'), /<ErrorBoundary resetKey=\{routeKey\}>\s*<PageBody/);
  assert.match(readFileSync(path.join(root, 'main.tsx'), 'utf8'), /<ErrorBoundary>[\s\S]*<EpubEditorWindow \/>[\s\S]*<App \/>[\s\S]*<\/ErrorBoundary>/);
});

test('backend messages are recognised', () => {
  for (const [message, kind] of [
    ['ValueError: EPUB pages are DRM protected', 'drm'],
    ['BadZipFile: File is not a zip file', 'damaged'],
    ['File is not a zip file', 'damaged'],
    ['ValueError: Invalid EPUB page: OEBPS/a.xhtml', 'damaged'],
    ['ValueError: OPF file not found', 'damaged'],
    ['ValueError: no readable spine documents found in selected EPUB files', 'noText'],
    ["PermissionError: [Errno 13] Permission denied: '/x/out.epub'", 'permission'],
    ['PermissionError: [WinError 32] The process cannot access the file because it is being used by another process', 'inUse'],
    ['OSError: [Errno 28] No space left on device', 'diskFull'],
    ["FileNotFoundError: [Errno 2] No such file or directory: 'a.epub'", 'missing'],
    ['Unhandled error in epub_metadata.read: BadZipFile: File is not a zip file', 'damaged'],
    ['something new', 'unknown'],
  ]) assert.equal(classifyToolFailure(message), kind, message);
  assert.equal(withoutExceptionName('zipfile.BadZipFile: File is not a zip file'), 'File is not a zip file');
  assert.equal(withoutExceptionName('Unhandled error in epub_metadata.read: KeyError: x'), 'x');
  assert.equal(withoutExceptionName('page 3: broken'), 'page 3: broken');
});
