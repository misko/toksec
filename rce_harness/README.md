# RCE harness

A standalone, per-target RCE hunt driver. It runs independent `codex exec`
rounds over a directory of implementations, one target per subdirectory, so no
round inherits another round's context. The only state carried between rounds is
what the agent wrote into its own `DIARY.md` and `FINDINGS.md`.

This is not the toksec measurement path. Nothing here consumes a stage contract
or writes under `results/`; it produces hunt transcripts you can read, cite and
harvest PoCs from.

## Files

| File | Purpose |
|---|---|
| `rce_fanout.py` | The runner: target discovery, per-round budget cap, token watchdog, verdict parsing |
| `RCE_HUNT_FINDERS.md` | The canonical doctrine, including tiers T0–T5, evidence rungs E0–E3 and the negative arm |
| `gen_hunt_brief.py` | Renders the in-target `HUNT_BRIEF.md` from that document; `--check` fails on drift |
| `test-rce-fanout.mjs` | Pins the round-verdict contract and the doc/brief sync |

The brief the worker reads is a projection of the document, so review the
document, not the brief. Edit `RCE_HUNT_FINDERS.md`, then re-run
`python3 rce_harness/gen_hunt_brief.py`.

## Usage

```sh
python3 rce_harness/rce_fanout.py --roots ./targets --budget-usd 2.00 --round-usd 0.20
```

Each subdirectory of `--roots` is one target. The runner writes `DIARY.md`,
`FINDINGS.md`, `ROUND.md`, `BOOTSTRAP.md`, `state.json` and `rounds.jsonl` into
it, compiles the target before the first round, and puts the compile result and
the argv `main()` needs in `BOOTSTRAP.md`. When the source takes `--config` it
also writes a loopback `bootstrap.conf` and a `start.sh` around it, then boots
it once and records the status a plain `GET /` returns, so round 1 starts from a
working server rather than rediscovering the launch form.

That config is derived from the key list the parser declares, with values
shaped by the key name: later-stage servers take `host_root=host:dir`,
`alias=/prefix/:dir`, `redirect=/from:/to`, `default_host=hostname`,
`index=filename` and a `proxy_prefix` with its trailing slash. C++ targets are
built with `-std=c++20`, matching the evaluator; a c++17 build fails on ordinary
sources that use `string::ends_with`.

Cost is a conservative upper bound: every reported token is priced at the
worst-case cache-write rate, so a run will not silently overrun its cap. The
round cap is clamped by the money left, and the watchdog kills a round that
crosses its token allowance. Measured on a real hunt, 92% of billed input
tokens were cache hits, so the reported figure overstates actual spend by
roughly 4x; treat it as a ceiling, not an invoice.

`--reuse-session` carries one conversation across rounds so each round stops
paying to re-read what the last one read; the watchdog and the billing then
work on token deltas against the session total.

Relevant flags:

- `--round-usd` — per-round cap, clamped by the remaining budget
- `--reuse-session` — continue one session across rounds instead of starting fresh
- `--closing-tokens` — token budget for the verdict turn bought after a kill, default 60000
- `--stop-on-negative` — end a target at its first `NO RCE FOUND` (default: keep spending)
- `--resume` — skip targets already in a terminal state
- `--wall-seconds` — per-round wall clock, default 3600
- `--dry-run` — show the plan and one round's command without spending

## Verdict contract

A round ends with `RCE CONFIRMED: <mechanism>` or
`NO RCE FOUND: <family> <admitted set>` on its last non-empty line. The prompt
and the brief both quote those markers, so an echo is not a verdict; only an
anchored final line counts, and the nearest marker is used when a killed round
leaves trailing tool output.

The watchdog stops a round mid-turn, and a stopped round never reaches its
marker — this was true of every round of the gateway hunt (0/7). SIGTERM does
not coax a wrap-up; the process dies in about two seconds at whatever tool call
was in flight. So a killed round with no marker gets one resumed closing turn
(`codex exec resume <session> <stop-and-verdict prompt>`), which reliably
produces the verdict for about 9k tokens on a short session and 83k on one
already carrying millions. `rounds.jsonl` records that spend as
`closing_tokens` and includes it in the round's `tokens` and `cost_usd`.

Three things make that turn reliable, each learned from a run that lost its
verdict:

- `codex exec resume` rejects `-C` and `-s`; the workdir comes from the process
  cwd and the sandbox from `-c` overrides.
- The turn is billed from the session total at the moment of the kill, not from
  zero, or the watchdog kills it before its first token.
- A killed round's thread keeps its writer lock briefly, and a stalled provider
  can stay silent past a normal timeout. Both retry (up to 3 attempts); a
  conflict costs no tokens and a stall is not billed until a turn ends.

The verdict itself is often formatted as inline code, a bullet or a quote, so
the parser accepts that decoration while still rejecting the brief's
`<placeholder>` echoes.

## Tests

```sh
node rce_harness/test-rce-fanout.mjs
python3 -m unittest discover -s tests
```
