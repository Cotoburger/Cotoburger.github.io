import os
import sys
import time
import base64
import io
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import urllib3
import pathlib

DEV = 0
OUTPUT_FILE = "Schoolnew/foodmenu.txt"
MAX_RETRIES = 5
RETRY_DELAY = 2

KAMCHATKA_TZ = ZoneInfo("Asia/Kamchatka")
now_kamchatka = datetime.now(KAMCHATKA_TZ)
days_to_subtract = 1 if DEV == 1 else 0

adjusted_time = now_kamchatka + timedelta(hours=5) - timedelta(days=days_to_subtract)
today_str = adjusted_time.strftime("%d.%m.%Y")
weekday_num = adjusted_time.weekday()

print(f"--- ЗАПУСК (DEV={DEV}) ---")
print(f"Дата: {today_str}")

if DEV == 0 and weekday_num >= 5:
    print(f"Выходной: {today_str}. Пропускаем.")
    sys.exit(0)

PDF_URLS = [
    f"https://sh1-petropavlovskkamchatskij-r30.gosweb.gosuslugi.ru/netcat_files/50/2957/Menyu_na_{today_str}g..pdf",
    f"https://sh1-petropavlovskkamchatskij-r30.gosweb.gosuslugi.ru/netcat_files/50/2957/Menyu_na_{today_str}..pdf",
]

GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "google/gemma-4-26b-a4b-it:free")
OPENROUTER_FALLBACK_MODELS = [
    OPENROUTER_MODEL,
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
]

PROMPT = """Извлеки названия блюд. Формат:
Завтрак: Блюдо1, Блюдо2, Блюдо3, Блюдо4, Блюдо5
Обед: Блюдо1, Блюдо2, Блюдо3
Полдник: Блюдо1, Блюдо2, Блюдо3, Блюдо4
(это лишь пример. тебе нужно подставить наименования из файла. не используй форматирование и четко соответствуй формату)"""


def download_pdf():
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    for url in PDF_URLS:
        try:
            print(f"Пробую скачать: {url}")
            resp = requests.get(url, verify=False, timeout=30)
            if resp.status_code == 200:
                with open("temp.pdf", "wb") as f:
                    f.write(resp.content)
                print("PDF найден.")
                return resp.content
            print(f"Не найдено (status {resp.status_code})")
        except Exception as e:
            print(f"Ошибка загрузки: {e}")

    if DEV == 1 and os.path.exists("temp.pdf"):
        print("DEV: Использую локальный temp.pdf")
        with open("temp.pdf", "rb") as f:
            return f.read()

    raise RuntimeError("Файл меню не найден ни по одной ссылке.")


def is_non_retryable_error(error):
    msg = str(error)
    non_retryable_markers = [
        "RESOURCE_EXHAUSTED",
        "quota exceeded",
        "limit: 20",
        "Generate content requests per day limit exceeded",
        "model is unavailable for free",
        "HTTP 404",
    ]
    return any(marker.lower() in msg.lower() for marker in non_retryable_markers)


def call_with_retry(fn, label, retries=MAX_RETRIES):
    last_error = None
    for attempt in range(retries):
        try:
            return fn()
        except Exception as e:
            last_error = e
            print(f"[{label}] Попытка {attempt + 1}/{retries} не удалась: {e}")
            if is_non_retryable_error(e):
                print(f"[{label}] Ошибка не требует повторных попыток, пропускаю remaining retries.")
                break
            if attempt < retries - 1:
                delay = RETRY_DELAY * (2 ** attempt)
                print(f"[{label}] Повторная попытка через {delay} секунд...")
                time.sleep(delay)
    raise last_error


def get_menu_from_gemini(pdf_data):
    if not GOOGLE_API_KEY:
        raise RuntimeError("GOOGLE_API_KEY не найден.")

    from google import genai
    from google.genai import types
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

    client = genai.Client(api_key=GOOGLE_API_KEY)

    def _call():
        def _request():
            response = client.models.generate_content(
                model="gemini-3.6-flash",
                contents=[
                    types.Part.from_bytes(data=pdf_data, mime_type="application/pdf"),
                    PROMPT,
                ],
            )
            text = (response.text or "").strip()
            if not text:
                raise RuntimeError("Пустой ответ от Gemini.")
            return text

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_request)
            try:
                return future.result(timeout=120)
            except FuturesTimeoutError:
                raise TimeoutError("Gemini API timeout после 120 секунд.")

    print("Отправка PDF в Gemini API...")
    return call_with_retry(_call, "Gemini", retries=3)


def pdf_to_image_data_urls(pdf_data):
    from pdf2image import convert_from_bytes

    images = convert_from_bytes(pdf_data, dpi=200)
    if not images:
        raise RuntimeError("Не удалось преобразовать PDF в изображения.")

    data_urls = []
    for i, image in enumerate(images):
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        data_urls.append(f"data:image/png;base64,{b64}")
        print(f"PDF страница {i + 1} преобразована в изображение.")
    return data_urls


def get_menu_from_openrouter(pdf_data):
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY не найден.")

    image_urls = pdf_to_image_data_urls(pdf_data)
    content = [{"type": "text", "text": PROMPT}]
    for url in image_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/Cotoburger/Cotoburger.github.io",
        "X-Title": "Cotoburger PDF Auto Parser",
    }

    errors = []
    tried = []
    for model in OPENROUTER_FALLBACK_MODELS:
        if model in tried:
            continue
        tried.append(model)

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
        }

        def _call(model=model, payload=payload):
            resp = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=120,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenRouter HTTP {resp.status_code}: {resp.text[:500]}")
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"Пустой ответ OpenRouter: {str(data)[:500]}")
            message = choices[0].get("message", {})
            text = message.get("content", "")
            if isinstance(text, list):
                text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
            text = (text or "").strip()
            if not text:
                raise RuntimeError(f"Пустой текст от OpenRouter: {str(data)[:500]}")
            return text

        print(f"Отправка изображений в OpenRouter ({model})...")
        try:
            return call_with_retry(_call, f"OpenRouter:{model}")
        except Exception as e:
            errors.append(f"{model}: {e}")
            print(f"Модель OpenRouter не сработала ({model}): {e}")

    raise RuntimeError("Все модели OpenRouter не сработали. " + " | ".join(errors))


def save_menu(menu_text):
    path = pathlib.Path(OUTPUT_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(menu_text + "\n")
        f.write(f"Дата меню: {today_str}\n")
    print("✅ Меню успешно сохранено.")


def get_menu():
    pdf_data = download_pdf()

    errors = []
    try:
        menu_text = get_menu_from_gemini(pdf_data)
        save_menu(menu_text)
        return
    except Exception as e:
        errors.append(f"Gemini: {e}")
        print(f"Gemini не сработал, пробую OpenRouter: {e}")

    try:
        menu_text = get_menu_from_openrouter(pdf_data)
        save_menu(menu_text)
        return
    except Exception as e:
        errors.append(f"OpenRouter: {e}")
        print(f"OpenRouter не сработал: {e}")

    raise RuntimeError("Не удалось получить меню. " + " | ".join(errors))


if __name__ == "__main__":
    try:
        get_menu()
    except Exception as e:
        print(f"Ошибка: {e}")
        sys.exit(1)
