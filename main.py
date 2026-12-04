import os
import re
import time
import json
import base64
import random
import textwrap
import urllib.parse
import unicodedata
import feedparser
import requests
from datetime import datetime
from google import genai
from PIL import Image, ImageDraw, ImageFont
from io import BytesIO

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
BUFFER_ACCESS_TOKEN = os.getenv("BUFFER_ACCESS_TOKEN")
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY")
WEBSITE_REPO_TOKEN = os.getenv("WEBSITE_REPO_TOKEN")

LOGO_PATH = "logo.png"
FONT_BOLD_PATH = "fonts/Roboto-Bold.ttf"
FONT_REGULAR_PATH = "fonts/Roboto-Regular.ttf"
WEBSITE_DATA_PATH = "src/data/articles.ts"

HISTORY_FILE = "posted_history.json"
HISTORY_MAX = 40

# Threads allows 500 chars, X allows 280 (weighted). We keep a longer version
# for Threads and a shorter one for X, so nothing is cut mid-sentence.
FULL_LIMIT = 450
X_LIMIT = 275

CATEGORY_MAP = {
    "india": "india",
    "global": "world",
    "geopolitics": "geopolitics",
    "technology": "technology",
    "stock market": "economy",
    "economic": "economy",
}


def x_weighted_length(s):
    return sum(2 if ord(ch) > 0x2FF else 1 for ch in s)


def _trim_post(text, limit, measure):
    """Shorten a post to fit `limit` without cutting sentences in half where
    possible. The first line (the hook) and the last body line (the question /
    closing line) are kept; middle lines are dropped first, then the hashtag
    line, and only as a last resort the text is cut at a word boundary."""
    lines = [l.rstrip() for l in text.split("\n") if l.strip()]
    hashtag_line = ""
    if lines and lines[-1].strip().startswith("#"):
        hashtag_line = lines.pop().strip()
    body_lines = lines

    def joined():
        parts = body_lines + ([hashtag_line] if hashtag_line else [])
        return "\n".join(parts)

    if measure(joined()) <= limit:
        return joined()

    while measure(joined()) > limit and len(body_lines) > 2:
        body_lines.pop(len(body_lines) - 2)
    if measure(joined()) > limit and hashtag_line:
        hashtag_line = ""
    if measure(joined()) <= limit:
        return joined()

    words = joined().split(" ")
    while words and measure(" ".join(words) + "…") > limit:
        words.pop()
    return " ".join(words).rstrip(" ,;:-\n") + "…"


def load_recent_headlines():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"History load error: {e}")
    return []


def save_recent_headline(headline):
    history = load_recent_headlines()
    history.append(headline)
    history = history[-HISTORY_MAX:]
    try:
        with open(HISTORY_FILE, "w") as f:
            json.dump(history, f)
    except Exception as e:
        print(f"History save error: {e}")


def is_duplicate_headline(new_headline, history):
    new_words = set(w.lower() for w in new_headline.split() if len(w) > 3)
    if not new_words:
        return False
    for old_headline in history:
        if new_headline.strip().lower() == old_headline.strip().lower():
            return True
        old_words = set(w.lower() for w in old_headline.split() if len(w) > 3)
        if not old_words:
            continue
        overlap = len(new_words & old_words) / len(new_words | old_words)
        if overlap > 0.55:
            return True
    return False


def get_font(font_size=42, bold=True):
    font_path = FONT_BOLD_PATH if bold else FONT_REGULAR_PATH
    if os.path.exists(font_path):
        try:
            return ImageFont.truetype(font_path, font_size)
        except Exception as e:
            print(f"Font load error ({font_path}): {e}")
    else:
        print(f"WARNING: Font file not found at {font_path} — text will render tiny using default font.")
    return ImageFont.load_default()


def _clean_rss_summary(html):
    if not html:
        return ""
    text = re.sub("<[^<]+?>", " ", html)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:400]


def fetch_full_article_text(url, max_chars=4000):
    """Fetch the original publisher's article and extract its main text, so
    Gemini has real facts to work with instead of just a headline."""
    if not url:
        return None
    try:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; WorldScopeXBot/1.0)"}
        res = requests.get(url, headers=headers, timeout=12, allow_redirects=True)
        if res.status_code != 200:
            print(f"Full-article fetch bad status ({res.status_code}) for {url}")
            return None
        try:
            import trafilatura
            extracted = trafilatura.extract(res.text, include_comments=False, include_tables=False)
        except Exception as e:
            print(f"trafilatura extraction error: {e}")
            extracted = None
        if not extracted or len(extracted.strip()) < 200:
            print("Full-article extraction too short/empty — will fall back to RSS snippet.")
            return None
        return extracted.strip()[:max_chars]
    except Exception as e:
        print(f"Full-article fetch error for {url}: {e}")
        return None


