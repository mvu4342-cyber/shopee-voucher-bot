import asyncio
import hashlib
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from supabase import create_client, Client

SHOPEE_LINK_RE = re.compile(r"https?://(?:s\.shopee\.vn|shp\.ee|shopee\.vn)[^\s)\]]+", re.IGNORECASE)
CODE_RE = re.compile(
    r"(?:ký\s*tự\s*mã|nhập\s*mã|mã\s*code|mã\s*voucher|code|voucher)[\s:👉\-–—]*`?([A-Z0-9]{5,24})`?",
    re.IGNORECASE,
)


def parse_vnd(num_str: str, unit: str) -> int:
    val = float(num_str.replace(",", "."))
    u = (unit or "").lower()
    if u in ("k", "nghìn", "nghin"):
        return int(val * 1000)
    if u in ("tr", "triệu", "trieu", "m"):
        return int(val * 1_000_000)
    return int(val)


def detect_category(text_lower: str) -> str:
    if any(k in text_lower for k in ("freeship", "free ship", "miễn phí vận chuyển", "fsv")):
        return "freeship"
    if any(k in text_lower for k in ("shopee live", "mã live", "shopee video", "livestream", "live")):
        return "live"
    if "mall" in text_lower:
        return "mall"
    if "shopeepay" in text_lower or "sppay" in text_lower:
        return "shopeepay"
    if any(k in text_lower for k in ("điện tử", "công nghệ", "phụ kiện", "điện thoại", "laptop")):
        return "dien-tu"
    if any(k in text_lower for k in ("thời trang", "quần áo", "giày", "váy")):
        return "thoi-trang"
    return "toan-san"


def extract_discount_info(text: str):
    pct_match = re.search(r"(?:giảm|mã|hoàn|back)\s*(\d{1,2})\s*%", text, flags=re.IGNORECASE)
    if not pct_match:
        pct_match = re.search(r"\b(\d{1,2})\s*%", text)
    max_match = re.search(
        r"(?:t[ốôo]i\s*đa|max)\s*(\d+(?:[.,]\d+)?)\s*(k|tr|đ|d)?",
        text,
        flags=re.IGNORECASE,
    )
    fixed_match = re.search(
        r"(?:giảm|mã|freeship)\s*(?:thẳng\s*|đến\s*)?(\d+(?:[.,]\d+)?)\s*(k|tr)\b",
        text,
        flags=re.IGNORECASE,
    )
    min_match = re.search(
        r"đơn\s*(?:từ|tối\s*thiểu)?\s*(\d+(?:[.,]\d+)?)\s*(k|tr|đ|d)?",
        text,
        flags=re.IGNORECASE,
    )

    if pct_match:
        discount_type = "percent"
        discount_value = int(pct_match.group(1))
        max_discount = parse_vnd(max_match.group(1), max_match.group(2)) if max_match else 0
    elif fixed_match:
        discount_type = "fixed"
        discount_value = parse_vnd(fixed_match.group(1), fixed_match.group(2))
        max_discount = discount_value
    else:
        return None

    min_spend = parse_vnd(min_match.group(1), min_match.group(2)) if min_match else 0
    return discount_type, discount_value, max_discount, min_spend


def parse_voucher_messages(text: str, channel_name: str, msg_date=None):
    if not text:
        return []

    base_dt = msg_date if msg_date else datetime.now(timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)
    expires_at = (base_dt + timedelta(hours=24)).isoformat()

    all_links = SHOPEE_LINK_RE.findall(text)
    default_link = all_links[0] if all_links else "https://shopee.vn/m/ma-giam-gia"
    all_codes = [m.group(1).upper() for m in CODE_RE.finditer(text)]

    # Trường hợp 1: Tin nhắn giới thiệu 1 mã gõ tay cụ thể (VD: "Ký tự mã: CHICON1NGAY" + thông tin % ở dòng trên + link ở dòng dưới)
    if len(set(all_codes)) == 1:
        code = all_codes[0]
        disc = extract_discount_info(text)
        if disc:
            discount_type, discount_value, max_discount, min_spend = disc
        else:
            discount_type, discount_value, max_discount, min_spend = "fixed", 0, 0, 0

        # Chọn dòng chứa thông tin giảm giá làm tiêu đề gọn đẹp
        title_line = ""
        for raw_line in text.splitlines():
            ln = raw_line.strip("✦•-*👉🔥🎯 ")
            if ln and ("%" in ln or re.search(r"\d+\s*(k|tr|đ)", ln, re.IGNORECASE)):
                title_line = ln
                break
        if not title_line:
            title_line = f"Mã {code} · Shopee"

        return [{
            "code": code,
            "title": title_line[:120],
            "note": f"Nhập mã khi thanh toán · Nguồn: {channel_name}",
            "category": detect_category(text.lower()),
            "discount_type": discount_type,
            "discount_value": discount_value,
            "max_discount": max_discount,
            "min_spend": min_spend,
            "link": default_link,
            "source_channel": channel_name,
            "expires_at": expires_at,
        }]

    # Trường hợp 2: Tin nhắn tổng hợp nhiều mã / mã lưu trên banner
    results = []
    seen_codes = set()
    current_link = default_link
    current_section = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        link_match = SHOPEE_LINK_RE.search(line)
        if link_match:
            current_link = link_match.group(0)
            before_link = SHOPEE_LINK_RE.sub("", line).strip(" :🔥✦•-👉🎯")
            if before_link and len(before_link) <= 45 and "%" not in before_link:
                current_section = before_link

        code_match = CODE_RE.search(line)
        disc = extract_discount_info(line)
        if not (code_match or disc):
            continue

        if disc:
            discount_type, discount_value, max_discount, min_spend = disc
        else:
            discount_type, discount_value, max_discount, min_spend = "fixed", 0, 0, 0

        if code_match:
            code = code_match.group(1).upper()
        else:
            hour_m = re.search(r"\b(\d{1,2}H\d{0,2})\b", line, flags=re.IGNORECASE)
            hour_tag = hour_m.group(1).upper() if hour_m else "LUU"
            val_tag = f"{discount_value}P" if discount_type == "percent" else f"{discount_value // 1000}K"
            short_hash = hashlib.md5(f"{current_link}|{line}".encode()).hexdigest()[:4].upper()
            code = f"{hour_tag}-{val_tag}-{short_hash}"

        if code in seen_codes:
            continue
        seen_codes.add(code)

        clean_line = line.lstrip("✦•-*👉🔥🎯 ").strip()
        title = (
            f"{current_section} · {clean_line}"
            if current_section and current_section.lower() not in clean_line.lower()
            else clean_line
        )
        combined_text = f"{current_section} {clean_line}".lower()

        results.append({
            "code": code,
            "title": title[:120],
            "note": (
                f"Lưu trên banner Shopee · Nguồn: {channel_name}"
                if not code_match
                else f"Nhập mã khi thanh toán · Nguồn: {channel_name}"
            ),
            "category": detect_category(combined_text),
            "discount_type": discount_type,
            "discount_value": discount_value,
            "max_discount": max_discount,
            "min_spend": min_spend,
            "link": current_link,
            "source_channel": channel_name,
            "expires_at": expires_at,
        })

    return results


