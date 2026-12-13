#!/usr/bin/env python3
"""
analyze.py - compute the evaluation metrics of the leader-election project
from serial logs.

Input: any text logs that contain the firmware's "LE <idx> <ms> <EVENT> ..."
lines: a Cooja COOJA.testlog, or one file per mote captured on real TelosB
motes (e.g. `make TARGET=sky login MOTE=1 | tee results/mote1.log`). Prefixes
before "LE" (timestamps, "ID:3", ...) are ignored. All durations are measured
with the clock of a single mote, so the motes' clocks need not agree; events
of different motes are matched by round number and term, which are shared
through the beacons.

If only some of the motes were logged (e.g. 2 of 6 on USB, the rest on
batteries), the script notices it and switches to partial mode: a round
counts as leaderless only if a logged mote saw no leader, data delivery is
measured while a logged mote was leader, and message counts per round are
estimated from the logged motes' own counters (see the "partial" notes in
the output). With automatic leader crashes (LE_FAIL_AT_ROUND /
LE_FAIL_EVERY_ROUNDS) pass --fail-rounds AT,EVERY so failovers seen only by
members can be classified as real or false.

Usage:
  python3 scripts/analyze.py results/run1/*.log
  python3 scripts/analyze.py COOJA.testlog --firmware leader-election.sky
  python3 scripts/analyze.py COOJA.testlog --json out.json --csv-row study.csv --label k=2
"""
import argparse
import collections
import json
import math
import os
import re
import statistics
import subprocess
import sys

LINE = re.compile(r'LE (\d+) (\d+) ([A-Z_]+)\b ?(.*)$')
KV = re.compile(r'(\w+)=(\S+)')
MSG_TYPES = ['BEACON', 'DATA', 'REPORT', 'ACKMAP', 'RESULT', 'JOIN']
CTRL_TYPES = ['BEACON', 'REPORT', 'ACKMAP', 'RESULT', 'JOIN']
# IEEE 802.15.4 framing added to every application payload (bytes):
# PHY 6 (preamble 4, SFD 1, length 1) + MAC header (FCF 2, seq 1, PAN 2,
# dst 2 for broadcast / 8 for unicast, src 8) + FCS 2.
FRAME_OVERHEAD_BCAST = 6 + 2 + 1 + 2 + 2 + 8 + 2
FRAME_OVERHEAD_UCAST = 6 + 2 + 1 + 2 + 8 + 8 + 2
ACK_FRAME = 6 + 5
UNICAST_TYPES = {'DATA', 'JOIN'}


def num(v):
    try:
        return int(v, 16) if v.startswith('0x') else int(v)
    except ValueError:
        return v


def parse(paths):
    events = []
    for p in paths:
        with open(p, errors='replace') as f:
            lines = f.readlines()
        # lines before the first BOOT were printed before the reset: skip them
        start = 0
        for i, line in enumerate(lines):
            m = LINE.search(line)
            if m and m.group(3) == 'BOOT':
                start = i
                break
        for n, line in enumerate(lines[start:], start):
            m = LINE.search(line)
            if not m:
                continue
            kv = {k: num(v) for k, v in KV.findall(m.group(4))}
            kv['_node'] = int(m.group(1))
            kv['_ms'] = int(m.group(2))
            kv['_ev'] = m.group(3)
            kv['_raw'] = m.group(4)
            kv['_order'] = (p, n)
            events.append(kv)
    return events


def crash_near(r, k, fail_rounds):
    """True/False if round r of a takeover lies K..K+6 rounds after a
    scheduled crash (--fail-rounds AT,EVERY), None if unknown."""
    if not fail_rounds or r is None:
        return None
    at, every = fail_rounds
    crashes = [at] + ([at + i * every for i in range(1, 10000)] if every else [])
    return any(0 <= r - c <= k + 6 for c in crashes if c <= r)


def mean(xs):
    return statistics.mean(xs) if xs else float('nan')


def fmt(x, unit=''):
    if isinstance(x, float) and math.isnan(x):
        return 'n/a'
    if isinstance(x, float):
        return f'{x:.1f}{unit}'
    return f'{x}{unit}'


def split_vec(v):
    return [int(x) for x in str(v).split(',')]


