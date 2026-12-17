"""
Синхронизация WB -> Kaspi.

Что делает:
1. Берёт список товаров из products.csv.
2. Забирает с WB текущую цену и остатки.
3. Считает цену для Kaspi по формуле и решает, выставлять ли товар.
4. Сохраняет XML-прайс-лист для Kaspi в docs/kaspi.xml.
5. Пишет историю цен и остатков в data/history.csv (для оценки продаж).
6. Если есть проблемы, присылает сводку в Telegram.
"""

import csv
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

import requests

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
PRODUCTS_PATH = ROOT / "products.csv"
STATE_PATH = ROOT / "data" / "state.json"
HISTORY_PATH = ROOT / "data" / "history.csv"
REPORT_PATH = ROOT / "data" / "report.csv"
XML_PATH = ROOT / "docs" / "kaspi.xml"

WB_URL = "https://card.wb.ru/cards/v2/detail"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; price-sync/1.0)"}


def now_utc():
    return datetime.now(timezone.utc)


def load_json(path, default):
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def load_products():
    items = []
    with open(PRODUCTS_PATH, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if str(row.get("active", "1")).strip() not in ("1", "yes", "да"):
                continue
            article = str(row.get("wb_article", "")).strip()
            sku = str(row.get("kaspi_sku", "")).strip()
            if not article or not sku:
                continue
            comp = str(row.get("competitor_min_price", "")).strip()
            items.append({
                "article": article,
                "sku": sku,
                "model": row.get("model", "").strip(),
                "brand": (row.get("brand") or "Без бренда").strip() or "Без бренда",
                "competitor_min_price": float(comp) if comp else None,
            })
    return items


# ---------- WB ----------

def _price_from_product(p):
    """Цена товара в валюте запроса. WB отдаёт цены в сотых долях."""
    for size in p.get("sizes") or []:
        price = size.get("price") or {}
        value = price.get("product") or price.get("total")
        if value:
            return value / 100
    for key in ("salePriceU", "priceU"):
        if p.get(key):
            return p[key] / 100
    return None


def _stock_from_product(p):
    total = 0
    found = False
    for size in p.get("sizes") or []:
        for st in size.get("stocks") or []:
            total += int(st.get("qty") or 0)
            found = True
    if not found and p.get("totalQuantity") is not None:
        return int(p["totalQuantity"])
    return total if found else None


def fetch_wb(articles, cfg):
    """Возвращает {article: {"price": float, "stock": int, "name": str}}."""
    result = {}
    batch = int(cfg["wb"].get("batch_size", 50))
    for i in range(0, len(articles), batch):
        chunk = articles[i:i + batch]
        params = {
            "appType": 1,
            "curr": cfg["wb"].get("currency", "kzt"),
            "dest": cfg["wb"].get("dest", "-1257786"),
            "nm": ";".join(chunk),
        }
        for attempt in range(3):
            try:
                r = requests.get(WB_URL, params=params, headers=HEADERS, timeout=30)
                r.raise_for_status()
                data = r.json()
                products = (data.get("data") or {}).get("products") or data.get("products") or []
                for p in products:
                    art = str(p.get("id"))
                    result[art] = {
                        "price": _price_from_product(p),
                        "stock": _stock_from_product(p),
                        "name": p.get("name", ""),
                    }
                break
            except Exception as e:  # сеть, лимиты, смена формата
                print(f"WB: ошибка запроса (попытка {attempt + 1}): {e}", file=sys.stderr)
                time.sleep(3 * (attempt + 1))
        time.sleep(1)
    return result


# ---------- Цена ----------

def round_up(value, step):
    return int(math.ceil(value / step) * step)


def calc_price(purchase, item, cfg):
    """Возвращает (цена, причина_отказа). Если причина не пустая, товар не выставляем."""
    pr = cfg["pricing"]
    pct = pr["percent_costs"]
    comp = item["competitor_min_price"]
    margin = pr["target_margin"] if comp else pr["margin_no_competitors"]

    def base_with(delivery):
        return (purchase + delivery) / (1 - pct - margin)

    base = base_with(pr["delivery_cost"])
    if base >= 10000:
        base = base_with(pr["delivery_cost_over_10000"])
    base = round_up(base, pr.get("round_to", 10))

    if comp:
        target = int(comp) - 1
        if base > target:
            return None, f"дороже конкурента: наша мин. {base}, у конкурента {int(comp)}"
        return target, ""
    return base, ""


# ---------- XML ----------

def build_xml(offers, cfg):
    date = now_utc().strftime("%Y-%m-%d %H:%M")
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<kaspi_catalog date="{date}" xmlns="kaspiShopping" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="kaspiShopping http://kaspi.kz/kaspishopping.xsd">',
        f"  <company>{escape(cfg['company_name'])}</company>",
        f"  <merchantid>{escape(cfg['merchant_id'])}</merchantid>",
        "  <offers>",
    ]
    for o in offers:
        lines.append(f'    <offer sku="{escape(o["sku"])}">')
        lines.append(f"      <model>{escape(o['model'])}</model>")
        lines.append(f"      <brand>{escape(o['brand'])}</brand>")
        lines.append("      <availabilities>")
        for store in cfg["store_ids"]:
            lines.append(
                f'        <availability available="{o["available"]}" storeId="{escape(store)}" '
                f'preOrder="{int(cfg["preorder_days"])}"/>'
            )
        lines.append("      </availabilities>")
        lines.append(f"      <price>{int(o['price'])}</price>")
        lines.append("    </offer>")
    lines += ["  </offers>", "</kaspi_catalog>", ""]
    return "\n".join(lines)


