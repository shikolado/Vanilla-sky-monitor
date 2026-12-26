import asyncio
import hashlib
import json
import os
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin

import httpx
from playwright.async_api import async_playwright

BASE_URL = os.getenv("VANILLASKY_URL", "https://ticket.vanillasky.ge/en/tickets")
ORIGIN = os.getenv("ORIGIN_CITY", "Natakhtari")
DESTINATIONS = [
    d.strip()
    for d in os.getenv("DESTINATIONS", "Mestia,Ambrolauri,Batumi,Kutaisi").split(",")
    if d.strip()
]
DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "30"))
PASSENGERS = int(os.getenv("PASSENGERS", "1"))
SEND_ONLY_NEW = os.getenv("SEND_ONLY_NEW", "true").lower() == "true"
STATE_FILE = Path(os.getenv("STATE_FILE", "vanillasky_seen.json"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def load_seen() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("seen", []))
    except Exception:
        return set()


def save_seen(seen: set[str]) -> None:
    payload = {"seen": sorted(seen)}
    STATE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def make_offer_key(origin: str, dest: str, travel_date: str, summary: str) -> str:
    raw = f"{origin}|{dest}|{travel_date}|{summary}".lower()
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


async def select_or_fill_city(page, keywords: list[str], value: str) -> bool:
    # Пробуем <select>
    selects = page.locator("select")
    for i in range(await selects.count()):
        el = selects.nth(i)
        meta = ((await el.get_attribute("name") or "") + " " + (await el.get_attribute("id") or "")).lower()
        if any(k in meta for k in keywords):
            options = el.locator("option")
            for j in range(await options.count()):
                opt = options.nth(j)
                txt = (await opt.inner_text()).strip()
                val = (await opt.get_attribute("value") or "").strip()
                if value.lower() in txt.lower() or value.lower() in val.lower():
                    await el.select_option(val or txt)
                    return True

    # Пробуем текстовые поля / autocomplete
    inputs = page.locator("input[type='text'], input:not([type])")
    for i in range(await inputs.count()):
        el = inputs.nth(i)
        meta = (
            (await el.get_attribute("name") or "")
            + " "
            + (await el.get_attribute("id") or "")
            + " "
            + (await el.get_attribute("placeholder") or "")
        ).lower()
        if any(k in meta for k in keywords):
            await el.click()
            await el.fill(value)
            await page.wait_for_timeout(400)
            option = page.locator(f"text=/{re.escape(value)}/i").first
            if await option.count():
                try:
                    await option.click(timeout=1500)
                except Exception:
                    pass
            return True
    return False


async def set_date_field(page, iso_date: str) -> None:
    dmy = f"{iso_date[8:10]}.{iso_date[5:7]}.{iso_date[0:4]}"
    date_inputs = page.locator("input[type='date'], input[name*='date' i], input[id*='date' i], input[placeholder*='date' i]")
    if await date_inputs.count():
        inp = date_inputs.first
        input_type = (await inp.get_attribute("type") or "").lower()
        await inp.fill(iso_date if input_type == "date" else dmy)
        await inp.dispatch_event("change")


async def trigger_search(page) -> None:
    buttons = page.locator("button, input[type='submit'], a[role='button']")
    for i in range(await buttons.count()):
        btn = buttons.nth(i)
        txt = ((await btn.inner_text() if await btn.evaluate("e => e.tagName") != "INPUT" else await btn.get_attribute("value")) or "").lower()
        if any(w in txt for w in ("search", "find", "check", "поиск", "найти", "submit")):
            await btn.click()
            return
    # Иконка лупы / сабмит формы
    submit = page.locator("form button, form input[type='submit'], .fa-search, [class*='search']").first
    if await submit.count():
        await submit.click()


async def extract_results(page) -> list[str]:
    await page.wait_for_timeout(1500)
    body_text = await page.inner_text("body")
    lines = [re.sub(r"\s+", " ", line).strip() for line in body_text.splitlines()]
    lines = [line for line in lines if line]

    offers = []
    time_price_re = re.compile(r"(\b\d{1,2}:\d{2}\b.*(\d+\s*(GEL|₾|USD|\$))|(\d+\s*(GEL|₾|USD|\$)).*\b\d{1,2}:\d{2}\b)", re.I)
    for line in lines:
        if time_price_re.search(line) and len(line) < 220:
            offers.append(line)

    # Дедупликация с сохранением порядка
    return list(dict.fromkeys(offers))


async def check_route_date(page, origin: str, dest: str, travel_date: str) -> list[str]:
    await page.goto(BASE_URL, wait_until="domcontentloaded", timeout=45000)
    await page.wait_for_timeout(1200)

    ok_from = await select_or_fill_city(page, ["from", "origin", "depart", "start"], origin)
    ok_to = await select_or_fill_city(page, ["to", "dest", "arriv", "end"], dest)
    await set_date_field(page, travel_date)

    if ok_from or ok_to:
        await trigger_search(page)
        await page.wait_for_load_state("networkidle", timeout=15000)

    offers = await extract_results(page)
    return offers


async def send_telegram(messages: list[str]) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID or not messages:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=20) as client:
        for chunk in messages:
            await client.post(
                url,
                json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk[:4000],
                    "disable_web_page_preview": True,
                },
            )


async def main() -> None:
    seen = load_seen()
    new_findings: list[str] = []
    today = date.today()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(viewport={"width": 1366, "height": 900})
        page = await context.new_page()

        try:
            for dest in DESTINATIONS:
                for offset in range(DAYS_AHEAD):
                    d_str = (today + timedelta(days=offset)).isoformat()
                    try:
                        offers = await check_route_date(page, ORIGIN, dest, d_str)
                    except Exception as exc:
                        print(f"[WARN] {ORIGIN} -> {dest} ({d_str}): {exc}")
                        continue

                    for offer in offers:
                        key = make_offer_key(ORIGIN, dest, d_str, offer)
                        is_new = key not in seen
                        if is_new:
                            seen.add(key)
                        if not SEND_ONLY_NEW or is_new:
                            new_findings.append(f"✈️ {ORIGIN} → {dest} | {d_str}\n{offer}")

            # Сохраняем дебаг-скриншот последнего состояния, если ничего не нашли
            if not new_findings:
                await page.screenshot(path="debug_last.png", full_page=True)
        finally:
            await browser.close()

    save_seen(seen)

    if new_findings:
        # Группируем сообщения пачками по ~15 рейсов
        batches = []
        for i in range(0, len(new_findings), 15):
            batches.append("Vanilla Sky — найдены билеты:\n\n" + "\n\n".join(new_findings[i : i + 15]))
        await send_telegram(batches)
        print(f"Sent {len(new_findings)} offers.")
    else:
        print("No matching offers found.")


if __name__ == "__main__":
    asyncio.run(main())
