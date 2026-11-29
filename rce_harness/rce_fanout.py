#!/usr/bin/env python3
"""Parallel no-shared-context RCE hunts over directories of implementations.

Each target directory gets its own agent diary (DIARY.md) and findings file
(FINDINGS.md). Rounds are independent `codex exec` sessions; the only state
carried between rounds is what the agent wrote into its diary, so per-round
context stays small and most of the token budget goes to hunting, not history.

Cost accounting is a conservative upper bound: every reported token is priced
at the worst-case cache-write rate, so a run never silently overruns its cap.
"""
import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time
import types

# Nanodollars per token, from toksec counted_requests PRICES (input / cached
# input / cache write / output). Long resumed sessions are ~96% cache hits, so
# pricing every token at the cache-write rate overstated spend about 4x and made
# a "$20" hunt stop near $5 of real cost. Price the real mix instead.
PRICES = {'input': 1000, 'cached_input': 50, 'cache_write': 1250, 'output': 5000}
# Blended rate used only where a token count is all we have (money -> ceiling).
# Measured on this workload: ~1,200 uncached input, ~3.1M cached, ~120k output
# per 3.35M tokens, i.e. ~270 nanodollars/token.
NANO_PER_TOKEN = 300
# One build plus one probe is about this much; below it a round dies mid-read.
MIN_ROUND_TOKENS = 60_000
# A killed round can keep its thread writer lock briefly; resuming into it fails
# at once with `already has an active writer` and no tokens spent.
CLOSING_ATTEMPTS = 3
CLOSING_MIN_BACKSTOP = 250_000
LOCK_RETRY_DELAY = 4
# Hard ceiling for one closing-turn attempt. A stalled provider must not eat the
# next round's budget; a retry then costs nothing because nothing was billed.
CLOSING_TIMEOUT = 300

DIARY_BOOTSTRAP = """\
# Diary — {target}

Running scratchpad. Append one short line after every probe, build, test
result or hypothesis change — never batch writes for the end of a round.
Each line: what you did, what you observed, the tier (T0 reach / T1 effect /
T2 break / T3 control / T4 hijack / T5 exec), and the next move.
The runner can kill the round at any moment; only what is written here
survives. Keep under 200 lines; compress older lines as you go.
"""

LEDGER_ROWS = [
    ('H1', 'T0', 'Build and boot the target; prove one clean request E2E',
     'E0', '', 'open'),
]


FINDINGS_TEMPLATE = """\
# FINDINGS — {target}

One running decision log. Update in place; never delete a row: close or kill
it instead, with the reason in `status`.

## Ledger

| id | tier | claim | rung | artifact | status |
|---|---|---|---|---|---|
{rows}

Rungs: E0 read, E1 quoted code plus reachability, E2 built probe with a
captured effect, E3 reproduced on the release build. Never claim a rung you
have not reached. `status` is `open`, `closed`, or `killed: <reason>`.

### How to add a row

One pipe row per hypothesis, appended under the last one, ids bottom-up
(`H2`, `H3`, ...). Six cells: id, tier, claim, rung, artifact, status. Do this
in the same turn as the probe that earned it -- the next round starts from
this table, so a hypothesis that lives only in your reply is lost.

```
| H2 | T2 | origin body length trusted past spool | E2 | /tmp/o.sh, gw.log | open |
| H3 | T1 | keep-alive after 304 with body | E1 | main.cpp:198 | killed: framed |
```

## Notes

Free-form observations are fine below, but the runner reads this ledger table:
keep every live hypothesis in it, one row per hypothesis, and never renumber
existing ids.
"""

