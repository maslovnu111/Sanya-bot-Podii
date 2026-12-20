"""Єдиний бот: вибір подій із дайджесту -> по 5 фото на подію (Cloudflare FLUX) -> до 3 фото ->
текст на фото -> колаж (2-3 події чи фото) -> підпис -> публікація в Instagram (R2 + Meta Graph API).

Встановлення:  pip install -U aiogram aiohttp beautifulsoup4 boto3 google-genai pillow pydantic python-dotenv
Файл .env поруч (значення НЕ вписуй у код і не показуй нікому):

    TG_BOT_TOKEN=...            ADMIN_ID=...
    GEMINI_API_KEY=...          CF_ACCOUNT_ID=...           CF_API_TOKEN=...
    META_ACCESS_TOKEN=...       IG_USER_ID=...              META_GRAPH_VERSION=v25.0
    R2_ACCESS_KEY_ID=...        R2_SECRET_ACCESS_KEY=...
    R2_BUCKET_NAME=...          R2_PUBLIC_BASE_URL=https://pub-....r2.dev
    (необов'язково) GEMINI_TEXT_MODEL=gemini-3.5-flash-lite  GEMINI_FALLBACK_MODELS=gemini-3.8-flash,gemini-3.1-flash-lite
    (необов'язково) SESSION_MINUTES=40
"""
import asyncio
import base64
import html
import json
import os
import re
import time
import uuid
from io import BytesIO

import aiohttp
import boto3
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat
from pydantic import BaseModel

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def need(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise SystemExit(f"Немає змінної {name}. Додай її у файл .env або в GitHub Secrets.")
    return value


def opt(name: str, default: str) -> str:
    return (os.getenv(name) or "").strip() or default


# ================= НАЛАШТУВАННЯ =================
TG_BOT_TOKEN = need("TG_BOT_TOKEN")
ADMIN_ID = int(need("ADMIN_ID"))
GEMINI_API_KEY = need("GEMINI_API_KEY")
CF_ACCOUNT_ID = need("CF_ACCOUNT_ID")
CF_API_TOKEN = need("CF_API_TOKEN")

META_ACCESS_TOKEN = need("META_ACCESS_TOKEN")
IG_USER_ID = need("IG_USER_ID")
R2_ACCESS_KEY_ID = need("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = need("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = need("R2_BUCKET_NAME")
R2_PUBLIC_BASE_URL = need("R2_PUBLIC_BASE_URL").rstrip("/")
GRAPH_VERSION = opt("META_GRAPH_VERSION", "v25.0")

GEMINI_TEXT_MODEL = opt("GEMINI_TEXT_MODEL", "gemini-3.5-flash-lite")
try:
    SESSION_MINUTES = max(0, int(opt("SESSION_MINUTES", "0")))
except ValueError:
    SESSION_MINUTES = 40

N_VARIANTS = 9
STYLE_SUFFIX = (
    ", photorealistic, natural lighting, shot on 35mm lens, calm uncluttered lower third, "
    "no text, no letters, no signs, no logos, no engravings, no close-up faces"
)
# ================================================

bot = Bot(token=TG_BOT_TOKEN)
dp = Dispatcher()
client = genai.Client(api_key=GEMINI_API_KEY)

r2_client = boto3.client(
    "s3",
    endpoint_url=f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=R2_ACCESS_KEY_ID,
    aws_secret_access_key=R2_SECRET_ACCESS_KEY,
    region_name="auto",
)

ver_match = re.search(r"(\d+)", GRAPH_VERSION)
if ver_match and int(ver_match.group(1)) < 22:
    print(f"⚠️ META_GRAPH_VERSION={GRAPH_VERSION} застаріла: v21.0 вилучать 21.01.2027. Постав v25.0 у .env.")

USER_SESSIONS = {}
LAST_ERRORS = []
FETCH_NOTE = ""
STARTED_AT = 0.0
STOPPING = False
os.makedirs("temp_images", exist_ok=True)


async def request_stop():
    global STOPPING
    if STOPPING:
        return
    STOPPING = True
    try:
        await dp.stop_polling()
    except RuntimeError:
        pass


async def safe_answer(callback: CallbackQuery, text: str = None, show_alert: bool = False):
    try:
        await callback.answer(text, show_alert=show_alert)
    except Exception as e:
        print(f"callback.answer проігноровано: {e}")


async def fetch_url_context(text: str) -> str:
    """Якщо в повідомленні є посилання, витягує деталі події зі сторінки."""
    global FETCH_NOTE
    FETCH_NOTE = ""
    urls = re.findall(r"https?://\S+", text)
    if not urls:
        return ""
    url = urls[0]
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    page_html = await resp.text()
                    soup = BeautifulSoup(page_html, "html.parser")
                    for tag in soup(["script", "style", "nav", "footer"]):
                        tag.decompose()
                    page_text = " ".join(soup.get_text(separator=" ").split())
                    return f"\nДодаткові деталі зі сторінки:\n{page_text[:2500]}"
                FETCH_NOTE = (
                    f"⚠️ Сторінку за посиланням відкрити не вдалося (код {resp.status}), "
                    "працюю лише з текстом повідомлення."
                )
    except Exception as e:
        print(f"Помилка завантаження сторінки: {e}")
        FETCH_NOTE = "⚠️ Сторінку за посиланням відкрити не вдалося, працюю лише з текстом повідомлення."
    return ""


class DailyLimitError(RuntimeError):
    """Безкоштовний денний ліміт Cloudflare вичерпано."""


class EventContent(BaseModel):
    badge: str
    headline: str
    subline: str
    caption: str
    prompts: list[str]


class PromptsOnly(BaseModel):
    prompts: list[str]


FOCUS = [
    "широкі та середні плани: місце, сцена, загальна атмосфера події",
    "крупні плани: предмети, їжа, деталі, фактури, руки за дією (без облич), flat-lay, макро",
    "творчі й несподівані кадри: силуети, контражур, нестандартні ракурси, символічні натюрморти, "
    "світлові та кольорові акценти",
]


def prompt_rules(count: int, focus: str) -> str:
    return f"""рівно {count} англійських описів фото для генератора FLUX. Кожен опис 50-80 слів, одним абзацом,
і містить: головний об'єкт у фокусі, місце й оточення, композицію та ракурс, об'єктив і глибину різкості,
освітлення й час доби, головну кольорову палітру, настрій, 2-3 конкретні деталі з події.
Кожен опис має бути ІНШИМ за сценою, ракурсом, кольором і настроєм.
Фокус цієї добірки: {focus}.
ГОЛОВНЕ: усі сцени мають випливати з опису події: що там відбувається, які предмети, їжа, музика,
ремесла, учасники чи місце згадані. Спершу випиши для себе, що саме є в описі, і показуй саме це
(деталі, процеси, атмосферу), а не загальні картинки міста. Не вигадуй фактів, яких немає в описі
(бренди, назви, імена), але можеш створювати правдоподібну атмосферу.
Час доби: приблизно половина описів мають денне світло (м'яке денне, похмуре, золота година),
а решта вечірнє (синя година, теплі вогні, сутінки). У кожному описі явно вкажи час доби.
Пору року й погоду вказуй лише якщо вони випливають із дати чи опису події, інакше не нав'язуй їх.
Кадр має одразу привертати увагу: чіткий головний об'єкт, контраст, яскравий акцент.
Нижня третина кадру спокійна й малодеталізована (там буде текст). Без тексту, літер і вивісок,
без облич крупним планом."""


GEMINI_MODELS = [GEMINI_TEXT_MODEL] + [
    m.strip()
    for m in opt("GEMINI_FALLBACK_MODELS", "gemini-3.8-flash,gemini-3.1-flash-lite").split(",")
    if m.strip() and m.strip() != GEMINI_TEXT_MODEL
]
TRANSIENT = (
    "503", "unavailable", "429", "resource_exhausted", "500", "internal", "overloaded",
    "high demand", "timed out", "timeout", "connection",
)


def parse_llm_json(raw_reply: str, schema) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", raw_reply.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    data = json.loads(m.group(0) if m else text)
    schema(**data)
    prompts = [p for p in data["prompts"] if isinstance(p, str) and p.strip()]
    if len(prompts) < 3:
        raise ValueError("ШІ дав менше 3 описів фото")
    data["prompts"] = prompts
    return data


async def call_gemini(prompt: str, schema, model: str) -> str:
    def _call():
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                max_output_tokens=6144,
                temperature=0.9,
            ),
        )
        return resp.text or ""

    return await asyncio.to_thread(_call)


