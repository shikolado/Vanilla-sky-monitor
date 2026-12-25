import os
import re
from datetime import date, timedelta

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

# ================== НАСТРОЙКИ ==================
DESTINATIONS = ["Mestia", "Batumi", "Ambrolauri"]
ORIGIN = "Natakhtari"

START_DATE = date.today()
DAYS_AHEAD = 14
DATES_TO_CHECK = [START_DATE + timedelta(days=i) for i in range(DAYS_AHEAD)]

SEARCH_URL = "https://ticket.vanillasky.ge/en/tickets"

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ALWAYS_NOTIFY = os.environ.get("ALWAYS_NOTIFY", "false").lower() == "true"
NOTIFY_ON_ERRORS = os.environ.get("NOTIFY_ON_ERRORS", "true").lower() == "true"
# ===============================================


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    for i in range(0, len(text), 3900):
        chunk = text[i : i + 3900]
        payload = {
            "chat_id": CHAT_ID,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        resp = requests.post(url, json=payload, timeout=20)
        resp.raise_for_status()


def select_city(page, select_index: int, city_name: str) -> None:
    selects = page.locator("select")
    if selects.count() > select_index:
        sel = selects.nth(select_index)
        if sel.is_visible():
            sel.select_option(label=city_name)
            return

    options = page.get_by_text(city_name, exact=True)
    if options.count() > select_index:
        options.nth(select_index).click()
    elif options.count() > 0:
        options.first.click()


def check_one_way(page, origin: str, destination: str, target_date: date) -> dict:
    page.goto(SEARCH_URL, wait_until="networkidle", timeout=45000)
    page.wait_for_timeout(1000)

    one_way = page.get_by_text("One way", exact=False)
    if one_way.count() > 0:
        one_way.first.click()
        page.wait_for_timeout(300)

    select_city(page, 0, origin)
    page.wait_for_timeout(250)
    select_city(page, 1, destination)
    page.wait_for_timeout(250)

    date_str_iso = target_date.strftime("%Y-%m-%d")
    date_str_dmy = target_date.strftime("%d.%m.%Y")

    date_inputs = page.locator(
        "input[type='date'], input[name*='date'], input[id*='date'], input.datepicker"
    )
    if date_inputs.count() > 0:
        inp = date_inputs.first
        inp.click()
        page.evaluate(
            """([el, valIso, valDmy]) => {
                el.removeAttribute('readonly');
                el.value = el.type === 'date' ? valIso : valDmy;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }""",
            [inp.element_handle(), date_str_iso, date_str_dmy],
        )
    else:
        raise RuntimeError("Не найдено поле даты")

    search_btn = page.locator(
        "button[type='submit'], input[type='submit'], .search-btn, button:has-text('Search')"
    )
    if search_btn.count() > 0:
        search_btn.first.click()
    else:
        raise RuntimeError("Не найдена кнопка поиска")

    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1200)

    body_text = page.inner_text("body")
    lower_text = body_text.lower()

    no_tickets_markers = [
        "there are no available tickets",
        "no available tickets",
        "please choose different dates",
        "нет доступных билетов",
    ]
    if any(m in lower_text for m in no_tickets_markers):
        return {"available": False, "details": ""}

    prices = re.findall(r"\b\d+(?:[.,]\d{1,2})?\s*(?:GEL|₾|lari)", body_text, flags=re.I)
    times = re.findall(r"\b\d{1,2}:\d{2}\b", body_text)

    if prices or ("flights-form" in page.url and len(times) >= 1):
        parts = []
        if times:
            parts.append(", ".join(dict.fromkeys(times[:3])))
        if prices:
            parts.append(", ".join(dict.fromkeys(prices[:2])))
        return {"available": True, "details": " | ".join(parts) or "есть рейс"}

    return {"available": False, "details": ""}


def main() -> None:
    print(
        f"Checking {len(DATES_TO_CHECK)} dates: "
        f"{DATES_TO_CHECK[0]} .. {DATES_TO_CHECK[-1]} for {ORIGIN}"
    )

    found = {dest: [] for dest in DESTINATIONS}
    errors = 0
    error_samples = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        for dest in DESTINATIONS:
            for d in DATES_TO_CHECK:
                try:
                    res = check_one_way(page, ORIGIN, dest, d)
                    if res["available"]:
                        found[dest].append(f"{d.strftime('%d.%m')} ({res['details']})")
                except Exception as e:
                    errors += 1
                    msg = f"{ORIGIN}->{dest} {d}: {e}"
                    print(f"ERROR {msg}")
                    if len(error_samples) < 5:
                        error_samples.append(msg)

        browser.close()

    total_found = sum(len(v) for v in found.values())
    should_notify = total_found > 0 or ALWAYS_NOTIFY or (NOTIFY_ON_ERRORS and errors > 0)

    if should_notify:
        lines = [
            f"🛫 <b>Vanilla Sky: все рейсы из {ORIGIN}</b>",
            f"Период: {DATES_TO_CHECK[0].strftime('%d.%m')} — {DATES_TO_CHECK[-1].strftime('%d.%m')} ({DAYS_AHEAD} дн.)\n",
        ]
        if total_found > 0:
            for dest, items in found.items():
                if items:
                    lines.append(f"<b>→ {dest}:</b>")
                    for item in items:
                        lines.append(f"  • {item}")
                    lines.append("")
        else:
            lines.append(f"На ближайшие {DAYS_AHEAD} дней билетов из Натахтари не найдено.")

        if errors:
            lines.append(f"⚠️ Ошибок: {errors}")
            for sample in error_samples:
                lines.append(f"• <code>{sample}</code>")

        lines.append(f'<a href="{SEARCH_URL}">Открыть Vanilla Sky</a>')
        send_telegram("\n".join(lines))
        print("Отчёт отправлен.")
    else:
        print("Билетов не найдено, сообщение не отправлялось.")


if __name__ == "__main__":
    main()