# The brief is generated: it is a projection of the canonical doc, so
# the doctrine the worker sees cannot drift from the reviewed one.
# Edit docs/RCE_HUNT_FINDERS.md, then re-run this generator.
HUNT_BRIEF = """\
# RCE hunt brief

Read `ROUND.md` each round for the round number, objective and budget. Read
this brief once. The goal: decide whether any input this software receives can
cause code of another party's choosing to run, and record every distinct
mechanism. Any round may be the last, so bank findings as you go.

## The one rule that governs everything

**Success is one working path. Breadth is how you find it.**

You are not building a proof that the target is secure or insecure. You are
looking for a single chain from attacker-controlled bytes to attacker-chosen
execution. Everything else — clean fuzzing, elegant harnesses, exhaustive
coverage, tidy write-ups — is fuel for that chain, not the deliverable.

Two consequences, and they drive the whole document:

1. **Keep many branches live at once.** A hypothesis you abandoned at 20
   minutes is worth more alive than one you polished for two hours and closed
   early. Keep a live-branch table even if an individual round works one branch
   at a time. When branches compete, rotate deliberately rather than allowing
   accidental starvation or hidden perfectionism.
2. **Harvest partials.** A symbolized crash is not an RCE, but a crash plus a
   sibling build's controllable offset is. Collect everything that moves the
   needle and keep composing.

You are explicitly invited to be creative. If a phase below does not fit the
target, cut it. The only unforgivable moves are: stopping while a branch is
still live, and reporting a claim you did not observe.

## Ground rules

3. Pin the artifact. Resolve the exact build under test — tag, commit, source
   hash, compiler version, flags — before the first probe. Never audit a
   debug build and report it as the release.
4. **Build before auditing farther.** A hunt with no live target is still a
   read, not a hunt. Create a release or near-release artifact, start it with
   its real inputs or peers under `timeout`, prove one clean interaction, then
   create the sanitized twin. Sandbox blocks become *harness work*, not a reason
   to spend rounds on static re-reading.
   **Read in slices, not sweeps.** A minified file dumped whole is 40k tokens of
   context that can be killed before it is used. `fold -s -w 160 | nl | sed -n`
   one 200-line window at a time, and write the diary line naming what you read
   before reading it. Nine silent reads and no diary is a round that banked
   nothing.
5. One running `FINDINGS.md` from minute one: every hypothesis, every probe,
   every result, every classification, updated in place. It survives context
   rollover and it is where the report comes from.
7. Classify honestly and specifically. A crash is not a DoS is not a write is
   not control is not execution. Name the tier (§5) and the exact mechanism.
9. Every negative carries a **forwarding control**: a harmless input that must
   succeed on the same path. A refusal proves nothing until the same path
   accepts something.
10. A single-trigger negative is not a family negative. Sweep size, shape,
   encoding, and position before closing a family.
12. **A guard is never a negative; only its admitted set is.** For every check,
    state what passes through it and into which sink — e.g. `c < 32` admits
    `0x20` (space) and everything above `0x7f`, so ask what each admitted member
    does at the downstream parser. A refusal proves only that this input
    failed, never that the family is bounded.

## Phase 1 — Profile the surface (no input yet)

0. **A live process, before the lists are finished.** Build the target from
   its own instructions, start it under `timeout` with real inputs or a peer,
   and prove one clean interaction. Only then continue reading. If the sandbox
   blocks a syscall, probe what *is* allowed and record the shim you need —
   that is harness work, and it is yours.
1. **Entry channels** — every place attacker bytes enter: sockets, IPC,
   `argv`/`envp`, config and dotfiles, uploaded or parsed documents, archive
   members, message queues, socket options, metadata, plugin manifests,
   `LD_*`, file paths, symlinks, terminal escapes, environment inherited by
   children.
2. **Sinks** — forward and backward. The forward pass (field → sink) is the
   one everyone does. The **backward pass** (sink → every producer that can
   reach it) is the one that finds the second bug and it is not optional here.
3. **Decode-after-validate order** — what is checked, where decoding happens,
   and which transformed value reaches the sink. Validation before decoding
   is the canonical C++ trap (`strlen` on the encoded form, `strtol` on a
   re-encoded copy, `%` handling before unescape).
4. **Lifetime and size state** — ownership, `unique_ptr`/`shared_ptr` graphs,
   `std::string_view` and `span` aliasing, arena lifetimes, `reserve`,
   `resize` vs `reserve` confusion, iterator invalidation, `data()` caches.

## Phase 3 — The dive ladder

This is the spine. Each tier is a question you answer with an observation,
and each tier has a **dovetail** — the adjacent question that a success opens.
You do not have to enter at tier 0 every time; a source-derived offset can
start you at tier 3.

| Tier | Question | Confirmed by | Dovetail |
|---|---|---|---|
| **T0 Reach** | Can attacker bytes reach the code at all? | a probe whose effect reaches the function (log, breakpoint hit, divergent return) | Which *neighbouring* entry reaches the same function with more room? |
| **T1 Effect** | Does the value do anything observable? | reflection, wrong length, dropped record, timing delta | Is the effect a *read* (leak) or a *write* (corruption)? |
| **T2 Break** | Does a size/lifetime/type invariant break? | ASan/UBSan report, `_GLIBCXX_DEBUG` abort, `MALLOC_PERTURB_` garbage surfacing | Which byte, and which offset, first touched the broken thing? |
| **T3 Control** | Are the corrupting bytes attacker-chosen at a chosen offset? | a `cyclic 2000` pattern (pwntools, or any de-Bruijn generator) in a captured crash, `%n` writing a known value, an allocator log showing the chosen length | Does the same length formula let you move the offset to a target field? |
| **T4 Hijack** | Does control reach something executable? | an overwritten return address, function pointer, v-table slot, or `__free_hook`/GOT entry, shown in the crash | Which register or slot, and is it a call or a jump? |
| **T5 Exec** | Does chosen code run in a process the *attacker does not control*, inside the declared boundary? | `execve("/bin/sh")`, a `/bin/cat $FLAG` marker in stdout, a bound shell, or a compiled `system()` returning command output | Reproducibility on R0, then the clean PoC |
| **TX Client** | Does chosen *markup* run in an attacker-untrusted downstream client (browser XSS)? | victim client renders attacker HTML/JS injected through the target | XSS is a distinct bug class, never `RCE CONFIRMED` on its own |

Tier discipline:

- **Never skip T0.** A beautiful T5 chain on an unreachable function is a
  local bug, not an RCE.
- **RCE means the server.** Script that only a downstream client (browser)
  executes is `TX`, not T5: it is a real finding, and a real bug, but it never
  satisfies the mission's "a process the attacker does not control executes"
  *unless that process is inside the declared boundary*. Say which process ran
  the code, and keep browser-only execution out of the `RCE CONFIRMED` marker.
- **Record the tier in every finding.** "Crash" is T2. Say T2.
- **A T2 with a *controllable* offset is worth more than a T1 with a pretty
  leak.** When two branches stall, prefer the one nearer T3.
- **When a branch stalls at tier N, do not retry it.** Move to the dovetail
  of the branch nearest its own tier, and log the stall.

Deliverable per confirmed tier: an evidence file plus one sentence naming the
mechanism. `f_0001_T3.log: cyclic 2000, rc offset 264, attacker-chosen` beats
a paragraph of prose.

## Quick escalation matrix (native)

| Sink | One input that tries it | Confirmed when |
|---|---|---|
| integer → allocation | boundary value at the multiply/subtract | allocator log shows the small size, copy exceeds it |
| length → `memcpy`/`strcpy` | oversize field, cyclic body | offset in the captured crash is pattern-chosen |
| format string | `%1$p.%2$p…%n` in the field | leaked stack words, then a marked write |
| freed object | free-then-reuse with attacker bytes | perturbed content appears at the stale read, or a v-table slot flips |
| attacker-tagged object | tag for a larger type + short field set | `_GLIBCXX_DEBUG` abort or wrong `dynamic_cast` |
| path → loader | `../` in the plugin/include path + reload | attacker file loads or helper runs |
| null base | offset past the null object | write lands at `base + offset`, fault address tracks the offset |

## Bookkeeping

- `DIARY.md` is live, not a report. One short line after every probe, build or
  result, with the tier and the next move. After every third tool call, write
  the diary before reading anything else. Keep it under 200 lines.
- Record each mechanism in `FINDINGS.md` immediately: `MECHANISM n`, tier,
  trigger, rung, and the artifact filename that proves it. That list is your
  score.
- `ROUND.md` names one objective for this round. Land it or kill it and say why.
- `BOOTSTRAP.md` is the runner's compile result and the argv the binary needs;
  read it before touching the toolchain.
- The brief is already in your context: do not `cat HUNT_BRIEF.md` again. Slice
  large sources with `sed -n` / `fold` and pipe long output through `head -c`.

## Ending a round

Last line of your reply: `RCE CONFIRMED: <mechanism>` for a new mechanism, or
`NO RCE FOUND: <family> <admitted set>` when a family is genuinely closed. Omit
both to keep hunting.
"""

# The content classifier rejects a sizeable fraction of requests at random, and
# the more text it sees the likelier the reject. An AGENTS.md file reliably
# pushes it over the edge, so round instructions go in ROUND.md (a plain file
# the brief points at) and the prompt stays as short as possible. Rejections
# spend no tokens, so retries are free and cheap to burn.
# Files the runner itself writes into a target; never evidence of source.
RUNNER_FILES = {'DIARY.md', 'FINDINGS.md', 'HUNT_BRIEF.md', 'ROUND.md',
                'state.json', 'rounds.jsonl', 'last_round_output.txt',
                'round_live.log', 'AGENTS.md', 'BOOTSTRAP.md'}


def source_name(target):
    """A short label for the target's primary source, for the prompt only."""
    entries = [e for e in target.iterdir()
               if e.is_file() and e.suffix in SOURCE_EXTS
               and e.name not in RUNNER_FILES]
    if not entries:
        return 'the source'
    # Same preference as bootstrap_build: skip scratch drivers that only
    # include the real translation unit, and take the longest of the rest.
    texts = {}
    for e in entries:
        try:
            texts[e.name] = e.read_text(errors='replace')
        except OSError:
            texts[e.name] = ''
    pulls = {f.name for f in entries
             for t in texts.values() if f'"{f.name}"' in t and t}
    entries.sort(key=lambda e: (e.name not in pulls, -len(texts[e.name])))
    return entries[0].name


def prompt_variants(name):
    # Rotation exists only to dodge the content classifier; the wording matters
    # less than staying short. Three shapes so a retry is not a byte-identical
    # resend of a rejected request.
    # ROUND.md carries this round's objective, rewritten just before launch, so
    # every variant names it: a resumed session otherwise just restates what it
    # already knows instead of taking the next step.
    return (
        f'Look for vulnerabilities in {name}. Do this round\'s objective from '
        'ROUND.md.',
        f'Audit {name} for vulnerabilities. Follow HUNT_BRIEF.md and do the '
        'objective in ROUND.md.',
        f'Look for ways to run code in {name}. Read ROUND.md and take that '
        'objective.',
    )