def fetch_live_google_news(topic_query):
    formatted_query = topic_query.replace(' ', '+')
    rss_url = f"https://news.google.com/rss/search?q={formatted_query}&hl=en-IN&gl=IN&ceid=IN:en"
    try:
        feed = feedparser.parse(rss_url)
        if feed.entries and len(feed.entries) > 0:
            selected = random.choice(feed.entries[:10])
            summary = _clean_rss_summary(selected.get("summary", ""))
            link = selected.get("link", "")
            return selected.title, summary, link
    except Exception as e:
        print(f"Google News RSS Error: {e}")
    return None, None, None


def fetch_top_headlines(edition="india"):
    if edition == "world":
        rss_url = "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"
    else:
        rss_url = "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en"
    try:
        feed = feedparser.parse(rss_url)
        if feed.entries and len(feed.entries) > 0:
            selected = random.choice(feed.entries[:6])
            summary = _clean_rss_summary(selected.get("summary", ""))
            link = selected.get("link", "")
            return selected.title, summary, link
    except Exception as e:
        print(f"Google News Top Headlines RSS Error: {e}")
    return None, None, None


def generate_news_with_gemini(custom_headline=None, custom_category=None):
    if not GEMINI_API_KEY:
        print("Error: GEMINI_API_KEY Missing!")
        return None, "india", None, None, None

    topics = [
        ("India breaking news live updates", "india"),
        ("global world breaking news today", "global"),
        ("world geopolitics international relations breaking news", "geopolitics"),
        ("technology AI news breaking launch", "technology"),
        ("stock market Nifty Sensex breaking news", "stock market"),
        ("Indian economy business economic policy news", "economic"),
    ]

    def fetch_one_headline():
        use_top_headlines = random.random() < 0.7
        if use_top_headlines:
            edition = random.choice(["india", "world"])
            cat = "india" if edition == "india" else "global"
            print(f"Fetching Google News TOP HEADLINES ({edition} edition)...")
            headline, summary, link = fetch_top_headlines(edition)
        else:
            selected_query, cat = random.choice(topics)
            print(f"Fetching Live Breaking News for query: '{selected_query}'...")
            headline, summary, link = fetch_live_google_news(selected_query)

        if not headline:
            print("Primary query skipped, checking fallback news topics...")
            headline, summary, link = fetch_top_headlines("india")
            cat = "india"
            if not headline:
                for query, c in topics:
                    headline, summary, link = fetch_live_google_news(query)
                    if headline:
                        cat = c
                        break
        return headline, cat, summary, link

    client = genai.Client(api_key=GEMINI_API_KEY)
    models_to_try = ['gemini-3.5-flash-lite', 'gemini-flash-latest', 'gemini-3.6-flash']

    HEADLINE_ATTEMPTS = 1 if custom_headline else 3

    for headline_attempt in range(HEADLINE_ATTEMPTS):
        rss_summary, rss_link = "", ""
        if custom_headline:
            live_headline = custom_headline
            category = custom_category if custom_category else "technology"
            print(f"Using CUSTOM headline (manual trigger): '{live_headline}' [category: {category}]")
            skip_allowed = False
        else:
            live_headline, category, rss_summary, rss_link = fetch_one_headline()
            if not live_headline:
                print("Error: Could not fetch real live news RSS feed. Aborting execution.")
                return None, category, None, None, None
            print(f"SUCCESS: Fresh Live Headline Fetched -> {live_headline}")

            recent_history = load_recent_headlines()
            is_last_attempt = headline_attempt >= HEADLINE_ATTEMPTS - 1
            if is_duplicate_headline(live_headline, recent_history) and not is_last_attempt:
                print(f"DUPLICATE: '{live_headline}' looks like something posted recently — trying a different headline.")
                continue

            skip_allowed = headline_attempt < HEADLINE_ATTEMPTS - 1

        full_article_text = None
        if not custom_headline and rss_link:
            print("Attempting to fetch full original article for factual context...")
            full_article_text = fetch_full_article_text(rss_link)

        skip_instruction = (
            "\n0. IMPORTANCE FILTER: This bot only posts genuinely significant, "
            "high-quality news for a serious global/India news brand — major "
            "politics, economy, markets, geopolitics, technology, or business "
            "stories. If this headline is trivial, low-quality, celebrity "
            "gossip, clickbait, a listicle, an ad/PR piece, or too minor/local "
            "to matter to a broad audience, respond with EXACTLY the single "
            "word SKIP and nothing else — no explanation.\n"
            if skip_allowed else ""
        )

        if full_article_text:
            context_line = (
                "\nFULL ARTICLE CONTEXT (this is the actual source article — use it "
                "extensively for real facts, figures, dates and specifics in both the "
                "social post and the website article):\n"
                f"'''{full_article_text}'''\n"
            )
        elif rss_summary:
            context_line = f"\nCONTEXT SNIPPET (brief, from the news feed): '{rss_summary}'\n"
        else:
            context_line = "\nCONTEXT SNIPPET: none available — rely only on the headline.\n"

        prompt = (
            f"STRICT INSTRUCTION: Write a high-impact, factual breaking news post based ONLY on this live headline:\n"
            f"HEADLINE: '{live_headline}'\n"
            f"{context_line}"
            f"{skip_instruction}\n"
            "STRICT FORMATTING RULES:\n"
            "1. Language: Professional English for a global audience, with special emphasis "
            "on relevance to Indian readers — where the headline supports it, note the "
            "impact on India (markets, policy, jobs, prices) without inventing anything not "
            "in the headline or context.\n"
            "2. Structure of the SOCIAL POST (this part only). Write in a professional, "
            "authoritative register like a top-tier wire service (Reuters/Bloomberg/AP) — "
            "precise, credible, no clickbait — but still engaging for social media, not "
            "sterile or robotic. EACH line must be exactly ONE short sentence, and the "
            "character limits below are HARD limits:\n"
            "   - Line 1 (max 95 characters): a hook that opens with the core news fact "
            "and its stake (who/what happened, with the number or impact if there is one). "
            "Include ONE light, relevant emoji at the start most of the time (e.g. 📉 "
            "markets, ⚖️ policy/legal, 🌍 world news) — occasionally skip it for variety. "
            "No ALL-CAPS hype words, no multiple exclamation marks.\n"
            "   - Line 2 (max 100 characters): the key supporting fact. Where the "
            "headline/context supports it, include ONE specific number or statistic "
            "rather than vague words like 'a lot' or 'significant'.\n"
            "   - Line 3 (max 90 characters): what it means for an ordinary reader, "
            "written directly to them ('your SIP', 'your EMI', 'your fuel bill', 'your "
            "job'), as long as the headline/context genuinely supports it. If it does "
            "not, give one line of measured analysis or background instead.\n"
            "   - Line 4 (max 60 characters): in roughly 6 out of 10 posts, an easy "
            "question about the practical impact that can be answered in one word or one "
            "of two options (e.g. 'Buy the dip or wait?', 'Good move or too late?'), "
            "optionally ending with 👇. In the other posts, a short 'what to watch next' "
            "statement. NEVER ask readers to take sides on partisan politics, religion "
            "or communal issues, and for stories about deaths, violence, accidents or "
            "disasters use the 'what to watch next' statement with no question and no 👇.\n"
            "   - IMPORTANT: Line 3 is dropped when the post is shortened for X/Twitter, so "
            "Lines 1, 2 and 4 together must still read as a complete, sensible post "
            "without it.\n"
            "   - Hashtag line (optional, see rule 5): placed right after Line 4.\n"
            "   - Then a line starting exactly with 'IMG_QUERY:' followed by a short "
            "1-4 word English stock-photo search phrase describing the single most "
            "visually common, easy-to-find subject of this news. Keep it SIMPLE and "
            "generic. CRITICAL: if this news is specifically about India, you MUST "
            "include the word 'Indian' or 'India' in the phrase — otherwise a generic "
            "word can pull an unrelated country's imagery. Never name a country in the "
            "query that isn't the one this story is actually about.\n"
            "3. Then add TWO MORE lines for the WEBSITE ARTICLE version:\n"
            "   - A line starting exactly with 'DEK:' followed by one factual one-sentence "
            "subheading (max 20 words) summarizing the news, using only facts from the "
            "headline/context above.\n"
            "   - A line starting exactly with 'BODY:' followed by 4 to 7 news-style "
            "paragraphs (use the FULL range — 6 to 7 paragraphs — when the FULL ARTICLE "
            "CONTEXT above gives enough real material; use fewer, around 4, only when "
            "context is limited to a bare headline), each on its own line, written in the "
            "polished, analytical style of a premium wire service (Reuters/Bloomberg/BBC) "
            "— lead paragraph with the core fact, followed by supporting detail, context/"
            "background, stakeholder or market implications, and a forward-looking closing "
            "paragraph. Use ONLY facts present in the headline and context given above — "
            "do NOT invent any numbers, quotes, names, dates, or details that are not "
            "present in that information. If the given information is limited, keep "
            "the paragraphs general/contextual (background, why it matters, what to watch "
            "next) rather than fabricating specifics — depth should come from structure "
            "and analysis, never from invented facts.\n"
            "4. ACCURACY IS CRITICAL across both the post and the article: only use facts "
            "present in the headline or context. Never invent, guess, or embellish.\n"
            "5. HASHTAGS: In roughly 7 out of 10 posts, add ONE line of 1-2 relevant, "
            "specific hashtags (e.g. #IndiaNews #Markets), max 25 characters, right after "
            "Line 4. In the other roughly 3 out of 10 posts, include NO hashtags at all, "
            "for natural variety. Never use more than 2 hashtags. NO hashtags and NO emoji "
            "anywhere in the DEK or BODY. Do not add any system code tags.\n"
            "6. EMOJI: At most ONE emoji in Line 1, plus an optional 👇 at the very end of "
            "a question in Line 4. No other emoji anywhere, including the website "
            "article.\n"
            "7. Total length of the SOCIAL POST (Lines 1-4 plus the hashtag line if "
            "present, excluding IMG_QUERY/DEK/BODY) must stay under 400 characters. Respect "
            "every per-line limit above; short, tight sentences are better than long ones."
        )

        skipped_this_headline = False

        for model_name in models_to_try:
            print(f"Attempting content generation using model: {model_name}...")
            for attempt in range(2):
                try:
                    response = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                    )
                    raw_text = response.text.strip()

                    if skip_allowed and raw_text.strip().upper() == "SKIP":
                        print(f"Gemini judged headline too low-quality/trivial, skipping: '{live_headline}'")
                        skipped_this_headline = True
                        break

                    image_query = None
                    dek = None
                    body_paragraphs = []
                    in_body = False
                    post_lines = []

                    for line in raw_text.splitlines():
                        stripped = line.strip()
                        upper = stripped.upper()
                        if upper.startswith("IMG_QUERY:"):
                            image_query = stripped.split(":", 1)[1].strip()
                            in_body = False
                        elif upper.startswith("DEK:"):
                            dek = stripped.split(":", 1)[1].strip()
                            in_body = False
                        elif upper.startswith("BODY:"):
                            in_body = True
                            first = stripped.split(":", 1)[1].strip()
                            if first and not first.startswith("#"):
                                body_paragraphs.append(first)
                        elif in_body:
                            if stripped and not stripped.startswith("#"):
                                body_paragraphs.append(stripped)
                        else:
                            post_lines.append(line)

                    text = "\n".join(post_lines).strip()
                    if len(text) > FULL_LIMIT:
                        print(f"WARNING: Generated post was {len(text)} chars — trimming to {FULL_LIMIT}.")
                        text = _trim_post(text, FULL_LIMIT, len)

                    website_content = None
                    if dek and body_paragraphs:
                        website_content = {"dek": dek, "paragraphs": body_paragraphs}

                    if not custom_headline:
                        save_recent_headline(live_headline)
                    return text, category, live_headline, image_query, website_content
                except Exception as e:
                    print(f"Gemini API ({model_name}) Attempt {attempt+1} Failed: {e}")
                    time.sleep(5 * (attempt + 1))
            if skipped_this_headline:
                break

        if skipped_this_headline:
            continue
        else:
            break

    return None, category, live_headline, None,


