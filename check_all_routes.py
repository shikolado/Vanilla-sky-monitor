"""Проверка билетов Vanilla Sky по всем направлениям из Натахтари и обратно.

Статусы: yes (есть рейс), no (нет билетов), unknown (проверить не удалось).
Скрипт только проверяет наличие, ничего не бронирует и не покупает.
"""
import html
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

SEARCH_URL = os.environ.get("SEARCH_URL", "https://ticket.vanillasky.ge/en/tickets")
HUB = "Natakhtari"
CITIES = ["Mestia", "Ambrolauri", "Batumi"]
ROUTES = [r for c in CITIES for r in ((HUB, c), (c, HUB))]
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD") or 65)
ALWAYS_NOTIFY = os.environ.get("ALWAYS_NOTIFY", "false").lower() == "true"
DEBUG_DIR = Path("debug")
MAX_FAILURES_IN_ROW = 8

NO_TICKETS = ("there are no available tickets", "no available tickets",
              "please choose different dates")
FLIGHT_RE = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d+(?:[.,]\d{1,2})?\s*(?:GEL|₾|lari)", re.I)


def save_debug(page, name: str) -> None:
    DEBUG_DIR.mkdir(exist_ok=True)
    try:
        (DEBUG_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=True)
    except Exception as e:
        print(f"Не удалось сохранить отладку: {e}")


def city_selects(page) -> list:
    """Списки, в вариантах которых есть Натахтари: первый откуда, второй куда."""
    selects = page.locator("select").filter(has=page.locator("option", has_text=HUB))
    if selects.count() < 2:
        raise RuntimeError("не найдены списки городов")
    return [selects.nth(0), selects.nth(1)]


def set_date(page, target: date) -> None:
    inputs = page.locator(
        "input[type='date'], input[name*='date' i], input[id*='date' i], input.datepicker"
    )
    if inputs.count() == 0:
        raise RuntimeError("не найдено поле даты")
    ok = inputs.first.evaluate(
        """(el, [iso, dmy]) => {
            el.removeAttribute('readonly');
            const $ = window.jQuery;
            if ($ && $(el).hasClass('hasDatepicker')) {
                const [y, m, d] = iso.split('-').map(Number);
                $(el).datepicker('setDate', new Date(y, m - 1, d));
            } else {
                el.value = el.type === 'date' ? iso : dmy;
            }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return el.value !== '';
        }""",
        [target.isoformat(), target.strftime("%d.%m.%Y")],
    )
    if not ok:
        raise RuntimeError("дата не установилась")


def check(page, origin: str, destination: str, target: date) -> tuple[str, str]:
    page.goto(SEARCH_URL, wait_until="networkidle", timeout=45000)

    one_way = page.get_by_text("One way", exact=False)
    if one_way.count() > 0:
        one_way.first.click()

    src, dst = city_selects(page)
    src.select_option(label=origin)
    page.wait_for_timeout(300)
    dst.select_option(label=destination)
    set_date(page, target)

    button = page.locator(
        "form button[type='submit'], form input[type='submit'], button:has-text('Search')"
    )
    if button.count() == 0:
        raise RuntimeError("не найдена кнопка поиска")

    before_url = page.url
    before_text = page.inner_text("body")
    button.first.click()
    try:
        page.wait_for_load_state("networkidle", timeout=25000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)
    text = page.inner_text("body")

    if any(marker in text.lower() for marker in NO_TICKETS):
        return "no", ""
    # Считаем только время и цены, появившиеся после поиска
    new = Counter(FLIGHT_RE.findall(text)) - Counter(FLIGHT_RE.findall(before_text))
    if new:
        return "yes", ", ".join(list(new)[:4])
    if page.url == before_url and text == before_text:
        raise RuntimeError("после нажатия поиска страница не изменилась")
    # По правилам сайта: нет цены и времени после поиска = билетов нет
    return "no", ""


def send_telegram(text: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
              "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=20,
    )
    resp.raise_for_status()


def send_long(lines: list[str]) -> None:
    """Telegram принимает не больше 4096 символов в одном сообщении."""
    chunk = ""
    for line in lines:
        if chunk and len(chunk) + len(line) > 3800:
            send_telegram(chunk)
            chunk = ""
        chunk += line + "\n"
    send_telegram(chunk)


def build_report(found: dict, checked: int, unknown: int, total: int, error: str) -> list[str]:
    lines = [f"✈️ <b>Vanilla Sky: все направления, {DAYS_AHEAD} дней вперёд</b>"]
    for origin, destination in ROUTES:
        flights = found.get((origin, destination), [])
        lines.append(f"\n<b>{origin} → {destination}</b>")
        lines += [f"• {d:%d.%m}: {html.escape(info)}" for d, info in flights] or ["нет найденных мест"]
    lines.append(f"\nПроверено: {checked - unknown} из {total}")
    if checked - unknown < total:
        lines.append("⚠️ Часть дат проверить не удалось, это НЕ значит, что билетов нет.")
        lines.append(f"Последняя ошибка: {html.escape(error[:200])}")
    if checked and sum(map(len, found.values())) == checked:
        lines.append("⚠️ «Есть» на все даты подряд: вероятна ошибка проверки, откройте сайт.")
    lines.append(f'\n<a href="{SEARCH_URL}">Открыть Vanilla Sky</a>')
    return lines


def main() -> None:
    today = datetime.now(timezone(timedelta(hours=4))).date()  # время Тбилиси
    dates = [today + timedelta(days=i) for i in range(1, DAYS_AHEAD + 1)]
    total = len(ROUTES) * len(dates)
    found, checked, unknown, in_row, error = {}, 0, 0, 0, ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(locale="en-US").new_page()
        for origin, destination in ROUTES:
            for d in dates:
                if in_row >= MAX_FAILURES_IN_ROW:
                    break
                try:
                    status, info = check(page, origin, destination, d)
                    in_row = 0
                    if checked == unknown:  # первый успешный поиск: снимок для проверки
                        save_debug(page, "first_result")
                except Exception as e:
                    status, info = "unknown", ""
                    error = str(e).splitlines()[0]
                    unknown += 1
                    in_row += 1
                    if unknown <= 3:
                        save_debug(page, f"error_{unknown}")
                checked += 1
                if status == "yes":
                    found.setdefault((origin, destination), []).append((d, info))
                print(f"{origin} -> {destination} {d}: {status} {info or ''}", flush=True)
                page.wait_for_timeout(500)  # не нагружаем сайт
        browser.close()

    failed = checked - unknown < total
    if found or failed or ALWAYS_NOTIFY:
        send_long(build_report(found, checked, unknown, total, error))
    if checked == unknown:
        raise SystemExit(f"Ни одна дата не проверена: {error}")


if __name__ == "__main__":
    main()
