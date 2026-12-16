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
declaration sits inside an `ifdef region. verify() checks the result exactly:
undoing the substitution must give the original file back byte for byte, and
each name involved must be declared once.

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


def verify(orig, new, report):
    """Prove the rewrite is only a renaming: (1) the hoisted names are new to the file, (2) each table and index is
    declared exactly once in its module, so it means the same thing at the new wire as at every use, (3) deleting the
    inserted wires and putting each expression back gives the original file byte for byte. Returns a list of problems."""
    bad = []
    if '_pfhoist_' in orig:
        bad.append('original already contains _pfhoist_ names')
    back = [ln for ln in new.split('\n') if not ln.endswith('// hoist_index.py')]
    inserted = len(new.split('\n')) - len(back)
    back = '\n'.join(back)
    picks = [r for r in report if 'wire' in r]
    if inserted != len(picks):
        bad.append('%d inserted lines for %d hoisted reads' % (inserted, len(picks)))
    spans = {m.group(1): m.group(0) for m in re.finditer(r'^module\s+(\w+)\b.*?^endmodule\b', orig, re.S | re.M)}
    for r in sorted(picks, key=lambda r: -len(r['wire'])):          # _pfhoist_10 before _pfhoist_1
        vec, idx = re.fullmatch(r'(\w+)\[(\w+)\]', r['expr']).groups()
        for name in (vec, idx):
            n = len(re.findall(r'^\s*(?:input|output|inout|wire|reg|logic|integer|int|genvar|parameter|localparam|automatic)\b[^;=\n]*?'
                               r'(?<![\w$])%s\s*(?:[,;=]|//|$)' % re.escape(name), spans[r['module']], re.M))
            if n != 1:
                bad.append('%s is declared %d times in %s' % (name, n, r['module']))
        if not re.search(r'^  wire (\[%d:0\] )?%s = %s;' % (r['width'] - 1, r['wire'], re.escape(r['expr'])), new, re.M):
            bad.append('declaration of %s not found as expected' % r['wire'])
        back, n = re.subn(r'(?<![\w$])%s(?![\w$])' % r['wire'], r['expr'], back)
        if n != r['uses']:
            bad.append('%s: %d uses restored, %d counted' % (r['expr'], n, r['uses']))
    if back != orig:
        bad.append('undoing the rewrite does not give back the original text')
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('src')
    ap.add_argument('dst')
    ap.add_argument('--min-cost', type=int, default=50000)
    a = ap.parse_args()
    text, report = hoist(open(a.src).read(), a.min_cost)
    changed = any('wire' in r for r in report)
    if changed:
        bad = verify(open(a.src).read(), text, report)
        if bad:
            sys.exit('rewrite failed verification: ' + '; '.join(bad))
        open(a.dst, 'w').write(text)
    print(json.dumps({'src': a.src, 'dst': a.dst if changed else None, 'hoisted': report}))


if __name__ == '__main__':
    main()
