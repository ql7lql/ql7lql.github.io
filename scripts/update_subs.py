#!/usr/bin/env python3
"""
每天从 free18/v2ray 的 README 中定位「Clash Meta订阅」区块，
逐个抓取链接内容，按来源单独保存为文件，并生成索引。

只使用 Python 标准库，GitHub Actions 里无需安装依赖。
"""
import base64
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

SOURCE_README = "https://api.github.com/repos/free18/v2ray/contents/README.md"
MARKER = "———★Clash Meta订阅✶———"
ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "subs"
STATE_FILE = OUT_DIR / "index.json"
TIMEOUT = 40
UA = "Mozilla/5.0 (compatible; SubUpdater/1.0; +https://github.com/ql7lql/ql7lql.github.io)"


def read_source_readme():
    """通过 GitHub API 读取源仓库 README（返回 base64）。"""
    req = urllib.request.Request(
        SOURCE_README,
        headers={"User-Agent": UA, "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        payload = json.load(resp)
    return base64.b64decode(payload["content"]).decode("utf-8", "replace")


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


def apply_today(url):
    """把 URL 里写死的日期替换成今天：20261216 / 2026/12/ 两种形式。"""
    now = datetime.datetime.now()
    url = re.sub(r"\d{4}/\d{2}/", now.strftime("%Y/%m/"), url)
    url = re.sub(r"\d{8}", now.strftime("%Y%m%d"), url)
    return url


def safe_filename(url, index):
    """根据 URL 末段生成安全文件名，加序号避免重名。"""
    tail = url.rstrip("/").split("/")[-1].split("?")[0]
    tail = re.sub(r"[^A-Za-z0-9._-]", "_", tail)[:60] or "sub"
    return f"{index:02d}_{tail}"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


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


def write_index(records):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    index = {
        "updated": now,
        "source": "https://github.com/free18/v2ray",
        "total": len(records),
        "ok": sum(1 for r in records if r["status"] == "ok"),
        "records": records,
    }
    STATE_FILE.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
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
        if path.name in ("README.md", "index.json"):
            continue
        if path.name not in keep:
            path.unlink()


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    readme = read_source_readme()
    links = extract_links(extract_block(readme))
    if not links:
        raise RuntimeError("未解析到任何订阅链接")

    records = []
    for idx, (raw_url, needs_date) in enumerate(links, start=1):
        url = apply_today(raw_url) if needs_date else raw_url
        record = {
            "index": idx,
            "source_url": raw_url,
            "fetch_url": url,
            "date_replaced": needs_date,
            "status": "failed",
            "file": None,
            "bytes": None,
            "kind": None,
            "error": None,
        }
        try:
            data, ctype = fetch(url)
            name = safe_filename(url, idx)
            (OUT_DIR / name).write_bytes(data)
            record.update(
                status="ok",
                file=name,
                bytes=len(data),
                kind=classify(data),
                content_type=ctype,
            )
            print(f"[{idx:02d}] OK    {len(data):>8} B  -> subs/{name}")
        except Exception as exc:  # noqa: BLE001 - 单个源失败不影响其它源
            record["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[{idx:02d}] FAIL  {url}  ({record['error']})")
        records.append(record)

    # 清理旧文件：保留本次成功生成的文件 + 索引文件
    keep = {"README.md", "index.json"}
    keep.update(r["file"] for r in records if r["file"])
    clean_previous_files(keep)

    write_index(records)
    ok = sum(1 for r in records if r["status"] == "ok")
    print(f"\n完成：{ok}/{len(records)} 个源抓取成功")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
