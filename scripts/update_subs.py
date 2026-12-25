#!/usr/bin/env python3
"""
每天从 free18/v2ray 的 README 中定位「Clash Meta订阅」区块，
逐个抓取链接内容，按来源单独保存为文件，并生成索引。

只使用 Python 标准库，GitHub Actions 里无需安装依赖。
"""
import base64
import datetime
import html
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SOURCE_README = "https://api.github.com/repos/free18/v2ray/contents/README.md"
MARKER = "———★Clash Meta订阅✶———"

# 手动补充的订阅链接（README 区块之外想额外采集的）。
# 用法：每行一个链接字符串即可，格式：
#   "https://example.com/sub.yaml",
# 若链接里含写死的日期、需要每天自动替换成当天日期，则写成二元组：
#   ("https://example.com/20261216.yaml", True),
# 追加新链接后提交推送即可，下一次定时任务会自动带上它（重复链接自动去重）。
EXTRA_URLS = [
    "https://raw.githubusercontent.com/ermaozi01/free_clash_vpn/main/subscribe/clash.yml",
    "https://raw.githubusercontent.com/ermaozi/get_subscribe/main/subscribe/clash.yml",
    # 全网额外验证通过的 Clash/Meta yaml 订阅源（GitHub raw，可直接被采集脚本抓取并清洗）
    "https://raw.githubusercontent.com/mfuu/FreeProxies/master/sub.yaml",
    "https://raw.githubusercontent.com/290141937/mf-free-sub/main/mf-clash-smart.yaml",
    "https://fastly.jsdelivr.net/gh/lanzm/MetaFetch@master/list.meta.yml",
]

# GitHub 代码搜索不可用或返回为空时的备用源，用于自动补齐采集源
FALLBACK_URLS = [
    "https://raw.githubusercontent.com/VPN-Subcription-Links/ClashX-V2Ray-TopFreeProxy/main/combine/clash.config.yaml",
    "https://raw.githubusercontent.com/Barabama/FreeNodes/refs/heads/main/nodes/clashmeta.yaml",
    "https://raw.githubusercontent.com/lanzm/MetaFetch/master/list.meta.yml",
    "https://raw.githubusercontent.com/chaoslex/free-proxy-sub/main/dist/clash.yaml",
]

# 从 README 区块中排除的失效链接（源站长期拒绝访问 / 403，抓取必然失败）。
# 按最终抓取 URL（含日期替换后）精确匹配；不想再采集时在此追加即可。
EXCLUDE_URLS = [
    "https://yivd7j.absslk.xyz/4ea5939385ac29124f1e0634f8f03c2d",
    # clashgithub.com 的 WordPress rss/xxx.yml 长期不返回 Clash 节点内容，
    # 连续多次抓取均失败，故永久排除，避免每次运行都重试浪费时间。
    "https://clashgithub.com/wp-content/uploads/rss/20261216.yml",
    "https://clashgithub.com/wp-content/uploads/rss/20261224.yml",
]

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "subs"
HISTORY_DIR = OUT_DIR / "history"
STATE_FILE = OUT_DIR / "index.json"
PROJECTS_FILE = ROOT / "projects.json"
GITHUB_USER = "ql7lql"
RETENTION_DAYS = 7
FETCH_BUDGET = 20     # 单个源整体时间预算（秒）：连接+读取总时长超此值即跳过
MAX_BYTES = 8 * 1024 * 1024  # 单文件上限 8MB，避免异常超大响应拖死任务
UA = "Mozilla/5.0 (compatible; SubUpdater/1.0; +https://github.com/ql7lql/ql7lql.github.io)"

# 持久化源状态：记录各采集源的连续失败次数，用于自动剔除长期失效源
SOURCE_STATE_FILE = OUT_DIR / "sources_state.json"
# 连续失败达到此阈值的源，自动加入排除名单，不再采集
FAIL_THRESHOLD = 3
# 目标保持的可用采集源数量；不足时自动到 GitHub 找新的 yaml/yml 源补齐
TARGET_COUNT = 10
# GitHub 代码搜索关键词：寻找带 Clash 节点定义的 yaml/yml 订阅文件
GITHUB_SEARCH_QUERY = 'extension:yaml "proxies:" "server:" "port:" "type:"'


def read_source_readme():
    """通过 GitHub API 读取源仓库 README（返回 base64）。

    Actions 里用 GITHUB_TOKEN 认证，避免共享出口 IP 触发匿名限流（403）。
    """
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(SOURCE_README, headers=headers)
    with urllib.request.urlopen(req, timeout=FETCH_BUDGET) as resp:
        payload = json.load(resp)
    return base64.b64decode(payload["content"]).decode("utf-8", "replace")