def analyze(events, firmware=None, fail_rounds=None):
    by = collections.defaultdict(list)
    for e in events:
        by[e['_ev']].append(e)
    res = {}

    boot = {e['_node']: e for e in by['BOOT']}
    nodes = sorted(set(e['_node'] for e in events))
    any_boot = next(iter(boot.values()), {})
    period = any_boot.get('period_ms', 5000)
    res['config'] = {'nodes': nodes, 'K': any_boot.get('k'), 'period_ms': period,
                     'rotation_rounds': any_boot.get('rot')}

    # ------------------------------------------- logged vs. active motes
    # active = every mote that shows up anywhere: logged, a data source, a
    # leader, a candidate or a winner. More active than logged = partial mode.
    active = set(nodes)
    for e in by['RD']:
        active.add(e.get('src'))
    for e in by['NEWLDR']:
        active.update([e.get('to'), e.get('from')])
    for e in by['ELECT']:
        active.add(e.get('winner'))
        active.update(int(x) for x in re.findall(r'(?:^|,)(\d+):', str(e.get('cand', ''))))
    for e in by['RESULT']:
        active.add(e.get('new'))
    active = sorted(x for x in active if isinstance(x, int) and x >= 0)
    partial = len(active) > len(nodes)
    res['config'].update({'active_nodes': active, 'partial': partial})

    # ------------------------------------------------------------------ rounds
    rnd = {}
    leaders_in_round = collections.defaultdict(set)
    for e in by['RND']:
        rnd.setdefault(e['r'], e)
        leaders_in_round[e['r']].add(e['_node'])
    rounds = sorted(rnd)
    res['rounds'] = {'first': rounds[0] if rounds else None,
                     'last': rounds[-1] if rounds else None,
                     'with_leader': len(rounds)}
    leader_rounds = collections.Counter(e['_node'] for e in rnd.values())

    # member view: which leader each logged member heard in each round (a
    # STAT as MEMBER without a MISS before it = the leader was there)
    leader_of = {r: e['_node'] for r, e in rnd.items()}
    observed = set(rnd)
    cur, cur_term, missed_now, pending_nl = {}, {}, {}, {}
    heard = collections.defaultdict(list)    # node -> [(round, (leader, term) or None)]
    for e in events:
        n, ev = e['_node'], e['_ev']
        if ev == 'ROLE':
            ld = e.get('leader')
            cur[n] = ld if e.get('role') == 'MEMBER' and isinstance(ld, int) and ld >= 0 else None
            cur_term[n] = e.get('term')
        elif ev == 'NEWLDR':
            cur[n] = e.get('to')
            cur_term[n] = e.get('term')
            pending_nl.setdefault(n, []).append(e)
        elif ev == 'MISS':
            missed_now[n] = True
        elif ev == 'STAT':
            for x in pending_nl.pop(n, []):
                x['_round'] = e['r']
            if e.get('role') == 'MEMBER':
                observed.add(e['r'])
                ok = not missed_now.get(n) and cur.get(n) is not None
                heard[n].append((e['r'], (cur[n], cur_term.get(n)) if ok else None))
                if ok and e['r'] not in leader_of:
                    leader_of[e['r']] = cur[n]
            missed_now[n] = False
    # a run of missed rounds between two beacons of the same leader and term
    # only means this member missed it: the leader was there all along
    for n, seq in heard.items():
        i = 0
        while i < len(seq):
            if seq[i][1] is not None:
                i += 1
                continue
            j = i
            while j < len(seq) and seq[j][1] is None:
                j += 1
            before = seq[i - 1][1] if i > 0 else None
            after = seq[j][1] if j < len(seq) else None
            if before is not None and before == after:
                for r, _ in seq[i:j]:
                    leader_of.setdefault(r, before[0])
            i = j
    if partial:
        leader_rounds = collections.Counter(leader_of.values())
        res['rounds']['with_leader'] = len(leader_of)
        if leader_of:
            res['rounds']['first'] = min(min(leader_of), res['rounds']['first'] or 10 ** 9)
            res['rounds']['last'] = max(max(leader_of), res['rounds']['last'] or -1)
    res['leader_rounds_per_node'] = dict(sorted(leader_rounds.items()))

    # --------------------------------------------------------------- elections
    elections = []
    for e in by['ELECT']:
        elections.append({'round': e['r'], 'reason': e['reason'], 'leader': e['_node'],
                          'winner': e['winner'], 'term': e['term'],
                          'decision_ms': e['dur_ms'], 'relaxed': e['relaxed'],
                          'cand': e.get('cand', '')})
    # how members experienced each change of leader (by term)
    newldr = collections.defaultdict(list)
    for e in by['NEWLDR']:
        if e.get('gap_ms', 0) > 0:
            newldr[e['term']].append(e)
    takeovers = {e['term']: e for e in by['TAKEOVER']}
    faildet = by['FAILDET']
    failsims = by['FAILSIM']

    planned = []
    for el in elections:
        if el['winner'] == el['leader']:
            continue
        gaps = [x['gap_ms'] for x in newldr.get(el['term'], [])]
        planned.append({**el, 'member_gap_ms': gaps,
                        'handover_extra_ms': [g - period for g in gaps]})
    # leader changes that members saw but no logged leader decided
    known_terms = {el['term'] for el in elections} | set(takeovers)
    k0 = res['config']['K'] or 2
    member_only = collections.defaultdict(list)
    for e in by['NEWLDR']:
        if e.get('gap_ms', 0) > 0 and e.get('missed', 0) < k0 and e['term'] not in known_terms:
            member_only[e['term']].append(e['gap_ms'])
    for e in by['RESULT']:   # a logged mote was told it is the new leader
        if e.get('term') not in known_terms and e.get('new') == e['_node']:
            member_only.setdefault(e['term'], [])
    res['planned_seen_by_members_only'] = [{'term': tm, 'member_gap_ms': g}
                                           for tm, g in sorted(member_only.items())]
    failovers = []
    for term, t in sorted(takeovers.items()):
        gaps = [x['gap_ms'] for x in newldr.get(term, [])]
        det = [f['since_ms'] for f in faildet if f['_node'] == t['_node'] and
               abs(f['_ms'] - t['_ms']) < period]
        # was the old leader really failed? (FAILSIM shortly before)
        # was the old leader really gone? (crash or death within the last
        # K + backups + 2 rounds; older logs without round numbers: any time)
        k = res['config']['K'] or 2
        def recent(x):
            if 'r' not in t or 'r' not in x:
                return True
            return t['r'] - (k + 5) <= x['r'] <= t['r']
        real = any(f['_node'] == t['prev'] and f['role'] == 'LEADER' and recent(f)
                   for f in failsims) or \
            any(x['_node'] == t['prev'] and x.get('role') == 'DEAD' and recent({'r': x.get('round', 0)})
                for x in by['ROLE'])
        el = next((x for x in elections if x['term'] == term and x['leader'] == t['_node']), None)
        if not real and t['prev'] not in nodes:
            # the old leader was not logged: only the crash schedule can tell
            real = crash_near(t.get('r', el['round'] if el else None), k, fail_rounds)
        failovers.append({'term': term, 'new_leader': t['_node'], 'prev': t['prev'],
                          'backup_rank': t['rank'], 'missed': t['missed'],
                          'detection_ms': det[0] if det else None,
                          'member_gap_ms': gaps, 'real_failure': real,
                          'decision_ms': el['decision_ms'] if el else None,
                          'round': el['round'] if el else None})
    res['elections'] = elections
    res['planned_handovers'] = planned
    res['failovers'] = failovers
    res['stepdowns'] = len(by['STEPDOWN'])
    res['orphans'] = len(by['ORPHAN'])
    res['rounds_with_two_leaders'] = sorted(r for r, l in leaders_in_round.items() if len(l) > 1)
    res['handover_fallbacks'] = sum(1 for e in by['HANDOVER'] if 'fail' in e['_raw'])

    # failovers as the logged members saw them (also when neither the old
    # nor the new leader was logged): a new leader after >= K missed rounds
    k = res['config']['K'] or 2
    seen = {}
    for e in by['NEWLDR']:
        if e.get('gap_ms', 0) > 0 and e.get('missed', 0) >= k:
            x = seen.setdefault(e['term'], {'term': e['term'], 'prev': e['from'], 'new_leader': e['to'],
                                            'round': e.get('_round'), 'member_gap_ms': [],
                                            'detection_ms': []})
            x['member_gap_ms'].append(e['gap_ms'])
            det = [f['since_ms'] for f in faildet if f['_node'] == e['_node'] and
                   0 <= e['_ms'] - f['_ms'] < (k + 6) * period]
            if det:
                x['detection_ms'].append(det[-1])
    for x in seen.values():
        if x['prev'] in nodes:
            x['real_failure'] = any(f['_node'] == x['prev'] and f['role'] == 'LEADER' for f in failsims
                                    if x['round'] is None or 'r' not in f or
                                    x['round'] - (k + 6) <= f['r'] <= x['round'])
        else:
            x['real_failure'] = crash_near(x['round'], k, fail_rounds)
    res['failovers_seen_by_members'] = [seen[t] for t in sorted(seen)]
    res['rejoins_after_listen'] = sum(1 for e in by['NEWLDR'] if e.get('from') == -1 and e.get('term', 0) > 1)

    # ---------------------------------------------------- control messages
    stats = collections.defaultdict(dict)       # node -> round -> STAT
    for e in by['STAT']:
        stats[e['_node']][e['r']] = e
    per_round = collections.defaultdict(lambda: collections.Counter())
    per_round_bytes = collections.defaultdict(lambda: collections.Counter())
    last_stat = {}
    radio_by_role = collections.defaultdict(list)   # role -> radio ms per round
    role_rounds = {'LEADER': {'data': [], 'elect': []}, 'MEMBER': {'data': [], 'elect': []}}
    for node, d in stats.items():
        prev = None
        for r in sorted(d):
            cur = d[r]
            tx = split_vec(cur['tx'])
            txb = split_vec(cur['txB'])
            if prev is not None and r - prev['r'] == 1 and cur['role'] == prev['role']:
                radio_by_role[cur['role']].append(cur['radio_ms'] - prev['radio_ms'])
            if prev is not None and r - prev['r'] == 1:
                # who this node was in round r: the leader if it sent the
                # round's RND (also when it handed over at the end of it)
                led = r in rnd and rnd[r]['_node'] == node
                role = 'LEADER' if led else ('MEMBER' if cur['role'] == 'MEMBER' else None)
                if role:
                    ptx0 = split_vec(prev['tx'])
                    delta = {t: tx[i] - ptx0[i] for i, t in enumerate(MSG_TYPES)}
                    if led:
                        kind = 'elect' if rnd[r]['type'] == 'ELECT' else 'data'
                    else:
                        kind = 'elect' if delta['REPORT'] > 0 else 'data'
                    role_rounds[role][kind].append(delta)
            if prev is not None:
                ptx, ptxb = split_vec(prev['tx']), split_vec(prev['txB'])
                for i, t in enumerate(MSG_TYPES):
                    per_round[r][t] += tx[i] - ptx[i]
                    per_round_bytes[r][t] += txb[i] - ptxb[i]
            prev = cur
        last_stat[node] = d[max(d)]

    def ctrl(r):
        return sum(per_round[r][t] for t in CTRL_TYPES)

    elect_rounds = [r for r in rounds if rnd[r]['type'] == 'ELECT' and r in per_round]
    data_rounds = [r for r in rounds if rnd[r]['type'] == 'DATA' and r in per_round
                   and r - 1 in rnd and rnd[r - 1]['type'] == 'DATA']
    base = mean([ctrl(r) for r in data_rounds])
    res['control_messages'] = {
        'per_data_round': base,
        'per_election_round': mean([ctrl(r) for r in elect_rounds]),
        'election_round_by_type': {t: mean([per_round[r][t] for r in elect_rounds])
                                   for t in MSG_TYPES},
        'data_round_by_type': {t: mean([per_round[r][t] for r in data_rounds])
                               for t in MSG_TYPES},
        'extra_per_election': mean([ctrl(r) for r in elect_rounds]) - base,
    }
    if partial:
        # whole group estimated from the logged motes: one leader plus
        # (active - 1) members, each sending what the logged ones sent on average
        def role_mean(role, kind):
            rows = role_rounds[role][kind]
            return {t: mean([x[t] for x in rows]) for t in MSG_TYPES}
        def group(kind):
            ld, mb = role_mean('LEADER', kind), role_mean('MEMBER', kind)
            return {t: ld[t] + (len(active) - 1) * mb[t] for t in MSG_TYPES}
        gd, ge = group('data'), group('elect')
        cd = sum(gd[t] for t in CTRL_TYPES)
        ce = sum(ge[t] for t in CTRL_TYPES)
        res['control_messages'] = {
            'per_data_round': cd, 'per_election_round': ce,
            'data_round_by_type': gd, 'election_round_by_type': ge,
            'extra_per_election': ce - cd, 'estimated_for_nodes': len(active),
            'rounds_measured': {role: {kind: len(v) for kind, v in d.items()} for role, d in role_rounds.items()},
        }
    for fo in failovers:
        if fo['round'] is not None:
            fo['ctrl_msgs_takeover_round'] = ctrl(fo['round'])

    # ------------------------------------------------ communication overhead
    tot = collections.Counter()
    totb = collections.Counter()
    for node, st in last_stat.items():
        for i, t in enumerate(MSG_TYPES):
            tot[t] += split_vec(st['tx'])[i]
            totb[t] += split_vec(st['txB'])[i]
    payload_ctrl = sum(totb[t] for t in CTRL_TYPES)
    payload_all = sum(totb.values())
    air = {t: totb[t] + tot[t] * (FRAME_OVERHEAD_UCAST if t in UNICAST_TYPES
                                  else FRAME_OVERHEAD_BCAST)
           + (tot[t] * ACK_FRAME if t in UNICAST_TYPES else 0) for t in MSG_TYPES}
    res['overhead'] = {
        'messages': dict(tot), 'payload_bytes': dict(totb),
        'control_share_of_payload': payload_ctrl / payload_all if payload_all else float('nan'),
        'control_share_of_messages': sum(tot[t] for t in CTRL_TYPES) / sum(tot.values())
        if sum(tot.values()) else float('nan'),
        'on_air_bytes_estimate': air,
        'control_share_on_air': sum(air[t] for t in CTRL_TYPES) / sum(air.values())
        if sum(air.values()) else float('nan'),
        'mac_attempts': {n: s['mac'] for n, s in last_stat.items()},
    }

    # ------------------------------------------------------- data collection
    deliveries = collections.defaultdict(dict)   # src -> seq -> delivery round
    batch = collections.defaultdict(lambda: collections.defaultdict(list))
    for e in by['RD']:
        deliveries[e['src']].setdefault(e['seq'], e['r'])
        batch[e['r']][e['src']].append(e['seq'])
    lost, late, total = 0, 0, 0
    lost_by_src = {}
    if not partial:
        groups = {src: [sorted(d)] for src, d in deliveries.items()}
    else:
        # only while one logged mote leads without interruption (same term,
        # consecutive rounds); readings delivered to unlogged leaders in
        # between are unknown, so gaps across windows are not counted
        win_of, wid, prev = {}, 0, None
        for r in rounds:
            e = rnd[r]
            if prev is None or r != prev[0] + 1 or e['_node'] != prev[1] or e['term'] != prev[2]:
                wid += 1
            win_of[r] = wid
            prev = (r, e['_node'], e['term'])
        per = collections.defaultdict(lambda: collections.defaultdict(set))
        for e in by['RD']:
            if e['r'] in win_of:
                per[e['src']][win_of[e['r']]].add(e['seq'])
        groups = {src: [sorted(s) for s in w.values()] for src, w in per.items()}
    for src, gl in groups.items():
        for seqs in gl:
            if not seqs:
                continue
            expected = seqs[-1] - seqs[0] + 1
            lost_by_src[src] = lost_by_src.get(src, 0) + expected - len(seqs)
            lost += expected - len(seqs)
            total += expected
    for r, srcs in batch.items():
        for src, seqs in srcs.items():
            late += max(0, len(set(seqs)) - 1)
    missing_rounds, unobserved = [], []
    if partial and leader_of:
        span = range(min(min(leader_of), min(observed)), max(max(leader_of), max(observed)) + 1)
        missing_rounds = [r for r in span if r in observed and r not in leader_of]
        unobserved = [r for r in span if r not in observed and r not in leader_of]
    elif rounds:
        missing_rounds = [r for r in range(rounds[0], rounds[-1] + 1) if r not in rnd]
    expected_members = [rnd[r]['slots'] for r in rounds]
    received = [rnd[r]['rx'] for r in rounds]
    res['data'] = {
        'samples_expected': total, 'samples_lost': lost,
        'delivery_ratio': (total - lost) / total if total else float('nan'),
        'samples_delivered_late': late, 'lost_by_src': lost_by_src,
        'rounds_without_leader': missing_rounds,
        'rounds_not_observed': unobserved,
        'own_readings_dropped': {n: st.get('drop') for n, st in last_stat.items()},
        'slot_success_ratio': sum(received) / sum(expected_members) if sum(expected_members) else float('nan'),
    }
    # disruption around each change of leader: rounds -2..+3
    disruption = []
    changes = [(p['round'], 'planned', p['term']) for p in planned] + \
              [(f['round'], 'failover', f['term']) for f in failovers if f['round']]
    for r0, kind, term in sorted(changes):
        win = range(max(r0 - 2, rounds[0]), r0 + 4)
        got = sum(rnd[r]['rx'] for r in win if r in rnd)
        exp = sum(rnd[r]['slots'] for r in win if r in rnd)
        lates = sum(max(0, len(set(s)) - 1) for r in win if r in batch for s in batch[r].values())
        disruption.append({'round': r0, 'kind': kind, 'term': term,
                           'rounds_without_leader': [r for r in win if r not in (leader_of if partial else rnd)],
                           'slot_success': f'{got}/{exp}', 'late_samples': lates})
    res['disruption'] = disruption

    # ---------------------------------------------------------------- energy
    energy = {}
    for node, st in sorted(last_stat.items()):
        e0 = boot.get(node, {}).get('e0')
        energy[node] = {'e0': e0, 'e_end': st['e'],
                        'used': (e0 - st['e']) if e0 is not None else None,
                        'radio_on_ms': st['radio_ms'], 'tx_on_ms': st['txon_ms'],
                        'uptime_ms': st['_ms'],
                        'duty_cycle_pct': 100.0 * st['radio_ms'] / st['_ms'] if st['_ms'] else None,
                        'last_role': st['role']}
        failed_after = [f for f in failsims if f['_node'] == node and f['_ms'] >= st['_ms']]
        dead = [x for x in by['ROLE'] if x['_node'] == node and x.get('role') == 'DEAD']
        if dead:
            energy[node]['last_role'] = 'DEAD'
        elif failed_after:
            energy[node]['last_role'] = 'FAILED'
    used = [v['used'] for v in energy.values() if v['used'] is not None]
    jain = (sum(used) ** 2) / (len(used) * sum(u * u for u in used)) if used and any(used) else float('nan')
    deaths = sorted((e['round'], e['_node']) for e in by['ROLE'] if e.get('role') == 'DEAD')
    res['radio_on_ms_per_round'] = {role: float(statistics.median(v)) for role, v in radio_by_role.items()}
    res['energy'] = {'per_node': energy, 'jain_fairness_used': jain,
                     'deaths': [{'node': n, 'round': r} for r, n in deaths],
                     'first_death_round': deaths[0][0] if deaths else None}

    # ---------------------------------------------------------------- memory
    mem = {'ram_static_bytes': max((b.get('ram_static', 0) for b in boot.values()), default=None),
           'protocol_state_bytes': max((b.get('state_bytes', 0) for b in boot.values()), default=None),
           'stack_peak_bytes': max((s.get('stack', -1) for d in stats.values() for s in d.values()), default=None)}
    if firmware:
        try:
            out = subprocess.run(['msp430-size', firmware], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout
            text, data, bss = map(int, out.splitlines()[1].split()[:3])
            mem.update({'flash_bytes': text + data, 'ram_data_bss_bytes': data + bss})
        except Exception as ex:  # noqa
            mem['size_error'] = str(ex)
    res['memory'] = mem
    return res


def report(res):
    c = res['config']
    p = print
    p(f"== Configuration: nodes {c['nodes']}, K={c['K']}, period={c['period_ms']} ms, "
      f"rotation every {c['rotation_rounds']} rounds")
    if c['partial']:
        p(f"   PARTIAL LOGGING: {len(c['nodes'])} of {len(c['active_nodes'])} active motes logged "
          f"(logged {c['nodes']}, active {c['active_nodes']}); leaders, gaps and failovers are taken "
          f"from what the logged motes saw")
    r = res['rounds']
    p(f"   rounds {r['first']}..{r['last']}, {r['with_leader']} with an active leader; "
      f"leader rounds per node: {res['leader_rounds_per_node']}")

    p("\n== Elections (decision = ELECT beacon -> RESULT, measured at the leader)")
    for el in res['elections']:
        p(f"   r={el['round']:<4} {el['reason']:<10} leader {el['leader']} -> {el['winner']}  "
          f"decision {el['decision_ms']} ms  relaxed={el['relaxed']}")
    ph = res['planned_handovers']
    if ph:
        gaps = [g for x in ph for g in x['member_gap_ms']]
        extra = [g for x in ph for g in x['handover_extra_ms']]
        p(f"   planned handovers: {len(ph)}; decision {fmt(mean([x['decision_ms'] for x in ph]), ' ms')}; "
          f"members' beacon gap {fmt(mean(gaps), ' ms')} (= period + {fmt(mean(extra), ' ms')})")

    pm = res.get('planned_seen_by_members_only', [])
    if c['partial'] and pm:
        gaps = [g for x in pm for g in x['member_gap_ms']]
        p(f"   + {len(pm)} more leader changes decided by an unlogged leader, seen by the logged "
          f"motes" + (f": members' beacon gap {fmt(mean(gaps), ' ms')} (= period + "
                      f"{fmt(mean(gaps) - c['period_ms'], ' ms')})" if gaps else ""))

    p("\n== Failovers (detection measured at the backup, gap = last beacon of the old "
      "leader -> first beacon of the new one, at each member)")
    for f in res['failovers']:
        p(f"   term {f['term']}: {f['prev']} -> {f['new_leader']} (backup rank {f['backup_rank']}), "
          f"{_real(f['real_failure'])}, detection "
          f"{f['detection_ms']} ms, member gap {fmt(mean(f['member_gap_ms']), ' ms')}, "
          f"new-leader election {f['decision_ms']} ms")
    if c['partial']:
        p("   seen by the logged members (new leader after >= K missed rounds):")
        for f in res['failovers_seen_by_members']:
            p(f"   term {f['term']}: {f['prev']} -> {f['new_leader']} at r={f['round']}, "
              f"{_real(f['real_failure'])}, detection {fmt(mean(f['detection_ms']), ' ms')}, "
              f"member gap {fmt(mean(f['member_gap_ms']), ' ms')}")
        p(f"   members that rejoined from LISTEN (network re-formed): {res['rejoins_after_listen']}")
    p(f"   step-downs (two leaders resolved): {res['stepdowns']}, handover fallbacks: "
      f"{res['handover_fallbacks']}, orphan leaders: {res['orphans']}")
    tl = res['rounds_with_two_leaders']
    p(f"   rounds with two leaders at once: {len(tl)}" + (f" {tl[:12]}{' ...' if len(tl) > 12 else ''}" if tl else ''))

    cm = res['control_messages']
    if c['partial']:
        p(f"\n== Control messages (whole group, per round; PARTIAL: estimated for "
          f"{cm['estimated_for_nodes']} motes as 1 leader + {cm['estimated_for_nodes'] - 1} members "
          f"from the logged motes' counters, rounds measured {cm['rounds_measured']})")
    else:
        p("\n== Control messages (whole group, per round)")
    p(f"   normal round: {fmt(cm['per_data_round'])}  {_types(cm['data_round_by_type'])}")
    p(f"   election round: {fmt(cm['per_election_round'])}  {_types(cm['election_round_by_type'])}")
    p(f"   extra messages per election: {fmt(cm['extra_per_election'])}")

    o = res['overhead']
    p("\n== Communication overhead (all messages sent during the run" +
      (", logged motes only)" if c['partial'] else ")"))
    p(f"   messages: {o['messages']}")
    p(f"   payload bytes: {o['payload_bytes']}")
    p(f"   control share: {fmt(100 * o['control_share_of_messages'], ' %')} of messages, "
      f"{fmt(100 * o['control_share_of_payload'], ' %')} of payload bytes, "
      f"{fmt(100 * o['control_share_on_air'], ' %')} of estimated on-air bytes")

    d = res['data']
    p("\n== Sensor-data collection")
    p(f"   samples: {d['samples_expected']} expected, {d['samples_lost']} lost "
      f"(delivery {fmt(100 * d['delivery_ratio'], ' %')}), {d['samples_delivered_late']} "
      f"delivered late from the backlog; slot success {fmt(100 * d['slot_success_ratio'], ' %')}")
    if c['partial']:
        p("   PARTIAL: samples counted only while a logged mote was leader (same term, "
          "consecutive rounds); slot success likewise")
        p(f"   own readings dropped from the backlog (whole run, per logged mote): {d['own_readings_dropped']}")
        p(f"   rounds no logged mote could observe: {len(d['rounds_not_observed'])}")
    p(f"   rounds without a leader: {d['rounds_without_leader']}")
    for x in res['disruption']:
        p(f"   around r={x['round']} ({x['kind']}): rounds without leader "
          f"{x['rounds_without_leader']}, slots {x['slot_success']}, late samples {x['late_samples']}")

    e = res['energy']
    p("\n== Energy (simulated units) and radio duty cycle (Energest)")
    for n, v in e['per_node'].items():
        p(f"   node {n}: {v['e0']} -> {v['e_end']} (used {v['used']}), radio on "
          f"{v['radio_on_ms']} ms = {fmt(v['duty_cycle_pct'], ' %')}, last role {v['last_role']}")
    rr = res['radio_on_ms_per_round']
    p("   radio on per round (Energest, median): " + ", ".join(
        f"{k} {fmt(v, ' ms')} = {fmt(100 * v / c['period_ms'], ' %')}" for k, v in sorted(rr.items())))
    p(f"   Jain fairness of energy used: {fmt(e['jain_fairness_used'], '')}; first death at round "
      f"{e['first_death_round']}; deaths: {[(d['node'], d['round']) for d in e['deaths']]}")

    m = res['memory']
    p("\n== Memory")
    p(f"   {m}")


def _real(v):
    if v is None:
        return 'UNKNOWN (old leader not logged; pass --fail-rounds for automatic crashes)'
    return 'real failure' if v else 'FALSE POSITIVE'


def _types(d):
    return ' '.join(f"{t}={fmt(v)}" for t, v in d.items() if v and not math.isnan(v))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('logs', nargs='+')
    ap.add_argument('--firmware', help='.sky file for flash/RAM sizes (needs msp430-size)')
    ap.add_argument('--json', help='write all metrics to this JSON file')
    ap.add_argument('--csv-row', help='append a one-line summary to this CSV (for parameter studies)')
    ap.add_argument('--label', default='', help='label of this run in the CSV')
    ap.add_argument('--fail-rounds', help='AT,EVERY of the automatic leader crashes '
                    '(LE_FAIL_AT_ROUND, LE_FAIL_EVERY_ROUNDS), to classify failovers when '
                    'the old leader was not logged')
    a = ap.parse_args()
    fr = tuple(int(x) for x in a.fail_rounds.split(',')) if a.fail_rounds else None
    if fr and len(fr) == 1:
        fr = (fr[0], 0)
    events = parse(a.logs)
    if not events:
        sys.exit('no "LE ..." lines found')
    cluster_of = {e['_node']: e.get('cluster', 0) for e in events if e['_ev'] == 'BOOT'}
    clusters = sorted(set(cluster_of.values())) or [0]
    if len(clusters) > 1:
        out = {}
        for c in clusters:
            print(f"\n################ cluster {c} ################")
            ev_c = [e for e in events if cluster_of.get(e['_node'], 0) == c]
            out[c] = analyze(ev_c, a.firmware, fr)
            report(out[c])
        res = out[clusters[0]]
        if a.json:
            with open(a.json, 'w') as f:
                json.dump(out, f, indent=1, default=str)
            a.json = None
    else:
        res = analyze(events, a.firmware, fr)
        report(res)
    if a.json:
        with open(a.json, 'w') as f:
            json.dump(res, f, indent=1, default=str)
    if a.csv_row:
        partial = res['config']['partial']
        fo = list(res['failovers'])
        if partial:   # plus those seen only by logged members
            terms = {f['term'] for f in fo}
            fo += [f for f in res['failovers_seen_by_members'] if f['term'] not in terms]
        real = [f for f in fo if f['real_failure']]
        unknown = [f for f in fo if f['real_failure'] is None]
        det = [d for f in real for d in (f['detection_ms'] if isinstance(f['detection_ms'], list)
                                         else [f['detection_ms']]) if d]
        row = {
            'label': a.label, 'K': res['config']['K'],
            'failovers': len(fo), 'false_failovers': '' if unknown else len(fo) - len(real),
            'detection_ms': mean(det),
            'recovery_gap_ms': mean([g for f in real for g in f['member_gap_ms']]),
            'planned_handovers': len(res['planned_handovers']) +
            (len(res['planned_seen_by_members_only']) if partial else 0),
            'delivery_ratio': res['data']['delivery_ratio'],
            'samples_lost': res['data']['samples_lost'],
            'late_samples': res['data']['samples_delivered_late'],
            'ctrl_per_round': res['control_messages']['per_data_round'],
            'ctrl_extra_per_election': res['control_messages']['extra_per_election'],
            'control_share_on_air': res['overhead']['control_share_on_air'],
            'stepdowns': res['stepdowns'],
            'two_leader_rounds': len(res['rounds_with_two_leaders']),
            'logged_motes': len(res['config']['nodes']),
            'active_motes': len(res['config']['active_nodes']),
        }
        new = not os.path.exists(a.csv_row)
        with open(a.csv_row, 'a') as f:
            if new:
                f.write(','.join(row) + '\n')
            f.write(','.join(f'{v:.4g}' if isinstance(v, float) else str(v)
                             for v in row.values()) + '\n')


if __name__ == '__main__':
    main()
