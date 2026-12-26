"""Быстрая проверка билетов Vanilla Sky из Натахтари и обратно (без браузера).

1. Берёт у сайта список дат с рейсами по каждому маршруту.
2. Каждую дату подтверждает формой поиска на PASSENGERS взрослых.
3. Пишет в Telegram только о НОВЫХ датах.
Ничего не бронирует и не покупает.

Разовый запуск:  python check_all_routes.py
Постоянный (свой компьютер или сервер): INTERVAL=180 python check_all_routes.py
"""
import html
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE = os.environ.get("BASE_URL", "https://ticket.vanillasky.ge")
PASSENGERS = int(os.environ.get("PASSENGERS") or 1)
INTERVAL = int(os.environ.get("INTERVAL") or 0)  # 0 = один проход
ALWAYS_NOTIFY = os.environ.get("ALWAYS_NOTIFY", "false").lower() == "true"
STATE_FILE = Path("state.json")
DEBUG_DIR = Path("debug")
WORKERS = 3  # не больше, чтобы не перегружать сайт авиакомпании

CITY_IDS = {"Natakhtari": "7", "Mestia": "6", "Ambrolauri": "2", "Batumi": "4"}
ROUTES = [r for c in ("Mestia", "Ambrolauri", "Batumi")
          for r in (("Natakhtari", c), (c, "Natakhtari"))]
NO_TICKETS = "no available tickets"

# Поездка в Местию: пары «туда + обратно»
OUT_DATES = [date(2027, 2, d).isoformat() for d in range(9, 14)]   # 9–13 февраля
BACK_DATES = [date(2027, 2, d).isoformat() for d in range(15, 21)]  # 15–20 февраля
NIGHTS = {4, 5}


def fetch(session, path: str, **kwargs) -> requests.Response:
    method = "POST" if "data" in kwargs else "GET"
    response = session.request(method, urljoin(BASE, path), timeout=30, **kwargs)
    response.raise_for_status()
    return response


def flight_dates(origin: str, destination: str) -> list[str]:
    """Даты рейсов из календаря сайта (ещё без проверки мест)."""
    data = fetch(requests.Session(),
                 f"/custom/check-flight/{CITY_IDS[origin]}/{CITY_IDS[destination]}").json()
    today = datetime.now(timezone(timedelta(hours=4))).date().isoformat()
    return sorted({d for d in (data.get("to") or []) if d >= today})


def text_of(node, selector: str) -> str:
    found = node.select_one(selector)
    return " ".join(found.get_text(" ").split()) if found else ""


def confirm(origin: str, destination: str, iso: str) -> str | None:
    """Строка «время, цена», если место есть; None, если билетов нет."""
    session = requests.Session()
    fetch(session, "/en/flights-form")
    page = BeautifulSoup(fetch(session, "/en/tickets").text, "html.parser")
    form = page.select_one("form#form-select-date")
    if form is None:
        raise RuntimeError("не найдена форма поиска")
    hidden = {n: form.select_one(f"input[name={n}]") for n in ("form_build_id", "form_id")}
    if not all(hidden.values()):
        raise RuntimeError("в форме нет служебных полей")

    result = fetch(session, form.get("action") or "/en/tickets", data={
        "types": "0",
        "departure": CITY_IDS[origin],
        "arrive": CITY_IDS[destination],
        "date_picker": iso,
        "date_picker_arrive": date.today().strftime("%m/%d/%Y"),
        "person_count": str(PASSENGERS),
        "person_types[adult]": str(PASSENGERS),
        "person_types[child]": "0",
        "person_types[infant]": "0",
        "op": "",
        **{name: field["value"] for name, field in hidden.items()},
    }).text

    soup = BeautifulSoup(result, "html.parser")
    day = date.fromisoformat(iso)
    wanted_day = f"{day:%B} {day.day}"
    cards = soup.select(".flight-item-label")
    for card in cards:
        found_day = text_of(card, ".flight-dates .flight-item-small")
        city = lambda cls: text_of(card, cls).replace(text_of(card, f"{cls} .flight-item-small"), "").strip()
        if (city(".flight-item-dep"), city(".flight-item-arr"), found_day) == (origin, destination, wanted_day):
            time_ = text_of(card, ".flight-dates").replace(found_day, "").strip()
            return f"{time_}, {text_of(card, '.gel')}"
    if NO_TICKETS in soup.get_text(" ").lower():
        return None
    DEBUG_DIR.mkdir(exist_ok=True)
    (DEBUG_DIR / f"{origin}_{destination}_{iso}.html").write_text(result, encoding="utf-8")
    raise RuntimeError("сайт показал другой маршрут/дату" if cards else "ответ сайта не распознан")


