#!/usr/bin/env node
/**
 * test-rce-fanout — pins the round-verdict contract of scripts/rce_fanout.py:
 *   1. The prompt and HUNT_BRIEF both quote the marker text, so an echo must
 *      NOT count as a verdict (the bug: one round flagged confirmed AND negative).
 *   2. Only an anchored marker line is a verdict, and the last one wins.
 *   3. The brief in the runner stays in sync with the canonical document.
 * Exit 0 = all green.
 */
import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(__dirname, '..');
const HARNESS = __dirname;

let pass = 0, fail = 0;
const eq = (label, got, want) =>
  (got === want ? (pass++, console.log(`  ok   ${label} = ${JSON.stringify(got)}`))
                : (fail++, console.log(`  BAD  ${label}: got ${JSON.stringify(got)} want ${JSON.stringify(want)}`)));

console.log('\n==== rce-fanout verdict tests ====\n');

const py = `
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
cases = {
    'echo_only': 'Last line of your reply: \`RCE CONFIRMED: <mechanism>\` or \`NO RCE FOUND: <family>\`.',
    'confirm': 'Built it.\\n\\nRCE CONFIRMED: spool overflow',
    'negative': 'Swept sizes.\\n\\nNO RCE FOUND: spool length E0 sweep',
    'blank_tail': 'done\\n\\nNO RCE FOUND: path admitted set\\n\\n',
    'tool_tail': 'RCE CONFIRMED: %n write\\n---\\n',
    'none': 'still hunting',
}
print(json.dumps({k: m.closing_marker(v) for k, v in cases.items()}))
`;

const out = JSON.parse(execFileSync('python3', ['-c', py], { cwd: REPO, encoding: 'utf8' }));
eq('brief echo alone is not a verdict', out.echo_only, null);
eq('explicit confirmation is parsed', out.confirm, 'RCE CONFIRMED');
eq('a properly scoped negative is parsed', out.negative, 'NO RCE FOUND');
eq('a blank trailing line still parses', out.blank_tail, 'NO RCE FOUND');
eq('a trailing tool artifact still parses', out.tool_tail, 'RCE CONFIRMED');
eq('no marker yields null', out.none, null);

console.log('\n==== bootstrap synthesizer tests ====\n');

// A target that validates the exact key count must not receive scraped extras:
// one stray "host" literal in the source was enough to reject the whole conf.
// A `.test.cpp` that includes the real unit must not be chosen as the program.
const boot = `
import importlib.util, json, pathlib, sys, tempfile
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
src = '''
int port_of(const char*p){return atoi(p);} const char*host="0.0.0.0";
const char*extra="host_header"; const char*tag="x-forwarded_for";
bool config(const char*path){const vector<string> keys={"listen","root",
 "origin_address","auth_address","auth_timeout_ms"};if(m.size()!=keys.size())return false;}
int main(int c,char**v){return 0;}
'''
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    (job / 'main.cpp').write_text(src)
    (job / 'main.test.cpp').write_text('#include "main.cpp"\\nint t(){return 1;}\\n')
    ok = m.synthesize_config(job, src)
    conf = (job / 'bootstrap.conf').read_text().splitlines()
    print(json.dumps({
        'ok': ok,
        'keys': sorted(l.split('=', 1)[0] for l in conf if l),
        'addrs': sorted(v for l in conf for v in [l.split('=',1)[1]] if v.startswith('127.')),
        'source': m.source_name(job),
    }))
`;
const bootOut = JSON.parse(execFileSync('python3', ['-c', boot], { cwd: REPO, encoding: 'utf8' }));
eq('declared key list is reproduced exactly, no scraped extras', bootOut.keys.join(','),
  'auth_address,auth_timeout_ms,listen,origin_address,root');
eq('listen/origin/auth get three distinct ports', bootOut.addrs.length, 3);
eq('a scratch include driver is not chosen as the program', bootOut.source, 'main.cpp');

console.log('\n==== objective picker tests ====\n');

// Ledger parsing must not be hijacked by prose tier mentions, and a prose-only
// findings file must fall back to the newest open diary thread.
const obj = `
import importlib.util, json, pathlib, tempfile
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    (job / 'FINDINGS.md').write_text(
        '| id | tier | claim | rung | artifact | status |\\n'
        '|---|---|---|---|---|---|\\n'
        '| H1 | T0 | boot E2E | E2 | | open |\\n'
        '| H2 | T2 | parked-auth reuse expiry | E1 | | open |\\n'
        '| H3 | T1 | pipeline_depth | E0 | | closed: not unsafe |\\n'
        'prose mentions T4 in a paragraph\\n')
    ledger_pick = m.next_objective(job, False)
    (job / 'DIARY.md').write_text(
        'R2: framing suspect. Next: CRLF probe.\\n'
        'R3: fuzz clean. Next: instrument close() for double-close.\\n')
    (job / 'FINDINGS.md').write_text('prose only, no table, says T5\\n')
    diary_pick = m.next_objective(job, False)
print(json.dumps({'ledger': ledger_pick, 'diary': diary_pick}))
`;
const objOut = JSON.parse(execFileSync('python3', ['-c', obj], { cwd: REPO, encoding: 'utf8' }));
eq('ledger rows drive the objective, prose T4 does not',
   objOut.ledger.startsWith('Advance the open T2'), true);
eq('prose-only findings falls back to the newest diary thread',
   objOut.diary, 'Continue the last open thread: instrument close() for double-close.');

try {
  execFileSync('python3', ['rce_harness/gen_hunt_brief.py', '--check'], { cwd: REPO, stdio: 'pipe' });
  pass++; console.log('  ok   brief matches the canonical document');
} catch {
  fail++; console.log('  BAD  brief drifted from RCE_HUNT_FINDERS.md');
}

console.log(`\n${pass} passed, ${fail} failed\n`);
process.exit(fail ? 1 : 0);
