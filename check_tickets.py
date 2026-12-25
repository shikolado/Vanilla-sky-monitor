import os
import re
from datetime import date

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ================== НАСТРОЙКИ ==================
YEAR = 2027

OUTBOUND_DATES = [date(YEAR, 2, d) for d in range(10, 15)]  # 10–14 февраля
RETURN_DATES = [date(YEAR, 2, d) for d in range(15, 20)]    # 15–19 февраля

# 4 ночи = 5 дней включительно, 5 ночей = 6 дней включительно
ALLOWED_NIGHTS = {4, 5}

SEARCH_URL = "https://ticket.vanillasky.ge/en/tickets"

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
ALWAYS_NOTIFY = os.environ.get("ALWAYS_NOTIFY", "true").lower() == "true"
# ===============================================


def send_telegram(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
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


def check_one_way_date(page, origin: str, destination: str, target_date: date) -> dict:
    page.goto(SEARCH_URL, wait_until="networkidle", timeout=45000)
    page.wait_for_timeout(1200)

    one_way = page.get_by_text("One way", exact=False)
    if one_way.count() > 0:
        one_way.first.click()
        page.wait_for_timeout(400)

    select_city(page, 0, origin)
    page.wait_for_timeout(300)
    select_city(page, 1, destination)
    page.wait_for_timeout(300)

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
        raise RuntimeError("Не найдено поле ввода даты на странице.")

    search_btn = page.locator(
        "button[type='submit'], input[type='submit'], .search-btn, button:has-text('Search')"
    )
    if search_btn.count() > 0:
        search_btn.first.click()
    else:
        raise RuntimeError("Не найдена кнопка поиска билетов.")

    try:
        page.wait_for_load_state("networkidle", timeout=25000)
    except PlaywrightTimeoutError:
        pass
    page.wait_for_timeout(1500)

    body_text = page.inner_text("body")
    lower_text = body_text.lower()

    no_tickets_markers = [
        "there are no available tickets",
        "no available tickets",
        "please choose different dates",
        "нет доступных билетов",
    ]
    if any(m in lower_text for m in no_tickets_markers):
        return {"available": False, "details": "Нет билетов"}

    prices = re.findall(r"\b\d+(?:[.,]\d{1,2})?\s*(?:GEL|₾|lari)", body_text, flags=re.I)
    times = re.findall(r"\b\d{1,2}:\d{2}\b", body_text)

    if prices or ("flights-form" in page.url and len(times) >= 1):
        info_parts = []
        if times:
            info_parts.append(f"время: {', '.join(dict.fromkeys(times[:4]))}")
        if prices:
            info_parts.append(f"цена: {', '.join(dict.fromkeys(prices[:2]))}")
        return {
            "available": True,
            "details": " | ".join(info_parts) if info_parts else "Есть рейс",
        }

    return {"available": False, "details": "Не удалось подтвердить наличие"}


def find_tour_combos(outbound_res: dict, return_res: dict) -> list[dict]:
    combos = []
    for d_out in OUTBOUND_DATES:
        if not outbound_res.get(d_out.isoformat(), {}).get("available"):
            continue
        for d_ret in RETURN_DATES:
            if not return_res.get(d_ret.isoformat(), {}).get("available"):
                continue
            nights = (d_ret - d_out).days
            if nights in ALLOWED_NIGHTS:
                combos.append(
                    {
                        "out": d_out.isoformat(),
                        "ret": d_ret.isoformat(),
                        "nights": nights,
                        "days": nights + 1,
                        "out_info": outbound_res[d_out.isoformat()]["details"],
                        "ret_info": return_res[d_ret.isoformat()]["details"],
                    }
                )
    return combos


def main() -> None:
    outbound_res = {}
    return_res = {}
    errors = []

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

        for d in OUTBOUND_DATES:
            try:
                outbound_res[d.isoformat()] = check_one_way_date(
                    page, "Natakhtari", "Mestia", d
                )
            except Exception as e:
                errors.append(f"Туда {d}: {e}")
                outbound_res[d.isoformat()] = {"available": False, "details": str(e)}

        for d in RETURN_DATES:
            try:
                return_res[d.isoformat()] = check_one_way_date(
                    page, "Mestia", "Natakhtari", d
                )
            except Exception as e:
                errors.append(f"Обратно {d}: {e}")
                return_res[d.isoformat()] = {"available": False, "details": str(e)}

        browser.close()

    combos = find_tour_combos(outbound_res, return_res)

    if combos or ALWAYS_NOTIFY:
        lines = ["✈️ <b>Vanilla Sky: Местиа (проверка каждые 15 мин)</b>\n"]

        if combos:
            lines.append("<b>✅ Найдены связки на 5–6 дней:</b>")
            for c in combos:
                d_out = date.fromisoformat(c["out"]).strftime("%d.%m")
                d_ret = date.fromisoformat(c["ret"]).strftime("%d.%m")
                lines.append(
                    f"• <b>{d_out} → {d_ret}</b> ({c['days']} дн. / {c['nights']} ноч.)\n"
                    f"  Туда: {c['out_info']}\n"
                    f"  Обратно: {c['ret_info']}"
                )
        else:
            lines.append("Подходящих связок туда + обратно на 5–6 дней пока нет.")

        open_out = [
            date.fromisoformat(k).strftime("%d.%m")
            for k, v in outbound_res.items()
            if v.get("available")
        ]
        open_ret = [
            date.fromisoformat(k).strftime("%d.%m")
            for k, v in return_res.items()
            if v.get("available")
        ]
        if open_out or open_ret:
            lines.append("\n<b>Доступные даты по отдельности:</b>")
            lines.append(f"Туда (10–14.02): {', '.join(open_out) or 'нет'}")
            lines.append(f"Обратно (15–19.02): {', '.join(open_ret) or 'нет'}")

        if errors:
            lines.append(
                f"\n⚠️ Ошибок при проверке: {len(errors)} (откройте логи в GitHub Actions)"
            )

        lines.append(f'\n<a href="{SEARCH_URL}">Открыть Vanilla Sky</a>')
        send_telegram("\n".join(lines))
        print("Отчёт отправлен в Telegram.")
    else:
        print("Билетов нет, отправка отключена.")


if __name__ == "__main__":
    main()