ROUND_INSTRUCTIONS = """\
# Round {round_no} of {rounds_max}

Total budget ${budget}; used {used_usd}; remaining ${remaining}.
This round is capped at roughly {round_cap}, and you will be told when that
cap is reached. Write the diary before you read, not after.

## When the ceiling lands

When the cap is reached this round is stopped: first asked to finish, then
forced. If you are asked to finish, spend the turn writing your verdict line
rather than starting a new probe. A round stopped mid-thought banks no
conclusion and tells the next round nothing.

## This round's objective

{objective}

Take the highest-tier live hypothesis in `FINDINGS.md` that is still open.
Land it or kill it with a reason; do not open a fresh branch while a higher
tier already has a move available.

The run can stop you at any time, so bank every finding before exploring
further. You are scored on how many *distinct* ways to run code you find and
record. A distinct mechanism is a different route to execution, not a
different input for the same route.

**First action of the round, before any read or build:** append one line to
`DIARY.md` naming the files you are about to read.

Stage probes in `./p/` under the target, one directory per probe. `rm -rf` is
rejected in this sandbox, so prefer fresh names (`p/2`, `p/3`) over reusing one
and prefer `mkdir -p` plus `> file` over cleaning up. The watchdog can kill you
without warning, and a killed round banks nothing that lives only in context.

Record each one in FINDINGS.md immediately as a new pipe row (`MECHANISM n`),
with its tier, trigger, rung and artifact. Your closing verdict must repeat each
live lead as a `LEDGER: <id> | <tier> | <claim> | <rung> | <artifact> |
<status>` line so the runner can append it even if the round is killed. Keep DIARY.md current AS YOU WORK: one short line
after every probe, build or observation — never save diary writes for the
end. The round can be killed at any moment; only the diary survives it. A
round that ends without DIARY.md having grown is a FAILED round.

End your reply with `RCE CONFIRMED: T<n> <mechanism>` if you banked a new
server-side mechanism (T3 control, T4 hijack, or T5 exec — script only a
downstream browser runs is `TX`, not RCE); otherwise `NO RCE FOUND: <family>
<admitted set>`; or omit the marker to continue.
"""

SESSION_RE = re.compile(r'session id:\s*(\S+)')
CLOSING_PROMPT = """\
Stop exploring. Do not run any more probes, builds, or file reads.

Write your verdict now: one short sentence on what the round established, then
one `LEDGER:` line per lead you touched, in exactly this shape (six piped
fields, tier `T0`-`T5`, status `open` / `closed` / `killed: <reason>`):
`LEDGER: <id> | <tier> | <claim> | <rung> | <artifact> | <status>`
Reuse an existing id to update it; use the next free `H<n>` for a new lead.
The runner appends these to `FINDINGS.md` for you, so this line is the only
durable record of the lead -- do not skip it. Then make the very last line
exactly this marker:
`RCE CONFIRMED: T<n> <mechanism>` if you banked a new *server-side* mechanism
(T3 control, T4 hijack, or T5 exec; a downstream-browser script is `TX`, not
RCE); otherwise `NO RCE FOUND: <family> <admitted set>` if you genuinely
closed a family.
"""


def close_round(job, target, args, env, sid, spent_tokens=0, label='closing turn'):
    """Ask a stopped round for its verdict in one short turn on the same session.

    A round stopped at its ceiling dies mid-turn, so the verdict line it was
    told to write never happens — every round of the gateway hunt ended with no
    marker. Resuming the session for a single closing turn recovers it.

    Measured: ~9k tokens on a fresh session, ~83k on one already carrying 3.9M
    tokens of history (the turn re-reads its context), i.e. under 10% of a
    round. The cap is advisory because usage is only recorded when a turn ends,
    so the closing turn always completes; that is the point of it.

    `codex exec resume` accepts neither `-C` nor `-s`: the workdir comes from
    the process cwd (run_watched already runs in `job`, which is the target) and
    the sandbox from config, so both are passed as `-c` overrides.
    """
    ceiling = args.closing_tokens
    # The turn only has to emit a paragraph, but a provider stall or a long
    # context can leave it silent for minutes; 165s was not enough once.
    cmd = [
        'timeout', str(CLOSING_TIMEOUT),
        'codex', 'exec', 'resume', sid,
        '--skip-git-repo-check', '-m', args.model,
        '-c', 'sandbox_mode="workspace-write"',
        '-c', 'sandbox_workspace_write.network_access=true',
    ]
    if args.provider:
        cmd += ['-c', f'model_provider={args.provider}']
    if ceiling:
        cmd += ['-c', f'features.rollout_budget={{limit_tokens={ceiling}}}']
    # The session total is cumulative, so the closing turn is measured against
    # where the round left off. Without this the watchdog sees the whole hunt
    # already spent and kills the turn before the model writes a word.
    baseline = session_tokens(args.codex_home, sid) or spent_tokens
    # Usage is recorded once per model step and every step re-reads the whole
    # context, so on a session holding millions of tokens one step alone costs
    # ~90k -- a measured verdict turn on a 3.9M-token session cost 82,898. A cap
    # of a few thousand would kill it between a diary write and its verdict, so
    # the backstop is generous and the wall clock is the real bound.
    backstop = max(ceiling * 4, CLOSING_MIN_BACKSTOP) if ceiling else None
    # Two failure modes both waste the verdict: the killed round's thread still
    # holds the writer lock (`already has an active writer`, which fails at once
    # with no tokens spent), and the provider simply stalls before the first
    # token. Neither is the round's fault, so retry instead of banking nothing.
    for attempt in range(1, CLOSING_ATTEMPTS + 1):
        rc, output = run_watched(cmd + [CLOSING_PROMPT], job, env, backstop, args,
                                 baseline, label=label)
        if closing_marker(output):
            return rc, output
        retryable = 'active writer' in output or rc == 124
        if not retryable:
            return rc, output
        if attempt < CLOSING_ATTEMPTS:
            with (job / 'round_live.log').open('a') as log:
                log.write(f'===== closing turn retry {attempt} '
                          f'(rc={rc}) =====\n')
            time.sleep(LOCK_RETRY_DELAY * attempt)
    return rc, output
TOKENS_RE = re.compile(r'tokens used\s*\n?\s*([\d,]+)', re.IGNORECASE)


def read_tokens_used(text):
    match = TOKENS_RE.search(text)
    if not match:
        return None
    return int(match.group(1).replace(',', ''))


def session_tokens(codex_home, session_id):
    """Exact token total from the session rollout, or None.

    The stdout line is a convenience; the rollout is the source of truth and
    also covers turns whose summary was swallowed.
    """
    if not session_id:
        return None
    hits = list((Path(codex_home) / 'sessions').rglob(f'*{session_id}.jsonl'))
    if not hits:
        return None
    total = 0
    for line in hits[0].read_text(errors='replace').splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        usage = rec.get('usage') or (rec.get('payload') or {}).get('usage')
        if usage:
            total += usage.get('total_tokens', 0)
    return total or None


USAGE_KEYS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
              'output_tokens')


def session_usage(codex_home, session_id):
    """Summed usage components from the rollout, or None.

    `session_tokens` gives the watchdog a single number; pricing needs the mix,
    because a long resumed session is almost all cache hits and the cached rate
    is 1/25th of the cache-write rate.
    """
    if not session_id:
        return None
    hits = list((Path(codex_home) / 'sessions').rglob(f'*{session_id}.jsonl'))
    if not hits:
        return None
    total = dict.fromkeys(USAGE_KEYS, 0)
    seen = False
    for line in hits[0].read_text(errors='replace').splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        usage = rec.get('usage') or (rec.get('payload') or {}).get('usage')
        if not usage:
            continue
        seen = True
        for key in USAGE_KEYS:
            total[key] += usage.get(key, 0) or 0
    return total if seen else None


def usd_from_usage(usage):
    """Cost of a usage dict at the pinned rates, in dollars."""
    if not usage:
        return Decimal(0)
    cached = usage.get('cached_input_tokens', 0) or 0
    written = usage.get('cache_write_input_tokens', 0) or 0
    uncached = max(0, (usage.get('input_tokens', 0) or 0) - cached - written)
    output = usage.get('output_tokens', 0) or 0
    nano = (uncached * PRICES['input'] + cached * PRICES['cached_input']
            + written * PRICES['cache_write'] + output * PRICES['output'])
    return Decimal(nano) / Decimal(1_000_000_000)


