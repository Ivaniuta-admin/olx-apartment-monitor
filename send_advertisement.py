import json
import os
import re
import argparse
import time
import random
import html
import threading
from datetime import datetime
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
import requests
from dotenv import load_dotenv

load_dotenv()

# ==== НАЛАШТУВАННЯ ====
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILES_FILE = os.path.join(SCRIPT_DIR, "profiles.json")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")

# Куди зберігати базу побачених оголошень. На Railway задайте DATA_DIR=/data
# (змонтований Volume), щоб база не губилася при перезапусках.
DATA_DIR = os.environ.get("DATA_DIR") or SCRIPT_DIR
os.makedirs(DATA_DIR, exist_ok=True)

# Куди слати службові сповіщення про збої (через кому). Необов'язково.
ADMIN_CHAT_IDS = [c.strip() for c in os.environ.get("ADMIN_CHAT_IDS", "").split(",") if c.strip()]
FAIL_ALERT_THRESHOLD = 3   # скільки перевірок поспіль без оголошень = збій
_fail_counts = {}

CHECK_INTERVAL_MIN_SECONDS = 60   # мінімальний інтервал між перевірками (1 хв) - для --loop
CHECK_INTERVAL_MAX_SECONDS = 180  # максимальний інтервал між перевірками (3 хв) - для --loop

# Робочі години (за київським часом) - поза цим вікном скрипт не перевіряє
# оголошення і нічого не шле. Автоматично враховує перехід на літній/зимовий час.
ACTIVE_HOURS_TZ = ZoneInfo("Europe/Kyiv")
ACTIVE_HOUR_START = 8   # 08:00 включно
ACTIVE_HOUR_END = 22    # до 22:00 (не включно)

ERROR_LOG = os.path.join(SCRIPT_DIR, "olx_monitor_error.log")
LOCK_FILE = os.path.join(SCRIPT_DIR, "olx_monitor.lock")


def is_within_active_hours():
    now = datetime.now(ACTIVE_HOURS_TZ)
    return ACTIVE_HOUR_START <= now.hour < ACTIVE_HOUR_END


def log_error(message):
    print(message)
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")


# ==== ПРОФІЛІ ПОШУКУ ====
# Кожен профіль - окремий набір фільтрів (посилання OLX, виключені райони) і
# окремий список отримувачів у Telegram. Профілі описані в profiles.json,
# щоб додавати нові пошуки (для друзів, під іншу квартиру тощо) без правок коду.

def load_profiles():
    if os.path.exists(PROFILES_FILE):
        with open(PROFILES_FILE, "r", encoding="utf-8") as f:
            profiles = json.load(f)
        if not profiles:
            raise SystemExit(f"Помилка: {PROFILES_FILE} порожній - додайте хоча б один профіль.")
        return profiles

    # Зворотна сумісність: якщо profiles.json відсутній, але задано старі змінні
    # середовища (TELEGRAM_CHAT_IDS / OLX_SEARCH_URL) - працюємо як один профіль
    legacy_chat_ids = os.environ.get("TELEGRAM_CHAT_IDS")
    if legacy_chat_ids:
        return [{
            "id": "default",
            "label": "За замовчуванням",
            "search_url": os.environ.get("OLX_SEARCH_URL", ""),
            "exclude_keywords": [],
            "chat_ids_env": "TELEGRAM_CHAT_IDS",
        }]

    raise SystemExit(
        f"Помилка: не знайдено ні {PROFILES_FILE}, ні змінної TELEGRAM_CHAT_IDS. "
        "Створіть profiles.json (див. приклад у репозиторії) або задайте TELEGRAM_CHAT_IDS."
    )


def get_profile_chat_ids(profile):
    env_name = profile.get("chat_ids_env", "TELEGRAM_CHAT_IDS")
    raw = os.environ.get(env_name, "")
    return [c.strip() for c in raw.split(",") if c.strip()]


def seen_file_for(profile):
    return os.path.join(DATA_DIR, f"seen_ids_{profile['id']}.json")


def check_config(profiles):
    if not TELEGRAM_TOKEN:
        raise SystemExit(
            "Помилка: не задано TELEGRAM_TOKEN. Створіть файл .env на основі .env.example "
            "або задайте змінну середовища TELEGRAM_TOKEN."
        )
    any_recipients = False
    for profile in profiles:
        if not profile.get("search_url"):
            log_error(f"Профіль '{profile['id']}': не задано search_url - профіль буде пропущено.")
            continue
        if not get_profile_chat_ids(profile):
            log_error(
                f"Профіль '{profile['id']}': не задано отримувачів у змінній "
                f"{profile.get('chat_ids_env', 'TELEGRAM_CHAT_IDS')} - профіль буде пропущено."
            )
            continue
        any_recipients = True
    if not any_recipients:
        raise SystemExit("Помилка: жоден профіль не має одночасно search_url і отримувачів. Перевірте profiles.json і секрети.")


