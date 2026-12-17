import os
import json
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone, timedelta

FR24_TOKEN = os.environ.get("FR24_API_TOKEN", "")
WEBHOOK_URL = os.environ.get("NOTIFY_WEBHOOK_URL", "")
INPUT_REG = os.environ.get("INPUT_REG", "").strip()
INPUT_DAYS = os.environ.get("INPUT_DAYS", "").strip()

BASE_URL = "https://fr24api.flightradar24.com/api"
TARGETS_FILE = "history_targets.json"
MAX_CHUNK_DAYS = 10  # FR24 API 單次查詢上限為 14 天，安全切分為每段 10 天


def to_taipei_str(utc_iso_str: str) -> str:
    if not utc_iso_str:
        return "無紀錄"
    try:
        clean_str = utc_iso_str.replace("Z", "+00:00")
        dt_utc = datetime.fromisoformat(clean_str)
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        dt_tpe = dt_utc.astimezone(timezone(timedelta(hours=8)))
        return dt_tpe.strftime("%Y-%m-%d %H:%M (TST)")
    except Exception:
        return utc_iso_str


def load_config() -> tuple[list, int]:
    """讀取設定：若手動觸發時有填入註冊號則優先使用，否則讀取 history_targets.json"""
    days = 30
    regs = []

    if os.path.exists(TARGETS_FILE):
        with open(TARGETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        days = int(data.get("days", 30))
        regs = [r.strip().upper() for r in data.get("registrations", []) if r.strip()]

    if INPUT_REG:
        regs = [r.strip().upper() for r in INPUT_REG.split(",") if r.strip()]
    if INPUT_DAYS.isdigit():
        days = int(INPUT_DAYS)

    return regs[:15], days


def call_fr24_api(endpoint: str, params: dict):
    query_string = urllib.parse.urlencode(params)
    url = f"{BASE_URL}{endpoint}?{query_string}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {FR24_TOKEN}",
            "Accept": "application/json",
            "Accept-Version": "v1",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"[API Error] HTTP {e.code}: {e.read().decode('utf-8', errors='ignore')}")
        return None
    except Exception as e:
        print(f"[Request Error] {e}")
        return None


def fetch_history_chunked(regs: list, total_days: int) -> list:
    """將 N 天切分為多段呼叫 /flight-summary/full，並以 fr24_id 去除重複航段"""
    now_utc = datetime.now(timezone.utc)
    target_start = now_utc - timedelta(days=total_days)
    cursor_end = now_utc

    all_flights = []
    seen_ids = set()

    while cursor_end > target_start:
        cursor_start = max(target_start, cursor_end - timedelta(days=MAX_CHUNK_DAYS))
        params = {
            "registrations": ",".join(regs),
            "flight_datetime_from": cursor_start.strftime("%Y-%m-%dT%H:%M:%S"),
            "flight_datetime_to": cursor_end.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        print(f"查詢區間：{params['flight_datetime_from']} ~ {params['flight_datetime_to']}")
        res = call_fr24_api("/flight-summary/full", params)

        if res and "data" in res:
            for f in res["data"]:
                fid = f.get("fr24_id") or f"{f.get('reg')}_{f.get('first_seen')}"
                if fid not in seen_ids:
                    seen_ids.add(fid)
                    all_flights.append(f)

        cursor_end = cursor_start
        if cursor_end > target_start:
            time.sleep(1)

    return all_flights


def send_notification(message: str) -> None:
    if not WEBHOOK_URL:
        print(f"[模擬通知]\n{message}")
        return

    chunks = []
    current = ""
    for line in message.splitlines(keepends=True):
        if len(current) + len(line) > 1900:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)

    for idx, chunk in enumerate(chunks, 1):
        data = json.dumps({"content": chunk}).encode("utf-8")
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "FR24-Tracker/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(f"[通知發送成功 ({idx}/{len(chunks)})] HTTP {resp.status}")
        except Exception as e:
            print(f"[通知發送失敗 ({idx}/{len(chunks)})] {e}")
        if idx < len(chunks):
            time.sleep(0.5)


def write_github_summary(markdown_text: str) -> None:
    """將完整 30 天報表寫入 GitHub Actions 執行頁面的 Summary 區塊"""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open
