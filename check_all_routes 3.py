"""Проверка билетов Vanilla Sky по всем направлениям из Натахтари и обратно.

Статусы: yes (есть рейс), no (нет билетов), unknown (проверить не удалось).
Скрипт только проверяет наличие, ничего не бронирует и не покупает.
"""
import html
import os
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
PASSENGERS = int(os.environ.get("PASSENGERS") or 1)  # сколько взрослых
DEBUG_DIR = Path("debug")
MAX_FAILURES_IN_ROW = 8

NO_TICKETS = ("there are no available tickets", "no available tickets",
              "please choose different dates")


def save_debug(page, name: str) -> None:
    DEBUG_DIR.mkdir(exist_ok=True)
    try:
        (DEBUG_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=True)
    except Exception as e:
        print(f"Не удалось сохранить отладку: {e}")


def selected(select) -> str:
    return select.evaluate("s => s.selectedIndex < 0 ? '' : s.options[s.selectedIndex].text.trim()")


def choose_cities(page, origin: str, destination: str) -> None:
    """Выбирает города и проверяет, что выбор не сбросился."""
    # Номера списков запоминаем сразу: после выбора «откуда» сайт может менять варианты
    indexes = page.locator("select").evaluate_all(
        "(all, hub) => all.flatMap((s, i) => [...s.options].some(o => o.text.trim() === hub) ? [i] : [])",
        HUB,
    )
    if len(indexes) < 2:
        raise RuntimeError("не найдены списки городов")
    src, dst = (page.locator("select").nth(i) for i in indexes[:2])
    for _ in range(3):
        for select, city in ((src, origin), (dst, destination)):
            if selected(select) != city:
                select.select_option(label=city)
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(1000)
        if (selected(src), selected(dst)) == (origin, destination):
            return
    raise RuntimeError(f"не удалось выбрать {origin} -> {destination}")


def read_cards(page) -> list[dict]:
    """Карточки рейсов на странице результатов."""
    return page.locator(".flight-item-label").evaluate_all("""cards => cards.map(c => {
        const clean = e => e ? e.textContent.replace(/\\s+/g, ' ').trim() : '';
        const day = clean(c.querySelector('.flight-dates .flight-item-small'));
        const city = sel => clean(c.querySelector(sel))
            .replace(clean(c.querySelector(sel + ' .flight-item-small')), '').trim();
        return {
            date: day,
            time: clean(c.querySelector('.flight-dates')).replace(day, '').trim(),
            from: city('.flight-item-dep'),
            to: city('.flight-item-arr'),
            price: clean(c.querySelector('.gel')),
        };
    })""")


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


def set_passengers(page) -> None:
    """Ставит число взрослых: при 0 сайт показывает и рейсы без свободных мест."""
    value = page.evaluate("""count => {
        const fields = [...document.querySelectorAll(
            'select, input:not([type=submit]):not([type=checkbox]):not([type=radio])')];
        const named = f => /adult/i.test(`${f.name} ${f.id} ${f.dataset.drupalSelector || ''}`);
        let field = fields.find(named);
        if (!field) {
            // ищем по подписи «Adult»: ближайший блок, где ровно одно поле
            const label = [...document.querySelectorAll('label, span, div, p')]
                .find(e => !e.children.length && /^\\s*adult/i.test(e.textContent));
            for (let box = label; box && !field; box = box.parentElement) {
                const inside = fields.filter(f => box.contains(f));
                if (inside.length > 1) break;
                field = inside[0];
            }
        }
        if (!field) return null;
        if (field.tagName === 'SELECT') {
            const option = [...field.options].find(o => o.text.trim() === String(count))
                || [...field.options].find(o => o.value === String(count));
            if (!option) return null;
            field.value = option.value;
        } else {
            field.value = String(count);
        }
        field.dispatchEvent(new Event('input', {bubbles: true}));
        field.dispatchEvent(new Event('change', {bubbles: true}));
        return field.tagName === 'SELECT' ? field.options[field.selectedIndex].text.trim() : field.value;
    }""", PASSENGERS)
    if value != str(PASSENGERS):
        raise RuntimeError("не удалось указать число пассажиров")


def check(page, origin: str, destination: str, target: date) -> tuple[str, str]:
    page.goto(SEARCH_URL, wait_until="networkidle", timeout=45000)

    one_way = page.get_by_text("One way", exact=False)
    if one_way.count() > 0:
        one_way.first.click()

    choose_cities(page, origin, destination)
    set_date(page, target)
    set_passengers(page)
    if not (DEBUG_DIR / "form.html").exists():  # форма перед поиском, для сверки
        save_debug(page, "form")

    button = page.locator(
        "form button[type='submit'], form input[type='submit'], button:has-text('Search')"
    )
    if button.count() == 0:
        raise RuntimeError("не найдена кнопка поиска")

    button.first.click()
    try:
        page.wait_for_load_state("networkidle", timeout=25000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    cards = read_cards(page)
    day = f"{target:%B} {target.day}"
    for card in cards:
        if (card["from"], card["to"], card["date"]) == (origin, destination, day):
            return "yes", f"{card['time']}, {card['price']}"
    if any(marker in page.inner_text("body").lower() for marker in NO_TICKETS):
        return "no", ""
    if cards:
        c = cards[0]
        raise RuntimeError(f"сайт показал другое: {c['from']} -> {c['to']}, {c['date']}")
    # Ни рейса, ни сообщения об отсутствии: не угадываем
    raise RuntimeError("страница результатов не распознана")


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
    lines = [f"✈️ <b>Vanilla Sky: все направления, {DAYS_AHEAD} дней, взрослых: {PASSENGERS}</b>"]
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
                except Exception as e:
                    status, info = "unknown", ""
                    error = str(e).splitlines()[0]
                    unknown += 1
                    in_row += 1
                    if unknown <= 3:
                        save_debug(page, f"error_{unknown}")
                checked += 1
                if status == "yes":
                    if (origin, destination) not in found:  # снимок для сверки
                        save_debug(page, f"yes_{origin}_{destination}")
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