def load_seen_ids(profile):
    seen_file = seen_file_for(profile)
    if os.path.exists(seen_file):
        with open(seen_file, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen_ids(profile, seen_ids):
    with open(seen_file_for(profile), "w", encoding="utf-8") as f:
        json.dump(list(seen_ids), f)


def send_telegram_message(text, chat_id):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    try:
        response = requests.post(url, data=payload, timeout=15)
        if not response.ok:
            log_error(f"Помилка Telegram API (chat_id={chat_id}): {response.status_code} {response.text}")
        else:
            print(f"Надіслано в Telegram (chat_id={chat_id}): {text[:50]}...")
    except Exception as e:
        log_error(f"Не вдалося надіслати повідомлення в Telegram (chat_id={chat_id}): {e}")


def extract_listing_id(url):
    match = re.search(r"ID([a-zA-Z0-9]+)\.html", url)
    return match.group(1) if match else url


def extract_room_count(card_text):
    """Визначає кількість кімнат з усього тексту картки оголошення
    (назва + параметри), бо OLX показує її то в заголовку, то окремим
    рядком параметрів. Розуміє і короткі форми: "1к", "1-к комнатную",
    "1ки", "1 кім кв", "2-х кімнатна". Повертає int або None."""
    text = card_text.lower()

    if re.search(r"студ", text):
        return 1
    if re.search(r"одно\s*-?\s*(?:кімн|комн|к\b)|однушк|однокім|однокомн", text):
        return 1
    if re.search(r"(?:дво|двух|двох)\s*-?\s*(?:кімн|комн|к\b)|двушк", text):
        return 2
    if re.search(r"(?:три|трьох|трех|трёх)\s*-?\s*(?:кімн|комн|к\b)|трешк", text):
        return 3

    match = re.search(
        r"(?<!\d)(\d)\s*[-–]?\s*(?:х|ти|ох)?\s*[-–]?\s*"
        r"(?:кімн|комн|кім\b|ком\b|к\b|ки\b|ку\b|ка\b|кв\b)",
        text,
    )
    if match:
        return int(match.group(1))

    match = re.search(r"к[іи]мнат[аиі]?\s*[:\-]?\s*(\d+)", text)
    if match:
        return int(match.group(1))

    return None


def fetch_listings(search_url, debug_tag=""):
    """Завантажує і парсить сторінку пошуку OLX за конкретним посиланням."""
    listings = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            locale="uk-UA",
            viewport={"width": 1366, "height": 768},
            extra_http_headers={
                "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
            },
        )
        page = context.new_page()
        page.set_default_timeout(30000)

        try:
            page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
        except Exception as e:
            log_error(f"Помилка завантаження сторінки OLX ({search_url}): {e}")
            browser.close()
            return listings

        # networkidle часто взагалі не настає через фонову рекламу/аналітику -
        # не вважаємо це фатальною помилкою, просто йдемо далі з тим HTML,
        # що вже є на сторінці
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            print("networkidle не настав за 8с - продовжую з поточним станом сторінки (це нормально)")

        html = page.content()
        browser.close()

    soup = BeautifulSoup(html, "html.parser")

    cards = soup.find_all("div", attrs={"data-testid": "l-card"})
    if not cards:
        log_error(f"Не знайдено жодної картки оголошення ({debug_tag}) - можливо, змінилась розмітка сайту або показалась капча/блокування")
        snapshot_path = os.path.join(SCRIPT_DIR, f"last_failed_page{('_' + debug_tag) if debug_tag else ''}.html")
        try:
            with open(snapshot_path, "w", encoding="utf-8") as f:
                f.write(html)
        except Exception as e:
            log_error(f"Не вдалося зберегти діагностичний HTML: {e}")
        return listings

    for idx, card in enumerate(cards):
        if os.environ.get("OLX_DEBUG") and idx < 3:
            debug_path = os.path.join(SCRIPT_DIR, f"debug_card_{debug_tag}_{idx}.html")
            with open(debug_path, "w", encoding="utf-8") as f:
                f.write(card.prettify())
            print(f"[DEBUG] Збережено картку {idx} у {debug_path}")

        link_tag = card.find("a", href=True)
        if not link_tag:
            continue
        href = link_tag["href"]

        # Пропускаємо промо-оголошення (позначені міткою "ТОП") -
        # вони штучно піднімаються нагору списку незалежно від сортування
        # за датою і не є справді новими. OLX позначає їх параметром
        # search_reason=search|promoted у посиланні картки
        if "promoted" in href:
            continue
        full_url = href if href.startswith("http") else "https://www.olx.ua" + href

        title_tag = card.find("h4") or card.find("h6")
        title = title_tag.get_text(strip=True) if title_tag else "Без назви"

        price_tag = card.find("p", attrs={"data-testid": "ad-price"})
        price = price_tag.get_text(strip=True) if price_tag else "Ціна не вказана"

        # Локація/район - OLX зазвичай виводить її в форматі "Місто, Район - Дата".
        # Якщо розмітка колись зміниться, фільтр районів просто не спрацює (не впаде),
        # перевірте debug_card_*.html (запуск з OLX_DEBUG=1) щоб знайти новий селектор.
        location_tag = card.find(attrs={"data-testid": "location-date"})
        location = location_tag.get_text(strip=True) if location_tag else ""

        # Кількість кімнат OLX показує то в заголовку ("1-кімнатна квартира"),
        # то окремим рядком параметрів під ним - тому шукаємо по всьому тексту картки.
        card_text = card.get_text(" ", strip=True)
        room_count = extract_room_count(card_text)
        area_match = re.search(r"(\d+(?:[.,]\d+)?)\s*м²", card_text)
        area = area_match.group(1) if area_match else None

        listing_id = extract_listing_id(full_url)

        listings.append({
            "id": listing_id,
            "title": title,
            "price": price,
            "url": full_url,
            "location": location,
            "rooms": room_count,
            "area": area,
        })

    return listings


