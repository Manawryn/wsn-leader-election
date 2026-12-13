# Hardware tests with 6 TelosB motes

How we test the protocol on our 6 motes with only 2 USB ports, which data
each run gives, and how each run is documented. The experiments are the ones
in README §4; this file says in which order and with which motes we run them.

## Motes

| Index | ID (`LE_NODE_IDS`) | Label | Power in the runs |
|---|---|---|---|
| 0 | 45524 | | **USB 1, logged** (starts the network) |
| 1 | 57609 | | battery |
| 2 | 28227 | | battery |
| 3 | 41302 | | **USB 2, logged** |
| 4 | 39628 | 107 | battery |
| 5 | 10328 | 150 | battery |

Put a sticker with the index on every mote, so that an LED you see can be
matched to the logs. Indices 0 and 3 stay on USB in every run; with
`LE_TWO_CLUSTERS=1` they are in different clusters ({0,1,2} and {3,4,5}).

LEDs: **blue** = leader, **green** toggling every 5 s = member,
all off = listening, **red** = failed, dead, or ID not in the table.

## Flashing

All six motes must run the same build (same `LE_NODE_IDS`, same `DEFINES`),
or they will not understand each other. For every new build:

```bash
make TARGET=sky clean
make TARGET=sky leader-election.upload MOTES=/dev/ttyUSB0 DEFINES=<as in the runs table>
# plug in the next mote, same command, until all 6 are done
```

`make clean` deletes the compiled firmware (`build/` and
`leader-election.sky`). It is needed once whenever the `DEFINES` change:
`make` recompiles after edits to files such as `le-conf.h`, but it cannot see
a change of `DEFINES` and might reuse parts built with the old ones. It is not
needed between the motes of the same build. Without `DEFINES`, every setting
keeps its default from `le-conf.h`.

After each upload, check the mote: `make TARGET=sky MOTES=/dev/ttyUSB0 login`,
press reset, and read the line `LE <index> 85 BOOT id=<ID> ... n=6 e0=...`.
The index must match the sticker, `n=6` shows the 6-mote table, and `e0` is
the starting energy (about 1800–2000 with defaults, 18000–20000 with
`LE_E_INIT=20000`). Ctrl+C to leave.

A mote that is in the table but switched off simply never joins, so runs with
2 or 4 motes need no reflash: just power fewer motes.

## Build settings (`DEFINES`)

Each setting below is a compile-time option from `le-conf.h`; `DEFINES`
changes it for one build without editing files. Settings that are not given
keep their default.

| Setting | Default | Value in our runs | What it does |
|---|---|---|---|
| `LE_E_INIT` | 2000 | 20000 | Starting value of the **simulated** battery, in energy units. Every mote starts 0–10 % below it (`LE_E_INIT_SPREAD_PCT`), so the motes differ. A round as leader costs 10 units, as member 1, plus 2 per message sent and 1 per message received. |
| `LE_E_LOW` | 800 | 8000 | Low-battery threshold. A leader below it gives up its role (`ELECT reason=low_energy`) and is not elected again while others are above it. At 0 a mote dies for good (red LED). |
| `LE_FAIL_AT_ROUND` | 0 (off) | 20 | In this round the current leader simulates a crash: radio off, red LED. |
| `LE_FAIL_EVERY_ROUNDS` | 0 (once) | 30 | Repeats the crash of the current leader every 30 rounds after that: rounds 20, 50, 80, ... |
| `LE_FAIL_DURATION_S` | 60 | 40 | How long a crash lasts (also for the user button); then the mote rejoins as a member. |
| `LE_FAILURE_TIMEOUT_K` | 3 | 3, and 2 in run 4 | Rounds without anything from the leader before backup 0 takes over. |
| `LE_TWO_CLUSTERS` | 0 | 1 in run 6 | Two clusters {0,1,2} and {3,4,5}, each with its own leader. |
| `LE_ROTATION_ROUNDS` | 24 | 0 in run 5b | Rounds between planned elections (24 rounds = 2 min); 0 = the leader keeps the role. |

Why `LE_E_INIT=20000,LE_E_LOW=8000` in most runs: with the defaults and
6 motes, the energy model predicts that motes reach the low threshold after
roughly 10–12 minutes and die after roughly 20 minutes. In runs of
15–20 minutes those energy events would mix into the rotation, failover and
cluster results. Ten times the values keeps energy out of these runs. Runs 0
and 1 last 10 minutes and use the plain defaults; runs 5a and 5b use the
defaults on purpose, because they measure what happens when the energy runs
out.

The crash settings (`LE_FAIL_...`) are only for runs 3 and 4: in any other run
they would crash the leader every 2.5 minutes.

## Runs

Done in this order, the six motes need 6 builds. Every run starts with
freshly booted motes (see step 3 below).

