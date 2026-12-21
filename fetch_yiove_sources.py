#!/usr/bin/env python3
"""
Yiove 书源仓库自动化检索脚本
根据 config.json 中的关键词配置，逐个查询 https://shuyuan-api.yiove.com/shuyuan/search，
按策略（默认：latest_valid 最新且有效，亦支持 hybrid_valid 混合 / max_views_valid / first_valid）
筛选并导出导入 URL 列表、Markdown 报告，以及可选的合并后 Legado 单文件书源 JSON。
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

API_BASE = "https://shuyuan-api.yiove.com"
WEB_BASE = "https://shuyuan.yiove.com"
TZ_CN = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": f"{WEB_BASE}/",
}


def format_timestamp(ts: float | int | None) -> str:
    if not ts:
        return "-"
    # 兼容毫秒与秒级时间戳
    val = float(ts) / 1000.0 if float(ts) > 9_999_999_999 else float(ts)
    return datetime.fromtimestamp(val, tz=TZ_CN).strftime("%Y-%m-%d %H:%M")


def http_get_json(url: str, timeout_sec: int = 15, retries: int = 3) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_err = exc
            if attempt < retries:
                if exc.code == 429:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        wait_sec = float(retry_after) if retry_after else 3.0 * (attempt + 1)
                    except ValueError:
                        wait_sec = 3.0 * (attempt + 1)
                    time.sleep(min(max(wait_sec, 2.0), 15.0))
                else:
                    time.sleep(1.0 * (attempt + 1))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"请求失败 ({url}): {last_err}")


def search_yiove(
    keyword: str,
    search_type: str,
    scan_limit: int,
    page_size: int,
    timeout_sec: int,
    retries: int,
    delay_sec: float,
) -> tuple[list[dict[str, Any]], int]:
    """分页拉取 Yiove 搜索结果，最多拉取 scan_limit 条。"""
    collected: list[dict[str, Any]] = []
    total = 0
    page = 1

    while len(collected) < scan_limit:
        params = urllib.parse.urlencode(
            {
                "search_key": keyword,
                "search_type": search_type,
                "page": page,
                "page_size": page_size,
            }
        )
        url = f"{API_BASE}/shuyuan/search?{params}"
        data = http_get_json(url, timeout_sec=timeout_sec, retries=retries)
        items = data.get("items") or []
        total = int(data.get("total") or 0)
        pages = int(data.get("pages") or 1)

        if not items:
            break

        collected.extend(items)
        if page >= pages:
            break

        page += 1
        if delay_sec > 0:
            time.sleep(delay_sec)

    return collected[:scan_limit], total


def is_excluded(item: dict[str, Any], exclude_keywords: list[str]) -> bool:
    if not exclude_keywords:
        return False
    haystack = f"{item.get('name') or ''} {item.get('description') or ''}".lower()
    return any(ex.lower() in haystack for ex in exclude_keywords if ex)


def normalize_site_url(url: str | None) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        return urllib.parse.urlunsplit(
            (parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.query, "")
        )
    return raw.rstrip("/").lower()


def select_items(
    items: list[dict[str, Any]],
    strategy: str,
    top_n: int,
    only_valid: bool,
    exclude_keywords: list[str],
    min_views: int = 0,
    latest_n: int | None = None,
    views_n: int | None = None,
    unique_by_url: bool = True,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for item in items:
        if only_valid and "is_valid" in item and not item.get("is_valid"):
            continue
        if min_views > 0 and int(item.get("view_total") or 0) < min_views:
            continue
        if is_excluded(item, exclude_keywords):
            continue
        filtered.append(item)

    def dedup_key(item: dict[str, Any]) -> str:
        if unique_by_url:
            norm = normalize_site_url(item.get("url"))
            if norm:
                return f"url:{norm}"
        return f"id:{item['id']}"

    def take_unique(candidates: list[dict[str, Any]], limit: int, seen_keys: set[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in candidates:
            if len(out) >= limit:
                break
            key = dedup_key(item)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            out.append(item)
        return out

    if strategy == "latest_valid":
        filtered.sort(
            key=lambda x: (float(x.get("create_time") or 0), int(x.get("view_total") or 0)),
            reverse=True,
        )
        return take_unique(filtered, top_n, set())
    if strategy == "max_views_valid":
        filtered.sort(
            key=lambda x: (int(x.get("view_total") or 0), float(x.get("create_time") or 0)),
            reverse=True,
        )
        return take_unique(filtered, top_n, set())
    if strategy == "hybrid_valid":
        # 混合策略：优先取最新 latest_n 条 + 最高浏览 views_n 条（按 id/url 去重）
        if latest_n is None and views_n is None:
            l_count = math.ceil(top_n / 2)
            v_count = max(0, top_n - l_count)
        else:
            l_count = max(0, int(latest_n or 0))
            v_count = max(0, int(views_n or 0))

        by_latest = sorted(
            filtered,
            key=lambda x: (float(x.get("create_time") or 0), int(x.get("view_total") or 0)),
            reverse=True,
        )
        by_views = sorted(
            filtered,
            key=lambda x: (int(x.get("view_total") or 0), float(x.get("create_time") or 0)),
            reverse=True,
        )

        seen_keys: set[str] = set()
        picked = take_unique(by_latest, l_count, seen_keys)
        picked.extend(take_unique(by_views, v_count, seen_keys))
        return picked
    if strategy == "first_valid":
        return take_unique(filtered, top_n, set())

    raise ValueError(
        f"不支持的策略: {strategy}（可选: latest_valid / hybrid_valid / max_views_valid / first_valid）"
    )


def build_links(item_id: str, search_type: str) -> tuple[str, str]:
    if search_type == "book-source-collections":
        return (
            f"{API_BASE}/import/book-source-collection/{item_id}",
            f"{WEB_BASE}/book-source-collection/{item_id}",
        )
    return (
        f"{API_BASE}/import/book-source/{item_id}",
        f"{WEB_BASE}/book-source/{item_id}",
    )


def merge_legado_sources(
    unique_records: list[dict[str, Any]],
    group_name: str,
    timeout_sec: int,
    retries: int,
    concurrency: int = 2,
    delay_sec: float = 0.5,
    replace_group: bool = True,
) -> list[dict[str, Any]]:
    """并发拉取每个选中直链的实际书源 JSON，按原顺序去重合并成一个可直接导入 Legado 的数组。"""
    total = len(unique_records)

    def fetch_one(idx_rec: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any], Any, Exception | None]:
        idx, rec = idx_rec
        try:
            payload = http_get_json(rec["import_url"], timeout_sec=timeout_sec, retries=retries)
            print(f"  [合并 {idx}/{total}] 完成: {rec['name']}")
            if delay_sec > 0:
                time.sleep(delay_sec)
            return idx, rec, payload, None
        except Exception as exc:
            print(f"  [合并 {idx}/{total}] 失败({rec['name']}): {exc}")
            return idx, rec, None, exc

    results: list[tuple[int, dict[str, Any], Any, Exception | None]] = []
    workers = max(1, min(concurrency, total))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(fetch_one, enumerate(unique_records, start=1)))

    merged: list[dict[str, Any]] = []
    seen_source_urls: set[str] = set()
    for _, rec, payload, err in results:
        if err is not None or payload is None:
            continue
        entries = payload if isinstance(payload, list) else [payload]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            source_url = normalize_site_url(entry.get("bookSourceUrl"))
            dedup_key = source_url or f"{entry.get('bookSourceName', '')}::{rec['import_url']}"
            if dedup_key in seen_source_urls:
                continue
            seen_source_urls.add(dedup_key)

            if group_name:
                if replace_group:
                    entry["bookSourceGroup"] = group_name
                else:
                    old_group = str(entry.get("bookSourceGroup") or "").strip()
                    groups = [g.strip() for g in old_group.split(",") if g.strip()] if old_group else []
                    if group_name not in groups:
                        groups.insert(0, group_name)
                    entry["bookSourceGroup"] = ",".join(groups)

            merged.append(entry)

    return merged


def write_outputs(
    out_dir: Path,
    per_keyword_results: list[dict[str, Any]],
    unique_records: list[dict[str, Any]],
    merged_sources: list[dict[str, Any]] | None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S")

    # 1. 纯 URL 列表
    urls_path = out_dir / "urls.txt"
    urls_path.write_text(
        "\n".join(rec["import_url"] for rec in unique_records) + ("\n" if unique_records else ""),
        encoding="utf-8",
        newline="\n",
    )

    # 2. 结构化元数据 JSON
    meta_path = out_dir / "sources_result.json"
    meta_path.write_text(
        json.dumps(
            {
                "generated_at": now_str,
                "unique_count": len(unique_records),
                "unique_urls": [rec["import_url"] for rec in unique_records],
                "keywords": per_keyword_results,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    # 3. Markdown 详细报告
    lines: list[str] = [
        "# Yiove 自动化书源检索结果",
        "",
        f"- **生成时间**：{now_str}",
        f"- **关键词数量**：{len(per_keyword_results)}",
        f"- **去重后导入直链数**：{len(unique_records)}",
    ]
    if merged_sources is not None:
        lines.append(f"- **合并单文件书源数**：{len(merged_sources)}（`merged_legado.json`）")
    lines.extend(["", "## 一、去重后的导入 URL 汇总", "", "```text"])
    lines.extend(rec["import_url"] for rec in unique_records)
    lines.extend(["```", "", "## 二、按关键词检索明细", ""])

    for group in per_keyword_results:
        lines.append(
            f"### 关键词：`{group['keyword']}`"
            f"（站内共 {group['total_found']} 条，策略 `{group['strategy']}`，取前 {group['top_n']} 条）"
        )
        lines.append("")
        items = group["selected"]
        if not items:
            lines.append("> 未匹配到符合条件的有效书源。")
            lines.append("")
            continue

        lines.append("| 排名 | 书源名 | 原站地址 | 浏览量 | 更新时间 | 导入直链 |")
        lines.append("| :---: | :--- | :--- | :---: | :---: | :--- |")
        for i, rec in enumerate(items, start=1):
            name = str(rec["name"]).replace("|", "\\|")
            site_url = str(rec.get("site_url") or "-").replace("|", "\\|")
            lines.append(
                f"| {i} | [{name}]({rec['web_url']}) | `{site_url}` | {rec['view_total']} | {rec['updated_at']} | `{rec['import_url']}` |"
            )
        lines.append("")

    report_path = out_dir / "sources_report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")

    # 4. 可选：合并后的单文件 Legado JSON
    if merged_sources is not None:
        merged_path = out_dir / "merged_legado.json"
        merged_path.write_text(
            json.dumps(merged_sources, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )


def normalize_query(entry: str | dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    if isinstance(entry, str):
        entry = {"keyword": entry}
    keyword = str(entry.get("keyword") or "").strip()
    if not keyword:
        raise ValueError(f"关键词配置项缺少 keyword: {entry}")
    raw_latest_n = entry.get("latest_n", defaults.get("latest_n"))
    raw_views_n = entry.get("views_n", defaults.get("views_n"))
    return {
        "keyword": keyword,
        "search_type": entry.get("search_type", defaults.get("search_type", "book-sources")),
        "strategy": entry.get("strategy", defaults.get("strategy", "latest_valid")),
        "top_n": int(entry.get("top_n", defaults.get("top_n", 3))),
        "latest_n": int(raw_latest_n) if raw_latest_n is not None else None,
        "views_n": int(raw_views_n) if raw_views_n is not None else None,
        "min_views": int(entry.get("min_views", defaults.get("min_views", 0))),
        "unique_by_url": bool(entry.get("unique_by_url", defaults.get("unique_by_url", True))),
        "scan_limit": int(entry.get("scan_limit", defaults.get("scan_limit", 100))),
        "only_valid": bool(entry.get("only_valid", defaults.get("only_valid", True))),
        "exclude_keywords": list(
            entry.get("exclude_keywords", defaults.get("exclude_keywords", []))
        ),
    }


def main() -> int:
    # 避免 Windows 控制台 GBK 编码输出 emoji 报错，并开启行缓冲实时输出进度
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    parser = argparse.ArgumentParser(description="按配置关键词从 Yiove 书源仓库自动筛选并导出 Legado 导入直链")
    parser.add_argument(
        "-c",
        "--config",
        default="config.json",
        help="配置文件路径（默认: config.json）",
    )
    parser.add_argument(
        "--no-merge",
        action="store_true",
        help="跳过合并生成 merged_legado.json（仅输出 URL 列表与报告）",
    )
    args = parser.parse_args()

    config_path = Path(args.config).resolve()
    if not config_path.exists():
        print(
            f"错误：找不到配置文件 {config_path}\n"
            f"请先复制 config.sample.json 为 config.json 并按需修改关键词配置。",
            file=sys.stderr,
        )
        return 1

    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    defaults = cfg.get("defaults") or {}
    req_cfg = cfg.get("request") or {}
    out_cfg = cfg.get("output") or {}
    raw_keywords = cfg.get("keywords") or []

    page_size = int(req_cfg.get("page_size", 100))
    concurrency = int(req_cfg.get("concurrency", 2))
    timeout_sec = int(req_cfg.get("timeout_sec", 15))
    delay_sec = float(req_cfg.get("delay_sec", 0.5))
    retries = int(req_cfg.get("retries", 3))

    out_dir = Path(out_cfg.get("dir", "output"))
    if not out_dir.is_absolute():
        out_dir = config_path.parent / out_dir

    export_merged = bool(out_cfg.get("export_merged_json", True)) and not args.no_merge
    merged_group_name = str(out_cfg.get("merged_group_name") or "").strip()
    replace_group = bool(out_cfg.get("replace_group", True))

    per_keyword_results: list[dict[str, Any]] = []
    unique_records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    print(f"开始按配置检索，共 {len(raw_keywords)} 个关键词...\n")

    for raw_entry in raw_keywords:
        q = normalize_query(raw_entry, defaults)
        kw = q["keyword"]
        print(
            f"[搜索] {kw} (type={q['search_type']}, strategy={q['strategy']}, "
            f"top_n={q['top_n']}, scan_limit={q['scan_limit']})"
        )
        try:
            items, total = search_yiove(
                keyword=kw,
                search_type=q["search_type"],
                scan_limit=q["scan_limit"],
                page_size=page_size,
                timeout_sec=timeout_sec,
                retries=retries,
                delay_sec=delay_sec,
            )
            chosen = select_items(
                items=items,
                strategy=q["strategy"],
                top_n=q["top_n"],
                only_valid=q["only_valid"],
                exclude_keywords=q["exclude_keywords"],
                min_views=q["min_views"],
                latest_n=q["latest_n"],
                views_n=q["views_n"],
                unique_by_url=q["unique_by_url"],
            )
        except Exception as exc:
            print(f"  ! 搜索失败: {exc}")
            per_keyword_results.append(
                {
                    "keyword": kw,
                    "search_type": q["search_type"],
                    "strategy": q["strategy"],
                    "top_n": q["top_n"],
                    "total_found": 0,
                    "error": str(exc),
                    "selected": [],
                }
            )
            continue

        selected_records: list[dict[str, Any]] = []
        for item in chosen:
            item_id = str(item["id"])
            import_url, web_url = build_links(item_id, q["search_type"])
            rec = {
                "id": item_id,
                "keyword": kw,
                "search_type": q["search_type"],
                "name": item.get("name") or "",
                "site_url": item.get("url") or "",
                "description": item.get("description") or "",
                "is_valid": item.get("is_valid", True),
                "view_total": int(item.get("view_total") or 0),
                "updated_at": format_timestamp(item.get("create_time")),
                "import_url": import_url,
                "web_url": web_url,
            }
            selected_records.append(rec)
            print(f"  + [{rec['updated_at']} | {rec['view_total']} views] {rec['name']} -> {rec['import_url']}")

            if item_id not in seen_ids:
                seen_ids.add(item_id)
                unique_records.append(rec)

        per_keyword_results.append(
            {
                "keyword": kw,
                "search_type": q["search_type"],
                "strategy": q["strategy"],
                "top_n": q["top_n"],
                "total_found": total,
                "selected": selected_records,
            }
        )

        if delay_sec > 0:
            time.sleep(delay_sec)

    merged_sources: list[dict[str, Any]] | None = None
    if export_merged and unique_records:
        print(f"\n正在并发拉取并合并 {len(unique_records)} 条直链到 merged_legado.json ...")
        merged_sources = merge_legado_sources(
            unique_records=unique_records,
            group_name=merged_group_name,
            timeout_sec=timeout_sec,
            retries=retries,
            concurrency=concurrency,
            delay_sec=delay_sec,
            replace_group=replace_group,
        )

    write_outputs(out_dir, per_keyword_results, unique_records, merged_sources)

    print("\n全部完成！输出文件：")
    print(f"  - URL 列表: {out_dir / 'urls.txt'}")
    print(f"  - 详细报告: {out_dir / 'sources_report.md'}")
    print(f"  - 元数据  : {out_dir / 'sources_result.json'}")
    if merged_sources is not None:
        print(f"  - 合并书源: {out_dir / 'merged_legado.json'} (共 {len(merged_sources)} 条去重书源)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