def listing_excluded(item, exclude_keywords):
    """Перевіряє, чи оголошення містить одне зі слів-винятків (район тощо)
    у назві або локації - без урахування регістру."""
    if not exclude_keywords:
        return False
    haystack = f"{item.get('title', '')} {item.get('location', '')}".lower()
    for keyword in exclude_keywords:
        if keyword.strip().lower() in haystack:
            return True
    return False


def listing_matches_rooms(item, profile):
    """Перевіряє кількість кімнат проти фільтра профілю (напр. лише
    1-кімнатні). Якщо rooms не задано в профілі - фільтр вимкнено."""
    rooms_filter = profile.get("rooms")
    if not rooms_filter:
        return True
    room_count = item.get("rooms")
    if room_count is None:
        return profile.get("rooms_include_undetermined", False)
    return room_count in rooms_filter


def send_notification(item, chat_ids, test_mode=False):
    prefix = "🧪 [ТЕСТ] " if test_mode else ""
    location_line = f"📍 {html.escape(item['location'])}\n" if item.get("location") else ""
    area_part = f" · 📐 {item['area']} м²" if item.get("area") else ""
    text = (
        f"{prefix}🏠 <b>{html.escape(item['title'])}</b>\n"
        f"{location_line}"
        f"💰 {html.escape(item['price'])}{area_part}\n"
        f"🔗 {item['url']}"
    )
    for chat_id in chat_ids:
        send_telegram_message(text, chat_id)