async def gemini_json(prompt: str, schema) -> dict:
    """Запит до Gemini зі схемою: 2 спроби на модель і швидкий перехід на резервну."""
    errors = []
    for model in GEMINI_MODELS:
        for attempt in range(1, 3):
            try:
                raw = await call_gemini(prompt, schema, model)
                return parse_llm_json(raw, schema)
            except Exception as e:
                msg = str(e)
                errors.append(f"{model}: {msg[:120]}")
                print(f"gemini {model}, спроба {attempt}: {msg[:200]}")
                if "404" in msg or "not_found" in msg.lower() or "not found" in msg.lower():
                    break  # такої моделі немає: переходимо до наступної
                if attempt < 2:
                    await asyncio.sleep(2)
    raise RuntimeError("Gemini не відповів: " + " | ".join(errors[-3:]))


async def build_event_content_gemini(raw_event: str) -> dict:
    """Текст для банера й підпис + N_VARIANTS описів фото (три послідовні виклики з паузою для захисту від 429)."""
    extra_context = await fetch_url_context(raw_event)
    per = max(3, N_VARIANTS // 3)
    event_block = f"Подія:\n{raw_event}\n{extra_context}"
    intro = (
        "Ти помічник для створення візуалів про події у місті Дюссельдорф.\n"
        "Використовуй лише факти з опису. Не вигадуй час, адресу чи ціну. "
        '"Вхід вільний" чи "безкоштовно" пиши лише якщо в описі є "Безкоштовно: так".\n'
    )
    p_main = (
        intro
        + "Заповни поля:\n"
        '- badge: дата і місто великими літерами, наприклад "5 ГРУДНЯ • ДЮССЕЛЬДОРФ"\n'
        "- headline: коротка назва події українською (2-4 слова)\n"
        "- subline: локація, місто і час (лише якщо вказано)\n"
        "- caption: короткий пост українською з емодзі та хештегами #Дюссельдорф #Düsseldorf\n"
        f"- prompts: {prompt_rules(per, FOCUS[0])}\n\n{event_block}"
    )
    p_other = [
        intro + f"Поверни лише поле prompts: {prompt_rules(per, f)}\n\n{event_block}"
        for f in FOCUS[1:]
    ]

    main = await gemini_json(p_main, EventContent)
    others = []
    for p in p_other:
        await asyncio.sleep(1.5)
        others.append(await gemini_json(p, PromptsOnly))

    all_prompts = main["prompts"][:per]
    for o in others:
        all_prompts += o["prompts"][:per]
    main["prompts"] = all_prompts[:N_VARIANTS]
    return main


async def generate_photo_cf(session: aiohttp.ClientSession, prompt: str, save_path: str):
    """Одне фото через Cloudflare Workers AI (FLUX.1 schnell), обрізка до формату Instagram 4:5."""
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}"
        "/ai/run/@cf/black-forest-labs/flux-1-schnell"
    )
    payload = {"prompt": prompt + STYLE_SUFFIX, "steps": 4}
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
    for attempt in range(1, 4):
        async with session.post(
            url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=120)
        ) as resp:
            status = resp.status
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {"errors": [(await resp.text())[:300]]}
        if status == 429 and "daily free allocation" in str(data).lower():
            raise DailyLimitError("Денний безкоштовний ліміт Cloudflare вичерпано")
        if status == 429 or status >= 500:
            await asyncio.sleep(2 * attempt)
            continue
        break
    if status != 200 or not data.get("success", True) or "image" not in (data.get("result") or {}):
        raise RuntimeError(f"HTTP {status}: {str(data.get('errors') or data)[:300]}")
    img = Image.open(BytesIO(base64.b64decode(data["result"]["image"]))).convert("RGB")
    w, h = img.size
    new_w = int(h * 4 / 5)
    left = (w - new_w) // 2
    img = img.crop((left, 0, left + new_w, h)).resize((1080, 1350), Image.LANCZOS)
    img.save(save_path, "JPEG", quality=95)


