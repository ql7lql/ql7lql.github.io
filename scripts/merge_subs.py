#!/usr/bin/env python3
"""
合并 subs/ 目录下所有订阅文件（yaml/yml/txt）为一份标准 Clash YAML。
- yaml/yml 文件：提取 proxies: 节点
- txt 文件：解析 ss:// vmess:// trojan:// hysteria2:// 等 URI 并转换为 Clash proxy dict
- 同节点（server+port+type）去重，只保留一个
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

# 跳过的文件名（非订阅数据）
SKIP_FILES = {"index.html", "index.json", "README.md", "sources_state.json"}


def beijing_now():
    """返回北京时间 datetime（GitHub Actions 运行在 UTC）。"""
    utc = datetime.datetime.now(datetime.timezone.utc)
    return utc.astimezone(datetime.timezone(datetime.timedelta(hours=8)))


def beijing_time():
    """返回北京时间字符串。"""
    return beijing_now().strftime("%Y-%m-%d %H:%M:%S")


# ===== YAML 文件解析 =====

def extract_proxies_from_yaml(text):
    """从 Clash YAML 文本中提取 proxies: 列表中的每个节点 dict。"""
    lines = text.splitlines()
    # 找 proxies: 行
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^proxies:\s*(#.*)?$", line):
            start = i + 1
            break
    if start is None:
        return []

    # 提取 proxies: 下面的所有缩进行（以空格开头或以 - 开头）
    block = []
    for line in lines[start:]:
        if line and not line[0].isspace() and not line.startswith("-"):
            break
        block.append(line)

    proxies = []
    for line in block:
        line_stripped = line.strip()
        # 内联格式: - {name: xxx, server: xxx, port: xxx, ...}
        if line_stripped.startswith("- {"):
            proxy = parse_inline_proxy(line_stripped)
            if proxy:
                proxies.append(proxy)
            continue
        # 多行格式: - name: xxx\n    type: xxx\n    ...
        # 按缩进级别的 "- " 切分节点；更深的 "- " 是节点内部嵌套列表（如 alpn）
    
    # 多行格式节点切分
    items, cur, base_indent = [], [], None
    for line in block:
        line_stripped = line.strip()
        if line_stripped.startswith("- {"):
            continue  # 内联格式已在上面处理
        m = re.match(r"^(\s*)-\s+", line)
        if m:
            ind = len(m.group(1))
            if base_indent is None:
                base_indent = ind
            if ind == base_indent:
                if cur:
                    items.append(cur)
                cur = [line]
                continue
        if cur:
            cur.append(line)
    if cur:
        items.append(cur)

    for item in items:
        proxy = parse_yaml_proxy_item("\n".join(item))
        if proxy:
            proxies.append(proxy)
    return proxies


def parse_inline_dict(s):
    """解析内联 dict 字符串 {key: val, key: val, ...}，支持嵌套花括号和方括号。"""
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
        if val.startswith("{") and val.endswith("}"):
            sub = parse_inline_dict(val)
            if sub is not None:
                result[key] = sub
        elif val.startswith("[") and val.endswith("]"):
            # 内联列表：[h2, http/1.1]
            inner = val[1:-1]
            items = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
            result[key] = items
        else:
            try:
                result[key] = int(val)
            except ValueError:
                try:
                    result[key] = float(val)
                except ValueError:
                    if val.lower() == "true":
                        result[key] = True
                    elif val.lower() == "false":
                        result[key] = False
                    else:
                        result[key] = val.strip("'\"")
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


def parse_yaml_proxy_item(text):
    """把 YAML 中单个 proxy 项（- name: xxx ...）解析成 dict。"""
    proxy = {}
    for line in text.splitlines():
        line = line.strip()
        # 去掉首行的 "- "
        m = re.match(r"^-\s+(.+)$", line)
        if m:
            line = m.group(1).strip()
        # 提取 key: value
        m = re.match(r"^([\w-]+):\s*(.+)$", line)
        if m:
            key = m.group(1)
            val = m.group(2).strip()
            # 去掉引号
            if (val.startswith("'") and val.endswith("'")) or (val.startswith('"') and val.endswith('"')):
                val = val[1:-1]
            # 内联列表：[h2, http/1.1]
            if val.startswith("[") and val.endswith("]"):
                inner = val[1:-1]
                proxy[key] = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
                continue
            else:
                # 尝试转数字
                try:
                    val = int(val)
                except ValueError:
                    try:
                        val = float(val)
                    except ValueError:
                        if val.lower() == "true":
                            val = True
                        elif val.lower() == "false":
                            val = False
            proxy[key] = val
    if not proxy.get("server") or not proxy.get("port"):
        return None
    return proxy


# ===== TXT 文件 URI 解析 =====

def parse_ss_uri(line):
    """解析 ss:// URI，返回 Clash proxy dict 或 None。"""
    rest = line[5:]  # 去掉 ss://
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    if "@" in rest:
        # 新格式: base64(method:password)@host:port
        b64_part, host_port = rest.rsplit("@", 1)
        try:
            decoded = base64.b64decode(b64_part + "=" * (-len(b64_part) % 4)).decode("utf-8")
            method, password = decoded.split(":", 1)
        except Exception:
            return None
        host, port = host_port.rsplit(":", 1)
    else:
        # 旧格式: base64#name，解码后是 method:password@host:port
        try:
            decoded = base64.b64decode(rest + "=" * (-len(rest) % 4)).decode("utf-8")
            if "@" not in decoded:
                return None
            method_pass, host_port = decoded.rsplit("@", 1)
            method, password = method_pass.split(":", 1)
            host, port = host_port.rsplit(":", 1)
        except Exception:
            return None
    return {
        "type": "ss",
        "name": name or f"ss-{host}:{port}",
        "server": host,
        "port": int(port),
        "cipher": method,
        "password": password,
    }


