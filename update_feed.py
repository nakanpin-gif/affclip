"""
Shopee Product Feed (.csv) -> Top 50 JSON Auto-Updater
------------------------------------------------------
วิธีใช้งานฟรี 100% บน GitHub (อัปเดตทุกวันอัตโนมัติตอน 10:30 น. เวลาไทย):

1. สร้าง Repository ใหม่บน GitHub (ตั้งเป็น Public เพื่อเปิด GitHub Pages ฟรี)
2. อัปโหลดไฟล์:
   - เปลี่ยนชื่อ affclip_studio.html เป็น index.html แล้วอัปขึ้น Repo
   - อัปโหลดไฟล์ update_feed.py นี้ขึ้น Repo
3. ไปที่ Settings -> Secrets and variables -> Actions -> New repository secret:
   - Name: SHOPEE_FEED_URL
   - Value: วางลิงก์ .csv ที่ได้จากปุ่ม "ดูลิงก์" ของ Product Feed All Global Category
4. สร้างไฟล์ .github/workflows/update-feed.yml ใน Repo แล้ววางข้อความนี้:

name: Update Shopee Product Feed Daily
on:
  schedule:
    - cron: '17 22 * * *' # 05:17 น. เวลาไทย (UTC+7 · เวลานอกพีค ลดโอกาสติด 429)
  workflow_dispatch:      # กดรันเองได้ทุกเมื่อ

permissions:
  contents: write

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: '3.11'
      - name: Run feed parser
        env:
          SHOPEE_FEED_URL: ${{ secrets.SHOPEE_FEED_URL }}
        run: python update_feed.py
      - name: Commit products.json
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"
          git add products.json
          git diff --quiet && git diff --staged --quiet || git commit -m "Auto-update Top 50 Shopee products"
          git push

5. เปิด GitHub Pages (Settings -> Pages -> Branch: main -> Save)
   จะได้ลิงก์เว็บของคุณเองที่เปิดได้ทั้งคอม มือถือ ไอแพด พร้อมสินค้าจริงอัปเดตทุกวัน!
"""

import csv
import heapq
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ป้องกัน Error กรณีรายละเอียดสินค้าใน CSV ยาวเกินค่าเริ่มต้น
try:
    csv.field_size_limit(sys.maxsize)
except OverflowError:
    csv.field_size_limit(10 * 1024 * 1024)

# ดึงลิงก์ CSV จาก GitHub Secret (หรือวางตรงนี้ชั่วคราวถ้ารันบนคอม)
FEED_URL = os.environ.get("SHOPEE_FEED_URL", "").strip()
OUTPUT_FILE = "products.json"
TOP_N = 50


def parse_number(val):
    if not val:
        return 0.0
    cleaned = re.sub(r"[^\d.]", "", str(val))
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def normalize_image_url(raw):
    if not raw:
        return ""
    val = str(raw).strip().strip('"').strip("'")
    if not val or val.lower() in ("null", "none", "n/a"):
        return ""
    if val.startswith("//"):
        return "https:" + val
    if val.startswith("http://"):
        return val.replace("http://", "https://", 1)
    if val.startswith("https://"):
        return val
    if re.match(r"^[a-zA-Z0-9_-]{12,}$", val):
        return f"https://down-th.img.susercontent.com/file/{val}"
    return ""