def channel_matches(chat, target_filters) -> bool:
    if not target_filters:
        return True
    title = (getattr(chat, "title", None) or "").strip().lower()
    username = (getattr(chat, "username", None) or "").strip().lower()
    chat_id = str(getattr(chat, "id", ""))
    for f in target_filters:
        fl = f.lower()
        if fl == username or fl == chat_id or fl in title:
            return True
    return False


async def health_handler(reader, writer):
    try:
        await reader.read(1024)
        body = b"Shopee Voucher Bot is running!"
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/plain\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        writer.write(response)
        await writer.drain()
    finally:
        writer.close()


async def main():
    port = int(os.environ.get("PORT", "8000"))
    server = await asyncio.start_server(health_handler, "0.0.0.0", port)
    print(f"[OK] Health check server đang chạy tại cổng {port}", flush=True)

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session_string = os.environ["TG_SESSION_STRING"].strip()
    supabase_url = os.environ["SUPABASE_URL"].strip()
    supabase_key = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()

    raw_channels = os.environ.get("TG_CHANNELS", "Tập Sự Săn Sale - Anh Đầu Xù")
    target_filters = [c.strip().lstrip("@") for c in raw_channels.split(",") if c.strip()]

    supabase: Client = create_client(supabase_url, supabase_key)
    client = TelegramClient(StringSession(session_string), api_id, api_hash)

    def push_vouchers(vouchers, channel_name):
        for v in vouchers:
            try:
                supabase.table("vouchers").upsert(v, on_conflict="code").execute()
                print(f"[OK] Đẩy mã {v['code']} ({v['title'][:45]}) từ {channel_name}", flush=True)
            except Exception as e:
                print(f"[ERR] Lỗi lưu mã {v['code']}: {e}", flush=True)

    @client.on(events.NewMessage())
    async def handler(event):
        if not event.is_channel and not event.is_group:
            return
        chat = await event.get_chat()
        if not channel_matches(chat, target_filters):
            return
        text = event.message.message or ""
        channel_name = getattr(chat, "title", None) or getattr(chat, "username", "telegram")
        vouchers = parse_voucher_messages(text, channel_name, event.message.date)
        push_vouchers(vouchers, channel_name)

    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("TG_SESSION_STRING không hợp lệ hoặc đã hết hạn.")

    # Tìm kênh khớp tên/username và quét sẵn 50 tin nhắn mới nhất trong 24 giờ qua
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    matched_names = []
    async for dialog in client.iter_dialogs():
        if not (dialog.is_channel or dialog.is_group):
            continue
        if channel_matches(dialog.entity, target_filters):
            name = getattr(dialog.entity, "title", None) or getattr(dialog.entity, "username", "telegram")
            matched_names.append(name)
            async for msg in client.iter_messages(dialog.entity, limit=50):
                if not msg.message or not msg.date:
                    continue
                msg_dt = msg.date if msg.date.tzinfo else msg.date.replace(tzinfo=timezone.utc)
                if msg_dt < cutoff:
                    continue
                vouchers = parse_voucher_messages(msg.message, name, msg_dt)
                push_vouchers(vouchers, name)

    print(
        f"[OK] Đã kết nối Telegram! Khớp {len(matched_names)} kênh: {matched_names or target_filters}",
        flush=True,
    )
    async with server:
        await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        sys.exit(1)
