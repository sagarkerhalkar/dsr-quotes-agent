"""
DSR Quotes Agent — @digrajsir.says
-----------------------------------
Daily flow:
  1. Pull latest videos from DSR / Next Toppers YouTube channels, read transcripts
  2. Claude turns them into English one-liners (social science + motivation)
  3. Each quote is rendered in the black tweet-card template
  4. Preview goes to your Telegram bot AND WhatsApp, with Approve / Reject buttons
  5. Only when you tap Approve -> it posts to Instagram on your behalf

You can also send your own line:  /quote Your text here   (Telegram)
                         or       QUOTE Your text here    (WhatsApp)

Run:  python agent.py
"""
import os, re, sys, json, time, uuid, threading, datetime as dt
from pathlib import Path

import requests

# Never wait forever for any website: every request gives up after 30 s unless told otherwise
_orig_request = requests.Session.request
def _request_with_timeout(self, method, url, **kw):
    kw.setdefault("timeout", 30)
    return _orig_request(self, method, url, **kw)
requests.Session.request = _request_with_timeout
from dotenv import load_dotenv, dotenv_values
from flask import Flask, request, Response

from render import render

load_dotenv(Path(__file__).parent / ".env")  # works even when started by Windows at boot
E = os.environ.get
HERE = Path(__file__).parent          # the code + shared files (songs, quote bank, channels)
# A second Instagram page runs as:  python agent.py --page inspires
# Its own keys/settings are in pages/inspires/.env (they override the main .env) and its own cards,
# schedule and learning are in pages/inspires/.
PAGE = ""
if "--page" in sys.argv:
    _i = sys.argv.index("--page"); PAGE = sys.argv[_i + 1]; del sys.argv[_i:_i + 2]
PAGE = PAGE or E("DSR_PAGE", "")
if not PAGE and (HERE / "main.conf").exists():      # main channel's look settings (not secret), e.g. CARD_FONT
    for _k, _v in dotenv_values(HERE / "main.conf").items():
        if _v: os.environ[_k] = _v
DATA = HERE / "pages" / PAGE if PAGE else HERE
if PAGE:
    DATA.mkdir(parents=True, exist_ok=True)
    # NEVER use the main page's Instagram account or look for a 2nd page: drop those values first
    for _k in [k for k in os.environ if k.startswith(("IG_", "CARD_", "PAGE_LABEL", "POST_TIME", "DESIGNS", "SIGNOFF",
                                                      "HASHTAGS_", "PORT"))]:
        os.environ.pop(_k)
    for _f in ("page.conf", ".env"):          # page.conf = page settings, .env = the page's secret keys
        if (DATA / _f).exists():
            for _k, _v in dotenv_values(DATA / _f).items():
                if _v not in (None, ""): os.environ[_k] = _v
    # double safety: anything still equal to the MAIN page's Instagram keys is removed
    _main = dotenv_values(HERE / ".env") if (HERE / ".env").exists() else {}
    # The account ID decides where a post goes. One Facebook-login key may serve both pages, so the keys are
    # only dropped when this page has no own account ID (or the main page's ID).
    if not os.environ.get("IG_USER_ID") or os.environ.get("IG_USER_ID") == _main.get("IG_USER_ID"):
        for _k in ("IG_USER_ID", "IG_ACCESS_TOKEN", "IG_MUSIC_TOKEN"):
            os.environ.pop(_k, None)
    os.environ["FLASK_SKIP_DOTENV"] = "1"
    _OWN_IG = {k: v for k, v in os.environ.items() if k.startswith("IG_")}
    _env_get = os.environ.get
    def E(k, d=None):        # noqa: F811 - IG_ keys come only from this page's own files, whatever else happens
        return _OWN_IG.get(k, d) if k.startswith("IG_") else _env_get(k, d)
    print(f"page '{PAGE}': own Instagram account {'SET' if E('IG_USER_ID') else 'not set yet'}, "
          f"music key {'SET' if E('IG_MUSIC_TOKEN') else 'not set'}", flush=True)
OUT = DATA / "out"; OUT.mkdir(exist_ok=True)
QUEUE_FILE = DATA / "queue.json"
SEEN_FILE = DATA / "seen_videos.json"

TG = f"https://api.telegram.org/bot{E('TELEGRAM_BOT_TOKEN')}"

def CHAT_IDS():
    """Everyone who gets the cards and can approve: TELEGRAM_CHAT_ID (comma separated) + people added on Telegram."""
    ids = [x.strip() for x in str(E("TELEGRAM_CHAT_ID", "")).split(",") if x.strip()]
    try: extra = load(SETTINGS_FILE, {}).get("extra_chats", [])
    except Exception: extra = []
    if PAGE:     # a 2nd page uses the same people as the main page
        try: extra = extra + json.loads((HERE / "settings.json").read_text(encoding="utf-8")).get("extra_chats", [])
        except Exception: pass
    return ids + [str(x) for x in extra if str(x) not in ids]

def ADMIN_CHAT():
    ids = CHAT_IDS(); return ids[0] if ids else ""
GRAPH = "https://graph.facebook.com/v21.0"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------- storage
def load(p, d):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else d

def save(p, v):
    p.write_text(json.dumps(v, indent=2, ensure_ascii=False), encoding="utf-8")

lock = threading.RLock()  # re-entrant: safe when a locked step calls another locked step

def make_image(text, path):
    """DESIGNS=mix (in a page's .env): rotate the tweet card with BOLD / SOFT / EDITORIAL designs."""
    if E("DESIGNS", "tweet") != "mix":
        render(text, path); return "tweet"
    import designs
    st = load(SETTINGS_FILE, {}); n = int(st.get("design_n", 0)); st["design_n"] = n + 1; save(SETTINGS_FILE, st)
    style, colour = designs.pick(text, n)
    if style == "tweet": render(text, path)
    else: designs.render_design(style, text, path, colour, E("SIGNOFF", ""))
    return f"{style} {colour}"

def add_to_queue(text, source):
    text = clean_line(text)
    if not looks_clean(text):
        print("refused to make a card from broken text:", str(text)[:80], flush=True)
        return None
    qid = uuid.uuid4().hex[:8]
    path = OUT / f"{qid}.jpg"
    look = make_image(text, path)
    with lock:
        q = load(QUEUE_FILE, {})
        q[qid] = {"text": text, "source": source, "image": str(path), "status": "pending",
                  "made_at": dt.datetime.now(IST).isoformat(), "look": look}
        save(QUEUE_FILE, q)
    attach_caption(qid, text)
    attach_music(qid, text)
    send_preview(qid, text, path, source)
    return qid

_music_down = {"until": 0}

def _queues_everywhere():
    """This channel's cards + every other channel's cards (to keep songs different across channels)."""
    out = [load(QUEUE_FILE, {})]
    files = [HERE / "queue.json"] + list((HERE / "pages").glob("*/queue.json")) if (HERE / "pages").exists() else [HERE / "queue.json"]
    for f in files:
        if f.resolve() != Path(QUEUE_FILE).resolve():
            try: out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception: pass
    return out

def unique_song(exclude_qid=None, avoid=None):
    """A RANDOM song that no other approved card (on either channel) and none of the last posts is using.
    When every song is taken, the least-used one is picked."""
    import random
    pool = all_my_songs()
    if not pool: return None
    uses, recent = {}, set()
    for q in _queues_everywhere():
        posted = sorted([v for v in q.values() if v.get("status") == "posted"], key=lambda v: v.get("posted_on", ""))
        for v in posted[-6:]: recent.add(str((v.get("music") or {}).get("audio_id")))
        for k, v in q.items():
            if k != exclude_qid and v.get("status") in ("scheduled", "pending") and v.get("music"):
                a = str(v["music"].get("audio_id")); uses[a] = uses.get(a, 0) + (3 if v.get("status") == "scheduled" else 1)
    ids = [str(x["audio_id"]) for x in pool if str(x["audio_id"]) != str(avoid)] or [str(x["audio_id"]) for x in pool]
    free = [i for i in ids if i not in uses and i not in recent]
    if free: pick = random.choice(free)
    else:
        low = min(uses.get(i, 0) + (5 if i in recent else 0) for i in ids)
        pick = random.choice([i for i in ids if uses.get(i, 0) + (5 if i in recent else 0) == low])
    return next(x for x in pool if str(x["audio_id"]) == pick)

def give_unique_song(qid):
    """On ✅ approve: this card gets its own random song (different from every other approved card)."""
    m = unique_song(exclude_qid=qid)
    if not m: return None
    info = {"audio_id": str(m["audio_id"]), "title": m.get("title", "?"), "artist": m.get("display_artist", ""),
            "preview": ("/mymusic/" + Path(m["local"]).name) if m.get("local") else (m.get("download_url") or "")}
    with lock:
        q = load(QUEUE_FILE, {})
        if qid in q: q[qid]["music"] = info; save(QUEUE_FILE, q)
    return info

def attach_music(qid, text, avoid=None):
    """Pick the song now, so you can see/hear it before approving."""
    try:
        if (not music_on() and not all_my_songs()) or time.time() < _music_down["until"]: return None
        m = unique_song(exclude_qid=None, avoid=avoid) or pick_music(text, avoid=avoid)
        if not m: return None
        info = {"audio_id": str(m["audio_id"]), "title": m.get("title", "?"),
                "artist": m.get("display_artist", ""),
                "preview": ("/mymusic/" + Path(m["local"]).name) if m.get("local") else (m.get("download_url") or "")}
        with lock:
            q = load(QUEUE_FILE, {}); q[qid]["music"] = info; save(QUEUE_FILE, q)
        return info
    except Exception as e:
        err = _hide(e)
        if "access token" in err.lower() or "session has expired" in err.lower():
            if time.time() > _music_down["until"]:
                notify("⚠️ Music token has expired - cards are made WITHOUT music. Make a new 60-day token "
                       "(Graph API Explorer → Generate → ⓘ → Access Token Tool → Extend).")
            _music_down["until"] = time.time() + 600
        print("music pick failed for", qid, err, flush=True); return None

# ---------------------------------------------------------------- 1. YouTube content
CHANNELS = json.loads((HERE / "channels.json").read_text(encoding="utf-8"))

