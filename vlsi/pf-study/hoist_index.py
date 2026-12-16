#!/usr/bin/env python3
"""Share repeated dynamic-index reads in firtool-emitted SystemVerilog.

firtool inlines `VEC[idx]` at every use. Genus does not merge the copies at
elaboration, so a 1024-entry table read 4098 times with two distinct indices
(BOOM v5 LSU store-set table) becomes 4098 separate 1024:1 muxes: 37 GB and
hours in elaboration. This pass declares one wire per distinct (VEC, idx) pair
whose mux cost (uses x table entries) is at least --min-cost and replaces every
use with it:

    wire [6:0] _pfhoist_0 = _GEN_314[tr_si];

VEC must be a module-level wire/reg/port declared as [a:b] or [a:b][c:d] and
idx a declared vector signal, so the rewrite is a pure renaming of an
expression. A pair is skipped if it is ever assigned to or if either
declaration sits inside an `ifdef region.

The default --min-cost 50000 only touches pathological cases (in 3-level BLOOM:
LSU and TLToAXI4), so every other module, prefetchers included, keeps the RTL
firtool emitted.

usage: hoist_index.py IN.sv OUT.sv [--min-cost 50000]
"""
import argparse
import json
import re
import sys

DECL = re.compile(r'^\s*(?:input|output|inout)?\s*(?:wire|reg|logic)?\s*(\[\d+:\d+\])(\[\d+:\d+\])?\s+([A-Za-z_]\w*)\s*(?:[,;=]|$|//)')
KIND = re.compile(r'^\s*(input|output|inout|wire|reg|logic)\b')
USE = re.compile(r'(?<![\w$.`])([A-Za-z_]\w*)\[([A-Za-z_]\w*)\]')
PP_OPEN = re.compile(r'^\s*`(ifdef|ifndef)\b')
PP_CLOSE = re.compile(r'^\s*`endif\b')


def width(dim):
    a, b = map(int, dim[1:-1].split(':'))
    return abs(a - b) + 1


def code(line):
    i = line.find('//')
    return line if i < 0 else line[:i]


def hoist_module(lines, min_cost, counter):
    """lines: one module (module ... endmodule). Returns (new lines, report)."""
    decl, depth, in_header = {}, 0, True
    header_end = None
    for n, raw in enumerate(lines):
        if PP_OPEN.match(raw):
            depth += 1
            continue
        if PP_CLOSE.match(raw):
            depth -= 1
            continue
        line = code(raw)
        if in_header and re.match(r'^\s*\);', line):
            in_header, header_end = False, n
            continue
        if not KIND.match(line):
            continue
        m = DECL.match(line)
        if not m or m.group(3) in decl:
            continue
        if in_header:
            end = None                      # resolved to header_end below
        else:
            end = n
            while end < len(lines) and not code(lines[end]).rstrip().endswith(';'):
                end += 1
        decl[m.group(3)] = {'dims': (m.group(1), m.group(2)), 'end': end, 'pp': depth, 'line': n}
    if header_end is None:
        return lines, []
    for d in decl.values():
        if d['end'] is None:
            d['end'] = header_end

    counts, lhs = {}, set()
    for raw in lines:
        line = code(raw)
        for m in USE.finditer(line):
            key = (m.group(1), m.group(2))
            if key[0] in decl and key[1] in decl:
                counts[key] = counts.get(key, 0) + 1
                if re.match(r'\s*(<=|=(?!=))', line[m.end():]) and not re.search(r'[?:(&|^~!+\-*<>=]\s*$', line[:m.start()]):
                    lhs.add(key)
    picks, report = {}, []
    for key, c in sorted(counts.items(), key=lambda kv: -kv[1]):
        v, i = decl[key[0]], decl[key[1]]
        if c < 2 or c * width(v['dims'][0]) < min_cost:
            continue
        if key in lhs or v['pp'] or i['pp']:
            report.append({'expr': '%s[%s]' % key, 'uses': c, 'skipped': 'assigned or declared under `ifdef'})
            continue
        w = width(v['dims'][1]) if v['dims'][1] else 1
        name = '_pfhoist_%d' % counter[0]
        counter[0] += 1
        picks[key] = (name, w, max(v['end'], i['end']))
        report.append({'expr': '%s[%s]' % key, 'uses': c, 'wire': name, 'width': w, 'entries': width(v['dims'][0])})
    if not picks:
        return lines, report

    def sub(m):
        p = picks.get((m.group(1), m.group(2)))
        return p[0] if p else m.group(0)

    insert = {}
    for (v, i), (name, w, after) in picks.items():
        rng = '[%d:0] ' % (w - 1) if w > 1 else ''
        insert.setdefault(after, []).append('  wire %s%s = %s[%s];	// hoist_index.py' % (rng, name, v, i))
    out = []
    for n, raw in enumerate(lines):
        j = raw.find('//')
        out.append(USE.sub(sub, raw) if j < 0 else USE.sub(sub, raw[:j]) + raw[j:])
        out.extend(insert.get(n, ()))
    return out, report


def hoist(text, min_cost=50000):
    lines = text.split('\n')
    out, report, i, counter = [], [], 0, [0]
    while i < len(lines):
        m = re.match(r'^module\s+(\w+)', lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        j = i
        while j < len(lines) and not re.match(r'^endmodule\b', lines[j]):
            j += 1
        new, rep = hoist_module(lines[i:j + 1], min_cost, counter)
        out.extend(new)
        report.extend(dict(r, module=m.group(1)) for r in rep)
        i = j + 1
    return '\n'.join(out), report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('src')
    ap.add_argument('dst')
    ap.add_argument('--min-cost', type=int, default=50000)
    a = ap.parse_args()
    text, report = hoist(open(a.src).read(), a.min_cost)
    changed = any('wire' in r for r in report)
    if changed:
        open(a.dst, 'w').write(text)
    print(json.dumps({'src': a.src, 'dst': a.dst if changed else None, 'hoisted': report}))


if __name__ == '__main__':
    main()