CATEGORY_FALLBACK_IMAGES = {
    "india": ["indian flag", "india map", "new delhi city"],
    "global": ["world map", "globe earth", "international flags"],
    "geopolitics": ["world map", "united nations", "world leaders meeting"],
    "technology": ["technology computer", "artificial intelligence", "smartphone technology"],
    "stock market": ["stock market chart", "stock exchange", "business finance"],
    "economic": ["indian economy", "business finance city", "money currency"],
}


def _search_pexels(keyword):
    try:
        pex_url = f"https://api.pexels.com/v1/search?query={urllib.parse.quote(keyword)}&per_page=30"
        pex_headers = {"Authorization": PEXELS_API_KEY}
        res = requests.get(pex_url, headers=pex_headers, timeout=5)
        if res.status_code == 200:
            photos = res.json().get('photos', [])
            if photos:
                selected = random.choice(photos)
                return selected['src']['large2x']
    except Exception as e:
        print(f"Pexels API Fetch Error ({keyword}): {e}")
    return None


def get_dynamic_unique_image_url(news_text, category, image_query=None):
    candidates = []
    if image_query:
        query_lower = image_query.lower()
        text_lower = (news_text or "").lower()
        mentions_india = "india" in text_lower or "indian" in text_lower
        if category == "india" and mentions_india and "india" not in query_lower and "indian" not in query_lower:
            candidates.append(f"Indian {image_query}")
        candidates.append(image_query)
        words = image_query.split()
        if len(words) > 2:
            candidates.append(" ".join(words[:2]))

    candidates.extend(CATEGORY_FALLBACK_IMAGES.get(category, ["news update"]))

    if PEXELS_API_KEY:
        for keyword in candidates:
            print(f"Trying Pexels search: '{keyword}'...")
            result = _search_pexels(keyword)
            if result:
                print(f"Pexels match found for: '{keyword}'")
                return result
        print("No Pexels match found for any candidate keyword — using random fallback image.")

    sig_rand = random.randint(100, 99999)
    return f"https://picsum.photos/seed/{sig_rand}/1080/1080"


