#!/usr/bin/env python3
"""
合并 subs/ 目录下所有订阅文件（yaml/yml/txt）为一份标准 Clash YAML。
- yaml/yml 文件：提取 proxies: 节点
- txt 文件：解析 ss:// vmess:// trojan:// hysteria2:// 等 URI 并转换为 Clash proxy dict
- 同节点（server+port+type）去重，同名节点自动加后缀
- 安全检查：丢弃会导致 Clash 校验失败的节点（obfs 无 obfs-password、port 非数字等）
输出到 output/merged.yaml，供 cui.lxi.be/clash 订阅使用。
只使用 Python 标准库，GitHub Actions 里无需安装依赖。
"""
import base64
import datetime
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote, parse_qs

ROOT = Path(__file__).resolve().parent.parent
SUBS_DIR = ROOT / "subs"
OUT_DIR = ROOT / "output"
OUT_FILE = OUT_DIR / "merged.yaml"

SKIP_FILES = {"index.html", "index.json", "README.md", "sources_state.json"}

# Clash 支持的 proxy type
VALID_TYPES = {"vmess", "vless", "ss", "trojan", "hysteria", "hysteria2", "http", "socks5", "anytls", "wireguard"}


def beijing_now():
    utc = datetime.datetime.now(datetime.timezone.utc)
    return utc.astimezone(datetime.timezone(datetime.timedelta(hours=8)))


def beijing_time():
    return beijing_now().strftime("%Y-%m-%d %H:%M:%S")


# ===== 内联 dict/list 解析（字符匹配，支持嵌套） =====

def parse_inline_value(s):
    """解析内联值：{...} -> dict, [...] -> list, 否则尝试 int/float/bool/str。"""
    s = s.strip()
    if s.startswith("{") and s.endswith("}"):
        return parse_inline_dict(s)
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1]
        items = []
        for x in inner.split(","):
            x = x.strip()
            if x:
                items.append(parse_inline_value(x))
        return items
    # 去掉引号
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        s = s[1:-1]
    try:
        return int(s)
    except ValueError:
        try:
            return float(s)
        except ValueError:
            if s.lower() == "true":
                return True
            if s.lower() == "false":
                return False
            return s


def parse_inline_dict(s):
    """解析内联 dict {key: val, key: val, ...}，支持嵌套花括号和方括号。"""
    s = s.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return None
    content = s[1:-1]
    result = {}
    i = 0
    while i < len(content):
        while i < len(content) and content[i] in " ,\t":
            i += 1
        if i >= len(content):
            break
        key_start = i
        while i < len(content) and content[i] not in ":,":
            i += 1
        key = content[key_start:i].strip()
        if i >= len(content) or content[i] != ":":
            break
        i += 1
        val_start = i
        depth = 0
        while i < len(content):
            if content[i] in "{[":
                depth += 1
            elif content[i] in "}]":
                depth -= 1
            elif content[i] == "," and depth == 0:
                break
            i += 1
        val = content[val_start:i].strip()
        result[key] = parse_inline_value(val)
    return result


def parse_inline_proxy(line):
    """解析内联格式 - {name: xxx, server: xxx, port: xxx, ...}。"""
    start = line.find("{")
    if start < 0:
        return None
    depth = 0
    end = -1
    for i in range(start, len(line)):
        if line[i] in "{[":
            depth += 1
        elif line[i] in "}]":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return None
    content = line[start + 1:end]
    proxy = parse_inline_dict("{" + content + "}")
    if not proxy or not proxy.get("server") or not proxy.get("port"):
        return None
    return proxy


# ===== YAML 多行解析 =====

def parse_yaml_proxy_item(text):
    """把 YAML 中单个 proxy 项（- name: xxx ...）解析成 dict。"""
    proxy = {}
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r"^-\s+(.+)$", line)
        if m:
            line = m.group(1).strip()
        m = re.match(r"^([\w-]+):\s*(.+)$", line)
        if m:
            key = m.group(1)
            val = m.group(2).strip()
            proxy[key] = parse_inline_value(val)
    if not proxy.get("server") or not proxy.get("port"):
        return None
    return proxy


