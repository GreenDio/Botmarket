"""Bot báo tin Chợ Tốt qua Telegram, tự đánh giá giá hời. Chạy bằng GitHub Actions."""
import json
import os
import re
import statistics
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).parent
CONFIG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "state.json"
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "vi-VN,vi;q=0.9",
}
MAX_SEEN = 5000
MAX_HISTORY = 300          # số giá tối đa lưu cho mỗi dòng máy
SUSPICIOUS_RATIO = 0.4     # rẻ hơn 40% giá giữa => cảnh báo nghi ngờ


def tg(text):
    if not TOKEN or not CHAT_ID:
        print("[thiếu TELEGRAM_TOKEN/CHAT_ID] " + text)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text},
        timeout=20,
    )
    if not r.ok:
        print("Telegram lỗi:", r.status_code, r.text[:200])


def walk(node, out):
    if isinstance(node, dict):
        if "subject" in node and ("list_id" in node or "ad_id" in node):
            out.append(node)
        for v in node.values():
            walk(v, out)
    elif isinstance(node, list):
        for v in node:
            walk(v, out)


def parse_json_ads(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []
    raw, ads, seen = [], [], set()
    walk(data, raw)
    for n in raw:
        aid = str(n.get("list_id") or n.get("ad_id"))
        if aid in seen:
            continue
        seen.add(aid)
        try:
            price = int(n.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        ads.append({"id": aid, "title": str(n.get("subject", "")), "price": price,
                    "link": f"https://www.chotot.com/{aid}.htm"})
    return ads


def parse_html_ads(html):
    """Phương án dự phòng: đọc link và giá trực tiếp từ HTML."""
    ads, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="([^"]*?/(\d{6,})\.htm)[^"]*"[^>]*>(.*?)</a>', html, re.S):
        href, aid, inner = m.group(1), m.group(2), m.group(3)
        if aid in seen:
            continue
        seen.add(aid)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
        title = text.split(". Mua bán")[0][:150]
        pm = re.search(r"(\d{1,3}(?:\.\d{3})+)\s*đ", text)
        price = int(pm.group(1).replace(".", "")) if pm else 0
        link = href if href.startswith("http") else "https://www.chotot.com" + href
        ads.append({"id": aid, "title": title, "price": price, "link": link})
    return ads


def fetch_page(url):
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    return parse_json_ads(r.text) or parse_html_ads(r.text)


def fetch_ads(url, pages=1):
    ads, seen = [], set()
    for p in range(1, pages + 1):
        u = url if p == 1 else f"{url}{'&' if '?' in url else '?'}page={p}"
        try:
            page_ads = fetch_page(u)
        except Exception:
            if p == 1:
                raise
            break
        for a in page_ads:
            if a["id"] not in seen:
                seen.add(a["id"])
                ads.append(a)
    return ads


def passes_text(ad, watch):
    title = ad["title"].lower()
    inc = [k.lower() for k in watch.get("include", [])]
    exc = [k.lower() for k in watch.get("exclude", [])]
    if inc and not any(k in title for k in inc):
        return False
    return not any(k in title for k in exc)


def matches(ad, watch):
    """Bộ lọc cố định theo khoảng giá (dùng khi chưa đủ dữ liệu so sánh)."""
    if not passes_text(ad, watch):
        return False
    price, lo, hi = ad["price"], watch.get("min_price"), watch.get("max_price")
    if (lo is not None or hi is not None) and price <= 0:
        return False
    if lo is not None and price < lo:
        return False
    return not (hi is not None and price > hi)


def model_key(ad, watch):
    """Xác định dòng máy: lấy từ khóa dài nhất trong 'models' có trong tiêu đề."""
    title = ad["title"].lower()
    best = None
    for m in watch.get("models", []):
        if m.lower() in title and (best is None or len(m) > len(best)):
            best = m.lower()
    if best is None:
        return None
    if watch.get("split_by_storage"):
        s = re.search(r"\b(\d{2,4})\s*(gb|tb|g)\b", title)
        if s:
            unit = "tb" if s.group(2) == "tb" else "gb"
            best += f" {s.group(1)}{unit}"
    return f'{watch["name"]}|{best}'


def evaluate(ad, watch, key, history, cfg):
    """Trả về (là_hời, ghi_chú). None nếu không đủ dữ liệu."""
    prices = history.get(key, [])
    if len(prices) < watch.get("min_samples", cfg.get("min_samples", 8)):
        return None
    med = statistics.median(prices)
    price = ad["price"]
    discount = watch.get("discount", cfg.get("discount", 0.25))
    if price <= 0 or price > med * (1 - discount):
        return (False, "")
    pct = round((1 - price / med) * 100)
    note = f"Rẻ hơn {pct}% so với giá giữa {int(med):,} đ ({len(prices)} tin cùng loại)"
    if price < med * SUSPICIOUS_RATIO:
        note += "\n⚠️ Rẻ bất thường, dễ là hàng lỗi/lock/lừa đảo. Kiểm tra kỹ, đừng chuyển khoản trước."
    return (True, note)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return None


def run():
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    state = load_state()
    first_run = state is None
    state = state or {}
    state.setdefault("seen", [])
    state.setdefault("history", {})
    state.setdefault("error_flag", False)
    seen, history = set(state["seen"]), state["history"]
    limit = cfg.get("max_notifications_per_run", 10)

    alerts, ok_count, errors = [], 0, []
    for w in cfg["watches"]:
        try:
            ads = fetch_ads(w["url"], w.get("pages", cfg.get("pages", 1)))
        except Exception as e:  # noqa: BLE001
            errors.append(f'{w["name"]}: {e}')
            continue
        if not ads:
            errors.append(f'{w["name"]}: không đọc được tin nào (trang đổi cấu trúc hoặc bị chặn)')
            continue
        ok_count += 1
        for ad in ads:
            if ad["id"] in seen:
                continue
            seen.add(ad["id"])
            key = model_key(ad, w) if w.get("models") else None

            if not first_run and passes_text(ad, w):
                verdict = evaluate(ad, w, key, history, cfg) if key else None
                if verdict is not None:
                    if verdict[0]:
                        alerts.append((w["name"], ad, verdict[1]))
                elif matches(ad, w):
                    note = "(chưa đủ dữ liệu để so giá, chỉ lọc theo khoảng giá)" if key else ""
                    alerts.append((w["name"], ad, note))

            # ghi giá vào lịch sử SAU khi đánh giá, bỏ tin bị loại bởi từ khóa loại trừ
            if key and ad["price"] > 0 and passes_text(ad, w):
                lst = history.setdefault(key, [])
                lst.append(ad["price"])
                del lst[:-MAX_HISTORY]

    if first_run:
        tg(f"Bot đã chạy lần đầu, ghi nhận {len(seen)} tin và bắt đầu học giá. "
           f"Từ giờ chỉ báo tin mới phù hợp.")
    else:
        for name, ad, note in alerts[:limit]:
            msg = f'[{name}]\n{ad["title"]}\n{ad["price"]:,} đ'
            if note:
                msg += f"\n{note}"
            tg(msg + f'\n{ad["link"]}')
        if len(alerts) > limit:
            tg(f"... và còn {len(alerts) - limit} tin phù hợp khác.")

    if errors and ok_count == 0:
        if not state["error_flag"]:
            tg("Bot không lấy được tin từ Chợ Tốt:\n" + "\n".join(errors))
            state["error_flag"] = True
    elif ok_count > 0:
        state["error_flag"] = False
    for e in errors:
        print("LỖI:", e)

    state["seen"] = list(seen)[-MAX_SEEN:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    print(f"Xong: {len(alerts)} tin phù hợp, {len(errors)} lỗi.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        tg("Bot Chợ Tốt hoạt động. Tin nhắn thử.")
    else:
        run()