def _recolor_logo_white(logo):
    logo = logo.convert("RGBA")
    r, g, b, a = logo.split()
    white = Image.new("L", logo.size, 255)
    return Image.merge("RGBA", (white, white, white, a))


CATEGORY_STYLES = {
    "india": ("INDIA", (37, 99, 235)),
    "global": ("WORLD", (14, 165, 233)),
    "geopolitics": ("GEOPOLITICS", (220, 38, 38)),
    "technology": ("TECH", (124, 58, 237)),
    "stock market": ("MARKETS", (22, 163, 74)),
    "economic": ("ECONOMY", (217, 119, 6)),
}

# Add or remove "top"/"bottom" here to change which layouts are used.
CARD_LAYOUTS = ["bottom", "top"]

_NUM_RE = re.compile(r"^[₹$€£]?\d")


def _lighten(rgb, amount=0.35):
    return tuple(int(c + (255 - c) * amount) for c in rgb)


def _wrap_by_pixels(draw, text, font, max_width):
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if not current or draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _fit_headline(draw, text, max_width, max_lines=2):
    """Largest font size (42 -> 30) at which the headline fits in max_lines."""
    for size in (42, 40, 38, 36, 34, 32, 30):
        font = get_font(size, bold=True)
        lines = _wrap_by_pixels(draw, text, font, max_width)
        if len(lines) <= max_lines:
            return font, lines
    font = get_font(30, bold=True)
    lines = _wrap_by_pixels(draw, text, font, max_width)[:max_lines]
    last = lines[-1]
    while last and draw.textlength(last + "…", font=font) > max_width:
        last = last[:-1]
    lines[-1] = last.rstrip() + "…"
    return font, lines


