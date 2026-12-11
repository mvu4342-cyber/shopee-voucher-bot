import asyncio
import os
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from supabase import create_client, Client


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
    if any(k in text_lower for k in ("shopee live", "mã live", "shopee video", "livestream")):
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


def parse_voucher_message(text: str, channel_name: str):
    if not text:
        return None

    code_match = re.search(
        r"(?:mã|code|nhập|voucher)[\s:👉\-]*`?([A-Z0-9]{5,20})`?",
        text,
        flags=re.IGNORECASE,
    )
    if not code_match:
        return None
    code = code_match.group(1).upper()

    link_match = re.search(r"https?://(?:s\.shopee\.vn|shp\.ee|shopee\.vn)[^\s)\]]+", text)
    link = link_match.group(0) if link_match else "https://shopee.vn/m/ma-giam-gia"

    pct_match = re.search(r"giảm\s*(\d{1,2})\s*%", text, flags=re.IGNORECASE)
    max_match = re.search(r"(?:tối đa|max)\s*(\d+(?:[.,]\d+)?)\s*(k|tr|đ|d)?", text, flags=re.IGNORECASE)
    fixed_match = re.search(r"giảm\s*(?:thẳng\s*)?(\d+(?:[.,]\d+)?)\s*(k|tr)\b", text, flags=re.IGNORECASE)
    min_match = re.search(r"đơn\s*(?:từ|tối thiểu)?\s*(\d+(?:[.,]\d+)?)\s*(k|tr|đ|d)?", text, flags=re.IGNORECASE)

    if pct_match:
        discount_type = "percent"
        discount_value = int(pct_match.group(1))
        max_discount = parse_vnd(max_match.group(1), max_match.group(2)) if max_match else 0
    elif fixed_match:
        discount_type = "fixed"
        discount_value = parse_vnd(fixed_match.group(1), fixed_match.group(2))
        max_discount = discount_value
    else:
        discount_type = "fixed"
        discount_value = 0
        max_discount = 0

    min_spend = parse_vnd(min_match.group(1), min_match.group(2)) if min_match else 0
    first_line = text.strip().splitlines()[0][:110]
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()

    return {
        "code": code,
        "title": first_line,
        "note": text.strip()[:220],
        "category": detect_category(text.lower()),
        "discount_type": discount_type,
        "discount_value": discount_value,
        "max_discount": max_discount,
        "min_spend": min_spend,
        "link": link,
        "source_channel": channel_name,
        "expires_at": expires_at,
    }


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

    raw_channels = os.environ.get("TG_CHANNELS", "")
    target_channels = [c.strip().lstrip("@") for c in raw_channels.split(",") if c.strip()]

    supabase: Client = create_client(supabase_url, supabase_key)
    client = TelegramClient(StringSession(session_string), api_id, api_hash)

    @client.on(events.NewMessage(chats=target_channels or None))
    async def handler(event):
        if not target_channels and not event.is_channel:
            return
        text = event.message.message or ""
        chat = await event.get_chat()
        channel_name = getattr(chat, "username", None) or getattr(chat, "title", "telegram")
        voucher = parse_voucher_message(text, channel_name)
        if not voucher:
            return
        try:
            supabase.table("vouchers").upsert(voucher, on_conflict="code").execute()
            print(f"[OK] Đẩy mã {voucher['code']} từ @{channel_name}", flush=True)
        except Exception as e:
            print(f"[ERR] Lỗi lưu mã {voucher['code']}: {e}", flush=True)

    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("TG_SESSION_STRING không hợp lệ hoặc đã hết hạn.")

    print(f"[OK] Đã kết nối Telegram! Đang lắng nghe: {target_channels or 'Tất cả kênh đã tham gia'}", flush=True)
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