def run_profile(profile, test_mode=False):
    label = profile.get("label", profile["id"])
    search_url = profile.get("search_url")
    chat_ids = get_profile_chat_ids(profile)
    exclude_keywords = profile.get("exclude_keywords", [])

    if not search_url or not chat_ids:
        print(f"--- Профіль '{label}': пропущено (немає search_url або отримувачів) ---")
        return

    print(f"--- Профіль: {label} ---")
    seen_ids = load_seen_ids(profile)
    listings = fetch_listings(search_url, debug_tag=profile["id"])

    if not listings:
        print("Оголошень не знайдено (або помилка) - перевірте olx_monitor_error.log")
        if not test_mode:
            n = _fail_counts.get(profile["id"], 0) + 1
            _fail_counts[profile["id"]] = n
            if n == FAIL_ALERT_THRESHOLD:
                for admin in ADMIN_CHAT_IDS:
                    send_telegram_message(
                        f"⚠️ OLX-монітор: {n} перевірки поспіль без оголошень (профіль «{label}»). "
                        "Можливо, OLX заблокував запити або змінилась розмітка сайту.", admin)
        return

    if _fail_counts.get(profile["id"], 0) >= FAIL_ALERT_THRESHOLD:
        for admin in ADMIN_CHAT_IDS:
            send_telegram_message(f"✅ OLX-монітор знову працює (профіль «{label}»).", admin)
    _fail_counts[profile["id"]] = 0

    print(f"Знайдено оголошень на сторінці: {len(listings)}")

    # Виключаємо райони/слова, задані для цього профілю (напр. небажані райони)
    before = len(listings)
    listings = [item for item in listings if not listing_excluded(item, exclude_keywords)]
    excluded_count = before - len(listings)
    if excluded_count:
        print(f"Виключено за фільтром районів: {excluded_count}")

    # Фільтр за кількістю кімнат (напр. лише 1-кімнатні)
    before_rooms = len(listings)
    listings = [item for item in listings if listing_matches_rooms(item, profile)]
    rooms_excluded_count = before_rooms - len(listings)
    if rooms_excluded_count:
        print(f"Виключено за фільтром кімнат: {rooms_excluded_count}")

    if test_mode:
        test_targets = listings[:2]
        for item in test_targets:
            seen_ids.discard(item["id"])
        print(f"[ТЕСТ] Штучно забуто {len(test_targets)} оголошень, зараз перевірю чи прийдуть сповіщення")

        for item in listings:
            seen_ids.add(item["id"])

        if test_targets:
            for item in test_targets:
                send_notification(item, chat_ids, test_mode=True)
            print(f"[ТЕСТ] Надіслано {len(test_targets)} тестових сповіщень. Перевірте Telegram.")
        else:
            print("[ТЕСТ] Немає оголошень для тесту (список порожній після фільтрів).")

        # у тестовому режимі НЕ зберігаємо зміни в файл - щоб не зламати
        # реальну базу для наступного звичайного запуску
        return

    # ==== ЗВИЧАЙНИЙ РЕЖИМ ====
    is_first_run = len(seen_ids) == 0
    new_listings = [item for item in listings if item["id"] not in seen_ids]

    # Разовий добір: оголошення за сьогодні (30.12.2026), що не надійшли раніше
    # через неточний фільтр кімнат. Спрацьовує один раз (позначка в DATA_DIR).
    catchup_marker = os.path.join(DATA_DIR, f"catchup_20261230_{profile['id']}.done")
    if not is_first_run and not os.path.exists(catchup_marker):
        already = {item["id"] for item in new_listings}
        extra = [
            item for item in listings
            if item["id"] not in already
            and "30 грудня 2026" in item.get("location", "")
            and not item["title"].lower().startswith("огнівка")
        ]
        extra.reverse()
        for item in extra:
            item["title"] = "🕓 (раніше не надійшло) " + item["title"]
        new_listings = extra + new_listings
        with open(catchup_marker, "w", encoding="utf-8") as f:
            f.write("done")
        print(f"Разовий добір за сьогодні: {len(extra)} оголошень.")


    for item in listings:
        seen_ids.add(item["id"])
    save_seen_ids(profile, seen_ids)

    if is_first_run:
        print(f"Перший запуск: збережено {len(seen_ids)} оголошень як базу, повідомлення не надсилаю.")
        return

    if new_listings:
        print(f"Знайдено нових оголошень: {len(new_listings)}")
        for item in new_listings:
            send_notification(item, chat_ids, test_mode=False)
        for item in new_listings:
            remember_sig(item.get("price"), item.get("area"))
        stat_add("olx_sent", len(new_listings))
    else:
        print("Нових оголошень немає.")


# ==== Telegram-канали (публічні, через t.me/s/<назва>) ====
CHANNEL_FIRST_RUN_HOURS = 24  # при першому підключенні каналу шлемо лише пости за останні N годин


def parse_channel_price(text):
    """Шукає ціну у пості: '10000грн', '12999 грн', '16000+комунальні', '10 000 грн'."""
    t = re.sub(r"(?<=\d)[ \u00a0](?=\d{3}(?!\d))", "", text)
    match = re.search(r"(?<!\d)(\d{4,6})(?!\d)\s*(?:грн|₴|uah|\+)", t, re.I)
    return int(match.group(1)) if match else None


def channel_room_count(text):
    """Кімнати у пості каналу: '1 к4/9', '1к', '1️⃣ - КІМНАТНА', '2-х кімнатна'."""
    t = text.replace("\ufe0f", "").replace("\u20e3", "")
    count = extract_room_count(t)
    if count is not None:
        return count
    match = re.search(r"(?<!\d)(\d)\s*к(?![а-яіїєґa-z])", t.lower())
    return int(match.group(1)) if match else None


def fetch_channel_posts(channel):
    """Повертає (назва_каналу, [пости]) з публічної веб-версії каналу."""
    response = requests.get(
        f"https://t.me/s/{channel}",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                 "Accept-Language": "uk-UA,uk;q=0.9"},
        timeout=20,
    )
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    title_tag = soup.select_one(".tgme_channel_info_header_title")
    title = title_tag.get_text(strip=True) if title_tag else channel
    posts = []
    for msg in soup.select(".tgme_widget_message[data-post]"):
        text_tag = msg.select_one(".tgme_widget_message_text")
        if not text_tag:
            continue
        time_tag = msg.select_one("time[datetime]")
        posts.append({
            "id": msg["data-post"],
            "text": text_tag.get_text("\n", strip=True),
            "time": time_tag["datetime"] if time_tag else None,
        })
    return title, posts


