import datetime as dt
import json
import os
import re
from pathlib import Path
from playwright.sync_api import sync_playwright
import requests

ORIGIN = "Natakhtari"
DESTINATIONS = ["Mestia", "Batumi", "Ambrolauri"]

NO_SEATS_RE = re.compile(
    r"no flights|sold out|not available|no seats|0 seats|ადგილი არ არის|რეისი არ არის|нет рейс|мест нет",
    re.I,
)
RESERVE_RE = re.compile(
    r"select|book|reserve|continue|gel\s*\d+|\d+\s*gel|ავირჩიო|დაჯავშნა",
    re.I,
)


def send_tg(token: str, chat_id: str, text: str) -> None:
    if not token or not chat_id:
        return
    for i in range(0, len(text), 3900):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text[i : i + 3900]},
            timeout=30,
        )
        r.raise_for_status()


def main() -> None:
    token = os.getenv("VS_BOT_TOKEN", "")
    chat_id = os.getenv("VS_CHAT_ID", "")
    base_url = os.getenv("VS_URL", "https://ticket.vanillasky.ge").rstrip("/")
    pax = int(os.getenv("VS_PAX", "1"))
    days = int(os.getenv("VS_DAYS", "14"))
    always_notify = os.getenv("VS_ALWAYS_NOTIFY", "false").lower() in {"1", "true", "yes"}

    state_path = Path(".state_vanilla/snap.json")
    shots_dir = Path("vs_artifacts/shots")
    prev = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    curr: dict[str, str] = {}
    alerts: list[str] = []

    dates = [(dt.date.today() + dt.timedelta(days=i)).isoformat() for i in range(days)]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        for dest in DESTINATIONS:
            for d in dates:
                url = f"{base_url}/?from={ORIGIN}&to={dest}&date={d}&pax={pax}"
                key = f"{ORIGIN}->{dest}|{d}|pax={pax}"
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=35000)
                    page.wait_for_timeout(2000)
                    body = re.sub(r"\s+", " ", page.locator("body").inner_text(timeout=10000))
                    if NO_SEATS_RE.search(body):
                        status = "NO_SEATS"
                    elif RESERVE_RE.search(body):
                        status = "CAN_RESERVE"
                        shots_dir.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(shots_dir / f"{dest}_{d}.png"), full_page=True)
                    else:
                        status = "UNKNOWN"
                except Exception:
                    status = "ERROR"

                curr[key] = status
                if status == "CAN_RESERVE" and (prev.get(key) != "CAN_RESERVE" or always_notify):
                    alerts.append(f"• {ORIGIN} -> {dest} — {d} (pax={pax})\n  {url}")

        browser.close()

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(curr, ensure_ascii=False, indent=2), encoding="utf-8")

    if alerts:
        send_tg(token, chat_id, "✈️ Есть признаки резерва:\n" + "\n".join(alerts[:30]))
    elif always_notify:
        send_tg(
            token,
            chat_id,
            f"ℹ️ Резерв={sum(v=='CAN_RESERVE' for v in curr.values())}, "
            f"нет={sum(v=='NO_SEATS' for v in curr.values())}, "
            f"unknown/err={sum(v in {'UNKNOWN','ERROR'} for v in curr.values())}",
        )


if __name__ == "__main__":
    main()