def parse_vmess_uri(line):
    """解析 vmess:// URI，返回 Clash proxy dict 或 None。"""
    b64 = line[8:]  # 去掉 vmess://
    try:
        b64 += "=" * (-len(b64) % 4)
        data = json.loads(base64.b64decode(b64))
    except Exception:
        return None
    if not data.get("add") or not data.get("port"):
        return None
    proxy = {
        "type": "vmess",
        "name": data.get("ps", f"vmess-{data['add']}:{data['port']}"),
        "server": data["add"],
        "port": int(data["port"]),
        "uuid": data.get("id", ""),
        "alterId": int(data.get("aid", 0)),
        "cipher": data.get("scy", "auto"),
        "network": data.get("net", "tcp"),
        "tls": data.get("tls", "false") == "true",
    }
    # WebSocket 参数
    if data.get("net") == "ws" and data.get("path"):
        proxy["ws-opts"] = {
            "path": data["path"],
            "headers": {"Host": data.get("host", "")},
        }
    return proxy


def parse_trojan_uri(line):
    """解析 trojan:// URI，返回 Clash proxy dict 或 None。"""
    rest = line[9:]  # 去掉 trojan://
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    # 格式: password@host:port?params
    if "@" not in rest:
        return None
    password, host_port = rest.rsplit("@", 1)
    # host_port 可能带 ?params，先去掉
    if "?" in host_port:
        host_port = host_port.rsplit("?", 1)[0]
    # password 里也可能带 query string
    if "?" in password:
        password, _ = password.rsplit("?", 1)
    if ":" not in host_port:
        return None
    host, port = host_port.rsplit(":", 1)
    proxy = {
        "type": "trojan",
        "name": name or f"trojan-{host}:{port}",
        "server": host,
        "port": int(port),
        "password": password,
    }
    # 从原始 URI 提取 sni 等参数
    if "?" in rest:
        query = rest.rsplit("?", 1)[1]
        params = parse_qs(query)
        if "sni" in params:
            proxy["sni"] = params["sni"][0]
            proxy["skip-cert-verify"] = True
    return proxy


def parse_hysteria2_uri(line):
    """解析 hysteria2:// URI，返回 Clash proxy dict 或 None。"""
    rest = line[13:]  # 去掉 hysteria2://
    name = ""
    if "#" in rest:
        rest, name = rest.rsplit("#", 1)
        name = unquote(name)
    if "@" not in rest:
        return None
    password, host_port = rest.rsplit("@", 1)
    # host_port 可能带 ?params，先去掉
    if "?" in host_port:
        host_port = host_port.rsplit("?", 1)[0]
    # password 里也可能带 query string
    if "?" in password:
        password, _ = password.rsplit("?", 1)
    if ":" not in host_port:
        return None
    host, port = host_port.rsplit(":", 1)
    proxy = {
        "type": "hysteria2",
        "name": name or f"hysteria2-{host}:{port}",
        "server": host,
        "port": int(port),
        "password": password,
        "tls": True,
    }
    # 从原始 URI 提取 sni / obfs / obfs-password 等参数
    if "?" in rest:
        query = rest.rsplit("?", 1)[1]
        params = parse_qs(query)
        if "sni" in params:
            proxy["sni"] = params["sni"][0]
        if "insecure" in params:
            proxy["skip-cert-verify"] = params["insecure"][0] != "0"
        # hysteria2 的 salamander 混淆需要 obfs + obfs-password 配对
        if "obfs" in params:
            proxy["obfs"] = params["obfs"][0]
        if "obfs-password" in params:
            proxy["obfs-password"] = params["obfs-password"][0]
    return proxy