def channel_post_matches(post, profile):
    text = post["text"]
    if any(kw.lower() in text.lower() for kw in profile.get("exclude_keywords", [])):
        return False
    rooms_filter = profile.get("rooms")
    if rooms_filter:
        count = channel_room_count(text)
        if count is None:
            if not profile.get("rooms_include_undetermined", False):
                return False
        elif count not in rooms_filter:
            return False
    max_price = profile.get("max_price")
    price = parse_channel_price(text)
    if max_price and price and price > max_price:
        return False
    return True


def run_channels(profile):
    channels = profile.get("telegram_channels") or []
    chat_ids = get_profile_chat_ids(profile)
    if not channels or not chat_ids:
        return
    seen_path = os.path.join(DATA_DIR, f"seen_tg_{profile['id']}.json")
    seen = set()
    if os.path.exists(seen_path):
        with open(seen_path, "r", encoding="utf-8") as f:
            seen = set(json.load(f))

    for channel in channels:
        try:
            title, posts = fetch_channel_posts(channel)
        except Exception as e:
            log_error(f"Не вдалося прочитати канал {channel}: {e}")
            continue
        first_time = not any(pid.startswith(channel + "/") for pid in seen)
        to_send = []
        for post in posts:
            if post["id"] in seen:
                continue
            seen.add(post["id"])
            if first_time:
                # перше підключення: надсилаємо лише свіжі пости, решту - у базу
                try:
                    age_h = (datetime.now(ZoneInfo("UTC")) - datetime.fromisoformat(post["time"])).total_seconds() / 3600
                except Exception:
                    age_h = 9999
                if age_h > CHANNEL_FIRST_RUN_HOURS:
                    continue
            if channel_post_matches(post, profile):
                to_send.append(post)
        print(f"Канал {channel}: постів {len(posts)}, до відправки {len(to_send)}")
        for post in to_send:
            body = html.escape(post["text"][:700])
            message = f"📢 <b>{html.escape(title)}</b>\n{body}\n🔗 https://t.me/{post['id']}"
            for chat_id in chat_ids:
                send_telegram_message(message, chat_id)
            stat_add("chan_sent")

    with open(seen_path, "w", encoding="utf-8") as f:
        json.dump(list(seen), f)


# ==== Інші сайти оголошень (DOM.RIA, Rieltor.ua) ====
SITE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "uk-UA,uk;q=0.9",
}
SITE_FAIL_ALERT = 6  # скільки перевірок поспіль сайт має не відповідати, щоб сповістити адміна
_site_fail = {}
SIG_FILE = os.path.join(DATA_DIR, "seen_sig.json")


def _norm(text):
    return re.sub(r"\s+", " ", text or "").strip()


def _price_num(price_text):
    """Число з ціни, лише якщо ціна в гривнях."""
    if "грн" not in (price_text or ""):
        return None
    digits = re.sub(r"\D", "", price_text.split("грн")[0])
    return int(digits) if digits else None


def _sig(price_text, area):
    """Відбиток оголошення (ціна + площа) для відсіювання дублів між сайтами."""
    digits = re.sub(r"\D", "", (price_text or "").split("грн")[0])
    try:
        area_num = f"{float(str(area).replace(',', '.')):.0f}"
    except (TypeError, ValueError):
        return None
    return f"{digits}|{area_num}" if digits else None