# ---------- Telegram ----------

def telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text[:4000]},
            timeout=20,
        )
    except Exception as e:
        print(f"Telegram: не удалось отправить: {e}", file=sys.stderr)


# ---------- Главное ----------

def main():
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        sys.exit("Нет config.json")
    items = load_products()
    state = load_json(STATE_PATH, {})
    wb = fetch_wb([it["article"] for it in items], cfg)

    ts = now_utc()
    max_age = float(cfg["safety"]["max_hours_without_update"]) * 3600
    jump_limit = float(cfg["safety"]["max_price_jump"])
    min_stock = int(cfg["stock"]["min_stock_to_sell"])

    offers, report, history_rows, alerts = [], [], [], []
    counts = {"yes": 0, "no": 0}

    for it in items:
        art = it["article"]
        prev = state.get(art, {})
        fresh = wb.get(art)
        reason = ""

        if fresh and fresh.get("price") is not None:
            purchase = fresh["price"]
            stock = fresh.get("stock")
            prev_price = prev.get("wb_price")
            if prev_price and abs(purchase - prev_price) / prev_price > jump_limit:
                alerts.append(f"Цена WB изменилась сильно: {art} {prev_price:.0f} -> {purchase:.0f}")
            state[art] = {"wb_price": purchase, "stock": stock, "updated": ts.isoformat()}
            history_rows.append([ts.isoformat(), art, purchase, stock if stock is not None else ""])
        else:
            # Данных нет: используем последние, если они свежие
            updated = prev.get("updated")
            age = (ts - datetime.fromisoformat(updated)).total_seconds() if updated else None
            if age is not None and age <= max_age:
                purchase, stock = prev.get("wb_price"), prev.get("stock")
            else:
                purchase, stock = prev.get("wb_price"), 0
                reason = "нет свежих данных WB"

        price, price_reason = (None, "нет цены") if purchase is None else calc_price(purchase, it, cfg)
        reason = reason or price_reason
        if not reason and (stock is None or stock < min_stock):
            reason = f"мало остатков на WB ({stock})"

        available = "no" if reason else "yes"
        counts[available] += 1
        # Цена в XML нужна всегда. Если не выставляем, оставляем прошлую или ставим расчётную.
        xml_price = price or prev.get("kaspi_price") or (round_up(purchase * 2, 10) if purchase else 1)
        if price:
            state.setdefault(art, {})["kaspi_price"] = price

        offers.append({**it, "price": xml_price, "available": available})
        report.append([art, it["sku"], it["model"], purchase or "", stock if stock is not None else "",
                       price or "", available, reason])

    XML_PATH.parent.mkdir(parents=True, exist_ok=True)
    XML_PATH.write_text(build_xml(offers, cfg), encoding="utf-8")

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

    new_file = not HISTORY_PATH.exists()
    with open(HISTORY_PATH, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time_utc", "wb_article", "wb_price", "wb_stock"])
        w.writerows(history_rows)

    with open(REPORT_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["wb_article", "kaspi_sku", "model", "wb_price", "wb_stock",
                    "kaspi_price", "available", "reason"])
        w.writerows(report)

    missing = len(items) - len([i for i in items if i["article"] in wb])
    summary = (f"Синхронизация {ts:%d.%m %H:%M} UTC: товаров {len(items)}, "
               f"в продаже {counts['yes']}, снято {counts['no']}, без ответа WB {missing}.")
    print(summary)
    if missing > len(items) * 0.3 and items:
        alerts.insert(0, "Внимание: WB не ответил по большой части товаров. Проверьте источник данных.")
    if alerts:
        telegram(summary + "\n" + "\n".join(alerts[:30]))


if __name__ == "__main__":
    main()