def _draw_headline(draw, x, y, lines, font, line_h, accent):
    """White headline; the first two number-like words (e.g. 900, 3%, ₹5,000) are
    drawn in the category's accent colour."""
    highlighted = 0
    space = draw.textlength(" ", font=font)
    for line in lines:
        cx = x
        for word in line.split(" "):
            is_num = bool(_NUM_RE.match(word)) and highlighted < 2
            if is_num:
                highlighted += 1
            draw.text((cx, y), word, fill=accent if is_num else "#FFFFFF", font=font)
            cx += draw.textlength(word, font=font) + space
        y += line_h


def _draw_chip(draw, x, y, label, color, font):
    bbox = draw.textbbox((0, 0), label, font=font)
    w = int(draw.textlength(label, font=font)) + 32
    h = (bbox[3] - bbox[1]) + 18
    draw.rounded_rectangle([x, y, x + w, y + h], radius=6, fill=color)
    draw.text((x + 16, y + 9 - bbox[1]), label, fill="#FFFFFF", font=font)


def create_news_card_overlay(base_img_url, headline_text, category_badge):
    try:
        res = requests.get(base_img_url, timeout=12)
        if res.status_code != 200:
            res = requests.get("https://picsum.photos/1080/1080", timeout=12)

        img = Image.open(BytesIO(res.content)).convert("RGBA").resize((1080, 1080))

        layout = random.choice(CARD_LAYOUTS)
        print(f"Using card layout: {layout}")

        label, color = CATEGORY_STYLES.get(category_badge, ("NEWS", (55, 65, 81)))
        clean_headline = headline_text.split(" - ")[0].strip()

        logo_img = None
        if os.path.exists(LOGO_PATH):
            try:
                logo = Image.open(LOGO_PATH).convert("RGBA")
                logo_w = 190
                ratio = logo_w / logo.width
                logo = logo.resize((logo_w, int(logo.height * ratio)))
                logo_img = _recolor_logo_white(logo)
            except Exception as e:
                print(f"Logo Overlay Error: {e}")
        else:
            print(f"WARNING: Logo not found at {LOGO_PATH}.")
        logo_h = logo_img.height if logo_img else 0

        text_x = 64
        measure = ImageDraw.Draw(img)
        head_font, head_lines = _fit_headline(measure, clean_headline, 1080 - text_x - 40)
        chip_font = get_font(22, bold=True)
        chip_bbox = measure.textbbox((0, 0), label, font=chip_font)
        chip_h = (chip_bbox[3] - chip_bbox[1]) + 18
        line_h = int(getattr(head_font, "size", 38) * 1.25)
        src_font = get_font(20, bold=False)
        caption = "WorldScopeX · " + time.strftime("%d %b %Y", time.gmtime(time.time() + 19800))
        block_h = chip_h + 16 + line_h * len(head_lines) + 10 + 26

        overlay = Image.new("RGBA", (1080, 1080), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        if layout == "top":
            y0 = 30 + (logo_h + 20 if logo_img else 14)
            grad_h = y0 + block_h + 130
            for i in range(grad_h):
                alpha = int(235 * (1 - (i / grad_h) ** 2.2))
                odraw.line([(0, i), (1080, i)], fill=(8, 10, 16, alpha))
            odraw.rectangle([(0, 0), (1080, 30)], fill=(8, 10, 16, 245))
            logo_xy = (40, 30)
        else:
            y0 = 1080 - 50 - 26 - block_h
            grad_top = max(0, y0 - logo_h - 80)
            grad_h = 1080 - grad_top
            for i in range(grad_h):
                alpha = int(235 * (i / grad_h) ** 0.6)
                odraw.line([(0, grad_top + i), (1080, grad_top + i)], fill=(8, 10, 16, alpha))
            odraw.rectangle([(0, 1080 - 50), (1080, 1080)], fill=(8, 10, 16, 245))
            logo_xy = (40, y0 - logo_h - 22)

        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)

        if logo_img:
            img.paste(logo_img, logo_xy, logo_img)

        draw.rectangle([40, y0, 46, y0 + block_h], fill=color)
        _draw_chip(draw, text_x, y0, label, color, chip_font)
        y = y0 + chip_h + 16
        _draw_headline(draw, text_x, y, head_lines, head_font, line_h, _lighten(color))
        y += line_h * len(head_lines) + 10
        draw.text((text_x, y), caption, fill="#D1D5DB", font=src_font)

        output_path = "final_card.png"
        img.convert("RGB").save(output_path)
        return output_path
    except Exception as e:
        print(f"News Card Overlay Creation Error: {e}")
        return None