def _load_sigs():
    try:
        with open(SIG_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def remember_sig(price_text, area):
    sig = _sig(price_text, area)
    if not sig:
        return
    sigs = _load_sigs()
    if sig not in sigs:
        sigs.add(sig)
        with open(SIG_FILE, "w", encoding="utf-8") as f:
            json.dump(list(sigs)[-2000:], f)


def fetch_ria_items():
    """DOM.RIA: перші 2 сторінки довгострокової оренди в Полтаві."""
    items = []
    seen_ids = set()
    last_error = None
    for path in ("poltava-1k/", "poltava/"):
        try:
            response = requests.get("https://dom.ria.com/uk/arenda-kvartir/" + path, headers=SITE_HEADERS, timeout=25)
            response.raise_for_status()
        except Exception as e:
            last_error = e
            continue
        soup = BeautifulSoup(response.text, "html.parser")
        for sec in soup.select("section.realty-item"):
            links = sec.select("a.realty-link")
            link = next((a for a in links if _norm(a.get_text())), links[0] if links else None)
            if not link:
                continue
            href = link.get("href", "")
            match = re.search(r"-(\d+)\.html", href)
            if not match or match.group(1) in seen_ids:
                continue
            seen_ids.add(match.group(1))
            text = _norm(sec.get_text(" "))
            price_tag = sec.select_one('[data-tm="realty-full-price"]')
            price = _norm(price_tag.get_text()) if price_tag else ""
            districts = [_norm(a.get_text()) for a in sec.select('a[data-level="area"]')]
            rooms_match = re.search(r"(\d+)\s*кімнат", text)
            area_match = re.search(r"(\d+(?:[.,]\d+)?)\s*м²", text)
            rooms = int(rooms_match.group(1)) if rooms_match else (1 if "студ" in text.lower() else None)
            items.append({
                "id": "ria_" + match.group(1),
                "title": _norm(link.get_text()) or _norm(link.get("title", "")) or "Квартира",
                "location": ", ".join(districts),
                "price": price,
                "price_num": _price_num(price),
                "url": "https://dom.ria.com" + href if href.startswith("/") else href,
                "rooms": rooms,
                "area": area_match.group(1) if area_match else None,
                "text": text,
                "source": "DOM.RIA",
                "ago": "",
            })
    if not items and last_error:
        raise last_error
    return items


def fetch_rieltor_items():
    """Rieltor.ua: найновіші оголошення оренди в Полтаві."""
    response = requests.get("https://rieltor.ua/poltava/flats-rent/?sort=bycreated", headers=SITE_HEADERS, timeout=25)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    items = []
    for card in soup.select("div.catalog-card"):
        link = card.select_one('a[href*="/flats-rent/view/"]')
        if not link:
            continue
        match = re.search(r"view/(\d+)", link.get("href", ""))
        if not match:
            continue

        def part(selector):
            tag = card.select_one(selector)
            return _norm(tag.get_text(" ")) if tag else ""

        price = part(".catalog-card-price-title")
        address = part(".catalog-card-address")
        region = part(".catalog-card-region").replace(" ,", ",")
        chips = " ".join(_norm(c.get_text()) for c in card.select(".catalog-card-chip"))
        details = part(".catalog-card-details")
        description = part(".catalog-card-description")
        rooms_match = re.search(r"(\d+)\s*кімнат", details)
        area_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:/[^м]*)?м²", details)
        href = link.get("href", "")
        items.append({
            "id": "rieltor_" + match.group(1),
            "title": address or "Квартира",
            "location": _norm(f"{region} {chips}"),
            "price": price.replace("/міс", "").strip(),
            "price_num": _price_num(price),
            "url": href if href.startswith("http") else "https://rieltor.ua" + href,
            "rooms": int(rooms_match.group(1)) if rooms_match else (1 if "студ" in (details + description).lower() else None),
            "area": area_match.group(1) if area_match else None,
            "text": _norm(f"{details} {description}"),
            "source": "Rieltor.ua",
            "ago": part(".catalog-card-update"),
        })
    return items


SITE_FETCHERS = {"ria": fetch_ria_items, "rieltor": fetch_rieltor_items}


def site_item_matches(item, profile):
    haystack = " ".join([item["title"], item["location"], item.get("text", "")]).lower()
    if any(kw.lower() in haystack for kw in profile.get("exclude_keywords", [])):
        return False
    rooms_filter = profile.get("rooms")
    if rooms_filter:
        rooms = item.get("rooms")
        if rooms is None:
            if not profile.get("rooms_include_undetermined", False):
                return False
        elif rooms not in rooms_filter:
            return False
    max_price = profile.get("max_price")
    if max_price and item.get("price_num") and item["price_num"] > max_price:
        return False
    return True