def load_source_state():
    """读取持久化的源失败状态：{source_url: 连续失败次数}。"""
    if SOURCE_STATE_FILE.exists():
        try:
            return json.loads(SOURCE_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 状态文件损坏则从头开始
            pass
    return {}


def save_source_state(state):
    """把源失败状态写回磁盘，供下次运行续算连续失败计数。"""
    SOURCE_STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def extract_block(readme):
    """截取 Clash Meta 区块文本（从标记到下一个 ——★ 标题或分隔线）。"""
    pos = readme.find(MARKER)
    if pos < 0:
        raise RuntimeError("README 中未找到 Clash Meta 区块标记")
    tail = readme[pos + len(MARKER):]
    # 区块结束：下一个 ——★ 标记、=== 分隔线、## 标题，或加粗广告行 **【...
    match = re.search(r"———★|^=+$|^## |^\*\*【", tail, flags=re.MULTILINE)
    if match:
        tail = tail[:match.start()]
    return tail


def extract_links(block):
    """解析区块中的 URL 行，返回 [(url, needs_date), ...]。"""
    links = []
    for line in block.splitlines():
        line = line.strip()
        url_match = re.search(r"https?://[^\s)]+", line)
        if not url_match:
            continue
        url = url_match.group(0).rstrip(".,")
        needs_date = "需更改日期" in line
        links.append((url, needs_date))
    return links


def collect_links(readme):
    """合并 README 区块链接与手动补充清单，按实际抓取 URL 去重。

    EXTRA_URLS 支持两种写法：
      - 字符串：普通链接，不做日期替换
      - (url, True)：含写死日期，抓取前替换为当天日期
    """
    links = extract_links(extract_block(readme))
    # 过滤失效源（按日期替换后的实际 URL 匹配）
    excluded = {u.rstrip("/") for u in EXCLUDE_URLS}
    links = [
        (raw, needs_date)
        for raw, needs_date in links
        if (apply_today(raw) if needs_date else raw).rstrip("/") not in excluded
    ]
    for item in EXTRA_URLS:
        if isinstance(item, (tuple, list)):
            links.append((item[0], bool(item[1])))
        else:
            links.append((item, False))

    # 按最终抓取 URL 去重（保留首次出现），避免同一链接重复抓取
    seen = set()
    unique = []
    for raw_url, needs_date in links:
        actual = apply_today(raw_url) if needs_date else raw_url
        key = actual.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        unique.append((raw_url, needs_date))
    return unique


def apply_today(url):
    """把 URL 里写死的日期替换成北京时间今天：20261216 / 2026/12/ 两种形式。"""
    utc = datetime.datetime.now(datetime.timezone.utc)
    now = utc.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
    url = re.sub(r"\d{4}/\d{2}/", now.strftime("%Y/%m/"), url)
    url = re.sub(r"\d{8}", now.strftime("%Y%m%d"), url)
    return url


def safe_filename(url, index):
    """根据 URL 末段生成安全文件名，加序号避免重名。"""
    tail = url.rstrip("/").split("/")[-1].split("?")[0]
    tail = re.sub(r"[^A-Za-z0-9._-]", "_", tail)[:60] or "sub"
    return f"{index:02d}_{tail}"


def source_label(url):
    """从订阅 URL 提取简短来源标识，用于归档文件名。

    GitHub raw 用用户名，其余用域名，便于一眼看出来自哪个源。
    """
    try:
        parts = urllib.parse.urlparse(url)
        host = (parts.hostname or "").lower()
        segs = [s for s in parts.path.split("/") if s]
        # 仅 raw.githubusercontent.com 取用户名段；其余一律用域名
        if host == "raw.githubusercontent.com" and segs:
            raw = segs[0]
        else:
            raw = host or "src"
        return re.sub(r"[^A-Za-z0-9_-]", "_", raw)[:32] or "src"
    except Exception:
        return "src"


def fetch(url):
    """抓取单个源，带整体时间预算：连接后若服务器拖慢，预算耗尽即跳过。

    用分段读取 + 单调时钟计时，避免 ``resp.read()`` 在慢速源上无限阻塞；
    单个源超时不影响其它源（main 中逐个 try/except）。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    started = time.monotonic()
    parts = []
    total = 0
    with urllib.request.urlopen(req, timeout=FETCH_BUDGET) as resp:
        ctype = resp.headers.get("Content-Type", "")
        while True:
            if time.monotonic() - started >= FETCH_BUDGET:
                raise TimeoutError(f"抓取超过 {FETCH_BUDGET}s 时间预算，已跳过")
            chunk = resp.read(65536)
            if not chunk:
                break
            parts.append(chunk)
            total += len(chunk)
            if total > MAX_BYTES:
                raise ValueError(f"响应超过 {MAX_BYTES} 字节，已跳过")
    return b"".join(parts), ctype


def search_github_yaml_sources(token, needed):
    """用 GitHub 代码搜索寻找新的 Clash yaml/yml 订阅源，返回 raw URL 列表。

    搜索带 proxies/server/port/type 节点定义的 yaml 文件，拼出
    raw.githubusercontent.com 直链供后续逐个验证采集。
    """
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (
        "https://api.github.com/search/code?"
        + urllib.parse.urlencode({"q": GITHUB_SEARCH_QUERY, "per_page": max(needed * 3, 10)})
    )
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=FETCH_BUDGET) as resp:
            data = json.load(resp)
    except Exception:  # noqa: BLE001 - 代码搜索不可用时不中断整个采集
        return []
    results = []
    for item in data.get("items", []):
        repo = item.get("repository", {}) or {}
        full_name = repo.get("full_name")
        path = item.get("path")
        branch = repo.get("default_branch") or "main"
        if full_name and path:
            results.append(f"https://raw.githubusercontent.com/{full_name}/{branch}/{path}")
    # 去重，保留顺序
    seen, unique = set(), []
    for u in results:
        if u not in seen:
            seen.add(u)
            unique.append(u)
    return unique[: needed * 3]


def classify(data):
    """粗略识别内容类型，仅用于索引展示。"""
    head = data[:200].lstrip()
    if head.startswith(b"mixed-port:") or b"proxies:" in data[:3000]:
        return "clash-yaml"
    if head.startswith(b"ss://") or head.startswith(b"vmess://") or head.startswith(b"trojan://"):
        return "node-uri-list"
    try:
        text = data.decode("ascii")
        if re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text.strip()):
            return "base64-subscription"
    except UnicodeDecodeError:
        pass
    return "text"


def clean_yaml(data):
    """只保留 proxies 节点并去重，重建最小可用 Clash Meta 配置。

    丢弃各源自带的 rules（大量重复的广告拦截规则）、proxy-groups、dns、
    rule-providers 等配置，避免多个订阅在客户端重复叠加规则、撑大配置。
    非 YAML 订阅（base64 / 纯节点 URI）原样返回。
    """
    text = data.decode("utf-8", "replace")
    if not re.search(r"^proxies:\s*(#.*)?$", text, flags=re.MULTILINE):
        return data

    lines = text.splitlines()
    start = next(i + 1 for i, line in enumerate(lines)
                 if re.match(r"^proxies:\s*(#.*)?$", line))
    block = []
    for line in lines[start:]:
        if line and not line[0].isspace() and not line.startswith("-"):
            break
        block.append(line)

    # 只在同一缩进级别的 "- " 处切分新节点；更深的 "- " 是节点内部嵌套列表
    # （如 alpn 的列表），不能误当成新节点。
    items, cur, base_indent = [], [], None
    for line in block:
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

    name_re = re.compile(r"(^|[\s,{])name:\s*(?:([\"'])(.*?)\2|([^,\n}]+))", re.MULTILINE)
    seen_keys, seen_names, kept, names = set(), set(), [], []

    for item in items:
        joined = "\n".join(item)
        sm = re.search(r"(?:^|[\s,{])server:\s*['\"]?([^,'\"\s}\]]+)", joined, re.MULTILINE)
        pm = re.search(r"(?:^|[\s,{])port:\s*['\"]?(\d+)", joined, re.MULTILINE)
        if not (sm and pm):
            continue
        key = (sm.group(1).lower(), pm.group(1))
        if key in seen_keys:
            continue
        nm = name_re.search(joined)
        base_name = ((nm.group(3) if nm.group(2) else nm.group(4)) if nm else "").strip()
        base_name = base_name or f"node-{len(kept) + 1}"
        unique_name = base_name
        suffix = 2
        while unique_name in seen_names:
            unique_name = f"{base_name} ({suffix})"
            suffix += 1
        seen_keys.add(key)
        seen_names.add(unique_name)

        # 规范化缩进：首行 "- " 顶格，其余行与 "- " 后的首字段对齐（2 空格）
        pad = len(item[0]) - len(item[0].lstrip(" ")) + 2
        norm = ["- " + re.sub(r"^\s*-\s+", "", item[0], count=1)]
        for line in item[1:]:
            norm.append("  " + line[pad:] if line.startswith(" " * pad) else "  " + line.lstrip(" "))
        if unique_name != base_name:
            block = name_re.sub(
                lambda m: m.group(1) + "name: " + json.dumps(unique_name, ensure_ascii=False),
                "\n".join(norm), count=1,
            )
            norm = block.splitlines()
        kept.append("\n".join(norm))
        names.append(unique_name)

    if not kept:
        raise ValueError("YAML 中未解析到有效节点，已跳过")

    quoted = [json.dumps(n, ensure_ascii=False) for n in names]
    out = [
        "# 由 ql7lql 自动清洗：仅保留节点，已去除冗余分流规则",
        f"# 节点数：{len(kept)}",
        "mixed-port: 7890",
        "allow-lan: false",
        "mode: rule",
        "log-level: info",
        "proxies:",
    ]
    for item in kept:
        out.extend("  " + line for line in item.splitlines())
    out.extend([
        "proxy-groups:",
        '  - name: "♻️ 自动选择"',
        "    type: url-test",
        "    proxies:",
    ])
    out.extend(f"      - {q}" for q in quoted)
    out.extend([
        "    url: http://www.gstatic.com/generate_204",
        "    interval: 300",
        "    tolerance: 50",
        '  - name: "🚀 手动选择"',
        "    type: select",
        "    proxies:",
        '      - "♻️ 自动选择"',
    ])
    out.extend(f"      - {q}" for q in quoted)
    out.extend([
        "rules:",
        '  - "MATCH,🚀 手动选择"',
        "",
    ])
    return "\n".join(out).encode("utf-8")


def count_nodes(data):
    """统计订阅中的节点数量，供索引页展示。"""
    text = data.decode("utf-8", "replace")
    if re.search(r"^proxies:\s*(#.*)?$", text, flags=re.MULTILINE):
        lines = text.splitlines()
        start = next(i + 1 for i, line in enumerate(lines)
                     if re.match(r"^proxies:\s*(#.*)?$", line))
        count, base_indent = 0, None
        for line in lines[start:]:
            if line and not line[0].isspace() and not line.startswith("-"):
                break
            m = re.match(r"^(\s*)-\s+", line)
            if m:
                ind = len(m.group(1))
                if base_indent is None:
                    base_indent = ind
                if ind == base_indent:
                    count += 1
        return count
    # base64 订阅或纯节点 URI 列表
    if re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text.strip()):
        try:
            text = base64.b64decode(text.strip() + "=" * (-len(text.strip()) % 4)).decode("utf-8", "replace")
        except Exception:
            pass
    return sum(1 for line in text.splitlines() if "://" in line)


def fetch_one(url, idx):
    """抓取单个源并清洗节点，返回索引记录 dict；失败返回 None。

    供主采集循环与自动补源复用，保证两处记录字段完全一致。
    """
    try:
        data, ctype = fetch(url)
        raw_bytes = len(data)
        data = clean_yaml(data)
        nodes = count_nodes(data)
        if nodes == 0:
            raise ValueError("响应中未解析到有效节点，已跳过")
        name = safe_filename(url, idx)
        (OUT_DIR / name).write_bytes(data)
        return {
            "index": idx,
            "source_url": url,
            "fetch_url": url,
            "date_replaced": False,
            "status": "ok",
            "file": name,
            "bytes": len(data),
            "raw_bytes": raw_bytes,
            "nodes": nodes,
            "kind": classify(data),
            "error": None,
            "content_type": ctype,
        }
    except Exception:  # noqa: BLE001 - 单个源失败不影响其它源
        return None


def human_size(n):
    if n is None:
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.2f} MB"


def build_html(index):
    """生成静态索引页 subs/index.html，数据来自本次抓取结果。"""
    rows = []
    for r in index["records"]:
        ok = r["status"] == "ok"
        badge = (
            '<span class="badge ok">正常</span>'
            if ok
            else '<span class="badge bad">失败</span>'
        )
        if r["file"]:
            file_url = f"subs/{r['file']}"
            name_cell = (
                f'<a class="file" href="{html.escape(r["file"])}" '
                f'target="_blank" rel="noopener">{html.escape(r["file"])}</a>'
            )
            copy_btn = (
                f'<button class="copy" data-url="{html.escape(file_url)}">复制订阅地址</button>'
            )
        else:
            name_cell = '<span class="muted">—</span>'
            copy_btn = ""
        detail = r.get("error") or r.get("fetch_url") or r["source_url"]
        size_cell = human_size(r["bytes"])
        if r.get("nodes") is not None:
            size_cell += f'<div class="detail">{r["nodes"]} 个节点</div>'
        rows.append(
            "<tr>"
            f'<td class="num">{r["index"]}</td>'
            f"<td>{name_cell}<div class=\"detail\" title=\"{html.escape(detail)}\">"
            f"{html.escape(detail)}</div></td>"
            f'<td><span class="kind">{html.escape(r.get("kind") or "—")}</span></td>'
            f'<td class="size">{size_cell}</td>'
            f"<td>{badge}</td>"
            f'<td class="act">{copy_btn}</td>'
            "</tr>"
        )

    note = ""
    if index["ok"] < index["total"]:
        failed = [r["index"] for r in index["records"] if r["status"] != "ok"]
        note = (
            '<div class="note">有 '
            f"{len(failed)} 个源抓取失败（序号 {', '.join(map(str, failed))}），"
            "通常是源站临时不可用或拒绝访问；下次运行会自动重试。</div>"
        )

    history = index.get("history", [])
    if history:
        chips = "".join(
            f'<a class="chip" href="history/{html.escape(h["date"])}/" '
            f'target="_blank" rel="noopener">{html.escape(h.get("label", h["date"]))}'
            f'<span>{h["count"]} 个文件</span></a>'
            for h in history
        )
        history_section = (
            '<h2>历史归档</h2>'
            f'<p class="sub">按「日期时间 / 来源-文件名」归类，每天 07:00、17:00 各一份；'
            f'保留最近 {index.get("retention_days", 7)} 天，更早的自动清理。</p>'
            f'<div class="chips">{chips}</div>'
        )
    else:
        history_section = ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clash 订阅索引 · ql7lql</title>
<style>
:root{{--bg:#f6f8fa;--card:#fff;--fg:#1f2328;--mut:#656d76;--bd:#d8dee4;
--ok:#1a7f37;--okbg:#dafbe1;--bad:#cf222e;--badbg:#ffebe9;--btn:#0969da;--btnfg:#fff}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;
--mut:#8b949e;--bd:#30363d;--ok:#3fb950;--okbg:#12261a;--bad:#f85149;--badbg:#2d1416;
--btn:#2f81f7;--btnfg:#fff}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
line-height:1.6;-webkit-font-smoothing:antialiased}}
.wrap{{max-width:960px;margin:0 auto;padding:32px 20px 64px}}
h1{{font-size:24px;margin:0 0 4px;letter-spacing:-.02em}}
.sub{{color:var(--mut);font-size:14px;margin:0 0 24px}}
.stats{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:24px}}
.stat{{background:var(--card);border:1px solid var(--bd);border-radius:12px;
padding:14px 18px;min-width:120px}}
.stat b{{display:block;font-size:22px;font-weight:600}}
.stat span{{font-size:12px;color:var(--mut)}}
.note{{background:var(--card);border:1px solid var(--bd);border-left:3px solid var(--btn);
border-radius:8px;padding:12px 16px;font-size:13px;color:var(--mut);margin-bottom:20px}}
table{{width:100%;border-collapse:collapse;background:var(--card);
border:1px solid var(--bd);border-radius:12px;overflow:hidden;font-size:14px}}
th,td{{padding:12px 14px;text-align:left;border-bottom:1px solid var(--bd);vertical-align:top}}
th{{font-size:12px;color:var(--mut);font-weight:500;background:var(--bg)}}
tr:last-child td{{border-bottom:none}}
.num{{color:var(--mut);width:32px;text-align:center}}
.file{{color:var(--btn);font-weight:500;word-break:break-all}}
.detail{{font-size:11px;color:var(--mut);margin-top:4px;max-width:360px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.kind{{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;
background:var(--bg);border:1px solid var(--bd);border-radius:6px;padding:2px 7px}}
.size{{white-space:nowrap;color:var(--mut);font-size:13px}}
.badge{{display:inline-block;font-size:12px;padding:2px 9px;border-radius:999px;white-space:nowrap}}
.badge.ok{{color:var(--ok);background:var(--okbg)}}
.badge.bad{{color:var(--bad);background:var(--badbg)}}
.act{{width:120px}}
button.copy{{background:var(--btn);color:var(--btnfg);border:none;border-radius:6px;
padding:6px 10px;font-size:12px;cursor:pointer;white-space:nowrap}}
button.copy:disabled{{opacity:.7;cursor:default}}
.muted{{color:var(--mut)}}
h2{{font-size:17px;margin:32px 0 6px}}
.chips{{display:flex;flex-wrap:wrap;gap:10px}}
.chip{{display:inline-flex;flex-direction:column;background:var(--card);
border:1px solid var(--bd);border-radius:10px;padding:10px 14px;
color:var(--fg);font-weight:500;text-decoration:none;min-width:120px}}
.chip:hover{{border-color:var(--btn);text-decoration:none}}
.chip span{{font-size:11px;color:var(--mut);font-weight:400;margin-top:2px}}
footer{{margin-top:24px;font-size:12px;color:var(--mut)}}
code{{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;background:var(--bg);
border:1px solid var(--bd);border-radius:4px;padding:1px 5px}}
@media(max-width:640px){{th:nth-child(3),td:nth-child(3),th:nth-child(4),td:nth-child(4){{display:none}}}}
</style>
</head>
<body>
<div class="wrap">
<h1>Clash 订阅索引</h1>
<p class="sub">数据源：free18/v2ray 的 Clash Meta 订阅区块 · 每天 07:00 与 17:00 自动更新</p>
<div class="stats">
<div class="stat"><b>{index["ok"]}/{index["total"]}</b><span>抓取成功</span></div>
<div class="stat"><b>{html.escape(index["updated"])}</b><span>最后更新（北京时间）</span></div>
</div>
{note}
<table>
<thead><tr><th>#</th><th>文件 / 来源</th><th>类型</th><th>大小</th><th>状态</th><th>操作</th></tr></thead>
<tbody>
{''.join(rows)}
</tbody>
</table>
{history_section}
<footer>订阅地址形如 <code>https://ql7lql.github.io/subs/文件名</code>，复制到 Clash Meta 的「订阅 URL」即可导入。</footer>
</div>
<script>
document.querySelectorAll('button.copy').forEach(function(b){{
  b.addEventListener('click',function(){{
    var url = new URL(b.dataset.url, location.href).href;
    navigator.clipboard.writeText(url).then(function(){{
      var old=b.textContent; b.textContent='已复制'; b.disabled=true;
      setTimeout(function(){{b.textContent=old;b.disabled=false;}},1500);
    }});
  }});
}});
</script>
</body>
</html>
"""


def beijing_now():
    """返回北京时间 datetime（GitHub Actions 运行在 UTC）。"""
    utc = datetime.datetime.now(datetime.timezone.utc)
    return utc.astimezone(datetime.timezone(datetime.timedelta(hours=8)))


def beijing_time():
    """返回北京时间字符串。"""
    return beijing_now().strftime("%Y-%m-%d %H:%M:%S")


def write_projects_json():
    """抓取本账号公开仓库列表，生成首页项目搜索框用的静态 projects.json。

    优先用 GITHUB_TOKEN 环境变量（Actions 里由 secrets.GITHUB_TOKEN 提供）避免
    匿名限流；失败时保留旧文件，不让订阅抓取主流程受影响。
    """
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    url = f"https://api.github.com/users/{GITHUB_USER}/repos?per_page=100&sort=updated"
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=FETCH_BUDGET) as resp:
            data = json.load(resp)
        projects = []
        for r in data:
            if r.get("private") or r.get("archived") or r.get("fork"):
                continue
            projects.append({
                "name": r.get("name", ""),
                "description": r.get("description") or "",
                "language": r.get("language"),
                "stars": r.get("stargazers_count", 0),
                "forks": r.get("forks_count", 0),
                "updated": (r.get("updated_at") or "")[:10],
                "url": r.get("html_url", ""),
            })
        payload = {
            "user": GITHUB_USER,
            "updated": beijing_time(),
            "count": len(projects),
            "projects": projects,
        }
        PROJECTS_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"已生成 projects.json（{len(projects)} 个公开项目）")
    except Exception as exc:  # noqa: BLE001
        # 失败时保留旧文件，避免首页搜索框数据丢失
        if PROJECTS_FILE.exists():
            print(f"projects.json 更新失败，保留旧文件：{type(exc).__name__}: {exc}")
        else:
            PROJECTS_FILE.write_text(
                json.dumps({"user": GITHUB_USER, "count": 0, "projects": []},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"projects.json 更新失败，已写空列表：{type(exc).__name__}: {exc}")


def archive_today(records, stamp):
    """把本次抓取的文件归档到 subs/history/YYYYMMDD_HHMM/。

    目录按采集日期时间命名——每天 07:00、17:00 两次运行各自独立，
    不再互相覆盖；目录内文件按"来源-文件名"命名。
    完整路径即"日期时间/来源-文件名"三级归类。
    """
    # 迁移：清掉同一天的旧格式目录（YYYYMMDD，无时间），避免新旧并存。
    # 更早日期的旧格式目录保留到自然过期，不丢失历史。
    old_dir = HISTORY_DIR / stamp[:8]
    if old_dir.is_dir():
        shutil.rmtree(old_dir)

    day_dir = HISTORY_DIR / stamp
    day_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for r in records:
        if r.get("file"):
            src = OUT_DIR / r["file"]
            if src.exists():
                label = source_label(r["fetch_url"])
                origin = re.sub(r"^\d+_", "", r["file"])
                name = f"{label}-{origin}"
                shutil.copy2(src, day_dir / name)
                saved.append(name)

    links = "".join(
        f'<li><a href="{html.escape(name)}">{html.escape(name)}</a></li>'
        for name in saved
    )
    shown = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}"
    (day_dir / "index.html").write_text(
        f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{shown} 订阅归档</title><style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;max-width:720px;margin:40px auto;padding:0 20px;
color:#1f2328;background:#f6f8fa;line-height:1.7}}
a{{color:#0969da}}li{{margin:6px 0}}h1{{font-size:22px}}
</style></head><body><h1>{shown} 订阅归档</h1>
<p><a href="../">← 返回索引</a> · 共 {len(saved)} 个文件</p><ul>{links}</ul></body></html>""",
        encoding="utf-8",
    )
    return day_dir


def clean_old_history():
    """删除超过 RETENTION_DAYS 天的归档目录，其余全部保留。"""
    # 保留最近 RETENTION_DAYS 天（含今天），即日期 >= 今天-(N-1) 的归档
    cutoff = (beijing_now() - datetime.timedelta(days=RETENTION_DAYS - 1)).date()
    removed = []
    if not HISTORY_DIR.exists():
        return removed
    for path in HISTORY_DIR.iterdir():
        if not path.is_dir() or not re.fullmatch(r"\d{8}(_\d{4})?", path.name):
            continue
        try:
            day = datetime.datetime.strptime(path.name[:8], "%Y%m%d").date()
        except ValueError:
            continue
        if day < cutoff:
            for f in path.iterdir():
                if f.is_file():
                    f.unlink()
            path.rmdir()
            removed.append(path.name)
    return removed


def list_history():
    """列出保留的归档日期（含每个日期的文件数），供索引页展示。"""
    result = []
    if not HISTORY_DIR.exists():
        return result
    for path in sorted(HISTORY_DIR.iterdir(), reverse=True):
        if not path.is_dir() or not re.fullmatch(r"\d{8}(_\d{4})?", path.name):
            continue
        count = sum(1 for f in path.iterdir() if f.is_file() and f.name != "index.html")
        stamp = path.name
        # 新格式 YYYYMMDD_HHMM -> 2026-12-22 07:00；旧格式 YYYYMMDD -> 2026-12-22
        label = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
        if len(stamp) == 13:
            label += f" {stamp[9:11]}:{stamp[11:]}"
        result.append({"date": stamp, "label": label, "count": count})
    return result


def write_index(records, history=None):
    now = beijing_time()
    history = history if history is not None else list_history()
    index = {
        "updated": now,
        "source": "https://github.com/free18/v2ray",
        "total": len(records),
        "ok": sum(1 for r in records if r["status"] == "ok"),
        "retention_days": RETENTION_DAYS,
        "history": history,
        "records": records,
    }
    STATE_FILE.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (OUT_DIR / "index.html").write_text(build_html(index), encoding="utf-8")
    lines = [
        "# 订阅抓取索引",
        "",
        f"- 最后更新：{now}",
        f"- 数据源：https://github.com/free18/v2ray （Clash Meta订阅区块）",
        f"- 成功：{index['ok']}/{index['total']}",
        "",
        "| # | 文件 | 类型 | 大小 | 状态 | 原始链接 |",
        "|---|------|------|------|------|----------|",
    ]
    for r in records:
        file_cell = f"`subs/{r['file']}`" if r["file"] else "—"
        size_cell = f"{r['bytes']} B" if r["bytes"] is not None else "—"
        if r.get("nodes") is not None:
            size_cell += f"（{r['nodes']} 节点）"
        lines.append(
            f"| {r['index']} | {file_cell} | {r.get('kind') or '—'} | {size_cell} "
            f"| {r['status']} | {r['source_url']} |"
        )
    (OUT_DIR / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def clean_previous_files(keep):
    """删除上次生成的订阅文件（保留 keep 中的文件名），避免历史累积。"""
    for path in OUT_DIR.iterdir():
        if not path.is_file():
            continue
        if path.name in ("README.md", "index.json", "index.html"):
            continue
        if path.name not in keep:
            path.unlink()


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    readme = read_source_readme()
    links = collect_links(readme)
    if not links:
        raise RuntimeError("未解析到任何订阅链接")

    # 载入持久化失败状态，自动剔除连续失败达阈值的源
    state = load_source_state()
    excluded_source = {
        u.rstrip("/") for u, fails in state.items() if fails >= FAIL_THRESHOLD
    }
    excluded_fetch = {u.rstrip("/") for u in EXCLUDE_URLS}
    links = [
        (raw, needs_date)
        for raw, needs_date in links
        if raw.rstrip("/") not in excluded_source
        and (apply_today(raw) if needs_date else raw).rstrip("/") not in excluded_fetch
    ]
    if not links:
        raise RuntimeError("所有采集源均已被标记失效，无可用源")

    records = []
    for idx, (raw_url, needs_date) in enumerate(links, start=1):
        url = apply_today(raw_url) if needs_date else raw_url
        record = fetch_one(url, idx)
        if record is None:
            record = {
                "index": idx,
                "source_url": raw_url,
                "fetch_url": url,
                "date_replaced": needs_date,
                "status": "failed",
                "file": None,
                "bytes": None,
                "raw_bytes": None,
                "nodes": None,
                "kind": None,
                "error": "采集失败或未解析到有效节点",
            }
            state[raw_url] = state.get(raw_url, 0) + 1
            print(f"[{idx:02d}] FAIL  {url}")
        else:
            state[raw_url] = 0
            print(f"[{idx:02d}] OK    {record['raw_bytes']:>8} B -> {record['bytes']:>8} B  "
                  f"({record['nodes']} 节点)  -> subs/{record['file']}")
        records.append(record)

    # 持久化失败状态，供下次运行续算连续失败计数
    save_source_state(state)

    # 可用源不足 TARGET_COUNT 时，自动到 GitHub 找新的 yaml/yml 源补齐，始终保持 10 个源
    ok_count = sum(1 for r in records if r["status"] == "ok")
    if ok_count < TARGET_COUNT:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        candidates = search_github_yaml_sources(token, TARGET_COUNT - ok_count)
        # 代码搜索不可用或返回为空时，回退到预定义备用源
        if not candidates:
            candidates = [u for u in FALLBACK_URLS
                          if not any(r["source_url"].rstrip("/") == u.rstrip("/") for r in records)]
        next_idx = len(records) + 1
        for url in candidates:
            if ok_count >= TARGET_COUNT:
                break
            if any(r["source_url"].rstrip("/") == url.rstrip("/") for r in records):
                continue
            rec = fetch_one(url, next_idx)
            if rec is None:
                continue
            records.append(rec)
            state[url] = 0
            ok_count += 1
            next_idx += 1
            print(f"[{next_idx-1:02d}] AUTO-ADD {url}  ({rec['nodes']} 节点)  -> subs/{rec['file']}")
        save_source_state(state)

    # 归档本次采集结果（复制到 history/YYYYMMDD_HHMM/）
    # 目录名带时间，使每天 07:00 与 17:00 两次运行各自独立、互不覆盖
    stamp = beijing_now().strftime("%Y%m%d_%H%M")
    day_dir = archive_today(records, stamp)
    print(f"已归档到 subs/history/{stamp}/")

    # 清理超过 7 天的归档目录
    removed = clean_old_history()
    if removed:
        print(f"已清理过期归档：{', '.join(removed)}")

    # 清理根目录里非本次的订阅文件（保留索引文件、源状态与 history 目录）
    keep = {"README.md", "index.json", "index.html", SOURCE_STATE_FILE.name}
    keep.update(r["file"] for r in records if r["file"])
    clean_previous_files(keep)

    write_index(records, list_history())

    # 更新首页项目搜索框的数据（失败不影响订阅抓取结果）
    write_projects_json()

    ok = sum(1 for r in records if r["status"] == "ok")
    print(f"\n完成：{ok}/{len(records)} 个源抓取成功")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
