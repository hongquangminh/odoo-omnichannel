"""Temporary. Print per-test seconds and any failure from one Odoo log."""
import datetime as D
import re
import sys
LINE = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) \d+ (\w+) \S+ (\S+?): (.*)')
events = []
lines = open(sys.argv[1], errors='replace').read().splitlines()
for number, line in enumerate(lines):
    m = LINE.match(line)
    if m:
        t = D.datetime.strptime(m[1], '%Y-%m-%d %H:%M:%S,%f').timestamp()
        events.append((t, m[2], m[3], m[4], number))
i = sys.argv[2]
start, current, began, seconds = events[0][0], None, 0, {}
first = None
last_dep = first_omni = None
for t, level, logger, msg, number in events:
    if 'Loading module omni_' in msg and first_omni is None:
        first_omni = t
    m = re.match(r'Starting (\S+?)\.(\S+) \.\.\.', msg)
    if m or 'post-tests in' in msg:
        if current:
            seconds[current] = seconds.get(current, 0) + t - began
        current = f"{logger.replace('odoo.addons.', '')}:{m[1]}.{m[2]}" if m else None
        began = t
        first = first or t
    if re.search(r'tests\.(stats|result)', logger) or 'post-tests in' in msg:
        print(f'STAT {i} {msg}')
    if re.match(r'(FAIL|ERROR): ', msg) or level == 'CRITICAL':
        print(f'FAILED {i} {msg}')
        print('\n'.join('    ' + x[:400] for x in lines[number:number + 45]))
print(f'PHASE {i} before_omni={(first_omni or start) - start:.1f} first_test={(first or start) - start:.1f} total={events[-1][0] - start:.1f}')
files = {}
for name, value in seconds.items():
    files[name.split(':')[0]] = files.get(name.split(':')[0], 0) + value
for name, value in files.items():
    print(f'F {i} {value:.2f} {name}')
for name, value in sorted(seconds.items(), key=lambda x: -x[1])[:40]:
    print(f'T {i} {value:.2f} {name}')