def extract_proxies_from_yaml(text):
    """从 Clash YAML 文本中提取 proxies: 列表中的每个节点 dict。"""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^proxies:\s*(#.*)?$", line):
            start = i + 1
            break
    if start is None:
        return []

    block = []
    for line in lines[start:]:
        if line and not line[0].isspace() and not line.startswith("-"):
            break
        block.append(line)

    proxies = []
    for line in block:
        line_stripped = line.strip()
        if line_stripped.startswith("- {"):
            proxy = parse_inline_proxy(line_stripped)
            if proxy:
                proxies.append(proxy)
            continue
        # 多行格式
        m = re.match(r"^(\s*)-\s+", line)
        if m:
            # 新节点开始，收集到下一个同级 "- " 或非缩进行
            item_lines = [line]
            base_indent = len(m.group(1))
            for next_line in block[block.index(line) + 1:]:
                nm = re.match(r"^(\s*)-\s+", next_line)
                if nm and len(nm.group(1)) == base_indent:
                    break
                if next_line and not next_line[0].isspace() and not next_line.startswith("-"):
                    break
                item_lines.append(next_line)
            proxy = parse_yaml_proxy_item("\n".join(item_lines))
            if proxy:
                proxies.append(proxy)
    return proxies


# ===== TXT URI 解析 =====

def parse_ss_uri(line):
    rest = line[5:]
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    if "@" in rest:
        b64_part, host_port = rest.rsplit("@", 1)
        try:
            decoded = base64.b64decode(b64_part + "=" * (-len(b64_part) % 4)).decode("utf-8")
            method, password = decoded.split(":", 1)
        except Exception:
            return None
        host, port = host_port.rsplit(":", 1)
    else:
        try:
            decoded = base64.b64decode(rest + "=" * (-len(rest) % 4)).decode("utf-8")
            if "@" not in decoded:
                return None
            method_pass, host_port = decoded.rsplit("@", 1)
            method, password = method_pass.split(":", 1)
            host, port = host_port.rsplit(":", 1)
        except Exception:
            return None
    return {"type": "ss", "name": name or f"ss-{host}:{port}", "server": host, "port": int(port),
            "cipher": method, "password": password}


def parse_vmess_uri(line):
    b64 = line[8:]
    try:
        b64 += "=" * (-len(b64) % 4)
        data = json.loads(base64.b64decode(b64))
    except Exception:
        return None
    if not data.get("add") or not data.get("port"):
        return None
    proxy = {"type": "vmess", "name": data.get("ps", f"vmess-{data['add']}:{data['port']}"),
             "server": data["add"], "port": int(data["port"]), "uuid": data.get("id", ""),
             "alterId": int(data.get("aid", 0)), "cipher": data.get("scy", "auto"),
             "network": data.get("net", "tcp"), "tls": data.get("tls", "false") == "true"}
    if data.get("net") == "ws" and data.get("path"):
        proxy["ws-opts"] = {"path": data["path"], "headers": {"Host": data.get("host", "")}}
    return proxy


def parse_trojan_uri(line):
    rest = line[9:]
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    if "@" not in rest:
        return None
    password, host_port = rest.rsplit("@", 1)
    if "?" in host_port:
        host_port = host_port.rsplit("?", 1)[0]
    if "?" in password:
        password = password.rsplit("?", 1)[0]
    if ":" not in host_port:
        return None
    host, port = host_port.rsplit(":", 1)
    proxy = {"type": "trojan", "name": name or f"trojan-{host}:{port}", "server": host,
             "port": int(port), "password": password}
    if "?" in rest:
        params = parse_qs(rest.rsplit("?", 1)[1])
        if "sni" in params:
            proxy["sni"] = params["sni"][0]
            proxy["skip-cert-verify"] = True
    return proxy


def parse_hysteria2_uri(line):
    rest = line[13:]
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    if "@" not in rest:
        return None
    password, host_port = rest.rsplit("@", 1)
    if "?" in host_port:
        host_port = host_port.rsplit("?", 1)[0]
    if "?" in password:
        password = password.rsplit("?", 1)[0]
    if ":" not in host_port:
        return None
    host, port = host_port.rsplit(":", 1)
    proxy = {"type": "hysteria2", "name": name or f"hysteria2-{host}:{port}", "server": host,
             "port": int(port), "password": password, "tls": True}
    if "?" in rest:
        params = parse_qs(rest.rsplit("?", 1)[1])
        if "sni" in params:
            proxy["sni"] = params["sni"][0]
        if "insecure" in params:
            proxy["skip-cert-verify"] = params["insecure"][0] != "0"
        if "obfs" in params:
            proxy["obfs"] = params["obfs"][0]
        if "obfs-password" in params:
            proxy["obfs-password"] = params["obfs-password"][0]
    return proxy


def parse_uri_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("ss://"):
        return parse_ss_uri(line)
    if line.startswith("vmess://"):
        return parse_vmess_uri(line)
    if line.startswith("trojan://"):
        return parse_trojan_uri(line)
    if line.startswith("hysteria2://"):
        return parse_hysteria2_uri(line)
    return None


# ===== 合并与安全检查 =====

def validate_proxy(p):
    """验证节点是否符合 Clash 格式要求，不合格返回 None。"""
    # port 必须是 int
    if not isinstance(p.get("port"), int):
        return None
    # type 必须已知
    if p.get("type") not in VALID_TYPES:
        return None
    # server 不能为空
    if not p.get("server"):
        return None
    # name 不能为空
    if not p.get("name"):
        return None
    # obfs 必须配对 obfs-password
    if p.get("obfs") and not p.get("obfs-password"):
        return None
    # encryption 是新的后量子 VLESS 特性，多数 Clash 内核不支持，直接丢弃
    if p.get("encryption"):
        return None
    return p


def merge_all():
    all_proxies = []
    seen = set()       # (server.lower(), port, type) 去重键
    seen_names = set()  # proxy name 去重

    if not SUBS_DIR.exists():
        print(f"subs/ 目录不存在: {SUBS_DIR}")
        return []

    for path in sorted(SUBS_DIR.iterdir()):
        if not path.is_file() or path.name in SKIP_FILES:
            continue
        if path.suffix not in (".yaml", ".yml", ".txt"):
            continue

        text = path.read_text(encoding="utf-8", errors="replace")

        if path.suffix in (".yaml", ".yml"):
            proxies = extract_proxies_from_yaml(text)
        else:
            text_stripped = text.strip()
            is_base64 = bool(re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text_stripped))
            if is_base64:
                try:
                    pad = "=" * (-len(text_stripped.replace("\r", "").replace("\n", "")) % 4)
                    text = base64.b64decode(text_stripped.replace("\r", "").replace("\n", "") + pad).decode("utf-8", "replace")
                except Exception:
                    pass
            proxies = []
            for line in text.splitlines():
                proxy = parse_uri_line(line)
                if proxy:
                    proxies.append(proxy)

        new_count = 0
        for p in proxies:
            # 安全检查：不合格的节点直接丢弃
            p = validate_proxy(p)
            if p is None:
                continue
            key = (p.get("server", "").lower(), p.get("port", 0), p.get("type", ""))
            if key in seen:
                continue
            # 同名节点去重
            name = p.get("name", "")
            if name in seen_names:
                suffix = 2
                while f"{name} ({suffix})" in seen_names:
                    suffix += 1
                p["name"] = f"{name} ({suffix})"
                name = p["name"]
            seen_names.add(name)
            seen.add(key)
            all_proxies.append(p)
            new_count += 1

        print(f"  {path.name}: {len(proxies)} 节点, 新增 {new_count}")

    return all_proxies


