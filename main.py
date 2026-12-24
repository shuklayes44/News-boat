import os
import re
import time
import json
import base64
import random
import textwrap
import urllib.parse
import calendar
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
HISTORY_MAX = 150
STATE_FILE = "card_state.json"
MAX_AGE_HOURS = 24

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


# Publisher feeds give a direct article link and a real summary.
FEEDS = [
    ("india", "The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("india", "Indian Express", "https://indianexpress.com/section/india/feed/"),
    ("global", "BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("technology", "BBC", "https://feeds.bbci.co.uk/news/technology/rss.xml"),
    ("technology", "Indian Express", "https://indianexpress.com/section/technology/feed/"),
    ("stock market", "Mint", "https://www.livemint.com/rss/markets"),
    ("economic", "The Hindu", "https://www.thehindu.com/business/Economy/feeder/default.rss"),
    ("economic", "BBC", "https://feeds.bbci.co.uk/news/business/rss.xml"),
]

SENSITIVE_RE = re.compile(
    r"\b(dead|death|dies|died|kill|killed|kills|attack|blast|crash|collapse|court|verdict|"
    r"arrest|arrested|charged|election|poll|riot|war|strike|strikes|resign|resigns)\b", re.I)


def _is_fresh(entry):
    stamp = entry.get("published_parsed") or entry.get("updated_parsed")
    if not stamp:
        return False
    return 0 <= time.time() - calendar.timegm(stamp) <= MAX_AGE_HOURS * 3600


def fetch_fresh_story(history):
    """Returns (headline, category, summary, link, source) or None."""
    feeds = FEEDS[:]
    random.shuffle(feeds)
    for category, source, url in feeds:
        try:
            res = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0 (WorldScopeXBot)"})
            feed = feedparser.parse(res.content)
        except Exception as e:
            print(f"Feed error ({source}): {e}")
            continue
        items = [e for e in feed.entries[:15] if _is_fresh(e)]
        random.shuffle(items)
        for e in items:
            title = e.get("title", "").strip()
            if title and not is_duplicate_headline(title, history):
                return title, category, _clean_rss_summary(e.get("summary", "")), e.get("link", ""), source
    return None


def confirmed_by_second_source(headline, source):
    """For sensitive stories: look for another publisher reporting the same thing."""
    words = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", headline) if len(w) > 3}
    query = urllib.parse.quote(" ".join(list(words)[:8]) + " when:1d")
    try:
        feed = feedparser.parse(f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en")
        for e in feed.entries[:15]:
            title, _, publisher = e.get("title", "").rpartition(" - ")
            if not title or source.lower() in publisher.lower():
                continue
            other = {w.lower() for w in re.findall(r"[A-Za-z0-9]+", title) if len(w) > 3}
            if words and len(words & other) / len(words) >= 0.4:
                return True
    except Exception as e:
        print(f"Second-source check error: {e}")
    return False


def passes_fact_check(client, models, source_text, draft):
    prompt = (
        "You are a strict news fact checker. SOURCE:\n" + source_text +
        "\n\nDRAFT:\n" + draft +
        "\n\nReply FAIL if the draft states any fact, number, cause, name, quote, impact or status "
        "that the SOURCE does not state (for example 'appointed' when the source says 'recommended', "
        "or 'signed' when it says 'will sign'). A neutral question is allowed. "
        "Otherwise reply PASS. Reply with one word only.")
    for model_name in models:
        try:
            answer = client.models.generate_content(model=model_name, contents=prompt).text.strip().upper()
            print(f"Fact check ({model_name}): {answer}")
            return answer.startswith("PASS")
        except Exception as e:
            print(f"Fact check error ({model_name}): {e}")
            time.sleep(5)
    return False


def generate_news_with_gemini(custom_headline=None, custom_category=None):
    """Returns (text, category, headline, source, website_content). text is None when nothing is safe to post."""
    nothing = (None, "india", None, None, None)
    if not GEMINI_API_KEY:
        print("Error: GEMINI_API_KEY Missing!")
        return nothing

    client = genai.Client(api_key=GEMINI_API_KEY)
    models_to_try = ['gemini-3.5-flash-lite', 'gemini-flash-latest', 'gemini-3.6-flash']
    HEADLINE_ATTEMPTS = 1 if custom_headline else 6
    tried = []

    for headline_attempt in range(HEADLINE_ATTEMPTS):
        rss_summary, rss_link, source = "", "", None
        if custom_headline:
            live_headline = custom_headline
            category = custom_category if custom_category else "technology"
            skip_allowed = False
        else:
            story = fetch_fresh_story(load_recent_headlines() + tried)
            if not story:
                print("No fresh, new story found.")
                return nothing
            live_headline, category, rss_summary, rss_link, source = story
            tried.append(live_headline)
            print(f"Story from {source}: {live_headline}")
            if SENSITIVE_RE.search(live_headline) and not confirmed_by_second_source(live_headline, source):
                print("Sensitive story without a second source, skipping.")
                continue
            skip_allowed = True

        full_article_text = None
        if not custom_headline and rss_link:
            full_article_text = fetch_full_article_text(rss_link)
        if not custom_headline and not full_article_text and len(rss_summary) < 60:
            print("Not enough source material, skipping.")
            continue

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
            "1. Language: clear, professional English in wire-service style. No clickbait.\n"
            "2. SOCIAL POST: each line is ONE short sentence.\n"
            "   - Line 1 (max 95 characters): the single most important fact first. No emoji.\n"
            "   - Line 2 (max 100 characters): one supporting fact, with a number only if the source gives it.\n"
            "   - Line 3 (max 90 characters): why it matters, only if the source supports it, else background from the source.\n"
            "   - Line 4 (max 70 characters): either a SPECIFIC question tied to this story, or what happens next "
            "according to the source. Never generic questions like 'Good move or too late?'. No question on "
            "deaths, violence, disasters, religion or party politics. If neither fits, leave Line 4 out.\n"
            "   - Attribute claims to whoever made them ('X said'). Keep status exact "
            "(proposed, recommended, will sign are not done).\n"
            "   - Hashtag line: 1 or 2 specific hashtags.\n"
            "3. Then add TWO MORE lines for the WEBSITE ARTICLE version:\n"
            "   - A line starting exactly with 'DEK:' followed by one factual one-sentence "
            "subheading (max 20 words) summarizing the news, using only facts from the "
            "headline/context above.\n"
            "   - A line starting exactly with 'BODY:' followed by 2 to 3 short paragraphs, "
            "each on its own line, restating only what the headline/context says. No added "
            "background, implications or predictions.\n"
            "4. ACCURACY IS CRITICAL across both the post and the article: only use facts "
            "present in the headline or context. Never invent, guess, or embellish.\n"
            "5. No emoji anywhere. No hashtags in DEK or BODY.\n"
            "6. The SOCIAL POST must stay under 360 characters."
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

                    if skip_allowed and raw_text.upper().startswith("SKIP"):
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
                        material = f"{live_headline}\n{full_article_text or rss_summary}"
                        draft = "\n".join([text, dek or ""] + body_paragraphs)
                        if not passes_fact_check(client, models_to_try, material, draft):
                            print("Draft failed fact check, skipping this story.")
                            skipped_this_headline = True
                            break
                        save_recent_headline(live_headline)
                    return text, category, live_headline, source, website_content
                except Exception as e:
                    print(f"Gemini API ({model_name}) Attempt {attempt+1} Failed: {e}")
                    time.sleep(5 * (attempt + 1))
            if skipped_this_headline:
                break

        if skipped_this_headline:
            continue
        else:
            break

    return nothing


CATEGORY_STYLES = {
    "india": ("INDIA", (37, 99, 235)),
    "global": ("WORLD", (13, 148, 136)),
    "geopolitics": ("GEOPOLITICS", (200, 16, 46)),
    "technology": ("TECH", (124, 58, 237)),
    "stock market": ("MARKETS", (22, 140, 74)),
    "economic": ("ECONOMY", (194, 100, 6)),
}

CARD_LAYOUTS = ["light", "dark", "sidebar", "block"]
NAVY, WHITE, INK = (12, 33, 69), (255, 255, 255), (20, 20, 24)
_FIGURE_RE = re.compile(
    r"(?:(?:Rs\.?|₹|\$|€|£)\s?\d[\d,.]*(?:\s?(?:lakh crore|crore|lakh|billion|million|trillion|bn))?"
    r"|\d[\d,.]*\s?(?:%|per ?cent|lakh crore|crore|billion|million|trillion))", re.I)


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


def _fit(draw, text, max_width, max_height, start, stop, bold=True):
    for size in range(start, stop - 1, -2):
        font = get_font(size, bold=bold)
        lines = _wrap_by_pixels(draw, text, font, max_width)
        line_h = int(size * 1.22)
        if len(lines) * line_h <= max_height and all(draw.textlength(l, font=font) <= max_width for l in lines):
            return font, lines, line_h
    lines = _wrap_by_pixels(draw, text, font, max_width)[:max(1, max_height // line_h)]
    lines[-1] = lines[-1].rstrip(" .,") + "…"
    return font, lines, line_h


def _next_layout():
    last = None
    try:
        with open(STATE_FILE) as f:
            last = json.load(f).get("layout")
    except Exception:
        pass
    i = (CARD_LAYOUTS.index(last) + 1) % len(CARD_LAYOUTS) if last in CARD_LAYOUTS else 0
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({"layout": CARD_LAYOUTS[i]}, f)
    except Exception as e:
        print(f"State save error: {e}")
    return CARD_LAYOUTS[i]


def create_news_card_overlay(headline_text, category_badge, dek=None, source=None, layout=None):
    try:
        layout = layout or _next_layout()
        label, accent = CATEGORY_STYLES.get(category_badge, ("NEWS", (55, 65, 81)))
        headline = headline_text.strip()

        bg = {"light": WHITE, "dark": NAVY, "sidebar": (246, 244, 239), "block": WHITE}[layout]
        fg = WHITE if layout == "dark" else INK
        muted = (200, 212, 232) if layout == "dark" else (90, 94, 104)

        img = Image.new("RGB", (1080, 1080), bg)
        d = ImageDraw.Draw(img)
        left, right = (112, 1016) if layout == "sidebar" else (64, 1016)
        width = right - left

        if layout == "light":
            d.rectangle([0, 0, 1080, 140], fill=NAVY)
        elif layout == "sidebar":
            d.rectangle([0, 0, 48, 1080], fill=accent)
        elif layout == "block":
            d.rectangle([0, 0, 1080, 140], fill=accent)
        brand = WHITE if layout in ("light", "dark", "block") else NAVY
        if layout != "sidebar" and os.path.exists(LOGO_PATH):
            logo = Image.open(LOGO_PATH).convert("RGBA")
            logo.thumbnail((240, 100))
            white = Image.new("RGBA", logo.size, WHITE)
            img.paste(white, (left, 70 - logo.height // 2), logo.split()[3])
        else:
            d.text((left, 44), "WorldScopeX", font=get_font(48), fill=brand)

        chip = get_font(28)
        chip_w = d.textlength(label, font=chip) + 40
        d.rectangle([left, 184, left + chip_w, 236], fill=accent)
        d.text((left + 20, 193), label, font=chip, fill=WHITE)

        figure = _FIGURE_RE.search(headline)
        font, lines, line_h = _fit(d, headline, width, (340 if dek else 440) if figure else (400 if dek else 560), 82, 46)
        y = 276
        for line in lines:
            d.text((left, y), line, font=font, fill=fg)
            y += line_h

        y += 22
        d.rectangle([left, y, left + 140, y + 8], fill=accent)
        y += 36

        bottom = 790 if figure else 970
        if dek and bottom - y > 80:
            sfont, slines, sh = _fit(d, dek, width, bottom - y, 40, 30, bold=False)
            for line in slines:
                d.text((left, y), line, font=sfont, fill=muted)
                y += sh

        if figure:
            d.rectangle([left, 820, right, 950], fill=accent)
            ffont, flines, _ = _fit(d, figure.group(0), width - 60, 100, 76, 44)
            d.text((left + 30, 840), flines[0], font=ffont, fill=WHITE)

        small = get_font(26, bold=False)
        date = time.strftime("%d %b %Y", time.gmtime(time.time() + 19800))
        d.text((left, 1010), f"Source: {source}" if source else "WorldScopeX", font=small, fill=muted)
        d.text((right - d.textlength(date, font=small), 1010), date, font=small, fill=muted)

        img.save("final_card.png")
        return "final_card.png"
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
        if os.path.exists(STATE_FILE):
            subprocess.run(["git", "add", STATE_FILE], check=True)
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
        "label": "Publisher report",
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
        "imageCredit": "WorldScopeX graphic",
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


if __name__ == "__main__":
    custom_headline = os.getenv("CUSTOM_HEADLINE", "").strip() or None
    custom_category = os.getenv("CUSTOM_CATEGORY", "").strip() or None

    text, category, headline, source, website_content = generate_news_with_gemini(custom_headline, custom_category)

    if not (text and headline):
        print("Skipping execution: no story passed the checks.")
        raise SystemExit(0)

    dek = website_content["dek"] if website_content else None
    card_file = create_news_card_overlay(headline, category, dek, source)
    final_image_url = commit_card_to_github(card_file) if card_file else None

    try:
        if website_content and final_image_url:
            article, slug = build_website_article(website_content, headline, category, final_image_url, None)
            publish_article_to_website(article)
    except Exception as e:
        print(f"Website publish step failed (social posting is unaffected): {e}")

    credit = f"Source: {source}" if source else ""
    text_full = _trim_post(text, FULL_LIMIT - len(credit) - 1, len)
    text_x = _trim_post(text, X_LIMIT - x_weighted_length(credit) - 1, x_weighted_length)
    if credit:
        text_full, text_x = f"{text_full}\n{credit}", f"{text_x}\n{credit}"

    print(f"Post Text (Threads):\n{text_full}")
    print(f"Post Text (X/Twitter):\n{text_x}")
    send_direct_to_buffer(text_full, image_url=final_image_url, twitter_text=text_x)
    

