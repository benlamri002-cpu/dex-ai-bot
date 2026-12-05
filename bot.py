"""
╔══════════════════════════════════════════════════════════╗
║           🤖 Dex AI Bot - Discord Bot                    ║
║           صنعه: Dex                                      ║
║           يتكلم جزائري باحترافية                         ║
╚══════════════════════════════════════════════════════════╝
"""

import discord
from discord.ext import commands, tasks
import io
import json
import os
import re
import random
import asyncio
import urllib.parse
import requests
from datetime import datetime
from collections import defaultdict, deque
from config import (
    DISCORD_TOKEN,
    GEMINI_API_KEY,
    GEMINI_API_KEYS,
    BAD_WORDS,
    EXPLOIT_KEYWORDS,
    CULTURAL_TOPICS,
    SYSTEM_PROMPT,
    MAX_RESPONSE_LENGTH,
)

# ─────────────────────────────────────────────────────────
# 🔄 نظام تدوير مفاتيح API (REST خفيف جداً للرام 256MB)
# ─────────────────────────────────────────────────────────
current_key_index = 0

GENERATION_CONFIG = {
    "temperature": 0.85,
    "topP": 0.92,
    "topK": 40,
    "maxOutputTokens": 500,
}

SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_ONLY_HIGH"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
]

FALLBACK_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-latest",
]
SAFE_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)
_http_session = requests.Session()


