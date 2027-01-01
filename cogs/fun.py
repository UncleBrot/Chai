import asyncio
import datetime
import html
import io
import os
import random
import re
import urllib.parse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw, ImageEnhance, ImageFont

import database as db
from utils.r2 import upload_image_to_r2

CUSTOM_EMOJI_RE = re.compile(r"<(a?):([a-zA-Z0-9_]{1,32}):([0-9]{15,22})>")
USER_MENTION_RE = re.compile(r"<@!?([0-9]{15,22})>")
CHANNEL_MENTION_RE = re.compile(r"<#([0-9]{15,22})>")
ROLE_MENTION_RE = re.compile(r"<@&([0-9]{15,22})>")

# Match standard Unicode emojis (surrogate pairs / supplemental symbols / dingbats)
UNICODE_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FA6F"
    "\U0001FA70-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "]+",
    flags=re.UNICODE,
)

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

FALLBACK_RIZZ = [
    "Are you a magician? Because whenever I look at you, everyone else disappears.",
    "Do you have a map? Because I just got lost in your eyes.",
    "Are you Wi-Fi? Because I'm really feeling a connection.",
    "If you were a vegetable, you'd be a cute-cumber.",
    "Are you a parking ticket? Because you've got FINE written all over you.",
]

FALLBACK_ROASTS = [
    "You're the reason the gene pool needs a lifeguard.",
    "If I wanted to hear from an idiot, I'd just read your message history.",
    "You bring everyone so much joy… whenever you leave the voice channel.",
    "Your secrets are always safe with me. I never even listen when you tell me them.",
    "Somewhere out there is a tree tirelessly producing oxygen for you. You owe it an apology.",
]