def safe(function, *args):
    try:
        return function(*args), ""
    except Exception as e:
        return None, str(e)[:200]


def trip_pairs(seats: dict) -> list[tuple[str, str]]:
    """Пары дат, на которые есть места и туда, и обратно."""
    return [
        (out, back)
        for out in OUT_DATES
        for back in BACK_DATES
        if f"Natakhtari|Mestia|{out}" in seats
        and f"Mestia|Natakhtari|{back}" in seats
        and (date.fromisoformat(back) - date.fromisoformat(out)).days in NIGHTS
    ]


def send_telegram(lines: list[str]) -> None:
    def post(text):
        for attempt in range(1, 6):
            try:
                requests.post(
                    f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
                    json={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text,
                          "parse_mode": "HTML", "disable_web_page_preview": True},
                    timeout=20,
                ).raise_for_status()
                return
            except requests.RequestException as e:
                status = e.response.status_code if e.response is not None else None
                # 4xx (кроме 429) — ошибка настройки, повтор не поможет
                if attempt == 5 or (status and status < 500 and status != 429):
                    raise
                print(f"Telegram: попытка {attempt} не удалась, повторяю", flush=True)
                time.sleep(5 * attempt)

    chunk = ""
    for line in lines:  # лимит Telegram 4096 символов
        if chunk and len(chunk) + len(line) > 3800:
            post(chunk)
            chunk = ""
        chunk += line + "\n"
    post(chunk)


def run_once() -> None:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        state = {"seats": {}, "broken": False}

    errors, jobs = [], []
    seats = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        for route, (dates, error) in zip(ROUTES, pool.map(lambda r: safe(flight_dates, *r), ROUTES)):
            if error:
                errors.append(f"{route[0]} → {route[1]}: {error}")
                # не удалось проверить: оставляем то, что знали
                seats.update({k: v for k, v in state["seats"].items() if k.startswith("|".join(route) + "|")})
            jobs += [(*route, d) for d in dates or []]
        for job, (info, error) in zip(jobs, pool.map(lambda j: safe(confirm, *j), jobs)):
            key = "|".join(job)
            if error:
                errors.append(f"{job[0]} → {job[1]} {job[2]}: {error}")
                if key in state["seats"]:
                    seats[key] = state["seats"][key]
            elif info:
                seats[key] = info
            print(*job, error or info or "нет билетов", flush=True)

    shown = seats if ALWAYS_NOTIFY else {k: v for k, v in seats.items() if k not in state["seats"]}
    newly_broken = bool(errors) and not state["broken"]
    if shown or ALWAYS_NOTIFY or newly_broken:
        title = "все доступные даты" if ALWAYS_NOTIFY else "появились места"
        lines = [f"✈️ <b>Vanilla Sky: {title}, взрослых: {PASSENGERS}</b>"]
        for key, info in sorted(shown.items()):
            origin, destination, iso = key.split("|")
            lines.append(f"• <b>{origin} → {destination}</b> {date.fromisoformat(iso):%d.%m.%Y}: {html.escape(info)}")
        if not shown:
            lines.append("Мест не найдено.")
        pairs = trip_pairs(seats)
        if not ALWAYS_NOTIFY:
            known = set(trip_pairs(state["seats"]))
            pairs = [p for p in pairs if p not in known]
        block = []
        for out, back in pairs:
            d_out, d_back = date.fromisoformat(out), date.fromisoformat(back)
            block.append(f"✅ {d_out:%d.%m} → {d_back:%d.%m}, ночей: {(d_back - d_out).days}")
        if block:
            lines[1:1] = ["<b>Местия, есть туда и обратно:</b>", *block, ""]
        elif ALWAYS_NOTIFY:
            lines[1:1] = ["Местия: подходящих пар на февраль пока нет.", ""]
        lines.append(f"\nДат в календаре проверено: {len(jobs)}")
        if errors:
            lines.append(f"⚠️ Ошибок: {len(errors)}. Часть проверить не удалось.\n{html.escape(errors[0])}")
        lines.append(f'<a href="{BASE}/en/tickets">Купить на сайте</a>')
        send_telegram(lines)
    STATE_FILE.write_text(json.dumps({"seats": seats, "broken": bool(errors)}))


def main() -> None:
    while True:
        started = time.time()
        _, error = safe(run_once)
        if error:
            print("Ошибка:", error)
            if not INTERVAL:
                raise SystemExit(1)
        if not INTERVAL:
            return
        time.sleep(max(60, INTERVAL) - min(59, time.time() - started))


if __name__ == "__main__":
    main()
