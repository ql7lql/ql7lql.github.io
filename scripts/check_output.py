#!/usr/bin/env python3
"""检查 merged.yaml 中是否有重复的 proxy name。"""
import re
lines = open('output/merged.yaml', encoding='utf-8').readlines()
names = []
for line in lines:
    m = re.match(r'\s+- name:\s*(.+)', line)
    if m:
        names.append(m.group(1).strip().strip('"').strip("'"))
dupes = [n for n in names if names.count(n) > 1]
if dupes:
    print(f"DUPLICATE NAMES ({len(dupes)}):")
    for d in set(dupes):
        print(f"  {d} (x{names.count(d)})")
else:
    print(f"OK: {len(names)} names, no duplicates")