def guess_category(text):
    t = (text or "").lower()
    if re.search(r"เซรั่ม|ครีม|กันแดด|บลัช|คุชชั่น|ลิป|มาส์ก|โฟม|บิวตี้|ผิว|โรลออน|beauty|cosmetic", t):
        return "ความงาม"
    if re.search(r"พัดลม|หูฟัง|พาวเวอร์แบงค์|สายชาร์จ|บลูทูธ|คีย์บอร์ด|ไมค์|มือถือ|ไอที|gadget|electronic", t):
        return "แกดเจ็ต/ไอที"
    if re.search(r"ถูพื้น|กล่อง|แก้ว|ดูดฝุ่น|หมอน|ชั้นวาง|โคมไฟ|บ้าน|ครัว|home", t):
        return "ของใช้ในบ้าน"
    if re.search(r"เสื้อ|กางเกง|กระเป๋า|รองเท้า|หมวก|แว่น|แฟชั่น|fashion", t):
        return "แฟชั่น"
    if re.search(r"วิตามิน|คอลลาเจน|โปรตีน|สุขภาพ|ออกกำลัง|health", t):
        return "สุขภาพ"
    if re.search(r"เด็ก|ขวดนม|ผ้าอ้อม|ทิชชู่เปียก|ของเล่น|baby|mom", t):
        return "แม่และเด็ก"
    if re.search(r"ขนม|น้ำพริก|ชา|กาแฟ|อัลมอนด์|อาหาร|food|snack", t):
        return "อาหาร/ขนม"
    return "ของใช้ในบ้าน"


def find_col(headers_lower, patterns):
    for idx, h in enumerate(headers_lower):
        for p in patterns:
            if h == p or p in h:
                return idx
    return -1