# ===== 输出 =====

def yaml_val(val):
    """把 Python 值转成 YAML 行内容。"""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return None  # list 单独处理
    if isinstance(val, dict):
        return None  # dict 单独处理
    # 字符串：含特殊字符就加引号
    s = str(val)
    if s == "" or any(c in s for c in ':#{}[],&*!|>\'"%@`') or s.lower() in ("true", "false", "null", "yes", "no"):
        return json.dumps(s, ensure_ascii=False)
    return s


def write_merged(proxies):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    quoted_names = [json.dumps(p["name"], ensure_ascii=False) for p in proxies]

    lines = [
        "# 由 ql7lql 自动合并生成",
        f"# 生成时间：{beijing_time()}",
        f"# 节点数：{len(proxies)}",
        "# 数据源：ql7lql.github.io/subs（yaml/yml/txt 自动合并去重）",
        "mixed-port: 7890",
        "allow-lan: false",
        "mode: rule",
        "log-level: info",
        "proxies:",
    ]
    for p in proxies:
        lines.append(f"  - name: {json.dumps(p['name'], ensure_ascii=False)}")
        for key, val in p.items():
            if key in ("name", "_source"):
                continue
            if isinstance(val, dict):
                lines.append(f"    {key}:")
                for dk, dv in val.items():
                    lines.append(f"      {dk}: {yaml_val(dv) if not isinstance(dv, (dict, list)) else dv}")
            elif isinstance(val, list):
                lines.append(f"    {key}:")
                for item in val:
                    lines.append(f"      - {yaml_val(item) if not isinstance(item, (dict, list)) else item}")
            else:
                lines.append(f"    {key}: {yaml_val(val)}")

    lines.extend([
        "proxy-groups:",
        '  - name: "♻️ 自动选择"',
        "    type: url-test",
        "    proxies:",
    ])
    lines.extend(f"      - {q}" for q in quoted_names)
    lines.extend([
        "    url: http://www.gstatic.com/generate_204",
        "    interval: 300",
        "    tolerance: 50",
        '  - name: "🚀 手动选择"',
        "    type: select",
        "    proxies:",
        '      - "♻️ 自动选择"',
    ])
    lines.extend(f"      - {q}" for q in quoted_names)
    lines.extend([
        "rules:",
        '  - "MATCH,🚀 手动选择"',
        "",
    ])

    OUT_FILE.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n已输出 {len(proxies)} 个节点到 {OUT_FILE}")


def main():
    print("合并 subs/ 目录下所有订阅文件...")
    proxies = merge_all()
    if not proxies:
        print("未合并到任何节点")
        return 1
    write_merged(proxies)
    return 0


if __name__ == "__main__":
    sys.exit(main())
