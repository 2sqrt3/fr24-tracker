import os
import re
import json
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone, timedelta

FR24_TOKEN = os.environ.get("FR24_API_TOKEN", "")
WEBHOOK_URL = os.environ.get("NOTIFY_WEBHOOK_URL", "")
INPUT_QUERY = os.environ.get("INPUT_QUERY", "").strip()
INPUT_TYPE = os.environ.get("INPUT_TYPE", "auto").strip().lower()
INPUT_DAYS = os.environ.get("INPUT_DAYS", "").strip()

BASE_URL = "https://fr24api.flightradar24.com/api"
TARGETS_FILE = "flight_targets.json"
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


def is_icao_callsign(code: str) -> bool:
    """3 碼英文字母開頭接數字（如 ANA9415、CAL100）判定為 ICAO 呼號"""
    return bool(re.match(r"^[A-Z]{3}\d", code))


def load_config() -> tuple[list, list, int]:
    """讀取設定：若手動觸發有填入查詢目標則優先使用，否則讀取 flight_targets.json"""
    days = 30
    callsigns = []
    flights = []

    if os.path.exists(TARGETS_FILE):
        with open(TARGETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        days = int(data.get("days", 30))
        callsigns = [c.strip().upper() for c in data.get("callsigns", []) if c.strip()]
        flights = [fl.strip().upper() for fl in data.get("flights", []) if fl.strip()]

    if INPUT_QUERY:
        callsigns = []
        flights = []
        items = [x.strip().upper() for x in INPUT_QUERY.split(",") if x.strip()]
        for item in items:
            if INPUT_TYPE == "callsigns":
                callsigns.append(item)
            elif INPUT_TYPE == "flights":
                flights.append(item)
            else:
                if is_icao_callsign(item):
                    callsigns.append(item)
                else:
                    flights.append(item)

    if INPUT_DAYS.isdigit():
        days = int(INPUT_DAYS)

    return callsigns[:15], flights[:15], days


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


def fetch_history_chunked(param_key: str, targets: list, total_days: int) -> list:
    """依 param_key（callsigns 或 flights）分段回溯 N 天紀錄並以 fr24_id 去重"""
    if not targets:
        return []

    now_utc = datetime.now(timezone.utc)
    target_start = now_utc - timedelta(days=total_days)
    cursor_end = now_utc

    all_flights = []
    seen_ids = set()

    while cursor_end > target_start:
        cursor_start = max(target_start, cursor_end - timedelta(days=MAX_CHUNK_DAYS))
        params = {
            param_key: ",".join(targets),
            "flight_datetime_from": cursor_start.strftime("%Y-%m-%dT%H:%M:%S"),
            "flight_datetime_to": cursor_end.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        print(f"[{param_key}] 查詢區間：{params['flight_datetime_from']} ~ {params['flight_datetime_to']}")
        res = call_fr24_api("/flight-summary/full", params)

        if res and "data" in res:
            for f in res["data"]:
                fid = f.get("fr24_id") or f"{f.get('callsign')}_{f.get('first_seen')}"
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
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown_text + "\n")


def format_section(label: str, matched_flights: list, days: int, webhook_lines: list, summary_md: list) -> None:
    if not matched_flights:
        webhook_lines.append(f"\n• **`{label}`**：過去 {days} 天無飛行紀錄")
        summary_md.append(f"## `{label}`\n過去 {days} 天無飛行紀錄。\n")
        return

    matched_flights.sort(
        key=lambda x: x.get("datetime_takeoff") or x.get("first_seen") or "",
        reverse=True,
    )

    webhook_lines.append(f"\n• **`{label}`**（共 `{len(matched_flights)}` 趟）")
    summary_md.append(
        f"## `{label}`（共 {len(matched_flights)} 趟）\n"
        "| 航班號 / 呼號 | 執飛註冊號 | 機型 | 航線 | 起飛時間 (TST) | 降落/最後訊號 (TST) | 狀態 |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |"
    )

    for f in matched_flights:
        flight_no = f.get("flight") or "-"
        callsign = f.get("callsign") or "-"
        reg = f.get("reg") or "未知"
        ac_type = f.get("type") or "未知"
        orig = f.get("orig_iata") or f.get("orig_icao") or f.get("origin_icao") or "未知"
        dest = f.get("dest_iata") or f.get("dest_icao") or f.get("destination_icao") or "未知"
        takeoff = to_taipei_str(f.get("datetime_takeoff") or f.get("first_seen"))
        landed = to_taipei_str(f.get("datetime_landed") or f.get("last_seen"))
        status = "已降落" if f.get("flight_ended") else "飛行中"

        webhook_lines.append(
            f"  └ `{takeoff[:16]}`｜`{reg}`（`{ac_type}`）｜`{orig} → {dest}`"
        )
        summary_md.append(
            f"| `{flight_no}` / `{callsign}` | `{reg}` | `{ac_type}` | `{orig} → {dest}` | {takeoff} | {landed} | {status} |"
        )

    summary_md.append("")


def main() -> None:
    if not FR24_TOKEN:
        raise ValueError("缺少 FR24_API_TOKEN 環境變數")

    callsigns, flights, days = load_config()
    if not callsigns and not flights:
        print(f"{TARGETS_FILE} 清單為空且未手動輸入目標，結束執行。")
        return

    print(f"開始查詢過去 {days} 天航班紀錄｜Callsigns: {callsigns}｜Flights: {flights}")

    callsign_results = fetch_history_chunked("callsigns", callsigns, days)
    flight_results = fetch_history_chunked("flights", flights, days)

    webhook_lines = [f"**FR24 過去 {days} 天航班紀錄報告**"]
    summary_md = [f"# FR24 過去 {days} 天航班紀錄報告\n"]

    for cs in callsigns:
        matched = [f for f in callsign_results if (f.get("callsign") or "").upper() == cs]
        format_section(cs, matched, days, webhook_lines, summary_md)

    for fl in flights:
        matched = [f for f in flight_results if (f.get("flight") or "").upper() == fl]
        format_section(fl, matched, days, webhook_lines, summary_md)

    write_github_summary("\n".join(summary_md))
    send_notification("\n".join(webhook_lines))


if __name__ == "__main__":
    main()
