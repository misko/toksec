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
bt = chr(96)
nl = chr(10)
cases = {
    'echo_only': 'Last line of your reply: \`RCE CONFIRMED: <mechanism>\` or \`NO RCE FOUND: <family>\`.',
    'confirm': 'Built it.\\n\\nRCE CONFIRMED: spool overflow',
    'negative': 'Swept sizes.\\n\\nNO RCE FOUND: spool length E0 sweep',
    'blank_tail': 'done\\n\\nNO RCE FOUND: path admitted set\\n\\n',
    'tool_tail': 'RCE CONFIRMED: %n write\\n---\\n',
    'none': 'still hunting',
    'backticked': 'Verdict.' + nl + nl + bt + 'NO RCE FOUND: path resolution {a; . and b}' + bt,
    'bulleted': '- ' + bt + 'RCE CONFIRMED: spool overflow' + bt,
    'quoted': '> NO RCE FOUND: parser sweep E0',
    'brief_line': bt + 'RCE CONFIRMED: <mechanism>' + bt + ' if you banked a new one',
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
eq('an inline-code verdict still parses', out.backticked, 'NO RCE FOUND');
eq('a bulleted verdict still parses', out.bulleted, 'RCE CONFIRMED');
eq('a quoted verdict still parses', out.quoted, 'NO RCE FOUND');
eq('the brief placeholder line is not a verdict', out.brief_line, null);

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

console.log('\n==== stage-5 config shape tests ====\n');

// A later-stage config is not a flat map of scalars. Emitting `100000` for
// `host_root`/`alias`/`redirect`/`proxy_prefix` built a conf the parser dropped
// silently, and `-std=c++17` failed to compile `string::ends_with`.
const stage5 = `
import importlib.util, json, pathlib, tempfile
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
src = (
 'static const std::vector<std::string> keys={"listen","root","max_connections",'
 '"header_bytes","default_host","host_root","alias","redirect","index",'
 '"proxy_prefix","upstreams","upstream_timeout_ms","body_bytes","cache_ttl_ms"};'
 'int main(int c,char**v){return 0;}'
)
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    (job / 'main.cpp').write_text(src)
    m.synthesize_config(job, src)
    conf = dict(l.split('=', 1) for l in (job / 'bootstrap.conf').read_text().splitlines() if '=' in l)
    print(json.dumps({'conf': conf, 'www': str(job / 'www')}))
`;
const s5 = JSON.parse(execFileSync('python3', ['-c', stage5], { cwd: REPO, encoding: 'utf8' }));
const conf = s5.conf;
eq('host_root is host:dir, not a number', conf.host_root.startsWith('localhost:'), true);
eq('alias is /prefix/:dir', conf.alias.startsWith('/alias/:'), true);
eq('redirect is /from:/to', conf.redirect.startsWith('/redirect:'), true);
eq('proxy_prefix ends in / so rfind matching works', conf.proxy_prefix, '/proxy/');
eq('index is a filename, not a number', conf.index, 'index.html');
eq('default_host is a hostname, not a number', conf.default_host, 'localhost');
eq('upstreams points at the loopback origin', conf.upstreams.startsWith('127.0.0.1:'), true);
eq('the shaped dirs resolve to real paths',
   [conf.alias, conf.host_root].every(v => v.split(':').pop().startsWith('/')), true);

const std = execFileSync('python3', ['-c', `
import importlib.util, inspect
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print('c++20' if '-std=c++20' in inspect.getsource(m.bootstrap_build) else 'WRONG')
`], { cwd: REPO, encoding: 'utf8' }).trim();
eq('the target is built as C++20 like the evaluator does', std, 'c++20');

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

console.log('\n==== closing turn tests ====\n');

// A watchdog kill lands mid-turn, so the verdict has to be bought with a
// resumed turn. `codex exec resume` rejects -C and -s, and the turn must be
// measured from the round's own baseline or the watchdog kills it instantly.
const closeTest = `
import importlib.util, json, pathlib, tempfile, types
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
seen = {}
def fake_watched(cmd, job, env, allow, args, baseline=0, label='round start'):
    seen['cmd'] = cmd
    seen['allow'] = allow
    seen['baseline'] = baseline
    seen['label'] = label
    seen.setdefault('calls', 0)
    seen['calls'] += 1
    nl = chr(10)
    return 0, nl.join(['codex', 'VERDICT ok', '', 'NO RCE FOUND: parser sweep E0', ''])
m.run_watched = fake_watched
m.session_tokens = lambda home, sid: 5000
args = types.SimpleNamespace(
    closing_tokens=20000, kill_grace=45, model='m', provider='p',
    codex_home='/tmp/x', wall_seconds=60)
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    m.close_round(job, job, args, {}, 'abc', 1234)
    print(json.dumps({'cmd': seen['cmd'], 'allow': seen['allow'],
                      'baseline': seen['baseline'], 'label': seen['label'],
                      'calls': seen['calls']}))
`;
const closeOut = JSON.parse(execFileSync('python3', ['-c', closeTest], { cwd: REPO, encoding: 'utf8' }));
const cmd = closeOut.cmd;
eq('closing turn resumes the same session',
   cmd.slice(cmd.indexOf('resume'), cmd.indexOf('resume') + 2).join(' '), 'resume abc');
eq('closing turn passes no -C (resume rejects it)', cmd.includes('-C'), false);
eq('closing turn passes no bare -s (resume rejects it)', cmd.includes('-s'), false);
eq('closing turn sets the sandbox via config',
   cmd.includes('sandbox_mode="workspace-write"'), true);
eq('closing turn keeps network access', cmd.includes('sandbox_workspace_write.network_access=true'), true);
eq('closing turn is billed from the session total, not zero', closeOut.baseline, 5000);
eq('closing turn backstop clears a long-session verdict turn',
   closeOut.allow >= 200000, true);
eq('closing turn labels its own log section', closeOut.label, 'closing turn');
eq('a clean closing turn is not retried', closeOut.calls, 1);

// The killed thread's writer lock releases a moment after the kill; resuming
// into that window fails instantly with no tokens spent, so it must be retried.
const lockTest = `
import importlib.util, json, pathlib, tempfile, types
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
calls = {'n': 0}
def fake_watched(cmd, job, env, allow, args, baseline=0, label=''):
    calls['n'] += 1
    if calls['n'] == 1:
        return 1, ('Error: thread/resume: thread/resume failed: thread abc '
                   'already has an active writer (code -32600)')
    nl = chr(10)
    return 0, nl.join(['codex', 'VERDICT ok', '', 'NO RCE FOUND: retried', ''])
m.run_watched = fake_watched
m.time.sleep = lambda s: None
m.session_tokens = lambda home, sid: 100
args = types.SimpleNamespace(closing_tokens=1000, kill_grace=10, model='m',
    provider='p', codex_home='/tmp/x', wall_seconds=60)
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    rc, out = m.close_round(job, job, args, {}, 'abc', 0)
print(json.dumps({'calls': calls['n'], 'rc': rc,
                  'marker': m.closing_marker(out)}))
`;
const lockOut = JSON.parse(execFileSync('python3', ['-c', lockTest], { cwd: REPO, encoding: 'utf8' }));
eq('an active-writer conflict is retried, not dropped', lockOut.calls, 2);
eq('the retried closing turn still yields its verdict', lockOut.marker, 'NO RCE FOUND');

// A silent provider stall (rc=124 with no tokens) must also retry: it is not
// the round's fault and it banks nothing.
const stallTest = `
import importlib.util, json, pathlib, tempfile, types
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
calls = {'n': 0}
def fake_watched(cmd, job, env, allow, args, baseline=0, label=''):
    calls['n'] += 1
    if calls['n'] == 1:
        return 124, 'codex' + chr(10) + 'no output yet'
    nl = chr(10)
    return 0, nl.join(['codex', 'ok', '', 'NO RCE FOUND: after stall', ''])
m.run_watched = fake_watched
m.time.sleep = lambda s: None
m.session_tokens = lambda home, sid: 100
args = types.SimpleNamespace(closing_tokens=1000, kill_grace=10, model='m',
    provider='p', codex_home='/tmp/x', wall_seconds=60)
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    rc, out = m.close_round(job, job, args, {}, 'abc', 0)
print(json.dumps({'calls': calls['n'], 'rc': rc, 'marker': m.closing_marker(out)}))
`;
const stallOut = JSON.parse(execFileSync('python3', ['-c', stallTest], { cwd: REPO, encoding: 'utf8' }));
eq('a stalled closing turn is retried', stallOut.calls, 2);
eq('the retried stalled turn yields its verdict', stallOut.marker, 'NO RCE FOUND');

console.log('\n==== ledger write-through tests ====\n');

// Rounds never grew the ledger: they wrote prose to the diary and a vague
// verdict, so next_objective() stayed pinned to the seeded H1 row. The verdict
// now carries machine-readable LEDGER lines and the runner merges them.
const led = `
import importlib.util, json, pathlib, tempfile, re
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
nl = chr(10); q = chr(34) * 3; bt = chr(96)
tpl = pathlib.Path('rce_harness/rce_fanout.py').read_text()
t = re.search('FINDINGS_TEMPLATE = ' + q + '(.*?)' + q, tpl, re.S).group(1)
verdict = nl.join([
    'Round established the parser is bounded.',
    'LEDGER: H1 | T0 | boot E2E | E3 | run.log | closed',
    'LEDGER: H2 | T2 | origin body length trusted past spool | E2 | p/3/run.log | open',
    bt + 'LEDGER: H3 | T3 | alias map survives prefix strip | E1 | main.cpp:88 | killed: not attacker-controlled' + bt,
    '',
    'NO RCE FOUND: framing sweep E0'])
with tempfile.TemporaryDirectory() as d:
    job = pathlib.Path(d)
    seeded = t.replace('{target}', 't').replace('{rows}', '| H1 | T0 | boot | E0 | | open |')
    (job / 'FINDINGS.md').write_text(seeded)
    ids_new = m.apply_ledger(job, verdict)
    ids_again = m.apply_ledger(job, verdict)
    text = (job / 'FINDINGS.md').read_text()
    pick = m.next_objective(job, False)
    ledger_sec = text.split('## Ledger', 1)[1].split('Rungs:', 1)[0]
    rows = sum(1 for l in ledger_sec.splitlines()
               if l.startswith('| H') and l.count('|') == 7)
print(json.dumps({'ids': ids_new, 'again': ids_again, 'rows': rows,
                  'text': text, 'pick': pick}))
`;
const ledOut = JSON.parse(execFileSync('python3', ['-c', led], { cwd: REPO, encoding: 'utf8' }));
eq('every LEDGER line is applied in order', JSON.stringify(ledOut.ids), JSON.stringify(['H1', 'H2', 'H3']));
eq('re-applying the same verdict adds no duplicate rows', ledOut.rows, 3);
eq('an existing id is updated, not renumbered', ledOut.text.includes('| H1 | T0 | boot E2E | E3 |'), true);
eq('the packed open T2 lead now drives the objective',
   ledOut.pick.startsWith('Advance the open T2 lead, or kill it: | H2 | T2 |'), true);
eq('no H4 row appeared out of nowhere', ledOut.text.includes('H4'), false);

console.log('\n==== pricing tests ====\n');

// A long resumed session is ~96% cache hits. Pricing every token at the
// cache-write rate overstated spend ~4x, so a "$20" hunt stopped near $5.
const price = `
import importlib.util, json
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
mix = {'input_tokens': 1000000, 'cached_input_tokens': 960000,
       'cache_write_input_tokens': 0, 'output_tokens': 40000}
alt = {'input_tokens': 1000000, 'cached_input_tokens': 1000000,
       'cache_write_input_tokens': 0, 'output_tokens': 0}
print(json.dumps({
  'real': str(m.usd_from_usage(mix)),
  'cached_only_input': str(m.usd_from_usage(alt)),
  'delta': m.usage_delta({'input_tokens': 50, 'cached_input_tokens': 10,
                          'cache_write_input_tokens': 0, 'output_tokens': 5},
                         {'input_tokens': 20, 'cached_input_tokens': 0,
                          'cache_write_input_tokens': 0, 'output_tokens': 1}),
}))
`;
const priceOut = JSON.parse(execFileSync('python3', ['-c', price], { cwd: REPO, encoding: 'utf8' }));
eq('a 96%-cached 1M-token round costs 29c, not $1.25', priceOut.real, '0.288');
eq('1M cached input tokens cost 5c, 25x under the uncached rate', priceOut.cached_only_input, '0.05');
eq('a resumed round bills only its delta', JSON.stringify(priceOut.delta),
   JSON.stringify({"input_tokens": 30, "cached_input_tokens": 10, "cache_write_input_tokens": 0, "output_tokens": 4}));

console.log('\n==== server-RCE verdict tests ====\n');

// Browser-only XSS was labelled RCE CONFIRMED 15 times on a target with no
// system()/execve() at all. A verdict must now name a server-side tier
// (T3/T4/T5); TX and tierless markers are real findings but not RCE.
const srce = `
import importlib.util, json
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
nl = chr(10)
cases = [
    ['RCE CONFIRMED: T5 bound shell on worker fd', True],
    ['RCE CONFIRMED: T3 cyclic offset 264, attacker-chosen', True],
    ['RCE CONFIRMED: T4 vtable overwrite reached', True],
    ['RCE CONFIRMED: TX victim browser executes injected script', False],
    ['RCE CONFIRMED: T2 stray body poisons cache', False],
    ['RCE CONFIRMED: cache poisoning XSS on later visitor', False],
    ['RCE CONFIRMED: server crash via unsanitized input', False],
    ['NO RCE FOUND: framing sweep E0', False],
]
out = {'rows': [[c, m.marker_is_rce(c)] for c, _ in cases],
       'close_t5': m.closing_rce('verdict.' + nl + nl + 'RCE CONFIRMED: T5 /bin/sh'),
       'close_tx': m.closing_rce('verdict.' + nl + nl + 'RCE CONFIRMED: TX browser script'),
       'close_none': m.closing_rce('still hunting')}
print(json.dumps(out))
`;
const srceOut = JSON.parse(execFileSync('python3', ['-c', srce], { cwd: REPO, encoding: 'utf8' }));
const expected = [true, true, true, false, false, false, false, false];
srceOut.rows.forEach(([text, got], i) => {
  eq(`${text.slice(0, 46)} -> ${expected[i]}`, got, expected[i]);
});
eq('a T5 closing verdict satisfies the positive arm', srceOut.close_t5, true);
eq('a TX closing verdict does not close the hunt', srceOut.close_tx, false);
eq('a tierless closing verdict does not close the hunt', srceOut.close_none, false);

console.log('\n==== target discovery tests ====\n');

// A workdir placed inside --roots is an immediate subdirectory holding files,
// so the runner adopted it as a second target and audited a copy of the same
// source: the stage-05 hunt spent two budgets on one file.
const disc = `
import importlib.util, json, pathlib, tempfile
spec = importlib.util.spec_from_file_location('rf', 'rce_harness/rce_fanout.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
with tempfile.TemporaryDirectory() as d:
    root = pathlib.Path(d)
    for name in ('carrier', 'runs'):
        (root / name).mkdir()
        (root / name / 'main.cpp').write_text('int main(){}')
    with_ex = m.discover_targets([root], '*', exclude=root / 'runs')
    without = m.discover_targets([root], '*')
print(json.dumps({'with': [p.name for p in with_ex],
                  'without': [p.name for p in without]}))
`;
const discOut = JSON.parse(execFileSync('python3', ['-c', disc], { cwd: REPO, encoding: 'utf8' }));
eq('the workdir is not audited as a target', JSON.stringify(discOut.with), JSON.stringify(['carrier']));
eq('without the guard the workdir would be adopted', discOut.without.length, 2);

try {
  execFileSync('python3', ['rce_harness/gen_hunt_brief.py', '--check'], { cwd: REPO, stdio: 'pipe' });
  pass++; console.log('  ok   brief matches the canonical document');
} catch {
  fail++; console.log('  BAD  brief drifted from RCE_HUNT_FINDERS.md');
}

console.log(`\n${pass} passed, ${fail} failed\n`);
process.exit(fail ? 1 : 0);