def open_feed_with_retry(url, max_retries=5):
    """เปิดลิงก์ CSV พร้อมระบบ Retry + พักรอแบบสุ่มเมื่อเจอ HTTP 429 หรือเซิร์ฟเวอร์หนาแน่น"""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/csv,application/csv,text/plain,*/*;q=0.8",
        "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "identity",
        "Referer": "https://affiliate.shopee.co.th/",
        "Connection": "keep-alive",
    }

    last_err = None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            return urllib.request.urlopen(req, timeout=180)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                if retry_after and retry_after.isdigit():
                    wait_sec = min(int(retry_after), 300) + random.uniform(2, 8)
                else:
                    # พักรอแบบเพิ่มขึ้นเรื่อยๆ: ~35 วิ -> ~65 วิ -> ~125 วิ -> ~245 วิ
                    wait_sec = (30 * (2 ** attempt)) + random.uniform(3, 12)
                print(
                    f"[Attempt {attempt + 1}/{max_retries}] HTTP {e.code} ({e.reason}) "
                    f"-> พักรอ {wait_sec:.1f} วินาทีแล้วลองใหม่..."
                )
                time.sleep(wait_sec)
                continue
            raise
        except urllib.error.URLError as e:
            last_err = e
            if attempt < max_retries - 1:
                wait_sec = 20 * (attempt + 1) + random.uniform(2, 6)
                print(
                    f"[Attempt {attempt + 1}/{max_retries}] Connection error ({e.reason}) "
                    f"-> พักรอ {wait_sec:.1f} วินาทีแล้วลองใหม่..."
                )
                time.sleep(wait_sec)
                continue
            raise

    raise last_err


def run():
    if not FEED_URL:
        raise RuntimeError("ไม่พบ SHOPEE_FEED_URL กรุณาตั้งค่า Secret ใน GitHub ก่อนรัน")

    print("Downloading Shopee CSV feed via streaming...")
    try:
        resp = open_feed_with_retry(FEED_URL, max_retries=5)
    except urllib.error.HTTPError as e:
        if e.code == 429 and os.path.exists(OUTPUT_FILE):
            print(
                "⚠️ Shopee จำกัดการเข้าถึงชั่วคราว (HTTP 429) ครบทุกครั้งที่ลองใหม่แล้ว — "
                "ขอเก็บไฟล์ products.json ชุดเดิมไว้ใช้งานต่อและจะลองอัปเดตใหม่อีกครั้งในรอบถัดไป"
            )
            return
        raise

    text_stream = io.TextIOWrapper(resp, encoding="utf-8", errors="replace", newline="")

    reader = csv.reader(text_stream)
    headers = next(reader, None)
    if not headers:
        raise RuntimeError("ไฟล์ CSV ว่างเปล่า")

    headers_lower = [re.sub(r"[^a-z0-9_]", "", h.lower().lstrip("\ufeff")) for h in headers]
    col_name = find_col(headers_lower, ["title", "productname", "itemname", "name"])
    col_price = find_col(headers_lower, ["saleprice", "price", "pricemin"])
    col_orig = find_col(headers_lower, ["pricebefore", "originalprice", "origprice", "pricemax"])
    col_sold = find_col(headers_lower, ["sales", "sold", "historicalsold", "itemsold"])
    col_rating = find_col(headers_lower, ["rating", "itemrating", "ratingstar"])
    col_img = find_col(headers_lower, ["imagelink1", "imagelink", "imageurl", "coverimage", "picurl", "image"])
    col_url = find_col(headers_lower, ["productlink", "offerlink", "producturl", "link", "url"])
    col_cat = find_col(headers_lower, ["globalcategory1", "category", "googleproductcategory"])
    col_badge = find_col(headers_lower, ["isofficialshop", "shoptype", "ispreferred", "mall"])

    # ใช้ Min-Heap เก็บเฉพาะ Top 50 ยอดขายสูงสุด (กินแรมน้อยมาก แม้ไฟล์ใหญ่หลาย GB)
    heap = []
    row_count = 0

    for row in reader:
        row_count += 1
        if not row:
            continue

        name = row[col_name].strip() if 0 <= col_name < len(row) else ""
        if len(name) < 2:
            continue

        sold = int(parse_number(row[col_sold])) if 0 <= col_sold < len(row) else 0
        if len(heap) >= TOP_N and sold <= heap[0][0]:
            continue

        price = int(round(parse_number(row[col_price]))) if 0 <= col_price < len(row) else 0
        if price <= 0:
            continue

        orig_price = int(round(parse_number(row[col_orig]))) if 0 <= col_orig < len(row) else price
        if orig_price < price:
            orig_price = price

        rating = parse_number(row[col_rating]) if 0 <= col_rating < len(row) else 4.9
        if rating <= 0 or rating > 5:
            rating = 4.9
        rating = round(rating, 1)

        img_raw = row[col_img] if 0 <= col_img < len(row) else ""
        image_url = normalize_image_url(img_raw)
        url_raw = row[col_url].strip() if 0 <= col_url < len(row) else ""
        cat_raw = row[col_cat].strip() if 0 <= col_cat < len(row) else ""
        badge_raw = row[col_badge].strip().lower() if 0 <= col_badge < len(row) else ""
        is_mall = badge_raw in ("true", "1", "yes") or "mall" in badge_raw or "official" in badge_raw

        item = {
            "id": f"feed_{row_count}",
            "rank": 0,
            "name": name[:140],
            "category": guess_category(f"{name} {cat_raw}"),
            "price": price,
            "origPrice": orig_price,
            "discountPct": round((1 - price / orig_price) * 100) if orig_price > price else 0,
            "sold": sold,
            "rating": rating,
            "badge": "Mall" if is_mall else "ร้านแนะนำ",
            "emoji": "🛍️",
            "imageUrl": image_url,
            "productUrl": url_raw if url_raw.startswith("http") else f"https://shopee.co.th/search?keyword={urllib.parse.quote(name[:40])}",
        }

        entry = (sold, row_count, item)
        if len(heap) < TOP_N:
            heapq.heappush(heap, entry)
        else:
            heapq.heapreplace(heap, entry)

    top_items = [x[2] for x in sorted(heap, key=lambda x: x[0], reverse=True)]
    for idx, item in enumerate(top_items, start=1):
        item["rank"] = idx

    bkk_tz = timezone(timedelta(hours=7))
    now_th = datetime.now(bkk_tz).strftime("%d/%m/%Y %H:%M น.")

    output = {
        "meta": {
            "source": "Shopee Product Feed (อัปเดตทุกวัน)",
            "updatedAt": now_th,
            "totalScanned": row_count,
        },
        "products": top_items,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"Done! Scanned {row_count:,} rows -> saved Top {len(top_items)} to {OUTPUT_FILE}")


if __name__ == "__main__":
    run()
