import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

TICKETS_URL = "https://ticket.vanillasky.ge/en/tickets"
ORIGIN = "Natakhtari"
DESTINATIONS = ["Mestia", "Batumi", "Ambrolauri"]
DAYS_AHEAD = 14
STATE_FILE = Path(".cache/last_flights.json")


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        print("ERROR: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is empty", file=sys.stderr)
        sys.exit(1)

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # Режем длинные сообщения под лимит Telegram (4096 символов)
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)] or [text]

    for idx, chunk in enumerate(chunks, start=1):
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        print(f"Telegram chunk {idx}/{len(chunks)} -> HTTP {resp.status_code}: {resp.text}")
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API returned ok=false: {data}")


def select_option_flexible(page, selectors: list[str], value: str) -> bool:
    for sel in selectors:
        loc = page.locator(sel)
        if loc.count() == 0:
            continue
        target = loc.first
        try:
            tag = target.evaluate("el => el.tagName.toLowerCase()")
            if tag == "select":
                options = target.locator("option").all_inner_texts()
                for opt in options:
                    if value.lower() in opt.lower():
                        target.select_option(label=opt.strip())
                        return True
            else:
                target.click()
                option = page.get_by_text(re.compile(value, re.I)).first
                option.click()
                return True
        except Exception:
            continue
    return False


def check_flights() -> list[dict]:
    found: list[dict] = []
    dates = [(date.today() + timedelta(days=i)).isoformat() for i in range(DAYS_AHEAD)]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.set_default_timeout(15000)

        for dest in DESTINATIONS:
            for d in dates:
                try:
                    page.goto(TICKETS_URL, wait_until="domcontentloaded")
                    page.wait_for_timeout(1200)

                    # Пробуем выбрать origin / destination / date по типичным селекторам
                    select_option_flexible(
                        page,
                        ["select[name*='from' i]", "select[id*='from' i]", "select >> nth=0"],
                        ORIGIN,
                    )
                    select_option_flexible(
                        page,
                        ["select[name*='to' i]", "select[id*='to' i]", "select >> nth=1"],
                        dest,
                    )

                    date_inputs = page.locator("input[type='date'], input[name*='date' i], input[id*='date' i]")
                    if date_inputs.count() > 0:
                        date_inputs.first.fill(d)

                    search_btn = page.locator(
                        "button[type='submit'], input[type='submit'], button:has-text('Search'), .search-btn"
                    )
                    if search_btn.count() > 0:
                        search_btn.first.click()
                        page.wait_for_timeout(1800)

                    body_text = re.sub(r"\s+", " ", page.inner_text("body")).strip()
                    no_flights = any(
                        phrase in body_text.lower()
                        for phrase in [
                            "no flights",
                            "not available",
                            "no tickets",
                            "нет рейсов",
                        ]
                    )
                    has_price_or_time = bool(
                        re.search(r"(\b\d{1,2}:\d{2}\b|\bGEL\b|₾)", body_text, re.I)
                    )

                    if not no_flights and has_price_or_time:
                        found.append(
                            {
                                "route": f"{ORIGIN} -> {dest}",
                                "date": d,
                                "snippet": body_text[:220],
                            }
                        )
                except PlaywrightTimeoutError:
                    print(f"Timeout on {ORIGIN} -> {dest} ({d})")
                except Exception as exc:
                    print(f"Error on {ORIGIN} -> {dest} ({d}): {exc}")

        browser.close()

    return found


def load_previous_state() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data)
    except Exception:
        return set()


def save_state(keys: set[str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(sorted(keys), ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    always_notify = os.getenv("ALWAYS_NOTIFY", "false").lower() == "true"
    flights = check_flights()

    current_keys = {f"{item['route']}|{item['date']}" for item in flights}
    prev_keys = load_previous_state()
    new_keys = current_keys - prev_keys

    print(f"Found {len(flights)} slots, new: {len(new_keys)}, ALWAYS_NOTIFY={always_notify}")

    if flights and (new_keys or always_notify):
        lines = [f"Vanilla Sky ({ORIGIN}, ближайшие {DAYS_AHEAD} дн.):"]
        for item in flights:
            mark = "NEW " if f"{item['route']}|{item['date']}" in new_keys else ""
            lines.append(f"• {mark}{item['route']} — {item['date']}")
        send_telegram("\n".join(lines))
    elif always_notify:
        send_telegram(f"Vanilla Sky ({ORIGIN}): рейсов не найдено (проверка прошла).")
    else:
        print("No new flights and ALWAYS_NOTIFY=false -> skipping Telegram.")

    save_state(current_keys)


if __name__ == "__main__":
    main()