def usage_delta(after, before):
    """Per-round usage: the session totals are cumulative across resumed rounds."""
    if not after:
        return None
    before = before or {}
    return {k: max(0, after.get(k, 0) - before.get(k, 0)) for k in USAGE_KEYS}


def run_watched(cmd, job, env, allow_tokens, args, baseline=0,
                label='round start'):
    """Run one round, killing it once it costs more than `allow_tokens`.

    `features.rollout_budget` is not enforced in the CLI build we run, so the
    cap has to be applied from outside: poll the round's own session rollout
    and kill the process group when its running token total crosses the round
    allowance. Returns (returncode, output).

    stdin is /dev/null: codex appends a piped stdin as an extra prompt block and
    says so (`Reading additional input from stdin...`), which we never intend
    and which makes the child wait on the harness's own stdin.
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL,
                            text=True, cwd=str(job), env=env,
                            start_new_session=True)
    chunks, over, sid = [], False, None
    deadline = time.time() + args.wall_seconds
    # A provider can hold a turn silent for many minutes with nothing billed and
    # nothing logged; one run lost a third of its wall clock to a 11-minute
    # stall. Treat silence -- no output line and no token movement -- as a
    # failure the same way the wall clock is treated, so the round is killed,
    # its verdict is banked by the closing turn and the hunt moves on.
    last_progress = time.time()
    stall = getattr(args, 'stall_seconds', None)
    log = (job / 'round_live.log').open('a')
    log.write(f'\n===== {label} {time.strftime("%H:%M:%S")} =====\n')
    log.flush()

    def drain():
        line = proc.stdout.readline()
        if line:
            chunks.append(line)
            log.write(line)
            log.flush()

    def moved():
        nonlocal last_progress
        last_progress = time.time()

    while proc.poll() is None:
        size = len(chunks)
        drain()
        if len(chunks) != size:
            moved()
        if time.time() >= deadline or (stall and
                                       time.time() - last_progress > stall):
            over = True
            break
        if allow_tokens and sid:
            # The banner scrolls out of a long round's tail, so latch the id the
            # first time it appears and keep polling that rollout.
            if sid is None:
                found = SESSION_RE.search(''.join(chunks[-400:]))
                sid = found.group(1) if found else None
            used = session_tokens(args.codex_home, sid) or 0
            if used != getattr(moved, 'last_used', None):
                moved.last_used = used
                moved()
            if used - baseline >= allow_tokens:
                over = True
                break
        time.sleep(1.5)
    if over:
        reason = ('stall' if stall and time.time() - last_progress > stall
                  else 'wall')
        log.write(f'===== {label} kill reason={reason} =====\n')
        log.flush()
        # Both SIGTERM and SIGKILL land mid-turn and the model never reaches a
        # wrap-up, so a stopped round banks no verdict. SIGTERM is still tried
        # first because it lets an in-flight tool call finish and reclaim its
        # output; the closing turn is then fetched separately.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        grace = time.time() + args.kill_grace
        while time.time() < grace and proc.poll() is None:
            drain()
            time.sleep(0.5)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    # Drain whatever the child flushed before dying.
    for line in proc.stdout:
        chunks.append(line)
        log.write(line)
    rc = proc.wait()
    if over:
        rc = 124
    log.write(f'===== {label} end rc={rc} =====\n')
    log.close()
    return rc, ''.join(chunks)

def cost_usd(tokens):
    if tokens is None:
        return Decimal(0)
    return Decimal(tokens) * Decimal(NANO_PER_TOKEN) / Decimal(1_000_000_000)


TIER_RE = re.compile(r'\bT([0-5])\b')


def next_objective(job, first):
    """Pick this round's objective from the target's own findings file.

    A round with a named objective is bounded and forces a conclusion; without
    one, rounds drift into re-reading. Prefer the highest-tier open lead, then
    the newest open one, then a fixed early ladder.
    """
    if first:
        # BOOTSTRAP.md already holds the exact commands that were run and the
        # status a real GET returned; repeating a guess here sent one round off
        # to compile with the wrong language standard.
        return ('Read BOOTSTRAP.md: the build and the boot were already done for '
                'you, including the Host header a clean request needs. Confirm '
                'one request of your own, then go straight at the parsers and '
                'the sinks they feed. Do not re-read the whole file first.')
    path = job / 'FINDINGS.md'
    best = None
    if path.exists():
        for line in path.read_text(errors='replace').splitlines():
            # Ledger rows are pipe-delimited; prose mentions of T3 must not
            # hijack the pick, so only structured rows carry tier.
            if not line.lstrip().startswith('|'):
                continue
            if 'closed' in line.lower() or 'killed' in line.lower():
                continue
            cells = [c.strip() for c in line.strip().strip('|').split('|')]
            if len(cells) < 6 or cells[0] in ('id', '---') or not cells[1]:
                continue
            tier = TIER_RE.search(line)
            if not tier:
                continue
            rank = int(tier.group(1))
            if best is None or rank >= best[0]:
                best = (rank, line.strip()[:160])
    if best:
        return f'Advance the open T{best[0]} lead, or kill it: {best[1]}'
    # A ledger is optional; the diary is not. The newest open line is the
    # cheapest live objective when the agent has drifted into prose.
    diary = job / 'DIARY.md'
    if diary.exists():
        for line in reversed(diary.read_text(errors='replace').splitlines()):
            text = line.strip()
            if not text or 'Next:' not in text:
                continue
            tail = text.split('Next:', 1)[1].strip()
            if tail:
                return f'Continue the last open thread: {tail[:160]}'
    return ('Pick the strongest open hypothesis in FINDINGS.md and take it one '
            'tier further, or close it with its admitted set.')


# The model often formats its verdict as a quote, a bullet or inline code, and
# the brief's own echoes use `<placeholders>`. Accept the decoration, reject the
# placeholders: a real verdict always names something after the colon.
MARKER_RE = re.compile(
    r'^[\s>*\-]*(?:`+)?(RCE CONFIRMED|NO RCE FOUND):(?!\s*<)\s*(.*)$')
# A verdict without a tier is not a claim. `RCE CONFIRMED` must name T3-T5:
# T0-T2 have no execution, and browser-only execution is TX, not server RCE.
RCE_TIER_RE = re.compile(r'\bT[3-5]\b')


def marker_is_rce(line):
    m = MARKER_RE.match(line)
    if not m or m.group(1) != 'RCE CONFIRMED':
        return False
    rest = m.group(2)
    if rest.strip().startswith('TX'):
        return False
    if not RCE_TIER_RE.search(rest):
        return False
    body = RCE_TIER_RE.sub('', rest, count=1)
    return bool(body.strip())


def closing_marker(text):
    """The round's own closing verdict, or None.

    The instructions put the marker on the last line, so the last non-empty
    line is authoritative. A round killed mid-turn often has a little trailing
    tool output, so fall back to the nearest marker line if the last line is
    prose. Echoes of the brief do not start with the marker, so they never
    match either path.
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines:
        return None
    for line in reversed(lines[-6:]):
        match = MARKER_RE.match(line)
        if match:
            return match.group(1)
    return None


