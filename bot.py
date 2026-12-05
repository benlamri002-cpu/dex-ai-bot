"""
╔══════════════════════════════════════════════════════════╗
║           🤖 Dex AI Bot - Discord Bot                    ║
║           صنعه: Dex                                      ║
║           يتكلم جزائري باحترافية                         ║
╚══════════════════════════════════════════════════════════╝
"""

import discord
from discord.ext import commands
import io
import json
import os
import re
import random
import asyncio
import urllib.parse
import requests
from datetime import datetime, timedelta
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
    "temperature": 0.6,
    "topP": 0.9,
    "topK": 40,
    "maxOutputTokens": 600,
}

SAFETY_SETTINGS = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_MEDIUM_AND_ABOVE"},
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

MOD_CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "moderation_config.json")


def load_mod_config() -> dict:
    """تحميل إعدادات الحماية لكل سيرفر"""
    if os.path.exists(MOD_CONFIG_FILE):
        try:
            with open(MOD_CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_mod_config(data: dict):
    """حفظ إعدادات الحماية"""
    with open(MOD_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


mod_configs = load_mod_config()


def get_guild_mod(guild_id: int) -> dict:
    """إعدادات السيرفر الافتراضية أو المحفوظة"""
    key = str(guild_id)
    if key not in mod_configs:
        mod_configs[key] = {
            "log_channel_id": None,
            "timeout_minutes": 10,
            "delete_message": True,
        }
        save_mod_config(mod_configs)
    return mod_configs[key]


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


async def handle_server_bad_word(message: discord.Message, matched_word: str, severity: str = "قوي"):
    """معالجة السب المتوسط/القوي في السيرفر: حذف + تايم أوت + لوق"""
    mod_cfg = get_guild_mod(message.guild.id)
    timeout_minutes = mod_cfg.get("timeout_minutes", 10)
    delete_msg = mod_cfg.get("delete_message", True)
    log_channel_id = mod_cfg.get("log_channel_id")

    original_content = message.content
    actions_taken = []

    # 1. حذف الرسالة إذا مفعل
    if delete_msg:
        try:
            await message.delete()
            actions_taken.append("🗑️ تم حذف الرسالة")
        except discord.Forbidden:
            actions_taken.append("⚠️ ما قدرتش نحذف الرسالة (نقص صلاحيات)")
        except discord.NotFound:
            pass
    else:
        actions_taken.append("📝 الرسالة بقات (الحذف معطّل)")

    # 2. إعطاء تايم أوت
    if timeout_minutes > 0 and isinstance(message.author, discord.Member):
        try:
            await message.author.timeout(
                timedelta(minutes=timeout_minutes),
                reason=f"سب ({severity}): {matched_word}",
            )
            actions_taken.append(f"⏳ تايم أوت: {timeout_minutes} دقيقة")
        except discord.Forbidden:
            actions_taken.append("⚠️ ما قدرتش نعطيه تايم أوت (رتبتو عالية أو نقص صلاحيات)")
        except Exception as e:
            actions_taken.append(f"⚠️ خطأ في التايم أوت: {e}")
    else:
        actions_taken.append("⏸️ التايم أوت معطّل")

    # 3. تنبيه مختصر في الشانل (ينحذف تلقائياً بعد 7 ثواني)
    try:
        timeout_note = f" (تايم أوت {timeout_minutes} د)" if any("تايم أوت:" in a for a in actions_taken) else ""
        await message.channel.send(
            f"⛔ {message.author.mention} احترم روحك يا خويا! ممنوع هاد الكلام هنا{timeout_note}.",
            delete_after=7,
        )
    except Exception:
        pass

    # 4. إرسال التقرير في الروم المخصصة
    if log_channel_id:
        log_channel = message.guild.get_channel(log_channel_id)
        if log_channel is None:
            try:
                log_channel = await message.guild.fetch_channel(log_channel_id)
            except Exception:
                log_channel = None

        if log_channel:
            sev_badge = "🔴 قوي" if severity == "قوي" else "🟠 متوسط"
            embed = discord.Embed(
                title=f"🚨 رصد سب ({sev_badge})",
                color=0xE74C3C if severity == "قوي" else 0xE67E22,
                timestamp=datetime.now(),
            )
            embed.add_field(
                name="👤 العضو",
                value=f"{message.author.mention}\n`{message.author.name}` (`{message.author.id}`)",
                inline=True,
            )
            embed.add_field(
                name="📍 الروم",
                value=f"{message.channel.mention}",
                inline=True,
            )
            embed.add_field(
                name="⚠️ الخطورة / السبب",
                value=f"{sev_badge}\n||{matched_word}||",
                inline=True,
            )
            content_preview = original_content[:1000] if original_content else "—"
            embed.add_field(
                name="💬 الكلام لي قالو",
                value=f"```{content_preview}```",
                inline=False,
            )
            embed.add_field(
                name="⚡ الإجراءات",
                value="\n".join(actions_taken),
                inline=False,
            )
            embed.set_footer(text="نظام الحماية الذكي | Dex AI")
            try:
                await log_channel.send(embed=embed)
            except Exception as e:
                print(f"[MOD-LOG ERROR] {e}", flush=True)


async def ai_moderate_message(message: discord.Message):
    """فحص ذكي بالـ AI في الخلفية لاكتشاف السب الجزائري وتشفيره (خفيف مسموح، متوسط/قوي يتعاقب)"""
    try:
        clean = re.sub(r"<@!?\d+>", "", message.content).strip()
        if len(clean) < 4 or clean.startswith("!"):
            return
        if normalize_text(clean).strip().lower() in GREETING_WORDS:
            return

        mod_prompt = (
            "أنت مشرف ذكي تفهم اللهجة الجزائرية والمغاربية والعربية والفرنسية والإنجليزية وتفهم تشفيرات السب (أرقام بدل حروف مثل 3/7/9، حروف متفرقة، رموز، قلب حروف).\n"
            "صنّف هاد الرسالة حسب خطورة السب الحقيقي:\n"
            "- NONE: كلام عادي ما فيهش سب.\n"
            "- MILD: سب خفيف أو عادي في الهدرة اليومية (مثل: كلب، حمار، غبي، قود، قوده، تافه، بغل).\n"
            "- MEDIUM: سب متوسط مهين بالجزائرية أو لعن واضح.\n"
            "- HIGH: سب قوي فاحش أو قذف أو سب الوالدين/العرض أو تشفير لسب قوي (مثل: قحبة، 9a7ba، منيوك، نيك، زبي، طبون، طحان، ولد القحبة، fdp، ntm).\n"
            "جاوب بكلمة واحدة فقط: NONE أو MILD أو MEDIUM أو HIGH\n\n"
            f"الرسالة: {clean[:300]}"
        )
        text = None
        for _ in range(min(3, len(GEMINI_API_KEYS))):
            try:
                text, _ = await asyncio.to_thread(generate_one_shot, mod_prompt, FALLBACK_MODELS[0], 8)
                break
            except Exception as err:
                if any(k in str(err).lower() for k in ("quota", "rate", "429", "resource", "503", "timeout")):
                    rotate_key()
                else:
                    return

        if not text:
            return
        verdict = text.strip().upper()
        if "HIGH" in verdict:
            await handle_server_bad_word(message, "تصنيف AI: سب جزائري قوي", severity="قوي")
        elif "MEDIUM" in verdict:
            await handle_server_bad_word(message, "تصنيف AI: سب جزائري متوسط", severity="متوسط")
    except Exception:
        pass


async def maybe_add_reaction(message: discord.Message):
    """إضافة رياكشن طبيعي أحياناً في الشات العام"""
    text = message.content.lower()
    if len(text) < 3 or random.random() > 0.14:
        return

    emoji = None
    if any(w in text for w in ("هههه", "hhh", "mdr", "lol", "😂", "🤣")):
        emoji = "😂"
    elif any(w in text for w in ("واعر", "مليح", "صح", "برافو", "bravo", "top", "🔥")):
        emoji = "🔥"
    elif any(w in text for w in ("والله", "يعطيك الصحة", "شكرا", "merci", "❤️")):
        emoji = "👍"

    if emoji:
        try:
            await message.add_reaction(emoji)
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
    # 🛡️ فحص السب في السيرفر كامل (متوسط/قوي فقط)
    # ═══════════════════════════════════════════
    if message.guild and message.content and not message.content.strip().startswith("!"):
        matched_word = find_bad_word(message.content)
        if matched_word:
            await handle_server_bad_word(message, matched_word, severity="قوي")
            return
        # فحص ذكي بالـ AI في الخلفية لاكتشاف أي سب متوسط/قوي غير موجود في القائمة
        asyncio.create_task(ai_moderate_message(message))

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

    # ═══════════════════════════════════════════
    # 💬 نظام التدخل التلقائي + رياكشنات في الشات العام
    # ═══════════════════════════════════════════
    if not should_respond and message.guild:
        clean_msg = message.content.strip()
        # تجاهل الرسائل القصيرة جداً أو الأوامر
        if len(clean_msg) >= 3 and not clean_msg.startswith("!"):
            channel_id = message.channel.id
            channel_message_buffer[channel_id].append({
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

            context_text = f"{channel_ctx}[المتحدث: {message.author.display_name}]{reply_context}: {user_text}{search_ctx}"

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

            # تقسيم الرد إذا كان طويلاً
            if len(reply_text) > MAX_RESPONSE_LENGTH:
                chunks = split_message(reply_text, MAX_RESPONSE_LENGTH)
                for i, chunk in enumerate(chunks):
                    if i == 0:
                        await message.reply(chunk, allowed_mentions=SAFE_MENTIONS)
                    else:
                        await message.channel.send(chunk, allowed_mentions=SAFE_MENTIONS)
            else:
                await message.reply(reply_text, allowed_mentions=SAFE_MENTIONS)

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
    """البوت يتدخل تلقائياً بشكل متفرق لما يلاحظ تفاعل بين الناس في الشات العام"""
    try:
        messages_data = channel_message_buffer.get(channel_id, [])
        if not messages_data:
            return

        # تجميع آخر 12 رسالة كسياق واضح
        conversation = "\n".join(
            f"- {m['author']}: {m['content']}"
            for m in messages_data[-12:]
        )

        prompt = (
            f"{SYSTEM_PROMPT}\n\n"
            f"---\n"
            f"راك تقرا في محادثة شات عام بين أعضاء السيرفر. افهم مليح الموضوع لي راهم يهدرو فيه قبل ما تجاوب.\n"
            f"- شارك بتعليق واحد ذكي، طبيعي، ومختصر (جملة أو جملتين فقط) في صلب الموضوع بالجزائرية.\n"
            f"- تفاعل مع كلامهم مباشرة (أو امزح معاهم على حساب السياق)، وما تخرجش على الموضوع.\n\n"
            f"المحادثة الحالية:\n{conversation}\n\n"
            f"تعليقك الطبيعي والمختصر:"
        )

        reply_text = None
        attempts = 0
        while attempts < min(5, len(GEMINI_API_KEYS)):
            try:
                reply_text, _ = await asyncio.to_thread(
                    generate_one_shot,
                    prompt,
                    FALLBACK_MODELS[0],
                    12,
                )
                break
            except Exception as api_err:
                err_str = str(api_err).lower()
                if any(k in err_str for k in ("quota", "rate", "429", "resource", "timeout", "deadline", "503")):
                    rotate_key()
                    attempts += 1
                else:
                    return  # إذا خطأ آخر ما يتدخلش

        if reply_text:
            if len(reply_text) > 400:
                reply_text = reply_text[:397] + "..."
            async with channel.typing():
                await asyncio.sleep(random.uniform(1.5, 3.0))
            await channel.send(reply_text, allowed_mentions=SAFE_MENTIONS)
            # تصفير العداد مع الاحتفاظ بآخر رسالتين + رد البوت كسياق لو واحد رد عليه
            channel_message_buffer[channel_id] = channel_message_buffer[channel_id][-2:] + [{
                "author_id": None,
                "author": bot.user.display_name,
                "content": reply_text,
                "time": datetime.now().strftime('%H:%M'),
            }]

    except Exception as e:
        print(f"[AUTO-CHAT ERROR] {e}")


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
            "`!topics` / `!مواضيع` - المواضيع المتاحة\n"
            "`!اعدادات` / `!mod` - إعدادات الحماية (للأدمن)"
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


# ─────────────────────────────────────────────────────────
# 🛡️ أوامر إعدادات الحماية من السب (للأدمن فقط)
# ─────────────────────────────────────────────────────────
def is_admin():
    """التحقق من صلاحية الأدمن أو إدارة السيرفر"""
    async def predicate(ctx):
        if ctx.guild and (ctx.author.guild_permissions.administrator or ctx.author.guild_permissions.manage_guild):
            return True
        await ctx.send("⛔ هاد الأمر للأدمن فقط يا خويا!")
        return False
    return commands.check(predicate)


@bot.command(name="mod", aliases=["اعدادات", "الحماية"])
@is_admin()
async def mod_settings_command(ctx):
    """عرض إعدادات الحماية من السب وطريقة تعديلها"""
    cfg = get_guild_mod(ctx.guild.id)
    log_id = cfg.get("log_channel_id")
    log_str = f"<#{log_id}>" if log_id else "❌ غير محددة"
    timeout_min = cfg.get("timeout_minutes", 10)
    timeout_str = f"⏳ {timeout_min} دقيقة" if timeout_min > 0 else "⏸️ معطّل"
    delete_str = "✅ نعم (يحذف)" if cfg.get("delete_message", True) else "❌ لا (يخليها)"

    embed = discord.Embed(
        title="🛡️ إعدادات الحماية من السب",
        description="البوت يفحص كلام الناس كامل في السيرفر ويطبق هاد الإعدادات:",
        color=0xF39C12,
    )
    embed.add_field(name="📍 روم اللوغ (التقارير)", value=log_str, inline=True)
    embed.add_field(name="⏳ مدة التايم أوت", value=timeout_str, inline=True)
    embed.add_field(name="🗑️ حذف الرسالة", value=delete_str, inline=True)
    embed.add_field(
        name="📝 أوامر التعديل",
        value=(
            "`!setlog #روم` — تحديد روم إرسال السب (أو `!setlog off` للإلغاء)\n"
            "`!settimeout 10` — مدة التايم أوت بالدقائق (`0` للإلغاء)\n"
            "`!setdelete نعم` أو `لا` (أو `on` / `off`) — حذف الرسالة أو لا"
        ),
        inline=False,
    )
    embed.set_footer(text="نظام الحماية | Dex AI")
    await ctx.send(embed=embed)


@bot.command(name="setlog", aliases=["روم_السب", "تحديد_الروم"])
@is_admin()
async def set_log_channel(ctx, channel: str = None):
    """تحديد روم تقارير السب"""
    if not channel:
        await ctx.send("⚠️ اكتب: `!setlog #اسم_الروم` أو `!setlog off` باش تلغيها.")
        return

    cfg = get_guild_mod(ctx.guild.id)
    if channel.lower() in ("off", "لا", "الغاء", "none", "0"):
        cfg["log_channel_id"] = None
        save_mod_config(mod_configs)
        await ctx.send("✅ تم إلغاء روم تقارير السب.")
        return

    # استخراج ID الروم من المنشن <#123456> أو رقم مباشر
    match = re.search(r"(\d+)", channel)
    if not match:
        await ctx.send("❌ ما لقيتش الروم يا خويا! منشنها كيما هكا: `!setlog #logs`")
        return

    ch_id = int(match.group(1))
    target_ch = ctx.guild.get_channel(ch_id)
    if not target_ch:
        await ctx.send("❌ هاد الروم ما كايناش في السيرفر!")
        return

    perms = target_ch.permissions_for(ctx.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        await ctx.send(
            f"⚠️ حددت {target_ch.mention}، بصح **ما عنديش صلاحية ندخل أو نكتب فيها!**\n"
            f"ادخل لإعدادات {target_ch.mention} وأعطيني صلاحية: `View Channel` و `Send Messages` و `Embed Links`."
        )
    else:
        await ctx.send(f"✅ تمام! أي واحد يسب في السيرفر راح نبعث كلامو وتقريرو في {target_ch.mention} 🚨")

    cfg["log_channel_id"] = ch_id
    save_mod_config(mod_configs)


@bot.command(name="settimeout", aliases=["تايم_اوت", "مدة_التايم"])
@is_admin()
async def set_timeout_duration(ctx, minutes: int = None):
    """تحديد مدة التايم أوت بالدقائق"""
    if minutes is None or minutes < 0 or minutes > 40320:
        await ctx.send("⚠️ اكتب عدد الدقائق (من `0` إلى `40320`). مثال: `!settimeout 10` (`0` = بدون تايم أوت)")
        return

    cfg = get_guild_mod(ctx.guild.id)
    cfg["timeout_minutes"] = minutes
    save_mod_config(mod_configs)

    if minutes == 0:
        await ctx.send("✅ تم تعطيل التايم أوت التلقائي.")
    else:
        await ctx.send(f"✅ تمام! أي واحد يسب راح ياخذ تايم أوت **{minutes} دقيقة** ⏳")


@bot.command(name="setdelete", aliases=["حذف_السب", "حذف_الرسالة"])
@is_admin()
async def set_delete_message(ctx, choice: str = None):
    """تحديد حذف رسالة السب أو إبقائها"""
    if not choice:
        await ctx.send("⚠️ اكتب: `!setdelete نعم` أو `!setdelete لا` (أو `on` / `off`)")
        return

    val = choice.lower().strip()
    if val in ("نعم", "ايه", "on", "yes", "true", "1"):
        delete_flag = True
    elif val in ("لا", "off", "no", "false", "0"):
        delete_flag = False
    else:
        await ctx.send("❌ اختار غير `نعم` ولا `لا` (أو `on` / `off`).")
        return

    cfg = get_guild_mod(ctx.guild.id)
    cfg["delete_message"] = delete_flag
    save_mod_config(mod_configs)

    if delete_flag:
        await ctx.send("✅ تمام! كي واحد يسب **راح تتحذف رسالتو** مباشرة 🗑️")
    else:
        await ctx.send("✅ تمام! كي واحد يسب **ما تتحذفش رسالتو** (تبقى في الشات) 📝")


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
