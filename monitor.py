#!/usr/bin/env python3
"""
Supreme Japan リストック通知モニター（標準ライブラリのみ / pip install不要）

使い方:
  python3 monitor.py --demo
  python3 monitor.py --config config.json
  python3 monitor.py --config config.json --state state.json --once   # GitHub Actions 向け
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def now_jst_str() -> str:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    return datetime.datetime.now(jst).strftime("%Y-%m-%d %H:%M:%S JST")


def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    # 環境変数（GitHub Secrets等）が設定されていれば優先する
    webhooks = cfg.setdefault("webhooks", {})
    env_discord = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    env_slack = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if env_discord:
        webhooks["discord"] = env_discord
    if env_slack:
        webhooks["slack"] = env_slack
    return cfg


def load_state(path: str) -> Optional[Dict[str, Dict[str, Any]]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as exc:
        print(f"[{now_jst_str()}] state読み込みエラー（初期化して続行）: {exc}", file=sys.stderr)
    return None


def save_state(path: str, snapshot: Dict[str, Dict[str, Any]]) -> None:
    if not path:
        return
    # 容量削減のため差分判定に必要な最小項目のみ保存
    slim = {
        vid: {
            "available": bool(item.get("available", False)),
            "price_jpy": int(item.get("price_jpy", 0)),
        }
        for vid, item in snapshot.items()
    }
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(slim, f, ensure_ascii=False)


def fetch_products(store_url: str, collection: str, timeout: int = 15) -> List[Dict[str, Any]]:
    base = store_url.rstrip("/")
    url = f"{base}/collections/{collection}/products.json?limit=250"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data.get("products", [])


def normalize_variants(products: List[Dict[str, Any]], store_url: str) -> Dict[str, Dict[str, Any]]:
    base = store_url.rstrip("/")
    snapshot: Dict[str, Dict[str, Any]] = {}
    for p in products:
        title = str(p.get("title", "")).strip()
        category = str(p.get("product_type", "") or "ALL").strip()
        handle = str(p.get("handle", "")).strip()
        url = f"{base}/products/{handle}" if handle else base
        images = p.get("images") or []
        image_url = images[0].get("src", "") if images else ""

        for v in p.get("variants") or []:
            vid = str(v.get("id"))
            raw_price = v.get("price", 0)
            try:
                price_jpy = int(float(raw_price))
            except (TypeError, ValueError):
                price_jpy = 0

            opt_title = str(v.get("title", "")).strip()
            snapshot[vid] = {
                "variant_id": vid,
                "title": title,
                "option": opt_title,
                "category": category,
                "price_jpy": price_jpy,
                "available": bool(v.get("available", False)),
                "url": url,
                "image_url": image_url,
            }
    return snapshot


def matches_rules(item: Dict[str, Any], rules: List[Dict[str, Any]]) -> List[str]:
    if not rules:
        return ["(全件監視)"]
    text = f"{item['title']} {item['option']}".lower()
    matched: List[str] = []
    for r in rules:
        if not r.get("enabled", True):
            continue
        cat = str(r.get("category", "ALL"))
        if cat != "ALL" and cat.lower() not in item["category"].lower():
            continue
        max_price = r.get("max_price_jpy")
        if max_price is not None and item["price_jpy"] > int(max_price):
            continue
        keywords = [str(k).lower() for k in r.get("keywords", []) if str(k).strip()]
        if keywords and not any(k in text for k in keywords):
            continue
        excludes = [str(k).lower() for k in r.get("exclude_keywords", []) if str(k).strip()]
        if any(ex in text for ex in excludes):
            continue
        sizes = [str(s).lower() for s in r.get("sizes", []) if str(s).strip()]
        if sizes and not any(s in item["option"].lower() for s in sizes):
            continue
        matched.append(str(r.get("name", "Rule")))
    return matched


def post_json(url: str, payload: Dict[str, Any], timeout: int = 10) -> None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "SupremeRestockMonitor/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout):
        pass


def send_notifications(
    event_type: str,
    item: Dict[str, Any],
    matched_rules: List[str],
    config: Dict[str, Any],
) -> None:
    title_line = f"[{event_type}] {item['title']} ({item['option']})"
    price_line = f"¥{item['price_jpy']:,}"
    rules_line = ", ".join(matched_rules)

    print(f"[{now_jst_str()}] {title_line} | {price_line} | 一致: {rules_line}")
    print(f"  URL: {item['url']}")
    if config.get("desktop_bell", True) and not os.environ.get("GITHUB_ACTIONS"):
        sys.stdout.write("\a")
        sys.stdout.flush()

    webhooks = config.get("webhooks") or {}
    discord_url = str(webhooks.get("discord", "")).strip()
    if discord_url:
        color = 0xDA291C if event_type == "RESTOCK" else 0x111111
        embed: Dict[str, Any] = {
            "title": title_line,
            "url": item["url"],
            "color": color,
            "fields": [
                {"name": "価格", "value": price_line, "inline": True},
                {"name": "カテゴリ", "value": item["category"], "inline": True},
                {"name": "一致ルール", "value": rules_line, "inline": False},
            ],
            "footer": {"text": f"Supreme Restock Monitor • {now_jst_str()}"},
        }
        if item.get("image_url"):
            embed["thumbnail"] = {"url": item["image_url"]}
        try:
            post_json(discord_url, {"embeds": [embed]})
        except Exception as exc:
            print(f"  [WARN] Discord通知に失敗: {exc}", file=sys.stderr)

    slack_url = str(webhooks.get("slack", "")).strip()
    if slack_url:
        text = (
            f"*{title_line}*\n"
            f"価格: {price_line} | カテゴリ: {item['category']}\n"
            f"一致ルール: {rules_line}\n"
            f"<{item['url']}|商品ページを開く>"
        )
        try:
            post_json(slack_url, {"text": text})
        except Exception as exc:
            print(f"  [WARN] Slack通知に失敗: {exc}", file=sys.stderr)


def detect_changes(
    prev: Dict[str, Dict[str, Any]],
    curr: Dict[str, Dict[str, Any]],
) -> List[Tuple[str, Dict[str, Any]]]:
    events: List[Tuple[str, Dict[str, Any]]] = []
    for vid, item in curr.items():
        if not item["available"]:
            continue
        if vid not in prev:
            events.append(("NEW", item))
        elif not bool(prev[vid].get("available", False)):
            events.append(("RESTOCK", item))
    return events


def run_demo(config: Dict[str, Any]) -> None:
    print(f"[{now_jst_str()}] デモモードを実行します...")
    store_url = config.get("store_url", "https://jp.supreme.com")
    prev_raw = [
        {
            "id": 1,
            "title": "Satin Appliqué Zip Up Hooded Sweatshirt",
            "product_type": "Sweatshirts",
            "handle": "satin-applique-zip-up-hooded-sweatshirt",
            "variants": [
                {"id": 1001, "title": "Heather Grey / Medium", "price": "30800", "available": False},
                {"id": 1002, "title": "Black / Large", "price": "30800", "available": True},
            ],
        },
        {
            "id": 2,
            "title": "Satin Appliqué Sweatpant",
            "product_type": "Pants",
            "handle": "satin-applique-sweatpant",
            "variants": [
                {"id": 2001, "title": "Black / Medium", "price": "28600", "available": False},
            ],
        },
    ]
    curr_raw = [
        {
            "id": 1,
            "title": "Satin Appliqué Zip Up Hooded Sweatshirt",
            "product_type": "Sweatshirts",
            "handle": "satin-applique-zip-up-hooded-sweatshirt",
            "variants": [
                {"id": 1001, "title": "Heather Grey / Medium", "price": "30800", "available": True},
                {"id": 1002, "title": "Black / Large", "price": "30800", "available": True},
            ],
        },
        {
            "id": 2,
            "title": "Satin Appliqué Sweatpant",
            "product_type": "Pants",
            "handle": "satin-applique-sweatpant",
            "variants": [
                {"id": 2001, "title": "Black / Medium", "price": "28600", "available": True},
            ],
        },
    ]
    prev_snap = normalize_variants(prev_raw, store_url)
    curr_snap = normalize_variants(curr_raw, store_url)
    events = detect_changes(prev_snap, curr_snap)
    rules = config.get("rules", [])
    notified = 0
    for ev_type, item in events:
        matched = matches_rules(item, rules)
        if matched:
            send_notifications(ev_type, item, matched, config)
            notified += 1
    print(f"[{now_jst_str()}] デモ完了: 検出 {len(events)} 件 / ルール一致 {notified} 件")


def main() -> None:
    parser = argparse.ArgumentParser(description="Supreme Japan リストック通知モニター")
    parser.add_argument("--config", default="config.json", help="設定ファイルのパス")
    parser.add_argument("--state", default="", help="前回在庫スナップショットを保存するJSONパス（GitHub Actions用）")
    parser.add_argument("--once", action="store_true", help="1回だけ取得して終了")
    parser.add_argument("--demo", action="store_true", help="デモデータで動作確認")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.demo:
        run_demo(config)
        return

    store_url = config.get("store_url", "https://jp.supreme.com")
    collections = config.get("collections") or ["all"]
    interval = max(10, int(config.get("interval_seconds", 30)))
    rules = config.get("rules", [])

    print(f"[{now_jst_str()}] 監視開始: {store_url} (collections={collections}, interval={interval}s)")
    prev_snapshot = load_state(args.state)
    backoff = interval

    while True:
        try:
            merged_products: List[Dict[str, Any]] = []
            for col in collections:
                merged_products.extend(fetch_products(store_url, col))
            curr_snapshot = normalize_variants(merged_products, store_url)

            if prev_snapshot is None:
                in_stock = sum(1 for v in curr_snapshot.values() if v["available"])
                print(f"[{now_jst_str()}] 初期スナップショット保存: 全 {len(curr_snapshot)} バリアント（在庫あり {in_stock}）")
            else:
                events = detect_changes(prev_snapshot, curr_snapshot)
                notified = 0
                for ev_type, item in events:
                    matched = matches_rules(item, rules)
                    if matched:
                        send_notifications(ev_type, item, matched, config)
                        notified += 1
                print(f"[{now_jst_str()}] チェック完了: 変更 {len(events)} 件 / 通知 {notified} 件")

            prev_snapshot = curr_snapshot
            if args.state:
                save_state(args.state, curr_snapshot)
            backoff = interval
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504):
                backoff = min(backoff * 2, 300)
                print(f"[{now_jst_str()}] HTTP {exc.code} — {backoff}秒待機して再試行します", file=sys.stderr)
            else:
                print(f"[{now_jst_str()}] HTTPエラー: {exc}", file=sys.stderr)
        except Exception as exc:
            print(f"[{now_jst_str()}] 取得エラー: {exc}", file=sys.stderr)

        if args.once:
            break
        sleep_time = backoff + random.uniform(0.5, 3.0)
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()