def gemini_rest_call(api_key: str, model_name: str, contents: list, system_text: str | None = None, timeout: int = 15) -> tuple[str | None, bool]:
    """استدعاء Gemini REST API مباشرة بدون مكتبات ثقيلة (يحافظ على الرام)"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
    payload = {
        "contents": contents,
        "generationConfig": GENERATION_CONFIG,
        "safetySettings": SAFETY_SETTINGS,
    }
    if system_text:
        payload["system_instruction"] = {"parts": [{"text": system_text}]}

    resp = _http_session.post(url, json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise Exception(f"HTTP {resp.status_code}: {resp.text[:250]}")

    data = resp.json()
    cands = data.get("candidates") or []
    if not cands:
        prompt_fb = data.get("promptFeedback", {})
        if prompt_fb.get("blockReason"):
            return None, True
        return None, False

    cand = cands[0]
    parts = cand.get("content", {}).get("parts") or []
    texts = [p.get("text", "") for p in parts if p.get("text")]
    if texts:
        return "\n".join(texts).strip(), False

    finish = str(cand.get("finishReason", "")).upper()
    if "SAFETY" in finish or "PROHIBITED" in finish:
        return None, True
    return None, False


class LightweightChat:
    """محادثة خفيفة تخزن آخر 16 رسالة فقط لتوفير الذاكرة"""
    def __init__(self, history: list | None = None):
        self.history = list(history) if history else []

    def send_message(self, user_text: str, api_key: str, model_name: str, timeout: int = 15) -> tuple[str | None, bool]:
        new_contents = self.history + [{"role": "user", "parts": [{"text": user_text}]}]
        text, blocked = gemini_rest_call(api_key, model_name, new_contents, system_text=SYSTEM_PROMPT, timeout=timeout)
        if text:
            self.history.append({"role": "user", "parts": [{"text": user_text}]})
            self.history.append({"role": "model", "parts": [{"text": text}]})
            if len(self.history) > 16:
                self.history = self.history[-16:]
        return text, blocked


def rotate_key(model_name: str = FALLBACK_MODELS[0]) -> str:
    """تدوير المفتاح للمفتاح التالي"""
    global current_key_index
    current_key_index = (current_key_index + 1) % len(GEMINI_API_KEYS)
    print(f"🔄 تبديل المفتاح ← المفتاح #{current_key_index + 1} ({model_name})", flush=True)
    return GEMINI_API_KEYS[current_key_index]


def generate_one_shot(prompt: str, model_name: str = FALLBACK_MODELS[0], timeout: int = 10) -> tuple[str | None, bool]:
    """طلب سريع بدون تاريخ محادثة"""
    contents = [{"role": "user", "parts": [{"text": prompt}]}]
    return gemini_rest_call(GEMINI_API_KEYS[current_key_index], model_name, contents, timeout=timeout)

# ─────────────────────────────────────────────────────────
# تخزين المحادثات + تتبع الشات العام + إعدادات الموديريشن
# ─────────────────────────────────────────────────────────
user_chats = {}
user_last_msg_time = {}       # آخر وقت تكلم فيه كل مستخدم (باش ما يجبدش مواضيع قديمة)
user_cooldowns = {}           # منع السبام لكل مستخدم
processed_message_ids = deque(maxlen=500)  # منع الرد مرتين على نفس الرسالة
USER_COOLDOWN_SECONDS = 3     # ثواني بين كل طلب للعضو
CHAT_RESET_IDLE_SECONDS = 900 # 15 دقيقة خمول = بداية موضوع جديد
GREETING_WORDS = {
    "اهلا", "اهلين", "سلام", "السلام عليكم", "سلام عليكم", "هلا",
    "مرحبا", "صباح الخير", "مساء الخير", "salam", "salut", "bonjour",
    "hi", "hello", "hey", "wach", "cv", "labas", "لاباس",
}
channel_message_buffer = defaultdict(list)  # آخر رسائل كل شانل
AUTO_CHAT_MSG_COUNT = 10      # بعد 10 رسائل حقيقية في الشات
AUTO_CHAT_MIN_USERS = 2       # لازم يكونو على الأقل شخصين يتفاعلو مع بعض
AUTO_CHAT_COOLDOWN = 240      # 4 دقائق راحة بين كل مشاركة تلقائية
last_auto_chat = {}           # آخر مرة تدخل في كل شانل
last_bot_interaction = {}     # آخر مرة تكلم فيها الناس مع البوت في كل سيرفر
last_lonely_msg = {}          # آخر مرة قالهم البوت "نسيتوني"
last_active_channel = {}      # آخر شانل كان فيه نشاط في كل سيرفر
last_gif_sent = {}            # منع إرسال GIF في كل رسالة (حد أدنى 3 دقائق بين كل GIF)
last_sticker_sent = {}        # منع إرسال ستيكر في كل رسالة (حد أدنى 3 دقائق)
last_reaction_sent = {}       # منع الرياكشن على كل رسالة (حد أدنى 45 ثانية في الشانل)
GIF_COOLDOWN_SECONDS = 180
STICKER_COOLDOWN_SECONDS = 180
REACTION_COOLDOWN_SECONDS = 45

PROFILES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "user_profiles.json")


def load_profiles() -> dict:
    """تحميل ذاكرة الأعضاء (الاسم، الجنس، المعلومات المحفوظة)"""
    if os.path.exists(PROFILES_FILE):
        try:
            with open(PROFILES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_profiles(data: dict):
    """حفظ ذاكرة الأعضاء (حد أقصى 200 عضو لتوفير الذاكرة)"""
    try:
        if len(data) > 200:
            for k in list(data.keys())[:-200]:
                del data[k]
        with open(PROFILES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


user_profiles = load_profiles()


def get_profile_context(user: discord.abc.User) -> str:
    """بناء سياق محفوظ عن المستخدم (جنسه + معلوماته)"""
    p = user_profiles.get(str(user.id))
    if not p:
        return ""
    parts = []
    if p.get("gender") == "girl":
        parts.append("الجنس: بنت (خاطبها بالمؤنث)")
    elif p.get("gender") == "boy":
        parts.append("الجنس: ولد (خاطبو بالمذكر)")
    if p.get("facts"):
        parts.append("معلومات محفوظة: " + "، ".join(p["facts"][-5:]))
    return f"[ملف {user.display_name}: {' | '.join(parts)}]\n" if parts else ""


def parse_and_clean_tags(user: discord.abc.User, raw_text: str) -> tuple[str, str | None, str | None]:
    """استخراج وسوم [SAVE: ...] و [GIF: ...] و [STICKER: ...] وحذفها من النص المرسل"""
    gif_tag = None
    sticker_tag = None

    # استخراج [SAVE: ...]
    save_matches = re.findall(r"\[SAVE:\s*([^\]]+)\]", raw_text, flags=re.IGNORECASE)
    if save_matches:
        uid = str(user.id)
        prof = user_profiles.setdefault(uid, {"name": user.display_name, "gender": "unknown", "facts": []})
        prof["name"] = user.display_name
        for item in save_matches:
            g_match = re.search(r"gender\s*=\s*(girl|boy)", item, re.IGNORECASE)
            if g_match:
                prof["gender"] = g_match.group(1).lower()
            f_match = re.search(r"fact\s*=\s*([^,\]]+)", item, re.IGNORECASE)
            if f_match:
                fact = f_match.group(1).strip()
                if fact and fact not in prof["facts"]:
                    prof["facts"].append(fact)
                    prof["facts"] = prof["facts"][-5:]
        save_profiles(user_profiles)

    # استخراج [GIF: ...]
    gif_match = re.search(r"\[GIF:\s*([a-zA-Z]+)\]", raw_text, flags=re.IGNORECASE)
    if gif_match:
        gif_tag = gif_match.group(1).lower()

    # استخراج [STICKER: ...]
    st_match = re.search(r"\[STICKER:\s*([^\]]+)\]", raw_text, flags=re.IGNORECASE)
    if st_match:
        sticker_tag = st_match.group(1).strip()

    clean = re.sub(r"\[(?:SAVE|GIF|STICKER):[^\]]*\]", "", raw_text, flags=re.IGNORECASE).strip()
    return clean, gif_tag, sticker_tag


def fetch_reaction_gif(reaction: str) -> str | None:
    """جلب رابط GIF مجاني حسب الشعور"""
    allowed = {"laugh", "wave", "cry", "happy", "smug", "dance", "bored", "shrug", "facepalm", "cool", "hug", "sad"}
    tag = reaction if reaction in allowed else "laugh"
    try:
        r = _http_session.get(f"https://api.otakugifs.xyz/gif?reaction={tag}", timeout=5)
        if r.status_code == 200:
            return r.json().get("url")
    except Exception:
        pass
    return None


BOT_MOODS = [
    "مزاجك دروك: ضاحك وتحب الطقطقة والميمز الخفيفة",
    "مزاجك دروك: رايق واجتماعي وتحب تقصّر مع صحابك",
    "مزاجك دروك: فضولي وتحب تناقش وتسمع آراءهم",
    "مزاجك دروك: فكاهي وترد السخرية بذكاء وابتكار",
    "مزاجك دروك: متحمس وعندك طاقة إيجابية",
]


def get_bot_mood_hint() -> str:
    """إعطاء مزاج متنوع للبوت باش ما يكررش نفس الأسلوب"""
    return f"[{random.choice(BOT_MOODS)}]\n"


def get_server_emojis_hint(guild: discord.Guild | None) -> str:
    """جلب عينة من إيموجيات السيرفر وستيكرز السيرفر أحياناً فقط باش ما يكثرش منهم"""
    hints = []
    if guild and guild.emojis and random.random() < 0.25:
        sample = random.sample(list(guild.emojis), min(5, len(guild.emojis)))
        hints.append(f"[إيموجيات السيرفر المتاحة (استعمل واحد فقط لو ناسب): {' '.join(str(e) for e in sample)}]")
    if guild and guild.stickers and random.random() < 0.20:
        avail = [s.name for s in guild.stickers if s.available]
        if avail:
            st_sample = random.sample(avail, min(5, len(avail)))
            hints.append(f"[ستيكرز السيرفر المتاحة (لو ناسب اكتب [STICKER: الاسم]): {', '.join(st_sample)}]")
    return ("\n".join(hints) + "\n") if hints else ""


def find_guild_sticker(guild: discord.Guild | None, name: str):
    """البحث عن ستيكر في السيرفر بالاسم"""
    if not guild or not guild.stickers or not name:
        return None
    name_l = name.lower().strip()
    for s in guild.stickers:
        if s.available and s.name.lower() == name_l:
            return s
    for s in guild.stickers:
        if s.available and name_l in s.name.lower():
            return s
    return None


def get_chat(user_id: int) -> LightweightChat:
    """الحصول على محادثة المستخدم أو إنشاء واحدة جديدة (مع حد أقصى 100 مستخدم لتوفير الرام)"""
    if user_id not in user_chats:
        if len(user_chats) >= 100:
            oldest_key = next(iter(user_chats))
            del user_chats[oldest_key]
        user_chats[user_id] = LightweightChat()
    return user_chats[user_id]

def get_channel_chat(channel_id: int) -> LightweightChat:
    """محادثة خاصة بالشانل للتدخل التلقائي"""
    key = f"channel_{channel_id}"
    if key not in user_chats:
        user_chats[key] = LightweightChat()
    return user_chats[key]


# ─────────────────────────────────────────────────────────
# فلترة الكلمات السيئة (تطبيع الحروف + حدود الكلمة)
# ─────────────────────────────────────────────────────────
def normalize_text(text: str) -> str:
    """تطبيع النص العربي لإزالة التشكيل وتوحيد الحروف والرموز المخفية"""
    # إزالة الأحرف المخفية (zero-width) والتشكيل والتطويل
    text = re.sub(r"[\u200b-\u200f\ufeff\u064B-\u065F\u0670\u0640]", "", text)
    text = text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    text = text.replace("ة", "ه").replace("ى", "ي")
    text = re.sub(r"(.)\1{2,}", r"\1", text)  # تقليص الحروف المكررة 3+ مرات
    return text


def strip_bypass(text: str) -> str:
    """إزالة المسافات والنقاط والرموز وفك تشفير الرموز البسيطة مثل (@->a, $->s, !->i)"""
    norm = normalize_text(text)
    norm = norm.replace("@", "a").replace("$", "s").replace("!", "i")
    return re.sub(r"[\s\.\-_*,/\\|~#%^&*()+=]+", "", norm)


def _compile_bad_word(word: str) -> tuple[re.Pattern, bool]:
    norm_w = normalize_text(word)
    is_arabic = any("\u0600" <= c <= "\u06FF" for c in norm_w)
    if is_arabic and len(norm_w) >= 4:
        return re.compile(re.escape(norm_w), re.IGNORECASE), True
    return re.compile(rf"(?<!\w){re.escape(norm_w)}(?!\w)", re.IGNORECASE), False


BAD_WORD_PATTERNS = [(word, *_compile_bad_word(word)) for word in BAD_WORDS]


def find_bad_word(text: str) -> str | None:
    """البحث عن كلمة سيئة (مع كشف محاولات التهرب بالمسافات والرموز)"""
    norm = normalize_text(text)
    collapsed = strip_bypass(text)
    for word, pattern, check_collapsed in BAD_WORD_PATTERNS:
        if pattern.search(norm):
            return word
        if check_collapsed and pattern.search(collapsed):
            return word
    return None


def contains_bad_words(text: str) -> bool:
    """فحص إذا كان النص يحتوي على كلمات سيئة"""
    return find_bad_word(text) is not None


def is_exploit_request(text: str) -> bool:
    """فحص إذا كان الطلب يتعلق بثغرات أو سكريبتات"""
    text_lower = text.lower()
    for keyword in EXPLOIT_KEYWORDS:
        if keyword.lower() in text_lower:
            return True
    return False


# ─────────────────────────────────────────────────────────
# إعداد البوت
# ─────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# ─────────────────────────────────────────────────────────
# الأحداث
# ─────────────────────────────────────────────────────────
@bot.event
async def on_ready():
    print(f"╔══════════════════════════════════════════╗")
    print(f"║  ✅ البوت شغال!                          ║")
    print(f"║  📛 الاسم: {bot.user.name:<28} ║")
    print(f"║  🆔 ID: {bot.user.id:<30} ║")
    print(f"║  🌐 السيرفرات: {len(bot.guilds):<24} ║")
    print(f"╚══════════════════════════════════════════╝")

    # حالة البوت
    activity = discord.Activity(
        type=discord.ActivityType.listening,
        name="منشنّي باش نهدر معاك 🇩🇿"
    )
    await bot.change_presence(status=discord.Status.online, activity=activity)
    if not lonely_check_loop.is_running():
        lonely_check_loop.start()


@tasks.loop(minutes=15)
async def lonely_check_loop():
    """إذا طولو الناس ما هدروش مع البوت، يبعث رسالة خفيفة يقولهم نسيتوني"""
    now = datetime.now().timestamp()
    for guild in bot.guilds:
        ch_id = last_active_channel.get(guild.id)
        last_int = last_bot_interaction.get(guild.id, 0)
        last_lonely = last_lonely_msg.get(guild.id, 0)
        if not ch_id or not last_int:
            continue
        # لو فاتو 50 دقيقة بلا ما يهدروا معاه، وما بعتش "نسيتوني" في آخر 3 ساعات
        if (now - last_int) >= 3000 and (now - last_lonely) >= 10800:
            ch = guild.get_channel(ch_id)
            if not ch:
                continue
            last_lonely_msg[guild.id] = now
            messages = [
                "ياو نسيتوني ولا واش؟ راني قاعد وحدي هنا 🥲",
                "صحا صحا، كي تفرغو هدرة تفكروني برك 😂",
                "شكون مازال صاحي ولا قاع خليتوني وحدي؟ 👀",
                "راني هنا نستنى فيكم، واحد ما سقسا عليا اليوم 😅",
            ]
            text = random.choice(messages)
            gif_url = await asyncio.to_thread(fetch_reaction_gif, random.choice(["bored", "cry"]))
            try:
                await ch.send(text, allowed_mentions=SAFE_MENTIONS)
                if gif_url and random.random() < 0.6:
                    await ch.send(gif_url)
            except Exception:
                pass


async def maybe_add_reaction(message: discord.Message):
    """إضافة رياكشن طبيعي على حسب جو الرسالة (مو دائماً، بحد زمني 45 ثانية)"""
    text = message.content.lower().strip()
    if len(text) < 3 or random.random() > 0.12:
        return

    now = datetime.now().timestamp()
    if (now - last_reaction_sent.get(message.channel.id, 0)) < REACTION_COOLDOWN_SECONDS:
        return

    emoji = None
    # 1. ضحك وتمسخير وميمز
    if any(w in text for w in ("هههه", "hhh", "mdr", "lol", "😂", "🤣", "مت", "قتلتني", "تمسخير", "تضحك")):
        emoji = random.choice(["😂", "🤣", "💀"])
    # 2. صدمة أو استغراب أو طقطقة خفيفة
    elif any(w in text for w in ("مستحيل", "ياو", "بصح", "علاش", "واش راك تقول", "والله؟", "wtf", "bruh")):
        emoji = random.choice(["👀", "🤨", "😭"])
    # 3. كلام واعر وحماس
    elif any(w in text for w in ("واعر", "مليح", "برافو", "bravo", "top", "🔥", "أسطورة", "كفو", "gg")):
        emoji = random.choice(["🔥", "💯", "👏"])
    # 4. تحية وشكر ومحبة
    elif any(w in text for w in ("سلام", "اهلا", "صباح الخير", "يعطيك الصحة", "شكرا", "merci", "❤️")):
        emoji = random.choice(["👋", "❤️", "👍"])
    # 5. أحياناً إيموجي السيرفر المخصص
    elif message.guild and message.guild.emojis and random.random() < 0.30:
        avail = [e for e in message.guild.emojis if e.available]
        if avail:
            emoji = random.choice(avail)

    if emoji:
        try:
            await message.add_reaction(emoji)
            last_reaction_sent[message.channel.id] = now
        except Exception:
            pass


SEARCH_TRIGGERS = (
    "معنى كلمة", "وش معنتها", "واش معنتها", "ما معنى", "تعريف",
    "ابحثلي على", "ابحث على", "ابحث عن", "ديرلي سيرش", "سيرش على",
    "شكون هو", "شكون هي", "search ", "define ", "meaning of ",
)


def extract_search_query(text: str) -> str | None:
    """استخراج كلمة أو موضوع البحث إذا طلب المستخدم بحث أو معنى كلمة"""
    lower = text.lower().strip()
    for trigger in SEARCH_TRIGGERS:
        if trigger in lower:
            q = re.sub(re.escape(trigger), "", text, flags=re.IGNORECASE).strip(" :؟?!،,-")
            return q if q else text
    return None


def _sync_web_search(query: str) -> str:
    """بحث مجاني سريع من ويكيبيديا العربية والإنجليزية و DuckDuckGo"""
    snippets = []
    headers = {"User-Agent": "DexAIBot/1.0"}

    # 1. ويكيبيديا العربية
    try:
        r = requests.get(
            "https://ar.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": 2},
            headers=headers,
            timeout=5,
        )
        if r.status_code == 200:
            for h in r.json().get("query", {}).get("search", []):
                clean_snip = re.sub(r"<[^>]+>", "", h.get("snippet", "")).strip()
                if clean_snip:
                    snippets.append(f"- {h['title']}: {clean_snip}")
    except Exception:
        pass

    # 2. ويكيبيديا الإنجليزية (لو ما لقاش نتائج كافية)
    if not snippets:
        try:
            r = requests.get(
                "https://en.wikipedia.org/w/api.php",
                params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": 2},
                headers=headers,
                timeout=5,
            )
            if r.status_code == 200:
                for h in r.json().get("query", {}).get("search", []):
                    clean_snip = re.sub(r"<[^>]+>", "", h.get("snippet", "")).strip()
                    if clean_snip:
                        snippets.append(f"- {h['title']}: {clean_snip}")
        except Exception:
            pass

    # 3. DuckDuckGo Instant Answer
    if not snippets:
        try:
            r = requests.get(
                "https://api.duckduckgo.com/",
                params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
                headers=headers,
                timeout=5,
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("AbstractText"):
                    snippets.append(f"- {data['AbstractText']}")
        except Exception:
            pass

    return "\n".join(snippets[:3])


async def search_web_info(query: str) -> str:
    return await asyncio.to_thread(_sync_web_search, query)


IMAGE_TRIGGERS = (
    "ارسملي", "ارسم", "ولدلي صورة", "ديرلي صورة", "صنعلي صورة",
    "اعطيني صورة", "ابعتلي صورة", "ابعثلي صورة", "توليد صورة",
    "generate image", "draw ", "imagine ",
)


def extract_image_prompt(text: str) -> str | None:
    """استخراج وصف الصورة إذا طلب المستخدم توليد صورة"""
    lower = text.lower().strip()
    for trigger in IMAGE_TRIGGERS:
        if lower.startswith(trigger):
            prompt = text[len(trigger):].strip(" :،,-")
            return prompt if prompt else text
        if trigger in lower and ("صورة" in lower or "ارسم" in lower or "image" in lower or "draw" in lower):
            return text
    return None


async def translate_to_image_prompt(user_prompt: str) -> str:
    """ترجمة وصف الصورة للإنجليزية عبر Gemini باش تطلع الصورة احترافية"""
    try:
        translate_prompt = (
            f"Translate and expand this image request into a concise, vivid English image generation prompt "
            f"(max 30 words, no explanations, output ONLY the English prompt):\n{user_prompt}"
        )
        for _ in range(min(3, len(GEMINI_API_KEYS))):
            try:
                txt, _ = await asyncio.to_thread(generate_one_shot, translate_prompt, FALLBACK_MODELS[0], 10)
                if txt:
                    return txt.strip().splitlines()[0]
            except Exception as err:
                if any(k in str(err).lower() for k in ("quota", "rate", "429", "resource", "503", "timeout")):
                    rotate_key()
                else:
                    break
    except Exception:
        pass
    return user_prompt


async def generate_and_send_image(channel_or_message, prompt_text: str, reply_to: discord.Message | None = None):
    """توليد صورة وإرسالها في الديسكورد"""
    if contains_bad_words(prompt_text) or is_exploit_request(prompt_text):
        msg = "⛔ ما نقدرش نولد هاد النوع من الصور يا صاحبي."
        if reply_to:
            await reply_to.reply(msg)
        else:
            await channel_or_message.send(msg)
        return

    target_ch = reply_to.channel if reply_to else channel_or_message
    async with target_ch.typing():
        try:
            en_prompt = await translate_to_image_prompt(prompt_text)
            encoded = urllib.parse.quote(en_prompt)
            seed = random.randint(1, 999999)
            url = f"https://image.pollinations.ai/prompt/{encoded}?width=768&height=768&seed={seed}&nologo=true"

            resp = await asyncio.to_thread(requests.get, url, timeout=30)
            if resp.status_code != 200 or len(resp.content) < 1000:
                raise Exception(f"HTTP {resp.status_code}")

            img_file = discord.File(io.BytesIO(resp.content), filename="dex_ai_image.jpg")
            embed = discord.Embed(
                title="🎨 هاهي الصورة لي طلبتها!",
                description=f"**الوصف:** {prompt_text[:200]}",
                color=0x9B59B6,
            )
            embed.set_image(url="attachment://dex_ai_image.jpg")
            embed.set_footer(text="توليد Dex AI 🇩🇿")

            if reply_to:
                await reply_to.reply(embed=embed, file=img_file)
            else:
                await target_ch.send(embed=embed, file=img_file)
        except Exception as e:
            print(f"[IMG ERROR] {e}", flush=True)
            err_txt = "😅 ما قدرتش نولد الصورة دروك يا خويا، عاود جرّب من بعد شوية."
            if reply_to:
                await reply_to.reply(err_txt)
            else:
                await target_ch.send(err_txt)


@bot.event
async def on_message(message: discord.Message):
    # تجاهل رسائل البوت نفسه ومنع المعالجة المكررة لنفس الرسالة
    if message.author.bot:
        return
    if message.id in processed_message_ids:
        return
    processed_message_ids.append(message.id)

    # ═══════════════════════════════════════════
    # 🔍 تحديد نوع التفاعل (جلب الرسالة المردود عليها مرة واحدة فقط)
    # ═══════════════════════════════════════════
    is_mentioned = bot.user in message.mentions
    is_reply_to_bot = False
    ref_msg = None
    if message.reference and message.reference.message_id:
        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
            if ref_msg.author == bot.user:
                is_reply_to_bot = True
        except Exception:
            pass

    should_respond = is_mentioned or is_reply_to_bot

    if message.guild:
        last_active_channel[message.guild.id] = message.channel.id
        if should_respond:
            last_bot_interaction[message.guild.id] = datetime.now().timestamp()

    # ═══════════════════════════════════════════
    # 💬 نظام التدخل التلقائي + رياكشنات في الشات العام
    # ═══════════════════════════════════════════
    if not should_respond and message.guild:
        clean_msg = message.content.strip()
        # تجاهل الرسائل القصيرة جداً أو الأوامر
        if len(clean_msg) >= 3 and not clean_msg.startswith("!"):
            channel_id = message.channel.id
            channel_message_buffer[channel_id].append({
                "msg": message,
                "author_id": message.author.id,
                "author": message.author.display_name,
                "content": clean_msg,
                "time": datetime.now().strftime('%H:%M'),
            })
            if len(channel_message_buffer[channel_id]) > 20:
                channel_message_buffer[channel_id] = channel_message_buffer[channel_id][-20:]

            # رياكشن طبيعي أحياناً
            await maybe_add_reaction(message)

            now = datetime.now().timestamp()
            last_time = last_auto_chat.get(channel_id, 0)
            buf = channel_message_buffer[channel_id]
            unique_users = len({m.get("author_id") for m in buf if m.get("author_id")})

            if len(buf) >= AUTO_CHAT_MSG_COUNT and unique_users >= AUTO_CHAT_MIN_USERS and (now - last_time) > AUTO_CHAT_COOLDOWN:
                if random.random() < 0.35:
                    last_auto_chat[channel_id] = now
                    await auto_chat_respond(message.channel, channel_id)

    # ═══════════════════════════════════════════
    # إذا ما كانش منشن ولا ريبلاي، خلّي الأوامر فقط
    # ═══════════════════════════════════════════
    if not should_respond:
        await bot.process_commands(message)
        return

    # إزالة المنشن من النص
    user_text = re.sub(r'<@!?\d+>', '', message.content).strip()

    if not user_text:
        await message.reply(
            "وش راك خويا؟ 👋 منشنّي وقولي واش تحب!"
        )
        return

    # ═══════════════════════════════════════════
    # 🛡️ فلترة السب في الخاص (DM)
    # ═══════════════════════════════════════════
    if not message.guild and contains_bad_words(user_text):
        responses = [
            "⛔ يا صاحبي، الكلام الزين هو لي يبقى. ما نقبلش الشتيمة، هدر معايا بالاحترام وأنا نجاوبك 🙏",
            "🚫 واش هاد الكلام يا خويا؟ أنا نحترمك، احترمني. بدّل كلامك وأنا هنا نعاونك 💪",
            "❌ ما نقدرش نقبل هاد الهدرة. الاحترام أساس كل حوار، عاود كلامك بطريقة محترمة 🤝",
        ]
        await message.reply(random.choice(responses))
        return

    # ═══════════════════════════════════════════
    # 🔒 حماية من طلبات الثغرات
    # ═══════════════════════════════════════════
    if is_exploit_request(user_text):
        await message.reply(
            "🔒 ما نقدرش نعطيك سكريبتات ولا ثغرات يا صاحبي.\n"
            "أنا هنا باش نعاونك في حوايج مفيدة ومحترمة.\n"
            "لوكان عندك سؤال آخر، أنا حاضر! 💡"
        )
        return

    # ═══════════════════════════════════════════
    # ⏱️ حماية من السبام (Cooldown للعضو)
    # ═══════════════════════════════════════════
    now_ts = datetime.now().timestamp()
    last_user_ts = user_cooldowns.get(message.author.id, 0)
    if now_ts - last_user_ts < USER_COOLDOWN_SECONDS:
        return
    user_cooldowns[message.author.id] = now_ts

    # ═══════════════════════════════════════════
    # 🎨 طلب توليد صورة بالمنشن
    # ═══════════════════════════════════════════
    img_prompt = extract_image_prompt(user_text)
    if img_prompt:
        await generate_and_send_image(message.channel, img_prompt, reply_to=message)
        return

    # ═══════════════════════════════════════════
    # 🤖 توليد الرد بالذكاء الاصطناعي
    # ═══════════════════════════════════════════
    await generate_ai_reply(message, user_text, ref_msg)
    await bot.process_commands(message)


async def generate_ai_reply(message: discord.Message, user_text: str, ref_msg: discord.Message | None = None):
    """توليد رد AI وإرساله"""
    print(f"[MSG] {message.author.display_name} ({message.author.id}): {user_text[:60]}", flush=True)
    async with message.channel.typing():
        try:
            now_ts = datetime.now().timestamp()
            last_ts = user_last_msg_time.get(message.author.id, 0)
            user_last_msg_time[message.author.id] = now_ts

            # إذا بعت تحية جديدة أو فاتت 15 دقيقة خمول، نبداو محادثة نظيفة بلا مواضيع قديمة
            clean_norm = normalize_text(user_text).strip().lower()
            is_fresh_greeting = (clean_norm in GREETING_WORDS) and (ref_msg is None)
            if is_fresh_greeting or (now_ts - last_ts > CHAT_RESET_IDLE_SECONDS):
                user_chats.pop(message.author.id, None)

            is_new_chat = message.author.id not in user_chats
            chat = get_chat(message.author.id)

            # لو أول رسالة للعضو وجاية كرد على تدخل البوت، نمرر آخر سياق الشات العام
            channel_ctx = ""
            if is_new_chat and message.guild:
                recent = channel_message_buffer.get(message.channel.id, [])[-4:]
                if recent:
                    lines = "\n".join(f"- {m['author']}: {m['content']}" for m in recent)
                    channel_ctx = f"[سياق الشات العام قبلها:\n{lines}]\n"

            reply_context = ""
            if ref_msg and ref_msg.content:
                reply_context = f" [رداً على: \"{ref_msg.content[:120]}\"]"

            # بحث سريع من الويب لو سأل عن معنى كلمة أو معلومة بحثية
            search_ctx = ""
            search_q = extract_search_query(user_text)
            if search_q:
                found = await search_web_info(search_q)
                if found:
                    search_ctx = f"\n[نتائج بحث موثوقة من الويب حول '{search_q}':\n{found}\nاستعملها باش تشرح المعنى بدقة وبالجزائرية]"

            profile_ctx = get_profile_context(message.author)
            emojis_hint = get_server_emojis_hint(message.guild)
            mood_hint = get_bot_mood_hint()
            context_text = f"{mood_hint}{profile_ctx}{emojis_hint}{channel_ctx}[المتحدث: {message.author.display_name}]{reply_context}: {user_text}{search_ctx}"

            # محاولة الإرسال مع تدوير المفاتيح + موديلات بديلة عند الخطأ
            reply_text = None
            was_safety_blocked = False
            last_error = None

            for model_name in FALLBACK_MODELS:
                attempts = 0
                max_attempts = len(GEMINI_API_KEYS)
                while attempts < max_attempts:
                    try:
                        api_key = GEMINI_API_KEYS[current_key_index]
                        reply_text, was_safety_blocked = await asyncio.to_thread(
                            chat.send_message,
                            context_text,
                            api_key,
                            model_name,
                            15,
                        )
                        if reply_text or was_safety_blocked:
                            break
                        raise Exception("Empty response from model")
                    except Exception as api_err:
                        err_str = str(api_err).lower()
                        last_error = api_err
                        if any(k in err_str for k in ("invalid", "history", "400", "content")):
                            chat.history.clear()
                            attempts += 1
                        elif any(k in err_str for k in ("quota", "rate", "429", "resource", "timeout", "deadline", "503", "500", "unavailable", "empty")):
                            rotate_key(model_name)
                            attempts += 1
                        else:
                            break
                if reply_text or was_safety_blocked:
                    break

            if was_safety_blocked:
                await message.reply("⚠️ ما نقدرش نجاوب على هاد السؤال يا صاحبي. جرّب سؤال آخر! 🤔", allowed_mentions=SAFE_MENTIONS)
                return

            if not reply_text:
                raise last_error or Exception("All models/keys failed")

            # استخراج وحفظ الذاكرة [SAVE: ...] والـ GIF [GIF: ...] والستيكر [STICKER: ...]
            reply_text, gif_tag, sticker_tag = parse_and_clean_tags(message.author, reply_text)
            if not reply_text:
                reply_text = "هههه 👍"

            sticker_obj = None
            if sticker_tag and message.guild:
                now_st = datetime.now().timestamp()
                if (now_st - last_sticker_sent.get(message.channel.id, 0)) >= STICKER_COOLDOWN_SECONDS:
                    sticker_obj = find_guild_sticker(message.guild, sticker_tag)
                    if sticker_obj:
                        last_sticker_sent[message.channel.id] = now_st

            # تقسيم الرد إذا كان طويلاً
            if len(reply_text) > MAX_RESPONSE_LENGTH:
                chunks = split_message(reply_text, MAX_RESPONSE_LENGTH)
                for i, chunk in enumerate(chunks):
                    if i == 0:
                        await message.reply(chunk, allowed_mentions=SAFE_MENTIONS)
                    else:
                        await message.channel.send(chunk, allowed_mentions=SAFE_MENTIONS)
                if sticker_obj:
                    try:
                        await message.channel.send(stickers=[sticker_obj])
                    except Exception:
                        pass
            else:
                kwargs = {"allowed_mentions": SAFE_MENTIONS}
                if sticker_obj:
                    kwargs["stickers"] = [sticker_obj]
                try:
                    await message.reply(reply_text, **kwargs)
                except Exception:
                    await message.reply(reply_text, allowed_mentions=SAFE_MENTIONS)

            if gif_tag:
                now_gif = datetime.now().timestamp()
                if (now_gif - last_gif_sent.get(message.channel.id, 0)) >= GIF_COOLDOWN_SECONDS and random.random() < 0.45:
                    gif_url = await asyncio.to_thread(fetch_reaction_gif, gif_tag)
                    if gif_url:
                        last_gif_sent[message.channel.id] = now_gif
                        await message.channel.send(gif_url)

        except Exception as e:
            error_msg = str(e)
            print(f"[ERROR] {error_msg}", flush=True)

            if "quota" in error_msg.lower() or "rate" in error_msg.lower() or "429" in error_msg.lower():
                await message.reply(
                    "⏳ يا خويا، عندي بزاف الطلبات دروك. عاود حاول من بعد شوية! 🔄"
                )
            elif "safety" in error_msg.lower() or "blocked" in error_msg.lower():
                await message.reply(
                    "⚠️ ما نقدرش نجاوب على هاد السؤال يا صاحبي. جرّب سؤال آخر! 🤔"
                )
            else:
                await message.reply(
                    "😅 صرا مشكل تقني يا خويا. عاود حاول من بعد! 🔧"
                )


async def auto_chat_respond(channel, channel_id: int):
    """البوت يتدخل تلقائياً كإنسان حقيقي: يفهم السياق، يرد على رسالة معينة أو يشارك في الشات"""
    try:
        recent_msgs = channel_message_buffer.get(channel_id, [])[-12:]
        if not recent_msgs:
            return

        conversation = "\n".join(
            f"[{i}] {m['author']}: {m['content']}"
            for i, m in enumerate(recent_msgs)
        )

        prompt = (
            f"{SYSTEM_PROMPT}\n\n"
            f"---\n"
            f"راك في شات عام مع صحابك. اقرا هاد المحادثة مليح وافهم واش راهم يهدرو:\n"
            f"{conversation}\n\n"
            f"تصرّف كيما إنسان حقيقي في الشات:\n"
            f"- لو حاب ترد على رسالة شخص معيّن (نكتة، سؤال، رأي)، اكتب بالضبط: REPLY <رقم الرسالة>: <ردك بالجزائرية>\n"
            f"- لو حاب تعلّق تعليق عام على الموضوع، اكتب بالضبط: CHAT: <تعليقك بالجزائرية>\n"
            f"- لو الهدرة ما تستاهلش التدخل أو كلام فارغ، اكتب فقط: SKIP\n"
            f"ملاحظة: خلي ردك قصير وطبيعي (جملة أو جملتين فقط، بلا تكلف، وفي صلب الموضوع)."
        )

        raw_reply = None
        for model_name in FALLBACK_MODELS:
            attempts = 0
            while attempts < min(4, len(GEMINI_API_KEYS)):
                try:
                    raw_reply, _ = await asyncio.to_thread(
                        generate_one_shot,
                        prompt,
                        model_name,
                        12,
                    )
                    if raw_reply:
                        break
                except Exception as api_err:
                    err_str = str(api_err).lower()
                    if any(k in err_str for k in ("quota", "rate", "429", "resource", "timeout", "deadline", "503", "500")):
                        rotate_key(model_name)
                        attempts += 1
                    else:
                        break
            if raw_reply:
                break

        if not raw_reply:
            return

        raw_reply = raw_reply.strip()
        if raw_reply.upper().startswith("SKIP"):
            return

        target_msg = None
        reply_text = raw_reply

        m_reply = re.match(r"^REPLY\s+(\d+)\s*:\s*(.+)$", raw_reply, re.IGNORECASE | re.DOTALL)
        m_chat = re.match(r"^CHAT\s*:\s*(.+)$", raw_reply, re.IGNORECASE | re.DOTALL)
        if m_reply:
            idx = int(m_reply.group(1))
            reply_text = m_reply.group(2).strip()
            if 0 <= idx < len(recent_msgs):
                target_msg = recent_msgs[idx].get("msg")
        elif m_chat:
            reply_text = m_chat.group(1).strip()

        if not reply_text:
            return
        if len(reply_text) > 400:
            reply_text = reply_text[:397] + "..."

        # كتابة طبيعية بسرعة إنسان
        delay = min(4.0, 1.0 + len(reply_text) * 0.025)
        async with channel.typing():
            await asyncio.sleep(delay)

        if target_msg:
            try:
                await target_msg.reply(reply_text, mention_author=False, allowed_mentions=SAFE_MENTIONS)
            except Exception:
                await channel.send(reply_text, allowed_mentions=SAFE_MENTIONS)
        else:
            await channel.send(reply_text, allowed_mentions=SAFE_MENTIONS)

        # حفظ رد البوت في السياق ومسح القديم
        channel_message_buffer[channel_id] = channel_message_buffer[channel_id][-2:] + [{
            "msg": None,
            "author_id": None,
            "author": bot.user.display_name,
            "content": reply_text,
            "time": datetime.now().strftime('%H:%M'),
        }]

    except Exception as e:
        print(f"[AUTO-CHAT ERROR] {e}", flush=True)


def split_message(text: str, max_length: int) -> list:
    """تقسيم الرسالة الطويلة"""
    chunks = []
    while len(text) > max_length:
        split_at = text.rfind("\n", 0, max_length)
        if split_at == -1:
            split_at = text.rfind(" ", 0, max_length)
        if split_at == -1:
            split_at = max_length
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip()
    if text:
        chunks.append(text)
    return chunks


# ─────────────────────────────────────────────────────────
# الأوامر
# ─────────────────────────────────────────────────────────
@bot.command(name="help", aliases=["مساعدة"])
async def help_command(ctx):
    """عرض قائمة الأوامر"""
    embed = discord.Embed(
        title="🤖 Dex AI Bot - المساعدة",
        description="مرحبا بيك! أنا بوت ذكي نهدر بالجزائرية 🇩🇿",
        color=0x2ECC71,
    )
    embed.add_field(
        name="💬 كيفاش تهدر معايا؟",
        value="منشنّي (`@BotName`) وقولي واش تحب!",
        inline=False,
    )
    embed.add_field(
        name="📚 المواضيع لي نعرفهم",
        value=(
            "• 🏛️ التاريخ والحضارة\n"
            "• 🌍 الثقافة والتقاليد\n"
            "• 🔬 العلوم والتكنولوجيا\n"
            "• 📖 الأدب والشعر\n"
            "• ⚽ الرياضة\n"
            "• 🎵 الفن والموسيقى\n"
            "• 💡 نصائح ومعلومات عامة\n"
            "• 🇩🇿 كل ما يخص الجزائر"
        ),
        inline=False,
    )
    embed.add_field(
        name="⚙️ الأوامر",
        value=(
            "`!help` / `!مساعدة` - هاد القائمة\n"
            "`!بحث <كلمة>` / `!معنى` - بحث على معنى كلمة أو موضوع من الويب\n"
            "`!صورة <الوصف>` / `!imagine` - توليد صورة بالذكاء الاصطناعي\n"
            "`!info` / `!معلومات` - معلومات على البوت\n"
            "`!reset` / `!مسح` - مسح المحادثة\n"
            "`!ping` - فحص السرعة\n"
            "`!topics` / `!مواضيع` - المواضيع المتاحة"
        ),
        inline=False,
    )
    embed.set_footer(text="صنعني Dex بكل ❤️ | 🇩🇿")
    embed.set_thumbnail(url=bot.user.avatar.url if bot.user.avatar else "")

    await ctx.send(embed=embed)


@bot.command(name="info", aliases=["معلومات"])
async def info_command(ctx):
    """معلومات عن البوت"""
    embed = discord.Embed(
        title="ℹ️ معلومات Dex AI Bot",
        color=0x3498DB,
    )
    embed.add_field(name="👨‍💻 صانع البوت", value="**Dex**", inline=True)
    embed.add_field(name="🤖 نوع الذكاء", value="Gemini AI", inline=True)
    embed.add_field(name="🌐 السيرفرات", value=str(len(bot.guilds)), inline=True)
    embed.add_field(name="👥 المستخدمين", value=str(len(set(bot.get_all_members()))), inline=True)
    embed.add_field(name="🏓 البينغ", value=f"{round(bot.latency * 1000)}ms", inline=True)
    embed.add_field(name="🇩🇿 اللغة", value="جزائرية / عربية", inline=True)
    embed.set_footer(text="ابتكرني Dex 💜")

    await ctx.send(embed=embed)


@bot.command(name="reset", aliases=["مسح"])
async def reset_command(ctx):
    """مسح تاريخ المحادثة"""
    user_id = ctx.author.id
    if user_id in user_chats:
        del user_chats[user_id]
    await ctx.send("🗑️ تمسحت المحادثة تاعك يا خويا! نقدرو نبداو من جديد 🔄")


@bot.command(name="ping")
async def ping_command(ctx):
    """فحص سرعة البوت"""
    latency = round(bot.latency * 1000)
    if latency < 100:
        status = "🟢 ممتاز"
    elif latency < 200:
        status = "🟡 مقبول"
    else:
        status = "🔴 بطيء"

    await ctx.send(f"🏓 البينغ: **{latency}ms** | الحالة: {status}")


@bot.command(name="topics", aliases=["مواضيع"])
async def topics_command(ctx):
    """عرض المواضيع المتاحة"""
    embed = discord.Embed(
        title="📚 المواضيع لي نقدر نهدر فيهم",
        description="منشنّي واسألني على أي موضوع من هادو! 👇",
        color=0xE74C3C,
    )
    for emoji, topic, desc in CULTURAL_TOPICS:
        embed.add_field(name=f"{emoji} {topic}", value=desc, inline=True)

    embed.set_footer(text="صنعني Dex 🇩🇿 | منشنّي وسقسيني!")
    await ctx.send(embed=embed)


@bot.command(name="search", aliases=["بحث", "معنى", "سيرش"])
async def search_command(ctx, *, query: str = None):
    """البحث عن معنى كلمة أو معلومة من الويب"""
    if not query:
        await ctx.reply("🔍 اكتب الكلمة أو الموضوع لي تحب نبحثلك عليه! مثال: `!معنى خوارزمية`")
        return
    if contains_bad_words(query) or is_exploit_request(query):
        await ctx.reply("⛔ ما نقدرش نبحث على هاد الحاجة يا صاحبي.")
        return
    await generate_ai_reply(ctx.message, f"معنى كلمة {query}")


@bot.command(name="imagine", aliases=["صورة", "img", "ارسم"])
async def imagine_command(ctx, *, prompt: str = None):
    """توليد صورة بالذكاء الاصطناعي"""
    if not prompt:
        await ctx.reply("🎨 اكتب وصف الصورة لي تحبها! مثال: `!صورة قط يلبس نظارات في الجزائر`")
        return
    await generate_and_send_image(ctx.channel, prompt, reply_to=ctx.message)


@bot.event
async def on_command_error(ctx, error):
    """تجاهل الأوامر غير الموجودة بدل طباعة أخطاء في الكونسول"""
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.CheckFailure):
        return
    print(f"[CMD ERROR] {error}", flush=True)


# ─────────────────────────────────────────────────────────
# تشغيل البوت
# ─────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("🚀 جاري تشغيل Dex AI Bot...")
    bot.run(DISCORD_TOKEN)