def parse_uri_line(line):
    """解析单行 URI，返回 Clash proxy dict 或 None。"""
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


# ===== 合并与输出 =====

def merge_all():
    """合并 subs/ 下所有文件，返回去重后的 proxy 列表。"""
    all_proxies = []
    seen = set()  # (server.lower(), port, type) 去重键
    seen_names = set()  # proxy name 去重（Clash 不允许重名）

    if not SUBS_DIR.exists():
        print(f"subs/ 目录不存在: {SUBS_DIR}")
        return []

    for path in sorted(SUBS_DIR.iterdir()):
        if not path.is_file():
            continue
        if path.name in SKIP_FILES:
            continue
        if path.suffix not in (".yaml", ".yml", ".txt"):
            continue

        text = path.read_text(encoding="utf-8", errors="replace")

        if path.suffix in (".yaml", ".yml"):
            # YAML 文件：提取 proxies: 节点
            proxies = extract_proxies_from_yaml(text)
            source = path.stem
        else:
            # TXT 文件：可能是纯文本 URI 或 base64 编码的 URI 列表
            text_stripped = text.strip()
            # 检测是否是 base64 编码（全是 base64 字符，且解码后含 ://）
            is_base64 = bool(re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text_stripped))
            if is_base64:
                try:
                    pad = "=" * (-len(text_stripped.replace("\r", "").replace("\n", "")) % 4)
                    decoded = base64.b64decode(text_stripped.replace("\r", "").replace("\n", "") + pad).decode("utf-8", "replace")
                    text = decoded
                except Exception:
                    pass  # 解码失败就当纯文本处理
            proxies = []
            for line in text.splitlines():
                proxy = parse_uri_line(line)
                if proxy:
                    proxies.append(proxy)
            source = path.stem

        new_count = 0
        for p in proxies:
            # 安全检查：有 obfs 但缺 obfs-password 的节点会导致 Clash 校验失败，直接丢弃
            if p.get("obfs") and not p.get("obfs-password"):
                continue
            # 清洗 port：去掉尾部 ? 等非数字字符（源文件里 port: 41697? 这类）
            raw_port = str(p.get("port", 0))
            cleaned_port = re.match(r"\d+", raw_port)
            if cleaned_port:
                p["port"] = int(cleaned_port.group(0))
            else:
                continue  # port 无法解析为数字，丢弃该节点
            key = (p.get("server", "").lower(), p.get("port", 0), p.get("type", ""))
            if key in seen:
                continue
            # 同名节点去重：Clash 不允许 proxy name 重复，自动加后缀
            name = p.get("name", "")
            if name in seen_names:
                suffix = 2
                while f"{name} ({suffix})" in seen_names:
                    suffix += 1
                p["name"] = f"{name} ({suffix})"
                name = p["name"]
            seen_names.add(name)
            seen.add(key)
            p["_source"] = source  # 标记来源，便于排查
            all_proxies.append(p)
            new_count += 1

        print(f"  {path.name}: {len(proxies)} 节点, 新增 {new_count}")

    return all_proxies


def write_merged(proxies):
    """输出标准 Clash YAML。"""
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # 节点名列表（proxy-groups 引用）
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
            if key == "port":
                lines.append(f"    port: {val}")
            elif key in ("tls", "skip-cert-verify", "udp"):
                lines.append(f"    {key}: {'true' if val else 'false'}")
            elif key == "alterId":
                lines.append(f"    alterId: {val}")
            elif isinstance(val, bool):
                lines.append(f"    {key}: {'true' if val else 'false'}")
            elif isinstance(val, (int, float)):
                lines.append(f"    {key}: {val}")
            elif isinstance(val, dict):
                lines.append(f"    {key}:")
                for dk, dv in val.items():
                    lines.append(f"      {dk}: {dv}")
            elif isinstance(val, list):
                lines.append(f"    {key}:")
                for item in val:
                    lines.append(f"      - {item}")
            elif isinstance(val, str) and val.startswith("{") and val.endswith("}"):
                # 兜底：字符串值是完整内联 dict，解析为 dict 输出（如 reality-opts）
                sub_dict = parse_inline_dict(val)
                if sub_dict:
                    lines.append(f"    {key}:")
                    for dk, dv in sub_dict.items():
                        lines.append(f"      {dk}: {dv}")
                else:
                    lines.append(f"    {key}: {json.dumps(val, ensure_ascii=False)}")
            else:
                lines.append(f"    {key}: {json.dumps(str(val), ensure_ascii=False)}")

    # proxy-groups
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

    # rules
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
