"""
Уведомления о новых заказах Kaspi в Telegram.

Каждые 15 минут проверяет новые заказы через API Kaspi и присылает сообщение:
номер заказа, сумма, товары и ссылка на этот товар на WB, чтобы выкупить сразу.
"""

import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
PRODUCTS_PATH = ROOT / "products.csv"
SEEN_PATH = ROOT / "data" / "seen_orders.json"

API = "https://kaspi.kz/shop/api/v2"


def headers():
    token = os.environ.get("KASPI_API_TOKEN")
    if not token:
        sys.exit("Нет KASPI_API_TOKEN: добавьте его в Secrets репозитория.")
    return {"Content-Type": "application/vnd.api+json", "X-Auth-Token": token}


def telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(text)
        return
    requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                  json={"chat_id": chat, "text": text[:4000],
                        "disable_web_page_preview": True},
                  timeout=20)


def sku_to_wb():
    mapping = {}
    if PRODUCTS_PATH.exists():
        with open(PRODUCTS_PATH, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                mapping[str(row.get("kaspi_sku", "")).strip()] = str(row.get("wb_article", "")).strip()
    return mapping


def get(url, params=None):
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers(), params=params, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            print(f"Kaspi API: ошибка (попытка {attempt + 1}): {e}", file=sys.stderr)
            time.sleep(3 * (attempt + 1))
    return None


def main():
    seen = set(json.loads(SEEN_PATH.read_text(encoding="utf-8"))) if SEEN_PATH.exists() else set()
    since = int((datetime.now(timezone.utc) - timedelta(days=2)).timestamp() * 1000)
    params = {
        "page[number]": 0,
        "page[size]": 100,
        "filter[orders][state]": "NEW",
        "filter[orders][creationDate][$ge]": since,
    }
    data = get(f"{API}/orders", params)
    if data is None:
        telegram("Не удалось получить заказы Kaspi. Проверьте токен API.")
        return

    mapping = sku_to_wb()
    new_count = 0
    for order in data.get("data", []):
        oid = order.get("id")
        if not oid or oid in seen:
            continue
        attrs = order.get("attributes", {})
        lines = [f"Новый заказ Kaspi №{attrs.get('code', oid)} на {attrs.get('totalPrice', '?')} ₸"]

        entries = get(f"{API}/orders/{oid}/entries") or {}
        for e in entries.get("data", []):
            ea = e.get("attributes", {})
            qty = ea.get("quantity", 1)
            sku = ((ea.get("offer") or {}).get("code")) or ""
            name = (ea.get("offer") or {}).get("name") or ""
            if not name:
                prod = get(f"{API}/orderentries/{e.get('id')}/product") or {}
                name = ((prod.get("data") or {}).get("attributes") or {}).get("name", "товар")
            wb = mapping.get(sku)
            link = f"https://www.wildberries.ru/catalog/{wb}/detail.aspx" if wb else "нет в products.csv"
            lines.append(f"• {name} × {qty}\n  WB: {link}")

        telegram("\n".join(lines))
        seen.add(oid)
        new_count += 1

    SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEEN_PATH.write_text(json.dumps(sorted(seen)[-1000:]), encoding="utf-8")
    print(f"Новых заказов: {new_count}")


if __name__ == "__main__":
    main()