def run_sites(profile):
    sites = profile.get("sites") or []
    chat_ids = get_profile_chat_ids(profile)
    if not sites or not chat_ids:
        return
    seen_path = os.path.join(DATA_DIR, f"seen_sites_{profile['id']}.json")
    seen = set()
    if os.path.exists(seen_path):
        with open(seen_path, "r", encoding="utf-8") as f:
            seen = set(json.load(f))
    sigs = _load_sigs()

    for site in sites:
        fetcher = SITE_FETCHERS.get(site)
        if not fetcher:
            continue
        try:
            items = fetcher()
            if not items:
                raise RuntimeError("порожня відповідь (можливо, змінилась розмітка або блокування)")
            _site_fail[site] = 0
        except Exception as e:
            log_error(f"Сайт {site}: не вдалося отримати оголошення: {e}")
            n = _site_fail.get(site, 0) + 1
            _site_fail[site] = n
            if n == SITE_FAIL_ALERT:
                for admin in ADMIN_CHAT_IDS:
                    send_telegram_message(f"⚠️ OLX-монітор: сайт {site} не відповідає {n} перевірок поспіль.", admin)
            continue

        first_time = not any(i.startswith(site + "_") for i in seen)
        to_send = []
        for item in items:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            if first_time and item.get("ago") and not re.search(r"сьогодні|вчора|хв|год|(?<!\d)[1-3]\s*дн", item["ago"]):
                continue  # перше підключення: старіші за 3 дні не шлемо
            if not site_item_matches(item, profile):
                continue
            sig = _sig(item["price"], item.get("area"))
            if sig and sig in sigs:
                continue  # така сама квартира (ціна+площа) вже надсилалась з іншого джерела
            if sig:
                sigs.add(sig)
            to_send.append(item)
        print(f"Сайт {site}: оголошень {len(items)}, до відправки {len(to_send)}")

        for item in reversed(to_send):
            area_part = f" · 📐 {item['area']} м²" if item.get("area") else ""
            rooms_part = f" · {item['rooms']}-кімн." if item.get("rooms") else ""
            message = (
                f"🏠 <b>{html.escape(item['title'])}</b>\n"
                f"📍 {html.escape(item['location'])}\n"
                f"💰 {html.escape(item['price'])}{area_part}{rooms_part}\n"
                f"🌐 {item['source']}\n"
                f"🔗 {item['url']}"
            )
            for chat_id in chat_ids:
                send_telegram_message(message, chat_id)
            stat_add("site_sent")

    with open(seen_path, "w", encoding="utf-8") as f:
        json.dump(list(seen), f)
    with open(SIG_FILE, "w", encoding="utf-8") as f:
        json.dump(list(sigs)[-2000:], f)


STATS_FILE = os.path.join(DATA_DIR, "stats.json")
DIGEST_HOUR = 21  # о котрій (за Києвом) надсилати щоденний звіт адміну


