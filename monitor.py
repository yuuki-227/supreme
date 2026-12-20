#!/usr/bin/env python3
"""
Supreme Japan リストック通知モニター（SupremeCommunity 対応 / drops.json 自動更新）
Python 3.9+ 標準ライブラリのみ / 追加インストール不要

監視元:
  - デフォルト: SupremeCommunity (https://www.supremecommunity.com/restocks/jpn/)
    ※ jp.supreme.com が GitHub Actions で 403 になるため、公開リストック速報ページから取得
  - オプション: Shopify 形式 (config.json で "source": "shopify" を指定した場合)

使い方:
  python3 monitor.py --demo
  python3 monitor.py --config config.json --state state.json --drops drops.json --once
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import html as html_lib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
SC_BASE = "https://www.supremecommunity.com"
SC_RESTOCKS_JPN = f"{SC_BASE}/restocks/jpn/"
SC_DROPLISTS = f"{SC_BASE}/droplists/"


def now_jst() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9)))


def now_jst_str() -> str:
    return now_jst().strftime("%Y-%m-%d %H:%M:%S JST")


def latest_saturday_label(dt: datetime.datetime) -> str:
    days_since_sat = (dt.weekday() - 5) % 7
    sat = dt - datetime.timedelta(days=days_since_sat)
    return f"{sat.month}月{sat.day}日（土）"


def current_season_label(dt: datetime.datetime) -> str:
    if dt.month >= 8 or dt.month <= 1:
        year = dt.year if dt.month >= 8 else dt.year - 1
        return f"FALL/WINTER {year}"
    return f"SPRING/SUMMER {dt.year}"


def abs_url(src: str, base: str = SC_BASE) -> str:
    s = (src or "").strip()
    if not s or s.startswith("data:"):
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("http://") or s.startswith("https://"):
        return s
    return urllib.parse.urljoin(base, s)


def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    webhooks = cfg.setdefault("webhooks", {})
    env_discord = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    env_slack = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if env_discord:
        webhooks["discord"] = env_discord
    if env_slack:
        webhooks["slack"] = env_slack
    return cfg


def load_state(path: str) -> Optional[Dict[str, Any]]:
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


def save_state(path: str, state_data: Dict[str, Any]) -> None:
    if not path:
        return
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state_data, f, ensure_ascii=False)


def http_get_text(url: str, timeout: int = 20, accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8") -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


# ---------------------------------------------------------------------------
# SupremeCommunity HTML パーサー（柔軟な構造対応）
# ---------------------------------------------------------------------------
class _CardBlockParser(HTMLParser):
    """<a> や <div> / <tr> 等のブロックから画像・テキスト・リンクを抽出する補助パーサー"""

    def __init__(self) -> None:
        super().__init__()
        self.images: List[Tuple[str, str]] = []  # (src, alt)
        self.texts: List[str] = []
        self.links: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag == "img":
            src = ad.get("data-src") or ad.get("data-original") or ad.get("src") or ""
            alt = ad.get("alt") or ""
            if src:
                self.images.append((src, alt))
        elif tag == "a":
            href = ad.get("href") or ""
            if href:
                self.links.append(href)

    def handle_data(self, data: str) -> None:
        t = re.sub(r"\s+", " ", data).strip()
        if t:
            self.texts.append(t)


def _strip_tags(fragment: str) -> str:
    txt = re.sub(r"<script[\s\S]*?</script>", " ", fragment, flags=re.IGNORECASE)
    txt = re.sub(r"<style[\s\S]*?</style>", " ", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_price_jpy(text: str) -> int:
    # 例: "28600.0", "¥28,600", "28,600"
    m = re.search(r"(\d{3,7}(?:,\d{3})*(?:\.\d+)?)", text)
    if not m:
        return 0
    raw = m.group(1).replace(",", "")
    try:
        return int(float(raw))
    except ValueError:
        return 0


def _split_color_size(detail: str) -> Tuple[str, str]:
    # 例: "Black Medium 28600.0" -> ("Black", "Medium")
    cleaned = re.sub(r"¥?\d{3,7}(?:,\d{3})*(?:\.\d+)?", "", detail).strip()
    size_pat = r"\b(XXLarge|XLarge|XXL|XL|Large|Medium|Small|L|M|S|OS|One Size|S/M|L/XL|M/L|\d+(?:\.\d+)?)\b"
    m = re.search(size_pat, cleaned, flags=re.IGNORECASE)
    if m:
        size = m.group(1)
        color = (cleaned[:m.start()] + " " + cleaned[m.end():]).strip(" -/,")
        return color, size
    return cleaned, "OS"


def _guess_category(title: str) -> str:
    tl = title.lower()
    if any(k in tl for k in ["jacket", "puffer", "coat", "parka", "fleece", "vest", "anorak"]):
        return "Jackets"
    if any(k in tl for k in ["sweatshirt", "hoodie", "hooded", "crewneck", "pullover"]):
        return "Sweatshirts"
    if any(k in tl for k in ["pant", "jean", "short", "trouser", "sweatpant"]):
        return "Pants"
    if any(k in tl for k in ["tee", "t-shirt"]):
        return "T-Shirts"
    if any(k in tl for k in ["shirt", "polo", "jersey", "sweater", "top", "knit"]):
        return "Tops-Sweaters"
    if any(k in tl for k in ["cap", "beanie", "hat", "balaclava", "new era", "6-panel", "camp"]):
        return "Hats"
    if any(k in tl for k in ["bag", "backpack", "tote", "duffle"]):
        return "Bags"
    return "Accessories"


def parse_sc_restocks(page_html: str) -> List[Dict[str, Any]]:
    """
    SupremeCommunity /restocks/jpn/ のHTMLから再入荷リストを抽出。
    実際のサイト構造の変化に強いよう、時刻パターン (HH:MM:SS) を持つブロック単位で解析する。
    """
    results: List[Dict[str, Any]] = []
    seen_keys = set()

    # HTML を <img> や時刻付きのまとまりで走査するため、まずブロック候補を抽出
    blocks = re.split(r"(?=<(?:div|tr|li|article)[^>]*class=\"[^\"]*(?:restock|card|row|item)[^\"]*\")", page_html, flags=re.IGNORECASE)
    if len(blocks) < 3:
        # クラス名が変わっている場合は <a> タグや時刻境界で分割
        blocks = re.split(r"(?=\b\d{2}:\d{2}:\d{2}\b)", page_html)

    for blk in blocks:
        tm = re.search(r"\b(\d{2}:\d{2}:\d{2})\b", _strip_tags(blk))
        if not tm:
            continue
        text = _strip_tags(blk)
        # 価格っぽい数値（日本円なら 1000〜2000000 の範囲）が無いブロックはヘッダー/ナビ等としてスキップ
        price_m = re.search(r"\b(\d{4,7}(?:\.\d+)?)\b", text.replace(",", ""))
        if not price_m:
            continue
        price_jpy = int(float(price_m.group(1)))
        if price_jpy < 1000 or price_jpy > 3000000:
            continue

        parser = _CardBlockParser()
        try:
            parser.feed(blk)
        except Exception:
            pass

        image_url = ""
        title = ""
        for src, alt in parser.images:
            if any(skip in src.lower() for skip in ["logo", "icon", "avatar", "banner", "favicon", "badge"]):
                continue
            image_url = abs_url(src)
            if alt and len(alt.strip()) >= 3:
                title = alt.strip()
            break

        # テキストから時刻・"just now"・価格を除去して商品名・カラー・サイズを復元
        clean_texts = [t for t in parser.texts if not re.match(r"^\d{2}:\d{2}:\d{2}$", t)]
        clean_texts = [t for t in clean_texts if t.lower() not in ("just now", "restock", "restocks", "jpn", "eu", "us", "uk", "kr")]
        if not clean_texts:
            continue

        if not title:
            # いちばん商品名らしい長い行を先頭付近から採用
            for t in clean_texts:
                if not re.match(r"^[\d.,¥\s]+$", t) and len(t) >= 4:
                    title = t
                    break
        if not title or len(title) > 120:
            continue

        # 商品名以外の行からカラー・サイズを推定
        detail_candidates = [t for t in clean_texts if t != title and "ago" not in t.lower()]
        detail_str = " ".join(detail_candidates[:3])
        color, size = _split_color_size(detail_str)

        time_str = tm.group(1)
        ago = "just now" if "just now" in text.lower() else time_str
        key_raw = f"{time_str}|{title}|{color}|{size}|{price_jpy}"
        ev_id = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:12]
        if ev_id in seen_keys:
            continue
        seen_keys.add(ev_id)

        item_url = SC_RESTOCKS_JPN
        for href in parser.links:
            if "/season/" in href or "/item/" in href:
                item_url = abs_url(href)
                break

        results.append(
            {
                "variant_id": f"sc-{ev_id}",
                "time": time_str,
                "ago": ago,
                "title": title,
                "color": color,
                "size": size,
                "option": f"{color} / {size}".strip(" /"),
                "category": _guess_category(title),
                "price_jpy": price_jpy,
                "available": True,
                "url": item_url,
                "image_url": image_url,
                "region": "JPN",
            }
        )
        if len(results) >= 40:
            break

    return results


def find_latest_droplist_url(droplists_html: str) -> str:
    # 例: /season/fall-winter2026/droplist/2026-12-17
    m = re.search(r'href="(/season/[^"]+/droplist/\d{4}-\d{2}-\d{2}[^"]*)"', droplists_html)
    if m:
        return abs_url(m.group(1))
    return ""


def parse_sc_droplist_items(droplist_html: str, limit: int = 30) -> List[Dict[str, Any]]:
    """SupremeCommunity 最新ドロップリストページから商品と公式画像URLを抽出"""
    items: List[Dict[str, Any]] = []
    seen_titles = set()

    # <img> を含むカード候補を抽出
    parser = _CardBlockParser()
    try:
        parser.feed(droplist_html)
    except Exception:
        pass

    for src, alt in parser.images:
        sl = src.lower()
        if any(skip in sl for skip in ["logo", "icon", "avatar", "banner", "favicon", "badge", "teaser"]):
            continue
        if not ("/u/" in sl or "droplist" in sl or "uploads" in sl or "items" in sl or "cdn" in sl or "supremecommunity" in sl):
            continue
        title = html_lib.unescape(alt).strip()
        if not title or len(title) < 4 or title.lower() in seen_titles:
            continue
        if title.lower().startswith("supremecommunity"):
            continue
        seen_titles.add(title.lower())
        img_url = abs_url(src)
        if not img_url:
            continue
        items.append(
            {
                "id": f"sc-d-{hashlib.sha1(title.encode('utf-8')).hexdigest()[:8]}",
                "title": title,
                "color": "",
                "category": _guess_category(title),
                "price_jpy": 0,
                "sizes": ["S", "M", "L", "XL"],
                "image_url": img_url,
                "url": "https://jp.supreme.com/",
            }
        )
        if len(items) >= limit:
            break
    return items


# ---------------------------------------------------------------------------
# Shopify 形式（オプション / ローカルPC実行時など）
# ---------------------------------------------------------------------------
def fetch_shopify_products(store_url: str, collection: str, timeout: int = 15) -> List[Dict[str, Any]]:
    base = store_url.rstrip("/")
    url = f"{base}/collections/{collection}/products.json?limit=250"
    raw = http_get_text(url, timeout=timeout, accept="application/json")
    return json.loads(raw).get("products", [])


def normalize_shopify_variants(products: List[Dict[str, Any]], store_url: str) -> Dict[str, Dict[str, Any]]:
    base = store_url.rstrip("/")
    snapshot: Dict[str, Dict[str, Any]] = {}
    for p in products:
        title = str(p.get("title", "")).strip()
        category = str(p.get("product_type", "") or "ALL").strip()
        handle = str(p.get("handle", "")).strip()
        url = f"{base}/products/{handle}" if handle else base
        images = p.get("images") or []
        image_url = str(images[0].get("src", "")).strip() if images else ""
        for v in p.get("variants") or []:
            vid = str(v.get("id"))
            try:
                price_jpy = int(float(v.get("price", 0)))
            except (TypeError, ValueError):
                price_jpy = 0
            opt_title = str(v.get("title", "")).strip()
            parts = [pt.strip() for pt in opt_title.split("/")]
            color = parts[0] if len(parts) >= 2 else ""
            size = parts[1] if len(parts) >= 2 else (opt_title if opt_title != "Default Title" else "OS")
            snapshot[vid] = {
                "variant_id": vid,
                "title": title,
                "color": color,
                "size": size,
                "option": opt_title,
                "category": category,
                "price_jpy": price_jpy,
                "available": bool(v.get("available", False)),
                "url": url,
                "image_url": image_url,
                "region": "JPN",
            }
    return snapshot


# ---------------------------------------------------------------------------
# drops.json 更新（既存の価格・タイトルに image_url を補完することも対応）
# ---------------------------------------------------------------------------
def _norm_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower().replace("supreme®/", "supreme/").replace("supreme/", ""))


def update_drops_from_sc(
    drops_path: str,
    restock_items: List[Dict[str, Any]],
    droplist_items: List[Dict[str, Any]],
    limit: int = 30,
) -> bool:
    if not drops_path:
        return False

    existing: Dict[str, Any] = {}
    if os.path.exists(drops_path):
        try:
            with open(drops_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    existing = loaded
        except Exception:
            existing = {}

    if not restock_items and not droplist_items:
        return False

    # 商品名 → 画像URL マップ（droplist + restocks 両方から集める）
    img_map: Dict[str, str] = {}
    for it in droplist_items + restock_items:
        img = str(it.get("image_url", "")).strip()
        if img:
            k = _norm_key(it.get("title", ""))
            if k and k not in img_map:
                img_map[k] = img

    dt = now_jst()
    existing_tw = existing.get("this_week") if isinstance(existing.get("this_week"), dict) else {}
    existing_items = existing_tw.get("items") if isinstance(existing_tw.get("items"), list) else []

    # 既存の Week アイテム（日本定価入り）があれば image_url を補完して活かす
    merged_items: List[Dict[str, Any]] = []
    if existing_items:
        for it in existing_items:
            copied = dict(it)
            if not copied.get("image_url"):
                k = _norm_key(copied.get("title", ""))
                if k in img_map:
                    copied["image_url"] = img_map[k]
                else:
                    # 部分一致 fallback
                    for mk, mv in img_map.items():
                        if mk and k and (mk in k or k in mk):
                            copied["image_url"] = mv
                            break
            merged_items.append(copied)
    else:
        merged_items = droplist_items[:limit]

    # 新しく取れた droplist にしか無いアイテムは末尾に追記（重複除外）
    existing_keys = {_norm_key(x.get("title", "")) for x in merged_items}
    for dit in droplist_items:
        dk = _norm_key(dit.get("title", ""))
        if dk and dk not in existing_keys and len(merged_items) < limit:
            merged_items.append(dit)
            existing_keys.add(dk)

    # 再入荷リストを更新（最新順・最大40件）
    new_restocks: List[Dict[str, Any]] = []
    if restock_items:
        for r in restock_items[:40]:
            new_restocks.append(
                {
                    "id": r["variant_id"],
                    "title": r["title"],
                    "priceJpy": int(r.get("price_jpy", 0)),
                    "region": r.get("region", "JPN"),
                    "color": r.get("color", ""),
                    "size": r.get("size", "OS"),
                    "category": r.get("category", "Items"),
                    "ago": r.get("ago", dt.strftime("%m/%d %H:%M")),
                    "count": 1,
                    "image_url": r.get("image_url", ""),
                    "url": r.get("url", SC_RESTOCKS_JPN),
                    "type": "RESTOCK",
                }
            )
    else:
        old_rs = existing.get("restocks")
        new_restocks = old_rs if isinstance(old_rs, list) else []

    new_payload: Dict[str, Any] = {
        "season": existing.get("season") or current_season_label(dt),
        "updated_at": dt.isoformat(timespec="seconds"),
        "this_week": {
            "date_label": existing_tw.get("date_label") or latest_saturday_label(dt),
            "status": existing_tw.get("status") or "ドロップ済み",
            "summary": existing_tw.get("summary") or "最新ドロップ",
            "items": merged_items,
        },
        "next_week": existing.get(
            "next_week",
            {
                "date_label": "次回ドロップ（土）",
                "status": "発売予定",
                "summary": "発売予定アイテムをここに追加できます",
                "items": [],
            },
        ),
        "restocks": new_restocks,
    }

    comparable_old = {k: v for k, v in existing.items() if k != "updated_at"}
    comparable_new = {k: v for k, v in new_payload.items() if k != "updated_at"}
    if existing and comparable_old == comparable_new:
        return False

    parent = os.path.dirname(drops_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(drops_path, "w", encoding="utf-8") as f:
        json.dump(new_payload, f, ensure_ascii=False, indent=2)
    filled = sum(1 for x in merged_items if x.get("image_url"))
    print(
        f"[{now_jst_str()}] {drops_path} を更新しました"
        f"（今週 {len(merged_items)} 件・画像あり {filled} 件 / 再入荷 {len(new_restocks)} 件）"
    )
    return True


# ---------------------------------------------------------------------------
# ルール判定 & 通知
# ---------------------------------------------------------------------------
def matches_rules(item: Dict[str, Any], rules: List[Dict[str, Any]]) -> List[str]:
    if not rules:
        return ["(全件監視)"]
    text = f"{item.get('title', '')} {item.get('option', '')}".lower()
    matched: List[str] = []
    for r in rules:
        if not r.get("enabled", True):
            continue
        cat = str(r.get("category", "ALL"))
        if cat != "ALL" and cat.lower() not in str(item.get("category", "")).lower():
            continue
        max_price = r.get("max_price_jpy")
        if max_price is not None and int(item.get("price_jpy", 0)) > int(max_price):
            continue
        keywords = [str(k).lower() for k in r.get("keywords", []) if str(k).strip()]
        if keywords and not any(k in text for k in keywords):
            continue
        excludes = [str(k).lower() for k in r.get("exclude_keywords", []) if str(k).strip()]
        if any(ex in text for ex in excludes):
            continue
        sizes = [str(s).lower() for s in r.get("sizes", []) if str(s).strip()]
        if sizes and not any(s in str(item.get("option", "")).lower() for s in sizes):
            continue
        matched.append(str(r.get("name", "Rule")))
    return matched


def post_json(url: str, payload: Dict[str, Any], timeout: int = 10) -> None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "SupremeRestockMonitor/2.0"},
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
    title_line = f"[{event_type}] {item['title']} ({item.get('option', '')})"
    price_line = f"¥{int(item.get('price_jpy', 0)):,}"
    rules_line = ", ".join(matched_rules)

    print(f"[{now_jst_str()}] {title_line} | {price_line} | 一致: {rules_line}")
    if config.get("desktop_bell", True) and not os.environ.get("GITHUB_ACTIONS"):
        sys.stdout.write("\a")
        sys.stdout.flush()

    webhooks = config.get("webhooks") or {}
    discord_url = str(webhooks.get("discord", "")).strip()
    if discord_url:
        color = 0xDA291C if event_type == "RESTOCK" else 0x111111
        embed: Dict[str, Any] = {
            "title": title_line,
            "url": item.get("url", SC_RESTOCKS_JPN),
            "color": color,
            "fields": [
                {"name": "価格", "value": price_line, "inline": True},
                {"name": "カテゴリ", "value": str(item.get("category", "Items")), "inline": True},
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
            f"価格: {price_line} | カテゴリ: {item.get('category', 'Items')}\n"
            f"一致ルール: {rules_line}\n"
            f"<{item.get('url', SC_RESTOCKS_JPN)}|ページを開く>"
        )
        try:
            post_json(slack_url, {"text": text})
        except Exception as exc:
            print(f"  [WARN] Slack通知に失敗: {exc}", file=sys.stderr)


def run_demo(config: Dict[str, Any]) -> None:
    print(f"[{now_jst_str()}] デモモードを実行します...")
    sample_items = [
        {
            "variant_id": "demo-1",
            "title": "Satin Appliqué Zip Up Hooded Sweatshirt",
            "option": "Heather Grey / Medium",
            "category": "Sweatshirts",
            "price_jpy": 30800,
            "url": SC_RESTOCKS_JPN,
            "image_url": "",
        },
        {
            "variant_id": "demo-2",
            "title": "Satin Appliqué Sweatpant",
            "option": "Black / Medium",
            "category": "Pants",
            "price_jpy": 28600,
            "url": SC_RESTOCKS_JPN,
            "image_url": "",
        },
    ]
    rules = config.get("rules", [])
    notified = 0
    for it in sample_items:
        matched = matches_rules(it, rules)
        if matched:
            send_notifications("RESTOCK", it, matched, config)
            notified += 1
    print(f"[{now_jst_str()}] デモ完了: 検出 {len(sample_items)} 件 / ルール一致 {notified} 件")


def main() -> None:
    parser = argparse.ArgumentParser(description="Supreme Japan リストック通知モニター")
    parser.add_argument("--config", default="config.json", help="設定ファイルのパス")
    parser.add_argument("--state", default="", help="前回スナップショットJSONパス")
    parser.add_argument("--drops", default="", help="drops.json パス（自動更新）")
    parser.add_argument("--limit", type=int, default=30, help="drops.json に載せる今週商品の最大件数")
    parser.add_argument("--once", action="store_true", help="1回だけ取得して終了")
    parser.add_argument("--demo", action="store_true", help="デモデータで動作確認")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.demo:
        run_demo(config)
        return

    source = str(config.get("source", "supremecommunity")).lower()
    interval = max(10, int(config.get("interval_seconds", 30)))
    rules = config.get("rules", [])
    state = load_state(args.state)

    if source == "shopify":
        store_url = config.get("store_url", "https://jp.supreme.com")
        collections = config.get("collections") or ["all"]
        print(f"[{now_jst_str()}] 監視開始 (Shopify): {store_url}")
    else:
        print(f"[{now_jst_str()}] 監視開始 (SupremeCommunity): {SC_RESTOCKS_JPN}")

    backoff = interval
    droplist_cache: List[Dict[str, Any]] = []
    droplist_fetched_at = 0.0

    while True:
        try:
            if source == "shopify":
                store_url = config.get("store_url", "https://jp.supreme.com")
                collections = config.get("collections") or ["all"]
                merged: List[Dict[str, Any]] = []
                for col in collections:
                    merged.extend(fetch_shopify_products(store_url, col))
                curr = normalize_shopify_variants(merged, store_url)
                prev_map = (state or {}).get("variants", state or {})
                events = []
                if state is None:
                    print(f"[{now_jst_str()}] 初期保存: {len(curr)} バリアント")
                else:
                    for vid, item in curr.items():
                        if not item["available"]:
                            continue
                        if vid not in prev_map or not bool(prev_map[vid].get("available", False)):
                            matched = matches_rules(item, rules)
                            if matched:
                                send_notifications("RESTOCK" if vid in prev_map else "NEW", item, matched, config)
                                events.append(item)
                    print(f"[{now_jst_str()}] チェック完了: 通知 {len(events)} 件")
                state = {"variants": {k: {"available": v["available"], "price_jpy": v["price_jpy"]} for k, v in curr.items()}}
                if args.state:
                    save_state(args.state, state)
            else:
                # 1) 再入荷ページを取得
                restocks_html = http_get_text(SC_RESTOCKS_JPN)
                restock_items = parse_sc_restocks(restocks_html)

                # 2) ドロップリスト画像（負荷軽減のため 30分ごとに取得）
                if args.drops and (time.time() - droplist_fetched_at > 1800 or not droplist_cache):
                    try:
                        dl_index = http_get_text(SC_DROPLISTS)
                        latest_url = find_latest_droplist_url(dl_index)
                        if latest_url:
                            dl_page = http_get_text(latest_url)
                            droplist_cache = parse_sc_droplist_items(dl_page, limit=max(1, args.limit))
                            droplist_fetched_at = time.time()
                            print(f"[{now_jst_str()}] ドロップリスト取得: {len(droplist_cache)} 件 ({latest_url})")
                    except Exception as dl_exc:
                        print(f"[{now_jst_str()}] ドロップリスト取得スキップ: {dl_exc}", file=sys.stderr)

                # 3) 既出チェック（初回は通知せず既出として登録）
                seen_ids = set((state or {}).get("seen_ids", []))
                notified = 0
                if state is None:
                    print(f"[{now_jst_str()}] 初期取得: 再入荷 {len(restock_items)} 件（次回から新着のみ通知）")
                else:
                    for item in restock_items:
                        if item["variant_id"] in seen_ids:
                            continue
                        matched = matches_rules(item, rules)
                        if matched:
                            send_notifications("RESTOCK", item, matched, config)
                            notified += 1
                    print(f"[{now_jst_str()}] チェック完了: 取得 {len(restock_items)} 件 / 通知 {notified} 件")

                new_seen = [it["variant_id"] for it in restock_items]
                for old_id in (state or {}).get("seen_ids", []):
                    if old_id not in new_seen and len(new_seen) < 200:
                        new_seen.append(old_id)
                state = {"seen_ids": new_seen}
                if args.state:
                    save_state(args.state, state)

                if args.drops:
                    update_drops_from_sc(args.drops, restock_items, droplist_cache, limit=max(1, args.limit))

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
        time.sleep(backoff + random.uniform(0.5, 3.0))


if __name__ == "__main__":
    main()