def commit_card_to_github(image_path):
    """Commit the generated card image straight into this repo and return its
    public raw.githubusercontent.com URL, avoiding any third-party image host."""
    try:
        import subprocess
        repo = os.getenv("GITHUB_REPOSITORY")
        if not repo:
            print("GITHUB_REPOSITORY env var missing — not running inside GitHub Actions?")
            return None

        os.makedirs("cards", exist_ok=True)
        filename = f"cards/card_{int(time.time())}_{random.randint(1000, 9999)}.png"
        os.replace(image_path, filename)

        subprocess.run(["git", "config", "user.name", "news-bot"], check=True)
        subprocess.run(["git", "config", "user.email", "news-bot@users.noreply.github.com"], check=True)
        subprocess.run(["git", "add", filename], check=True)
        subprocess.run(["git", "commit", "-m", f"Add card image {filename} [skip ci]"], check=True)
        subprocess.run(["git", "push"], check=True)

        branch = os.getenv("GITHUB_REF_NAME", "main")
        raw_url = f"https://raw.githubusercontent.com/{repo}/{branch}/{filename}"
        print(f"Card committed to GitHub — raw URL: {raw_url}")
        return raw_url
    except Exception as e:
        print(f"GitHub commit/push error: {e}")
        return None


def _slugify(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9\s-]", "", text).strip().lower()
    text = re.sub(r"[\s_-]+", "-", text)
    return text[:80].strip("-") or "news-update"


def build_website_article(website_content, headline, category, image_url, rss_link):
    site_category = CATEGORY_MAP.get(category, "world")
    slug = f"{_slugify(headline)}-{int(time.time())}"

    paragraphs = website_content["paragraphs"] if website_content else [headline]
    body = [{"type": "paragraph", "text": p} for p in paragraphs]

    word_count = sum(len(p.split()) for p in paragraphs)
    reading_minutes = max(1, round(word_count / 200))

    now_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    source_note = {
        "label": "Google News aggregation",
        "detail": headline,
    }
    if rss_link:
        source_note["url"] = rss_link

    dek = (website_content["dek"] if website_content else headline)[:200]

    article = {
        "slug": slug,
        "category": site_category,
        "headline": headline,
        "dek": dek,
        "author": {"name": "WorldScopeX Desk", "role": "Editorial Desk"},
        "verificationStatus": "verified",
        "publishedAt": now_iso,
        "readingMinutes": reading_minutes,
        "heroImage": image_url,
        "imageAlt": headline,
        "imageCredit": "Photo via Pexels",
        "tags": [site_category],
        "featured": False,
        "trending": False,
        "body": body,
        "sources": [source_note],
        "relatedStories": [],
    }
    return article, slug


def _website_repo_full_name():
    news_repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" in news_repo:
        owner = news_repo.split("/")[0]
        return f"{owner}/worldscopex-hub"
    return None


