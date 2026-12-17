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
TARGET_AIRPORT = "TPE"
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
            time.sleep(1)  # 避免短時間連續請求觸發速率限制

    return all_flights


def send_notification(message: str) -> None:
    if not WEBHOOK_URL:
        print(f"[模擬通知]\n{message}")
        return

    # 依行切分，避免超過 Discord Webhook 2000 字元限制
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
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown_text + "\n")


def main() -> None:
    if not FR24_TOKEN:
        raise ValueError("缺少 FR24_API_TOKEN 環境變數")

    regs, days = load_config()
    if not regs:
        print(f"{TARGETS_FILE} 清單為空且未手動輸入註冊號，結束執行。")
        return

    print(f"開始查詢 {', '.join(regs)} 過去 {days} 天歷史紀錄...")
    all_flights = fetch_history_chunked(regs, days)

    webhook_lines = [f"**FR24 過去 {days} 天歷史紀錄報告**"]
    summary_md = [f"# FR24 過去 {days} 天歷史紀錄報告\n"]

    for reg in regs:
        reg_flights = [f for f in all_flights if (f.get("reg") or "").upper() == reg]
        if not reg_flights:
            webhook_lines.append(f"\n• **`{reg}`**：過去 {days} 天無飛行紀錄")
            summary_md.append(f"## `{reg}`\n過去 {days} 天無飛行紀錄。\n")
            continue

        reg_flights.sort(
            key=lambda x: x.get("datetime_takeoff") or x.get("first_seen") or "",
            reverse=True,
        )

        ac_type = reg_flights[0].get("type") or "未知機型"
        tpe_count = sum(
            1
            for f in reg_flights
            if f.get("orig_iata") == TARGET_AIRPORT or f.get("dest_iata") == TARGET_AIRPORT
        )
        tpe_badge = f"｜進出 {TARGET_AIRPORT} `{tpe_count}` 次" if tpe_count > 0 else ""

        webhook_lines.append(
            f"\n• **`{reg}`**（`{ac_type}`｜共 `{len(reg_flights)}` 趟{tpe_badge}）"
        )
        summary_md.append(
            f"## `{reg}`（{ac_type}｜共 {len(reg_flights)} 趟{tpe_badge}）\n"
            "| 航班號 | 航線 | 起飛時間 (TST) | 降落/最後訊號 (TST) | 狀態 |\n"
            "| :--- | :--- | :--- | :--- | :--- |"
        )

        for f in reg_flights:
            flight_no = f.get("flight") or f.get("callsign") or "無航班號"
            orig = f.get("orig_iata") or "未知"
            dest = f.get("dest_iata") or "未知"
            takeoff = to_taipei_str(f.get("datetime_takeoff") or f.get("first_seen"))
            landed = to_taipei_str(f.get("datetime_landed") or f.get("last_seen"))
            status = "已降落" if f.get("flight_ended") else "飛行中"

            # Webhook 列出每筆精簡紀錄
            webhook_lines.append(f"  └ `{takeoff[:16]}`｜`{flight_no}`（`{orig} → {dest}`）")
            # GitHub Summary 輸出完整表格
            summary_md.append(f"| `{flight_no}` | `{orig} → {dest}` | {takeoff} | {landed} | {status} |")

        summary_md.append("")

    write_github_summary("\n".join(summary_md))
    send_notification("\n".join(webhook_lines))


if __name__ == "__main__":
    main()