| Run | Motes on | `DEFINES` | Time | What to do | Gives |
|---|---|---|---|---|---|
| 0 | 0, 3 | none (defaults) | 10 min | nothing | n = 2 with full logging (compare with `results/result-backlog`) |
| 1 | 0–3 | none (defaults) | 10 min | check that exactly one LED is blue | bring-up, n = 4 |
| 5a | 0–5 | none (defaults) | until a mote stays red, max 40 min | note the clock time of the first steady red LED | lifetime with rotation; relinquish on low energy (optional) |
| 2 | 0–5 | `LE_E_INIT=20000,LE_E_LOW=8000` | 15 min | at minute 12, when a USB mote is blue: `echo "drain 15000" > /dev/ttyUSB<n>` | n = 6, ≥ 5 motes, rotation, overhead, memory; low-energy relinquish (`ELECT reason=low_energy`) |
| 2b | 0–5 | same as run 2 | 5 min | press the **user button** (not reset) on the blue mote, watch another one turn blue within ~15 s | demo / video of a failover |
| 3 | 0–5 | `LE_E_INIT=20000,LE_E_LOW=8000,LE_FAIL_AT_ROUND=20,LE_FAIL_EVERY_ROUNDS=30,LE_FAIL_DURATION_S=40` | 20 min | nothing: the leader crashes in rounds 20, 50, 80, ... | failure detection and recovery, K = 3 |
| 4 | 0–5 | run 3 + `,LE_FAILURE_TIMEOUT_K=2` | 20 min | nothing | K = 2: impact of the failure-detection timeout |
| 6 | 0–5 | `LE_E_INIT=20000,LE_E_LOW=8000,LE_TWO_CLUSTERS=1` | 10 min | nothing; two blue LEDs are correct here (one in 0–2, one in 3–5) | multiple clusters |
| 5b | 0–5 | `LE_ROTATION_ROUNDS=0,LE_E_LOW=0` | until a mote stays red | note the clock time of the first steady red LED | lifetime with a fixed leader, compare with 5a (optional) |

Find the port of a blue USB mote for the `drain` command in run 2:
`grep -a STAT results/<run>/ttyUSB0.log | tail -1` (`role=LEADER` = this one).

## One run, step by step

1. Place the motes on the desk, all within about 1 m of each other (any mote
   can become leader, so all must hear each other). Take a photo.
2. Create the run folder and its notes, recording the exact `DEFINES` of the
   build on the motes (empty for runs 0, 1 and 5a):

```bash
RUN=run2-6motes; DEFS="LE_E_INIT=20000,LE_E_LOW=8000"
mkdir -p results/$RUN
printf "# %s\n\n- Start: %s\n- Firmware: %s\n- DEFINES: %s\n- Motes on: \n- USB (logged): 0 and 3\n- Layout:\n\n## Events (clock time, what, mote)\n\n## Observations\n" \
  "$RUN" "$(date '+%F %T')" "$(git log -1 --oneline)" "$DEFS" > results/$RUN/NOTES.md
```

3. Take the batteries out of all battery motes (every run starts from a fresh
   boot). Plug in motes 0 and 3 and start logging:
   `bash scripts/capture.sh results/$RUN`. It must print two `logging` lines.
   (`$RUN` exists only in the terminal where step 2 ran; in a second
   terminal set it again with `RUN=<name>`.)
4. Note the clock time, press reset on both USB motes, then insert fresh AA
   batteries into the other motes of this run. Fill in
   `results/$RUN/NOTES.md` while it runs (`nano`, template below).
5. Stop with Ctrl+C after the time in the table.
6. Analyse and save the result:

```bash
python3 scripts/analyze.py results/$RUN/*.log > results/$RUN/analysis.txt
python3 scripts/analyze.py results/$RUN/*.log --csv-row results/summary.csv --label $RUN
# runs 3 and 4 (automatic crashes): add  --fail-rounds 20,30  to both lines
```

7. Commit the run folder (logs, NOTES.md, analysis.txt) and `results/summary.csv`.

## What 2 logged motes can measure

With 2 of 6 motes logged, `analyze.py` switches to partial mode (it prints
`PARTIAL LOGGING`):

* Leaders, leader changes, election gaps and failovers come from what the two
  logged motes saw, so every leader change is counted, also between battery
  motes.
* Election decision time (`ELECT dur_ms`) and data delivery of all members
  are measured while a logged mote is leader (about a third of the time with
  6 motes); each logged mote also reports its own readings that were lost.
* Messages per round are estimated for the whole group from the logged motes'
  own counters (1 leader + n − 1 members).
* A failover can only be classified as real or false if the old leader was
  logged, or with `--fail-rounds` for the automatic crashes of runs 3 and 4.

We tested this mode on the 2-mote runs: analysing one log alone gives the
same leader changes, no false leaderless rounds, and the same outage as the
analysis of both logs.

## NOTES.md template

```markdown
# Run <name>

- Date, start time (clock):
- Firmware: `git log -1 --oneline` =
- DEFINES: (exactly as used for the upload; "none" = defaults)
- Motes powered (index): 
- On USB (logged): 0 -> ttyUSB0, 3 -> ttyUSB1
- Layout: (distances, photo file)
- Batteries: fresh / used

## Events (clock time, what, which mote)

- 18:02:10 reset USB motes, batteries in 1 2 4 5
- 18:02:20 mote 2 blue
- ...

## Observations

- LEDs: one blue at a time? any two blue / all dark for long?
- anything unexpected:
```