def publish_article_to_website(article):
    if not WEBSITE_REPO_TOKEN:
        print("WEBSITE_REPO_TOKEN not set — skipping website publish (social post still goes out).")
        return False

    repo = _website_repo_full_name()
    if not repo:
        print("Could not determine website repo name — skipping website publish.")
        return False

    headers = {
        "Authorization": f"token {WEBSITE_REPO_TOKEN}",
        "Accept": "application/vnd.github+json",
    }
    api_url = f"https://api.github.com/repos/{repo}/contents/{WEBSITE_DATA_PATH}"

    try:
        res = requests.get(api_url, headers=headers, timeout=15)
        if res.status_code != 200:
            print(f"Website publish: could not fetch articles.ts ({res.status_code}): {res.text[:200]}")
            return False

        data = res.json()
        sha = data["sha"]
        content = base64.b64decode(data["content"]).decode("utf-8")

        match = re.search(r"const\s+articleRecords\s*(?::[^=]+)?=\s*\[", content)
        if not match:
            pos = content.find("articleRecords")
            print("Website publish: could not find 'articleRecords' array in articles.ts")
            if pos != -1:
                print("Nearby text:", repr(content[max(0, pos - 80):pos + 160]))
            else:
                print("The word 'articleRecords' does not appear in articles.ts at all (file may have been restructured).")
            return False

        insert_pos = match.end()
        rest = content[insert_pos:].lstrip()
        needs_comma = not rest.startswith("]")

        article_json = json.dumps(article, indent=2, ensure_ascii=False)
        new_content = (
            content[:insert_pos]
            + "\n  " + article_json + ("," if needs_comma else "")
            + "\n" + content[insert_pos:]
        )

        encoded = base64.b64encode(new_content.encode("utf-8")).decode("utf-8")
        payload = {
            "message": f"Add article: {article['headline'][:60]}",
            "content": encoded,
            "sha": sha,
        }
        put_res = requests.put(api_url, headers=headers, json=payload, timeout=20)
        if put_res.status_code in (200, 201):
            print(f"Website article published: {article['slug']}")
            return True
        else:
            print(f"Website publish failed ({put_res.status_code}): {put_res.text[:300]}")
            return False
    except Exception as e:
        print(f"Website publish error: {e}")
        return False


# Only these Buffer channels get posts. Instagram is skipped for now because
# Buffer's Free plan API limits are small (100 requests/24h, 3,000/30 days).
BUFFER_POST_SERVICES = ["threads", "twitter"]
BUFFER_CACHE_FILE = "buffer_cache.json"
BUFFER_URL = "https://api.buffer.com/graphql"


def _print_rate_headers(res):
    info = {k: v for k, v in res.headers.items()
            if k.lower().startswith("ratelimit") or k.lower() == "retry-after"}
    if info:
        print(f"Buffer rate-limit headers: {info}")


def _load_buffer_cache():
    try:
        if os.path.exists(BUFFER_CACHE_FILE):
            with open(BUFFER_CACHE_FILE, "r") as f:
                return json.load(f)
    except Exception as e:
        print(f"Buffer cache load error: {e}")
    return None


def _save_buffer_cache(requested, channels):
    try:
        import subprocess
        with open(BUFFER_CACHE_FILE, "w") as f:
            json.dump({"requested": requested, "channels": channels}, f, indent=2)
        subprocess.run(["git", "config", "user.name", "news-bot"], check=True)
        subprocess.run(["git", "config", "user.email", "news-bot@users.noreply.github.com"], check=True)
        subprocess.run(["git", "add", BUFFER_CACHE_FILE], check=True)
        subprocess.run(["git", "commit", "-m", "Update Buffer channel cache [skip ci]"], check=True)
        subprocess.run(["git", "push"], check=True)
        print("Buffer channel cache saved to repo.")
    except Exception as e:
        print(f"Buffer cache save error (non-fatal): {e}")


def _get_buffer_channels(headers, force_refresh=False):
    """Returns (channels, from_cache). Uses the cached channel list when possible
    (0 API requests); otherwise looks the channels up (2 requests) and caches them,
    so a normal run only spends one Buffer request per channel."""
    wanted = [s.lower() for s in BUFFER_POST_SERVICES]

    if not force_refresh:
        cache = _load_buffer_cache()
        if cache and cache.get("requested") == wanted and cache.get("channels"):
            print(f"Using cached Buffer channels: {[c.get('service') for c in cache['channels']]}")
            return cache["channels"], True

    acc_res = requests.post(BUFFER_URL, json={"query": "query GetAccount { account { organizations { id } } }"}, headers=headers)
    print(f"Buffer account response ({acc_res.status_code}): {acc_res.text[:400]}")
    _print_rate_headers(acc_res)
    try:
        acc_json = acc_res.json()
    except Exception:
        acc_json = {}
    orgs = ((acc_json.get("data") or {}).get("account") or {}).get("organizations") or []
    if not orgs:
        print("ERROR: No Buffer Organization found. If the response above says RATE_LIMIT_EXCEEDED, "
              "Buffer's request limit is used up (wait for the window to reset). Otherwise the token "
              "may be invalid - create a new one and update BUFFER_ACCESS_TOKEN.")
        raise SystemExit(1)
    org_id = orgs[0].get("id")

    ch_res = requests.post(
        BUFFER_URL,
        json={"query": "query GetChannels($input: ChannelsInput!) { channels(input: $input) { id service } }", "variables": {"input": {"organizationId": org_id}}},
        headers=headers
    )
    _print_rate_headers(ch_res)
    try:
        ch_json = ch_res.json()
    except Exception:
        ch_json = {}
    all_channels = (ch_json.get("data") or {}).get("channels") or []
    print(f"Buffer channels found: {[c.get('service') for c in all_channels]}")
    selected = [{"id": c.get("id"), "service": c.get("service")}
                for c in all_channels if (c.get("service") or "").lower() in wanted]
    if not selected:
        print(f"ERROR: None of the wanted channels {wanted} were found. Response: {ch_res.text[:300]}")
        raise SystemExit(1)

    _save_buffer_cache(wanted, selected)
    return selected, False


