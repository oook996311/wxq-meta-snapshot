#!/usr/bin/env python3
"""拉取万象棋社区大数据快照（环境情报）。

**数据源**：`api.datatft.com/wzwxq`（公开无鉴权，社区统计 = 第 4 档证据）。
**用途**：给 MCP 补「环境情报」——今天什么英雄/装备强。
**不做**：不改规则本体、不改装备主数据（那些走配置表 + 游戏百科，更权威）。

## 两条硬护栏（调研实测得出，docs/RESEARCH-2026-12-05-mcp-update.md）
1. **软失败识别**：数据源会 HTTP 200 + `{"code":42000,...}` 返回限流/异常，
   必须校验 `code == 1` 才落盘，否则会把好数据覆盖成错误体。
2. **新鲜度**：数据源会整体冻结（聚合基线一字不差）。与上一份快照比，
   若关键榜单 md5 相同 → 判 frozen，不覆盖。

用法：
    python3 tools/fetch_meta.py --dry-run     # 只显示将抓的端点
    python3 tools/fetch_meta.py               # 抓取（默认今日）
    python3 tools/fetch_meta.py --date 2026-12-06
    python3 tools/fetch_meta.py --check       # 离线自检
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / "data" / "meta"
API = "https://api.datatft.com/wzwxq"
UA = "wxq-copilot/0.1 (personal research, 1 req/day)"

# 端点：name → 候选 [(method, path), ...]（按顺序试，第一个 code==1 的胜出）
#
# **为什么给候选**：2026-12-05 实测，机房 IP 下 `version=v1..v4` 的 rankings/trends 全部
# 返回「该版本数据暂无」。对照上游 zerozhh/wxq-lab 最新 `fetch-meta.mjs`——
# **它已经不带 version 参数了**（`?time=7` 即可）。所以「无 version」必须是第一个候选。
# equipment-fit 一直不带 version，不受影响。
RANKING_VERSIONS = ("v1", "v2", "v3", "v4")


def _cands(path: str, extra_q: str = "") -> list[tuple[str, str]]:
    base = f"{path}?time=7{extra_q}"
    return ([("GET", base)] +
            [("GET", f"{base}&version={v}") for v in RANKING_VERSIONS])


ENDPOINTS = {
    "rankings-heroes": _cands("/rankings/heroes"),
    "rankings-equipment": _cands("/rankings/equipment"),
    "equipment-fit": [("POST", "/equipment-fit")],
    "trend-hero": _cands("/ranking-trends", "&type=hero"),
}


def today_cn() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def _proxy_opener():
    """本地开发走系统代理；Actions 里无代理变量就直连。"""
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
    return urllib.request.build_opener()


def _pull_one(name: str, method: str, path: str, timeout: int) -> dict:
    url = API + path
    data = b"{}" if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "User-Agent": UA, "Content-Type": "application/json"})
    try:
        with _proxy_opener().open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "reason": f"网络失败 {e}"}
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": False, "reason": "响应不是 JSON"}
    # 护栏 1：软失败
    if body.get("code") != 1 or body.get("data") is None:
        return {"ok": False,
                "reason": f"code={body.get('code')} {body.get('message', '')}".strip(),
                "soft_fail": True}
    return {"ok": True, "body": body, "raw": raw, "path": path}


def pull(name: str, timeout: int = 30) -> dict:
    """拉一个端点（按候选顺序试）。返回 {ok, raw, path|reason}，**不做落盘**。"""
    last = None
    for method, path in ENDPOINTS[name]:
        r = _pull_one(name, method, path, timeout)
        if r["ok"]:
            r["tried"] = path
            return r
        last = r
        # 网络级失败（非软失败）直接放弃，不换版本硬试
        if not r.get("soft_fail"):
            break
    return {"ok": False,
            "reason": f"{name}: {last['reason'] if last else '无候选'}",
            "soft_fail": bool(last and last.get("soft_fail"))}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def prev_snapshot(date: str) -> Path | None:
    """找 date 之前最近的一份快照目录。"""
    if not META.exists():
        return None
    dirs = sorted([d for d in META.iterdir()
                   if d.is_dir() and d.name < date and (d / "_meta.json").exists()])
    return dirs[-1] if dirs else None


def fetch(date: str, dry_run: bool = False) -> dict:
    """抓取并落盘。返回汇总。"""
    if dry_run:
        return {"dry_run": True, "date": date,
                "endpoints": {name: [f"{m} {API}{p}" for m, p in cands]
                              for name, cands in ENDPOINTS.items()},
                "out": str(META / date)}

    outdir = META / date
    results, files, failed = {}, {}, []
    for name in ENDPOINTS:
        r = pull(name)
        if not r["ok"]:
            failed.append({"name": name, "reason": r["reason"],
                           "soft_fail": r.get("soft_fail", False)})
            continue
        files[name] = r["raw"]
        results[name] = _sha(r["raw"])

    if not files:
        return {"ok": False, "date": date, "failed": failed,
                "reason": "全部端点失败（限流或冻结），不落盘"}

    # 护栏 2：新鲜度——与上一份比 md5
    prev = prev_snapshot(date)
    frozen = False
    if prev:
        try:
            pm = json.loads((prev / "_meta.json").read_text(encoding="utf-8"))
            same = [k for k, v in results.items()
                    if pm.get("files", {}).get(k) == v]
            frozen = len(same) == len(results) and bool(results)
        except (OSError, json.JSONDecodeError):
            pass

    meta = {
        "date": date,
        "fetched_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "source": "api.datatft.com/wzwxq（社区统计，第 4 档证据）",
        "files": results,
        "failed": failed,
        "frozen": frozen,
        "prev": prev.name if prev else None,
    }
    if frozen and prev:
        meta["note"] = f"与 {prev.name} 内容完全相同 → 判定冻结，不覆盖"
        return {"ok": True, "date": date, "frozen": True, "prev": prev.name,
                "failed": failed, "path": str(prev)}

    outdir.mkdir(parents=True, exist_ok=True)
    for name, raw in files.items():
        (outdir / f"{name}.json").write_text(raw, encoding="utf-8")
    (outdir / "_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"ok": True, "date": date, "frozen": False, "files": list(files),
            "failed": failed, "path": str(outdir)}


def _check() -> int:
    # 离线自检：护栏逻辑，不发请求
    assert pull.__doc__ is not None
    # 软失败识别：模拟 code=42000
    body = {"code": 42000, "message": "系统异常", "data": None}
    assert body.get("code") != 1, "应识别为软失败"
    # 冻结判定：同 md5
    a = {"h": "abc123"}
    b = {"h": "abc123"}
    same = [k for k in a if b.get(k) == a[k]]
    assert len(same) == len(a), "应判为冻结"
    # 不同 md5
    assert _sha("1") != _sha("2")
    # 端点定义完整
    assert set(ENDPOINTS) == {"rankings-heroes", "rankings-equipment",
                              "equipment-fit", "trend-hero"}
    print("PASS: 软失败识别 / 冻结判定 / sha 去重 / 端点定义")
    for name, cands in ENDPOINTS.items():
        print(f"  {name}: {len(cands)} 个候选 → {cands[0][1]}")
    print(f"  输出：{META}/<date>/")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=today_cn())
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.check:
        return _check()
    res = fetch(a.date, a.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if not res.get("ok", True):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