FALLBACK_CORPORATE = [
    "Synergistically leverage cross-platform paradigms to maximize stakeholder value.",
    "Proactively scale mission-critical deliverables while streamlining agile workflows.",
    "Holistically orchestrate cloud-native ecosystems for end-to-end digital transformation.",
    "Dynamically benchmark low-hanging fruit to drive hyper-growth KPIs.",
]


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    font_name = "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf"
    candidates = [
        f"/usr/share/fonts/truetype/liberation/{font_name}",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except IOError:
                continue
    return ImageFont.load_default()


def _circle_crop(img: Image.Image, size: int) -> Image.Image:
    img = img.convert("RGBA").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, size - 1, size - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _rounded_image(img: Image.Image, max_width: int, max_height: int, radius: int = 20) -> Image.Image:
    img = img.convert("RGBA")
    ratio = min(max_width / img.width, max_height / img.height, 1.0)
    new_w = max(1, int(img.width * ratio))
    new_h = max(1, int(img.height * ratio))
    img = img.resize((new_w, new_h), Image.LANCZOS)

    mask = Image.new("L", (new_w, new_h), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, new_w - 1, new_h - 1), radius=radius, fill=255)
    out = Image.new("RGBA", (new_w, new_h), (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _twemoji_codepoint(char_seq: str) -> str:
    codepoints = [f"{ord(c):x}" for c in char_seq]
    if "200d" not in codepoints:
        codepoints = [cp for cp in codepoints if cp != "fe0f"]
    return "-".join(codepoints)


def _tokenize_tweet_text(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    lines = text.split("\n")
    for line_idx, line in enumerate(lines):
        if line_idx > 0:
            tokens.append(("newline", "\n"))
        pos = 0
        for match in CUSTOM_EMOJI_RE.finditer(line):
            before = line[pos : match.start()]
            if before:
                _tokenize_plain_segment(before, tokens)
            emoji_id = match.group(3)
            tokens.append(("custom_emoji", emoji_id))
            pos = match.end()
        remainder = line[pos:]
        if remainder:
            _tokenize_plain_segment(remainder, tokens)
    return tokens


def _tokenize_plain_segment(segment: str, tokens: list[tuple[str, str]]):
    parts = re.split(r"(\s+)", segment)
    for part in parts:
        if not part:
            continue
        if part.isspace():
            tokens.append(("space", " "))
            continue
        pos = 0
        for em in UNICODE_EMOJI_RE.finditer(part):
            if em.start() > pos:
                tokens.append(("word", part[pos : em.start()]))
            for ch in em.group(0):
                if ord(ch) in (0xFE0F, 0x200D):
                    continue
                tokens.append(("unicode_emoji", ch))
            pos = em.end()
        if pos < len(part):
            tokens.append(("word", part[pos:]))


def render_tweet_card(
    avatar_bytes: bytes,
    display_name: str,
    username: str,
    text: str,
    emoji_map: dict[str, bytes],
    attachment_bytes: bytes | None,
    timestamp_dt: datetime.datetime,
) -> io.BytesIO:
    """Fallback Dark-Mode X/Twitter post card renderer in Pillow."""
    W = 800
    PAD = 36
    CONTENT_W = W - (PAD * 2)

    bg_color = (21, 32, 43)
    text_white = (247, 249, 249)
    muted_gray = (139, 152, 165)
    twitter_blue = (29, 155, 240)
    divider_color = (56, 68, 77)

    font_name = _load_font(26, bold=True)
    font_handle = _load_font(21, bold=False)
    font_body = _load_font(30, bold=False)
    font_meta = _load_font(21, bold=False)
    font_stats_bold = _load_font(22, bold=True)

    dummy_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))

    def text_w(s: str, f) -> int:
        bbox = dummy_draw.textbbox((0, 0), s, font=f)
        return bbox[2] - bbox[0]

    tokens = _tokenize_tweet_text(text) if text.strip() else []
    EMOJI_SIZE = 34
    LINE_HEIGHT = 44
    SPACE_W = text_w(" ", font_body)

    lines: list[list[tuple]] = [[]]
    cur_w = 0

    for t_type, t_val in tokens:
        if t_type == "newline":
            lines.append([])
            cur_w = 0
        elif t_type == "space":
            if cur_w > 0 and cur_w + SPACE_W <= CONTENT_W:
                lines[-1].append(("space", SPACE_W))
                cur_w += SPACE_W
        elif t_type in ("custom_emoji", "unicode_emoji"):
            key = f"c:{t_val}" if t_type == "custom_emoji" else f"u:{_twemoji_codepoint(t_val)}"
            if cur_w + EMOJI_SIZE > CONTENT_W and lines[-1]:
                lines.append([])
                cur_w = 0
            lines[-1].append(("emoji", key))
            cur_w += EMOJI_SIZE + 4
        elif t_type == "word":
            is_highlight = t_val.startswith(("@", "#", "http://", "https://"))
            color = twitter_blue if is_highlight else text_white
            w = text_w(t_val, font_body)
            if w > CONTENT_W:
                chunk = ""
                for ch in t_val:
                    if text_w(chunk + ch, font_body) > CONTENT_W and chunk:
                        if lines[-1]:
                            lines.append([])
                        lines[-1].append(("text", chunk, color))
                        lines.append([])
                        chunk = ch
                        cur_w = text_w(chunk, font_body)
                    else:
                        chunk += ch
                        cur_w = text_w(chunk, font_body)
                if chunk:
                    lines[-1].append(("text", chunk, color))
            else:
                if cur_w + w > CONTENT_W and lines[-1]:
                    lines.append([])
                    cur_w = 0
                lines[-1].append(("text", t_val, color))
                cur_w += w

    if lines == [[]]:
        lines = []

    attached_img = None
    if attachment_bytes:
        try:
            raw_att = Image.open(io.BytesIO(attachment_bytes))
            attached_img = _rounded_image(raw_att, CONTENT_W, 450, radius=20)
        except Exception:
            attached_img = None

    header_h = 72
    body_h = len(lines) * LINE_HEIGHT + (16 if lines else 0)
    att_h = (attached_img.height + 20) if attached_img else 0
    footer_h = 115

    total_h = PAD + header_h + 18 + body_h + att_h + footer_h + PAD
    canvas = Image.new("RGBA", (W, total_h), bg_color)
    draw = ImageDraw.Draw(canvas)

    try:
        av_img = _circle_crop(Image.open(io.BytesIO(avatar_bytes)), 68)
        canvas.paste(av_img, (PAD, PAD), av_img)
    except Exception:
        draw.ellipse((PAD, PAD, PAD + 68, PAD + 68), fill=twitter_blue)

    name_x = PAD + 68 + 16
    name_y = PAD + 6
    clean_display = display_name[:28]
    draw.text((name_x, name_y), clean_display, font=font_name, fill=text_white)

    badge_x = name_x + text_w(clean_display, font_name) + 8
    badge_y = name_y + 4
    draw.ellipse((badge_x, badge_y, badge_x + 24, badge_y + 24), fill=twitter_blue)
    draw.line(
        [(badge_x + 6, badge_y + 12), (badge_x + 10, badge_y + 17), (badge_x + 18, badge_y + 7)],
        fill=(255, 255, 255),
        width=3,
    )

    draw.text((name_x, name_y + 34), f"@{username}", font=font_handle, fill=muted_gray)

    y_cursor = PAD + header_h + 18
    for line in lines:
        x_cursor = PAD
        for item in line:
            kind = item[0]
            if kind == "space":
                x_cursor += item[1]
            elif kind == "text":
                _, word_str, color = item
                draw.text((x_cursor, y_cursor), word_str, font=font_body, fill=color)
                x_cursor += text_w(word_str, font_body)
            elif kind == "emoji":
                _, key = item
                em_bytes = emoji_map.get(key)
                if em_bytes:
                    try:
                        em_img = Image.open(io.BytesIO(em_bytes)).convert("RGBA")
                        em_img = em_img.resize((EMOJI_SIZE, EMOJI_SIZE), Image.LANCZOS)
                        canvas.paste(em_img, (int(x_cursor), int(y_cursor + 2)), em_img)
                    except Exception:
                        pass
                x_cursor += EMOJI_SIZE + 4
        y_cursor += LINE_HEIGHT

    if lines:
        y_cursor += 10

    if attached_img:
        canvas.paste(attached_img, (PAD, y_cursor), attached_img)
        y_cursor += attached_img.height + 20

    time_str = timestamp_dt.strftime("%I:%M %p · %b %d, %Y").lstrip("0")
    views_count = f"{random.randint(12, 950)}.{random.randint(1, 9)}K"
    meta_text = f"{time_str} · "
    draw.text((PAD, y_cursor), meta_text, font=font_meta, fill=muted_gray)
    mx = PAD + text_w(meta_text, font_meta)
    draw.text((mx, y_cursor), views_count, font=font_stats_bold, fill=text_white)
    mx += text_w(views_count, font_stats_bold)
    draw.text((mx, y_cursor), " Views", font=font_meta, fill=muted_gray)

    y_cursor += 40
    draw.line([(PAD, y_cursor), (W - PAD, y_cursor)], fill=divider_color, width=2)
    y_cursor += 20

    stats = [
        (f"{random.randint(120, 4200):,}", " Reposts"),
        (f"{random.randint(15, 600):,}", " Quotes"),
        (f"{random.randint(1500, 48000):,}", " Likes"),
        (f"{random.randint(80, 2900):,}", " Bookmarks"),
    ]
    sx = PAD
    for num_str, label_str in stats:
        draw.text((sx, y_cursor), num_str, font=font_stats_bold, fill=text_white)
        sx += text_w(num_str, font_stats_bold)
        draw.text((sx, y_cursor), label_str, font=font_meta, fill=muted_gray)
        sx += text_w(label_str, font_meta) + 32

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out


def render_ship_card(avatar1_bytes: bytes, avatar2_bytes: bytes, percentage: int) -> io.BytesIO:
    """Render a custom Ship compatibility banner with both avatars and percentage."""
    W, H = 700, 260
    bg = Image.new("RGBA", (W, H), (30, 27, 46, 255))
    draw = ImageDraw.Draw(bg)

    draw.rounded_rectangle((8, 8, W - 9, H - 9), radius=24, outline=(235, 69, 158, 180), width=3)

    try:
        av1 = _circle_crop(Image.open(io.BytesIO(avatar1_bytes)), 160)
        bg.paste(av1, (55, 50), av1)
    except Exception:
        draw.ellipse((55, 50, 215, 210), fill=(88, 101, 242))

    try:
        av2 = _circle_crop(Image.open(io.BytesIO(avatar2_bytes)), 160)
        bg.paste(av2, (W - 215, 50), av2)
    except Exception:
        draw.ellipse((W - 215, 50, W - 55, 210), fill=(235, 69, 158))

    cx, cy = W // 2, H // 2 - 15
    heart_color = (235, 69, 158) if percentage >= 50 else (114, 137, 218)
    draw.ellipse((cx - 56, cy - 56, cx + 56, cy + 56), fill=heart_color, outline=(255, 255, 255), width=4)

    font_pct = _load_font(34, bold=True)
    pct_str = f"{percentage}%"
    bbox = draw.textbbox((0, 0), pct_str, font=font_pct)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text((cx - tw // 2, cy - th // 2 - 4), pct_str, font=font_pct, fill=(255, 255, 255))

    bar_w, bar_h = 240, 22
    bx, by = cx - bar_w // 2, H - 48
    draw.rounded_rectangle((bx, by, bx + bar_w, by + bar_h), radius=11, fill=(55, 52, 75))
    fill_w = int((bar_w * max(0, min(100, percentage))) / 100)
    if fill_w > 0:
        draw.rounded_rectangle((bx, by, bx + max(22, fill_w), by + bar_h), radius=11, fill=heart_color)

    out = io.BytesIO()
    bg.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out


def render_wanted_poster(avatar_bytes: bytes, display_name: str) -> io.BytesIO:
    """Fallback Wanted Poster renderer in Pillow if external API is unavailable."""
    W, H = 500, 680
    parchment = (238, 216, 174)
    dark_ink = (48, 30, 18)
    poster = Image.new("RGBA", (W, H), parchment)
    draw = ImageDraw.Draw(poster)

    draw.rectangle((18, 18, W - 18, H - 18), outline=dark_ink, width=6)
    draw.rectangle((28, 28, W - 28, H - 28), outline=dark_ink, width=2)

    font_title = _load_font(72, bold=True)
    font_sub = _load_font(30, bold=True)
    font_name = _load_font(36, bold=True)
    font_reward = _load_font(34, bold=True)

    def center_text(y: int, text: str, font):
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((W - tw) // 2, y), text, font=font, fill=dark_ink)

    center_text(42, "WANTED", font_title)
    center_text(125, "DEAD OR ALIVE", font_sub)

    try:
        av = Image.open(io.BytesIO(avatar_bytes)).convert("RGB").resize((320, 320), Image.LANCZOS)
        av = ImageEnhance.Color(av).enhance(0.35)
        poster.paste(av, ((W - 320) // 2, 175))
    except Exception:
        pass
    draw.rectangle(((W - 320) // 2, 175, (W + 320) // 2, 495), outline=dark_ink, width=4)

    center_text(515, display_name.upper()[:20], font_name)
    bounty = f"${random.randint(1, 999)},000,000 REWARD"
    center_text(575, bounty, font_reward)

    out = io.BytesIO()
    poster.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out


def render_petpet_gif(avatar_bytes: bytes) -> io.BytesIO:
    """Fallback animated PetPet GIF generator."""
    av = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
    SIZE = 128
    frames = []
    deform = [
        (0, 0, 0, 0),
        (-4, 6, 4, -6),
        (-8, 12, 8, -12),
        (-12, 18, 12, -18),
        (-8, 12, 8, -12),
        (-2, 4, 2, -4),
        (2, -2, -2, 2),
        (0, 0, 0, 0),
    ]

    for dx, dy, dw, dh in deform:
        frame = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 0))
        base_w = 96 + dw
        base_h = 96 + dh
        squished = av.resize((max(20, base_w), max(20, base_h)), Image.LANCZOS)
        paste_x = (SIZE - base_w) // 2
        paste_y = SIZE - base_h - 6
        frame.paste(squished, (paste_x, paste_y), squished)

        draw = ImageDraw.Draw(frame)
        hand_y = 6 + max(0, dy)
        hand_x = 34 + (dx // 2)
        palm_box = (hand_x, hand_y, hand_x + 62, hand_y + 30)
        draw.ellipse(palm_box, fill=(255, 220, 177, 255), outline=(90, 55, 30, 255), width=3)
        for fx in range(3):
            f_left = hand_x - 6 + (fx * 18)
            f_top = hand_y + 12
            draw.ellipse(
                (f_left, f_top, f_left + 20, f_top + 16),
                fill=(255, 220, 177, 255),
                outline=(90, 55, 30, 255),
                width=2,
            )

        bg = Image.new("RGB", (SIZE, SIZE), (43, 45, 49))
        bg.paste(frame, (0, 0), frame)
        frames.append(bg)

    out = io.BytesIO()
    frames[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=45,
        loop=0,
    )
    out.seek(0)
    return out


def render_amongus_gif(avatar_bytes: bytes, username: str, impostor: bool) -> io.BytesIO:
    """Fallback animated Among Us ejection GIF if the API endpoint is unavailable."""
    W, H = 600, 340
    av = _circle_crop(Image.open(io.BytesIO(avatar_bytes)), 84)
    rng = random.Random(42)
    stars = [(rng.randint(0, W), rng.randint(0, H), rng.choice([1, 2, 3])) for _ in range(70)]
    label = f"{username} was An Impostor." if impostor else f"{username} was not An Impostor."
    font = _load_font(28, bold=True)

    frames = []
    total_frames = 16
    for idx in range(total_frames):
        bg = Image.new("RGBA", (W, H), (8, 10, 18, 255))
        draw = ImageDraw.Draw(bg)
        for sx, sy, sr in stars:
            cur_x = (sx - idx * 8) % W
            draw.ellipse((cur_x, sy, cur_x + sr, sy + sr), fill=(240, 240, 255, 220))

        # Rotating avatar drifting across space
        rotated = av.rotate(idx * 24, resample=Image.BICUBIC, expand=False)
        ax = int(-60 + (W + 120) * (idx / (total_frames - 1)))
        ay = H // 2 - 65
        bg.paste(rotated, (ax, ay), rotated)

        # Reveal text progressively
        chars_to_show = int(len(label) * min(1.0, idx / (total_frames * 0.65)))
        shown_text = label[:chars_to_show]
        if shown_text:
            bbox = draw.textbbox((0, 0), shown_text, font=font)
            tw = bbox[2] - bbox[0]
            draw.text(((W - tw) // 2, H // 2 + 45), shown_text, font=font, fill=(255, 255, 255))

        frames.append(bg.convert("RGB"))

    out = io.BytesIO()
    frames[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=80,
        loop=0,
    )
    out.seek(0)
    return out


def render_wasted_overlay(avatar_bytes: bytes) -> io.BytesIO:
    """Fallback GTA Wasted overlay renderer."""
    SIZE = 512
    base = Image.open(io.BytesIO(avatar_bytes)).convert("RGB").resize((SIZE, SIZE), Image.LANCZOS)
    gray = ImageEnhance.Color(base).enhance(0.15)
    darkened = ImageEnhance.Brightness(gray).enhance(0.7)
    canvas = darkened.convert("RGBA")

    banner = Image.new("RGBA", (SIZE, 110), (0, 0, 0, 175))
    canvas.paste(banner, (0, (SIZE - 110) // 2), banner)

    draw = ImageDraw.Draw(canvas)
    font = _load_font(74, bold=True)
    text = "WASTED"
    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx, ty = (SIZE - tw) // 2, (SIZE - th) // 2 - 10
    draw.text((tx + 3, ty + 3), text, font=font, fill=(0, 0, 0, 255))
    draw.text((tx, ty), text, font=font, fill=(220, 38, 38, 255))

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out


class FunCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.tweet_ctx_menu = app_commands.ContextMenu(
            name="Make it a Tweet",
            callback=self.tweet_context_menu,
            allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
            allowed_contexts=app_commands.AppCommandContext(
                guild=True, dm_channel=True, private_channel=True
            ),
        )
        self.bot.tree.add_command(self.tweet_ctx_menu)

    async def cog_unload(self):
        self.bot.tree.remove_command(self.tweet_ctx_menu.name, type=self.tweet_ctx_menu.type)

    def _get_png_avatar_url(self, user: discord.User | discord.Member) -> str:
        """Return a clean PNG avatar URL without query parameters for Some Random API."""
        return user.display_avatar.with_format("png").url.split("?")[0]

    async def _fetch_avatar_bytes(self, user: discord.User | discord.Member) -> bytes:
        try:
            return await user.display_avatar.with_format("png").read()
        except Exception:
            return await self._fetch_bytes(self._get_png_avatar_url(user)) or b""

    async def _fetch_bytes(self, url: str) -> bytes | None:
        try:
            async with aiohttp.ClientSession(headers=HTTP_HEADERS) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        return await resp.read()
        except Exception:
            pass
        return None

    async def _fetch_json(self, url: str, headers: dict | None = None) -> dict | list | None:
        req_headers = {**HTTP_HEADERS, **(headers or {})}
        try:
            async with aiohttp.ClientSession(headers=req_headers) as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        return await resp.json(content_type=None)
        except Exception:
            pass
        return None

    async def _send_image_output(
        self,
        out_bytes: io.BytesIO,
        filename: str,
        title: str,
        send_func,
        description: str | None = None,
        color: discord.Color = discord.Color.blurple(),
    ):
        """Upload to R2 (or fall back to Discord file attachment) and send embed."""
        raw_bytes = out_bytes.getvalue()
        content_type = "image/gif" if filename.endswith(".gif") else "image/png"
        try:
            r2_url = await upload_image_to_r2(raw_bytes, filename, content_type)
            try:
                async with aiohttp.ClientSession(headers=HTTP_HEADERS) as session:
                    async with session.get(r2_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                        await resp.read()
            except Exception:
                pass
            embed = discord.Embed(title=title, description=description, color=color)
            embed.set_image(url=r2_url)
            msg = await send_func(embed=embed)
            if isinstance(msg, discord.Message) and msg.embeds:
                img = msg.embeds[0].image
                if not img or not img.proxy_url or not img.width:
                    await asyncio.sleep(1.0)
                    try:
                        await msg.edit(embed=embed)
                    except Exception:
                        pass
        except Exception:
            file = discord.File(fp=io.BytesIO(raw_bytes), filename=filename)
            embed = discord.Embed(title=title, description=description, color=color)
            embed.set_image(url=f"attachment://{filename}")
            await send_func(embed=embed, file=file)

    # ------------------------------------------------------------------
    # 1. /tweet, !tweet, and "Make it a Tweet" (Some Random API /canvas/misc/tweet)
    # ------------------------------------------------------------------

    async def _build_tweet_from_data(
        self,
        author: discord.User | discord.Member,
        raw_text: str,
        guild: discord.Guild | None,
        attachment_url: str | None,
        timestamp_dt: datetime.datetime,
        theme: str = "dark",
    ) -> io.BytesIO:
        def replace_user_mention(match: re.Match) -> str:
            uid = int(match.group(1))
            if guild:
                m = guild.get_member(uid)
                if m:
                    return f"@{m.display_name}"
            u = self.bot.get_user(uid)
            return f"@{u.display_name}" if u else "@user"

        def replace_channel_mention(match: re.Match) -> str:
            cid = int(match.group(1))
            if guild:
                ch = guild.get_channel(cid)
                if ch:
                    return f"#{ch.name}"
            return "#channel"

        def replace_role_mention(match: re.Match) -> str:
            rid = int(match.group(1))
            if guild:
                role = guild.get_role(rid)
                if role:
                    return f"@{role.name}"
            return "@role"

        cleaned_text = USER_MENTION_RE.sub(replace_user_mention, raw_text)
        cleaned_text = CHANNEL_MENTION_RE.sub(replace_channel_mention, cleaned_text)
        cleaned_text = ROLE_MENTION_RE.sub(replace_role_mention, cleaned_text)

        # Convert custom emoji tags <:name:id> into :name: for the Some Random API tweet endpoint
        api_comment = CUSTOM_EMOJI_RE.sub(r":\2:", cleaned_text).strip()
        if not api_comment:
            api_comment = " "

        av_url = self._get_png_avatar_url(author)
        params = {
            "displayname": author.display_name[:32],
            "username": author.name[:32],
            "comment": api_comment[:1000],
            "theme": theme,
            "avatar": av_url,
        }
        tweet_api_url = f"https://api.some-random-api.com/canvas/misc/tweet?{urllib.parse.urlencode(params)}"
        api_bytes = await self._fetch_bytes(tweet_api_url)
        if api_bytes:
            return io.BytesIO(api_bytes)

        # Fallback to local Pillow renderer if the external API is unreachable
        custom_ids = set(m.group(3) for m in CUSTOM_EMOJI_RE.finditer(cleaned_text))
        unicode_cps = set()
        for m in UNICODE_EMOJI_RE.finditer(cleaned_text):
            for ch in m.group(0):
                if ord(ch) not in (0xFE0F, 0x200D):
                    unicode_cps.add(_twemoji_codepoint(ch))

        emoji_map: dict[str, bytes] = {}

        async def fetch_custom(eid: str):
            data = await self._fetch_bytes(f"https://cdn.discordapp.com/emojis/{eid}.png?size=64")
            if data:
                emoji_map[f"c:{eid}"] = data

        async def fetch_twemoji(cp: str):
            data = await self._fetch_bytes(
                f"https://cdn.jsdelivr.net/gh/twitter/twemoji@14.0.2/assets/72x72/{cp}.png"
            )
            if data:
                emoji_map[f"u:{cp}"] = data

        tasks = [
            self._fetch_avatar_bytes(author),
            self._fetch_bytes(attachment_url) if attachment_url else asyncio.sleep(0, result=None),
        ]
        for eid in custom_ids:
            tasks.append(fetch_custom(eid))
        for cp in unicode_cps:
            tasks.append(fetch_twemoji(cp))

        results = await asyncio.gather(*tasks)
        avatar_bytes = results[0] or b""
        attachment_bytes = results[1]

        return await asyncio.to_thread(
            render_tweet_card,
            avatar_bytes,
            author.display_name,
            author.name,
            cleaned_text,
            emoji_map,
            attachment_bytes,
            timestamp_dt,
        )

    async def _extract_message_tweet_inputs(self, msg: discord.Message) -> tuple[str, str | None]:
        text = msg.content or ""
        att_url = None
        if msg.attachments:
            for att in msg.attachments:
                if (att.content_type or "").startswith("image/") or att.filename.lower().endswith(
                    (".png", ".jpg", ".jpeg", ".webp", ".gif")
                ):
                    att_url = att.url
                    break
        elif msg.stickers:
            att_url = msg.stickers[0].url
        elif msg.embeds:
            for emb in msg.embeds:
                if not text and emb.description:
                    text = emb.description
                if emb.image and emb.image.url:
                    att_url = emb.image.url
                    break
                if emb.thumbnail and emb.thumbnail.url:
                    att_url = emb.thumbnail.url
                    break
        return text, att_url

    @commands.command(name="tweet")
    async def tweet_prefix(self, ctx: commands.Context, *, text: str | None = None):
        """Reply to any message with `!tweet` or `hey Jarvis tweet that` (or pass text) to turn it into a Tweet."""
        async with ctx.typing():
            if ctx.message.reference:
                replied = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                msg_text, att_url = await self._extract_message_tweet_inputs(replied)
                cleaned = (text or "").strip().rstrip(".!?").lower()
                if text and not (
                    ctx.prefix
                    and "jarvis" in ctx.prefix.lower()
                    and cleaned in ("that", "this", "it")
                ):
                    msg_text = text
                author = replied.author
                ts = replied.created_at
            else:
                if not text and not ctx.message.attachments:
                    await ctx.send("⚠️ Reply to a message with `!tweet` / `hey Jarvis tweet that`, or type `!tweet <text>`.")
                    return
                msg_text = text or ""
                att_url = ctx.message.attachments[0].url if ctx.message.attachments else None
                author = ctx.author
                ts = ctx.message.created_at

            out = await self._build_tweet_from_data(author, msg_text, ctx.guild, att_url, ts)
            file = discord.File(fp=out, filename="tweet.png")
            await ctx.send(file=file)

    @app_commands.command(name="tweet", description="Turn text or a user's quote into a Tweet")
    @app_commands.describe(
        text="The tweet text",
        user="The user tweeting (defaults to you)",
        theme="Tweet theme (dark or light)",
    )
    @app_commands.choices(
        theme=[
            app_commands.Choice(name="Dark", value="dark"),
            app_commands.Choice(name="Light", value="light"),
        ]
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def tweet_slash(
        self,
        interaction: discord.Interaction,
        text: str,
        user: discord.User | None = None,
        theme: app_commands.Choice[str] | None = None,
    ):
        await interaction.response.defer()
        target = user or interaction.user
        chosen_theme = theme.value if theme else "dark"
        out = await self._build_tweet_from_data(
            target, text, interaction.guild, None, discord.utils.utcnow(), theme=chosen_theme
        )
        file = discord.File(fp=out, filename="tweet.png")
        await interaction.followup.send(file=file)

    async def tweet_context_menu(self, interaction: discord.Interaction, message: discord.Message):
        await interaction.response.defer()
        msg_text, att_url = await self._extract_message_tweet_inputs(message)
        out = await self._build_tweet_from_data(
            message.author, msg_text, interaction.guild, att_url, message.created_at
        )
        file = discord.File(fp=out, filename="tweet.png")
        await interaction.followup.send(file=file)

    # ------------------------------------------------------------------
    # 2. /rizz (Slash only)
    # ------------------------------------------------------------------

    async def _get_rizz_line(self) -> str:
        data = await self._fetch_json("https://rizzapi.vercel.app/random")
        if isinstance(data, dict) and data.get("text"):
            return data["text"]
        data2 = await self._fetch_json("https://api.popcat.xyz/pickuplines")
        if isinstance(data2, dict) and data2.get("pickupline"):
            return data2["pickupline"]
        return random.choice(FALLBACK_RIZZ)

    @app_commands.command(name="rizz", description="Send a rizz / pickup line to a user")
    @app_commands.describe(user="The user you want to rizz up")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def rizz_slash(self, interaction: discord.Interaction, user: discord.User):
        await interaction.response.defer()
        line = await self._get_rizz_line()
        embed = discord.Embed(
            description=f"{user.mention}, {line}",
            color=discord.Color.from_rgb(255, 105, 180),
        )
        embed.set_author(
            name=f"{interaction.user.display_name} → {user.display_name}",
            icon_url=interaction.user.display_avatar.url,
        )
        await interaction.followup.send(content=user.mention, embed=embed)

    # ------------------------------------------------------------------
    # 3. /roast (Slash only)
    # ------------------------------------------------------------------

    async def _get_roast_line(self) -> str:
        data = await self._fetch_json("https://evilinsult.com/generate_insult.php?lang=en&type=json")
        if isinstance(data, dict) and data.get("insult"):
            return html.unescape(data["insult"])
        return random.choice(FALLBACK_ROASTS)

    @app_commands.command(name="roast", description="Roast a user")
    @app_commands.describe(user="The user to roast")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def roast_slash(self, interaction: discord.Interaction, user: discord.User):
        await interaction.response.defer()
        roast = await self._get_roast_line()
        embed = discord.Embed(
            description=f"🔥 {user.mention}, {roast}",
            color=discord.Color.orange(),
        )
        embed.set_footer(text=f"Roasted by {interaction.user.display_name}")
        await interaction.followup.send(content=user.mention, embed=embed)

    # ------------------------------------------------------------------
    # 4. /ship (Slash only, Persisted in SQLite Database)
    # ------------------------------------------------------------------

    def _ship_commentary(self, pct: int) -> str:
        if pct == 100:
            return "💍 **Soulmates!** Literally made for each other!"
        if pct >= 85:
            return "❤️‍🔥 **True Love!** Start planning the wedding!"
        if pct >= 65:
            return "💖 **Great Match!** There's definitely chemistry here."
        if pct >= 45:
            return "💛 **Decent Chance!** Could work with some effort."
        if pct >= 20:
            return "💔 **Friendzone...** Probably better off as friends."
        return "💀 **Disaster!** Stay far away from each other."

    async def _build_ship_response(self, user1: discord.User, user2: discord.User) -> tuple[discord.Embed, discord.File]:
        pct = await db.get_or_create_ship(user1.id, user2.id)
        n1, n2 = user1.display_name, user2.display_name
        ship_name = n1[: max(1, len(n1) // 2)] + n2[len(n2) // 2 :]

        av1_bytes, av2_bytes = await asyncio.gather(
            self._fetch_avatar_bytes(user1), self._fetch_avatar_bytes(user2)
        )
        card_bytes = await asyncio.to_thread(
            render_ship_card, av1_bytes, av2_bytes, pct
        )
        file = discord.File(fp=card_bytes, filename="ship.png")

        filled = round(pct / 10)
        bar = "🟥" * filled + "⬛" * (10 - filled)
        embed = discord.Embed(
            title=f"💘 {n1} × {n2}",
            description=(
                f"**Ship Name:** `{ship_name}`\n"
                f"**Compatibility:** **{pct}%** `{bar}`\n"
                f"{self._ship_commentary(pct)}"
            ),
            color=discord.Color.from_rgb(235, 69, 158),
        )
        embed.set_image(url="attachment://ship.png")
        return embed, file

    @app_commands.command(name="ship", description="Ship two users together (permanently saved in the database!)")
    @app_commands.describe(user1="First user", user2="Second user (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def ship_slash(
        self,
        interaction: discord.Interaction,
        user1: discord.User,
        user2: discord.User | None = None,
    ):
        await interaction.response.defer()
        u2 = user2 or interaction.user
        embed, file = await self._build_ship_response(user1, u2)
        await interaction.followup.send(embed=embed, file=file)

    # ------------------------------------------------------------------
    # 5. /wanted (Slash only)
    # ------------------------------------------------------------------

    async def _build_wanted_bytes(self, target: discord.User) -> io.BytesIO:
        av_url = self._get_png_avatar_url(target)
        popcat_url = f"https://api.popcat.xyz/wanted?image={urllib.parse.quote(av_url, safe='')}"
        img_bytes = await self._fetch_bytes(popcat_url)
        if img_bytes:
            return io.BytesIO(img_bytes)
        av_bytes = await self._fetch_avatar_bytes(target)
        return await asyncio.to_thread(render_wanted_poster, av_bytes, target.display_name)

    @app_commands.command(name="wanted", description="Generate a Wanted poster for a user")
    @app_commands.describe(user="The user to put on a Wanted poster (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def wanted_slash(self, interaction: discord.Interaction, user: discord.User | None = None):
        await interaction.response.defer()
        target = user or interaction.user
        out = await self._build_wanted_bytes(target)
        file = discord.File(fp=out, filename="wanted.png")
        embed = discord.Embed(title=f"🤠 Wanted: {target.display_name}", color=discord.Color.gold())
        embed.set_image(url="attachment://wanted.png")
        await interaction.followup.send(embed=embed, file=file)

    # ------------------------------------------------------------------
    # 6. /corporate (Slash only - Corporate BS Generator)
    # ------------------------------------------------------------------

    async def _get_corporate_bs(self) -> str:
        data = await self._fetch_json("https://corporatebs-generator.sameerkumar.website/")
        if isinstance(data, dict) and data.get("phrase"):
            return data["phrase"]
        return random.choice(FALLBACK_CORPORATE)

    @app_commands.command(name="corporate", description="Generate a random corporate buzzword phrase")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def corporate_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        phrase = await self._get_corporate_bs()
        embed = discord.Embed(
            title="💼 Corporate BS Generator",
            description=f"*\"{phrase}\"*",
            color=discord.Color.teal(),
        )
        await interaction.followup.send(embed=embed)

    # ------------------------------------------------------------------
    # 7. /cat, /duck, /capybara (Slash only)
    # ------------------------------------------------------------------

    async def _get_cat_url(self) -> str:
        data = await self._fetch_json("https://api.thecatapi.com/v1/images/search")
        if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("url"):
            return data[0]["url"]
        return "https://cataas.com/cat"

    async def _get_duck_url(self) -> str:
        data = await self._fetch_json("https://random-d.uk/api/v2/random")
        if isinstance(data, dict) and data.get("url"):
            return data["url"]
        return "https://random-d.uk/api/v2/randomimg"

    async def _get_capybara_url(self) -> str:
        data = await self._fetch_json("https://api.capy.lol/v1/capybara?json=true")
        if isinstance(data, dict) and isinstance(data.get("data"), dict) and data["data"].get("url"):
            return data["data"]["url"]
        return "https://api.capy.lol/v1/capybara"

    @app_commands.command(name="cat", description="Get a random cat picture")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def cat_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        url = await self._get_cat_url()
        embed = discord.Embed(title="🐱 Meow!", color=discord.Color.blurple())
        embed.set_image(url=url)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="duck", description="Get a random duck picture")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def duck_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        url = await self._get_duck_url()
        embed = discord.Embed(title="🦆 Quack!", color=discord.Color.gold())
        embed.set_image(url=url)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="capybara", description="Get a random capybara picture")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def capybara_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        url = await self._get_capybara_url()
        embed = discord.Embed(title="🦦 Ok I Pull Up", color=discord.Color.green())
        embed.set_image(url=url)
        await interaction.followup.send(embed=embed)

    # ------------------------------------------------------------------
    # 8. /steal & !steal (Keep BOTH slash and prefix commands - Guild Only)
    # ------------------------------------------------------------------

    async def _steal_emoji_to_guild(
        self, guild: discord.Guild, emoji_str: str, custom_name: str | None = None
    ) -> discord.Emoji:
        match = CUSTOM_EMOJI_RE.search(emoji_str)
        if not match:
            raise ValueError("Please provide a valid custom Discord emoji (e.g. `<:name:123456>`).")

        is_anim = bool(match.group(1))
        name = custom_name or match.group(2)
        name = re.sub(r"[^a-zA-Z0-9_]", "_", name)[:32]
        if len(name) < 2:
            name = f"{name}_emoji"
        emoji_id = match.group(3)
        ext = "gif" if is_anim else "png"
        url = f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}"

        img_bytes = await self._fetch_bytes(url)
        if not img_bytes:
            raise ValueError("Failed to download that emoji from Discord CDN.")

        return await guild.create_custom_emoji(name=name, image=img_bytes, reason="Stolen via /steal")

    @app_commands.command(name="steal", description="Steal a custom emoji from another server and add it to this server")
    @app_commands.describe(emoji="The custom emoji to steal", name="Optional custom name for the emoji")
    @app_commands.default_permissions(manage_emojis_and_stickers=True)
    @app_commands.allowed_installs(guilds=True, users=False)
    @app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
    @app_commands.guild_only()
    async def steal_slash(
        self,
        interaction: discord.Interaction,
        emoji: str,
        name: str | None = None,
    ):
        await interaction.response.defer()
        try:
            created = await self._steal_emoji_to_guild(interaction.guild, emoji, name)
            await interaction.followup.send(f"✅ Added {created} (`:{created.name}:`) to the server!")
        except discord.Forbidden:
            await interaction.followup.send("⚠️ I don't have the **Manage Expressions** permission in this server.")
        except Exception as e:
            await interaction.followup.send(f"⚠️ `{e}`")

    @commands.command(name="steal")
    @commands.guild_only()
    @commands.has_permissions(manage_emojis_and_stickers=True)
    async def steal_prefix(self, ctx: commands.Context, emoji: str | None = None, name: str | None = None):
        target_str = emoji
        if not target_str and ctx.message.reference:
            replied = await ctx.channel.fetch_message(ctx.message.reference.message_id)
            target_str = replied.content
        if not target_str:
            await ctx.send("⚠️ Provide a custom emoji (`!steal <:name:id> [new_name]`) or reply to a message with one.")
            return
        try:
            created = await self._steal_emoji_to_guild(ctx.guild, target_str, name)
            await ctx.send(f"✅ Added {created} (`:{created.name}:`) to the server!")
        except discord.Forbidden:
            await ctx.send("⚠️ I don't have the **Manage Expressions** permission in this server.")
        except Exception as e:
            await ctx.send(f"⚠️ `{e}`")

    # ------------------------------------------------------------------
    # 9. /petpet (Slash only - Some Random API /premium/petpet)
    # ------------------------------------------------------------------

    async def _build_petpet_gif(self, target: discord.User) -> io.BytesIO:
        av_url = self._get_png_avatar_url(target)
        encoded_av = urllib.parse.quote(av_url, safe="")
        for endpoint in (
            f"https://api.some-random-api.com/premium/petpet?avatar={encoded_av}",
            f"https://api.some-random-api.com/petpet?avatar={encoded_av}",
        ):
            api_bytes = await self._fetch_bytes(endpoint)
            if api_bytes and api_bytes[:3] == b"GIF":
                return io.BytesIO(api_bytes)

        av_bytes = await self._fetch_avatar_bytes(target)
        if not av_bytes:
            raise ValueError("Could not download the user's avatar.")
        return await asyncio.to_thread(render_petpet_gif, av_bytes)

    @app_commands.command(name="petpet", description="Generate an animated PetPet GIF of a user")
    @app_commands.describe(user="The user to pet (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def petpet_slash(self, interaction: discord.Interaction, user: discord.User | None = None):
        await interaction.response.defer()
        target = user or interaction.user
        try:
            gif_io = await self._build_petpet_gif(target)
            file = discord.File(fp=gif_io, filename="petpet.gif")
            embed = discord.Embed(title=f"👋 Petting {target.display_name}", color=discord.Color.blurple())
            embed.set_image(url="attachment://petpet.gif")
            await interaction.followup.send(embed=embed, file=file)
        except Exception as e:
            await interaction.followup.send(f"⚠️ `{e}`")

    # ------------------------------------------------------------------
    # 10. /amongus (Some Random API /premium/amongus)
    # ------------------------------------------------------------------

    @app_commands.command(name="amongus", description="Eject a user into space (Among Us GIF)")
    @app_commands.describe(
        user="The user to eject (defaults to you)",
        impostor="Whether the user was an Impostor (random if omitted)",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def amongus_slash(
        self,
        interaction: discord.Interaction,
        user: discord.User | None = None,
        impostor: bool | None = None,
    ):
        await interaction.response.defer()
        target = user or interaction.user
        is_imp = impostor if impostor is not None else random.choice([True, False])
        av_url = self._get_png_avatar_url(target)
        params = urllib.parse.urlencode(
            {
                "avatar": av_url,
                "username": target.display_name[:28],
                "impostor": "true" if is_imp else "false",
            }
        )

        gif_bytes = None
        for base in (
            "https://api.some-random-api.com/premium/amongus",
            "https://api.some-random-api.com/amongus",
        ):
            data = await self._fetch_bytes(f"{base}?{params}")
            if data and data[:3] == b"GIF":
                gif_bytes = data
                break

        if gif_bytes:
            gif_io = io.BytesIO(gif_bytes)
        else:
            av_bytes = await self._fetch_avatar_bytes(target)
            gif_io = await asyncio.to_thread(render_amongus_gif, av_bytes, target.display_name[:28], is_imp)

        file = discord.File(fp=gif_io, filename="amongus.gif")
        embed = discord.Embed(
            title=f"🚀 {target.display_name} was ejected...",
            color=discord.Color.red() if is_imp else discord.Color.blurple(),
        )
        embed.set_image(url="attachment://amongus.gif")
        await interaction.followup.send(embed=embed, file=file)

    # ------------------------------------------------------------------
    # 11. /wasted & hey Jarvis wasted (Some Random API /canvas/overlay/wasted)
    # ------------------------------------------------------------------

    async def _send_wasted(self, target: discord.User | discord.Member, send_func):
        av_url = self._get_png_avatar_url(target)
        api_url = f"https://api.some-random-api.com/canvas/overlay/wasted?{urllib.parse.urlencode({'avatar': av_url})}"
        img_bytes = await self._fetch_bytes(api_url)
        if img_bytes:
            out = io.BytesIO(img_bytes)
        else:
            av_bytes = await self._fetch_avatar_bytes(target)
            out = await asyncio.to_thread(render_wasted_overlay, av_bytes)

        file = discord.File(fp=out, filename="wasted.png")
        embed = discord.Embed(title=f"💀 {target.display_name} got Wasted!", color=discord.Color.dark_red())
        embed.set_image(url="attachment://wasted.png")
        await send_func(embed=embed, file=file)

    @app_commands.command(name="wasted", description="Apply the GTA Wasted overlay to a user's avatar")
    @app_commands.describe(user="The user who got wasted (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def wasted_slash(self, interaction: discord.Interaction, user: discord.User | None = None):
        await interaction.response.defer()
        await self._send_wasted(user or interaction.user, interaction.followup.send)

    @commands.command(name="wasted", aliases=["waste"])
    async def wasted_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Apply the GTA Wasted overlay (`hey Jarvis wasted @user` or reply)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_wasted(target, ctx.send)

    # ------------------------------------------------------------------
    # 12. /horny & hey Jarvis horny (Some Random API /canvas/misc/horny)
    # ------------------------------------------------------------------

    async def _send_horny(
        self,
        actor: discord.User | discord.Member,
        target: discord.User | discord.Member,
        send_func,
    ):
        reflected = target.id == self._get_owner_id() and actor.id != self._get_owner_id()
        effective_target = actor if reflected else target

        av_url = self._get_png_avatar_url(effective_target)
        api_url = f"https://api.some-random-api.com/canvas/misc/horny?{urllib.parse.urlencode({'avatar': av_url})}"
        img_bytes = await self._fetch_bytes(api_url)
        if not img_bytes:
            await send_func("⚠️ Failed to reach the image API. Please try again in a moment.")
            return

        file = discord.File(fp=io.BytesIO(img_bytes), filename="horny.png")
        embed = discord.Embed(
            title=f"🪪 {effective_target.display_name}'s Horny License",
            description=(
                f"🛡️ Nice try! You can't use that on my creator — {actor.mention} gets the Horny License instead!"
                if reflected
                else None
            ),
            color=discord.Color.from_rgb(255, 105, 180),
        )
        embed.set_image(url="attachment://horny.png")
        await send_func(embed=embed, file=file)

    @app_commands.command(name="horny", description="Grant a Horny License card to a user")
    @app_commands.describe(user="The user to grant a horny license to (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def horny_slash(self, interaction: discord.Interaction, user: discord.User | None = None):
        await interaction.response.defer()
        await self._send_horny(interaction.user, user or interaction.user, interaction.followup.send)

    @commands.command(name="horny", aliases=["horney"])
    async def horny_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Grant a Horny License card (`hey Jarvis horny @user` or reply)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_horny(ctx.author, target, ctx.send)

    # ------------------------------------------------------------------
    # 13. /stupid (Some Random API /canvas/misc/its-so-stupid)
    # ------------------------------------------------------------------

    @app_commands.command(name="stupid", description="Generate an 'Oh no, it's retarded / so stupid' meme")
    @app_commands.describe(
        text="The text for what the dog is saying",
        user="The user for the meme (defaults to you)",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def stupid_slash(
        self,
        interaction: discord.Interaction,
        text: str,
        user: discord.User | None = None,
    ):
        await interaction.response.defer()
        target = user or interaction.user
        av_url = self._get_png_avatar_url(target)
        params = urllib.parse.urlencode({"avatar": av_url, "dog": text[:100]})
        api_url = f"https://api.some-random-api.com/canvas/misc/its-so-stupid?{params}"
        img_bytes = await self._fetch_bytes(api_url)
        if not img_bytes:
            await interaction.followup.send("⚠️ Failed to reach the image API. Please try again in a moment.")
            return

        file = discord.File(fp=io.BytesIO(img_bytes), filename="stupid.png")
        embed = discord.Embed(title="🐶 Oh no, it's so stupid...", color=discord.Color.orange())
        embed.set_image(url="attachment://stupid.png")
        await interaction.followup.send(embed=embed, file=file)

    # ------------------------------------------------------------------
    # 14. /simpcard & hey Jarvis simpcard (Some Random API /canvas/misc/simpcard)
    # ------------------------------------------------------------------

    async def _send_simpcard(
        self,
        actor: discord.User | discord.Member,
        target: discord.User | discord.Member,
        send_func,
    ):
        reflected = target.id == self._get_owner_id() and actor.id != self._get_owner_id()
        effective_target = actor if reflected else target

        av_url = self._get_png_avatar_url(effective_target)
        api_url = f"https://api.some-random-api.com/canvas/misc/simpcard?{urllib.parse.urlencode({'avatar': av_url})}"
        img_bytes = await self._fetch_bytes(api_url)
        if not img_bytes:
            await send_func("⚠️ Failed to reach the image API. Please try again in a moment.")
            return

        file = discord.File(fp=io.BytesIO(img_bytes), filename="simpcard.png")
        embed = discord.Embed(
            title=f"🪪 {effective_target.display_name}'s Official Simp Card",
            description=(
                f"🛡️ Nice try! You can't give my creator a Simp Card — {actor.mention} gets it instead!"
                if reflected
                else None
            ),
            color=discord.Color.from_rgb(235, 69, 158),
        )
        embed.set_image(url="attachment://simpcard.png")
        await send_func(embed=embed, file=file)

    @app_commands.command(name="simpcard", description="Generate an official Simp Card for a user")
    @app_commands.describe(user="The user to generate a Simp Card for (defaults to you)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def simpcard_slash(self, interaction: discord.Interaction, user: discord.User | None = None):
        await interaction.response.defer()
        await self._send_simpcard(interaction.user, user or interaction.user, interaction.followup.send)

    @commands.command(name="simpcard", aliases=["simp"])
    async def simpcard_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Grant an Official Simp Card (`hey Jarvis simpcard @user` or reply)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_simpcard(ctx.author, target, ctx.send)

    # ------------------------------------------------------------------
    # Shared target-user & owner helpers for Jarvis commands
    # ------------------------------------------------------------------

    def _get_owner_id(self) -> int:
        if self.bot.owner_id is not None:
            return self.bot.owner_id
        raw_owner = os.getenv("OWNER_ID", "762609713610620948").strip()
        return int(raw_owner) if raw_owner.isdigit() else 762609713610620948

    async def _get_replied_message(self, ctx: commands.Context) -> discord.Message | None:
        """Return the replied-to Message, using Discord's resolved cache before falling back to fetch."""
        ref = ctx.message.reference
        if ref is None:
            return None
        if isinstance(ref.resolved, discord.Message):
            return ref.resolved
        if ref.message_id is None:
            return None
        try:
            return await ctx.channel.fetch_message(ref.message_id)
        except Exception:
            return None

    async def _fetch_user_by_id(self, ctx: commands.Context, uid: int) -> discord.User | discord.Member | None:
        found = ctx.guild.get_member(uid) if ctx.guild else None
        if found is None:
            found = self.bot.get_user(uid)
        if found is None:
            try:
                found = await self.bot.fetch_user(uid)
            except Exception:
                return None
        return found

    async def _resolve_target_user(
        self,
        ctx: commands.Context,
        target_arg: str | None = None,
        default_to_author: bool = False,
    ) -> discord.User | discord.Member | None:
        # 1. Explicit @mention or raw user ID typed in the command text takes highest priority
        if target_arg:
            explicit_mention = USER_MENTION_RE.search(target_arg)
            if explicit_mention:
                found = await self._fetch_user_by_id(ctx, int(explicit_mention.group(1)))
                if found is not None:
                    return found

            id_match = re.search(r"([0-9]{15,22})", target_arg)
            if id_match:
                found = await self._fetch_user_by_id(ctx, int(id_match.group(1)))
                if found is not None:
                    return found

            if re.search(r"\b(?:me|myself)\b", target_arg, flags=re.IGNORECASE):
                return ctx.author

        # 2. Replying to someone's message automatically targets the replied message's author
        #    (works whether Discord's reply ping is ON or OFF, and with pronouns like "them/him/her")
        replied = await self._get_replied_message(ctx)
        if replied is not None:
            return replied.author

        # 3. Fallback to any message mention
        if ctx.message.mentions:
            return ctx.message.mentions[0]

        # 4. Try matching a guild member name if non-filler text was passed
        if target_arg and ctx.guild:
            candidate = target_arg.strip()
            if candidate.lower() not in (
                "them", "him", "her", "this", "that", "it", "guy", "person",
                "this guy", "that guy", "this person", "that person", "bro",
            ):
                found = ctx.guild.get_member_named(candidate)
                if found is not None:
                    return found

        return ctx.author if default_to_author else None

    # ------------------------------------------------------------------
    # 15. Anime Actions (slap, blush, pat, bonk, hug, bite, yeet, kick)
    # ------------------------------------------------------------------

    async def _get_anime_action_gif(self, action: str) -> tuple[str | None, str | None]:
        """Fetch a random SFW anime reaction GIF URL with multi-API fallback."""
        providers = ["nekos_best"]
        if action in ("slap", "blush", "pat", "hug", "bite"):
            providers.append("otakugifs")
        if action in ("slap", "pat", "hug"):
            providers.append("nekos_life")
        random.shuffle(providers)

        for provider in providers:
            if provider == "nekos_best":
                data = await self._fetch_json(
                    f"https://nekos.best/api/v2/{action}",
                    headers={"User-Agent": "ChaiDiscordBot/1.0"},
                )
                if isinstance(data, dict):
                    results = data.get("results")
                    if isinstance(results, list) and results and isinstance(results[0], dict):
                        url = results[0].get("url")
                        if url:
                            return url, results[0].get("anime_name")
            elif provider == "otakugifs":
                data = await self._fetch_json(f"https://api.otakugifs.xyz/gif?reaction={action}")
                if isinstance(data, dict) and data.get("url"):
                    return data["url"], None
            elif provider == "nekos_life":
                data = await self._fetch_json(f"https://nekos.life/api/v2/img/{action}")
                if isinstance(data, dict) and data.get("url"):
                    return data["url"], None

        return None, None

    def _build_slap_embed(
        self,
        actor: discord.User | discord.Member,
        target: discord.User | discord.Member,
        gif_url: str,
        anime_name: str | None = None,
    ) -> discord.Embed:
        owner_id = self._get_owner_id()

        if actor.id == target.id:
            desc = f"💥 **{actor.display_name}** slapped themselves! Why though?"
        elif target.id == owner_id:
            desc = f"🛡️ Nice try! You can't slap my creator — {actor.mention} slapped themselves instead! 💥"
        elif self.bot.user and target.id == self.bot.user.id:
            desc = f"💥 **{actor.display_name}** tried to slap **{target.display_name}**! Rude."
        else:
            desc = f"💥 **{actor.display_name}** slapped {target.mention}!"

        embed = discord.Embed(
            description=desc,
            color=discord.Color.red(),
        )
        embed.set_image(url=gif_url)
        if anime_name:
            embed.set_footer(text=f"Anime: {anime_name}")
        return embed

    @commands.command(name="slap")
    async def slap_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Slap a user with a random anime slap GIF (`hey Jarvis slap @user` or `!slap @user`)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=False)
        if target is None:
            await ctx.send("⚠️ Mention someone (e.g. `hey Jarvis slap @user`) or reply to their message!")
            return

        async with ctx.typing():
            gif_url, anime_name = await self._get_anime_action_gif("slap")
            if not gif_url:
                await ctx.send("⚠️ Couldn't fetch an anime slap GIF right now. Try again in a moment!")
                return

            embed = self._build_slap_embed(ctx.author, target, gif_url, anime_name)
            await ctx.send(embed=embed)

    @app_commands.command(name="slap", description="Slap a user with a random anime slap GIF")
    @app_commands.describe(user="The user to slap")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def slap_slash(self, interaction: discord.Interaction, user: discord.User):
        await interaction.response.defer()
        gif_url, anime_name = await self._get_anime_action_gif("slap")
        if not gif_url:
            await interaction.followup.send("⚠️ Couldn't fetch an anime slap GIF right now. Try again in a moment!")
            return

        embed = self._build_slap_embed(interaction.user, user, gif_url, anime_name)
        await interaction.followup.send(embed=embed)

    async def _run_targeted_anime_action(
        self,
        ctx: commands.Context,
        action: str,
        target_arg: str | None,
        emoji: str,
        verb_past: str,
        self_text: str,
        color: discord.Color,
    ):
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=False)
        if target is None:
            await ctx.send(f"⚠️ Mention someone (e.g. `hey Jarvis {action} @user`) or reply to their message!")
            return

        async with ctx.typing():
            gif_url, anime_name = await self._get_anime_action_gif(action)
            if not gif_url:
                await ctx.send(f"⚠️ Couldn't fetch an anime {action} GIF right now. Try again in a moment!")
                return

            if ctx.author.id == target.id:
                desc = f"{emoji} **{ctx.author.display_name}** {self_text}"
            else:
                desc = f"{emoji} **{ctx.author.display_name}** {verb_past} {target.mention}!"

            embed = discord.Embed(description=desc, color=color)
            embed.set_image(url=gif_url)
            if anime_name:
                embed.set_footer(text=f"Anime: {anime_name}")
            await ctx.send(embed=embed)

    @commands.command(name="blush")
    async def blush_prefix(self, ctx: commands.Context, *, _args: str | None = None):
        """Send a random anime blush GIF (`hey Jarvis blush`)."""
        async with ctx.typing():
            gif_url, anime_name = await self._get_anime_action_gif("blush")
            if not gif_url:
                await ctx.send("⚠️ Couldn't fetch an anime blush GIF right now. Try again in a moment!")
                return
            embed = discord.Embed(
                description=f"😳 **{ctx.author.display_name}** is blushing!",
                color=discord.Color.from_rgb(255, 130, 171),
            )
            embed.set_image(url=gif_url)
            if anime_name:
                embed.set_footer(text=f"Anime: {anime_name}")
            await ctx.send(embed=embed)

    @commands.command(name="pat")
    async def pat_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Give someone headpats (`hey Jarvis pat @user`)."""
        await self._run_targeted_anime_action(
            ctx, "pat", target_arg, "🫳", "patted", "patted themselves on the head!", discord.Color.gold()
        )

    @commands.command(name="bonk")
    async def bonk_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Bonk a user (`hey Jarvis bonk @user`)."""
        await self._run_targeted_anime_action(
            ctx, "bonk", target_arg, "🔨", "bonked", "bonked themselves!", discord.Color.orange()
        )

    @commands.command(name="hug")
    async def hug_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Hug a user (`hey Jarvis hug @user`)."""
        await self._run_targeted_anime_action(
            ctx, "hug", target_arg, "🫂", "hugged", "gave themselves a warm hug!", discord.Color.from_rgb(255, 150, 200)
        )

    @commands.command(name="bite")
    async def bite_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Bite a user (`hey Jarvis bite @user`)."""
        await self._run_targeted_anime_action(
            ctx, "bite", target_arg, "🦷", "bit", "bit themselves! Ouch!", discord.Color.red()
        )

    @commands.command(name="yeet")
    async def yeet_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Yeet a user (`hey Jarvis yeet @user`)."""
        await self._run_targeted_anime_action(
            ctx, "yeet", target_arg, "🚀", "yeeted", "yeeted themselves into orbit!", discord.Color.blurple()
        )

    @commands.command(name="kick")
    async def kick_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Anime-kick a user (`hey Jarvis kick @user`)."""
        await self._run_targeted_anime_action(
            ctx, "kick", target_arg, "🦵", "kicked", "somehow kicked themselves!", discord.Color.dark_red()
        )

    # ------------------------------------------------------------------
    # 16. Natural Jarvis phrases: `act cute`, `make them ...`, `give them ...`
    # ------------------------------------------------------------------

    @commands.command(name="act", aliases=["actcute"])
    async def act_cute_prefix(self, ctx: commands.Context, *, rest: str = ""):
        """Send a random cat picture (`hey Jarvis act cute`)."""
        invoked = (ctx.invoked_with or "").lower()
        if invoked != "actcute" and "cute" not in rest.lower():
            return
        async with ctx.typing():
            url = await self._get_cat_url()
            embed = discord.Embed(title="🐱 Meow~", color=discord.Color.from_rgb(255, 182, 193))
            embed.set_image(url=url)
            await ctx.send(embed=embed)

    @commands.command(name="make")
    async def jarvis_make_prefix(self, ctx: commands.Context, *, rest: str = ""):
        """Natural Jarvis phrasing: `hey Jarvis make them horney / wasted / simpcard / trash / threat / deepfry`."""
        lowered = rest.lower()
        target = await self._resolve_target_user(ctx, rest, default_to_author=True)

        if "horny" in lowered or "horney" in lowered:
            async with ctx.typing():
                await self._send_horny(ctx.author, target, ctx.send)
        elif "wasted" in lowered or "waste" in lowered:
            async with ctx.typing():
                await self._send_wasted(target, ctx.send)
        elif "simp" in lowered:
            async with ctx.typing():
                await self._send_simpcard(ctx.author, target, ctx.send)
        elif "trash" in lowered:
            async with ctx.typing():
                await self._send_trash(ctx.author, target, ctx.send)
        elif "threat" in lowered:
            async with ctx.typing():
                await self._send_nekobot_pfp(target, "threats", f"⚠️ Biggest Threat: {target.display_name}", ctx.send)
        elif "deepfry" in lowered or "deep fry" in lowered:
            async with ctx.typing():
                await self._send_nekobot_pfp(target, "deepfry", f"🍟 Deep-Fried {target.display_name}", ctx.send)
        elif "baguette" in lowered:
            async with ctx.typing():
                await self._send_nekobot_pfp(target, "baguette", f"🥖 {target.display_name} Baguette", ctx.send)

    @commands.command(name="give")
    async def jarvis_give_prefix(self, ctx: commands.Context, *, rest: str = ""):
        """Natural Jarvis phrasing: `hey Jarvis give them a simp card / horny license / baguette`."""
        lowered = rest.lower()
        target = await self._resolve_target_user(ctx, rest, default_to_author=True)

        if "simp" in lowered:
            async with ctx.typing():
                await self._send_simpcard(ctx.author, target, ctx.send)
        elif "horny" in lowered or "horney" in lowered:
            async with ctx.typing():
                await self._send_horny(ctx.author, target, ctx.send)
        elif "baguette" in lowered:
            async with ctx.typing():
                await self._send_nekobot_pfp(target, "baguette", "🥖 Baguette", ctx.send)

    # ------------------------------------------------------------------
    # 17. Age Guesser (https://agify.io) — /age & hey Jarvis age
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_agify_name(raw: str) -> str:
        """Extract a clean alphabetic first name for Agify from a Discord display name or input."""
        words = re.findall(r"[A-Za-z]+", raw)
        return words[0] if words else ""

    async def _build_age_embed(self, query_name: str, display_label: str, avatar_url: str | None = None) -> discord.Embed:
        clean = self._clean_agify_name(query_name)
        if not clean:
            raise ValueError("Couldn't find an alphabetic name to guess an age from. Try passing a first name!")

        data = await self._fetch_json(f"https://api.agify.io/?{urllib.parse.urlencode({'name': clean})}")
        if not isinstance(data, dict):
            raise ValueError("Couldn't predict an age right now. Try again in a moment!")

        predicted_age = data.get("age")

        if predicted_age is None:
            desc = (
                f"Couldn't predict an age for **`{clean}`** (not enough data).\n"
                "Try passing a common first name like `hey Jarvis age Alex`!"
            )
            color = discord.Color.light_grey()
        else:
            desc = (
                f"🔮 Based on the name **`{clean}`**, I guess **{display_label}** is around **{predicted_age} years old**!"
            )
            color = discord.Color.teal()

        embed = discord.Embed(
            title="🎂 Age Guesser",
            description=desc,
            color=color,
        )
        if avatar_url:
            embed.set_thumbnail(url=avatar_url)
        return embed

    @commands.command(name="age", aliases=["guess"])
    async def age_prefix(self, ctx: commands.Context, *, arg: str | None = None):
        """Guess a user's or name's age (`hey Jarvis age @user`, reply, or `hey Jarvis age Alex`)."""
        invoked = (ctx.invoked_with or "").lower()
        if invoked == "guess":
            if not arg or "age" not in arg.lower():
                return
            arg = re.sub(r"\bage\b", "", arg, count=1, flags=re.IGNORECASE).strip() or None

        cleaned_for_check = re.sub(
            r"^(?:of|for)\s+", "", (arg or "").strip(), flags=re.IGNORECASE
        ).strip().rstrip(".!?").lower()
        pronoun_fillers = {
            "", "them", "him", "her", "their", "his", "this", "that", "it",
            "this guy", "that guy", "this person", "that person", "bro",
        }

        target: discord.User | discord.Member | None = None
        if arg and (USER_MENTION_RE.search(arg) or re.search(r"([0-9]{15,22})", arg)):
            target = await self._resolve_target_user(ctx, arg, default_to_author=False)
        elif arg and re.search(r"\b(?:me|my|myself)\b", cleaned_for_check):
            target = ctx.author
        elif ctx.message.reference and cleaned_for_check in pronoun_fillers:
            replied = await self._get_replied_message(ctx)
            if replied is not None:
                target = replied.author
        elif not arg:
            target = ctx.author

        async with ctx.typing():
            try:
                if target is not None:
                    raw_name = self._clean_agify_name(target.display_name) or target.name
                    embed = await self._build_age_embed(raw_name, target.display_name, target.display_avatar.url)
                else:
                    cleaned_arg = re.sub(r"^(?:of|for)\s+", "", (arg or "").strip(), flags=re.IGNORECASE)
                    embed = await self._build_age_embed(cleaned_arg, cleaned_arg)
                await ctx.send(embed=embed)
            except ValueError as e:
                await ctx.send(f"⚠️ {e}")

    @app_commands.command(name="age", description="Guess a user's or name's age")
    @app_commands.describe(user="Discord user whose name to guess", name="Or enter a specific first name")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def age_slash(
        self,
        interaction: discord.Interaction,
        user: discord.User | None = None,
        name: str | None = None,
    ):
        await interaction.response.defer()
        try:
            if name:
                embed = await self._build_age_embed(name, name, user.display_avatar.url if user else None)
            else:
                target = user or interaction.user
                raw_name = self._clean_agify_name(target.display_name) or target.name
                embed = await self._build_age_embed(raw_name, target.display_name, target.display_avatar.url)
            await interaction.followup.send(embed=embed)
        except ValueError as e:
            await interaction.followup.send(f"⚠️ {e}")

    # ------------------------------------------------------------------
    # 18. Insult (Evil Insult API — Owner Protected) — /insult & hey Jarvis insult
    # ------------------------------------------------------------------

    def _build_insult_response(
        self,
        actor: discord.User | discord.Member,
        target: discord.User | discord.Member,
        insult: str,
    ) -> tuple[str, discord.Embed]:
        owner_id = self._get_owner_id()
        if target.id == owner_id and actor.id != owner_id:
            mention = actor.mention
            desc = f"🛡️ Nice try! You can't insult my creator — {actor.mention}, {insult}"
        else:
            mention = target.mention
            desc = f"💀 {target.mention}, {insult}"

        embed = discord.Embed(
            description=desc,
            color=discord.Color.dark_orange(),
        )
        embed.set_footer(text=f"Requested by {actor.display_name}")
        return mention, embed

    @commands.command(name="insult")
    async def insult_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Insult a user (`hey Jarvis insult @user` or reply — cannot be used on bot owner)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=False)
        if target is None:
            await ctx.send("⚠️ Mention someone (e.g. `hey Jarvis insult @user`) or reply to their message!")
            return

        async with ctx.typing():
            insult = await self._get_roast_line()
            mention, embed = self._build_insult_response(ctx.author, target, insult)
            await ctx.send(content=mention, embed=embed)

    @app_commands.command(name="insult", description="Send a savage insult to a user (protected against bot owner)")
    @app_commands.describe(user="The user to insult")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def insult_slash(self, interaction: discord.Interaction, user: discord.User):
        await interaction.response.defer()
        insult = await self._get_roast_line()
        mention, embed = self._build_insult_response(interaction.user, user, insult)
        await interaction.followup.send(content=mention, embed=embed)

    # ------------------------------------------------------------------
    # 19. Translate (MyMemory API) — hey Jarvis translate that
    # ------------------------------------------------------------------

    LANG_ALIASES = {
        "english": "en", "eng": "en",
        "spanish": "es", "espanol": "es",
        "french": "fr", "francais": "fr",
        "german": "de", "deutsch": "de",
        "italian": "it",
        "portuguese": "pt",
        "russian": "ru",
        "japanese": "ja", "jp": "ja",
        "korean": "ko", "kr": "ko",
        "chinese": "zh", "mandarin": "zh",
        "arabic": "ar",
        "hindi": "hi",
        "urdu": "ur",
        "turkish": "tr",
        "dutch": "nl",
        "polish": "pl",
        "indonesian": "id",
        "vietnamese": "vi",
        "thai": "th",
    }

    @commands.command(name="translate")
    async def translate_prefix(self, ctx: commands.Context, *, arg: str | None = None):
        """Reply to a message with `hey Jarvis translate that` (optionally `to <language>`)."""
        target_lang = "en"
        text_to_translate = ""

        raw_arg = (arg or "").strip()
        lang_match = re.search(r"\b(?:to|into)\s+([a-zA-Z-]{2,15})\s*[?!.]*$", raw_arg, flags=re.IGNORECASE)
        if lang_match:
            lang_token = lang_match.group(1).lower()
            target_lang = self.LANG_ALIASES.get(lang_token, lang_token[:5])
            raw_arg = raw_arg[: lang_match.start()].strip()

        cleaned_arg = raw_arg.strip().rstrip(".!?").lower()
        if ctx.message.reference and cleaned_arg in ("", "that", "this", "it"):
            try:
                replied = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                text_to_translate = replied.clean_content.strip()
                if not text_to_translate and replied.embeds:
                    for emb in replied.embeds:
                        if emb.description:
                            text_to_translate = emb.description.strip()
                            break
            except Exception:
                text_to_translate = ""
        else:
            text_to_translate = raw_arg

        if not text_to_translate:
            await ctx.send("⚠️ Reply to a message with `hey Jarvis translate that` or type `hey Jarvis translate <text>`.")
            return

        async with ctx.typing():
            query = text_to_translate[:500]
            params = urllib.parse.urlencode({"q": query, "langpair": f"autodetect|{target_lang}"})
            data = await self._fetch_json(f"https://api.mymemory.translated.net/get?{params}")

            if not isinstance(data, dict) or not isinstance(data.get("responseData"), dict):
                await ctx.send("⚠️ Couldn't reach the translation API right now. Try again in a moment!")
                return

            resp_data = data["responseData"]
            translated = html.unescape(resp_data.get("translatedText") or "").strip()
            detected = resp_data.get("detectedLanguage") or "auto"

            if not translated or data.get("responseStatus") not in (200, "200", None):
                await ctx.send("⚠️ Could not translate that text (try specifying a valid target language like `to english`).")
                return

            embed = discord.Embed(
                title="🌐 Translation",
                color=discord.Color.blue(),
            )
            embed.add_field(name=f"Original ({detected})", value=query[:1024], inline=False)
            embed.add_field(name=f"Translated ({target_lang.upper()})", value=translated[:1024], inline=False)
            await ctx.send(embed=embed)

    # ------------------------------------------------------------------
    # 20. NekoBot PFP Manipulation (baguette, deepfry, trash, threat)
    # ------------------------------------------------------------------

    async def _send_nekobot_pfp(
        self,
        target: discord.User | discord.Member,
        gen_type: str,
        title: str,
        send_func,
        custom_image_url: str | None = None,
        description: str | None = None,
    ):
        img_url = custom_image_url or self._get_png_avatar_url(target)
        param_key = "image" if gen_type == "deepfry" else "url"
        params = urllib.parse.urlencode({"type": gen_type, param_key: img_url})
        data = await self._fetch_json(f"https://nekobot.xyz/api/imagegen?{params}")

        if not isinstance(data, dict) or not data.get("success") or not data.get("message"):
            await send_func("⚠️ Failed to generate that image right now. Please try again in a moment.")
            return

        embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
        embed.set_image(url=data["message"])
        await send_func(embed=embed)

    async def _send_trash(
        self,
        actor: discord.User | discord.Member,
        target: discord.User | discord.Member,
        send_func,
    ):
        reflected = target.id == self._get_owner_id() and actor.id != self._get_owner_id()
        effective_target = actor if reflected else target
        desc = (
            f"🛡️ Nice try! You can't call my creator trash — {actor.mention} goes in the trash instead!"
            if reflected
            else None
        )
        await self._send_nekobot_pfp(
            effective_target,
            "trash",
            f"🗑️ {effective_target.display_name}",
            send_func,
            description=desc,
        )

    @commands.command(name="baguette")
    async def baguette_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Turn a user's PFP into a baguette meme (`hey Jarvis baguette @user`)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_nekobot_pfp(target, "baguette", f"🥖 {target.display_name} Baguette", ctx.send)

    @commands.command(name="deepfry")
    async def deepfry_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Deep-fry a user's PFP or a replied image (`hey Jarvis deepfry @user` or reply)."""
        custom_img: str | None = None
        has_explicit_target = bool(
            target_arg and (USER_MENTION_RE.search(target_arg) or re.search(r"([0-9]{15,22})", target_arg))
        )
        if not has_explicit_target:
            replied = await self._get_replied_message(ctx)
            if replied is not None:
                if replied.attachments:
                    custom_img = replied.attachments[0].url
                elif replied.embeds:
                    for emb in replied.embeds:
                        if emb.image and emb.image.url:
                            custom_img = emb.image.url
                            break

        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        title = "🍟 Deep-Fried Image" if custom_img else f"🍟 Deep-Fried {target.display_name}"
        async with ctx.typing():
            await self._send_nekobot_pfp(target, "deepfry", title, ctx.send, custom_image_url=custom_img)

    @commands.command(name="trash")
    async def trash_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Put a user's PFP in the trash meme (`hey Jarvis trash @user`)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_trash(ctx.author, target, ctx.send)

    @commands.command(name="threat", aliases=["threats"])
    async def threat_prefix(self, ctx: commands.Context, *, target_arg: str | None = None):
        """Put a user's PFP in the '3 Biggest Threats' meme (`hey Jarvis threat @user`)."""
        target = await self._resolve_target_user(ctx, target_arg, default_to_author=True)
        async with ctx.typing():
            await self._send_nekobot_pfp(target, "threats", f"⚠️ Biggest Threat: {target.display_name}", ctx.send)

    # ------------------------------------------------------------------
    # 21. jarvis aurafarm, hey Jarvis gujjar up & jarvis messi or ronaldo
    # ------------------------------------------------------------------

    @commands.command(name="aurafarm", aliases=["aura"])
    async def aurafarm_prefix(self, ctx: commands.Context, *, _args: str | None = None):
        """Send the Aurabrot aura-farming GIF (`jarvis aurafarm` / `hey Jarvis aurafarm`)."""
        embed = discord.Embed(color=discord.Color.dark_purple())
        embed.set_image(url="https://image.unclebrot.xyz/Aurabrot.gif")
        await ctx.send(embed=embed)

    @commands.command(name="gujjar", aliases=["gujjarup"])
    async def gujjar_prefix(self, ctx: commands.Context, *, _args: str | None = None):
        """Send the Gujjar Up GIF (`hey Jarvis gujjar up` / `jarvis gujjar up`)."""
        embed = discord.Embed(color=discord.Color.orange())
        embed.set_image(url="https://image.unclebrot.xyz/aeef1e7d-66fd-44c8-8207-a8ed7119c679.gif")
        await ctx.send(embed=embed)

    @commands.command(name="messi", aliases=["ronaldo"])
    async def messi_or_ronaldo_prefix(self, ctx: commands.Context, *, rest: str = ""):
        """Respond 'Ronaldo' to `jarvis messi or ronaldo` (or `ronaldo or messi`)."""
        lowered = rest.lower()
        invoked = (ctx.invoked_with or "").lower()
        if (invoked == "messi" and "ronaldo" in lowered) or (invoked == "ronaldo" and "messi" in lowered):
            await ctx.send("Ronaldo")


async def setup(bot: commands.Bot):
    await bot.add_cog(FunCog(bot))