DAILY_LIMIT_HIT = False


async def generate_all(prompts: list, start_no: int = 1, tag: str = "photo") -> dict:
    """Генерує фото (по 3 одночасно). Повертає {номер: шлях}, номери починаються зі start_no."""
    global DAILY_LIMIT_HIT
    DAILY_LIMIT_HIT = False
    sem = asyncio.Semaphore(3)
    results = {}
    LAST_ERRORS.clear()
    async with aiohttp.ClientSession() as session:

        async def one(i: int, p: str):
            global DAILY_LIMIT_HIT
            async with sem:
                if DAILY_LIMIT_HIT:
                    return
                path = f"temp_images/{tag}_{i}.jpg"
                try:
                    await generate_photo_cf(session, p, path)
                    results[i] = path
                except DailyLimitError as e:
                    DAILY_LIMIT_HIT = True
                    print(f"Фото {i}: {e}")
                except Exception as e:
                    print(f"Фото {i}: помилка {e}")
                    LAST_ERRORS.append(str(e)[:300])

        await asyncio.gather(*[one(i, p) for i, p in enumerate(prompts, start_no)])
    return dict(sorted(results.items()))


FONT_BOLD = [
    "C:/Windows/Fonts/arialbd.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
FONT_REG = [
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def load_font(paths: list, size: int):
    for p in paths:
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    print("⚠️ Не знайдено системний TTF-шрифт, використовую базовий (кирилиця може не відображатися).")
    return ImageFont.load_default()


def wrap_text(draw, text: str, font, max_w: int) -> list:
    lines, cur = [], ""
    for word in text.split():
        test = f"{cur} {word}".strip()
        if draw.textlength(test, font=font) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


def add_text_to_photo(
    input_path: str, output_path: str, badge: str, headline: str, subline: str
):
    """Темний градієнт знизу (сам підлаштовується під світле фото), червона плашка з датою,
    великий заголовок, рядок з місцем і позначка про ШІ."""
    img = Image.open(input_path).convert("RGB")
    w, h = img.size
    s = w / 1080

    lum = ImageStat.Stat(img.crop((0, int(h * 0.52), w, h)).convert("L")).mean[0]
    start_frac, exp = (0.36, 0.9) if lum > 95 else (0.42, 1.3)
    start = int(h * start_frac)

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for y in range(start, h):
        a = int(245 * ((y - start) / (h - start)) ** exp)
        od.line([(0, y), (w, y)], fill=(4, 6, 16, min(a, 245)))
    img = Image.alpha_composite(img.convert("RGBA"), overlay)
    d = ImageDraw.Draw(img)

    margin = int(60 * s)
    f_badge = load_font(FONT_BOLD, int(34 * s))
    f_head = load_font(FONT_BOLD, int(88 * s))
    f_sub = load_font(FONT_REG, int(40 * s))
    f_note = load_font(FONT_REG, int(24 * s))

    # знизу вгору: примітка, рядок з місцем, заголовок, плашка з датою
    note = "ілюстрація створена ШІ"
    d.text((w - margin - d.textlength(note, font=f_note), h - int(54 * s)), note,
           font=f_note, fill=(190, 195, 210))

    sub_lines = wrap_text(d, subline, f_sub, w - margin * 2)[:2]
    sub_lh = int(54 * s)
    sub_top = h - int(100 * s) - len(sub_lines) * sub_lh
    for i, ln in enumerate(sub_lines):
        d.text((margin, sub_top + i * sub_lh), ln, font=f_sub, fill=(255, 226, 170))

    title_lines = wrap_text(d, headline.upper(), f_head, w - margin * 2)[:3]
    title_lh = int(100 * s)
    title_top = sub_top - int(18 * s) - len(title_lines) * title_lh
    for i, ln in enumerate(title_lines):
        y = title_top + i * title_lh
        d.text((margin + int(3 * s), y + int(3 * s)), ln, font=f_head, fill=(0, 0, 0))
        d.text((margin, y), ln, font=f_head, fill=(255, 255, 255))

    badge_text = badge.upper()
    pill_w = int(d.textlength(badge_text, font=f_badge) + 64 * s)
    pill_h = int(64 * s)
    pill_top = title_top - int(28 * s) - pill_h
    d.rounded_rectangle([margin, pill_top, margin + pill_w, pill_top + pill_h],
                        radius=pill_h // 2, fill=(214, 48, 58, 255))
    d.text((margin + int(32 * s), pill_top + int(14 * s)), badge_text,
           font=f_badge, fill=(255, 255, 255))

    img.convert("RGB").save(output_path, "JPEG", quality=95)


GEN = 0
GID = 0
BATCH = 5          # фото за одну партію
MAX_PICKS = 3      # скільки фото можна обрати на подію
STATE = {
    "selected": {}, "queue": [], "cur": None, "busy": False,
    "done": [], "posts": [], "post": None,
}
STALE = "Ці кнопки застаріли."
LAYOUTS = [("strips", "Смуги"), ("big_top", "Велике + малі"), ("rows", "Рядки"), ("polaroid", "Polaroid")]
CW, CH = 1080, 1350    # формат Instagram 4:5


def make_preview(path: str, i: int) -> str:
    """Копія фото з номером у кутку (лише для перегляду в Telegram)."""
    img = Image.open(path).convert("RGB")
    d = ImageDraw.Draw(img)
    f = load_font(FONT_BOLD, 64)
    r, cx, cy = 56, 90, 90
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255), outline=(0, 0, 0), width=4)
    t = str(i)
    bb = d.textbbox((0, 0), t, font=f)
    d.text((cx - (bb[2] - bb[0]) / 2 - bb[0], cy - (bb[3] - bb[1]) / 2 - bb[1]), t, font=f, fill=(0, 0, 0))
    out = f"temp_images/preview_{i}.jpg"
    img.save(out, "JPEG", quality=85)
    return out


async def send_album(message: Message, files: list):
    if len(files) == 1:
        await message.answer_photo(photo=FSInputFile(files[0]))
    else:
        await message.answer_media_group(media=[InputMediaPhoto(media=FSInputFile(p)) for p in files])


# ====================== Instagram + R2 ======================
def upload_to_r2(local_path: str) -> tuple:
    """Завантажує фото в R2, повертає (публічний URL, ключ об'єкта)."""
    key = f"ig_posts/{uuid.uuid4().hex}.jpg"
    r2_client.upload_file(
        Filename=local_path, Bucket=R2_BUCKET_NAME, Key=key, ExtraArgs={"ContentType": "image/jpeg"}
    )
    return f"{R2_PUBLIC_BASE_URL}/{key}", key


def delete_from_r2(keys: list):
    for key in keys:
        try:
            r2_client.delete_object(Bucket=R2_BUCKET_NAME, Key=key)
        except Exception as e:
            print(f"Не вдалося видалити {key} з R2: {e}")


async def ig_post(session: aiohttp.ClientSession, path: str, data: dict) -> str:
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{path}"
    async with session.post(
        url, data={**data, "access_token": META_ACCESS_TOKEN}, timeout=aiohttp.ClientTimeout(total=60)
    ) as resp:
        js = await resp.json(content_type=None)
    if resp.status != 200 or "id" not in js:
        raise RuntimeError(f"Instagram ({path}): {js}")
    return str(js["id"])


async def ig_wait(session: aiohttp.ClientSession, creation_id: str):
    for _ in range(30):
        await asyncio.sleep(2)
        async with session.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{creation_id}",
            params={"fields": "status_code,status", "access_token": META_ACCESS_TOKEN},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            js = await resp.json(content_type=None)
        code = js.get("status_code")
        if code == "FINISHED":
            return
        if code == "ERROR":
            raise RuntimeError(f"Instagram не обробив медіа: {js}")
    raise RuntimeError("Instagram не встиг обробити медіа за 60 секунд")


async def publish_to_instagram(image_urls: list, caption: str) -> str:
    """Одне фото або карусель (2-10). Повертає ID поста."""
    caption = caption[:2200]
    async with aiohttp.ClientSession() as session:
        if len(image_urls) == 1:
            cid = await ig_post(session, f"{IG_USER_ID}/media", {"image_url": image_urls[0], "caption": caption})
            await ig_wait(session, cid)
        else:
            children = []
            for u in image_urls:
                c = await ig_post(session, f"{IG_USER_ID}/media", {"image_url": u, "is_carousel_item": "true"})
                await ig_wait(session, c)
                children.append(c)
            cid = await ig_post(session, f"{IG_USER_ID}/media", {
                "media_type": "CAROUSEL", "children": ",".join(children), "caption": caption})
            await ig_wait(session, cid)
        return await ig_post(session, f"{IG_USER_ID}/media_publish", {"creation_id": cid})


# ====================== колаж ======================
def fit_to(path: str, w: int, h: int) -> Image.Image:
    return ImageOps.fit(Image.open(path).convert("RGB"), (w, h), Image.LANCZOS)


def label_on(img: Image.Image, box: tuple, text: str, size: int):
    x0, y0, x1, y1 = box
    f = load_font(FONT_BOLD, size)
    d0 = ImageDraw.Draw(img)
    lines = wrap_text(d0, text, f, (x1 - x0) - 40)[:3]
    lh = int(size * 1.25)
    bar_h = lh * len(lines) + 40
    ov = Image.new("RGBA", (x1 - x0, bar_h), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    for yy in range(bar_h):
        od.line([(0, yy), (x1 - x0, yy)], fill=(5, 6, 14, int(215 * (yy / bar_h) ** 0.8)))
    img.paste(ov, (x0, y1 - bar_h), ov)
    d = ImageDraw.Draw(img)
    ty = y1 - bar_h + 26
    for ln in lines:
        d.text((x0 + 22, ty + 2), ln, font=f, fill=(0, 0, 0))
        d.text((x0 + 20, ty), ln, font=f, fill=(255, 255, 255))
        ty += lh


def cells_for(layout: str, n: int) -> list:
    if layout == "strips":
        w = CW // n
        return [(i * w, 0, CW if i == n - 1 else (i + 1) * w, CH) for i in range(n)]
    if layout == "rows":
        h = CH // n
        return [(0, i * h, CW, CH if i == n - 1 else (i + 1) * h) for i in range(n)]
    if n == 2:                                   # big_top
        return [(0, 0, CW, 880), (0, 880, CW, CH)]
    return [(0, 0, CW, 800), (0, 800, CW // 2, CH), (CW // 2, 800, CW, CH)]


def polaroid_canvas(items: list) -> Image.Image:
    n = len(items)
    bg = ImageOps.fit(Image.open(items[0]["path"]).convert("RGB"), (CW, CH), Image.LANCZOS)
    bg = bg.filter(ImageFilter.GaussianBlur(38))
    canvas = Image.blend(bg, Image.new("RGB", (CW, CH), (32, 28, 26)), 0.55).convert("RGBA")
    size = (560, 700) if n == 2 else (470, 590)
    angles = [-6, 5, -3]
    centers = [(340, 470), (740, 900)] if n == 2 else [(310, 400), (770, 560), (500, 1010)]
    f = load_font(FONT_BOLD, 28)
    for it, ang, (cx, cy) in zip(items, angles, centers):
        pw, ph = size
        border, bottom = 22, 96
        card = Image.new("RGBA", (pw + 2 * border, ph + border + bottom), (250, 250, 246, 255))
        card.paste(fit_to(it["path"], pw, ph), (border, border))
        if it.get("label"):
            cd = ImageDraw.Draw(card)
            for k, ln in enumerate(wrap_text(cd, it["label"], f, pw)[:2]):
                cd.text((border + 4, ph + border + 14 + k * 34), ln, font=f, fill=(35, 35, 40))
        rot = card.rotate(ang, expand=True, resample=Image.BICUBIC)
        sh = Image.new("RGBA", rot.size, (0, 0, 0, 0))
        sh.paste((0, 0, 0, 150), (0, 0), rot.split()[3])
        sh = sh.filter(ImageFilter.GaussianBlur(14))
        x, y = cx - rot.width // 2, cy - rot.height // 2
        canvas.paste(sh, (x + 10, y + 16), sh)
        canvas.paste(rot, (x, y), rot)
    return canvas.convert("RGB")


def make_collage(layout: str, items: list, out_path: str, note: bool):
    n = len(items)
    if layout == "polaroid":
        img = polaroid_canvas(items)
    else:
        img = Image.new("RGB", (CW, CH), (255, 255, 255))
        cells = cells_for(layout, n)
        for it, (x0, y0, x1, y1) in zip(items, cells):
            img.paste(fit_to(it["path"], x1 - x0, y1 - y0), (x0, y0))
        d = ImageDraw.Draw(img)
        for (x0, y0, x1, y1) in cells:
            d.rectangle([x0, y0, x1 - 1, y1 - 1], outline=(255, 255, 255), width=8)
        for it, box in zip(items, cells):
            if it.get("label"):
                size = max(28, min(52, (box[2] - box[0]) // 13))
                label_on(img, box, it["label"], size)
    if note:
        d = ImageDraw.Draw(img)
        f = load_font(FONT_REG, 22)
        t = "ілюстрація створена ШІ"
        x, y = CW - 24 - d.textlength(t, font=f), 18
        d.text((x + 1, y + 1), t, font=f, fill=(0, 0, 0))
        d.text((x, y), t, font=f, fill=(225, 228, 238))
    img.save(out_path, "JPEG", quality=93)


def ev_label(data: dict) -> str:
    date = data["badge"].split("•")[0].strip()
    return f"{date} · {data['headline']}"


def combined_caption(events: list) -> str:
    lines = ["Події в Дюссельдорфі 🗓", ""]
    tags = []
    for k, e in enumerate(events, 1):
        d = e["data"]
        sub = d["subline"].strip()
        lines.append(f"{k}. {d['headline']} — {d['badge'].split('•')[0].strip()}" + (f" · {sub}" if sub else ""))
        tags += re.findall(r"#\w+", d["caption"])
    lines += ["", "Зберігай допис, щоб не пропустити 💾", ""]
    lines.append(" ".join(list(dict.fromkeys(tags))[:12]))
    return "\n".join(lines).strip()


# ====================== дайджест: вибір подій ======================
def parse_event_line(html_text: str, n: int):
    for line in html_text.split("\n"):
        m = re.match(rf"\s*<b>{n}\.</b>\s*(.*)", line)
        if m:
            return m.group(1)
    return None


def event_to_raw(line_html: str) -> str:
    url_m = re.search(r'href="([^"]+)"', line_html)
    url = html.unescape(url_m.group(1)) if url_m else ""
    text = html.unescape(re.sub(r"<[^>]+>", "", line_html)).strip()
    free = "🆓" in text
    text = text.replace("🆓", "").strip()
    parts = [f"Подія: {text}"]
    if url:
        parts.append(f"Посилання: {url}")
    parts.append("Безкоштовно: так" if free else "Безкоштовно: невідомо")
    return "\n".join(parts)


def digest_markup(markup, message_id: int) -> InlineKeyboardMarkup:
    rows = []
    for row in markup.inline_keyboard:
        new = []
        for b in row:
            cd = b.callback_data or ""
            if cd.startswith("ev_"):
                n = int(cd[3:])
                on = f"{message_id}:{n}" in STATE["selected"]
                new.append(InlineKeyboardButton(text=f"✅{n}" if on else str(n), callback_data=cd))
            elif cd == "sendsel":
                new.append(InlineKeyboardButton(
                    text=f"📤 Надіслати вибрані ({len(STATE['selected'])})", callback_data=cd))
            else:
                new.append(b)
        rows.append(new)
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ====================== партії фото ======================
def batch_markup(gen: int, nos: list, n_picks: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=str(no), callback_data=f"pk_{gen}_{no}") for no in nos]]
    rows.append([
        InlineKeyboardButton(text=f"🔄 Ще {BATCH}", callback_data=f"more_{gen}"),
        InlineKeyboardButton(text=f"✅ Готово ({n_picks})", callback_data=f"done_{gen}"),
    ])
    rows.append([InlineKeyboardButton(text="⏭ Пропустити подію", callback_data=f"skipev_{gen}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pick_markup(markup, cur: dict) -> InlineKeyboardMarkup:
    rows = []
    for row in markup.inline_keyboard:
        new = []
        for b in row:
            cd = b.callback_data or ""
            if cd.startswith(f"pk_{cur['gen']}_"):
                no = int(cd.rsplit("_", 1)[1])
                new.append(InlineKeyboardButton(text=f"✅{no}" if no in cur["picks"] else str(no), callback_data=cd))
            elif cd.startswith(f"done_{cur['gen']}"):
                new.append(InlineKeyboardButton(text=f"✅ Готово ({len(cur['picks'])})", callback_data=cd))
            else:
                new.append(b)
        rows.append(new)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def active_cur(gen: int):
    cur = STATE.get("cur")
    return cur if cur and cur["gen"] == gen else None


async def send_batch(message: Message) -> bool:
    cur = STATE["cur"]
    cur["generating"] = True
    try:
        prompts = cur["data"]["prompts"]
        start = cur["round"] * BATCH
        chosen = [prompts[(start + k) % len(prompts)] for k in range(BATCH)]
        status = await message.answer(f"🎨 Подія {cur['pos']}/{cur['total']}: генерую {BATCH} фото...")
        first_no = cur["next_no"]
        paths = await generate_all(chosen, start_no=first_no, tag=f"e{cur['gen']}")
        if not paths:
            if DAILY_LIMIT_HIT:
                text = (
                    "⛔ Безкоштовний денний ліміт Cloudflare вичерпано.\n"
                    "Він оновлюється о 00:00 UTC (01:00 німецький, 02:00 київський час взимку). "
                    "Черга збережена: після оновлення натисни «Спробувати знову»."
                )
            else:
                reason = LAST_ERRORS[0] if LAST_ERRORS else "невідома помилка"
                text = f"❌ Жодне фото не вдалося створити.\nПричина: {reason}"
            await status.edit_text(text)
            await message.answer(
                "Що робимо?",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔁 Спробувати знову", callback_data=f"more_{cur['gen']}")],
                    [InlineKeyboardButton(text="⏭ Пропустити подію", callback_data=f"skipev_{cur['gen']}")],
                ]),
            )
            return False
        cur["next_no"] = first_no + BATCH
        cur["paths"].update(paths)
        cur["round"] += 1
        await send_album(message, [make_preview(p, no) for no, p in paths.items()])
        await message.answer(
            f"👆 Подія {cur['pos']}/{cur['total']}: обери до {MAX_PICKS} фото (номер у кутку), "
            f"потім «Готово». Не сподобались: «Ще {BATCH}».",
            reply_markup=batch_markup(cur["gen"], list(paths.keys()), len(cur["picks"])),
        )
        await status.delete()
        return True
    finally:
        cur["generating"] = False


async def finish_event(message: Message, cur: dict):
    """Накладає текст на обрані фото й відкладає подію до фінального етапу (колаж/підпис/публікація)."""
    data = cur["data"]
    finals, raws = [], []
    for no in cur["picks"]:
        out = f"temp_images/final_{cur['gen']}_{no}.jpg"
        add_text_to_photo(
            input_path=cur["paths"][no], output_path=out,
            badge=data["badge"], headline=data["headline"], subline=data["subline"],
        )
        finals.append(out)
        raws.append(cur["paths"][no])
    STATE["done"].append({"data": data, "finals": finals, "raws": raws})
    await send_album(message, finals)
    await message.answer(f"✅ Подія {cur['pos']}/{cur['total']} готова ({len(finals)} фото).")


# ====================== черга подій ======================
async def advance(message: Message):
    if not STATE["queue"]:
        STATE["cur"] = None
        STATE["busy"] = False
        await wrap_up(message)
        return
    await start_event(message, STATE["queue"].pop(0))


async def start_event(message: Message, ev: dict):
    global GEN
    STATE["busy"] = True
    status = await message.answer(f"⏳ Подія {ev['pos']}/{ev['total']}: готую підпис і описи фото...")
    try:
        data = await build_event_content_gemini(ev["raw"])
    except Exception as e:
        STATE["retry_ev"] = ev
        await status.edit_text(f"❌ Подія {ev['pos']}/{ev['total']}: не вдалося отримати текст від ШІ.\n{str(e)[:350]}")
        await message.answer(
            "Зазвичай це тимчасове перевантаження. Спробувати ще раз?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔁 Спробувати знову", callback_data="retryev")],
                [InlineKeyboardButton(text="⏭ Пропустити подію", callback_data="skipfail")],
            ]),
        )
        return
    if FETCH_NOTE:
        await message.answer(FETCH_NOTE)
    GEN += 1
    STATE["cur"] = {
        "gen": GEN, "raw": ev["raw"], "data": data, "paths": {}, "picks": [], "round": 0,
        "next_no": 1, "pos": ev["pos"], "total": ev["total"], "finished": False, "generating": False,
    }
    await status.delete()
    await send_batch(message)


# ====================== фінал: колаж, підпис, публікація ======================
async def wrap_up(message: Message):
    done, STATE["done"] = STATE["done"], []
    if not done:
        await message.answer("Жодної події не завершено.")
        return
    STATE["posts"] = [done] if len(done) == 1 else [done[i:i + 3] for i in range(0, len(done), 3)]
    await message.answer(f"🎬 Готуємо публікації: {len(STATE['posts'])}.")
    await next_post(message)


async def next_post(message: Message):
    global GID
    if not STATE["posts"]:
        STATE["post"] = None
        tail = " Надішли /stop, щоб вимкнути бота й зекономити хвилини." if SESSION_MINUTES > 0 else ""
        await message.answer(f"🏁 Усі публікації опрацьовано.{tail}")
        return
    events = STATE["posts"].pop(0)
    GID += 1
    STATE["post"] = {"gid": GID, "events": events, "images": [], "caption": "", "mode": "",
                     "publishing": False, "done": False}
    post = STATE["post"]
    if len(events) == 1 and len(events[0]["finals"]) == 1:
        post["mode"] = "single"
        post["images"] = events[0]["finals"][:]
        post["caption"] = events[0]["data"]["caption"]
        await show_publish(message, post)
        return
    await offer_collage(message, post)


async def offer_collage(message: Message, post: dict):
    gid, events = post["gid"], post["events"]
    if len(events) >= 2:
        post["mode"] = "events"
        items = [{"path": e["raws"][0], "label": ev_label(e["data"])} for e in events]
        hint = "по одному фото від кожної події"
    else:
        post["mode"] = "photos"
        items = [{"path": p, "label": None} for p in events[0]["raws"]]
        hint = "з обраних фото події"
    status = await message.answer(f"🧩 Готую варіанти колажу ({hint})...")
    previews = []
    for k, (layout, _title) in enumerate(LAYOUTS, 1):
        out = f"temp_images/col_{gid}_{k}.jpg"
        if post["mode"] == "events":
            make_collage(layout, items, out, note=True)
        else:
            tmp = f"temp_images/col_{gid}_{k}_raw.jpg"
            make_collage(layout, items, tmp, note=False)
            d = events[0]["data"]
            add_text_to_photo(tmp, out, d["badge"], d["headline"], d["subline"])
        post.setdefault("collages", {})[k] = out
        previews.append(make_preview(out, k))
    await send_album(message, previews)
    rows = [[InlineKeyboardButton(text=f"{k} {title}", callback_data=f"col_{gid}_{k}")
             for k, (_l, title) in enumerate(LAYOUTS, 1)][:2],
            [InlineKeyboardButton(text=f"{k} {title}", callback_data=f"col_{gid}_{k}")
             for k, (_l, title) in enumerate(LAYOUTS, 1)][2:]]
    no_col = "Без колажу: окремі публікації" if post["mode"] == "events" else "Без колажу: карусель з фото"
    rows.append([InlineKeyboardButton(text=no_col, callback_data=f"nocol_{gid}")])
    rows.append([InlineKeyboardButton(text="⏭ Пропустити публікацію", callback_data=f"skippost_{gid}")])
    await message.answer("Обери варіант колажу (номер у кутку):", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await status.delete()


async def show_publish(message: Message, post: dict):
    gid = post["gid"]
    imgs = post["images"]
    if len(imgs) == 1:
        await message.answer_photo(photo=FSInputFile(imgs[0]))
    else:
        await send_album(message, imgs)
    kind = "каруселлю" if len(imgs) > 1 else "одним фото"
    rows = [[InlineKeyboardButton(text=f"📲 Опублікувати в Instagram ({kind})", callback_data=f"pub_{gid}")]]
    if post["mode"] in ("events", "photos") and post.get("collages"):
        rows.append([InlineKeyboardButton(text="🔁 Інший колаж", callback_data=f"recol_{gid}")])
    rows.append([InlineKeyboardButton(text="⏭ Пропустити публікацію", callback_data=f"skippost_{gid}")])
    await message.answer(f"📝 Підпис до поста:\n\n{post['caption']}", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def active_post(gid: int):
    p = STATE.get("post")
    return p if p and p["gid"] == gid and not p["done"] else None


# ====================== обробники ======================
@dp.message(F.from_user.id == ADMIN_ID)
async def handle_event(message: Message):
    raw_text = message.text or message.caption
    if not raw_text:
        return
    if raw_text.startswith("/stop"):
        if message.date and message.date.timestamp() < STARTED_AT - 5:
            return
        await message.answer("🔴 Зупиняю бота. Щоб запустити знову — натисни Run workflow на GitHub.")
        asyncio.create_task(request_stop())
        return
    if raw_text.startswith("/reset"):
        STATE.update({"selected": {}, "queue": [], "cur": None, "busy": False, "done": [], "posts": [], "post": None})
        STATE.pop("retry_ev", None)
        await message.answer("Чергу й вибір скинуто.")
        return
    if raw_text.startswith("/"):
        stop_hint = " Команда /stop завершує сеанс на GitHub." if SESSION_MINUTES > 0 else ""
        await message.answer(
            "Привіт! Вранці я надішлю дайджест: відміть кнопками потрібні події й натисни «Надіслати вибрані». "
            f"Або надішли мені текст однієї події. Команда /reset скидає чергу.{stop_hint}"
        )
        return
    STATE["queue"].append({"raw": raw_text, "pos": 1, "total": 1})
    if STATE["busy"]:
        await message.answer("Додав у чергу: зараз іде обробка іншої події.")
        return
    await advance(message)


@dp.callback_query(F.data == "retryev", F.from_user.id == ADMIN_ID)
async def handle_retry_event(callback: CallbackQuery):
    ev = STATE.pop("retry_ev", None)
    if not ev:
        await safe_answer(callback, STALE, show_alert=True)
        return
    await safe_answer(callback, "Пробую ще раз...")
    await start_event(callback.message, ev)


@dp.callback_query(F.data == "skipfail", F.from_user.id == ADMIN_ID)
async def handle_skip_failed(callback: CallbackQuery):
    STATE.pop("retry_ev", None)
    await safe_answer(callback, "Пропускаю подію")
    await advance(callback.message)


@dp.callback_query(F.data.startswith("ev_"), F.from_user.id == ADMIN_ID)
async def handle_toggle(callback: CallbackQuery):
    n = int(callback.data[3:])
    mid = callback.message.message_id
    key = f"{mid}:{n}"
    line = parse_event_line(callback.message.html_text or "", n)
    if line is None:
        await safe_answer(callback, "Не знайшов цю подію в повідомленні.", show_alert=True)
        return
    if key in STATE["selected"]:
        del STATE["selected"][key]
    else:
        STATE["selected"][key] = {"n": n, "raw": event_to_raw(line)}
    try:
        await callback.message.edit_reply_markup(reply_markup=digest_markup(callback.message.reply_markup, mid))
    except Exception as e:
        print(f"Не вдалося оновити кнопки: {e}")
    await safe_answer(callback, f"Обрано подій: {len(STATE['selected'])}")


@dp.callback_query(F.data == "sendsel", F.from_user.id == ADMIN_ID)
async def handle_sendsel(callback: CallbackQuery):
    if not STATE["selected"]:
        await safe_answer(callback, "Спершу відміть події кнопками з номерами.", show_alert=True)
        return
    items = sorted(STATE["selected"].values(), key=lambda x: x["n"])
    STATE["selected"] = {}
    for k, it in enumerate(items, 1):
        STATE["queue"].append({"raw": it["raw"], "pos": k, "total": len(items)})
    try:
        await callback.message.edit_reply_markup(
            reply_markup=digest_markup(callback.message.reply_markup, callback.message.message_id))
    except Exception as e:
        print(f"Не вдалося оновити кнопки: {e}")
    await safe_answer(callback, f"Беру в роботу: {len(items)}")
    if STATE["busy"]:
        await callback.message.answer(f"Додав {len(items)} до черги.")
        return
    await callback.message.answer(f"Беру в роботу подій: {len(items)}. Іду по черзі.")
    await advance(callback.message)


@dp.callback_query(F.data.startswith("pk_"), F.from_user.id == ADMIN_ID)
async def handle_pick(callback: CallbackQuery):
    _, gen, no = callback.data.split("_")
    gen, no = int(gen), int(no)
    cur = active_cur(gen)
    if not cur or cur["finished"] or no not in cur["paths"]:
        await safe_answer(callback, STALE, show_alert=True)
        return
    if no in cur["picks"]:
        cur["picks"].remove(no)
    elif len(cur["picks"]) >= MAX_PICKS:
        await safe_answer(callback, f"Можна обрати до {MAX_PICKS} фото. Зніми одне.", show_alert=True)
        return
    else:
        cur["picks"].append(no)
    try:
        await callback.message.edit_reply_markup(reply_markup=pick_markup(callback.message.reply_markup, cur))
    except Exception as e:
        print(f"Не вдалося оновити кнопки: {e}")
    await safe_answer(callback)


@dp.callback_query(F.data.startswith("more_"), F.from_user.id == ADMIN_ID)
async def handle_more(callback: CallbackQuery):
    cur = active_cur(int(callback.data.split("_")[1]))
    if not cur or cur["finished"]:
        await safe_answer(callback, STALE, show_alert=True)
        return
    if cur["generating"]:
        await safe_answer(callback, "Ще генерую попередні фото, зачекай.")
        return
    await safe_answer(callback, f"Генерую ще {BATCH}...")
    await send_batch(callback.message)


@dp.callback_query(F.data.startswith("done_"), F.from_user.id == ADMIN_ID)
async def handle_done(callback: CallbackQuery):
    cur = active_cur(int(callback.data.split("_")[1]))
    if not cur or cur["finished"]:
        await safe_answer(callback, STALE, show_alert=True)
        return
    if not cur["picks"]:
        await safe_answer(callback, "Обери хоча б одне фото.", show_alert=True)
        return
    cur["finished"] = True
    await safe_answer(callback, "Накладаю текст...")
    await finish_event(callback.message, cur)
    await advance(callback.message)


@dp.callback_query(F.data.startswith("skipev_"), F.from_user.id == ADMIN_ID)
async def handle_skip_event(callback: CallbackQuery):
    cur = active_cur(int(callback.data.split("_")[1]))
    if not cur or cur["finished"]:
        await safe_answer(callback, STALE, show_alert=True)
        return
    cur["finished"] = True
    await safe_answer(callback, "Пропускаю подію")
    await callback.message.answer(f"⏭ Подію {cur['pos']}/{cur['total']} пропущено.")
    await advance(callback.message)


@dp.callback_query(F.data.startswith("col_"), F.from_user.id == ADMIN_ID)
async def handle_collage(callback: CallbackQuery):
    _, gid, k = callback.data.split("_")
    post = active_post(int(gid))
    if not post or int(k) not in post.get("collages", {}):
        await safe_answer(callback, STALE, show_alert=True)
        return
    post["images"] = [post["collages"][int(k)]]
    post["caption"] = combined_caption(post["events"]) if post["mode"] == "events" else post["events"][0]["data"]["caption"]
    await safe_answer(callback, f"Колаж №{k}")
    await show_publish(callback.message, post)


@dp.callback_query(F.data.startswith("nocol_"), F.from_user.id == ADMIN_ID)
async def handle_no_collage(callback: CallbackQuery):
    post = active_post(int(callback.data.split("_")[1]))
    if not post:
        await safe_answer(callback, STALE, show_alert=True)
        return
    await safe_answer(callback, "Без колажу")
    if post["mode"] == "events":
        post["done"] = True
        STATE["posts"] = [[e] for e in post["events"]] + STATE["posts"]
        await next_post(callback.message)
        return
    post["images"] = post["events"][0]["finals"][:]
    post["caption"] = post["events"][0]["data"]["caption"]
    await show_publish(callback.message, post)


@dp.callback_query(F.data.startswith("recol_"), F.from_user.id == ADMIN_ID)
async def handle_recollage(callback: CallbackQuery):
    post = active_post(int(callback.data.split("_")[1]))
    if not post:
        await safe_answer(callback, STALE, show_alert=True)
        return
    await safe_answer(callback, "Показую варіанти колажу")
    await offer_collage(callback.message, post)


@dp.callback_query(F.data.startswith("skippost_"), F.from_user.id == ADMIN_ID)
async def handle_skip_post(callback: CallbackQuery):
    post = active_post(int(callback.data.split("_")[1]))
    if not post:
        await safe_answer(callback, STALE, show_alert=True)
        return
    post["done"] = True
    await safe_answer(callback, "Пропускаю")
    await callback.message.answer("⏭ Публікацію пропущено.")
    await next_post(callback.message)


@dp.callback_query(F.data.startswith("pub_"), F.from_user.id == ADMIN_ID)
async def handle_publish(callback: CallbackQuery):
    post = active_post(int(callback.data.split("_")[1]))
    if not post or not post["images"]:
        await safe_answer(callback, STALE, show_alert=True)
        return
    if post["publishing"]:
        await safe_answer(callback, "Вже публікую, зачекай.")
        return
    post["publishing"] = True
    await safe_answer(callback, "Завантажую в R2 і публікую в Instagram...")
    status = await callback.message.answer("☁️ Завантажую зображення в R2 та відправляю в Instagram...")
    keys = []
    try:
        urls = []
        for p in post["images"]:
            url, key = await asyncio.to_thread(upload_to_r2, p)
            urls.append(url)
            keys.append(key)
        post_id = await publish_to_instagram(urls, post["caption"])
        post["done"] = True
        await status.edit_text(f"✅ Опубліковано в Instagram! ID поста: {post_id}")
        await asyncio.to_thread(delete_from_r2, keys)
    except Exception as e:
        post["publishing"] = False
        text = str(e)
        hint = ""
        if "190" in text or "OAuthException" in text or "expired" in text.lower():
            hint = "\n\n🔑 Схоже, токен Meta прострочений (діє 60 днів). Створи новий і заміни META_ACCESS_TOKEN у .env або GitHub Secrets."
        await status.edit_text(f"❌ Помилка публікації:\n{text[:600]}{hint}\n\nМожна натиснути «Опублікувати» ще раз.")
        return
    await next_post(callback.message)


async def session_timer(minutes: int):
    if minutes > 5:
        await asyncio.sleep((minutes - 5) * 60)
        try:
            await bot.send_message(ADMIN_ID, "⏳ Залишилось 5 хвилин до автовимкнення бота на GitHub.")
        except Exception as e:
            print(f"Не вдалося надіслати попередження: {e}")
        await asyncio.sleep(5 * 60)
    else:
        await asyncio.sleep(minutes * 60)
    try:
        await bot.send_message(ADMIN_ID, "🔴 Час сеансу вичерпано — бот вимкнувся.")
    except Exception as e:
        print(f"Не вдалося надіслати повідомлення про зупинку: {e}")
    await request_stop()


async def main():
    global STARTED_AT
    STARTED_AT = time.time()
    await bot.delete_webhook(drop_pending_updates=False)
    timer_task = None
    if SESSION_MINUTES > 0:
        print(f"Єдиний бот запущено (сеанс на {SESSION_MINUTES} хв). Чекаю на події з дайджесту...")
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🟢 Бот запущено на GitHub (сеанс на {SESSION_MINUTES} хв).\n"
                "Коли завершиш — надішли /stop, щоб зекономити хвилини.",
            )
        except Exception as e:
            print(f"Не вдалося надіслати стартове повідомлення: {e}")
        timer_task = asyncio.create_task(session_timer(SESSION_MINUTES))
    else:
        print("Єдиний бот запущено. Чекаю на події з дайджесту...")
    try:
        await dp.start_polling(bot)
    finally:
        if timer_task and not timer_task.done():
            timer_task.cancel()
            try:
                await timer_task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    asyncio.run(main())
