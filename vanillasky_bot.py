import os
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

URL = "https://ticket.vanillasky.ge/en/tickets"
ORIGIN = "Natakhtari"
# Основные направления из Natakhtari — Mestia, Batumi, Ambrolauri;
# Kutaisi добавлен на случай, если откроют прямой рейс.
DESTINATIONS = ["Mestia", "Batumi", "Ambrolauri", "Kutaisi"]

DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "30"))
ADULTS = int(os.getenv("ADULTS", "1"))
SEND_ONLY_NEW = os.getenv("SEND_ONLY_NEW", "true").lower() == "true"
STATE_FILE = Path("vanillasky_seen.json")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[WARN] Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID. Сообщение:\n" + text)
        return
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    # Telegram ограничивает длину сообщения 4096 символами
    for i in range(0, len(text), 3900):
        resp = requests.post(
            api_url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text[i : i + 3900],
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        resp.raise_for_status()


def load_seen() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def save_seen(seen: set[str]) -> None:
    STATE_FILE.write_text(
        json.dumps(sorted(seen), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def select_option_by_text(page, container_selector: str, option_text: str) -> bool:
    """Пробует выбрать пункт либо через нативный <select>, либо через кастомный dropdown."""
    try:
        selects = page.locator(f"{container_selector} select")
        if selects.count() > 0:
            selects.first.select_option(label=option_text)
            return True
    except Exception:
        pass

    try:
        page.locator(container_selector).first.click(timeout=5000)
        page.wait_for_timeout(400)
        opt = page.get_by_text(option_text, exact=True).last
        opt.click(timeout=5000)
        return True
    except Exception:
        return False


def pick_date_in_calendar(page, date_obj: datetime) -> bool:
    """
    Пытается выбрать конкретную дату в открытом календаре.
    Возвращает False, если дата недоступна (disabled).
    """
    day_str = str(date_obj.day)
    # Ищем кнопку/ячейку дня, которая не disabled
    candidates = page.locator(
        f"td:not(.disabled):not(.ui-state-disabled) a, "
        f"td:not(.disabled):not(.ui-state-disabled) button, "
        f".day:not(.disabled):not(.off)"
    )
    count = candidates.count()
    for i in range(count):
        el = candidates.nth(i)
        if el.inner_text().strip() == day_str and el.is_visible():
            el.click()
            return True
    return False


def has_bookable_flight(body_text: str) -> dict | None:
    """
    Проверяет текст результатов поиска:
    если есть цена (GEL / ₾) и время рейса (HH:MM) — значит билет доступен к бронированию.
    """
    prices = re.findall(r"\b\d{2,4}(?:[.,]\d{1,2})?\s*(?:GEL|₾)\b", body_text, re.IGNORECASE)
    times = re.findall(r"\b\d{1,2}:\d{2}\b", body_text)
    if prices and times:
        return {
            "prices": sorted(set(prices)),
            "times": sorted(set(times)),
        }
    return None


def check_tickets() -> list[dict]:
    found = []
    today = datetime.now().date()
    dates_to_check = [today + timedelta(days=i) for i in range(DAYS_AHEAD)]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        for dest in DESTINATIONS:
            print(f"[INFO] Проверка направления: {ORIGIN} -> {dest}")
            try:
                page.goto(URL, wait_until="networkidle", timeout=45000)
                page.wait_for_timeout(1500)

                # 1. Выбираем "One way"
                one_way = page.get_by_text("One way", exact=False)
                if one_way.count() > 0:
                    one_way.first.click()
                    page.wait_for_timeout(300)

                # 2. Выбираем пункт отправления и назначения
                # (если структура формы отличается, в логах и debug-скриншоте будет видно)
                page.get_by_text("Online", exact=True).first.click(timeout=5000)
                page.wait_for_timeout(300)
                page.get_by_text(ORIGIN, exact=True).last.click(timeout=5000)
                page.wait_for_timeout(500)

                # Второй селектор "To"
                page.get_by_text(dest, exact=True).last.click(timeout=5000)
                page.wait_for_timeout(500)

                # 3. Сохраняем скриншот формы для отладки (только один раз на направление)
                page.screenshot(path=f"debug_{dest}.png")

                # 4. Проверяем доступные даты в календаре
                for d in dates_to_check:
                    date_str = d.strftime("%Y-%m-%d")
                    try:
                        # Открываем календарь (обычно клик по полю даты)
                        date_input = page.locator("input[type='text'], .date-picker, .departure-date").first
                        if date_input.count() > 0 and date_input.is_visible():
                            date_input.click()
                            page.wait_for_timeout(300)

                        # Кликаем по доступной дате, если она активна
                        if not pick_date_in_calendar(page, d):
                            continue

                        # Нажимаем Apply, если есть кнопка подтверждения календаря
                        apply_btn = page.get_by_role("button", name=re.compile("apply", re.I))
                        if apply_btn.count() > 0 and apply_btn.first.is_visible():
                            apply_btn.first.click()
                            page.wait_for_timeout(200)

                        # Нажимаем кнопку поиска (лупа / Search)
                        search_btn = page.locator(
                            "button[type='submit'], input[type='submit'], .search-btn, button:has(svg)"
                        ).last
                        search_btn.click(timeout=5000)
                        page.wait_for_timeout(2500)

                        body_text = page.locator("body").inner_text()
                        flight_info = has_bookable_flight(body_text)
                        if flight_info:
                            item = {
                                "key": f"{ORIGIN}-{dest}-{date_str}-{','.join(flight_info['times'])}",
                                "from": ORIGIN,
                                "to": dest,
                                "date": date_str,
                                "times": flight_info["times"],
                                "prices": flight_info["prices"],
                            }
                            found.append(item)
                            print(f"[FOUND] {item}")
                    except PlaywrightTimeoutError:
                        continue
                    except Exception as e:
                        print(f"[WARN] Ошибка на {dest} ({date_str}): {e}")
                        continue

            except Exception as e:
                print(f"[ERROR] Не удалось проверить {dest}: {e}")
                try:
                    page.screenshot(path=f"debug_error_{dest}.png")
                except Exception:
                    pass

        browser.close()
    return found


def main():
    flights = check_tickets()
    if not flights:
        print("[INFO] Доступных билетов не найдено.")
        return

    seen = load_seen()
    to_notify = [f for f in flights if f["key"] not in seen] if SEND_ONLY_NEW else flights

    if not to_notify:
        print("[INFO] Новых билетов нет (все уже отправлялись ранее).")
        return

    lines = ["✈️ Найдены доступные билеты Vanilla Sky из Натахтари:\n"]
    for f in to_notify:
        times = ", ".join(f["times"])
        prices = ", ".join(f["prices"])
        lines.append(f"• {f['from']} → {f['to']} | {f['date']}\n  Время: {times} | Цена: {prices}")

    lines.append(f"\nБронирование: {URL}")
    send_telegram("\n".join(lines))

    seen.update(f["key"] for f in flights)
    save_seen(seen)


if __name__ == "__main__":
    main()