def _stats_load():
    today = datetime.now(ACTIVE_HOURS_TZ).strftime("%Y-%m-%d")
    try:
        with open(STATS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    if data.get("date") != today:
        data = {"date": today, "digest_date": data.get("digest_date")}
    return data


def _stats_save(data):
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as e:
        log_error(f"Не вдалося зберегти статистику: {e}")


def stat_add(key, n=1):
    data = _stats_load()
    data[key] = data.get(key, 0) + n
    _stats_save(data)


def maybe_send_daily_digest():
    """Раз на добу (після DIGEST_HOUR за Києвом) шле адміну короткий звіт,
    щоб було видно, що бот живий, навіть якщо нових квартир не було."""
    if not ADMIN_CHAT_IDS or datetime.now(ACTIVE_HOURS_TZ).hour < DIGEST_HOUR:
        return
    data = _stats_load()
    if data.get("digest_date") == data["date"]:
        return
    text = (
        "📊 OLX-монітор працює.\n"
        f"За сьогодні: перевірок {data.get('checks', 0)}, "
        f"надіслано з OLX {data.get('olx_sent', 0)}, з каналів {data.get('chan_sent', 0)}, "
        f"з інших сайтів {data.get('site_sent', 0)}."
    )
    for admin in ADMIN_CHAT_IDS:
        send_telegram_message(text, admin)
    data["digest_date"] = data["date"]
    _stats_save(data)


RUN_WATCHDOG_SECONDS = 420  # якщо одна перевірка триває довше - вважаємо, що вона зависла


def _watchdog_kill():
    """Сторож: перевірка зависла (напр. браузер не відповідає). Сповіщаємо адміна
    і завершуємо процес - Railway автоматично перезапустить контейнер."""
    print("WATCHDOG: перевірка зависла - перезапускаю процес", flush=True)
    for admin in ADMIN_CHAT_IDS:
        try:
            send_telegram_message("⚠️ OLX-монітор завис на перевірці і був автоматично перезапущений.", admin)
        except Exception:
            pass
    os._exit(1)


def run_once(profiles, test_mode=False, only_profile_id=None):
    start_time = datetime.now()
    print(f"=== Початок перевірки: {start_time.strftime('%Y-%m-%d %H:%M:%S')} ===")

    if not test_mode and not is_within_active_hours():
        kyiv_now = datetime.now(ACTIVE_HOURS_TZ)
        print(f"Зараз {kyiv_now.strftime('%H:%M')} за Києвом - поза робочими годинами "
              f"({ACTIVE_HOUR_START}:00-{ACTIVE_HOUR_END}:00), перевірку пропускаю.")
        print("=== Кінець перевірки (пропущено, нічний час) ===\n")
        return

    stat_add("checks")
    try:
        for profile in profiles:
            if only_profile_id and profile["id"] != only_profile_id:
                continue
            try:
                run_profile(profile, test_mode=test_mode)
            except Exception as e:
                log_error(f"Неочікувана помилка в профілі '{profile['id']}': {e}")
            if not test_mode:
                try:
                    run_channels(profile)
                except Exception as e:
                    log_error(f"Неочікувана помилка в каналах профілю '{profile['id']}': {e}")
                try:
                    run_sites(profile)
                except Exception as e:
                    log_error(f"Неочікувана помилка в сайтах профілю '{profile['id']}': {e}")
        try:
            maybe_send_daily_digest()
        except Exception as e:
            log_error(f"Помилка щоденного звіту: {e}")
    finally:
        finish_time = datetime.now()
        duration = (finish_time - start_time).total_seconds()
        print(f"=== Кінець перевірки: {finish_time.strftime('%Y-%m-%d %H:%M:%S')} (тривалість {duration:.1f} сек) ===\n")


def main(profiles, test_mode=False, loop=False, only_profile_id=None):
    if test_mode:
        # тестовий режим завжди одноразовий, цикл тут не потрібен
        run_once(profiles, test_mode=True, only_profile_id=only_profile_id)
        return

    if not loop:
        run_once(profiles, test_mode=False, only_profile_id=only_profile_id)
        return

    if os.environ.get("SEND_TEST_ON_START") == "1":
        print("SEND_TEST_ON_START=1: надсилаю тестові сповіщення один раз на старті.")
        run_once(profiles, test_mode=True, only_profile_id=only_profile_id)

    print(f"Запускаю моніторинг у режимі циклу: перевірка кожні {CHECK_INTERVAL_MIN_SECONDS}-{CHECK_INTERVAL_MAX_SECONDS} сек (випадково). Зупинити - Ctrl+C.")
    while True:
        start = time.time()
        watchdog = threading.Timer(RUN_WATCHDOG_SECONDS, _watchdog_kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            run_once(profiles, test_mode=False, only_profile_id=only_profile_id)
        except Exception as e:
            log_error(f"Неочікувана помилка під час перевірки: {e}")
        finally:
            watchdog.cancel()

        elapsed = time.time() - start
        target_interval = random.uniform(CHECK_INTERVAL_MIN_SECONDS, CHECK_INTERVAL_MAX_SECONDS)
        sleep_time = max(0, target_interval - elapsed)
        print(f"Перевірку завершено за {elapsed:.1f} сек. Наступна перевірка через {sleep_time:.1f} сек "
              f"(випадковий інтервал: {target_interval:.1f} сек).\n")
        time.sleep(sleep_time)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OLX моніторинг нових оголошень (декілька профілів пошуку)")
    parser.add_argument("--test", action="store_true", help="Тестовий режим: штучно забуває до 2 оголошень (після фільтрів) і шле про них сповіщення, не чіпаючи реальну базу")
    parser.add_argument("--loop", action="store_true", help="Запустити в нескінченному циклі з перевіркою кожні CHECK_INTERVAL_SECONDS секунд (для локального/VPS запуску; для GitHub Actions НЕ використовувати - там одноразовий запуск за розкладом)")
    parser.add_argument("--profile", help="Запустити лише один профіль за його id з profiles.json (за замовчуванням - всі профілі)")
    args = parser.parse_args()

    profiles = load_profiles()
    check_config(profiles)

    # Захист від накопичення запусків: якщо попередній запуск (наприклад,
    # через cron) ще не завершився - новий одразу виходить, а не чекає
    # і не запускається паралельно
    if not args.loop:
        if os.path.exists(LOCK_FILE):
            lock_age = time.time() - os.path.getmtime(LOCK_FILE)
            if lock_age < 300:  # lock-файл свіжіший за 5 хв - вважаємо, що попередній запуск ще триває
                print(f"Попередній запуск ще триває (lock-файл віком {lock_age:.0f} сек) - пропускаю цей запуск.")
                exit(0)
            else:
                print(f"Знайдено застарілий lock-файл (віком {lock_age:.0f} сек) - ймовірно, попередній запуск завис. Видаляю і продовжую.")

        with open(LOCK_FILE, "w") as f:
            f.write(str(os.getpid()))

        try:
            main(profiles, test_mode=args.test, loop=args.loop, only_profile_id=args.profile)
        finally:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
    else:
        main(profiles, test_mode=args.test, loop=args.loop, only_profile_id=args.profile)
