import path from 'node:path';
import fs from 'node:fs';
import MagicString, { Bundle } from 'magic-string';
import { createInstrumenter } from '@vitest/istanbul-lib-instrument';
import { isClientModule, readClientSource, stripTypes, unwrapModule } from '../../../scripts/client-source.mjs';

function scriptInstrumenter() {
  return createInstrumenter({
    coverageVariable: '__VITEST_COVERAGE__', coverageGlobalScope: 'this',
    coverageGlobalScopeFunc: true, produceSourceMap: true,
    preserveComments: true, compact: false,
  });
}

// The build joins fragments that may share a block or class. Instrument that
// exact executable unit and use its concatenation map to recover module lines.
export function instrumentBundle(fs, filename) {
  const dir = path.join(path.dirname(filename), path.basename(filename) === 'client.js' ? 'src' : 'src/debug');
  const sources = fs.readdirSync(dir).filter(isClientModule).sort().map(name => path.join(dir, name));
  const contents = sources.map(source => {
    const code = fs.readFileSync(source, 'utf8');
    return source.endsWith('.ts') ? unwrapModule(stripTypes(code, source), source).code : code;
  });
  // build-client.sh puts text of its own before and after the modules (the
  // function around them, the double-load guard, the bundle's name).
  const original = fs.readFileSync(filename, 'utf8');
  const joined = contents.join('');
  const start = original.indexOf(joined);
  const end = original.slice(start + joined.length);
  if (start < 0 || !/^\n(window\.djust\._clientBundle = .*\n)?\}\)\(\);\n$/.test(end)) throw new Error(`Stale bundle: ${filename}. Run make build-js.`);
  const bundle = new Bundle({ separator: '', intro: original.slice(0, start) });
  sources.forEach((source, i) => bundle.addSource({ filename: source, content: new MagicString(contents[i]) }));
  bundle.append(end);
  const map = bundle.generateMap({ hires: true, includeContent: true, file: filename });
  const instrumenter = scriptInstrumenter();
  const code = instrumenter.instrumentSync(original, filename, JSON.parse(map.toString()));
  return { code, coverage: instrumenter.lastFileCoverage(), sources };
}

// Use explicitly for independently executable modules. Source-inspection tests
// keep readFileSync so instrumentation never changes their text assertions.
export function readScript(filename) {
  const source = readClientSource(filename);
  if (!globalThis.__VITEST_COVERAGE__) return source;
  return instrumentSource(source, filename);
}

export function instrumentSource(source, filename) {
  const absolute = path.resolve(filename);
  const map = new MagicString(source).generateMap({ hires: true, includeContent: true, source: absolute });
  return scriptInstrumenter().instrumentSync(source, absolute + '.instrumented', JSON.parse(map.toString()));
}