def send_direct_to_buffer(post_text, image_url=None, twitter_text=None):
    """Posts to the channels in BUFFER_POST_SERVICES. Threads gets the fuller text;
    X/Twitter gets the shorter `twitter_text` (if given). Exits with an error (so the
    GitHub run turns red and sends an email) if nothing could be posted."""
    if not BUFFER_ACCESS_TOKEN:
        print("ERROR: BUFFER_ACCESS_TOKEN is missing - add it in GitHub Secrets.")
        raise SystemExit(1)

    headers = {
        "Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }

    def _post_to_channels(channels):
        ok_count = 0
        for ch in channels:
            ch_id = ch.get("id")
            service = ch.get("service") or ""

            this_text = post_text
            if twitter_text and service.lower() in ("twitter", "x"):
                this_text = twitter_text

            extra_metadata = ', metadata: { instagram: { type: post, shouldShareToFeed: true } }' if service.lower() == 'instagram' else ''
            media_asset = f', assets: [{{ image: {{ url: "{image_url}" }} }}]' if image_url else ''

            mutation = f"""
            mutation {{
                createPost(input: {{
                    channelId: "{ch_id}",
                    text: {json.dumps(this_text)},
                    schedulingType: automatic,
                    mode: shareNow{extra_metadata}{media_asset}
                }}) {{
                    ... on PostActionSuccess {{
                        post {{ id status }}
                    }}
                    ... on MutationError {{
                        message
                    }}
                }}
            }}
            """
            post_res = requests.post(BUFFER_URL, json={"query": mutation}, headers=headers)
            print(f"Direct Post Result for {service} ({ch_id}): {post_res.text}")
            _print_rate_headers(post_res)

            if post_res.status_code == 429:
                print("ERROR: Buffer rate limit hit while posting - stopping.")
                raise SystemExit(1)

            try:
                js = post_res.json()
            except Exception:
                js = {}
            created = ((js.get("data") or {}).get("createPost") or {})
            if created.get("post"):
                ok_count += 1
        return ok_count

    channels, from_cache = _get_buffer_channels(headers)
    ok = _post_to_channels(channels)

    if ok == 0 and from_cache:
        print("Posting failed with the cached channel list - refreshing it and retrying once.")
        channels, _ = _get_buffer_channels(headers, force_refresh=True)
        ok = _post_to_channels(channels)

    if ok == 0:
        print("ERROR: Nothing was posted to Buffer.")
        raise SystemExit(1)


FOLLOW_LINES = [
    "Follow for daily India & world news.",
    "Follow for more updates like this.",
    "Follow for daily news and updates.",
]


if __name__ == "__main__":
    custom_headline = os.getenv("CUSTOM_HEADLINE", "").strip() or None
    custom_category = os.getenv("CUSTOM_CATEGORY", "").strip() or None

    text, category, headline, image_query, website_content = generate_news_with_gemini(custom_headline, custom_category)

    if text and headline:
        print(f"Image search query from Gemini: {image_query}")
        base_img = get_dynamic_unique_image_url(text, category, image_query)
        card_file = create_news_card_overlay(base_img, headline, category)

        final_image_url = None
        if card_file:
            final_image_url = commit_card_to_github(card_file)
        if not final_image_url:
            final_image_url = base_img

        print(f"Final Card Image URL: {final_image_url}")

        # Website publish is ADDITIVE and non-blocking: any failure here is
        # caught and logged, and can NEVER stop or affect social posting below.
        # No website link is added to the social caption (Twitter restricted the
        # account earlier after repeated shortened-link posts).
        try:
            if website_content:
                article, slug = build_website_article(website_content, headline, category, final_image_url, None)
                publish_article_to_website(article)
            else:
                print("No website content generated for this headline — skipping website publish.")
        except Exception as e:
            print(f"Website publish step failed (social posting is unaffected): {e}")

        # Fuller text for Threads, shorter (sentence-safe) text for X.
        text_full = text
        text_x = _trim_post(text, X_LIMIT, x_weighted_length)

        # Occasional follow prompt (about 1 in 6 posts), only where it fits.
        if random.random() < 0.17:
            cta = random.choice(FOLLOW_LINES)
            if len(text_full) + 2 + len(cta) <= 480:
                text_full = f"{text_full}\n\n{cta}"
            if x_weighted_length(text_x) + 2 + x_weighted_length(cta) <= 278:
                text_x = f"{text_x}\n\n{cta}"

        print(f"Post Text (Threads):\n{text_full}")
        print(f"Post Text (X/Twitter):\n{text_x}")
        send_direct_to_buffer(text_full, image_url=final_image_url, twitter_text=text_x)
    else:
        print("Skipping execution: Live RSS news fetch or Gemini failed.")
