import json
import re
import sys
import urllib.request

sys.stdout.reconfigure(encoding='utf-8')
PORT = sys.argv[1] if len(sys.argv) > 1 else '8899'
d = json.loads(urllib.request.urlopen(f'http://127.0.0.1:{PORT}/api/changelog', timeout=180).read().decode('utf-8'))
lst = d.get('changelog', [])
SYN = ('详见提交记录', '详见commit', '未记录日期')
print('版本数:', len(lst))
empty = mp = ms = mv = nh = 0
syn_p = syn_s = 0
trace_versions = []
for e in lst:
    ch = e.get('changes') or []
    if not ch:
        empty += 1
        continue
    ver = e.get('version')
    for c in ch:
        pr = c.get('problem') or {}
        so = c.get('solution') or {}
        ve = c.get('verification') or []
        if not any(str(x).strip() for x in pr.values()):
            mp += 1
        if not any(str(x).strip() for x in so.values()):
            ms += 1
        if not [x for x in ve if str(x).strip()]:
            mv += 1
        hit = [str(v) for v in list(pr.values()) + list(so.values()) if any(s in str(v) for s in SYN)]
        if hit:
            trace_versions.append((ver, (e.get('meta') or {}).get('commit', ''), hit[0][:70]))
    if not re.findall(r'[0-9a-f]{7,10}', str((e.get('meta') or {}).get('commit', ''))):
        nh += 1
print(f'空changes={empty} 缺问题={mp} 缺方案={ms} 缺验证={mv} commit非哈希={nh}')
print(f'含兜底痕迹条目={len(trace_versions)}')
for v, cm, txt in trace_versions:
    print(f'  v{v} commit={cm} | {txt}')