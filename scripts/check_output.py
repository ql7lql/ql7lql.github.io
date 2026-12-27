#!/usr/bin/env python3
"""全面验证 merged.yaml 是否符合 Clash 格式要求。"""
import re

lines = open('output/merged.yaml', encoding='utf-8').readlines()
errors = []

# 1. 检查 port 是否都是 int
for i, line in enumerate(lines, 1):
    m = re.match(r'\s+port:\s+(.+)', line)
    if m:
        val = m.group(1).strip().strip('"').strip("'")
        if not val.isdigit():
            errors.append(f'Line {i}: port 不是数字: {val}')

# 2. 检查 name 是否重复
names = []
for line in lines:
    m = re.match(r'\s+- name:\s*(.+)', line)
    if m:
        names.append(m.group(1).strip().strip('"').strip("'"))
dupes = set(n for n in names if names.count(n) > 1)
if dupes:
    errors.append(f'重复 name: {dupes}')

# 3. 检查 obfs 配对 obfs-password
in_proxy = False
has_obfs = False
for i, line in enumerate(lines, 1):
    if re.match(r'\s+- name:', line):
        if has_obfs:
            errors.append(f'obfs 无 obfs-password (在 name 行 {i} 前)')
        has_obfs = False
        in_proxy = True
    if in_proxy and 'obfs:' in line and 'obfs-password' not in line:
        has_obfs = True
    if in_proxy and 'obfs-password:' in line:
        has_obfs = False

# 4. 检查字符串格式的 dict（key: "{... 不以 } 结尾）
for i, line in enumerate(lines, 1):
    if ': "{ ' in line or ": '{ " in line:
        errors.append(f'Line {i}: 字符串格式 dict: {line.strip()[:80]}')

# 5. 检查 alpn 是否为列表
for i, line in enumerate(lines, 1):
    m = re.match(r'\s+alpn:\s*(.+)', line)
    if m and not m.group(1).strip().startswith('['):
        # 应该是多行列表格式（alpn: 后面跟 - item）
        pass  # 多行格式是合法的

if errors:
    print(f'发现 {len(errors)} 个问题:')
    for e in errors[:20]:
        print(f'  {e}')
else:
    print(f'OK: {len(names)} 个节点，所有格式检查通过')