def uploads_playlist(handle):
    """Each channel's 'uploads' playlist. Costs 1 quota unit (search costs 100)."""
    r = requests.get("https://www.googleapis.com/youtube/v3/channels", params={
        "part": "contentDetails", "forHandle": handle, "key": E("YOUTUBE_API_KEY")}, timeout=20).json()
    if not r.get("items"): return None
    return r["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

def latest_videos(n=2):
    """Newest videos from the channels in channels.json -> "use_for_dsr_quotes".
    Only Digraj sir's channels are used, because every card says 'Digraj Singh Rajput'."""
    vids = []
    start = time.time()
    for i, h in enumerate(CHANNELS["use_for_dsr_quotes"], 1):
        if time.time() - start > 120:
            print("YouTube check taking too long, using what we have", flush=True); break
        try: progress(f"checking YouTube channel {i}/{len(CHANNELS['use_for_dsr_quotes'])}: {h}")
        except NameError: pass
        try:
            pl = uploads_playlist(h)
        except Exception as e:
            print("YouTube error for", h, str(e)[:120], flush=True); continue
        if not pl:
            print("Channel not found:", h); continue
        try:
            r = requests.get("https://www.googleapis.com/youtube/v3/playlistItems", params={
                "part": "snippet", "playlistId": pl, "maxResults": n, "key": E("YOUTUBE_API_KEY")}, timeout=20).json()
        except Exception as e:
            print("YouTube error for", h, str(e)[:120], flush=True); continue
        for it in r.get("items", []):
            vids.append({"id": it["snippet"]["resourceId"]["videoId"],
                         "title": it["snippet"]["title"], "channel": h,
                         "date": it["snippet"].get("publishedAt", "")})
    return sorted(vids, key=lambda v: v["date"], reverse=True)

def transcript(video_id, limit=20):
    """What sir says in the video. Gives up after 20 seconds (YouTube sometimes blocks this)."""
    out = {"text": ""}
    def work():
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            t = YouTubeTranscriptApi().fetch(video_id, languages=["hi", "en"])
            out["text"] = " ".join(x.text for x in t)[:12000]
        except Exception as e:
            print("No transcript for", video_id, str(e)[:120], flush=True)
    th = threading.Thread(target=work, daemon=True); th.start(); th.join(limit)
    return out["text"]

# ---------------------------------------------------------------- 2. Claude writes the quotes
ENGLISH_ONLY = E("ENGLISH_ONLY", "1") != "0"   # set ENGLISH_ONLY=0 to bring Hindi back

VOICE = """You write for the Instagram page @digrajsir.says. Every post is a black "tweet card" said by
Digraj Singh Rajput, CEO & Co-founder of Next Toppers and SPD Eduventures - a young founder who built a
company from nothing. Readers: ambitious young Indians, from Class 9 to college and first jobs.

THE STYLE (this is everything - the page must read like the top founder tweet-card pages in India):
It is NOT a motivational-poster page and NOT a teacher giving study tips. It is a founder talking straight,
like a tweet he typed after a long day: blunt, honest, a little uncomfortable, adult. Life, ambition,
discipline, money, people, comfort, fear, identity, the cost of being average. Exams/students appear only
sometimes, and then as a LIFE lesson, never as study advice.

HOW A GREAT POST FEELS (study this before writing):
- It is an OBSERVATION about real life that makes the reader stop and think "that's so true, I never said it
  like that". Not advice from a poster. The insight comes first; the words are plain.
- It sounds like ONE real person who has lived it: built a company, failed, hired people, lost friends, made
  money, disappointed family, got up again. Sometimes "I" ("I used to think...", "The day I stopped..."),
  mostly "you", sometimes "most people".
- Mature and nuanced: it admits the cost, the grey area, the trade-off. It never shouts or lectures.
- Topics: discipline, money and freedom, the people around you, loneliness of ambition, family, comfort,
  fear, patience, work, reputation, self-respect, relationships, being underestimated, time.
- Natural tweet rhythm: 1 to 3 sentences, 15 to 45 words. A few posts can stack 2-4 short lines with \\n.

BANNED TEMPLATES (they make the page look AI-written):
- Never start with "You are not X. You are just Y." / "You are not ... You just ..." (at most 1 in 15 posts).
- Never end with "Choose." / "Pick one." / "Pick your poison." / "Think about it."
- No "X will cost you... Y will cost you..." formula, no "It's not A, not B, it's C" formula.
- Never two posts in a batch that open with the same 3 words. Vary the first word every time.

RULES:
- Talk TO the reader ("you"). Plain, everyday words - no fancy vocabulary, no metaphors that need thinking.
- 15-45 words, 1-3 sentences (stacked lines up to 4 short lines). Mix lengths: some 1-liners, most 2-3.
- The LAST sentence must land hard: short, specific, quotable. No soft endings, no question marks at the
  end unless it is a sharp rhetorical question.
- Specific beats general: "your weekends, your circle, your old identity" beats "many sacrifices".
- Say one thing people feel but don't say. If it sounds like a poster, a greeting card or a textbook,
  throw it away.
- Banned: "hard work pays off", "never give up", "believe in yourself", "dream big", "success is a journey",
  "every day is a new chance", "stay positive", "you've got this", emojis, hashtags, exclamation marks,
  the words journey, hustle, grind, magic, unlock, embrace, vibes.
- No famous quotes or close copies. No living politicians, religion, caste or party politics, no insults to
  any group. Any fact must be 100% correct.
- Flawless English grammar and punctuation. Contractions are fine (don't, you're, it's).

APPROVED BY THE FOUNDER'S TEAM (the exact level wanted - new ideas in this style, never copy them):
- "You can start late and still win.\\nYou can fail twice and still win.\\nYou just can't keep waiting to feel ready."
- "Nobody is coming to save your career. Not your parents, not your teacher, not luck. The sooner you accept it, the faster you grow."
WHAT "GOOD" FEELS LIKE (written for this page - this depth and tone, never copy them):
- "The older I get, the more I respect people who keep small promises. Anyone can give a big speech. Very few people show up on a Tuesday."
- "Nobody tells you how lonely the first few years of building something are. Friends move on, family worries, and you keep going without any proof."
- "Most people don't want advice. They want permission to keep doing what they are already doing."
- "The day I stopped explaining my decisions to everyone, I got back hours of my life."
- "Your parents may never say it, but they notice how you spend your evenings."
- "Being underestimated is a gift for a while. It gives you time to build while nobody is watching."
- "Respect is quiet. It's the person who still picks up your call after you stopped being useful to them."
WHAT "BAD" LOOKS LIKE (never write like this - too soft, poster-like, generic):
- "Success comes to those who work hard and never give up."
- "Believe in yourself and you can achieve anything."
- "Study smart, stay focused and you will top your exams."
"""

EDITOR_PROMPT = """You are the strict final editor for the Instagram page @digrajsir.says (Digraj Singh Rajput,
CEO & Co-founder of Next Toppers and SPD Eduventures; audience: students from Class 9 to college).
Check each line below:
1. Fix every grammar, spelling and punctuation mistake (English and Hindi; Hindi must be correct standard
   Devanagari with right matras and nukta, and sound natural, not translated).
2. Check every fact. If a fact is wrong or doubtful, fix it or REMOVE the line.
3. REMOVE lines that are clichés, poster-like, preachy, soft, generic study tips, confusing, forced
   metaphors, close copies of famous quotes, or that would not make a young reader stop and save it.
   The page style is a mature founder's tweet: a real-life observation that makes people say "so true".
   REMOVE template-sounding lines: "You are not X. You are just Y.", endings like "Choose." / "Pick one.",
   "X will cost you... Y will cost you...", "Not A, not B, it's C", and lines opening with the same words
   as another line in the list.
Keep the meaning, the punch and any \\n line breaks; do not make lines longer.
Return ONLY a JSON list of the approved, corrected lines (it may be shorter than the input).
Lines:
{lines}"""

# ---- Turn whatever the AI sends back into clean quote lines ------------------
def clean_line(x):
    """AI sometimes wraps a line like {'rank': 1, 'line': '...'} or '1. "..."'. Keep only the words."""
    if isinstance(x, str) and x.strip()[:1] in "{[" and x.strip()[-1:] in "}]":
        try:
            import ast
            x = ast.literal_eval(x.strip())
        except Exception:
            try: x = json.loads(x.strip())
            except Exception: pass
    if isinstance(x, dict):
        for k in ("line", "text", "quote", "english", "corrected", "content"):
            if isinstance(x.get(k), str): x = x[k]; break
        else:
            strs = [v for v in x.values() if isinstance(v, str)]
            x = max(strs, key=len) if strs else ""
    elif isinstance(x, (list, tuple)):
        strs = [v for v in x if isinstance(v, str)]
        x = max(strs, key=len) if strs else ""
    parts = [" ".join(p.split()) for p in str(x).replace("\\n", "\n").split("\n")]
    t = "\n".join(p for p in parts if p)                       # keep stacked-line breaks
    t = re.sub(r"^\s*(\d+[\.\):-]|[-*•])\s+", "", t)          # "1. " or "- " at the start
    t = "\n".join(l.strip().strip('"').strip("“”").strip() for l in t.split("\n"))
    t = t.strip().strip('"').strip("“”").strip("'").strip()
    return t

def looks_clean(t):
    """Final safety check before any card is made."""
    if not t or len(t) < 8 or len(t.split()) > 60 or t.count("\n") > 4: return False
    if re.search(r"[{}\[\]<>_=\\|#@*`]", t): return False      # code-like symbols never belong on a card
    if re.search(r"\b(rank|line|quote|json|null|true|false)\s*['\"]?\s*:", t, re.I): return False
    return True

def parse_lines(raw):
    """Read a list of lines from the AI's reply, cleaned and checked."""
    whole = raw
    raw = raw[raw.find("["): raw.rfind("]") + 1]
    try:
        items = json.loads(raw)
    except Exception:
        try:
            import ast
            items = ast.literal_eval(raw)                      # Python-style lists with single quotes
        except Exception:                                      # cut-off reply: take every complete "..." string
            items = [json.loads('"' + m + '"') for m in re.findall(r'"((?:[^"\\]|\\.){8,})"', whole)]
    if isinstance(items, str): items = [items]
    out = []
    for x in items:
        t = clean_line(x)
        if looks_clean(t): out.append(t)
        else: print("dropped a badly formatted line:", str(x)[:80], flush=True)
    return out

def polish(lines, keep_all=False, best=None):
    """Second AI pass: fixes grammar/Hindi/facts and drops weak lines. If the AI is down, keep the lines.
    keep_all=True: only correct mistakes, never drop (for the user's own ideas)."""
    lines = [l for l in lines if l]
    if not lines or not has_ai(): return lines
    prompt = EDITOR_PROMPT.format(lines="\n".join("- " + l.replace("\n", "\\n") for l in lines)) + taste_note()
    if keep_all:
        prompt = prompt.replace("3. REMOVE lines", "3. Do NOT remove any line; just improve lines").replace(
            "(it may be shorter than the input)", "(same number of lines, same order)")
    elif best:
        prompt = prompt.replace("Return ONLY a JSON list of the approved, corrected lines (it may be shorter than the input).",
            f"4. Then RANK the approved lines: would a student stop scrolling, save it and remember it next week?\n"
            f"Return ONLY a JSON list of the {best} BEST lines, best first (fewer if not enough are excellent).")
    try:
        raw = ai(prompt, max_tokens=2500, strong=True)
        out = parse_lines(raw)
        if ENGLISH_ONLY: out = [x for x in out if not is_hindi(x)]
        if keep_all and len(out) != len(lines): return lines
        print(f"editor: kept {len(out)} of {len(lines)}", flush=True)
        if not keep_all:
            before = len(out); out = [x for x in out if not too_close_to_rejected(x) and not copies_example(x)]
            if len(out) < before: print(f"learning: dropped {before - len(out)} line(s) similar to ones you rejected", flush=True)
        return out
    except Exception as e:
        print("editor failed, keeping lines:", str(e)[:120], flush=True)
        return lines

PROMPT = """{voice}

TASK: Find the strongest ideas Digraj sir actually expresses in the transcript below (it may be in Hindi)
and turn them into English tweet-card posts in the style above. Don't invent views he didn't express.

Return ONLY a JSON list of {n} strings.

Video: {title}
Transcript:
{text}"""

ORIGINAL_PROMPT = """{voice}
TASK: Write {n} NEW, ORIGINAL tweet-card posts in the style above. Use a DIFFERENT shape for each one and
spread the topics: comfort, ambition, discipline, fear, money and freedom, your circle, overthinking,
patience and the long game, identity, family's sacrifices, failure and rebuilding, being average, taking
chances, focus and distraction, people's opinions, early career. Only a few should touch exams or studies.
About {hindi} of them in Hindi (Devanagari); the rest in English.
Do NOT repeat or closely copy any of these recent lines:
{avoid}

Return ONLY a JSON list of {n} strings."""

# A page can have its own writer: pages/<name>/voice.txt (rules) and caption.txt (caption prompt)
OWN_VOICE = bool(PAGE and (DATA / "voice.txt").exists())
if OWN_VOICE:
    VOICE = (DATA / "voice.txt").read_text(encoding="utf-8")
    ORIGINAL_PROMPT = """{voice}
TASK: Write {n} NEW, ORIGINAL quotes following every rule above. Spread them across at least 3 pillars and
4 formats, never the same format twice in a row. Before finalising, drop any line that sounds like something
already viral online and write it fresh.
Do NOT repeat or closely copy any of these recent lines:
{avoid}

Return ONLY a JSON list of {n} strings. Each string is ONLY the quote text, with \\n for its line breaks -
no pillar/format labels, no caption, no sign-off, no quotation marks around it."""

# ---------------------------------------------------------------- learning from your choices
# ✅ posted = liked (write more like these); ❌ rejected / 🔄 changed = disliked (never again, nothing similar)
TASTE_FILE = DATA / "taste.json"

def taste():
    t = load(TASTE_FILE, {})
    return t.setdefault("liked", []), t.setdefault("disliked", []), t

def remember(kind, text):
    if not text: return
    with lock:
        liked, disliked, t = taste()
        lst = liked if kind == "liked" else disliked
        if text not in lst: lst.append(text)
        t["liked"], t["disliked"] = liked[-80:], disliked[-300:]
        save(TASTE_FILE, t)

def _norm(x):
    return " ".join("".join(ch.lower() if ch.isalnum() else " " for ch in x).split())

def too_close_to_rejected(line):
    import difflib
    n = _norm(line)
    return any(difflib.SequenceMatcher(None, n, _norm(d)).ratio() > 0.72 for d in taste()[1])

def taste_note():
    liked, disliked, _ = taste()
    out = ""
    if liked:
        out += ("\nTHE FOUNDER APPROVED AND POSTED THESE - learn exactly what he likes and write at this level "
                "(never copy them):\n" + "\n".join(f'- "{x}"' for x in liked[-15:]))
    if disliked:
        out += ("\nTHE FOUNDER REJECTED THESE - understand why and never write anything similar in idea, "
                "wording or tone:\n" + "\n".join(f'- "{x}"' for x in disliked[-30:]))
    return out

# ---- "is tarah ke dalo": examples YOU like (or don't) -> the writer copies the STYLE, never the words
STYLE_BAD_WORDS = ("aise mat", "aisa mat", "aisi mat", "aise nahi", "aisa nahi", "aisi nahi", "aise wale mat",
                   "is tarah ke mat", "is tarah ka mat", "is tarah ki mat", "is tarah ke nahi", "is tarah ka nahi",
                   "iss tarah ke mat", "istrah ke mat", "is trah ke mat", "ye style nahi", "yeh style nahi",
                   "is style ke nahi", "not like this", "aise wale nahi")
STYLE_GOOD_WORDS = ("is tarah", "iss tarah", "isi tarah", "is tarh", "is trah", "istrah", "istarah", "aise hi",
                    "aisa hi", "aisi hi", "aise wale", "aise aur", "aise banao", "aisa banao", "aise likho",
                    "aise dalo", "aise daalo", "like this", "same style", "ye style", "yeh style", "is style",
                    "isi style", "iss style", "aise quote", "aise thought", "aisa quote")
STYLE_LIST_WORDS = ("style dikhao", "style batao", "style list", "examples dikhao", "pasand wale dikhao")
STYLE_RESET_WORDS = ("style reset", "style bhool jao", "style bhul jao", "style hatao", "examples hatao")

def style_examples():
    t = load(TASTE_FILE, {})
    return t.get("style_good", []), t.get("style_bad", [])

def learn_style(lines, good=True):
    key = "style_good" if good else "style_bad"
    with lock:
        t = load(TASTE_FILE, {}); lst = t.setdefault(key, [])
        for x in lines:
            if x and x not in lst: lst.append(x)
        t[key] = lst[-40:]; save(TASTE_FILE, t)
    return len(t[key])

def copies_example(line):
    """True if a new line is too close to one of the examples you gave (we copy the style, never the words)."""
    import difflib
    n = _norm(line)
    return any(difflib.SequenceMatcher(None, n, _norm(x)).ratio() > 0.6 for x in style_examples()[0] + APPROVED_EXAMPLES)

APPROVED_EXAMPLES = [] if "APPROVED BY THE FOUNDER'S TEAM" not in VOICE else [l.strip()[3:-1].replace("\\n", "\n") for l in VOICE.split("APPROVED BY THE FOUNDER'S TEAM")[1]
                     .split('WHAT "GOOD"')[0].splitlines() if l.strip().startswith('- "')]

def style_note():
    good, bad = style_examples()
    out = ""
    if good:
        out += ("\nMOST IMPORTANT - THE FOUNDER'S TEAM SAID \"MAKE MORE LIKE THESE\". Study their shape, rhythm, "
                "length, line breaks, tone and kind of topic, and write NEW posts that feel like the same writer. "
                "NEVER copy, reword or paraphrase them - new ideas only:\n" +
                "\n".join('- "' + x.replace("\n", "\\n") + '"' for x in good[-25:]))
    if bad:
        out += ("\nTHE TEAM SAID \"NOT LIKE THESE\" - avoid this style, shape and tone:\n" +
                "\n".join('- "' + x.replace("\n", "\\n") + '"' for x in bad[-20:]))
    return out

def voice_now():
    return VOICE + style_note() + taste_note()

def recent_texts(k=60):
    return [v["text"] for v in list(load(QUEUE_FILE, {}).values())[-k:]]

def write_original(n):
    """Big orders (e.g. 100) are written 10 at a time: each batch writes 30 and keeps the best 10."""
    if n > 10:
        out = []
        while len(out) < n:
            try: progress(f"AI writing ideas {len(out) + 1}-{min(n, len(out) + 10)} of {n}")
            except Exception: pass
            got = [x for x in _write_original_batch(min(10, n - len(out)), extra_avoid=out) if x not in out]
            if not got: break
            out += got
        return out[:n]
    return _write_original_batch(n)

def _write_original_batch(n, extra_avoid=()):
    avoid = "\n".join("- " + t for t in list(recent_texts()) + list(extra_avoid)[-60:]) or "(none yet)"
    hindi = "none (English only)" if ENGLISH_ONLY else E("HINDI_SHARE", "1 in 5")
    seen = set(recent_texts(500)) | set(extra_avoid)
    lines = []
    for attempt in range(2):
        try:
            raw = ai(ORIGINAL_PROMPT.format(voice=voice_now(), n=min(20, n * 2), hindi=hindi, avoid=avoid), max_tokens=8000)
            lines = [t for t in parse_lines(raw) if t not in seen]
        except Exception as e:
            print("AI writing attempt failed:", _hide(e)[:120], flush=True)
        if lines: break
    return polish(lines, best=n)[:n]

def write_quotes(title, text, n=3):
    raw = ai(PROMPT.format(voice=voice_now(), n=n * 3, title=title, text=text or "(no transcript - use the title)"), max_tokens=2000)
    return polish(parse_lines(raw), best=n)[:n]

HINGLISH_PROMPT = """The user sent a rough idea for a @digrajsir.says post, often in Hinglish (Hindi + English mix):
"{text}"

It may have spelling mistakes, grammar mistakes, broken English or mixed Hindi-English. First understand
what they MEAN, then fix every spelling and grammar mistake, and turn it into a short, punchy one-liner at the page's standard (below)
(max 25 words) in Digraj sir's voice, keeping the meaning. The English must be grammatically perfect
and the Hindi must be correct, natural Hindi in Devanagari (not word-by-word translation).
Return ONLY JSON: {{"english": "...", "hindi": "... (pure Hindi in Devanagari script)"}}

{voice}"""

# ---- AI: Claude (paid) -> Gemini (free tier) -> none (quote bank only) ----
class NoAI(Exception): pass

def has_ai():
    return bool(E("ANTHROPIC_API_KEY") or E("GEMINI_API_KEY"))

def _claude(prompt, max_tokens):
    r = requests.post("https://api.anthropic.com/v1/messages", headers={
        "x-api-key": E("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01",
        "content-type": "application/json"}, json={
        "model": E("CLAUDE_MODEL", "claude-sonnet-5-5"), "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}]}, timeout=90).json()
    if "content" not in r:
        raise RuntimeError("Claude: " + str(r.get("error", {}).get("message", r))[:200])
    return r["content"][0]["text"].strip()

def _gemini(prompt, strong=False, image=None):
    """Free Gemini. If busy ("high demand"), retry, then try a lighter model.
    strong=True (editing/ranking): try Google's stronger free model first."""
    first = [E("GEMINI_STRONG_MODEL", "gemini-pro-latest")] if strong else []
    models = first + [E("GEMINI_MODEL", "gemini-flash-latest")] + [m.strip() for m in E(
        "GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-pro-latest,gemini-flash-lite-latest,gemini-2.5-flash-lite").split(",") if m.strip()]
    models = list(dict.fromkeys(models))  # no duplicates
    last = None
    for model in models:
        for wait in (0, 3):
            time.sleep(wait)
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": E("GEMINI_API_KEY")},
                                  json={"contents": [{"parts": [{"text": prompt}] + ([{"inline_data": {
                                      "mime_type": "image/jpeg", "data": image}}] if image else [])}]},
                                  timeout=40 if image else 25).json()
            except Exception as e:
                last = str(e); continue
            if "candidates" in r:
                return r["candidates"][0]["content"]["parts"][0]["text"].strip()
            last = str(r.get("error", {}).get("message", r))[:200]
            if r.get("error", {}).get("code") not in (429, 500, 503) and "demand" not in last:
                break  # not a "busy" error, no point retrying this model
    raise RuntimeError("Gemini: " + str(last))

def ai(prompt, max_tokens=800, strong=False):
    """Claude if a key is set; if that fails (e.g. no credit) or isn't set, free Gemini."""
    errors = []
    if E("ANTHROPIC_API_KEY"):
        try: return _claude(prompt, max_tokens)
        except Exception as e: errors.append(str(e)); print("AI fallback:", e, flush=True)
    if E("GEMINI_API_KEY"):
        try: return _gemini(prompt, strong=strong)
        except Exception as e: errors.append(str(e))
    if errors: raise RuntimeError(" | ".join(errors))
    raise NoAI()

claude = ai  # old name

# ---- Quote bank: free, no key needed -----------------------------------------
BANK_FILE, BANK_USED = HERE / "quotes_bank.json", DATA / "bank_used.json"

def from_bank(n, lang=None):
    bank = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    used = set(load(BANK_USED, []))
    if lang is None and ENGLISH_ONLY: lang = "english"
    langs = [lang] if lang else ["english", "hindi"]
    pool = [q for l in langs for q in bank.get(l, []) if q not in used and not too_close_to_rejected(q)]
    if lang is None:  # mostly English, about 1 in 4 Hindi
        en = [q for q in pool if q in bank["english"]]; hi = [q for q in pool if q in bank["hindi"]]
        k_hi = min(len(hi), n // 4); pool = hi[:k_hi] + en[:n - k_hi]
    pick = pool[:n]
    save(BANK_USED, list(used | set(pick)))
    if len(pick) < n: notify("📚 Quote bank is running low — add more lines to quotes_bank.json.")
    return pick

def is_hindi(t):
    return any("\u0900" <= c <= "\u097f" for c in t)

def from_hinglish(text, via):
    """Your Hinglish idea -> an English card AND a Hindi card. If the AI is busy, tells you."""
    try:
        _from_hinglish(text, via)
    except Exception as e:
        print("idea failed:", e, flush=True)
        notify(f"⏳ The AI is busy right now, so I couldn't fix this idea:\n\"{text}\"\n\n"
               f"Please send it again in a few minutes (or use /exact to post your words as they are).")

def _from_hinglish(text, via):
    if not has_ai():  # free mode without a key: use your words exactly
        notify("ℹ️ No AI key set, so I used your words exactly. Add a free GEMINI_API_KEY for English + Hindi versions.")
        return add_to_queue(text, f"Your text ({via})")
    raw = ai(HINGLISH_PROMPT.format(text=text, voice=voice_now()))
    out = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    out = {k: clean_line(v) for k, v in out.items()}
    out["english"], out["hindi"] = (polish([out["english"], out["hindi"]], keep_all=True) + [out["english"], out["hindi"]])[:2]
    lang = "english" if ENGLISH_ONLY else E("HINGLISH_OUTPUT", "both")  # both | english | hindi
    if lang in ("both", "english"): add_to_queue(out["english"], f"Your idea ({via}) - English")
    if lang in ("both", "hindi"):   add_to_queue(out["hindi"],   f"Your idea ({via}) - Hindi")

CHANGE_PROMPT = """{voice}
The reviewer did NOT like this post and asked for a better one:
"{old}"
Write ONE new, clearly better and different line on a similar idea, at the standard above,
in the same language as the original (English, or Hindi in Devanagari). Return ONLY the line."""

def change_line(old):
    new = clean_line(ai(CHANGE_PROMPT.format(voice=voice_now(), old=old)).strip().splitlines()[0])
    return (polish([new], keep_all=True) or [new])[0]

PROGRESS = {"busy": False, "step": "", "since": None}

def progress(step):
    PROGRESS["step"] = step; print("[samples]", step, flush=True)

def daily_run(n=None):
    if n: os.environ["_RUN_N"] = str(max(1, min(100, int(n))))
    if PROGRESS["busy"]: return notify("⏳ Already making samples, please wait.")
    PROGRESS.update(busy=True, since=dt.datetime.now(IST)); progress("starting")
    try:
        _daily_run()
    except Exception as e:
        print("daily_run error, using quote bank:", str(e)[:200], flush=True)
        made = sum(1 for x in load(QUEUE_FILE, {}).values()
                   if x.get("status") == "pending" and x.get("made_at", "") >= PROGRESS["since"].isoformat())
        if not OWN_VOICE:
            for q in from_bank(max(0, int(E("QUOTES_PER_DAY", "10")) - made)): add_to_queue(q, "Quote bank")
        else:
            notify("⏳ The AI writer was busy, so I made fewer cards. I'll try again in 30 minutes.")
            threading.Timer(1800, daily_run).start()
    finally:
        PROGRESS.update(busy=False, step="")

def _daily_run():
    """Makes QUOTES_PER_DAY samples (10-25). You approve the best ones; only
    DAILY_POST_LIMIT of them can go live each day."""
    target = max(1, min(100, int(os.environ.pop("_RUN_N", "") or E("QUOTES_PER_DAY", "10"))))
    seen = load(SEEN_FILE, [])
    made = 0
    notify(f"🌅 Good morning! Making {target} samples for today. "
            f"Tap ✅ on the best {post_limit()}, 🔄 to get a new version, ❌ to drop.")
    if not has_ai():
        for q in from_bank(target): add_to_queue(q, "Quote bank")
        return
    progress("adding hand-written quotes")
    for q in from_bank(min(target, int(E("BANK_PER_DAY", "0")))):
        add_to_queue(q, "Hand-written (proof-read)"); made += 1
    # of the rest: 40% from sir's videos, 60% AI's own ideas (counted on top of the hand-written ones)
    yt_target = made + round((target - made) * float(E("YOUTUBE_SHARE", "0.4")))
    videos = []
    if E("YOUTUBE_API_KEY") and yt_target > 0:
        progress("checking sir's YouTube channels")
        videos = [v for v in latest_videos() if v["id"] not in seen][:2]  # newest 2 new videos at most
    for i, v in enumerate(videos, 1):
        if made >= yt_target: break
        progress(f"video {i}/{len(videos)}: reading '{v['title'][:50]}'")
        text = transcript(v["id"])
        progress(f"video {i}/{len(videos)}: AI writing quotes")
        for q in write_quotes(v["title"], text, n=min(3, yt_target - made)):
            add_to_queue(q, f"YouTube: {v['title']} (youtu.be/{v['id']})"); made += 1
        seen.append(v["id"])
    save(SEEN_FILE, seen)
    if made < target:
        progress(f"AI writing {target - made} original ideas")
        try:
            for q in write_original(target - made):
                add_to_queue(q, "AI original idea"); made += 1
        except Exception as e:
            print("AI original ideas failed:", str(e)[:150], flush=True)
    if made < target and OWN_VOICE:   # this page has its own writer: never use the DSR quote bank
        notify(f"⏳ Made {made} of {target} cards - the AI writer was busy. I'll try again in 30 minutes.")
        threading.Timer(1800, daily_run, kwargs={"n": target - made}).start()
    elif made < target:  # not enough new videos: fill the rest from the quote bank
        progress("adding the rest from the quote bank")
        for q in from_bank(target - made): add_to_queue(q, "Quote bank"); made += 1

# ---------------------------------------------------------------- 3. Previews (Telegram + WhatsApp)
def send_preview(qid, text, path, source):
    m = load(QUEUE_FILE, {}).get(qid, {}).get("music")
    song = (f"\n🎵 Music: {m['title']} - {m['artist']}" + (f"\n▶️ Listen: {m['preview']}" if m.get("preview") else "")) if m else ""
    it = load(QUEUE_FILE, {}).get(qid, {})
    capt = f"\n\n✍️ Caption:\n{full_caption(it)}" if it.get("caption") else ""
    cap = f"New post for approval{(' - ' + E('PAGE_LABEL', '@' + PAGE)) if PAGE else ''}\n\n\"{text}\"{capt}\n{song}\n\nSource: {source}\nID: {qid}"
    if E("TELEGRAM_BOT_TOKEN"):
        kb = {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"ok:{qid}"},
                                   {"text": "🔄 Change", "callback_data": f"re:{qid}"},
                                   {"text": "❌ Reject", "callback_data": f"no:{qid}"}]]
              + [[{"text": "✍️ New caption", "callback_data": f"cp:{qid}"}]
                 + ([{"text": "🎵 Change music", "callback_data": f"mu:{qid}"},
                     {"text": "🔊 Listen", "callback_data": f"ls:{qid}"}] if m else [])]}
        for chat in CHAT_IDS():
          try:
            for attempt in range(4):
                with open(path, "rb") as f:
                    r = requests.post(f"{TG}/sendPhoto", data={"chat_id": chat, "caption": cap[:1000],
                                      "reply_markup": json.dumps(kb)}, files={"photo": f}).json()
                wait = (r.get("parameters") or {}).get("retry_after")
                if r.get("ok") or not wait: break
                time.sleep(int(wait) + 1)          # Telegram: too many messages, wait and retry
            time.sleep(1.1)                         # max ~1 photo per second keeps Telegram happy
            if not r.get("ok"): raise RuntimeError(r.get("description", r))
            print("telegram: sent card", qid, flush=True)
            if m and E("TG_SEND_SONG", "1") == "1":     # the song itself, under the card, so you can listen in Telegram
                try:
                    sf = Path(song_file({**m, "display_artist": m.get("artist", ""), "download_url": m.get("preview", "")})
                              if music_on() else _song_from_main(m))
                    with open(sf, "rb") as af:
                        requests.post(f"{TG}/sendAudio", data={"chat_id": chat, "title": m.get("title", "song"),
                                      "performer": m.get("artist", ""), "reply_to_message_id": r["result"]["message_id"]},
                                      files={"audio": (sf.stem + ".m4a", af, "audio/mp4")}, timeout=120)
                except Exception as e:
                    print("telegram: song not sent:", _hide(e)[:120], flush=True)
            with lock:
                q2 = load(QUEUE_FILE, {})
                if qid in q2:
                    q2[qid]["tg_msg"] = r["result"]["message_id"]
                    q2[qid]["tg_msgs"] = (q2[qid].get("tg_msgs", []) + [r["result"]["message_id"]])[-40:]
                    save(QUEUE_FILE, q2)
          except Exception as e:
            print("TELEGRAM SEND FAILED for card", qid, ":", _hide(e), flush=True)
    if E("WHATSAPP_TOKEN"):
        if wa_window_open():
            wa_send_image_with_buttons(qid, cap, path)
        else:  # WhatsApp rule: outside 24h we may only send an approved template
            with lock:
                held = load(HELD_FILE, []); held.append([qid, cap, str(path)]); save(HELD_FILE, held)
            wa_ping_template()

# ---- Daily post limit (change from Telegram with /limit 5) -----------------
SETTINGS_FILE = DATA / "settings.json"

def post_limit():
    return int(load(SETTINGS_FILE, {}).get("daily_post_limit") or E("DAILY_POST_LIMIT", "2"))

# ---- WhatsApp 24-hour rule ------------------------------------------------
# A business number can send normal messages only within 24h of YOUR last message.
# Outside that, it sends one approved template ("Samples ready - reply YES"),
# keeps the previews waiting, and delivers them the moment you reply anything.
HELD_FILE = DATA / "wa_held.json"
LAST_IN_FILE = DATA / "wa_last_in.json"
_ping_sent = {"day": None}

def wa_window_open():
    last = load(LAST_IN_FILE, {}).get("ts", 0)
    return time.time() - last < 23 * 3600  # 1h safety margin

def wa_ping_template():
    today = dt.datetime.now(IST).date()
    if _ping_sent["day"] == today: return
    _ping_sent["day"] = today
    requests.post(f"{GRAPH}/{E('WHATSAPP_PHONE_ID')}/messages", headers=wa_headers(), json={
        "messaging_product": "whatsapp", "to": E("WHATSAPP_TO"), "type": "template",
        "template": {"name": E("WA_TEMPLATE_NAME", "daily_samples_ready"),
                     "language": {"code": E("WA_TEMPLATE_LANG", "en")}}})

def wa_user_replied():
    save(LAST_IN_FILE, {"ts": time.time()})
    with lock:
        held = load(HELD_FILE, []); save(HELD_FILE, [])
    for qid, cap, path in held:
        wa_send_image_with_buttons(qid, cap, path)

def tg_text(msg):
    if not E("TELEGRAM_BOT_TOKEN"): return False, "no TELEGRAM_BOT_TOKEN"
    try:
        if PAGE and not msg.startswith("["): msg = f"[{E('PAGE_LABEL', '@' + PAGE)}] " + msg
        ok = []
        for chat in CHAT_IDS():
            r = requests.post(f"{TG}/sendMessage", data={"chat_id": chat, "text": msg}).json()
            ok.append(r)
        if not any(r.get("ok") for r in ok): raise RuntimeError(ok[0].get("description", ok[0]) if ok else "no TELEGRAM_CHAT_ID")
        return True, "sent"
    except Exception as e:
        err = _hide(e); print("TELEGRAM MESSAGE FAILED:", err, flush=True); return False, err

_song_results = {}

def tg_song_search(query):
    try:
        res = search_music(query)[:6]
    except Exception as e:
        return tg_text("Music search failed: " + _hide(e)[:200])
    if not res: return tg_text(f"No songs found for \"{query}\". Try another name or artist.")
    for a in res:
        i = str(a["audio_id"]); _song_results[i] = a
        listen = f"\n▶️ {a['download_url']}" if a.get("download_url") else ""
        kb = {"inline_keyboard": [[{"text": "⭐ Use this song", "callback_data": f"sf:{i}"}]]}
        for chat in CHAT_IDS():
            requests.post(f"{TG}/sendMessage", data={"chat_id": chat, "reply_markup": json.dumps(kb),
                          "text": f"🎵 {a.get('title','?')} - {a.get('display_artist','')}{listen}"})

def star_song(i):
    a = _song_results.get(i)
    if not a: return tg_text("Please search again (/song name) and tap ⭐.")
    fav, block, p = music_prefs()
    fav[i] = {"title": a.get("title", ""), "artist": a.get("display_artist", ""), "preview": a.get("download_url") or ""}
    if i in block: block.remove(i)
    save(MUSIC_PREFS, p)
    tg_text(f"⭐ Saved: {a.get('title','?')}. Only your ⭐ songs are used now ({len(fav)} in total). /mysongs to see them.")

# ---------------------------------------------------------------- captions
HASHTAGS = lambda: E("HASHTAGS", "#DSR #TeamDSR #DigrajSinghRajput #feed #Motivation")

CAPTION_PROMPT = """{voice}
TASK: Write the Instagram CAPTION for this quote post. The quote is already on the image:
"{quote}"
The caption goes one step deeper into the SAME thought, in Digraj sir's voice, talking to the student:
- ONE paragraph of 4 to 6 sentences (about 60-100 words).
- Simple to medium English that a Class 9 student understands at first reading. Perfect grammar and punctuation.
- Do not repeat the quote word for word. Explain the idea with a real student situation, then end with a
  calm, encouraging line about what to do or how to see it.
- No hashtags, no emojis, no quotation marks around the caption, no lists.
APPROVED EXAMPLES (this exact style and length, never copy them):
Quote: "Comparing your chapter 3 with someone else's chapter 20 is not fair to you."
Caption: Every student walks a different road. Some started earlier, some had more help, and some are simply in a different season of life. When you compare your beginning with someone else's middle, you only see what you lack, not how far you have come. Focus on your own pages. Read them carefully, write them honestly, and keep turning them every day. Your story is still being written, and it deserves your full attention.
Quote: "College will not change you. Your habits in college will."
Caption: Many students believe that a new place will turn them into a new person. A new college, a new city or a new hostel room can feel like a fresh start, but the place alone changes nothing. What changes you is what you do there every day: when you wake up, how you use your free hours and who you spend your time with. Build good habits early, and college can become the best chapter of your life.
Quote: "A bad result is information, not a verdict."
Caption: A low score can feel like the end of the world, but it is really a message. It tells you which chapters need more time, which mistakes keep repeating and where your preparation was weak. Read that message calmly, without blaming yourself. Fix one gap at a time, and then try again. The students who grow the most are not the ones who never fail, but the ones who learn something every time they do.
{caption_taste}
Return ONLY the caption text."""

if PAGE and (DATA / "caption.txt").exists():
    CAPTION_PROMPT = (DATA / "caption.txt").read_text(encoding="utf-8")

def caption_taste():
    _, _, t = taste()
    liked, disliked = t.get("cap_liked", []), t.get("cap_disliked", [])
    out = ""
    if liked: out += "\nCAPTIONS THE FOUNDER APPROVED (match this quality):\n" + "\n".join(f"- {x}" for x in liked[-5:])
    if disliked: out += ("\nCAPTIONS THE FOUNDER REJECTED (never write like these - avoid their wording, tone "
                         "and ideas):\n" + "\n".join(f"- {x}" for x in disliked[-10:]))
    return out

def remember_caption(kind, text):
    if not text: return
    with lock:
        _, _, t = taste()
        key = "cap_liked" if kind == "liked" else "cap_disliked"
        lst = t.setdefault(key, [])
        if text not in lst: lst.append(text)
        t[key] = lst[-60:]
        save(TASTE_FILE, t)

def caption_too_close_to_rejected(c):
    import difflib
    n = _norm(c)
    return any(difflib.SequenceMatcher(None, n, _norm(d)).ratio() > 0.7 for d in taste()[2].get("cap_disliked", []))

FALLBACK_CAPTIONS = [
    "Read it once more, slowly. Then do the one thing you have been postponing since morning.",
    "Most students already know this. Very few act on it today. Be one of the few.",
    "Save this for the day you feel like giving up. You will need it.",
    "Send this to the friend who is studying with you for the same dream.",
]

def write_caption(quote):
    if has_ai():
        try:
            c = ""
            for attempt in range(2):   # try again once if it resembles a caption you rejected
                c = ai(CAPTION_PROMPT.format(voice=voice_now(), quote=quote, caption_taste=caption_taste()),
                       max_tokens=600, strong=True).strip()
                if not caption_too_close_to_rejected(c): break
            c = c.strip('"').replace("#", "").strip()
            fixed = polish([c], keep_all=True)
            c = (fixed[0] if fixed else c).strip()
            if 20 <= len(c) <= 900 and "{" not in c: return c
        except Exception as e:
            print("caption failed, using a ready one:", str(e)[:120], flush=True)
    return FALLBACK_CAPTIONS[sum(map(ord, quote)) % len(FALLBACK_CAPTIONS)]

def full_caption(item):
    c = (item.get("caption") or "").strip()
    if len(c) < 20: c = write_caption(item.get("text", ""))      # never post with only hashtags
    return f"{c}\n\n{HASHTAGS()}".strip()

def attach_caption(qid, text):
    c = write_caption(text)
    with lock:
        q = load(QUEUE_FILE, {}); q[qid]["caption"] = c; save(QUEUE_FILE, q)
    return c

def send_song(qid, note=""):
    """Sends the card's song as an audio file on Telegram (works for waiting AND approved cards)."""
    v = load(QUEUE_FILE, {}).get(qid) or {}
    m = v.get("music")
    if not m: return tg_text("This card has no song yet. Reply to it with: gaana badlo")
    try:
        sf = Path(song_file({**m, "display_artist": m.get("artist", ""), "download_url": m.get("preview", "")})
                  if music_on() else _song_from_main(m))
    except Exception as e:
        return tg_text(f"⚠️ Couldn't get the song '{m.get('title', '?')}' right now ({_hide(e)[:80]}). Try: gaana badlo")
    cap = (note + "\n" if note else "") + f"🎵 {m.get('title', '?')} - {m.get('artist', '')}\n\"{v.get('text', '')[:120]}\""
    for chat in CHAT_IDS():
        try:
            with open(sf, "rb") as af:
                requests.post(f"{TG}/sendAudio", data={"chat_id": chat, "caption": cap[:1000], "title": m.get("title", "song"),
                              "performer": m.get("artist", "")}, files={"audio": (sf.stem + ".m4a", af, "audio/mp4")},
                              timeout=120)
        except Exception as e:
            print("telegram: song not sent:", _hide(e)[:120], flush=True)

def resend_one(qid):
    v = load(QUEUE_FILE, {}).get(qid)
    if v and v.get("status") == "pending":
        wa = os.environ.pop("WHATSAPP_TOKEN", None)
        try: send_preview(qid, v["text"], v["image"], v.get("source", ""))
        finally:
            if wa is not None: os.environ["WHATSAPP_TOKEN"] = wa

def resend_pending_to_telegram():
    n = 0
    for k, v in load(QUEUE_FILE, {}).items():
        if v.get("status") == "pending":
            wa = os.environ.pop("WHATSAPP_TOKEN", None)
            try: send_preview(k, v["text"], v["image"], v.get("source", ""))
            finally:
                if wa is not None: os.environ["WHATSAPP_TOKEN"] = wa
            n += 1
    return n

def wa_headers():
    return {"Authorization": f"Bearer {E('WHATSAPP_TOKEN')}"}

def wa_send_image_with_buttons(qid, cap, path):
    with open(path, "rb") as f:
        media = requests.post(f"{GRAPH}/{E('WHATSAPP_PHONE_ID')}/media", headers=wa_headers(),
                              data={"messaging_product": "whatsapp", "type": "image/jpeg"},
                              files={"file": (Path(path).name, f, "image/jpeg")}).json()
    requests.post(f"{GRAPH}/{E('WHATSAPP_PHONE_ID')}/messages", headers=wa_headers(), json={
        "messaging_product": "whatsapp", "to": E("WHATSAPP_TO"), "type": "interactive",
        "interactive": {"type": "button",
                        "header": {"type": "image", "image": {"id": media.get("id")}},
                        "body": {"text": cap[:1024]},
                        "action": {"buttons": [
                            {"type": "reply", "reply": {"id": f"ok:{qid}", "title": "Approve & Post"}},
                            {"type": "reply", "reply": {"id": f"re:{qid}", "title": "Change"}},
                            {"type": "reply", "reply": {"id": f"no:{qid}", "title": "Reject"}}]}}})

def wa_text(msg):
    if E("WHATSAPP_TOKEN") and wa_window_open():
        requests.post(f"{GRAPH}/{E('WHATSAPP_PHONE_ID')}/messages", headers=wa_headers(), json={
            "messaging_product": "whatsapp", "to": E("WHATSAPP_TO"), "type": "text", "text": {"body": msg}})

def notify(msg):
    tg_text(msg); wa_text(msg)

# ---------------------------------------------------------------- 4. Approve -> Instagram
def public_url(path):
    """Instagram needs a public image URL. Uses imgbb if IMGBB_API_KEY is set,
    otherwise catbox.moe (free, no key needed)."""
    import base64
    if E("IMGBB_API_KEY"):
        try:
            with open(path, "rb") as f:
                r = requests.post("https://api.imgbb.com/1/upload", data={
                    "key": E("IMGBB_API_KEY"), "image": base64.b64encode(f.read())}, timeout=60).json()
            return r["data"]["url"]
        except Exception as e:
            print("imgbb failed, trying catbox:", e)
    with open(path, "rb") as f:
        r = requests.post("https://catbox.moe/user/api.php", data={"reqtype": "fileupload"},
                          files={"fileToUpload": (Path(path).name, f, "image/jpeg")}, timeout=60)
    url = r.text.strip()
    if not url.startswith("https://"): raise RuntimeError(f"Image upload failed: {url[:200]}")
    return url

def post_to_instagram(path, caption):
    ig, tok = E("IG_USER_ID"), E("IG_ACCESS_TOKEN")
    GRAPH = f"https://{E('IG_API_HOST', 'graph.facebook.com')}/v21.0"  # Unified login (system-user token)
    c = requests.post(f"{GRAPH}/{ig}/media", data={"image_url": public_url(path),
                      "caption": caption, "access_token": tok}).json()
    if "id" not in c: raise RuntimeError(c)
    for _ in range(10):  # wait until container is ready
        s = requests.get(f"{GRAPH}/{c['id']}", params={"fields": "status_code", "access_token": tok}).json()
        if s.get("status_code") == "FINISHED": break
        time.sleep(3)
    p = requests.post(f"{GRAPH}/{ig}/media_publish", data={"creation_id": c["id"], "access_token": tok}).json()
    if "id" not in p: raise RuntimeError(p)
    return p["id"]

# ---------------------------------------------------------------- Reels with music
# Instagram only allows music on Reels, and only with a "Facebook Login" token (IG_MUSIC_TOKEN).
# The card becomes an 8-second Reel (the still card + a track from Instagram's music library).
MUSIC_USED = DATA / "music_used.json"
GV = lambda: E("GRAPH_VERSION", "v25.0")

def music_on():
    return bool(E("IG_MUSIC_TOKEN"))

def music_token_info():
    """When does the music token expire? Returns (ok, days_left or None, message)."""
    tok = E("IG_MUSIC_TOKEN")
    if not tok: return False, None, "no IG_MUSIC_TOKEN"
    r = requests.get(f"https://graph.facebook.com/{GV()}/debug_token",
                     params={"input_token": tok, "access_token": tok}).json()
    d = r.get("data", {})
    if "error" in r or not d.get("is_valid", False):
        msg = (d.get("error", {}) or r.get("error", {})).get("message", "token not valid")
        return False, 0, msg
    exp = d.get("expires_at") or d.get("data_access_expires_at") or 0
    if not exp: return True, None, "never expires"
    days = (exp - time.time()) / 86400
    when = dt.datetime.fromtimestamp(exp, IST).strftime("%d %b %Y, %I:%M %p")
    return True, days, f"valid until {when} ({days:.0f} days left)"

def token_watch():
    """Daily: warn on Telegram if the music token is expired or expires within 7 days."""
    while True:
        try:
            if music_on():
                ok, days, msg = music_token_info()
                if not ok:
                    notify("⚠️ Music token has EXPIRED - posts go out WITHOUT music. Make a new one: Graph API "
                           "Explorer → Generate Access Token → ⓘ → Open in Access Token Tool → Extend Access Token.")
                elif days is not None and days < 7:
                    notify(f"⏰ Music token runs out in {days:.0f} days. Make a new 60-day one soon "
                           "(Graph API Explorer → Generate → Extend).")
        except Exception as e:
            print("token check failed:", _hide(e), flush=True)
        time.sleep(24 * 3600)

def make_reel_video(img_path, audio_path=None):
    """The still card as a Reel. With audio_path, the song is MIXED INTO the video (soft fade in/out),
    so the sound is part of the post itself and cannot go missing."""
    import subprocess, imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    out = Path(img_path).with_suffix(".mp4")
    secs = float(E("REEL_SECONDS", "8"))
    vf = "scale=1080:1350,pad=1080:1920:0:285:black,format=yuv420p"
    if audio_path:
        start = E("MUSIC_START", "0")   # seconds into the song where the Reel's music starts
        af = (f"apad,afade=t=in:st=0:d=0.6,afade=t=out:st={max(0.0, secs - 1.2)}:d=1.2,"
              f"volume={E('MUSIC_VOLUME', '1.0')}")
        cmd = [ff, "-y", "-loop", "1", "-i", str(img_path), "-ss", start, "-i", str(audio_path),
               "-t", str(secs), "-vf", vf, "-af", af, "-map", "0:v", "-map", "1:a",
               "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(out)]
    else:
        cmd = [ff, "-y", "-loop", "1", "-i", str(img_path), "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
               "-t", str(secs), "-vf", vf,
               "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
               "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(out)]
    flags = 0x08000000 if os.name == "nt" else 0   # no pop-up window on Windows
    subprocess.run(cmd, check=True, capture_output=True, timeout=180, creationflags=flags)
    return out

# Only calm, motivational music. Never dance/party/romantic tracks.
MUSIC_GOOD_WORDS = ["piano", "inspir", "motivat", "hope", "rise", "dream", "journey", "cinematic", "epic",
                    "emotional", "uplift", "ambient", "calm", "strings", "orchestra", "believe", "light",
                    "horizon", "dawn", "sunrise", "focus", "soul", "memories", "reflection", "heart",
                    "story", "legacy", "pursuit", "triumph", "courage", "peace", "still", "path"]
MUSIC_INSTRUMENT_WORDS = ["instrumental", "piano", "orchestra", "orchestral", "strings", "violin", "cello",
                          "cinematic", "score", "soundtrack", "ambient", "acoustic", "symphony", "keys",
                          "guitar", "flute", "epic", "inspirational", "motivational"]
MUSIC_BAD_WORDS = ["live", "concert", "tour", "mix", "feat", "ft.", "vocal", "lyrics", "edit", "anthem",
                   "dance", "party", "club", "dj", "remix", "bass", "drop", "phonk", "trap", "twerk",
                   "knockout", "funk", "disco", "reggaeton", "edm", "rave", "booty", "sexy", "kiss",
                   "love you", "baby", "girl", "boy", "drunk", "shots", "night out", "hip hop", "rap",
                   "banger", "wild", "crazy", "boom", "beat drop", "techno", "house", "salsa", "bhangra"]

def music_score(a):
    t = f"{a.get('title', '')} {a.get('display_artist', '')}".lower()
    if any(w in t for w in MUSIC_BAD_WORDS): return -100
    fav, block, p = music_prefs()
    if str(a.get("audio_id")) in block: return -100
    liked_artists = {x.get("artist", "").lower() for x in p.get("liked", [])} | {v.get("artist", "").lower() for v in fav.values()}
    bonus = 6 if a.get("display_artist", "").lower() in liked_artists - {""} else 0
    verdict = load(MUSIC_JUDGED, {}).get(str(a.get("audio_id")))
    if verdict is False: return -100                     # the AI music judge said: not a motivating instrumental
    return (3 * sum(w in t for w in MUSIC_GOOD_WORDS) + 5 * sum(w in t for w in MUSIC_INSTRUMENT_WORDS)
            + 2 * a.get("_hits", 1) + bonus + (8 if verdict else 0))

def music_candidates():
    tok, ig, found = E("IG_MUSIC_TOKEN"), E("IG_USER_ID"), {}
    old = "motivational,inspiring piano,cinematic,emotional,uplifting"
    if E("MUSIC_SEARCH", "") == old: os.environ.pop("MUSIC_SEARCH")   # old setting picked dance songs
    queries = [x.strip() for x in E("MUSIC_SEARCH",
               "motivational instrumental,inspirational piano instrumental,cinematic instrumental,"
               "emotional piano,epic orchestral,inspiring strings,uplifting orchestral,motivational piano,"
               "soundtrack instrumental,acoustic instrumental").split(",") if x.strip()]
    old2 = ("motivational piano,inspirational,emotional piano,cinematic piano,hopeful,uplifting piano,"
            "epic cinematic,ambient piano,motivational,inspiring strings")
    if E("MUSIC_SEARCH", "") == old2: queries = [x.strip() for x in (
        "motivational instrumental,inspirational piano instrumental,cinematic instrumental,emotional piano,"
        "epic orchestral,inspiring strings,uplifting orchestral,motivational piano,soundtrack instrumental,"
        "acoustic instrumental").split(",")]
    for qy in queries:                                 # no "trending" list: that is mostly dance music
        r = requests.get(f"https://graph.facebook.com/{GV()}/ig_audio", params={
            "audio_type": "music", "user_id": ig, "access_token": tok, "search_query": qy}).json()
        if "error" in r: raise RuntimeError(r["error"].get("message", r))
        for a in r.get("audio", r.get("data", [])):
            if not a.get("audio_id"): continue
            k = str(a["audio_id"])
            if k in found: found[k]["_hits"] += 1          # found by several calm searches = better fit
            else: found[k] = {**a, "_query": qy, "_hits": 1}
    judge_music(list(found.values()))
    good = [a for a in found.values() if music_score(a) > 0]
    return sorted(good, key=music_score, reverse=True)

MUSIC_JUDGED = HERE / "music_judged.json"   # {audio_id: true (approved) / false (rejected)}

MUSIC_JUDGE_PROMPT = """You are the music supervisor for a serious motivational Instagram page for students
(founder & CEO quotes). Approve ONLY tracks that are very likely INSTRUMENTAL and MOTIVATING:
piano, strings, orchestral, cinematic film-score style, soft acoustic, inspiring ambient.
REJECT anything that is likely: DJ / EDM / dance / club / remix / trap / phonk / bass, a live or concert
recording, pop or rap songs with vocals, romantic or party songs, comedy, childish or cartoon-like,
jingles, or anything you are unsure about. When in doubt, reject.
Tracks:
{menu}
Reply ONLY with a JSON list of the numbers you APPROVE, e.g. [2, 5, 9]. Reply [] if none."""

def judge_music(tracks):
    """AI music judge: approves only motivating instrumentals. Each song is judged once and remembered."""
    if not has_ai(): return
    judged = load(MUSIC_JUDGED, {})
    new = [a for a in tracks if str(a["audio_id"]) not in judged]
    for i in range(0, len(new), 30):
        batch = new[i:i + 30]
        menu = "\n".join(f"{n}. {a.get('title','?')} - {a.get('display_artist','')}" for n, a in enumerate(batch, 1))
        try:
            raw = ai(MUSIC_JUDGE_PROMPT.format(menu=menu), max_tokens=400, strong=True)
            ok = {int(x) for x in json.loads(raw[raw.find("["): raw.rfind("]") + 1] or "[]") if str(x).isdigit()}
        except Exception as e:
            print("music judge failed (will try again later):", str(e)[:120], flush=True); return
        for n, a in enumerate(batch, 1):
            judged[str(a["audio_id"])] = n in ok
        print(f"music judge: approved {len(ok)} of {len(batch)} songs", flush=True)
    save(MUSIC_JUDGED, judged)

MUSIC_PICK_PROMPT = """Pick the best background music for this Instagram quote post for students.
Quote: "{quote}"
This is a serious, motivational page for students. The music must be a MOTIVATING INSTRUMENTAL - piano,
strings, orchestral or cinematic film-score style. NEVER choose DJ, EDM, concert/live, vocal pop, dance, party, club, romantic, rap,
comedy or high-energy beat songs. Tracks:
{menu}
Reply with ONLY the number of the best track. If none of them is calm and motivational, reply 0."""

_music_cache = {"t": 0, "list": []}
MUSIC_PREFS = HERE / "music_prefs.json"   # {"fav": {id: {title, artist}}, "block": [ids]}

def music_taste_note():
    fav, block, p = music_prefs()
    liked = [f"{x.get('title','')} - {x.get('artist','')}" for x in p.get("liked", [])[-10:]]
    liked += [f"{v.get('title','')} - {v.get('artist','')}" for v in list(fav.values())[-10:]]
    return ("\nSongs the founder approved before (choose the closest in mood and style): " + "; ".join(liked)) if liked else ""

def remember_song(kind, m):
    """🎵 Change music = never use that song again. Posted songs guide the next choices."""
    fav, block, p = music_prefs()
    i = str(m.get("audio_id", ""))
    if not i: return
    if i.startswith("file:"): return   # your own songs are never banned by "Change music"
    if kind == "disliked":
        fav.pop(i, None)
        if i not in block: block.append(i)
    else:
        liked = p.setdefault("liked", [])
        if not any(x.get("audio_id") == i for x in liked):
            liked.append({"audio_id": i, "title": m.get("title", ""), "artist": m.get("artist", m.get("display_artist", ""))})
        p["liked"] = liked[-30:]
    save(MUSIC_PREFS, p)

def music_prefs():
    p = load(MUSIC_PREFS, {})
    return p.setdefault("fav", {}), p.setdefault("block", []), p

MY_MUSIC = HERE / "my_music"            # your own songs (sent on Telegram or uploaded in the portal)
AUDIO_EXT = (".mp3", ".m4a", ".aac", ".wav", ".ogg", ".opus", ".flac", ".mp4")

def my_songs():
    MY_MUSIC.mkdir(exist_ok=True)
    block = set(music_prefs()[1])
    return sorted([f for f in MY_MUSIC.iterdir() if f.suffix.lower() in AUDIO_EXT and f"file:{f.name}" not in block],
                  key=lambda f: f.name.lower())

def add_my_song(name, data):
    MY_MUSIC.mkdir(exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in " ._-" else "_" for ch in name).strip() or "song.mp3"
    if not safe.lower().endswith(AUDIO_EXT): safe += ".mp3"
    (MY_MUSIC / safe).write_bytes(data)
    return safe

def pick_my_song(avoid=None):
    """Your own songs first: least recently used, never the one you just changed away from."""
    songs = my_songs()
    if not songs: return None
    used = load(MUSIC_USED, [])
    ids = [f"file:{f.name}" for f in songs]
    choice = sorted([i for i in ids if i != str(avoid)] or ids,
                    key=lambda i: (used[::-1].index(i) * -1) if i in used else -10**9)[0]
    save(MUSIC_USED, (used + [choice])[-200:])
    name = choice[5:]
    return {"audio_id": choice, "title": Path(name).stem, "display_artist": "My music",
            "local": str(MY_MUSIC / name)}

def all_my_songs():
    """EVERY song you chose: your files + your saved Instagram songs + your ⭐ songs - one list."""
    fav, block, _ = music_prefs()
    songs = [{"audio_id": f"file:{f.name}", "title": f.stem, "display_artist": "My music", "local": str(f)}
             for f in my_songs()]
    songs += [{"audio_id": i, "title": v.get("title", "?"), "display_artist": v.get("artist", ""),
               "download_url": v.get("preview", "")} for i, v in fav.items() if i not in block]
    if len(songs) < int(E("MIN_SONGS", "8")):      # too few to rotate: add calm instrumentals the AI judge approved
        have = {x["audio_id"] for x in songs}
        songs += [x for x in extra_songs() if x["audio_id"] not in have and x["audio_id"] not in block]
    return songs

EXTRA_SONGS = HERE / "music_extra.json"     # shared by both channels
SONG_CACHE = HERE / "song_cache"             # downloaded songs, shared by both channels

def extra_songs():
    """Up to 15 motivating instrumentals (AI-checked: no DJ/party/concert), refreshed once a day."""
    d = load(EXTRA_SONGS, {})
    if (time.time() - d.get("t", 0) > 86400 or not d.get("list")) and music_on() and time.time() - d.get("tried", 0) > 3600:
        d["tried"] = time.time(); save(EXTRA_SONGS, d)
        try:
            good = music_candidates()[:15]
            d = {"t": time.time(), "tried": time.time(), "list": [
                {"audio_id": str(a["audio_id"]), "title": a.get("title", "?"), "display_artist": a.get("display_artist", ""),
                 "download_url": a.get("download_url", "")} for a in good]}
            save(EXTRA_SONGS, d)
        except Exception as e:
            print("extra songs failed:", _hide(e)[:120], flush=True)
    return d.get("list", [])

def pick_music(quote, avoid=None):
    pool = all_my_songs()
    if pool:   # use ALL your songs, one after another: every song gets a turn before any repeats
        used = load(MUSIC_USED, [])
        ids = [x["audio_id"] for x in pool]
        choices = [i for i in ids if i != str(avoid)] or ids
        last_used = {u: k for k, u in enumerate(used)}            # position of each song's latest use
        pick = min(choices, key=lambda i: last_used.get(i, -1))    # never used first, then least recently used
        save(MUSIC_USED, (used + [pick])[-500:])
        return next(x for x in pool if x["audio_id"] == pick)
    fav, block, _ = music_prefs()
    if not fav and E("MUSIC_AUTO", "1") != "1":
        return None   # you haven't starred any songs yet: don't guess (set MUSIC_AUTO=1 to let it guess)
    if time.time() - _music_cache["t"] > 1800 or not _music_cache["list"]:
        _music_cache.update(t=time.time(), list=music_candidates())
    if len(fav) >= 1:   # you chose songs: use ONLY your ⭐ songs, least recently used first
        used = load(MUSIC_USED, [])
        ids = [i for i in fav if i != str(avoid)] or list(fav)
        ids.sort(key=lambda i: used[::-1].index(i) if i in used else 10**6, reverse=True)
        pick = ids[0]
        save(MUSIC_USED, (used + [pick])[-200:])
        return {"audio_id": pick, "title": fav[pick].get("title", "?"), "display_artist": fav[pick].get("artist", ""),
                "download_url": fav[pick].get("preview", "")}
    cands = [c for c in _music_cache["list"] if str(c["audio_id"]) != str(avoid) and str(c["audio_id"]) not in block]
    cands = [c for c in cands if c.get("download_url")] or cands   # we need the file to mix it into the video
    judged = load(MUSIC_JUDGED, {})
    approved = [c for c in cands if judged.get(str(c["audio_id"])) is True]
    if approved:
        cands = approved
    else:   # AI judge not available: only songs whose name clearly says instrumental/piano/orchestra...
        cands = [c for c in cands if any(w in f"{c.get('title','')} {c.get('display_artist','')}".lower()
                                         for w in MUSIC_INSTRUMENT_WORDS)]
    used = load(MUSIC_USED, [])
    fresh = [c for c in cands if str(c["audio_id"]) not in used[-40:]] or cands
    if not fresh: return None
    choice = fresh[0]   # already sorted: best calm/motivational match first
    if has_ai() and len(fresh) > 1:
        menu = "\n".join(f"{i}. {c.get('title','?')} - {c.get('display_artist','')} (found via: {c['_query']})"
                         for i, c in enumerate(fresh[:20], 1))
        try:
            num = int("".join(ch for ch in ai(MUSIC_PICK_PROMPT.format(quote=quote, menu=menu) + music_taste_note())[:4] if ch.isdigit()))
            if num == 0:   # AI says none fits: only keep a track whose name is clearly calm/motivational
                if music_score(choice) < 5: return None
            choice = fresh[:20][num - 1]
        except Exception as e:
            print("music pick by AI failed, using first:", str(e)[:100], flush=True)
    save(MUSIC_USED, (used + [str(choice["audio_id"])])[-200:])
    return choice

def _song_from_main(m):
    """A channel without its own music key gets the song file through the main channel."""
    SONG_CACHE.mkdir(exist_ok=True)
    f = SONG_CACHE / f"{re.sub(r'[^0-9A-Za-z_.-]', '', str(m.get('audio_id')))}.m4a"
    if f.exists() and f.stat().st_size > 20000: return f
    r = requests.get(f"http://127.0.0.1:{main_port()}/song/{m.get('audio_id')}",
                     params={"t": m.get("title", ""), "a": m.get("artist", ""), "u": m.get("preview", "")}, timeout=120)
    if r.status_code != 200: raise RuntimeError(r.text[:80])
    f.write_bytes(r.content); return f

def song_src(m):
    """Portal player address for a card's song (own files play directly; Instagram songs via /song/...)."""
    if str(m.get("audio_id", "")).startswith("file:") or str(m.get("preview", "")).startswith("/mymusic/"):
        return m.get("preview") or "/mymusic/" + str(m["audio_id"])[5:]
    from urllib.parse import urlencode
    return f"/song/{m.get('audio_id')}?" + urlencode({"t": m.get("title", ""), "a": m.get("artist", ""), "u": m.get("preview", "")})

def song_file(music):
    """Download the chosen song. Instagram's links expire, so if the saved one fails, fetch a fresh one."""
    if music.get("local") or str(music.get("audio_id", "")).startswith("file:"):
        f = Path(music.get("local") or MY_MUSIC / str(music["audio_id"])[5:])
        if f.exists(): return f
        raise RuntimeError(f"your song file is missing: {f.name}")
    out = OUT / f"song_{music['audio_id']}.m4a"
    if out.exists() and out.stat().st_size > 20000: return out
    urls = [music.get("download_url") or music.get("preview") or ""]
    try:   # fresh link from Instagram for the same song
        for a in search_music(f"{music.get('title','')} {music.get('display_artist', music.get('artist',''))}".strip()):
            if str(a.get("audio_id")) == str(music["audio_id"]) and a.get("download_url"): urls.append(a["download_url"])
    except Exception as e:
        print("song link refresh failed:", _hide(e), flush=True)
    for u in [x for x in urls if x]:
        try:
            r = requests.get(u, timeout=90)
            if r.status_code == 200 and len(r.content) > 20000:
                out.write_bytes(r.content); return out
        except Exception as e:
            print("song download failed:", _hide(e), flush=True)
    raise RuntimeError(f"could not download the song '{music.get('title','?')}'")

def post_reel(img_path, caption, quote, chosen=None, publish_it=True, step=lambda m: None):
    tok, ig, G = E("IG_MUSIC_TOKEN"), E("IG_USER_ID"), f"https://graph.facebook.com/{GV()}"
    step("1/5 choosing the song")
    music = chosen or pick_music(quote)
    if not music: raise RuntimeError("step 1: no approved instrumental song available")
    step(f"     song: {music.get('title','?')} - {music.get('display_artist', music.get('artist',''))}")
    step("2/5 downloading the song and mixing it into the 8-second video")
    try:
        vid = make_reel_video(img_path, song_file(music))
    except Exception as e:
        raise RuntimeError(f"step 2 (song + video) failed: {_hide(e)}")
    step("3/5 asking Instagram to create the Reel")
    # The song is already inside the video. (Instagram ignored the API's music option, showing "Original audio".)
    data = {"media_type": "REELS", "upload_type": "resumable", "caption": caption, "share_to_feed": "true",
            "access_token": tok}
    c = requests.post(f"{G}/{ig}/media", data=data).json()
    if "id" not in c: raise RuntimeError("step 3 (create Reel) refused by Instagram: " + str(c.get("error", {}).get("message", c)))
    step("4/5 uploading the video")
    up_url = c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{GV()}/{c['id']}"
    with open(vid, "rb") as f:
        u = requests.post(up_url, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                           "file_size": str(vid.stat().st_size)}, data=f, timeout=300)
    if u.status_code >= 400:
        # Instagram sometimes refuses the direct upload ("ProcessingFailedError"): give it a public link instead
        step("     direct upload refused - trying again with a video link")
        try:
            with open(vid, "rb") as f:
                link = requests.post("https://catbox.moe/user/api.php", data={"reqtype": "fileupload"},
                                     files={"fileToUpload": (vid.name, f, "video/mp4")}, timeout=120).text.strip()
            if not link.startswith("https://"): raise RuntimeError(link[:120])
            c = requests.post(f"{G}/{ig}/media", data={"media_type": "REELS", "video_url": link, "caption": caption,
                                                        "share_to_feed": "true", "access_token": tok}).json()
            if "id" not in c: raise RuntimeError(str(c.get("error", {}).get("message", c)))
        except Exception as e:
            raise RuntimeError(f"step 4 (video upload) failed: {u.text[:150]} / link upload: {_hide(e)[:120]}")
    step("5/5 waiting for Instagram to process it (up to 5 min)")
    for _ in range(60):  # wait up to ~5 minutes for Instagram to process the video
        st = requests.get(f"{G}/{c['id']}", params={"fields": "status_code,status", "access_token": tok}).json()
        if st.get("status_code") == "FINISHED": break
        if st.get("status_code") == "ERROR": raise RuntimeError(f"step 5: Instagram could not process the video: {st.get('status')}")
        if "error" in st: raise RuntimeError("step 5: " + str(st["error"].get("message", st)))
        time.sleep(5)
    else:
        raise RuntimeError("step 5: Instagram did not finish processing in 5 minutes")
    if not publish_it:
        return None, music
    p = requests.post(f"{G}/{ig}/media_publish", data={"creation_id": c["id"], "access_token": tok}).json()
    if "id" not in p: raise RuntimeError(p.get("error", {}).get("message", p))
    return p["id"], music

def publish(item, caption):
    """Reel with music if the music token is set; otherwise (or if that fails) a normal photo post."""
    if PAGE:
        _main = dotenv_values(HERE / ".env") if (HERE / ".env").exists() else {}
        if not E("IG_USER_ID") or E("IG_USER_ID") == _main.get("IG_USER_ID"):
            raise RuntimeError("this page's own Instagram account isn't set - not posting (it would go to the wrong page)")
    if music_on():
        try:
            ch = item.get("music")
            fav, _, _ = music_prefs()
            if ch and fav and str(ch.get("audio_id")) not in fav and not str(ch.get("audio_id")).startswith("file:"):
                ch = None   # use one of YOUR ⭐ songs instead (your own song files are always fine)
            chosen = {"audio_id": ch["audio_id"], "title": ch["title"], "display_artist": ch["artist"],
                      "download_url": ch.get("preview", "")} if ch else None
            if chosen and str(chosen["audio_id"]).startswith("file:"):
                chosen["local"] = str(MY_MUSIC / chosen["audio_id"][5:]); chosen["download_url"] = ""
            pid, m = post_reel(item["image"], caption, item["text"], chosen)
            return pid, f"as a Reel with music 🎵 {m.get('title', '?')} - {m.get('display_artist', '')}"
        except Exception as e:
            err = _hide(e); print("REEL FAILED, posting as photo:", err, flush=True)
            notify(f"⚠️ Music Reel failed ({err[:150]}). Posting as a photo instead.")
    return post_to_instagram(item["image"], caption), "as a photo"

def handle_decision(data, who):
    action, qid = data.split(":", 1)
    with lock:
        q = load(QUEUE_FILE, {})
        item = q.get(qid)
        if not item or item["status"] not in ("pending", "scheduled") or (
                item["status"] == "scheduled" and action not in ("now", "unq", "mu", "ls")):
            return notify(f"{qid}: already handled or not found.")
        if action == "unq":   # take it out of the queue, back to waiting
            item["status"] = "pending"; save(QUEUE_FILE, q)
            return notify(f"↩️ {qid} removed from the schedule. It is waiting again.")
        if action == "cp":
            remember_caption("disliked", item.get("caption", ""))
            threading.Thread(target=lambda: (attach_caption(qid, item["text"]), resend_one(qid))).start()
            return
        if action == "ls":   # 🔊 send this card's song on Telegram
            threading.Thread(target=send_song, args=(qid,)).start(); return
        if action == "mu":
            cur = (item.get("music") or {}).get("audio_id")
            if item.get("music"): remember_song("disliked", item["music"])
            sched = item["status"] == "scheduled"
            threading.Thread(target=lambda: (attach_music(qid, item["text"], avoid=cur),
                                             send_song(qid, "🎵 New song for this approved post:") if sched
                                             else resend_one(qid))).start()
            return
        if action == "ok":   # ✅ Approve = add to the posting queue
            item["status"] = "scheduled"; item["sched_order"] = time.time(); save(QUEUE_FILE, q)
            if item.get("caption"): remember_caption("liked", item["caption"])
            song = give_unique_song(qid)
            when = next((w for k2, w in plan() if k2 == qid), None)
            return notify(f"📅 Approved ({who}). It will post {when or 'soon'}"
                          + (f" with 🎵 {song['title']}" if song else "") + ". "
                          f"Queue: {sum(1 for x in q.values() if x.get('status') == 'scheduled')} card(s).")
        if action == "now": action = "ok"   # 🚀 Post now = the old immediate posting
        if action == "ok" and music_on() and not music_prefs()[0] and E("MUSIC_AUTO", "1") != "1":
            return notify("🎵 Choose your music first: open the 🎵 music library in the portal (or send /song piano), "
                          "tap ⭐ on songs you like, then tap ✅ Post again. The card is still waiting.")
        if action == "ok":
            today = dt.datetime.now(IST).date().isoformat()
            done = sum(1 for x in q.values() if x.get("posted_on") == today)
            limit = posts_for(dt.datetime.now(IST).date())
            if done >= limit and not item.get("_force"):
                return notify(f"⏸️ Already posted {done} today (today's number is {limit}). "
                              f"Raise it with /today {done + 1}, or approve it and it will post on the next free day.")
        item["status"] = {"ok": "approved", "no": "rejected", "re": "changed"}[action]
        save(QUEUE_FILE, q)
    if action in ("no", "re"):
        remember("disliked", item["text"])
    if action == "no":
        return notify(f"❌ Rejected {qid} ({who}). Not posted. I'll avoid lines like it.")
    if action == "re":
        if has_ai():
            try:
                new = change_line(item["text"])
            except Exception as e:
                print("change failed:", e, flush=True)
                got = from_bank(1, "hindi" if is_hindi(item["text"]) else "english")
                if not got: return notify("⏳ AI is busy. Tap 🔄 again in a few minutes.")
                new = got[0]
        else:
            got = from_bank(1, "hindi" if is_hindi(item["text"]) else "english")
            if not got: return notify("📚 No more quotes in the bank for a new version.")
            new = got[0]
        add_to_queue(new, f"New version of {qid} ({who})")
        return
    try:
        caption = full_caption(item) if item.get("caption") else (item["text"] + "\n\n" + HASHTAGS())
        pid, how = publish(item, caption.strip())
        with lock:
            q = load(QUEUE_FILE, {}); q[qid]["status"] = "posted"; q[qid]["ig_media_id"] = pid
            m = q[qid].get("music")
            q[qid]["posted_on"] = dt.datetime.now(IST).date().isoformat(); q[qid].pop("_force", None); save(QUEUE_FILE, q)
        remember("liked", item["text"])
        if m and "Reel" in how: remember_song("liked", m)
        notify(f"✅ Posted to Instagram {how} ({who}): \"{item['text']}\"")
        note_try(f"OK - posted {how}")
    except Exception as e:
        note_try("FAILED - " + _hide(e))
        with lock:
            q = load(QUEUE_FILE, {})
            back = "scheduled" if item.get("_force") else "pending"   # a scheduled card goes back in the queue
            q[qid]["status"] = back; q[qid].pop("_force", None); save(QUEUE_FILE, q)
        notify(f"⚠️ Instagram post failed for {qid}: {_hide(e)}" + (" It stays in the queue." if item.get("_force") else ""))

# ---------------------------------------------------------------- plain Hinglish / English commands
NUM_WORDS = {"ek": 1, "one": 1, "do": 2, "two": 2, "teen": 3, "three": 3, "char": 4, "chaar": 4, "four": 4,
             "paanch": 5, "panch": 5, "five": 5, "chhe": 6, "che": 6, "six": 6, "saat": 7, "seven": 7,
             "aath": 8, "eight": 8, "nau": 9, "nine": 9, "das": 10, "dus": 10, "ten": 10, "bees": 20, "twenty": 20,
             "tees": 30, "thirty": 30, "chalis": 40, "forty": 40, "pachas": 50, "fifty": 50}

def _has(t, *words):
    return any(re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", t) for w in words)

def _number(t):
    m = re.search(r"\d+", t)
    if m: return int(m.group())
    for w, n in NUM_WORDS.items():
        if _has(t, w): return n
    return None

MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
          "nov": 11, "dec": 12}
WEEKDAYS = {"monday": 0, "mon": 0, "somvar": 0, "somwar": 0, "tuesday": 1, "tue": 1, "mangalvar": 1, "mangalwar": 1,
            "wednesday": 2, "wed": 2, "budhvar": 2, "budhwar": 2, "thursday": 3, "thu": 3, "guruvar": 3, "guruwar": 3,
            "veervar": 3, "friday": 4, "fri": 4, "shukravar": 4, "shukrawar": 4, "saturday": 5, "sat": 5,
            "shanivar": 5, "shaniwar": 5, "sunday": 6, "sun": 6, "ravivar": 6, "raviwar": 6, "itvaar": 6, "itwar": 6}
DAY_OFF = ("nahi", "nahin", "no post", "band", "off", "chhutti", "chutti", "mat")

def parse_day(t):
    """Finds a specific day in the message. Returns (date, text_without_the_date) or (None, t)."""
    today = dt.datetime.now(IST).date()
    m = re.search(r"(?<!\d)(\d{1,2})\s*(?:st|nd|rd|th)?\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", t)
    if m:
        d, mo = int(m.group(1)), MONTHS[m.group(2)]
        try:
            day = dt.date(today.year, mo, d)
            if day < today: day = dt.date(today.year + 1, mo, d)
            return day, t.replace(m.group(0), " ")
        except ValueError: pass
    m = re.search(r"(?<!\d)(\d{1,2})[/\-.](\d{1,2})(?![\d/])", t)
    if m:
        try:
            day = dt.date(today.year, int(m.group(2)), int(m.group(1)))
            if day < today: day = dt.date(today.year + 1, day.month, day.day)
            return day, t.replace(m.group(0), " ")
        except ValueError: pass
    m = re.search(r"(?<!\d)(\d{1,2})\s*(?:tarikh|tareekh|date)", t)
    if m:
        d = int(m.group(1))
        try:
            day = dt.date(today.year, today.month, d)
            if day < today:
                ny, nm = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
                day = dt.date(ny, nm, d)
            return day, t.replace(m.group(0), " ")
        except ValueError: pass
    if _has(t, "parso", "parson", "day after tomorrow"):
        return today + dt.timedelta(days=2), re.sub(r"parso|parson|day after tomorrow", " ", t)
    for w, wd in WEEKDAYS.items():
        if _has(t, w):
            ahead = (wd - today.weekday()) % 7 or 7
            return today + dt.timedelta(days=ahead), re.sub(r"(?<![a-z])" + w + r"(?![a-z])", " ", t)
    return None, t

def is_approve_all(t):
    t = " " + t.lower().strip() + " "
    return len(t.split()) <= 7 and _has(t, "sab", "sabhi", "sare", "saare", "all", "sabko", "sabke") and \
        _has(t, "approve", "approved", "ok", "okay", "schedule", "shedule", "sidule", "theek", "thik", "haan", "done")

def approve_all(who="Telegram"):
    """✅ every waiting card at once, in the order they were made."""
    n = 0
    with lock:
        q = load(QUEUE_FILE, {})
        base = time.time()
        for k, v in sorted(q.items(), key=lambda kv: kv[1].get("made_at", "")):
            if v.get("status") == "pending":
                v["status"] = "scheduled"; v["sched_order"] = base + n * 0.001; n += 1
                if v.get("caption"): remember_caption("liked", v["caption"])
        save(QUEUE_FILE, q)
    if not n: return notify("Koi waiting card nahi hai. Likho: 50 quote banao")
    for k, v in sorted(load(QUEUE_FILE, {}).items(), key=lambda kv: kv[1].get("sched_order", 0)):
        if v.get("status") == "scheduled": give_unique_song(k)     # every approved post: its own random song
    pl = plan()
    last = pl[-1][1] if pl else "?"
    notify(f"✅ {n} cards approve ho gaye ({who}). Roz {post_limit()} post jayengi - aakhri post: {last}.\n"
           f"Kul schedule mein: {len(pl)} cards. Dekhne ke liye likho: schedule dikhao")
    return n

AM_WORDS = ("am", "a.m", "a.m.", "subah", "subha", "savere", "sawere", "morning")
PM_WORDS = ("pm", "p.m", "p.m.", "shaam", "sham", "shyam", "raat", "rat", "dopahar", "dopehar", "evening", "night", "afternoon")

def parse_time(t):
    """'raat 8 baje' -> 20:00, '5 pm' -> 17:00, '2 baje' -> 14:00, 'subah 9' -> 09:00. Returns ('HH:MM', rest) or (None, t)."""
    m = re.search(r"(?<!\d)(\d{1,2})(?:[:.](\d{2}))?\s*(a\.?m\.?|p\.?m\.?|baje|bje|baj|bajey|bajkar|o'?clock)(?![a-z])", t)
    if not m:
        m2 = re.search(r"(subah|subha|savere|shaam|sham|raat|rat|dopahar|dopehar|morning|evening|night)\s*(?:ko|ke)?\s*(\d{1,2})(?:[:.](\d{2}))?(?!\d)", t)
        if not m2: return None, t
        h, mi, unit, span = int(m2.group(2)), int(m2.group(3) or 0), "", m2.group(0)
    else:
        h, mi, unit, span = int(m.group(1)), int(m.group(2) or 0), m.group(3).replace(".", ""), m.group(0)
    if not (0 <= h <= 23 and 0 <= mi <= 59): return None, t
    am = unit == "am" or _has(t, *AM_WORDS)
    pm = unit == "pm" or _has(t, *PM_WORDS)
    if h <= 12:
        if pm and h < 12: h += 12
        elif am and h == 12: h = 0
        elif not am and not pm and 1 <= h <= 6: h += 12      # "2 baje", "4 baje" -> afternoon
    rest = t.replace(span, " ")
    for w in AM_WORDS + PM_WORDS + ("ko", "pe", "par", "time", "dalo", "daalo", "daal", "dal do"):
        rest = re.sub(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", " ", rest)
    return f"{h:02d}:{mi:02d}", rest

def understand(text):
    """Turns everyday Hinglish/English into an action. Returns (action, number) or (None, None).
    Long messages are treated as ideas, so an idea that contains "ok" or "plan" is never mistaken for a command."""
    t = " " + text.lower().strip() + " "
    words = len(t.split())
    n = _number(t.replace(" kar do", " ").replace(" kr do", " ").replace(" de do", " "))
    post = _has(t, "post", "posts", "posting", "pos", "pots")
    today = _has(t, "aaj", "aj", "today", "todat", "tday")
    tomorrow = _has(t, "kal", "tomorrow", "tmrw")
    daily = _has(t, "roz", "rooz", "daily", "har din", "every day", "everyday", "per day", "rozana", "din me", "din mein")
    # --- a posting TIME: "aaj raat 8 baje dalo", "kal 5 pm", "agle 3 din 2 baje", "roz 4 pm"
    tm, rest_t = parse_time(t)
    if tm and words <= 12:
        today_d = dt.datetime.now(IST).date()
        days, cnt = None, None
        mr = re.search(r"(?:agle|next|aane wale)\s*(\d{1,2})\s*(?:din|days?)", rest_t)
        if mr:
            days = [today_d + dt.timedelta(days=i) for i in range(1, int(mr.group(1)) + 1)]
            rest_t = rest_t.replace(mr.group(0), " ")
        else:
            d1, r1 = parse_day(rest_t)
            if d1: days, rest_t = [d1], r1
            elif _has(rest_t, "aaj", "aj", "today", "tday"): days = [today_d]
            elif _has(rest_t, "kal", "tomorrow", "tmrw"): days = [today_d + dt.timedelta(days=1)]
        cnt = _number(rest_t)
        return "time", (days, tm, cnt)
    # --- a range: "agle 5 din 3 post" / "next 5 days 3 posts"
    m = re.search(r"(?:agle|next|aane wale)\s*(\d{1,2})\s*(?:din|days?)", t)
    if m and words <= 10:
        rest = t.replace(m.group(0), " ")
        k = _number(rest) if _number(rest) is not None else (0 if _has(rest, *DAY_OFF) else None)
        if k is not None: return "range", (int(m.group(1)), k)
    # --- a specific day: "parso 3 post", "monday 2 post", "15 dec 4 post", "20/12 ko 1 post", "kal post nahi"
    day, rest = parse_day(t)
    if day and words <= 10 and (post or _number(rest) is not None or _has(rest, *DAY_OFF)):
        k = _number(rest)
        if k is None and _has(rest, *DAY_OFF): k = 0
        if k is not None: return "date", (day, k)
    if (tomorrow or today) and post and _has(t, *DAY_OFF) and words <= 6 and n is None:
        return "date", ((dt.datetime.now(IST).date() + dt.timedelta(days=1 if tomorrow else 0)), 0)
    # --- settings first ("aaj 4 post kar do" = 4 posts today)
    if words <= 8 and n is not None:
        if post and today: return "today", n
        if post and tomorrow: return "tomorrow", n
        if daily: return "perday", n
        if today and words <= 4: return "today", n          # "aaj 4", "today 4"
        if tomorrow and words <= 4: return "tomorrow", n
        if _has(t, "aur", "more", "banao", "bana", "generate", "naye", "new", "card", "cards", "quote", "quotes",
                "qute", "thought", "thoughts", "chahiye", "chaiye", "bana do", "banado", "make", "want", "post", "posts"): return "more", n
    if words > 6: return None, None          # longer text = an idea for a new card
    # --- card actions (used when you reply to a card)
    if _has(t, "caption", "capshan", "captn", "capchon", "kapshan", "captun"): return "cp", None
    if _has(t, "sunao", "suna do", "sunado", "sunna", "sunaao", "listen", "play", "bajao", "baja do", "suno"): return "ls", None
    if _has(t, "song", "music", "gaana", "gana", "gaane", "sangeet", "audio"): return "mu", None
    if _has(t, "abhi post", "post now", "turant", "abhi daalo", "abhi dalo", "abhi bhejo"): return "now", None
    if _has(t, "reject", "hatao", "hata do", "nahi chahiye", "nahin chahiye", "delete", "mat dalo", "bekar", "no", "nahi"): return "no", None
    if _has(t, "quote", "line", "thought", "badlo", "dusra", "doosra", "naya"): return "re", None
    if _has(t, "approve", "ok", "okay", "haan", "han", "yes", "theek", "thik", "sahi", "done", "perfect",
            "post kar do", "daal do", "dal do", "accha", "acha", "badhiya", "best"): return "ok", None
    if _has(t, "schedule", "kab post", "kab jayega", "kab jayegi", "list", "plan"): return "schedule", None
    if _has(t, "status", "kitne", "how many"): return "status", None
    if _has(t, "clear", "sab hatao", "sab delete"): return "clear", None
    if _has(t, "help", "madad", "menu"): return "help", None
    return None, None

HELP_TEXT = ("Just write normally 🙂\n\n"
             "📅 aaj 4 post · roz 2 post · kal 3 post\n"
             "📅 parso 3 post · monday 2 post · 15 dec 4 post · agle 5 din 3 post\n"
             "🛑 kal post nahi · sunday post nahi  (day off)\n"
             "⏰ aaj raat 8 baje dalo · kal 5 pm · agle 3 din 2 baje · roz 4 pm  (normally 4 PM)\n"
             "🔍 post kyu nahi gaya  (I check and tell you why)\n"
             "➕ 100 quote banao · 20 aur cards banao · 📋 schedule dikhao · 📊 status\n"
             "✅ sab approve kar do  (all waiting cards go into the schedule)\n"
             "✍️ Any idea in Hinglish → I make a card\n"
             "🎯 is tarah ke dalo: (example lines paste karo) · screenshot + caption 'is tarah ke dalo'\n"
             "🎯 card pe reply: is tarah ke aur banao / aise mat banao · style dikhao · style reset\n\n"
             "↩️ REPLY to a card with:\n"
             "ok / approve · abhi post karo · caption change karo · gaana badlo · quote badlo · hatao\n"
             "✍️ caption short aur emotional karo  (only the caption changes)\n"
             "✍️ caption: your own words  (used exactly)")

def set_day(day, n):
    st = load(SETTINGS_FILE, {}); st.setdefault("day_override", {})[day.isoformat()] = int(n)
    st["day_override"] = dict(sorted(st["day_override"].items())[-90:]); save(SETTINGS_FILE, st)

def do_setting(action, n):
    today = dt.datetime.now(IST).date()
    if action == "date":
        day, k = n
        if not 0 <= k <= 25: return tg_text("Ek din mein 0 se 25 post tak rakh sakte ho.")
        set_day(day, k)
        name = "Aaj" if day == today else "Kal" if day == today + dt.timedelta(days=1) else day.strftime("%a %d %b")
        return tg_text(f"👍 {name}: {k} post." if k else f"👍 {name}: koi post nahi (chhutti).")
    if action == "time":
        days, hhmm, cnt = n
        set_time(days, hhmm)
        if cnt is not None and 0 <= cnt <= 25 and days:
            for d in days: set_day(d, cnt)
        nice = nice_time(hhmm)
        if days is None:
            return tg_text(f"👍 Ab roz post {nice} pe jayegi" + (f" ({cnt} post)" if cnt else "") +
                           ". (Jis din alag time bataoge, us din woh time.)")
        label = ("Aaj" if days == [today] else "Kal" if days == [today + dt.timedelta(days=1)]
                 else f"Agle {len(days)} din" if len(days) > 1 else days[0].strftime("%a %d %b"))
        past = " (yeh time nikal chuka hai - abhi post ho jayegi)" if days == [today] and \
            dt.datetime.now(IST).strftime("%H:%M") > hhmm else ""
        return tg_text(f"👍 {label} post {nice} pe jayegi" + (f", {cnt} post" if cnt is not None else "") +
                       f".{past} Baaki din: {nice_time(load(SETTINGS_FILE, {}).get('post_time') or E('POST_TIME', '16:00'))}.")
    if action == "range":
        days, k = n
        if not (1 <= days <= 60 and 0 <= k <= 25): return tg_text("1 se 60 din, aur 0 se 25 post roz tak.")
        for i in range(1, days + 1): set_day(today + dt.timedelta(days=i), k)
        last = (today + dt.timedelta(days=days)).strftime("%d %b")
        return tg_text(f"👍 Agle {days} din ({last} tak): roz {k} post. Uske baad phir {post_limit()} roz.")
    if action == "today":
        set_day(today, n); return tg_text(f"👍 Aaj {n} post jayengi. Kal se phir {post_limit()} roz.")
    if action == "tomorrow":
        set_day(today + dt.timedelta(days=1), n); return tg_text(f"👍 Kal {n} post jayengi.")
    if action == "perday":
        if not 1 <= n <= 25: return tg_text("Roz 1 se 25 post tak rakh sakte ho.")
        st = load(SETTINGS_FILE, {}); st["daily_post_limit"] = int(n); save(SETTINGS_FILE, st)
        return tg_text(f"👍 Ab roz {n} post jayengi (pehli {nice_time(time_for(dt.datetime.now(IST).date()))} pe).")
    if action == "more":
        n = max(1, min(100, n)); tg_text(f"👍 {n} naye cards bana raha hoon…")
        return threading.Thread(target=daily_run, args=(n,)).start()
    if action == "schedule":
        days = "\n".join(f"• {(today + dt.timedelta(days=i)).strftime('%a %d %b')}: {posts_for(today + dt.timedelta(days=i))} post"
                         for i in range(7))
        tg_text("🗓 Agle 7 din:\n" + days)
        pl = plan()
        return tg_text("📅 Schedule:\n" + "\n".join(f"• {w}: {load(QUEUE_FILE, {})[k]['text'][:60]}" for k, w in pl[:25])
                       if pl else "Abhi kuch approve nahi hua. Cards pe ✅ Approve dabao.")
    if action == "status":
        q = load(QUEUE_FILE, {})
        return tg_text(f"📊 Aaj post hui: {posted_on(today)} / {posts_for(today)}\n"
                       f"📅 Schedule mein: {sum(1 for x in q.values() if x.get('status') == 'scheduled')}\n"
                       f"⏳ Aapke approval ka intezaar: {sum(1 for x in q.values() if x.get('status') == 'pending')}")
    if action == "clear":
        return tg_text(f"🗑 {clear_cards()} waiting card(s) hata diye.")
    if action == "help":
        return tg_text(HELP_TEXT)

CAPTION_WORDS = ("caption", "capshan", "captn", "capchon", "kapshan", "captun", "caption:")

CAPTION_EDIT_PROMPT = """{voice}
Rewrite this Instagram caption for the quote "{quote}".
Current caption: {caption}
The founder's instruction (may be Hinglish): "{instruction}"
Follow the instruction exactly. Keep the SAME thought and quote. One paragraph, simple to medium English,
perfect grammar, no hashtags, no emojis. Return ONLY the new caption."""

def caption_reply(qid, text):
    """A reply to a card that talks about the caption changes ONLY the caption - never the thought."""
    q = load(QUEUE_FILE, {}); item = q.get(qid)
    if not item: return tg_text("Yeh card ab nahi mila.")
    raw = text.strip()
    low = raw.lower()
    if low.startswith("caption:") or low.startswith("caption -"):   # your own words, used exactly
        new = raw.split(":", 1)[1].strip() if ":" in raw else raw.split("-", 1)[1].strip()
        new = (polish([new], keep_all=True) or [new])[0]
    elif len(low.split()) <= 4:                                       # "caption change karo" -> a fresh caption
        return handle_decision(f"cp:{qid}", "Telegram")
    else:                                                             # "caption short aur emotional karo"
        try:
            new = clean_line(ai(CAPTION_EDIT_PROMPT.format(voice=voice_now(), quote=item["text"],
                             caption=item.get("caption", ""), instruction=raw), max_tokens=600, strong=True)) \
                  if has_ai() else None
        except Exception as e:
            print("caption edit failed:", _hide(e), flush=True); new = None
        if not new: return tg_text("⏳ AI abhi busy hai. Thodi der baad phir bolo, ya 'caption: apne words' likho.")
    remember_caption("disliked", item.get("caption", ""))
    with lock:
        q = load(QUEUE_FILE, {}); q[qid]["caption"] = new.replace("#", "").strip(); save(QUEUE_FILE, q)
    remember_caption("liked", new)
    resend_one(qid)

def receive_song(f):
    """You sent an audio file on Telegram: save it to My music."""
    try:
        size = int(f.get("file_size", 0))
        if size > 20 * 1024 * 1024: return tg_text("Yeh file 20 MB se badi hai - Telegram bots itni badi file nahi le sakte.")
        info = requests.get(f"{TG}/getFile", params={"file_id": f["file_id"]}).json()
        path = info["result"]["file_path"]
        data = requests.get(f"https://api.telegram.org/file/bot{E('TELEGRAM_BOT_TOKEN')}/{path}", timeout=120).content
        name = f.get("file_name") or f"{f.get('performer','')} {f.get('title','') or 'song'}".strip() + Path(path).suffix
        saved = add_my_song(name, data)
        tg_text(f"🎵 Saved to My music: {saved}\nAb sirf aapke songs use honge ({len(my_songs())} song(s)). "
                f"Naye cards mein yeh lagenge; purane card pe reply karo: gaana badlo")
    except Exception as e:
        tg_text(f"⚠️ Song save nahi hua: {_hide(e)[:150]}")

def read_card_image(file_id):
    """Reads the words on a photo/screenshot of a quote card (free Gemini)."""
    import base64
    info = requests.get(f"{TG}/getFile", params={"file_id": file_id}, timeout=30).json()["result"]
    data = requests.get(f"https://api.telegram.org/file/bot{E('TELEGRAM_BOT_TOKEN')}/{info['file_path']}", timeout=60).content
    txt = _gemini("This is a screenshot of a quote / tweet card. Write ONLY the quote text on it, exactly as written, "
                  "keeping its line breaks. No name, no handle, no extra words. If there is no quote, reply: NONE",
                  image=base64.b64encode(data).decode())
    txt = clean_line(txt)
    return "" if not txt or txt.upper().startswith("NONE") else txt

def style_examples_from(msg, t):
    """The example(s) in a 'is tarah ke dalo' message: the card you replied to, a photo, or lines you pasted."""
    found = []
    rep_to = msg.get("reply_to_message") or {}
    k = card_for_reply(msg)
    if k: found.append(load(QUEUE_FILE, {})[k]["text"])
    elif rep_to.get("photo"):
        found.append(read_card_image(rep_to["photo"][-1]["file_id"]))
    elif rep_to.get("text"):
        found.append(clean_line(rep_to["text"]))
    if msg.get("photo"):
        found.append(read_card_image(msg["photo"][-1]["file_id"]))
    # pasted examples: everything after the first line, or after "dalo:" on the same line
    lines = [x for x in t.split("\n")]
    first, rest = lines[0], [x for x in lines[1:] if x.strip()]
    if ":" in first and len(first.split(":", 1)[1].split()) >= 5: rest.insert(0, first.split(":", 1)[1])
    block, cur = [], []
    for x in rest:                                    # numbered / bulleted lines = separate examples
        if re.match(r"^\s*(\d+[\.\)]|[-*•])\s+", x) and cur: block.append("\n".join(cur)); cur = []
        cur.append(x)
    if cur: block.append("\n".join(cur))
    if len(block) == 1 and len(rest) > 1 and all(re.match(r"^\s*(\d+[\.\)]|[-*•])\s+", x) for x in rest): block = rest
    found += [clean_line(b) for b in block]
    return [f for f in found if f and len(f.split()) >= 4]

def style_reply(msg, t):
    """'is tarah ke dalo' / 'aise mat banao' / 'style dikhao' - learn and answer on Telegram."""
    tl = " " + t.lower().split("\n")[0] + " "
    if _has(tl, *STYLE_LIST_WORDS):
        good, bad = style_examples()
        return tg_text(("👍 Aise banane hain (" + str(len(good)) + "):\n" + "\n\n".join(f"{i}. {x}" for i, x in enumerate(good, 1))
                        if good else "Abhi koi example nahi. Kisi card pe reply karo: is tarah ke aur banao") +
                       (f"\n\n👎 Aise nahi ({len(bad)}):\n" + "\n\n".join(f"{i}. {x}" for i, x in enumerate(bad, 1)) if bad else ""))
    if _has(tl, *STYLE_RESET_WORDS):
        with lock:
            tt = load(TASTE_FILE, {}); tt["style_good"], tt["style_bad"] = [], []; save(TASTE_FILE, tt)
        return tg_text("🧹 Style examples hata diye. Ab naye examples bhejo.")
    good = not _has(tl, *STYLE_BAD_WORDS)
    try:
        ex = style_examples_from(msg, t)
    except Exception as e:
        return tg_text(f"⚠️ Photo padh nahi paaya: {_hide(e)[:120]}\nQuote ki line copy karke bhejo.")
    if not ex:
        return tg_text("Kaunsa wala? 🙂 In mein se koi ek karo:\n"
                       "1️⃣ Pasand wale card pe ↩️ REPLY karke likho: is tarah ke aur banao\n"
                       "2️⃣ Ya likho: is tarah ke dalo:  (aur neeche example lines paste karo)\n"
                       "3️⃣ Ya kisi post ka screenshot bhejo, caption mein likho: is tarah ke dalo")
    total = learn_style(ex, good)
    if not good:
        for x in ex: remember("disliked", x)
        return tg_text(f"👍 Samajh gaya - aise NAHI banaunga.\n" + "\n".join(f"✖️ {x}" for x in ex) +
                       f"\n\n({total} 'aise nahi' examples yaad hain · list: style dikhao)")
    n = _number(" " + tl.replace("\n", " ") + " ")
    n = max(1, min(30, n if n else 3))
    tg_text("✅ Samajh gaya! Ab isi style mein banaunga:\n" + "\n".join(f"✔️ {x}" for x in ex) +
            f"\n\n({total} pasand wale examples yaad hain · list: style dikhao)\n"
            + (f"✍️ Isi style mein {n} naye cards bana raha hoon, 1-2 minute…" if has_ai() else
               "ℹ️ AI key nahi hai, isliye naye cards nahi bana sakta."))
    if has_ai():
        try:
            made = 0
            for q in write_original(n):
                add_to_queue(q, "AI - your style examples"); made += 1
            tg_text(f"📬 {made} naye cards bhej diye. ✅ / ❌ karo - main seekhta rahunga." if made else
                    "⏳ AI abhi busy hai, thodi der baad likho: 3 quote banao")
        except Exception as e:
            tg_text(f"⏳ AI abhi busy hai ({_hide(e)[:80]}). Thodi der baad likho: 3 quote banao")

def is_style_msg(t):
    first = t.lower().split("\n")[0]
    if len(first.split(":")[0].split()) > 12: return False      # a long idea that just happens to say "aise hi"
    tl = " " + first + " "
    return _has(tl, *STYLE_GOOD_WORDS, *STYLE_BAD_WORDS, *STYLE_LIST_WORDS, *STYLE_RESET_WORDS)

def ask_to_join(msg):
    """Someone new opened the bot: tell them to wait, and ask the main person (first chat) to allow them."""
    chat = msg.get("chat", {}); cid = str(chat.get("id", ""))
    if not cid or chat.get("type") not in ("private", "group", "supergroup"): return
    who = " ".join(x for x in (chat.get("first_name"), chat.get("last_name"), chat.get("title")) if x) or "Someone"
    if chat.get("username"): who += f" (@{chat['username']})"
    st = load(SETTINGS_FILE, {}); asked = st.setdefault("join_asked", [])
    try:
        requests.post(f"{TG}/sendMessage", data={"chat_id": cid, "text":
                      "👋 Hi! I've asked the page owner to let you in. You'll get a message here once they tap ✅."})
    except Exception: pass
    if cid in asked: return
    asked.append(cid); save(SETTINGS_FILE, st)
    kb = {"inline_keyboard": [[{"text": f"✅ Add {who[:30]}", "callback_data": f"join:{cid}"}]]}
    requests.post(f"{TG}/sendMessage", data={"chat_id": ADMIN_CHAT(), "reply_markup": json.dumps(kb), "text":
                  f"🙋 {who} opened this bot and wants to get the cards and approve posts.\n"
                  f"Tap ✅ to add them. (If you don't know them, just ignore this.)"})

def add_chat(cid, by):
    if by != ADMIN_CHAT(): return tg_text("Only the main account can add people.")
    st = load(SETTINGS_FILE, {}); ex = st.setdefault("extra_chats", [])
    if cid not in ex: ex.append(cid)
    st["join_asked"] = [x for x in st.get("join_asked", []) if x != cid]; save(SETTINGS_FILE, st)
    requests.post(f"{TG}/sendMessage", data={"chat_id": cid, "text":
                  "✅ You're added! You'll now get every card here and can ✅ approve / ❌ reject. Send /help for the menu."})
    tg_text(f"✅ Added. {len(CHAT_IDS())} Telegram accounts now get the cards.")

def card_for_reply(msg):
    rep_to = msg.get("reply_to_message") or {}
    rid = rep_to.get("message_id")
    if not rid: return None
    q = load(QUEUE_FILE, {})
    for k, v in q.items():   # any message of that card, old or new
        if v.get("tg_msg") == rid or rid in v.get("tg_msgs", []): return k
    m = re.search(r"ID:\s*([0-9a-f]{8})", rep_to.get("caption") or rep_to.get("text") or "")
    return m.group(1) if m and m.group(1) in q else None

# ---------------------------------------------------------------- Telegram listener (long polling)
def handle_update(u):
    """One Telegram message or button tap (also used for updates the main agent forwards to a 2nd page)."""
    if "callback_query" in u and PAGE and u["callback_query"].get("data", "").endswith("@" + PAGE):
        u["callback_query"]["data"] = u["callback_query"]["data"][:-len(PAGE) - 1]
    if "callback_query" in u:
        cq = u["callback_query"]
        if str(cq["message"]["chat"]["id"]) not in CHAT_IDS(): return
        requests.post(f"{TG}/answerCallbackQuery", data={"callback_query_id": cq["id"]})
        if cq["data"].startswith("join:"):
            add_chat(cq["data"][5:], str(cq["message"]["chat"]["id"]))
        elif cq["data"] == "all:ok":
            threading.Thread(target=approve_all).start()
        elif cq["data"] == "all:show":
            threading.Thread(target=resend_pending_to_telegram).start()
        elif cq["data"].startswith("sf:"):
            star_song(cq["data"][3:])
        else:
            handle_decision(cq["data"], "Telegram")
    msg = u.get("message", {})
    if msg and str(msg.get("chat", {}).get("id")) not in CHAT_IDS():
        ask_to_join(msg); return
    if not msg: return
    t = msg.get("text", "") or msg.get("caption", "")
    if t and not t.startswith("/") and _has(" " + t.lower() + " ", *WHY_WORDS):
        threading.Thread(target=lambda: tg_text(why_no_post())).start(); return
    if t and not t.startswith("/") and is_style_msg(t):
        threading.Thread(target=style_reply, args=(msg, t)).start(); return
    if msg.get("photo"):
        tg_text("📷 Photo mili. Agar is style ke quotes chahiye to photo ke saath caption likho: is tarah ke dalo")
        return
    f = msg.get("audio") or msg.get("voice") or (msg.get("document") if str(
        (msg.get("document") or {}).get("mime_type", "")).startswith(("audio", "video")) or str(
        (msg.get("document") or {}).get("file_name", "")).lower().endswith(AUDIO_EXT) else None)
    if f:
        threading.Thread(target=receive_song, args=(f,)).start(); return
    if t and "instagram.com" in t and ("/audio/" in t or "/reel" in t):
        tg_text("Instagram links mujhe khulte nahi 🙏 (Instagram apps ko audio nahi deta).\n"
                "Song ka NAAM bhejo (jaise: song Interstellar) ya audio FILE bhejo 📎 - main use add kar dunga.")
        return
    if t and not t.startswith("/") and not msg.get("reply_to_message") and _has(
            " " + t.lower() + " ", "songs dikhao", "gaane dikhao", "gane dikhao", "mere songs", "my songs",
            "song list", "songs list", "kitne song", "kitne gaane"):
        pool = all_my_songs()
        tg_text(f"🎵 Aapke {len(pool)} songs (sab baari-baari use honge):\n" +
                "\n".join(f"{i}. {x['title']} - {x['display_artist']}" for i, x in enumerate(pool, 1))
                if pool else "Abhi koi song nahi. Song file bhejo 📎 ya likho: song piano")
        return
    if t and not t.startswith("/") and not msg.get("reply_to_message") and is_approve_all(t):
        threading.Thread(target=approve_all).start(); return
    if t and not t.startswith("/"):
        act, n = understand(t)
        if msg.get("reply_to_message"):
            k = card_for_reply(msg)
            if k and _has(" " + t.lower() + " ", *CAPTION_WORDS):   # only the caption changes
                threading.Thread(target=caption_reply, args=(k, t)).start(); return
            if k and act in ("cp", "mu", "now", "no", "re", "ok", "ls"):
                threading.Thread(target=handle_decision, args=(f"{act}:{k}", "Telegram")).start()
                return
            if not act:   # you replied with your own words -> corrected new card
                threading.Thread(target=from_hinglish, args=(t.strip(), "your edit (Telegram)")).start()
                return
        if act in ("date", "range", "time"):
            threading.Thread(target=do_setting, args=(act, n)).start(); return
        if act in ("today", "tomorrow", "perday", "more", "schedule", "status", "clear", "help"):
            if act in ("today", "tomorrow", "perday", "more") and n is None:
                tg_text("Kitni? Number ke saath likho, jaise: aaj 4 post"); return
            threading.Thread(target=do_setting, args=(act, n)).start(); return
        if act in ("cp", "mu", "now", "no", "re", "ok", "ls"):
            tg_text("Kis card ke liye? Us card pe ↩️ REPLY karke likho (card pe swipe karo)."); return
    if t.startswith("/quote "): threading.Thread(target=from_hinglish, args=(t[7:].strip(), "Telegram")).start()
    elif t.startswith("/exact "): add_to_queue(t[7:].strip(), "Your exact text (Telegram)")
    elif t.startswith("/run"): threading.Thread(target=daily_run).start()
    elif t.startswith("/limit"):
        parts = t.split()
        if len(parts) == 2 and parts[1].isdigit() and 1 <= int(parts[1]) <= 25:
            st = load(SETTINGS_FILE, {}); st["daily_post_limit"] = int(parts[1]); save(SETTINGS_FILE, st)
            tg_text(f"👍 Now up to {parts[1]} posts per day.")
        else:
            tg_text(f"Current limit: {post_limit()} posts per day. Change it like: /limit 5")
    elif t.startswith("/song "):
        threading.Thread(target=tg_song_search, args=(t[6:].strip(),)).start()
    elif t.startswith("/mysongs"):
        fav, _, _ = music_prefs()
        tg_text("⭐ Your songs:\n" + "\n".join(f"• {v.get('title','?')} - {v.get('artist','')}" for v in fav.values())
                if fav else "No ⭐ songs yet. Search with: /song Interstellar")
    elif t.startswith("/today"):
        parts = t.split()
        if len(parts) == 2 and parts[1].isdigit() and 0 <= int(parts[1]) <= 25:
            set_today(int(parts[1])); tg_text(f"👍 Today: {parts[1]} post(s). Tomorrow goes back to {post_limit()}.")
        else:
            tg_text(f"Today: {posts_for(dt.datetime.now(IST).date())} post(s). Change it like: /today 4")
    elif t.startswith("/more"):
        parts = t.split(); n = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 20
        tg_text(f"Making {max(1, min(100, n))} new cards…"); threading.Thread(target=daily_run, args=(n,)).start()
    elif t.startswith("/schedule"):
        pl = plan()
        tg_text("📅 Schedule:\n" + "\n".join(f"• {w}: {load(QUEUE_FILE, {})[k]['text'][:60]}" for k, w in pl[:25])
                if pl else "Nothing approved yet. Tap ✅ Approve on cards.")
    elif t.strip() == "/clear":
        tg_text(f"🗑 Deleted {clear_cards()} waiting card(s). Old messages above won't work anymore.")
    elif t.startswith("/cards"):
        n = resend_pending_to_telegram()
        tg_text(f"📬 Sent {n} waiting card(s)." if n else "No cards waiting. Send /run to make some.")
    elif t.startswith("/status"):
        q = load(QUEUE_FILE, {}); today = dt.datetime.now(IST).date().isoformat()
        tg_text(f"📊 Posted today: {sum(1 for x in q.values() if x.get('posted_on') == today)} of {post_limit()}\n"
                f"Waiting for you: {sum(1 for x in q.values() if x.get('status') == 'pending')}")
    elif t.startswith("/change ") and has_ai(): add_to_queue(change_line(t[8:].strip()), "Changed by you")
    elif t and not t.startswith("/"):  # any normal message = an idea
        threading.Thread(target=from_hinglish, args=(t.strip(), "Telegram")).start()
    elif t.startswith("/start") or t.startswith("/help"):
        tg_text(HELP_TEXT)
    elif False:
        tg_text("✍️ Just type any idea in Hinglish (mistakes are fine) – I fix it and send English + Hindi cards\n"
                "↩️ Reply to any preview with your words – I make a corrected new card\n"
                "/quote <idea> – same as typing an idea\n"
                "/exact <text> – post exactly what you typed\n/run – make today's samples now\n"
                "/limit 5 – allow up to 5 posts per day\n/status – how many posted today\n/cards – send me all waiting cards again\n"
                "sab approve kar do – approve ALL waiting cards\n100 quote banao – make 100 cards\n/clear – delete all waiting cards\n/today 4 – posts for today only\n/more 20 – make 20 new cards\n/schedule – what posts when\n"
                "/song Interstellar – find a song and ⭐ it\n/mysongs – your ⭐ songs\n"
                "Buttons: ✅ Post · 🔄 Change (new version) · ❌ Reject")

# ---- one Telegram bot for every page: the main agent listens and passes 2nd-page messages on
PAGE_WORDS = ("page 2", "page2", "2nd page", "second page", "dusra page", "doosra page", "dusre page", "doosre page")

def other_pages():
    """{name: port} for each 2nd page that has keys (pages/<name>/.env with IG_USER_ID)."""
    out = {}
    for d in sorted((HERE / "pages").glob("*")) if (HERE / "pages").exists() else []:
        v = {}
        for f in ("page.conf", ".env"):
            if (d / f).exists(): v.update({k: x for k, x in dotenv_values(d / f).items() if x})
        if (d / "page.conf").exists() or v.get("IG_USER_ID"): out[d.name] = int(v.get("PORT") or 2116)
    return out

def _page_of_card(qid=None, msg_id=None):
    for name in other_pages():
        try: q = json.loads((HERE / "pages" / name / "queue.json").read_text(encoding="utf-8"))
        except Exception: continue
        if qid and qid in q: return name
        if msg_id and any(msg_id in (v.get("tg_msgs") or []) or v.get("tg_msg") == msg_id for v in q.values()):
            return name
    return None

def route_to_page(u):
    """Main agent only: which 2nd page (if any) this Telegram update is for."""
    if PAGE or not other_pages(): return None
    if "callback_query" in u:
        d = u["callback_query"].get("data", "")
        if "@" in d: return d.rsplit("@", 1)[1] if d.rsplit("@", 1)[1] in other_pages() else None
        if ":" in d and not d.startswith(("join:", "sf:", "all:")): return _page_of_card(qid=d.split(":", 1)[1])
        return None
    msg = u.get("message") or {}
    rep_id = (msg.get("reply_to_message") or {}).get("message_id")
    if rep_id:
        hit = _page_of_card(msg_id=rep_id)
        if hit: return hit
    t = (msg.get("text") or msg.get("caption") or "").strip()
    low = t.lower()
    for name in other_pages():
        for w in (name, "@" + name, "digraj.sir." + name) + PAGE_WORDS:
            if low.startswith(w + " ") or low.startswith(w + ":") or low.startswith(w + ",") or low == w:
                rest = t[len(w):].lstrip(" :,") or "/help"
                if "text" in msg: msg["text"] = rest
                else: msg["caption"] = rest
                return name
    return None

def _fwd_key():
    import hashlib
    return hashlib.sha256(("dsr-fwd:" + str(E("TELEGRAM_BOT_TOKEN", ""))).encode()).hexdigest()

def forward_to_page(name, u):
    port = other_pages().get(name)
    try:
        r = requests.post(f"http://127.0.0.1:{port}/tg_update", json={"key": _fwd_key(), "update": u}, timeout=20)
        if r.status_code != 200: raise RuntimeError(r.text[:100])
    except Exception as e:
        tg_text(f"⚠️ The 2nd page ({name}) isn't running right now, so I couldn't pass this on. It restarts by itself "
                f"in a minute - please try again. ({_hide(e)[:80]})")

def run_pages():
    """Main agent only: start every 2nd page in the background and restart it if it stops."""
    import subprocess
    procs = {}
    while True:
        for name in other_pages():
            p = procs.get(name)
            if p is None or p.poll() is not None:
                log = open(HERE / "pages" / name / "agent.log", "a", encoding="utf-8")
                log.write(f"---- start {dt.datetime.now(IST):%d-%m-%Y %H:%M:%S} ----\n"); log.flush()
                env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
                for k in [k for k in env if k.startswith(("IG_", "CARD_", "PAGE_", "POST_TIME", "DESIGNS", "SIGNOFF"))]:
                    env.pop(k)          # the page reads its own values from its .env
                procs[name] = subprocess.Popen([sys.executable, "-u", str(HERE / "agent.py"), "--page", name],
                                               cwd=str(HERE), stdout=log, stderr=subprocess.STDOUT, env=env)
                print(f"started page '{name}'", flush=True)
        time.sleep(60)

def port_busy(port):
    import socket
    s_ = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try: s_.bind(("127.0.0.1", port)); return False
    except OSError: return True
    finally: s_.close()

def telegram_loop():
    offset = 0
    while True:
        try:
            ups = requests.get(f"{TG}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60).json()
            if not ups.get("ok"):
                print("TELEGRAM POLL ERROR:", ups.get("description", ups), flush=True); time.sleep(10); continue
            for u in ups.get("result", []):
                print("telegram: received", "button" if "callback_query" in u else "message", flush=True)
                offset = u["update_id"] + 1
                try:
                    tgt = route_to_page(u)
                    if tgt: forward_to_page(tgt, u)
                    else: handle_update(u)
                except Exception as e:
                    print("telegram update error", _hide(e)[:200], flush=True)
        except requests.exceptions.ReadTimeout:
            pass  # normal: no new Telegram messages in the last minute
        except Exception as e:
            print("telegram error", _hide(e)[:150], flush=True); time.sleep(5)

# ---------------------------------------------------------------- WhatsApp webhook (Flask)
app = Flask(__name__)

@app.get("/whatsapp")
def wa_verify():
    if request.args.get("hub.verify_token") == E("WHATSAPP_VERIFY_TOKEN"):
        return request.args.get("hub.challenge", "")
    return "forbidden", 403

@app.post("/whatsapp")
def wa_incoming():
    body = request.get_json(silent=True) or {}
    for entry in body.get("entry", []):
        for ch in entry.get("changes", []):
            for m in ch.get("value", {}).get("messages", []):
                if m.get("from") != E("WHATSAPP_TO"): continue  # only you can approve
                wa_user_replied()  # opens the 24h window + delivers any waiting previews
                if m.get("type") == "button":  # tap on the template's quick-reply button
                    pass
                elif m.get("type") == "interactive":
                    threading.Thread(target=handle_decision,
                                     args=(m["interactive"]["button_reply"]["id"], "WhatsApp")).start()
                elif m.get("type") == "text":
                    t = m["text"]["body"]
                    if t.upper().startswith("EXACT "):
                        threading.Thread(target=add_to_queue, args=(t[6:].strip(), "Your exact text (WhatsApp)")).start()
                    elif t.upper().startswith("QUOTE "):
                        threading.Thread(target=from_hinglish, args=(t[6:].strip(), "WhatsApp")).start()
                    elif t.strip().upper() in ("YES", "HI", "OK", "SHOW"):
                        pass  # just a reply to open the window; previews already sent above
                    elif t.strip().upper() == "RUN":
                        threading.Thread(target=daily_run).start()
                    else:  # any other message = an idea in Hinglish
                        threading.Thread(target=from_hinglish, args=(t.strip(), "WhatsApp")).start()
    return "ok"

# ---------------------------------------------------------------- status page (http://localhost:2115)
STARTED = dt.datetime.now(IST)

from flask import redirect, send_file
from html import escape
PORTAL_TOKEN = uuid.uuid4().hex  # stops other websites from clicking buttons for you
_flash = {"msg": ""}

def _status_rows():
    q = load(QUEUE_FILE, {})
    today = dt.datetime.now(IST).date().isoformat()
    count = lambda st: sum(1 for x in q.values() if x.get("status") == st)
    ok = lambda k: "✅" if E(k) else "❌"
    used = set(load(BANK_USED, []))
    bank = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    return {
        "Agent": "🟢 RUNNING since " + STARTED.strftime("%d %b, %I:%M %p"),
        "Posted today": f"{sum(1 for x in q.values() if x.get('posted_on') == today)} of {post_limit()}",
        "Waiting for you": count("pending"),
        "Posted all time": count("posted"),
        "Daily samples": f"{E('QUOTES_PER_DAY', '10')} at {E('DAILY_TIME_IST', '08:30')} IST",
        "Quote bank left": sum(1 for l in ("english", "hindi") for x in bank.get(l, []) if x not in used),
        "Keys": f"Telegram {ok('TELEGRAM_BOT_TOKEN')} · Instagram {ok('IG_ACCESS_TOKEN')} · "
                f"AI {ok('GEMINI_API_KEY')} · YouTube {ok('YOUTUBE_API_KEY')} · Music {ok('IG_MUSIC_TOKEN')}",
    }

# ---------------------------------------------------------------- analytics for every page
def main_port():
    return int((dotenv_values(HERE / ".env").get("PORT") or "2115")) if PAGE else int(E("PORT", "2115"))

def all_pages():
    """[(label, name, port)] - name "" is the main page."""
    main_label = (dotenv_values(HERE / ".env").get("PAGE_LABEL") if PAGE else E("PAGE_LABEL")) or "@digrajsir.says"
    out = [(main_label, "", main_port())]
    for name, port in (other_pages() if not PAGE else _pages_from_disk()).items():
        conf = dotenv_values(HERE / "pages" / name / "page.conf") if (HERE / "pages" / name / "page.conf").exists() else {}
        out.append((conf.get("PAGE_LABEL") or "@" + name, name, port))
    return out

def _pages_from_disk():
    saved = globals()["PAGE"]; globals()["PAGE"] = ""
    try: return other_pages()
    finally: globals()["PAGE"] = saved

def nav_html(active="cards"):
    """Tabs on ONE address (localhost:2115): each channel's cards and its analytics, plus both together."""
    base = f"http://localhost:{main_port()}"
    def tab(href, label, on):
        return (f"<a href='{href}' style='padding:9px 14px;border-radius:8px;text-decoration:none;color:#fff;"
                f"display:inline-block;margin:0 4px 6px 0;background:{'#1d9bf0' if on else '#2a2a2a'}'>{label}</a>")
    tabs = ""
    for label, name, _ in all_pages():
        pre = f"{base}/p/{name}" if name else base
        mine = name == PAGE
        tabs += (f"<span style='display:inline-block;margin-right:14px'>"
                 + tab(pre + "/", "🖼 " + escape(label), mine and active == "cards")
                 + tab(pre + "/analytics", "📊 Analytics", mine and active == "analytics")
                 + tab(pre + "/keys", "🔑", mine and active == "keys") + "</span>")
    tabs += tab(base + "/analytics?all=1", "📈 Both channels", active == "all")
    return f"<div style='margin-bottom:18px;border-bottom:1px solid #333;padding-bottom:10px'>{tabs}</div>"

_stats_cache = {"t": 0, "data": None}

STATS_FILE = DATA / "stats_cache.json"

def ig_stats():
    """Instant: the last saved numbers (refreshed in the background every 30 minutes)."""
    d = load(STATS_FILE, {})
    q = load(QUEUE_FILE, {})
    d["label"] = E("PAGE_LABEL") or ("@" + PAGE if PAGE else "@digrajsir.says")
    d["agent"] = {"posted": sum(1 for x in q.values() if x.get("status") == "posted"),
                  "waiting": sum(1 for x in q.values() if x.get("status") == "pending"),
                  "approved": sum(1 for x in q.values() if x.get("status") == "scheduled"),
                  "next": (plan() or [("", "-")])[0][1]}
    if not (E("IG_USER_ID") and E("IG_ACCESS_TOKEN")):
        d["error"] = "Instagram keys not added yet"
    elif not d.get("updated"):
        d["error"] = "Getting the numbers from Instagram for the first time - refresh in a minute."
        threading.Thread(target=refresh_stats, daemon=True).start()
    return d

_refreshing = threading.Lock()

def refresh_stats():
    """Followers + last 20 posts with likes, comments, views, reach, saves, shares, total interactions."""
    if not _refreshing.acquire(blocking=False): return
    try:
        uid, tok = E("IG_USER_ID"), E("IG_ACCESS_TOKEN")
        if not (uid and tok): return
        G = f"https://{E('IG_API_HOST', 'graph.facebook.com')}/{GV()}"
        d = {"updated": dt.datetime.now(IST).strftime("%d %b, %I:%M %p")}
        acc = requests.get(f"{G}/{uid}", params={"fields": "username,followers_count,follows_count,media_count",
                                                  "access_token": tok}, timeout=20).json()
        if "error" in acc: raise RuntimeError(acc["error"].get("message", acc))
        d["account"] = acc
        media = requests.get(f"{G}/{uid}/media", params={
            "fields": "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink,"
                      "thumbnail_url,media_url", "limit": 20, "access_token": tok}, timeout=25).json().get("data", [])
        note = ""
        # insights: try the posting key, then the Facebook-login (music) key, which may have the insights permission
        tries = [(G, tok)] + ([(f"https://graph.facebook.com/{GV()}", E("IG_MUSIC_TOKEN"))] if E("IG_MUSIC_TOKEN") else [])
        for m in media:
            for (GG, tk), metrics in [(t, mt) for t in tries for mt in ("views,reach,saved,shares,total_interactions",
                                      "reach,saved,shares,total_interactions", "reach,saved", "reach")]:
                r = requests.get(f"{GG}/{m['id']}/insights", params={"metric": metrics, "access_token": tk},
                                 timeout=20).json()
                if "error" not in r:
                    for it in r.get("data", []):
                        v = (it.get("values") or [{}])[0].get("value")
                        m[it["name"]] = v if v is not None else (it.get("total_value") or {}).get("value")
                    break
                note = note or r["error"].get("message", "")[:160]
            m["thumb"] = m.get("thumbnail_url") or m.get("media_url") or ""
            m.pop("media_url", None); m.pop("thumbnail_url", None)
        if note and not any(m.get("reach") is not None for m in media):
            d["insights_note"] = ("Instagram didn't give reach/saves/shares: " + note +
                                  " (the token needs the 'instagram_manage_insights' permission).")
        d["media"] = media
        save(STATS_FILE, d)
    except Exception as e:
        old = load(STATS_FILE, {}); old["error"] = "Last refresh failed: " + _hide(e)[:160]; save(STATS_FILE, old)
    finally:
        _refreshing.release()

def stats_loop():
    time.sleep(40)
    while True:
        refresh_stats(); time.sleep(1800)

@app.route("/p/<name>/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/p/<name>/<path:path>", methods=["GET", "POST"])
def page_proxy(name, path):
    """The 2nd channel's screens, shown on the same address (localhost:2115/p/<name>/...)."""
    port = other_pages().get(name) if not PAGE else None
    if not port: return "This channel isn't set up.", 404
    url = f"http://127.0.0.1:{port}/{path}"
    try:
        if request.method == "POST":
            files = {k: (f.filename, f.stream, f.mimetype) for k, f in request.files.items()}
            r = requests.post(url, params=request.args, data=list(request.form.items(multi=True)), files=files or None,
                              allow_redirects=False, timeout=180, headers={"Referer": request.headers.get("Referer", "")})
        else:
            r = requests.get(url, params=request.args, allow_redirects=False, timeout=180)
    except Exception as e:
        return (f"<body style='background:#111;color:#eee;font-family:sans-serif;padding:24px'>{nav_html()}"
                f"<p>⏳ This channel is starting up - refresh in a minute. ({escape(_hide(e)[:80])})</p></body>"), 503
    pre = f"/p/{name}"
    ctype = r.headers.get("Content-Type", "")
    body = r.content
    if "text/html" in ctype:
        body = re.sub(r"""(\b(?:href|src|action)\s*=\s*['"]?)/(?!/)""", lambda m: m.group(1) + pre + "/",
                      r.text).encode("utf-8")
    headers = {"Content-Type": ctype}
    loc = r.headers.get("Location")
    if loc:
        loc = re.sub(r"^https?://(127\.0\.0\.1|localhost):\d+", "", loc)
        headers["Location"] = pre + loc if loc.startswith("/") else loc
    return Response(body, status=r.status_code, headers=headers)

@app.get("/song/<audio_id>")
def song_audio(audio_id):
    """Plays the song in the portal. Downloads it once (fresh link) and keeps it on this computer."""
    SONG_CACHE.mkdir(exist_ok=True)
    f = SONG_CACHE / f"{re.sub(r'[^0-9A-Za-z_.-]', '', audio_id)}.m4a"
    if not (f.exists() and f.stat().st_size > 20000):
        m = {"audio_id": audio_id, "title": request.args.get("t", ""), "artist": request.args.get("a", ""),
             "preview": request.args.get("u", "")}
        try:
            if music_on(): f.write_bytes(Path(song_file(m)).read_bytes())
            else:        # this channel has no music key: ask the main channel to fetch it
                r = requests.get(f"http://127.0.0.1:{main_port()}/song/{audio_id}", params=request.args, timeout=120)
                if r.status_code != 200: raise RuntimeError(r.text[:80])
                f.write_bytes(r.content)
        except Exception as e:
            return f"could not load the song: {_hide(e)[:120]}", 404
    return send_file(str(f), mimetype="audio/mp4")

KEY_NAMES = (("IG_USER_ID", "Instagram account ID (numbers)"), ("IG_ACCESS_TOKEN", "Posting key (access token)"),
             ("IG_MUSIC_TOKEN", "Music + analytics key (Facebook-login token)"))

def _save_keys(new):
    """Writes this channel's Instagram keys into its own .env (keeps every other line)."""
    f = DATA / ".env"
    lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    done = set()
    for i, l in enumerate(lines):
        k = l.split("=", 1)[0].strip()
        if k in new: lines[i] = f"{k}={new[k]}"; done.add(k)
    lines += [f"{k}={v}" for k, v in new.items() if k not in done]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

@app.route("/keys", methods=["GET", "POST"])
def keys_page():
    """Paste this channel's Instagram keys here (this computer only). Saved into the channel's own .env."""
    if request.remote_addr not in ("127.0.0.1", "::1"): return "no", 403
    msg = ""
    if request.method == "POST":
        if request.form.get("t") != PORTAL_TOKEN: return "expired page, go back and refresh", 403
        new = {k: request.form.get(k, "").strip() for k, _ in KEY_NAMES if request.form.get(k, "").strip()}
        if PAGE and request.form.get("share_main") == "1":      # one Facebook-login key can serve both pages
            mk = dotenv_values(HERE / ".env").get("IG_MUSIC_TOKEN")
            if mk:
                new.setdefault("IG_ACCESS_TOKEN", mk); new.setdefault("IG_MUSIC_TOKEN", mk)
            if not (new.get("IG_USER_ID") or E("IG_USER_ID")):
                new = {}; msg = "⚠️ Put this page's Instagram account ID first."
        if new.get("IG_USER_ID") and not new["IG_USER_ID"].isdigit():
            msg = "⚠️ The account ID must be only numbers."
        elif new:
            test = ""
            try:
                r = requests.get(f"https://graph.facebook.com/{GV()}/{new.get('IG_USER_ID') or E('IG_USER_ID')}",
                                 params={"fields": "username,followers_count",
                                         "access_token": new.get("IG_ACCESS_TOKEN") or new.get("IG_MUSIC_TOKEN") or E("IG_ACCESS_TOKEN")},
                                 timeout=20).json()
                test = (f"✅ Instagram says this is @{r['username']} ({r.get('followers_count', '?')} followers)."
                        if "username" in r else f"⚠️ Instagram didn't accept it: {r.get('error', {}).get('message', r)}")
            except Exception as e:
                test = f"⚠️ Couldn't check right now: {_hide(e)[:80]}"
            if PAGE and new.get("IG_USER_ID") and new["IG_USER_ID"] == (dotenv_values(HERE / ".env").get("IG_USER_ID")):
                msg = "⛔ That is the @digrajsir.says account ID. This channel needs its OWN account ID. Nothing saved."
            else:
                _save_keys(new)
                msg = test + " Saved. This channel restarts in about a minute to use the new keys."
                threading.Thread(target=lambda: (time.sleep(3), os._exit(0)), daemon=True).start()
    rows = ""
    for k, label in KEY_NAMES:
        v = E(k) or ""
        state = f"✅ set (ends …{escape(v[-4:])})" if v else "❌ not set"
        rows += (f"<p><b>{label}</b> <small>{state}</small><br><input type=password name={k} autocomplete=off "
                 f"placeholder='paste new value (leave empty to keep)' style='width:90%;padding:9px;border-radius:6px;"
                 f"border:1px solid #444;background:#222;color:#eee'></p>")
    label = E("PAGE_LABEL") or ("@" + PAGE if PAGE else "@digrajsir.says")
    return f"""<html><head><meta charset=utf-8><title>Keys</title><style>body{{font-family:sans-serif;background:#111;
color:#eee;padding:24px;max-width:900px;margin:auto}} button{{background:#1d9bf0;color:#fff;border:0;border-radius:6px;
padding:10px 16px;cursor:pointer}} .msg{{background:#1f3b26;padding:10px;border-radius:8px}}</style></head><body>
{nav_html('keys')}<h2>🔑 Instagram keys for {escape(label)}</h2>{f"<p class=msg>{escape(msg)}</p>" if msg else ""}
<p>Paste the values here (they stay on this computer, in this channel's own .env file, and are never shown again).</p>
<form method=post action=/keys><input type=hidden name=t value={PORTAL_TOKEN}>{rows}
{"<p><label><input type=checkbox name=share_main value=1 checked> Use the same Facebook key as @digrajsir.says "
 "(easiest - one key works for both pages)</label></p>" if PAGE else ""}<button>💾 Save keys</button></form>
</body></html>"""

@app.get("/reeltest")
def reeltest_page():
    """Runs every step of a music Reel for THIS channel without publishing anything (this computer only)."""
    if request.remote_addr not in ("127.0.0.1", "::1"): return "no", 403
    lines = []
    if not music_on(): return Response("No music key for this channel.", mimetype="text/plain")
    p = OUT / "_reeltest.jpg"; render("Music test - this is not posted.", p)
    try:
        post_reel(p, "test", "Music test", publish_it=False, step=lambda m: lines.append(m))
        lines.append("ALL STEPS OK - nothing was posted.")
    except Exception as e:
        lines.append("FAILED: " + _hide(e))
    return Response("\n".join(lines), mimetype="text/plain")

@app.post("/stats_refresh")
def stats_refresh():
    threading.Thread(target=refresh_stats, daemon=True).start()
    if not PAGE:
        for name, port in other_pages().items():
            try: requests.post(f"http://127.0.0.1:{port}/stats_refresh", timeout=5)
            except Exception: pass
    time.sleep(8)
    return redirect(request.referrer or "/analytics")

@app.get("/stats.json")
def stats_json():
    if request.remote_addr not in ("127.0.0.1", "::1"): return "no", 403
    return ig_stats()

@app.get("/analytics")
def analytics():
    blocks = []
    both = request.args.get("all") == "1"
    for label, name, port in all_pages():
        if not both and name != PAGE: continue
        try:
            d = (ig_stats() if name == PAGE else
                 requests.get(f"http://127.0.0.1:{port}/stats.json", timeout=15).json())
        except Exception as e:
            d = {"label": label, "error": f"this page's agent isn't running ({_hide(e)[:60]})", "agent": {}}
        a, acc, media = d.get("agent", {}), d.get("account", {}), d.get("media", [])
        num = lambda v: int(v) if isinstance(v, (int, float)) else 0
        tot = lambda k: sum(num(m.get(k)) for m in media)
        has = lambda k: any(m.get(k) is not None for m in media)
        fmt = lambda v: f"{v:,}" if isinstance(v, int) else str(v)
        def inter(m): return num(m.get("total_interactions")) or (num(m.get("like_count")) + num(m.get("comments_count"))
                                                                   + num(m.get("saved")) + num(m.get("shares")))
        def rate(m):
            r = num(m.get("reach"))
            return f"{100 * inter(m) / r:.1f}%" if r else "-"
        best = max(media, key=lambda m: (num(m.get("views")) or num(m.get("reach")), inter(m)), default=None)
        n = len(media)
        tiles = [("Followers", fmt(acc.get("followers_count", "-"))), ("Posts on Instagram", fmt(acc.get("media_count", "-"))),
                 (f"Views (last {n})", fmt(tot("views")) if has("views") else "-"),
                 (f"Reach (last {n})", fmt(tot("reach")) if has("reach") else "-"),
                 (f"Likes (last {n})", fmt(tot("like_count"))), (f"Comments (last {n})", fmt(tot("comments_count"))),
                 (f"Saves (last {n})", fmt(tot("saved")) if has("saved") else "-"),
                 (f"Shares (last {n})", fmt(tot("shares")) if has("shares") else "-"),
                 ("Avg engagement", (f"{100 * sum(inter(m) for m in media) / max(1, tot('reach')):.1f}%" if tot("reach") else "-")),
                 ("Waiting for you", a.get("waiting", "-")), ("Approved & scheduled", a.get("approved", "-")),
                 ("Next post", a.get("next", "-"))]
        tiles_html = "".join(f"<div class=tile><div class=v>{escape(str(v))}</div><div class=k>{k}</div></div>" for k, v in tiles)
        rows = "".join(
            f"<tr{' class=best' if m is best else ''}><td><a href='{escape(m.get('permalink', '#'))}' target=_blank>"
            f"<img src='{escape(m.get('thumb') or '')}' width=64 height=80 style='object-fit:cover;border-radius:6px'></a></td>"
            f"<td>{escape((m.get('timestamp') or '')[:10])}</td>"
            f"<td>{escape((m.get('media_product_type') or m.get('media_type') or '').title())}</td>"
            f"<td style='max-width:300px'>{escape((m.get('caption') or '')[:80])}</td>"
            f"<td>{fmt(num(m.get('views'))) if m.get('views') is not None else '-'}</td>"
            f"<td>{fmt(num(m.get('reach'))) if m.get('reach') is not None else '-'}</td>"
            f"<td>{fmt(num(m.get('like_count')))}</td><td>{fmt(num(m.get('comments_count')))}</td>"
            f"<td>{m.get('saved', '-')}</td><td>{m.get('shares', '-')}</td><td>{rate(m)}</td></tr>" for m in media)
        err = f"<p class=msg style='background:#4a2a1a'>⚠️ {escape(d['error'])}</p>" if d.get("error") else ""
        note = f"<p><small>⚠️ {escape(d['insights_note'])}</small></p>" if d.get("insights_note") else ""
        upd = f"<small style='color:#aaa'>Updated {escape(d['updated'])}</small>" if d.get("updated") else ""
        blocks.append(f"<h3>{escape(d.get('label') or label)}" + (f" · @{escape(acc.get('username', ''))}" if acc else "") +
                      f" {upd}</h3>{err}<div class=tiles>{tiles_html}</div>{note}" +
                      (f"<table><tr><th></th><th>Date</th><th>Type</th><th>Caption</th><th>Views</th><th>Reach</th>"
                       f"<th>Likes</th><th>Comments</th><th>Saves</th><th>Shares</th><th>Engagement</th></tr>{rows}</table>"
                       f"<p><small>⭐ highlighted row = best post. Engagement = (likes + comments + saves + shares) ÷ reach.</small></p>"
                       if rows else ""))
    return f"""<html><head><meta charset=utf-8><title>Analytics</title><meta http-equiv=refresh content=900>
<style>body{{font-family:sans-serif;background:#111;color:#eee;padding:24px;max-width:1200px;margin:auto}}
.tiles{{display:flex;flex-wrap:wrap;gap:10px}} .tile{{background:#1c1c1c;border:1px solid #333;border-radius:10px;
padding:12px 16px;min-width:130px}} .v{{font-size:24px;font-weight:bold}} .k{{color:#aaa;font-size:13px}}
table{{border-collapse:collapse;margin-top:14px;width:100%}} tr.best{{background:#1d2b1d}} td,th{{padding:6px 10px;border-bottom:1px solid #333;
text-align:left;font-size:14px}} a{{color:#8ab4f8}} .msg{{padding:10px;border-radius:8px}}
h3{{margin-top:30px}}</style></head><body>{nav_html('all' if both else 'analytics')}<h2>📊 Analytics - {'both channels' if both else escape(E('PAGE_LABEL') or ('@' + PAGE if PAGE else '@digrajsir.says'))}</h2>
<p><small>Numbers from Instagram for the last 20 posts, refreshed by itself every 30 minutes - the page opens
instantly. <form method=post action=/stats_refresh style=display:inline><button style='background:#333;color:#fff;border:0;
border-radius:6px;padding:4px 10px;cursor:pointer'>🔄 Refresh now</button></form></small></p>{''.join(blocks)}</body></html>"""

@app.get("/")
def portal():
    q = load(QUEUE_FILE, {})
    pending = [(k, v) for k, v in q.items() if v.get("status") == "pending"][::-1]
    posted = [(k, v) for k, v in q.items() if v.get("status") == "posted"][::-1][:6]
    T = PORTAL_TOKEN
    def btn(qid, act, label, color):
        return (f"<form method=post action=/act style='display:inline'><input type=hidden name=t value={T}>"
                f"<input type=hidden name=a value={act}:{qid}><button style='background:{color}'>{label}</button></form>")
    cards = "".join(
        f"<div class=card><label style='float:right;font-size:13px'><input type=checkbox name=ids value='{k}' form=clearform> select</label>"
        f"<img src='/img/{k}'><p>{escape(v['text'])}</p><small>{escape(v.get('source',''))}</small><br>"
        f"<form method=post action=/caption><input type=hidden name=t value={T}><input type=hidden name=id value={k}>"
        f"<small>✍️ Caption (you can edit it):</small><textarea name=caption rows=5 style='width:100%;background:#222;color:#eee;"
        f"border:1px solid #444;border-radius:6px;padding:6px'>{escape(v.get('caption',''))}</textarea>"
        f"<small style='color:#8ab4f8'>{escape(HASHTAGS())}</small><br><button style='background:#555'>💾 Save caption</button></form>"
        f"{btn(k,'cp','✍️ New caption','#0969da')}<br><br>"
        + (f"<p>🎵 <b>{escape(v['music']['title'])}</b> - {escape(v['music']['artist'])}</p>"
           + (f"<audio controls preload=none data-max='{E("REEL_SECONDS","8")}' src='{escape(song_src(v['music']))}' style='width:100%'></audio><br><small>Plays the {E("REEL_SECONDS","8")} seconds used in the post</small>" if v['music'].get('preview') else "")
           + f"{btn(k,'mu','🎵 Change music','#6639ba')}<br><br>" if v.get("music") else
           ("<p>🎵 <i>No song yet - <a href=/music style='color:#8ab4f8'>⭐ choose your songs</a>, then click 🎵 below.</i></p>"
            + f"{btn(k,'mu','🎵 Add my song','#6639ba')}<br><br>" if music_on() else ""))
        + f"{btn(k,'ok','✅ Approve','#1a7f37')} {btn(k,'now','🚀 Post now','#0969da')} {btn(k,'re','🔄 Change','#555')} {btn(k,'no','❌ Reject','#a40e26')}</div>"
        for k, v in pending) or "<p>No cards waiting. Make some below 👇</p>"
    sched = plan()
    def song_cell(k):
        m = q[k].get("music")
        if not m: return "<small>no song</small>"
        return (f"<small>🎵 {escape(m.get('title', '?'))} - {escape(m.get('artist', ''))}</small><br>"
                f"<audio controls preload=none data-max='{E('REEL_SECONDS', '8')}' src='{escape(song_src(m))}' "
                f"style='width:220px;height:32px'></audio>")
    sched_rows = "".join(
        f"<tr><td><b>{escape(w)}</b></td><td><img src='/img/{k}' width=70 style='border-radius:6px'></td>"
        f"<td>{escape(q[k]['text'][:80])}</td><td>{song_cell(k)}</td>"
        f"<td>{btn(k,'now','🚀 Post now','#0969da')} {btn(k,'mu','🎵 Change music','#6f42c1')} "
        f"{btn(k,'unq','↩ Remove','#555')}</td></tr>" for k, w in sched)
    done = "".join(f"<li>{escape(v['text'][:90])} <small>({v.get('posted_on','')})</small></li>" for k, v in posted)
    rows = "".join(f"<tr><td>{k}</td><td><b>{v}</b></td></tr>" for k, v in _status_rows().items())
    msg = _flash.pop("msg", "") ; _flash["msg"] = ""
    form = lambda action, field: (f"<form method=post action=/{action}><input type=hidden name=t value={T}>{field}")
    return f"""<html><head><meta charset=utf-8><title>DSR Agent{(' - ' + PAGE) if PAGE else ''}</title>
<script>setInterval(function(){{var busy=[].some.call(document.querySelectorAll('audio'),function(a){{return !a.paused}})
||(document.activeElement&&/INPUT|TEXTAREA/.test(document.activeElement.tagName));if(!busy)location.reload()}},{10000 if PROGRESS["busy"] else 60000});</script>
<style>body{{font-family:sans-serif;background:#111;color:#eee;padding:24px;max-width:1100px;margin:auto}}
td{{padding:6px 14px;border-bottom:1px solid #333}} .card{{display:inline-block;vertical-align:top;width:300px;
background:#1c1c1c;border:1px solid #333;border-radius:12px;padding:10px;margin:8px}} .card img{{width:100%;border-radius:8px}}
button{{color:#fff;border:0;border-radius:6px;padding:8px 12px;cursor:pointer;font-size:14px}}
input[type=text]{{width:70%;padding:9px;border-radius:6px;border:1px solid #444;background:#222;color:#eee}}
.msg{{background:#1f3b26;padding:10px;border-radius:8px}} h3{{margin-top:28px}}</style></head><body>
{nav_html()}<h2>DSR Quotes Agent{(' - ' + escape(E('PAGE_LABEL', '@' + PAGE))) if PAGE else ''}</h2>{f"<p class=msg>{escape(msg)}</p>" if msg else ""}
<table>{rows}</table>
{(f"<p class=msg>⏳ Making samples… {escape(PROGRESS['step'])} (cards appear one by one, page refreshes every 10 s)</p>") if PROGRESS["busy"] else ""}
<h3>Waiting for approval ({len(pending)})</h3>
{form("approveall", f"<button style='background:#1a7f37' onclick=\"return confirm('Approve and schedule ALL {len(pending)} waiting cards?')\">✅ Approve all {len(pending)} waiting cards</button></form>") if pending else ""}
{(f"<form id=clearform method=post action=/clear><input type=hidden name=t value={T}>"
  f"<button name=what value=selected style='background:#6e7681'>🗑 Delete selected</button> "
  f"<button name=what value=all style='background:#a40e26' onclick=\"return confirm('Delete ALL {len(pending)} waiting cards?')\">🗑 Clear all waiting cards</button>"
  f" <small>(deleting is not the same as ❌ Reject: it doesn't teach the agent anything)</small></form>") if pending else ""}
{cards}
<h3>Make new cards</h3>
{form("idea", "<input type=text name=text placeholder='Your idea in Hinglish (mistakes OK) → English + Hindi cards'> <button style='background:#0969da'>✍️ Make cards</button></form>")}<br>
{form("exact", "<input type=text name=text placeholder='Exact words (no AI changes)'> <button style='background:#0969da'>📝 Make card</button></form>")}<br>
{form("run", "<button style='background:#8250df'>🌅 Make today's samples now</button></form>")}
<h3>Music</h3><p><a href=/music style='color:#8ab4f8'>🎵 Open the music library</a> - listen, mark ⭐ the songs you like, 🚫 the ones you never want.</p>
<h3>Telegram</h3>
{form("tgtest", "<button style='background:#229ed9'>🔧 Test Telegram</button></form>")}<br>
{form("tgresend", "<button style='background:#229ed9'>📲 Send waiting cards to Telegram</button></form>")}
<h3>Daily post limit</h3>
{form("limit", f"<input type=text name=n value='{post_limit()}' style='width:60px'> <button style='background:#555'>Save</button></form>")}
<h3>📅 Posting schedule ({len(sched)} approved)</h3>
<p>{posts_for(dt.datetime.now(IST).date())} post(s) today, {post_limit()} per day normally · first post at {nice_time(time_for(dt.datetime.now(IST).date()))} today, {nice_time(load(SETTINGS_FILE, {}).get("post_time") or E("POST_TIME", "16:00"))} normally, then every {E("POST_GAP_MIN","15")} min</p>
{form("posttime", f"Daily time: <input type=text name=hhmm value='{load(SETTINGS_FILE, {}).get('post_time') or E('POST_TIME', '16:00')}' style='width:70px'> (24h, e.g. 16:00) <button style='background:#555'>Save</button></form>")}
{form("perday", f"Posts per day: <input type=text name=n value='{post_limit()}' style='width:50px'> <button style='background:#555'>Save</button></form>")}
{form("today", f"Today only: <input type=text name=n value='{posts_for(dt.datetime.now(IST).date())}' style='width:50px'> <button style='background:#555'>Save</button></form>")}
<table>{sched_rows or "<tr><td>Nothing approved yet. Approve cards above with ✅.</td></tr>"}</table>
<h3>➕ Generate more cards</h3>
{form("more", "Make <input type=text name=n value='20' style='width:50px'> new cards (10-100) <button style='background:#8250df'>Generate</button></form>")}
<h3>Recently posted</h3><ul>{done or "<li>Nothing yet</li>"}</ul>
<p style=color:#777>Only works on this computer. Page refreshes every minute. Telegram buttons still work too.</p>
<script>document.querySelectorAll('audio').forEach(function(a){{a.addEventListener('timeupdate',function(){{
if(a.currentTime>=parseFloat(a.dataset.max||'8')){{a.pause();a.currentTime=0;}}}});}});</script></body></html>"""

def _check():
    if request.form.get("t") != PORTAL_TOKEN: return False
    return True

@app.get("/img/<qid>")
def portal_img(qid):
    item = load(QUEUE_FILE, {}).get(qid)
    return send_file(item["image"], mimetype="image/jpeg") if item else ("not found", 404)

@app.post("/tg_update")
def tg_update():
    """The main agent passes on Telegram messages meant for this page (only from this computer)."""
    if request.remote_addr not in ("127.0.0.1", "::1"): return "no", 403
    d = request.get_json(silent=True) or {}
    if d.get("key") != _fwd_key(): return "no", 403
    threading.Thread(target=handle_update, args=(d.get("update") or {},), daemon=True).start()
    return "ok"

@app.post("/act")
def portal_act():
    if not _check(): return "expired page, go back and refresh", 403
    data = request.form.get("a", "")
    threading.Thread(target=handle_decision, args=(data, "web portal")).start()
    _flash["msg"] = {"cp": "Writing a new caption… refresh in a few seconds.",
                     "mu": "Picking a different song… refresh in a few seconds.",
                     "ok": "✅ Approved - added to the posting schedule (see 📅 below).",
                     "now": "🚀 Posting now… a Reel with music takes 1-3 minutes, then refresh.",
                     "unq": "Removed from the schedule - the card is waiting again.", "re": "Making a new version… refresh in a few seconds.",
                     "no": "Rejected."}.get(data.split(":")[0], "Done.")
    time.sleep(1.5); return redirect("/")

@app.post("/idea")
def portal_idea():
    if not _check(): return "expired page, go back and refresh", 403
    t = request.form.get("text", "").strip()
    if t: threading.Thread(target=from_hinglish, args=(t, "web portal")).start()
    _flash["msg"] = "Making cards… refresh in ~10 seconds."; time.sleep(1.5); return redirect("/")

@app.post("/exact")
def portal_exact():
    if not _check(): return "expired page, go back and refresh", 403
    t = request.form.get("text", "").strip()
    if t: add_to_queue(t, "Your exact text (web portal)")
    _flash["msg"] = "Card made."; return redirect("/")

@app.post("/run")
def portal_run():
    if not _check(): return "expired page, go back and refresh", 403
    threading.Thread(target=daily_run).start()
    _flash["msg"] = "Making today's samples… refresh in ~30 seconds."; time.sleep(1.5); return redirect("/")

# ---- Your saved Instagram audios (saved_songs.json): found in Instagram's library and ⭐ starred
SAVED_SONGS = HERE / "saved_songs.json"

def import_saved_songs(report=print):
    """Find each song from saved_songs.json in Instagram's music library and ⭐ it. Only these get used."""
    import difflib
    songs = json.loads(SAVED_SONGS.read_text(encoding="utf-8")).get("songs", []) if SAVED_SONGS.exists() else []
    if not songs or not music_on(): return [], []
    fav, block, p = music_prefs()
    found, missing = [], []
    for sng in songs:
        title, artist = sng.get("title", "").strip(), sng.get("artist", "").strip()
        first_artist = artist.split(",")[0].strip()
        best, best_score = None, 0.0
        for qy in (f"{title} {first_artist}", title):
            try:
                res = search_music(qy)
            except Exception as e:
                report(f"search failed for {title}: {_hide(e)[:100]}"); res = []
            for a in res:
                ts = difflib.SequenceMatcher(None, _norm(title), _norm(a.get("title", ""))).ratio()
                ar = 1.0 if _norm(first_artist) and _norm(first_artist) in _norm(a.get("display_artist", "")) else 0.0
                sc = ts * 0.7 + ar * 0.3
                if sc > best_score: best, best_score = a, sc
            if best_score >= 0.85: break
        if best and best_score >= 0.6:
            i = str(best["audio_id"])
            fav[i] = {"title": best.get("title", title), "artist": best.get("display_artist", artist),
                      "preview": best.get("download_url", ""), "from": "saved"}
            if i in block: block.remove(i)
            found.append(f"{best.get('title', title)} - {best.get('display_artist', artist)}")
        else:
            missing.append(f"{title} - {artist}")
    save(MUSIC_PREFS, p)
    st = load(SETTINGS_FILE, {}); st["saved_songs_mtime"] = SAVED_SONGS.stat().st_mtime; save(SETTINGS_FILE, st)
    report(f"🎵 Your saved songs: found {len(found)} of {len(songs)} in Instagram's library. Only these will be used.")
    if missing: report("Not found (Instagram doesn't allow these for apps): " + "; ".join(missing))
    return found, missing

def auto_import_saved_songs():
    """At start: import again whenever saved_songs.json changed."""
    try:
        st = load(SETTINGS_FILE, {})
        few = len(music_prefs()[0]) < 6 and time.time() - st.get("saved_retry", 0) > 86400   # last time the network failed?
        if SAVED_SONGS.exists() and music_on() and (few or st.get("saved_songs_mtime") != SAVED_SONGS.stat().st_mtime):
            st["saved_retry"] = time.time(); save(SETTINGS_FILE, st)
            import_saved_songs(report=lambda m: (print(m, flush=True), tg_text(m)))
    except Exception as e:
        print("saved songs import failed:", _hide(e), flush=True)

def search_music(query):
    """Search Instagram's music by song name or artist - no filtering, you decide."""
    r = requests.get(f"https://graph.facebook.com/{GV()}/ig_audio", params={
        "audio_type": "music", "user_id": E("IG_USER_ID"), "access_token": E("IG_MUSIC_TOKEN"),
        "search_query": query}).json()
    if "error" in r: raise RuntimeError(r["error"].get("message", r))
    return [a for a in r.get("audio", r.get("data", [])) if a.get("audio_id")]

@app.post("/importsaved")
def portal_importsaved():
    if request.form.get("t") != PORTAL_TOKEN: return "expired page, go back and refresh", 403
    out = []
    import_saved_songs(report=out.append)
    _flash["msg"] = " ".join(out)[:400]
    return redirect("/music")

@app.get("/mymusic/<name>")
def portal_mymusic(name):
    f = MY_MUSIC / Path(name).name
    return send_file(f) if f.exists() else ("not found", 404)

@app.post("/mymusic_upload")
def portal_mymusic_upload():
    if request.form.get("t") != PORTAL_TOKEN: return "expired page, go back and refresh", 403
    n = 0
    for up in request.files.getlist("files"):
        if up and up.filename and up.filename.lower().endswith(AUDIO_EXT):
            add_my_song(up.filename, up.read()); n += 1
    _flash["msg"] = f"🎵 Added {n} song(s) to My music." if n else "Choose audio files (mp3, m4a, wav...)."
    return redirect("/music")

@app.post("/mymusic_remove")
def portal_mymusic_remove():
    if request.form.get("t") != PORTAL_TOKEN: return "expired page, go back and refresh", 403
    f = MY_MUSIC / Path(request.form.get("name", "")).name
    if f.exists(): f.unlink()
    return redirect("/music")

@app.get("/music")
def music_page():
    if not music_on(): return "Music is not set up (no IG_MUSIC_TOKEN).", 200
    fav, block, _ = music_prefs()
    q = request.args.get("q", "").strip()
    try:
        if q:
            results = search_music(q)
        else:
            _music_cache.update(t=time.time(), list=music_candidates()); results = _music_cache["list"]
    except Exception as e:   # still show your own songs and ⭐ list
        results, ig_err = [], f"<p style=color:#f85149>Could not load music from Instagram: {escape(_hide(e))[:200]}</p>"
    else:
        ig_err = ""
    T = PORTAL_TOKEN
    def row(a):
        i = str(a["audio_id"])
        b = lambda act, label, col: (f"<form method=post action=/musicpref style='display:inline'><input type=hidden name=t value={T}>"
                                     f"<input type=hidden name=id value='{escape(i)}'><input type=hidden name=title value='{escape(a.get('title',''))}'>"
                                     f"<input type=hidden name=artist value='{escape(a.get('display_artist',''))}'>"
                                     f"<input type=hidden name=preview value='{escape(a.get('download_url') or '')}'>"
                                     f"<input type=hidden name=a value={act}><button style='background:{col}'>{label}</button></form>")
        star = "⭐ " if i in fav else ""
        player = f"<audio controls preload=none data-max='{E('REEL_SECONDS','8')}' src='{escape(a['download_url'])}'></audio>" if a.get("download_url") else "<i>no preview</i>"
        return (f"<tr><td>{star}<b>{escape(a.get('title','?'))}</b><br><small>{escape(a.get('display_artist',''))}</small></td>"
                f"<td>{player}</td><td>{b('fav','⭐ Use','#1a7f37')} {b('block','🚫 Never','#a40e26')}"
                f"{' ' + b('unfav','Remove ⭐','#555') if i in fav else ''}</td></tr>")
    rows = "".join(row(a) for a in results[:40]) or "<tr><td>No songs found. Try another name or artist.</td></tr>"
    favs = "".join(f"<li>⭐ {escape(v.get('title','?'))} - {escape(v.get('artist',''))}</li>" for v in fav.values()) or "<li>None yet</li>"
    note = (f"✅ Only your {len(fav)} ⭐ song(s) are used, taking turns." if fav else
            "No ⭐ songs yet - search below for songs you like and tap ⭐ Use. From the first ⭐, ONLY your songs are used.")
    return f"""<html><head><meta charset=utf-8><title>Music library</title><style>body{{font-family:sans-serif;background:#111;
color:#eee;padding:24px;max-width:1100px;margin:auto}} td{{padding:8px;border-bottom:1px solid #333}}
button{{color:#fff;border:0;border-radius:6px;padding:6px 10px;cursor:pointer}}</style></head><body>
<p><a href=/ style=color:#8ab4f8>← back</a></p>
<h2>🎵 My music ({len(my_songs())})</h2>
<p><b>All your songs are used together:</b> these files + your saved Instagram songs + your ⭐ songs, one after another.
Add the songs you saved on Instagram: send the audio file to the Telegram bot, or upload here.</p>
<form method=post action=/mymusic_upload enctype=multipart/form-data><input type=hidden name=t value={PORTAL_TOKEN}>
<input type=file name=files multiple accept="audio/*,.mp3,.m4a,.wav,.aac,.ogg"> <button style='background:#1a7f37'>⬆️ Upload</button></form>
{"".join(f"<p>🎵 {escape(f.stem)} <audio controls preload=none data-max='{E('REEL_SECONDS','8')}' src='/mymusic/{escape(f.name)}'></audio> "
         f"<form method=post action=/mymusic_remove style='display:inline'><input type=hidden name=t value={PORTAL_TOKEN}>"
         f"<input type=hidden name=name value='{escape(f.name)}'><button style='background:#a40e26'>Remove</button></form></p>" for f in my_songs())}
<h2>🎵 Music library</h2><p><b>{note}</b> Blocked songs are never used.</p>
<form method=get action=/music><input type=text name=q value='{escape(q)}' placeholder='Search any song or artist on Instagram, e.g. Interstellar, Hans Zimmer, piano instrumental'
 style='width:70%;padding:9px;border-radius:6px;border:1px solid #444;background:#222;color:#eee'> <button style='background:#0969da'>🔎 Search</button></form>
<h3>Your ⭐ songs</h3>
<form method=post action=/importsaved><input type=hidden name=t value={T}><button style='background:#8250df'>🔄 Re-import my saved Instagram songs (saved_songs.json)</button></form>
<ul>{favs}</ul>{ig_err}
<h3>{("Results for: " + escape(q)) if q else "Calm tracks Instagram offers (listen and decide)"}</h3><table>{rows}</table><script>document.querySelectorAll('audio').forEach(function(a){{a.addEventListener('timeupdate',function(){{
if(a.currentTime>=parseFloat(a.dataset.max||'8')){{a.pause();a.currentTime=0;}}}});}});</script></body></html>"""

@app.post("/musicpref")
def music_pref():
    if not _check(): return "expired page, go back and refresh", 403
    fav, block, p = music_prefs()
    i, act = request.form.get("id", ""), request.form.get("a", "")
    if act == "fav":
        fav[i] = {"title": request.form.get("title", ""), "artist": request.form.get("artist", ""),
                  "preview": request.form.get("preview", "")}
        if i in block: block.remove(i)
    elif act == "unfav": fav.pop(i, None)
    elif act == "block":
        fav.pop(i, None)
        if i not in block: block.append(i)
    save(MUSIC_PREFS, p)
    back = request.referrer or "/music"
    return redirect(back if "/music" in back else "/music")

@app.post("/tgtest")
def portal_tgtest():
    if not _check(): return "expired page, go back and refresh", 403
    ok, info = tg_text("🔧 Test from the background agent: Telegram works!")
    _flash["msg"] = "✅ Telegram works - check your DSR Approvals chat." if ok else f"❌ Telegram failed: {info}"
    return redirect("/")

@app.post("/tgresend")
def portal_tgresend():
    if not _check(): return "expired page, go back and refresh", 403
    n = resend_pending_to_telegram()
    _flash["msg"] = (f"Sent {n} card(s) to Telegram. Not there? Click Test Telegram." if n else "No cards waiting.")
    return redirect("/")

def clear_cards(ids=None):
    """Remove waiting cards (all, or the given ids). Not counted as rejections."""
    n = 0
    with lock:
        q = load(QUEUE_FILE, {})
        for k, v in q.items():
            if v.get("status") == "pending" and (ids is None or k in ids):
                v["status"] = "cleared"; n += 1
        save(QUEUE_FILE, q)
    return n

@app.post("/clear")
def portal_clear():
    if not _check(): return "expired page, go back and refresh", 403
    if request.form.get("what") == "all":
        n = clear_cards()
    else:
        ids = set(request.form.getlist("ids"))
        if not ids:
            _flash["msg"] = "Tick the 'select' box on the cards you want to delete first."; return redirect("/")
        n = clear_cards(ids)
    _flash["msg"] = f"🗑 Deleted {n} card(s)."
    return redirect("/")

@app.post("/caption")
def portal_caption():
    if not _check(): return "expired page, go back and refresh", 403
    k, c = request.form.get("id", ""), request.form.get("caption", "").replace("#", "").strip()
    with lock:
        q = load(QUEUE_FILE, {})
        if k in q and c:
            q[k]["caption"] = c; save(QUEUE_FILE, q); _flash["msg"] = "💾 Caption saved."
    if c: remember_caption("liked", c)
    return redirect("/")

@app.post("/approveall")
def portal_approveall():
    if not _check(): return "expired page, go back and refresh", 403
    n = approve_all("web portal")
    _flash["msg"] = f"✅ {n or 0} card(s) approved and scheduled - see 📅 below."
    return redirect("/")

@app.post("/posttime")
def portal_posttime():
    if not _check(): return "expired page, go back and refresh", 403
    v = request.form.get("hhmm", "").strip()
    if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", v):
        set_time(None, f"{int(v.split(':')[0]):02d}:{v.split(':')[1]}"); _flash["msg"] = f"⏰ Posts now go at {nice_time(time_for(dt.date(2000,1,1)))} every day."
    else:
        _flash["msg"] = "Write the time like 16:00 or 09:30."
    return redirect("/")

@app.post("/perday")
def portal_perday():
    if not _check(): return "expired page, go back and refresh", 403
    n = request.form.get("n", "")
    if n.isdigit() and 1 <= int(n) <= 25:
        st = load(SETTINGS_FILE, {}); st["daily_post_limit"] = int(n); save(SETTINGS_FILE, st)
        _flash["msg"] = f"Now {n} post(s) per day."
    return redirect("/")

@app.post("/today")
def portal_today():
    if not _check(): return "expired page, go back and refresh", 403
    n = request.form.get("n", "")
    if n.isdigit() and 0 <= int(n) <= 25:
        set_today(int(n)); _flash["msg"] = f"Today: {n} post(s). Tomorrow goes back to {post_limit()}."
    return redirect("/")

@app.post("/more")
def portal_more():
    if not _check(): return "expired page, go back and refresh", 403
    n = request.form.get("n", "20")
    n = int(n) if n.isdigit() else 20
    threading.Thread(target=daily_run, args=(n,)).start()
    _flash["msg"] = f"Making {max(1, min(100, n))} new cards… they appear one by one."; time.sleep(1.5); return redirect("/")

@app.post("/limit")
def portal_limit():
    if not _check(): return "expired page, go back and refresh", 403
    n = request.form.get("n", "")
    if n.isdigit() and 1 <= int(n) <= 25:
        st = load(SETTINGS_FILE, {}); st["daily_post_limit"] = int(n); save(SETTINGS_FILE, st)
        _flash["msg"] = f"Now up to {n} posts per day."
    return redirect("/")

# ---------------------------------------------------------------- posting schedule
# You decide: posts per day (/limit 2) and "today only" (/today 4). First post at POST_TIME (08:00),
# the next ones POST_GAP_MIN (15) minutes apart. Approved cards post in the order you approved them.
def posts_for(day):
    over = load(SETTINGS_FILE, {}).get("day_override", {})
    return int(over.get(day.isoformat(), post_limit()))

def set_today(n):
    st = load(SETTINGS_FILE, {}); st.setdefault("day_override", {})[dt.datetime.now(IST).date().isoformat()] = int(n)
    st["day_override"] = dict(list(st["day_override"].items())[-30:]); save(SETTINGS_FILE, st)

def time_for(day):
    """Posting time for that day: your special time for that day, else your daily time, else 4 PM."""
    st = load(SETTINGS_FILE, {})
    return (st.get("time_override", {}).get(day.isoformat()) or st.get("post_time") or
            (E("POST_TIMES", "").split(",")[0].strip() if E("POST_TIMES") else "") or E("POST_TIME", "16:00"))

def nice_time(hhmm):
    return dt.datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")

def set_time(days, hhmm):
    st = load(SETTINGS_FILE, {})
    if days is None:
        st["post_time"] = hhmm
    else:
        ov = st.setdefault("time_override", {})
        for d in days: ov[d.isoformat()] = hhmm
        st["time_override"] = dict(sorted(ov.items())[-90:])
    save(SETTINGS_FILE, st)

def slot_times(day):
    st = load(SETTINGS_FILE, {}); n = posts_for(day)
    fixed = [t.strip() for t in E("POST_TIMES", "").split(",") if t.strip()]
    if fixed and not st.get("time_override", {}).get(day.isoformat()) and not st.get("post_time"):
        out = [dt.datetime(day.year, day.month, day.day, *map(int, t.split(":")), tzinfo=IST) for t in fixed][:n]
        while len(out) < n: out.append(out[-1] + dt.timedelta(minutes=int(E("POST_GAP_MIN", "15"))))
        return out
    hh, mm = map(int, time_for(day).split(":"))
    start = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)
    gap = int(E("POST_GAP_MIN", "15"))
    return [start + dt.timedelta(minutes=gap * i) for i in range(n)]

def posted_on(day):
    return sum(1 for x in load(QUEUE_FILE, {}).values() if x.get("posted_on") == day.isoformat())

def plan():
    """[(qid, 'Tue 09 Dec, 08:00 AM'), ...] for every approved card, in posting order."""
    q = load(QUEUE_FILE, {})
    queue = sorted([k for k, v in q.items() if v.get("status") == "scheduled"], key=lambda k: q[k].get("sched_order", 0))
    out, now, day, i = [], dt.datetime.now(IST), dt.datetime.now(IST).date(), 0
    while i < len(queue) and len(out) < 1000:
        slots = slot_times(day)
        free = slots[posted_on(day):] if day == now.date() else slots
        if day == now.date() and now.hour >= 23: free = []
        for t in free:
            if i >= len(queue): break
            label = ("today " if day == now.date() else t.strftime("%a %d %b, ")) + t.strftime("%I:%M %p")
            if day == now.date() and t < now: label = "today (now - catching up)"
            out.append((queue[i], label)); i += 1
        day += dt.timedelta(days=1)
    return out

def poster():
    """Posts the next approved card when a slot is due. If the computer was off, it catches up the same day."""
    last_post = 0
    while True:
        try:
            now = dt.datetime.now(IST); today = now.date()
            if not (E("IG_USER_ID") and E("IG_ACCESS_TOKEN")):      # page's Instagram keys not added yet
                time.sleep(60); continue
            due = [t for t in slot_times(today) if t <= now]
            gap = int(E("POST_GAP_MIN", "15")) * 60
            if len(due) > posted_on(today) and now.hour < 23 and time.time() - last_post >= min(gap, 600):
                nxt = plan()
                if nxt:
                    qid = nxt[0][0]
                    with lock:
                        q = load(QUEUE_FILE, {}); q[qid]["status"] = "pending"; q[qid]["_force"] = True; save(QUEUE_FILE, q)
                    handle_decision(f"now:{qid}", "schedule")
                    last_post = time.time()
                    left = sum(1 for x in load(QUEUE_FILE, {}).values() if x.get("status") == "scheduled")
                    days = left / max(1, post_limit())
                    if left and days <= 2:
                        notify(f"📉 Only {left} approved card(s) left ({days:.0f} day(s)). Send /more 20 to make new ones.")
                    elif not left:
                        notify("📭 The queue is empty after this post. Send /more 20 or click 'Generate more' in the portal.")
        except Exception as e:
            print("poster error:", _hide(e), flush=True)
            if time.time() - _poster_err["t"] > 3600:
                _poster_err["t"] = time.time()
                notify(f"⚠️ The auto-poster hit an error: {_hide(e)[:150]}\nSend: post kyu nahi gaya")
        time.sleep(30)

_poster_err = {"t": 0}

def note_try(result):
    st = load(SETTINGS_FILE, {}); st["last_post_try"] = dt.datetime.now(IST).strftime("%d %b %I:%M %p") + " - " + result
    save(SETTINGS_FILE, st)

WHY_WORDS = ("post kyu nahi", "post kyun nahi", "post kyon nahi", "post nahi gaya", "post nahi gayi", "post nahi ja",
             "post nahi ho", "kyu nahi gaya", "kyun nahi gaya", "kyu nahi gayi", "not posting", "not sending the post",
             "why no post", "why not post", "post not going", "post nahi aaya", "post nahi hua")

def why_no_post(check_instagram=True):
    """A plain answer to 'why didn't it post?'."""
    now = dt.datetime.now(IST); today = now.date()
    q = load(QUEUE_FILE, {})
    sched = sum(1 for x in q.values() if x.get("status") == "scheduled")
    waiting = sum(1 for x in q.values() if x.get("status") == "pending")
    done, n, tm = posted_on(today), posts_for(today), time_for(today)
    due = len([t for t in slot_times(today) if t <= now])
    lines = [f"🕐 Now: {now.strftime('%I:%M %p')}",
             f"📅 Today: {n} post(s) at {nice_time(tm)} · posted so far: {done}",
             f"✅ Approved cards in the queue: {sched} · waiting for your approval: {waiting}"]
    last = load(SETTINGS_FILE, {}).get("last_post_try")
    if last: lines.append(f"🧾 Last try: {last}")
    reasons = []
    if n == 0: reasons.append("Today is set to 0 posts (day off). Send: aaj 1 post")
    elif sched == 0:
        reasons.append("No APPROVED cards, so there is nothing to post. Approve cards (✅) or send: sab approve kar do"
                       + (f" ({waiting} are waiting)" if waiting else ". Send: 10 quote banao"))
    elif done >= n: reasons.append(f"Today's {n} post(s) are already done. Next post: {(plan() or [('', 'soon')])[0][1]}")
    elif due == 0: reasons.append(f"It's not time yet - today's first post goes at {nice_time(tm)}.")
    elif now.hour >= 23: reasons.append("It's after 11 PM, so it waits for tomorrow.")
    else: reasons.append("It should be posting now - it tries every 10 minutes.")
    if last and "FAILED" in last: reasons.append("The last try FAILED (see 'Last try' above).")
    if check_instagram:
        try:
            r = requests.get(f"https://graph.facebook.com/{GV()}/{E('IG_USER_ID')}", params={
                "fields": "username", "access_token": E("IG_ACCESS_TOKEN")}, timeout=20).json()
            lines.append(f"📸 Instagram login: OK (@{r['username']})" if "username" in r else
                         f"📸 Instagram login: ❌ {r.get('error', {}).get('message', r)}")
            if "username" not in r: reasons.append("Instagram is not accepting the login token - send me (Claude) this message.")
        except Exception as e:
            lines.append(f"📸 Instagram check failed: {_hide(e)[:100]}")
        if music_on():
            try:
                ok, days, msg = music_token_info()
                lines.append(f"🎵 Music token: {'OK, ' + str(days) + ' days left' if ok else '❌ ' + msg}")
            except Exception as e:
                lines.append(f"🎵 Music token check failed: {_hide(e)[:80]}")
    return "🔍 Why no post?\n" + "\n".join(lines) + "\n\n👉 " + "\n👉 ".join(reasons)

def scheduler():
    """Daily: make new samples only when the approved queue is running low."""
    hh, mm = map(int, E("DAILY_TIME_IST", "09:00").split(":"))
    last = None
    while True:
        now = dt.datetime.now(IST)
        if (now.hour, now.minute) == (hh, mm) and last != now.date():
            last = now.date()
            waiting = sum(1 for x in load(QUEUE_FILE, {}).values() if x.get("status") == "pending")
            if waiting < int(E("MAX_WAITING", "25")):          # fresh cards every morning to choose from
                threading.Thread(target=daily_run).start()
        time.sleep(30)

# ---------------------------------------------------------------- keeping itself healthy (no commands needed)
CODE_FILES = [HERE / "agent.py", HERE / "render.py"]

def _code_stamp():
    return tuple(f.stat().st_mtime for f in CODE_FILES if f.exists())

def reassign_music(only_repeats=True):
    """Waiting/approved cards get songs again from the FULL list, one after another (fixes old repeats)."""
    pool = all_my_songs()
    if len(pool) < 2: return 0
    q = load(QUEUE_FILE, {}); n = 0
    for k, v in q.items():
        if v.get("status") in ("pending", "scheduled"):
            info = attach_music(k, v["text"]); n += bool(info)
    return n

def tg_buttons(msg, rows):
    """A Telegram message with tap buttons. rows = [[(label, data), ...], ...]"""
    if not E("TELEGRAM_BOT_TOKEN"): return False
    kb = {"inline_keyboard": [[{"text": l, "callback_data": d} for l, d in row] for row in rows]}
    try:
        return any([requests.post(f"{TG}/sendMessage", data={"chat_id": chat, "text": msg,
                    "reply_markup": json.dumps(kb)}, timeout=30).json().get("ok", False) for chat in CHAT_IDS()])
    except Exception as e:
        print("TELEGRAM BUTTONS FAILED:", _hide(e), flush=True); return False

def approval_reminder(now=None):
    """Keeps reminding on Telegram while cards wait for approval:
    every REMIND_EVERY_MIN (default 120) minutes from 9 AM to 9 PM, and every 30 minutes in the
    2 hours before today's post time if today's post has no approved card. Returns the message sent (or None)."""
    now = now or dt.datetime.now(IST); today = now.date()
    q = load(QUEUE_FILE, {})
    waiting = sum(1 for x in q.values() if x.get("status") == "pending")
    if not waiting: return None
    sched = sum(1 for x in q.values() if x.get("status") == "scheduled")
    need = max(0, posts_for(today) - posted_on(today))
    hh, mm = map(int, time_for(today).split(":"))
    post_at = dt.datetime(today.year, today.month, today.day, hh, mm, tzinfo=IST)
    urgent = need > sched and post_at - dt.timedelta(hours=2) <= now <= post_at + dt.timedelta(hours=3)
    if not urgent and not 9 <= now.hour < 21: return None          # no messages at night
    every = 30 if urgent else int(E("REMIND_EVERY_MIN", "120"))
    st = load(SETTINGS_FILE, {})
    try: last = dt.datetime.fromisoformat(st.get("last_reminder", ""))
    except Exception: last = None
    if last and now - last < dt.timedelta(minutes=every): return None
    st["last_reminder"] = now.isoformat(); save(SETTINGS_FILE, st)
    if urgent:
        msg = (f"⚠️ Today's post at {nice_time(time_for(today))} can't go: no card is approved yet.\n"
               f"{waiting} card(s) are waiting for you.")
    else:
        msg = f"🔔 {waiting} card(s) are waiting for your approval. ({sched} approved and scheduled.)"
    msg += "\nTap ✅ on the cards you like, or approve all of them here:"
    sfx = f"@{PAGE}" if PAGE else ""
    if PAGE: msg = f"[{E('PAGE_LABEL', '@' + PAGE)}] " + msg
    tg_buttons(msg, [[("✅ Approve all", "all:ok" + sfx), ("📲 Show me the cards", "all:show" + sfx)]])
    return msg

def caretaker():
    """Every few minutes: restart on new code, fill missing captions, warn if nothing is approved."""
    stamp = _code_stamp(); last_caps = 0
    while True:
        time.sleep(60)
        try:
            if _code_stamp() != stamp:      # update.ps1 or the auto-update task brought new code
                tg_text("🔄 New version downloaded - restarting in a moment. You'll get a self-test message.")
                print("new code on disk - restarting", flush=True); time.sleep(3); os._exit(0)
            approval_reminder()
            if time.time() - last_caps > 1800 and has_ai():   # captions the AI couldn't write earlier
                last_caps = time.time()
                q = load(QUEUE_FILE, {})
                for k, v in q.items():
                    if v.get("status") in ("pending", "scheduled") and len((v.get("caption") or "").strip()) < 20:
                        c = write_caption(v["text"])
                        with lock:
                            qq = load(QUEUE_FILE, {}); qq[k]["caption"] = c; save(QUEUE_FILE, qq)
        except Exception as e:
            print("caretaker:", _hide(e), flush=True)

def unique_songs_once():
    """Once: every already-approved card gets its own random song (no repeats)."""
    st = load(SETTINGS_FILE, {})
    if st.get("unique_songs_v1"): return
    q = load(QUEUE_FILE, {}); n = 0
    for k, v in sorted(q.items(), key=lambda kv: kv[1].get("sched_order", 0)):
        if v.get("status") == "scheduled" and give_unique_song(k): n += 1
    st = load(SETTINGS_FILE, {}); st["unique_songs_v1"] = True; save(SETTINGS_FILE, st)
    if n: tg_text(f"🎵 Done: each of your {n} approved posts now has its own different song (picked at random).")

def rerender_if_look_changed():
    """If this channel's font/colours changed, redraw the cards still waiting or approved (same text)."""
    sig = "|".join(E(k, "") for k in ("CARD_THEME", "CARD_FONT", "CARD_FONT_BOLD", "CARD_NAME", "CARD_HANDLE", "DESIGNS"))
    st = load(SETTINGS_FILE, {})
    if st.get("look_sig") == sig: return
    q = load(QUEUE_FILE, {}); n = 0
    for k, v in q.items():
        if v.get("status") in ("pending", "scheduled") and v.get("image"):
            try:
                make_image(v["text"], Path(v["image"])); n += 1
                for f in (Path(v["image"]).with_suffix(".mp4"),): f.unlink(missing_ok=True)
            except Exception as e: print("redraw failed:", _hide(e), flush=True)
    st = load(SETTINGS_FILE, {}); st["look_sig"] = sig; save(SETTINGS_FILE, st)
    if n and st.get("look_sig_seen"): tg_text(f"🎨 New look: redrew {n} waiting/approved card(s).")
    st["look_sig_seen"] = True; save(SETTINGS_FILE, st)

def fix_music_once():
    """When the song list grows (e.g. saved songs imported), give waiting cards songs from the whole list."""
    n = len(all_my_songs()); st = load(SETTINGS_FILE, {})
    if n >= 3 and st.get("music_pool_size") != n:
        st["music_pool_size"] = n; save(SETTINGS_FILE, st)
        k = reassign_music()
        if k: tg_text(f"🎵 Songs re-chosen for {k} waiting card(s) from all your {n} songs - no more same 2 songs.")

# ---------------------------------------------------------------- command-line tests
def _hide(msg):
    msg = str(msg)
    for k in ("TELEGRAM_BOT_TOKEN", "IG_ACCESS_TOKEN", "IG_MUSIC_TOKEN", "GEMINI_API_KEY", "ANTHROPIC_API_KEY",
              "YOUTUBE_API_KEY", "IMGBB_API_KEY", "WHATSAPP_TOKEN"):
        if E(k): msg = msg.replace(E(k), "***")
    return msg[:300]

def self_test(send=True):
    """Runs on this computer every time the agent starts (also after update.ps1) and reports on Telegram."""
    res = []
    def chk(name, fn):
        try: res.append(f"✅ {name}: {fn()}")
        except Exception as e: res.append(f"❌ {name}: {_hide(e)[:90]}")
    def card():
        p = OUT / "_selftest.jpg"
        render("You can start late and still win.\nYou just can't keep waiting.", p)
        return "ban raha hai"
    def hinglish():
        tests = {"aaj 4 post": "today", "kal 5 pm": "time", "100 quote banao": "more", "gaana badlo": "mu"}
        bad = [k for k, v in tests.items() if understand(k)[0] != v]
        if bad or not is_style_msg("is tarah ke dalo"): raise RuntimeError("samajh nahi aaya: " + ", ".join(bad))
        return "samajh raha hai"
    def songs():
        n = len(all_my_songs())
        if not n: raise RuntimeError("koi song nahi mila")
        saved = len(json.loads(SAVED_SONGS.read_text(encoding="utf-8")).get("songs", [])) if SAVED_SONGS.exists() else 0
        if n < 5: raise RuntimeError(f"sirf {n} song mile - Instagram ne saved songs nahi diye. Telegram pe song FILE bhejo 📎")
        return f"{n} songs baari-baari chalenge (saved list mein {saved})"
    def token():
        if not music_on(): raise RuntimeError("music token nahi hai")
        ok, days, msg = music_token_info()
        if not ok: raise RuntimeError(msg)
        return f"{days} din baaki" if days is not None else "OK"
    def style():
        g, b = style_examples()
        return f"{len(g)} pasand wale, {len(b)} na-pasand examples yaad hain"
    chk("Card", card); chk("Hinglish", hinglish); chk("Songs", songs); chk("Music token", token); chk("Style", style)
    msg = "🟢 Agent chalu ho gaya. Self-test:\n" + "\n".join(res) + "\n\nMenu: /help"
    print(msg, flush=True)
    if send: tg_text(msg)
    return res

def cli_check():
    results = []
    def test(name, fn):
        try:
            results.append(("PASS", name, fn()))
        except Exception as e:
            results.append(("FAIL", name, _hide(e)))
        print(f"[{results[-1][0]}] {name}: {results[-1][2]}", flush=True)

    def t_telegram():
        me = requests.get(f"{TG}/getMe", timeout=20).json()
        if not me.get("ok"): raise RuntimeError(me.get("description", me))
        r = requests.post(f"{TG}/sendMessage", data={"chat_id": ADMIN_CHAT(),
                          "text": "✅ Test message from the computer. Telegram works!"}, timeout=20).json()
        if not r.get("ok"): raise RuntimeError("bot OK but can't message you: " + r.get("description", "") +
                                               " (send /start to your bot, and check TELEGRAM_CHAT_ID)")
        return f"bot @{me['result']['username']} sent you a test message"
    def t_instagram():
        host = E("IG_API_HOST", "graph.facebook.com")
        r = requests.get(f"https://{host}/v21.0/{E('IG_USER_ID')}", params={
            "fields": "username", "access_token": E("IG_ACCESS_TOKEN")}, timeout=20).json()
        if "username" not in r: raise RuntimeError(r.get("error", {}).get("message", r))
        return f"connected to @{r['username']} (nothing was posted)"
    def t_ai():
        if not has_ai(): raise RuntimeError("no GEMINI_API_KEY / ANTHROPIC_API_KEY (free mode uses the quote bank)")
        print("       (asking the AI, can take up to 1 minute if it is busy...)", flush=True)
        return "AI replied: " + ai("Reply with exactly: AI works")[:40]
    def t_youtube():
        if not E("YOUTUBE_API_KEY"): raise RuntimeError("no YOUTUBE_API_KEY")
        h = CHANNELS["use_for_dsr_quotes"][0]
        if not uploads_playlist(h): raise RuntimeError(f"could not read channel {h} (check the key / API enabled)")
        return f"read channel {h}"
    def t_image():
        p = OUT / "_test.jpg"; render("Test image - not posted", p)
        return "uploaded test image: " + public_url(p)
    def t_music():
        if not music_on(): raise RuntimeError("no IG_MUSIC_TOKEN yet (posts go out as photos without music)")
        ok, days, msg = music_token_info()
        if not ok: raise RuntimeError("music token: " + msg)
        if days is not None and days < 2:
            raise RuntimeError(f"music token is the SHORT one ({msg}) - click Extend Access Token and use the long one")
        import imageio_ffmpeg; imageio_ffmpeg.get_ffmpeg_exe()
        c = music_candidates()
        if not c: raise RuntimeError("Instagram returned no music")
        return f"{len(c)} calm tracks available; token {msg}"
    def t_status():
        r = requests.get(f"http://127.0.0.1:{E('PORT', '2115')}/", timeout=5)
        if r.status_code != 200: raise RuntimeError(f"HTTP {r.status_code} - see agent.log")
        return f"http://localhost:{E('PORT', '2115')} is up (background agent running)"

    print("\nDSR Quotes Agent - connection test\n" + "-" * 40)
    for name, fn in [("Telegram", t_telegram), ("Instagram", t_instagram), ("AI", t_ai),
                     ("YouTube", t_youtube), ("Image upload", t_image), ("Music", t_music), ("Background agent", t_status)]:
        test(name, fn)
    bad = [r for r in results if r[0] == "FAIL"]
    print("-" * 40 + ("\nALL GOOD!" if not bad else f"\n{len(bad)} problem(s) above - send them to Claude (keys are hidden)."))

def cli_lastposts():
    """Asks Instagram what the last posts really are: photo or Reel, and whether a song is attached."""
    q = load(QUEUE_FILE, {})
    posted = [v for v in q.values() if v.get("status") == "posted" and v.get("ig_media_id")][-5:]
    print("\nYour last posts (as Instagram sees them)\n" + "-" * 40)
    if not posted: return print("No posts found yet.")
    for v in posted:
        mid = v["ig_media_id"]
        info = {}
        for host, tok in (("graph.facebook.com", E("IG_MUSIC_TOKEN")), (E("IG_API_HOST", "graph.facebook.com"), E("IG_ACCESS_TOKEN"))):
            if not tok: continue
            try:
                info = requests.get(f"https://{host}/{GV()}/{mid}", params={
                    "fields": "media_type,media_product_type,permalink,timestamp", "access_token": tok}).json()
                if "error" not in info: break
            except Exception as e:
                info = {"error": {"message": _hide(e)}}
        kind = info.get("media_product_type") or info.get("media_type") or "?"
        song = v.get("music", {}).get("title") if v.get("music") else None
        print(f"* {v.get('posted_on','?')}  {v['text'][:50]}")
        if "error" in info:
            print(f"    could not check: {_hide(info['error'].get('message', info))}")
        else:
            print(f"    posted as: {'REEL (video)' if kind == 'REELS' else 'PHOTO - no music possible' if kind in ('IMAGE', 'FEED') else kind}"
                  f"   song chosen: {song or 'none'}   {info.get('permalink', '')}")
    print("-" * 40 + "\nIf it says PHOTO, the music part failed - run: python agent.py --reeltest")

def cli_reeltest():
    """Goes through every step of a music Reel but does NOT publish anything."""
    print("\nMusic Reel test (nothing will be posted)\n" + "-" * 40, flush=True)
    if not music_on():
        return print("No IG_MUSIC_TOKEN in .env - posts go out as photos without music.")
    try:
        ok, days, msg = music_token_info(); print("  token:", msg, flush=True)
        if not ok: return print("-" * 40 + "\nFAILED: the music token is not valid. Make a new 60-day one (Generate → Extend).")
        if days is not None and days < 2: print("  WARNING: this is the SHORT token. Click 'Extend Access Token' and use the long one.", flush=True)
    except Exception as e:
        print("  token check failed:", _hide(e), flush=True)
    p = OUT / "_reeltest.jpg"; render("Music test - this is not posted.", p)
    try:
        post_reel(p, "test", "Music test", publish_it=False, step=lambda m: print("  " + m, flush=True))
        print("-" * 40 + "\nALL STEPS OK - music Reels should work. Nothing was posted.")
    except Exception as e:
        print("-" * 40 + "\nFAILED: " + _hide(e) + "\nSend this message to Claude.")

def cli_status():
    q = load(QUEUE_FILE, {})
    for st in ("pending", "posted", "rejected", "changed"):
        print(f"{st:>9}: {sum(1 for x in q.values() if x.get('status') == st)}")
    print("\nLast 5:")
    for k, v in list(q.items())[-5:]:
        print(f"  [{v['status']}] {v['text'][:70]}")

if __name__ == "__main__":
    try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception: pass
    a = sys.argv[1:]
    if a:
        cmd, text = a[0], " ".join(a[1:]).strip()
        if cmd == "--check":   cli_check()
        elif cmd == "--run":    daily_run(); print("Done - check Telegram.")
        elif cmd == "--idea":   from_hinglish(text, "computer"); print("Done - check Telegram.")
        elif cmd == "--exact":  add_to_queue(text, "computer"); print("Done - check Telegram.")
        elif cmd == "--status": cli_status()
        elif cmd == "--reeltest": cli_reeltest()
        elif cmd == "--lastposts": cli_lastposts()
        elif cmd == "--importsongs": import_saved_songs()
        elif cmd == "--selftest": self_test(send=False)
        elif cmd == "--why": print(why_no_post())
        else: print("Use: --check | --reeltest | --lastposts | --run | --idea \"text\" | --exact \"text\" | --status")
        sys.exit(0)
    if port_busy(int(E("PORT", "2115"))):
        print(f"Another copy is already running on port {E('PORT', '2115')} - this one stops.", flush=True)
        time.sleep(60); sys.exit(0)
    if E("TELEGRAM_BOT_TOKEN") and not PAGE: threading.Thread(target=telegram_loop, daemon=True).start()
    if not PAGE: threading.Thread(target=run_pages, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=poster, daemon=True).start()
    with lock:   # remove any broken cards made by older versions
        q = load(QUEUE_FILE, {}); bad = 0
        for k, v in q.items():
            if v.get("status") == "pending" and not looks_clean(v.get("text", "")):
                v["status"] = "rejected"; bad += 1
        if bad: save(QUEUE_FILE, q); print(f"removed {bad} broken card(s)", flush=True)
    threading.Thread(target=lambda: (time.sleep(25), self_test()), daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(20), token_watch()), daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(15), auto_import_saved_songs(), fix_music_once(),
                                     unique_songs_once()), daemon=True).start()
    threading.Thread(target=caretaker, daemon=True).start()
    threading.Thread(target=stats_loop, daemon=True).start()
    threading.Thread(target=rerender_if_look_changed, daemon=True).start()
    port = int(E("PORT", "2115"))
    host = "0.0.0.0" if E("WHATSAPP_TOKEN") else "127.0.0.1"  # status page: this computer only
    print(dt.datetime.now(IST).strftime("%d %b %H:%M"), f"DSR agent running. Status page: http://localhost:{port}", flush=True)
    app.run(host=host, port=port, load_dotenv=False)   # Flask must NOT re-load the main .env (2nd page safety)