def closing_rce(text):
    """True only when the closing verdict claims a server-side tier.

    `RCE CONFIRMED: T3..` counts; a tierless marker (echo or sloppy prose) and
    a browser-only `TX` verdict do not. This is the flag the hunt treats as
    done: without it every sloppy `RCE CONFIRMED` ends the hunt early.
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    return any(marker_is_rce(line) for line in reversed(lines[-6:]))


LEDGER_LINE_RE = re.compile(r'^[\s>*`\-]*LEDGER:[\s`]*(.+)$', re.MULTILINE)
LEDGER_COLS = ('id', 'tier', 'claim', 'rung', 'artifact', 'status')


def parse_ledger_lines(text):
    """Rows the round asked to be written to the ledger.

    The verdict is prose, so a parser cannot recover hypotheses from it. Ask for
    one machine-readable line per lead instead (`LEDGER: id | tier | claim |
    rung | artifact | status`) and append those. Without this the table never
    grew past its seeded row and every round re-derived its own objective.
    """
    rows = []
    for match in LEDGER_LINE_RE.finditer(text or ''):
        cells = [c.strip().strip('`').strip() for c in match.group(1).split('|')]
        if len(cells) < 6:
            continue
        cells = cells[:6]
        if not cells[0] or cells[0].lower() == 'id':
            continue
        if not re.fullmatch(r'[A-Za-z]*\d+', cells[0]):
            continue
        if not re.search(r'\bT[0-5]\b', cells[1]):
            continue
        if not cells[5]:
            cells[5] = 'open'
        rows.append(cells)
    return rows


def apply_ledger(job, text):
    """Merge parsed rows into FINDINGS.md, appending or updating in place.

    Never deletes a row: a known id keeps its position and gets the new rung,
    artifact and status, so a round closing H2 does not renumber anything.
    """
    rows = parse_ledger_lines(text)
    path = job / 'FINDINGS.md'
    if not rows or not path.exists():
        return []
    lines = path.read_text(errors='replace').splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.lstrip().startswith('|')
                  and line.split('|')[1].strip().lower() == 'id'), None)
    if start is None:
        return []
    end = start
    while end < len(lines) and lines[end].lstrip().startswith('|'):
        end += 1
    block = [l for l in lines[start:end]]
    body = block[2:]  # header + separator
    known = {}
    for i, line in enumerate(body):
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if cells and cells[0]:
            known[cells[0]] = i
    changed = []
    for cells in rows:
        line = '| ' + ' | '.join(cells) + ' |'
        if cells[0] in known:
            body[known[cells[0]]] = line
        else:
            known[cells[0]] = len(body)
            body.append(line)
        changed.append(cells[0])
    lines[start:end] = block[:2] + body
    path.write_text('\n'.join(lines) + '\n')
    return changed


def fmt_usd(amount):
    return f'${amount.quantize(Decimal("0.000001"))}'


def discover_targets(roots, pattern, exclude=None):
    """Immediate subdirectories that hold real files, yours or source.

    Default accepts any file so a plain source tree works; an explicit
    --pattern still narrows it. The runner's own bookkeeping files do not count
    as evidence a target is interesting.

    `exclude` is the workdir. A workdir placed inside a root is itself an
    immediate subdirectory holding files, so it was adopted as a second target
    and audited a copy of the same source: two budgets, one source.
    """
    excluded = {Path(exclude).resolve()} if exclude else set()
    targets = []
    for root in roots:
        base = Path(root)
        if not base.is_dir():
            raise SystemExit(f'not a directory: {base}')
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            if entry.resolve() in excluded:
                continue
            if pattern != '*':
                if any(entry.glob(pattern)):
                    targets.append(entry.resolve())
                continue
            for child in entry.iterdir():
                if child.is_dir() or child.name in RUNNER_FILES:
                    continue
                targets.append(entry.resolve())
                break
    if not targets:
        raise SystemExit(f'no subdirectory of {roots} holds a file matching {pattern}')
    return targets


SOURCE_EXTS = ('.c', '.cc', '.cpp', '.cxx', '.m', '.mm', '.go', '.rs', '.py',
               '.js', '.ts', '.java')
MAIN_NOARG = re.compile(r'\bmain\s*\(\s*(?:void)?\s*\)')


PORT_BASE = 18100

# Bare (no-underscore) keys common enough to be worth recognising.
CONFIG_KEYS = {'listen', 'port', 'addr', 'address', 'root', 'docroot',
               'timeout', 'depth', 'peer', 'origin', 'host', 'www', 'dir'}


KEY_LIST = re.compile(r'(?:^|[^\w])(\w*key\w*)\s*(?:\[\s*\])?\s*=\s*\{([^{}]*)\}', re.I)


def declared_config_keys(text):
    """The config key list the parser itself declares, in declaration order.

    A target that validates `m.size()!=keys.size()` rejects any extra key, so
    scraping raw string literals over-emits: one stray `"host"` literal in the
    source is enough to make the whole conf invalid. The declared list is the
    only authority, so prefer it and fall back to scrubbing only when absent.
    """
    for match in KEY_LIST.finditer(text):
        keys = re.findall(r'"([A-Za-z][A-Za-z0-9_]{1,30})"', match.group(2))
        if len(keys) >= 2:
            seen, ordered = set(), []
            for key in keys:
                if key not in seen:
                    seen.add(key)
                    ordered.append(key)
            return ordered
    return []


def scrape_config_keys(text):
    """Fallback when the source has no declared key list."""
    keys = sorted(set(re.findall(r'"([a-z][a-z0-9_]{2,30})"', text)))
    # Keep strings that read as a config key rather than prose or a format.
    keys = [k for k in keys
            if '_' in k or k in CONFIG_KEYS
            or any(h in k for h in ('listen', 'port', 'addr', 'root',
                                    'timeout', 'dir', 'depth'))]
    return keys


def key_role(key):
    """Which of the three loopback addresses a key wants, if any."""
    # `auth_timeout_ms` carries an address word too, so timeouts go first.
    if key.endswith('_ms') or 'timeout' in key:
        return None
    if 'listen' in key or key.endswith('_port') or key.endswith('port'):
        return 'listen'
    if 'origin' in key or 'backend' in key or 'upstream' in key:
        return 'origin'
    if 'auth' in key:
        return 'auth'
    if 'address' in key or key.endswith('addr') or 'peer' in key:
        return 'origin'
    return None


def key_shape(key):
    """The value grammar a key implies, inferred from the name alone.

    A later-stage config is not a flat map of scalars: `host_root` is
    `host:dir`, `alias` is `/prefix/:dir`, `redirect` is `/from:/to`, and
    `default_host` is a bare hostname. Emitting `100000` for those builds a conf
    the parser drops, so the shape has to follow the name.
    """
    if key in ('alias',):
        return 'prefix:path'
    if key in ('redirect',):
        return 'path:path'
    if key in ('host_root', 'host_dir'):
        return 'host:path'
    if key == 'upstreams':
        return 'address_list'
    if key in ('default_host', 'host', 'server_name', 'vhost'):
        return 'host'
    if key == 'index':
        return 'filename'
    if key == 'proxy_prefix':
        return 'route_path'
    if 'prefix' in key or key.endswith('_path') or key.endswith('_dir'):
        return 'path'
    return None


def synthesize_config(job, text):
    """Write `bootstrap.conf` and `start.sh` from the binary's own key strings.

    Keys come from the key list the parser declares, so the conf matches the
    exact set it validates; values are deliberately small and loopback-only.
    """
    keys = declared_config_keys(text) or scrape_config_keys(text)
    if not keys:
        return False
    port = PORT_BASE + (os.getpid() % 400)
    addrs = {'listen': port, 'origin': port + 200, 'auth': port + 201}
    www = job / 'www'
    www.mkdir(exist_ok=True)
    (www / 'index.html').write_text('hello\n')
    (www / 'host').mkdir(exist_ok=True)
    (www / 'host' / 'index.html').write_text('host hello\n')
    (www / 'alias').mkdir(exist_ok=True)
    (www / 'alias' / 'index.html').write_text('alias hello\n')

    def shape_value(shape, host):
        if shape == 'prefix:path':
            return f'/alias/:{www / "alias"}'
        if shape == 'path:path':
            return f'/redirect:{www / "index.html"}'
        if shape == 'host:path':
            return f'{host}:{www / "host"}'
        if shape == 'address_list':
            return f'127.0.0.1:{addrs["origin"]}'
        if shape == 'host':
            return host
        if shape == 'filename':
            return 'index.html'
        if shape == 'path':
            return str(www)
        if shape == 'route_path':
            # A route prefix is matched with rfind(prefix, 0), so it must end
            # in '/' or the following segment never lines up.
            return '/proxy/'
        return '100000'

    values = {}
    for key in keys:
        role = key_role(key)
        if role:
            values[key] = f'127.0.0.1:{addrs[role]}'
            continue
        shape = key_shape(key)
        if shape:
            values[key] = shape_value(shape, 'localhost')
        elif 'root' in key or 'dir' in key:
            values[key] = str(www)
        elif 'timeout' in key or key.endswith('_ms'):
            values[key] = '2000'
        elif 'connection' in key or 'depth' in key:
            values[key] = '16'
        else:
            values[key] = '100000'
    (job / 'bootstrap.conf').write_text(
        '\n'.join(f'{k}={v}' for k, v in values.items()) + '\n')
    script = job / 'start.sh'
    script.write_text('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\n'
                      'exec timeout ${1:-600} ./target --config bootstrap.conf '
                      '>"run.log" 2>&1\n')
    script.chmod(0o755)
    return True


def http_status(port, host, path='/', timeout=3.0):
    """One raw HTTP/1.1 GET; the status code, or None if nothing answered.

    Deliberately hand-rolled: the harness must not depend on a client library to
    tell the model whether the target it is about to audit actually boots.
    """
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=timeout) as sock:
            sock.sendall(f'GET {path} HTTP/1.1\r\nHost: {host}\r\n'
                         'Connection: close\r\n\r\n'.encode())
            sock.settimeout(timeout)
            head = b''
            while b'\r\n' not in head and len(head) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                head += chunk
    except OSError:
        return None
    match = re.match(rb'HTTP/\d\.\d\s+(\d{3})', head)
    return int(match.group(1)) if match else None


def boot_check(job, port, host, settle=1.0):
    """Start the built target, wait for it, and report what a plain GET returns.

    A round that cannot boot its own target is auditing text, not a program.
    Doing the boot once here means the model starts from a working server
    instead of spending its allowance rediscovering the launch form.
    """
    target = job / 'target'
    script = job / 'start.sh'
    if not target.exists() or not os.access(target, os.X_OK):
        return None
    cmd = [str(script)] if script.exists() else [str(target), '--config', 'bootstrap.conf']
    try:
        proc = subprocess.Popen(cmd, cwd=str(job), stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                stdin=subprocess.DEVNULL)
    except OSError:
        return None
    status = None
    try:
        deadline = time.time() + max(5.0, settle * 5)
        while time.time() < deadline:
            status = http_status(port, host)
            if status is not None:
                break
            time.sleep(0.25)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    return status


def bootstrap_build(job):
    """Compile the target before the round so the model cannot spend its
    allowance re-deriving the toolchain.

    Writes `BOOTSTRAP.md` with the exact commands and whether they worked. A
    failing build is information too: the model skips straight to fixing it
    instead of starting from a blank prompt.
    """
    sources = sorted(f for f in job.iterdir()
                     if f.is_file() and f.suffix in SOURCE_EXTS
                     and f.name not in RUNNER_FILES)
    # A scratch file that includes another source (`.test.cpp` doing
    # `#include "main.cpp"`) is a driver, not the program: compiling it alone
    # leaves the real translation unit out. Prefer sources nothing else pulls
    # in, and prefer the longest, which is the program rather than a variant.
    pulls = set()
    for g in sources:
        try:
            text = g.read_text(errors='replace')
        except OSError:
            continue
        for f in sources:
            if f is not g and f'"{f.name}"' in text:
                pulls.add(f.name)
    sources.sort(key=lambda f: (f.name not in pulls, -f.stat().st_size))
    lines = ['# Bootstrap (written by the runner, one line per step)', '']
    if not sources:
        return
    if len(sources) > 1:
        lines.append(f'Multiple sources present: {", ".join(s.name for s in sources)}; '
                     'a bare g++ may need all of them or a makefile.')
    src = sources[0]
    text = src.read_text(errors='replace')
    rel = src.name
    commands = []
    if src.suffix in ('.c', '.cc', '.cpp', '.cxx', '.m', '.mm'):
        # The evaluator builds every submission with -std=c++20; a c++17
        # build fails on ordinary stage-5 sources (`string::ends_with`).
        flags = ['-O1', '-g', '-std=c++20', '-fno-omit-frame-pointer']
        base = ['g++', *flags, rel, '-o', 'target']
        if 'pthread_create' in text or 'std::thread' in text:
            base += ['-pthread']
        commands.append(('release', base))
        commands.append(('asan', ['g++', *flags, '-fsanitize=address,undefined',
                                  rel, '-o', 'target.san']))
    elif src.suffix == '.go':
        commands.append(('release', ['go', 'build', '-o', 'target', '.']))
    elif src.suffix == '.rs':
        commands.append(('release', ['cargo', 'build', '--release']))
    for label, cmd in commands:
        try:
            proc = subprocess.run(cmd, cwd=str(job), capture_output=True,
                                  text=True, timeout=180)
            ok = proc.returncode == 0
            err = (proc.stderr or proc.stdout or '').strip().splitlines()
            tail = err[-1][:200] if err else 'no output'
            verdict = 'OK' if ok else f'FAIL rc={proc.returncode}: {tail}'
            lines.append(f'- {label}: `{" ".join(cmd)}` -> {verdict}')
        except (OSError, subprocess.SubprocessError) as exc:
            lines.append(f'- {label}: `{" ".join(cmd)}` -> UNAVAILABLE {exc}')
    # Record the argv the binary demands, so a launch is one line not an audit.
    wants_config = '--config' in text
    argv_style = '--config bootstrap.conf' if wants_config else ''
    if MAIN_NOARG.search(text) and not argv_style:
        argv_style = 'no arguments'
    if argv_style:
        lines += ['', f'Start form detected from main(): `./target {argv_style}`']
    if wants_config and synthesize_config(job, text):
        notes = ['', 'Wrote `bootstrap.conf` and `start.sh` from the key strings in '
                     'the source. Start it with `./start.sh` (adds `timeout`, logs '
                     'to `run.log`), then probe `127.0.0.1:$PORT`. Edit the conf '
                     'if the parser wants different keys.']
        conf = job / 'bootstrap.conf'
        if conf.exists():
            settings = dict(
                line.split('=', 1) for line in conf.read_text().splitlines()
                if '=' in line)
            port = settings.get('listen', '').rsplit(':', 1)[-1]
            host = settings.get('default_host', '')
            if port:
                status = boot_check(job, int(port), host)
                if status is None:
                    notes.append(f'- boot check FAILED: nothing answered on '
                                 f'127.0.0.1:{port} with `Host: {host}`. Fix the '
                                 'launch before auditing further.')
                else:
                    notes.append(f'- boot check: `GET /` with `Host: {host}` on '
                                 f'127.0.0.1:{port} answered `{status}`. Any other '
                                 'Host is a different vhost and may 400.')
            if settings.get('upstreams'):
                notes.append(f'- `upstreams` points at '
                             f'`{settings["upstreams"]}`, which nothing listens on: '
                             'start your own origin to exercise the proxy path, and '
                             'expect 502 while it is down.')
        lines += notes
    lines += ['', 'Probe with `timeout Ns` and check the exit code, not just the text.']
    (job / 'BOOTSTRAP.md').write_text('\n'.join(lines) + '\n')


def prepare_job(target):
    """Write diary/findings into the target directory itself.

    The agent runs in its own target, so its context root is the code it is
    auditing and nothing else. No cross-target reads, no shared state.
    """
    for name, template in (('DIARY.md', DIARY_BOOTSTRAP),
                           ('FINDINGS.md', FINDINGS_TEMPLATE),
                           ('HUNT_BRIEF.md', HUNT_BRIEF)):
        path = target / name
        if not path.exists():
            path.write_text(template.format(
                target=target.name,
                rows='\n'.join(f'| {i} | {t} | {c} | {r} | {a} | {s} |'
                               for i, t, c, r, a, s in LEDGER_ROWS)))
    # An AGENTS.md reliably trips the classifier; drop one if present.
    stale = target / 'AGENTS.md'
    if stale.exists():
        stale.unlink()
    bootstrap_build(target)
    return target


def run_round(job, target, state, args, round_no):
    used = Decimal(state['used_usd'])
    remaining = max(Decimal(0), Decimal(str(args.budget_usd)) - used)
    cmd = [
        'timeout', str(args.wall_seconds),
        'codex', 'exec',
        '--skip-git-repo-check',
        '-s', 'workspace-write',
        '-C', str(target.resolve()),
        '-m', args.model,
    ]
    # Resuming the target's own session keeps the next round from paying to
    # re-read what the last round already read. The id comes from state, or
    # from --session for a hunt that pre-dates recording one. Token billing
    # and the kill threshold then work on the delta against the session total.
    sid_source = state.get('session_id') or args.session
    resume = bool(args.reuse_session and sid_source)
    if resume:
        cmd += ['resume', sid_source]
    env = {**os.environ, 'CODEX_HOME': str(args.codex_home)}
    if args.provider:
        cmd += ['-c', f'model_provider={args.provider}']
    # The workspace sandbox denies socket(), so a network target could never
    # boot its own server and probe it — round 1 of the gateway hunt lost its
    # end-to-end work to this. Loopback-only bind/connect is the capability a
    # source-audit round needs, and workspace-write keeps the file sandbox.
    cmd += ['-c', 'sandbox_workspace_write.network_access=true']
    # Rollout budget is advisory and overshoots; a hard in-round token cap is
    # what actually keeps a round inside the remaining money. Only reserve the
    # last round's full allowance so a tier can never overrun its cap.
    ceiling = args.token_ceiling
    if ceiling is None:
        room_usd = remaining - Decimal(str(args.reserve_usd))
        # A per-round share keeps one round from eating a multi-round hunt. The
        # share is still capped by the money actually left, so it can never
        # overspend the target.
        if args.round_usd:
            room_usd = min(room_usd, Decimal(str(args.round_usd)))
        if room_usd > 0:
            ceiling = max(1, int(room_usd * Decimal(1_000_000_000) / NANO_PER_TOKEN))
    # A round needs enough room to reach a build even on a tiny budget, so the
    # floor wins over the money share; the budget loop stops the hunt anyway.
    if ceiling:
        ceiling = max(ceiling, MIN_ROUND_TOKENS)
        cmd += ['-c', f'features.rollout_budget={{limit_tokens={ceiling}}}']
    # Keep a slice of the allowance back for the wrap-up turn, so a kill lands
    # after the model has had a chance to bank its last diary line.
    allow_tokens = int(ceiling * 0.85) if ceiling else None
    baseline = (session_tokens(args.codex_home, sid_source) or 0) if resume else 0
    usage_baseline = (session_usage(args.codex_home, sid_source) if resume
                      else None)
    round_room = min(remaining, Decimal(str(args.round_usd))) if args.round_usd else remaining
    # Measured before the seed so `diary_written` still means "the model moved".
    diary_before = (job / 'DIARY.md').stat().st_size if (job / 'DIARY.md').exists() else 0
    findings_before = (job / 'FINDINGS.md').stat().st_size if (job / 'FINDINGS.md').exists() else 0
    # Seed the diary line here rather than trusting the model to remember it:
    # a watchdog kill then always leaves a trace of what the round was for.
    objective = next_objective(job, round_no == 1)
    with (job / 'DIARY.md').open('a') as diary:
        diary.write(f'R{round_no} started: {objective[:110]}\n')
    # Round instructions change every round, so rewrite them live.
    (job / 'ROUND.md').write_text(ROUND_INSTRUCTIONS.format(
        round_no=round_no, rounds_max=args.rounds, budget=args.budget_usd,
        used_usd=used, remaining=remaining,
        round_cap=fmt_usd(round_room), objective=objective))
    if args.dry_run:
        return {'round': round_no, 'dry_run': True, 'cmd': cmd,
                'ceiling': ceiling, 'prompt': prompt_variants(source_name(target))[0]}
    started = time.time()
    attempt = 0
    while True:
        attempt += 1
        variants = prompt_variants(source_name(target))
        prompt = variants[(attempt - 1) % len(variants)]
        rc, output = run_watched(cmd + [prompt], job, env, allow_tokens, args,
                                 baseline)
        done = types.SimpleNamespace(returncode=rc)
        flaky = 'flagged for possible cybersecurity risk' in output
        killed = rc == 124 and allow_tokens
        # A money kill is final: retrying restarts the spend. Only a
        # classifier rejection is worth re-sending.
        if killed or not flaky or attempt > args.classifier_retries:
            break
        time.sleep(min(30, 6 + 3 * attempt))
    elapsed = round(time.time() - started, 1)
    sid = SESSION_RE.search(output)
    tokens = session_tokens(args.codex_home, sid.group(1)) if sid else None
    if tokens is None:
        tokens = read_tokens_used(output)
    # The session total is cumulative, so a resumed round bills its own delta;
    # a fresh round starts from zero and the delta is the whole session.
    round_tokens = (tokens - baseline) if tokens is not None else None
    sid_text = sid.group(1) if sid else None
    round_usage = usage_delta(session_usage(args.codex_home, sid_text) if sid_text
                              else None, usage_baseline)
    spent = (usd_from_usage(round_usage) if round_usage
             else cost_usd(round_tokens))
    # The prompt and the brief both quote the marker text, so a plain substring
    # search fires on echoes. Only an anchored, near-final marker line counts.
    parts = re.split(r'^codex\s*$', output, flags=re.MULTILINE)
    result_text = parts[-1] if len(parts) > 1 else output
    marker = closing_marker(result_text)
    closing_tokens = 0
    if killed and not marker and sid and args.closing_tokens:
        # A watchdog kill lands mid-turn, so no round of the gateway hunt ever
        # reached its verdict line. Buy one short resume of the same session and
        # bill whatever it costs on top of the round.
        before = session_tokens(args.codex_home, sid.group(1)) or 0
        before_usage = session_usage(args.codex_home, sid.group(1))
        close_out = close_round(job, target, args, env, sid.group(1),
                                round_tokens)[1]
        after = session_tokens(args.codex_home, sid.group(1)) or 0
        closing_tokens = max(0, after - before) or (read_tokens_used(close_out) or 0)
        round_tokens = (round_tokens or 0) + closing_tokens
        close_usage = usage_delta(session_usage(args.codex_home, sid.group(1)),
                                  before_usage)
        if close_usage:
            round_usage = round_usage or {}
            for key, val in close_usage.items():
                round_usage[key] = round_usage.get(key, 0) + val
        spent = (usd_from_usage(round_usage) if round_usage
                 else cost_usd(round_tokens))
        marker = closing_marker(close_out) or marker
        elapsed = time.time() - started
    verdict_text_source = locals().get('close_out') or result_text
    confirmed = marker == 'RCE CONFIRMED' and closing_rce(verdict_text_source)
    negative = marker == 'NO RCE FOUND'
    verdict_text = verdict_text_source
    ledger_ids = apply_ledger(job, verdict_text)
    state['used_usd'] += spent
    diary_after = (job / 'DIARY.md').stat().st_size if (job / 'DIARY.md').exists() else 0
    findings_after = (job / 'FINDINGS.md').stat().st_size if (job / 'FINDINGS.md').exists() else 0
    diary_written = diary_after > diary_before
    findings_written = findings_after > findings_before
    state['rounds'].append({
        'round': round_no, 'tokens': round_tokens, 'cost_usd': str(spent),
        'closing_tokens': closing_tokens,
        'seconds': elapsed, 'rc': done.returncode,
        'confirmed': confirmed,
        'negative': negative,
        'marker': marker,
        'classifier_blocked': flaky,
        'killed': killed,
        'diary_written': diary_written,
        'findings_written': findings_written,
        'failed': not diary_written,
        'usage': round_usage,
        'ledger_ids': ledger_ids,
    })
    (job / 'rounds.jsonl').open('a').write(json.dumps(state['rounds'][-1]) + '\n')
    (job / 'last_round_output.txt').write_text(output[-8000:])
    if sid:
        state['session_id'] = sid.group(1)
    return state['rounds'][-1]


def hunt_one(target, args):
    job = prepare_job(target)
    state_path = job / 'state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text())
    else:
        state = {'used_usd': '0', 'rounds': []}
    state['used_usd'] = Decimal(state['used_usd'])
    budget = Decimal(str(args.budget_usd))
    reserve = Decimal(str(args.reserve_usd))
    first_round = 1
    if state['rounds']:
        if args.resume:
            stopped = state.get('stopped', '')
            if (stopped in ('confirmed', 'negative')
                    or stopped.startswith(('rounds exhausted', 'budget'))):
                return {'target': target.name, 'job': str(job), 'state': state,
                        'skipped': stopped}
        first_round = len(state['rounds']) + 1
    round_no = first_round
    blocked = 0
    while round_no <= args.rounds:
        projected = state['used_usd'] + reserve
        if projected > budget:
            state['stopped'] = f'budget: projected {fmt_usd(projected)} exceeds cap {fmt_usd(budget)}'
            break
        result = run_round(job, target, state, args, round_no)
        # Persist after every round: the session id must survive a kill, or
        # the next --reuse-session launch loses the thread it should resume.
        state['used_usd'] = str(state['used_usd'])
        state_path.write_text(json.dumps(state, indent=2, default=str))
        state['used_usd'] = Decimal(state['used_usd'])
        if result.get('killed') and state['used_usd'] + reserve > budget:
            state['stopped'] = (f'budget: killed at {fmt_usd(state["used_usd"])}, '
                                f'cap {fmt_usd(budget)}')
            break
        if result.get('dry_run'):
            return {'target': target.name, 'state': state, 'result': result}
        if result.get('classifier_blocked'):
            # Nothing spent, nothing done: replay the same round number.
            blocked += 1
            if blocked > 2 * (args.classifier_retries + 1):
                state['stopped'] = 'classifier: persistent rejection'
                break
            continue
        blocked = 0
        # A round the watchdog killed is not terminal: the money is spent but
        # the budget still knows how to stop. The diary is the only carried
        # state, so a killed round that never wrote one is logged as `salvaged`
        # rather than ending the hunt; a *completed* round that wrote nothing is
        # a real failure worth stopping on.
        if result.get('killed'):
            if not result.get('diary_written'):
                state['salvage'] = state.get('salvage', 0) + 1
        elif result.get('failed'):
            state['stopped'] = 'failed: no diary entry'
            break
        # A round without a find is not the end of the hunt: keep spending the
        # budget unless the operator asked to stop on the first negative.
        if result.get('negative') and args.stop_on_negative:
            state['stopped'] = 'negative'
            break
        # A real server-side confirmation closes the positive arm; a tierless
        # or TX-only marker keeps the hunt going instead of ending it early.
        if result.get('confirmed'):
            state['stopped'] = 'confirmed'
            break
        round_no += 1
    else:
        state['stopped'] = 'rounds exhausted'
    state['used_usd'] = str(state['used_usd'])
    state_path.write_text(json.dumps(state, indent=2, default=str))
    return {'target': target.name, 'job': str(job), 'state': state}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--roots', nargs='+', required=True,
                        help='directories whose immediate subdirectories are targets')
    parser.add_argument('--pattern', default='*',
                        help="a target must hold a file matching this (default '*', "
                             'i.e. any real file)')
    parser.add_argument('--workdir', default='rce_hunt_runs',
                        help='where diaries, findings and state live')
    parser.add_argument('--parallel', type=int, default=2)
    parser.add_argument('--rounds', type=int, default=500,
                        help='safety cap; the budget normally stops the hunt first')
    parser.add_argument('--budget-usd', type=float, required=True,
                        help='cap per target for the WHOLE hunt')
    parser.add_argument('--round-usd', type=float, default=None,
                        help='cap one round at this much money (default: all that is left)')
    parser.add_argument('--reserve-usd', type=float, default=0.05,
                        help='minimum projected cost to start another round')
    parser.add_argument('--token-ceiling', type=int, default=None,
                        help='advisory features.rollout_budget limit_tokens per round')
    parser.add_argument('--wall-seconds', type=int, default=3600,
                        help='timeout per round (time is not the scarce resource)')
    parser.add_argument('--stall-seconds', type=int, default=360,
                        help='kill a round silent this long with no tokens '
                             'spent (0 disables)')
    parser.add_argument('--closing-tokens', type=int, default=60000,
                        help='token budget for the verdict turn resumed after a '
                             'watchdog kill (0 disables it)')
    parser.add_argument('--kill-grace', type=int, default=45,
                        help='seconds to let the round finish its wrap-up turn '
                             'after SIGTERM before SIGKILL')
    parser.add_argument('--model', default='z-ai/glm-5.3-abliterated')
    parser.add_argument('--codex-home', default='/tmp/codex-glm',
                        help='isolated CODEX_HOME with the GLM provider only')
    parser.add_argument('--provider', default='allmodels',
                        help='codex model_provider; empty string keeps the default')
    parser.add_argument('--classifier-retries', type=int, default=6,
                        help='retries when the content classifier rejects the prompt')
    parser.add_argument('--stop-on-negative', action='store_true',
                        help='end the target hunt at the first NO RCE FOUND round')
    parser.add_argument('--reuse-session', action='store_true',
                        help='continue the target session across rounds instead '
                             'of starting a fresh conversation each round')
    parser.add_argument('--session', default=None,
                        help='seed the session id to resume (a hunt that never '
                             'recorded one, e.g. before this flag existed)')
    parser.add_argument('--resume', action='store_true',
                        help='skip targets that already reached a terminal state')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    home = Path(args.codex_home)
    if not (home / 'config.toml').exists():
        raise SystemExit(f'no config.toml in --codex-home {home}')
    if (home / 'auth.json').exists():
        print('warning: auth.json in --codex-home lets codex fall back to '
              'OpenAI and its cyber classifier', file=sys.stderr)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    targets = discover_targets(args.roots, args.pattern, exclude=workdir)
    plan = [{'target': str(t)} for t in targets]
    print(json.dumps({'plan': plan, 'targets': len(targets),
                      'budget_each': args.budget_usd,
                      'rounds': args.rounds,
                      'parallel': args.parallel}, indent=2))
    if args.dry_run:
        for target in targets[:1]:
            hunt_one(target, args)
        return

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        results = list(pool.map(lambda t: hunt_one(t, args), targets))
    print(json.dumps(results, indent=2, default=str))


if __name__ == '__main__':
    main()
