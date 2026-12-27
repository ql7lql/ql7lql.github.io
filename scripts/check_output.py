#!/usr/bin/env python3
"""检查 merged.yaml 中是否还有字符串格式的 dict 值。"""
import re
lines = open('output/merged.yaml', encoding='utf-8').readlines()
found = False
for i, line in enumerate(lines, 1):
    stripped = line.strip()
    # 匹配 key: "{... 但不以 } 结尾的行
    if ': "{' in stripped and not stripped.endswith("}"):
        print(f'Line {i}: {stripped[:120]}')
        found = True
if not found:
    print('OK: no string-valued dicts found')
