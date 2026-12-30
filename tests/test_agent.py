import json, datetime as dt
import pytest
from PIL import Image
import agent, render

# ---------------- cards ----------------
QUOTES = [
    "Short one.",
    "Discipline will cost you a few parties, a few friends and a lot of sleep. Regret will cost you the next 40 years. Pick one.",
    "You can start late and still win.\nYou can fail twice and still win.\nYou just can't keep waiting to feel ready.",
    " ".join(["Every word here is long enough to test wrapping on the card properly."] * 6),   # ~66 words
]

@pytest.mark.parametrize("q", QUOTES)
def test_card_fits_inside_safe_area(tmp_path, q):
    out = tmp_path / "c.jpg"; render.render(q, out)
    im = Image.open(out).convert("L"); w, h = im.size
    assert (w, h) == (1080, 1350)
    rows = [y for y in range(h) if im.crop((0, y, w, y + 1)).getextrema()[1] > 60]
    # Instagram's grid shows the middle 3:4 (1080x1440 -> crops ~ 45px top/bottom of 1350): keep text well inside
    assert rows[0] > 100 and rows[-1] < h - 100, (rows[0], rows[-1])

def test_stacked_lines_keep_their_breaks():
    got = agent.parse_lines('["You can lose.\\nYou can rebuild.\\nYou just cannot quit.", "1. \\"Short and sharp line here.\\""]')
    assert got == ["You can lose.\nYou can rebuild.\nYou just cannot quit.", "Short and sharp line here."]

def test_code_like_text_never_becomes_a_card():
    assert agent.parse_lines('["{\'rank\': 1, \'line\': \'Good line about life here.\'}", "json: {x}"]') == ["Good line about life here."]

# ---------------- Hinglish commands ----------------
@pytest.mark.parametrize("text,act", [
    ("aaj 4 post", "today"), ("roz 2 post", "perday"), ("kal 3 post", "tomorrow"),
    ("100 quote banao", "more"), ("agle 5 din 3 post", "range"), ("kal 5 pm", "time"),
    ("aaj raat 8 baje dalo", "time"), ("agle 3 din 2 baje", "time"), ("roz 4 pm", "time"),
    ("caption change karo", "cp"), ("gaana badlo", "mu"), ("hatao", "no"), ("ok", "ok"),
    ("schedule dikhao", "schedule"), ("kal post nahi", "date"),
])
def test_understand(text, act):
    assert agent.understand(text)[0] == act

def test_default_time_is_4pm():
    assert agent.time_for(dt.date.today() + dt.timedelta(days=30)) == "16:00"

def test_night_time_is_pm():
    assert agent.parse_time(" aaj raat 8 baje ")[0] == "20:00"

# ---------------- "is tarah ke dalo" learning ----------------
@pytest.mark.parametrize("t", ["is tarah ke dalo", "istrah ke dalo", "isi tarah ke aur banao", "aise hi banao",
                               "aise mat banao", "is tarah ke mat dalo", "style dikhao", "style reset",
                               "is tarah ke dalo:\n1. one\n2. two"])
def test_style_messages_are_recognised(t):
    assert agent.is_style_msg(t)

@pytest.mark.parametrize("t", ["aaj 4 post", "hatao", "life mein aise hi chalta rehta hai jab tak tum khud kuch badalne ka faisla nahi karte bhai"])
def test_normal_messages_are_not_style(t):
    assert not agent.is_style_msg(t)

def test_pasted_examples_are_learned_and_used(sandbox):
    msg = "is tarah ke dalo:\n1. You are not tired. You are just bored of doing the same thing.\n2. Comfort costs more than effort. You just pay later."
    agent.style_reply({}, msg)
    good, bad = agent.style_examples()
    assert len(good) == 2 and not bad
    assert "You just pay later" in agent.voice_now()
    assert any("Samajh gaya" in m for m in sandbox)

def test_example_after_colon_on_one_line():
    ex = agent.style_examples_from({}, "is tarah ke dalo: Nobody remembers your excuses. They remember what you did.")
    assert ex == ["Nobody remembers your excuses. They remember what you did."]

def test_reply_to_card_teaches_that_card(sandbox):
    q = {"abcd1234": {"text": "Being average is not free. You pay for it every month.", "status": "pending", "tg_msg": 77}}
    agent.save(agent.QUEUE_FILE, q)
    agent.style_reply({"reply_to_message": {"message_id": 77}}, "is tarah ke aur banao")
    assert agent.style_examples()[0] == ["Being average is not free. You pay for it every month."]

def test_not_like_this_is_learned_as_bad(sandbox):
    agent.style_reply({}, "aise mat banao:\nSuccess comes to those who work hard and never give up.")
    assert agent.style_examples()[1] and agent.too_close_to_rejected("Success comes to those who work hard and never give up.")

def test_no_example_asks_politely(sandbox):
    agent.style_reply({}, "is tarah ke dalo")
    assert "Kaunsa" in sandbox[-1] and not agent.style_examples()[0]

def test_new_lines_never_copy_examples():
    assert agent.copies_example("Nobody is coming to save your career. Not your parents, not your teacher, not luck. Accept it and grow faster.")
    assert not agent.copies_example("Your phone is not the problem. Your empty evening is.")

# ---------------- music ----------------
def test_saved_songs_file_is_valid():
    songs = json.loads((agent.HERE / "saved_songs.json").read_text(encoding="utf-8"))["songs"]
    assert len(songs) >= 19 and all(s.get("title") for s in songs)

def test_all_songs_are_used_in_turn():
    agent.MY_MUSIC.mkdir()
    for i in range(2): (agent.MY_MUSIC / f"song{i}.mp3").write_bytes(b"x")
    agent.save(agent.MUSIC_PREFS, {"fav": {str(100 + i): {"title": f"Saved {i}", "artist": "A"} for i in range(19)}, "block": []})
    pool = agent.all_my_songs()
    assert len(pool) == 21
    picks = [agent.pick_music("q")["audio_id"] for _ in range(21)]
    assert len(set(picks)) == 21          # every song once before any repeat

# ---------------- secrets ----------------
def test_tokens_are_hidden_in_errors(monkeypatch):
    monkeypatch.setenv("IG_MUSIC_TOKEN", "SECRETTOKEN123456")
    assert "SECRETTOKEN123456" not in agent._hide("bad token SECRETTOKEN123456")

def test_self_test_runs_offline(monkeypatch):
    monkeypatch.setattr(agent, "music_on", lambda: False)
    res = agent.self_test(send=False)
    assert res[0].startswith("✅ Card") and res[1].startswith("✅ Hinglish")

# ---------------- "why no post?" ----------------
def _card(status, **kw):
    return dict({"text": "A line long enough to be a card.", "status": status, "image": "x.jpg"}, **kw)

def test_why_no_approved_cards():
    agent.save(agent.QUEUE_FILE, {"a1": _card("pending")})
    r = agent.why_no_post(check_instagram=False)
    assert "No APPROVED cards" in r and "1 are waiting" in r

def test_why_day_off():
    agent.set_today(0)
    assert "day off" in agent.why_no_post(check_instagram=False)

def test_why_shows_last_failure():
    agent.save(agent.QUEUE_FILE, {"a1": _card("scheduled", sched_order=1)})
    agent.note_try("FAILED - Invalid OAuth access token")
    r = agent.why_no_post(check_instagram=False)
    assert "Invalid OAuth" in r and "FAILED" in r

@pytest.mark.parametrize("t", ["its not sending the post why", "post kyu nahi gaya", "aaj post nahi gayi"])
def test_why_words(t):
    assert agent._has(" " + t + " ", *agent.WHY_WORDS)

def test_scheduled_card_is_posted_when_due(monkeypatch):
    """The poster's path: a due slot + an approved card -> publish is called and the card is marked posted."""
    agent.save(agent.QUEUE_FILE, {"a1": _card("scheduled", sched_order=1)})
    monkeypatch.setattr(agent, "publish", lambda item, cap: ("123", "as a photo"))
    monkeypatch.setattr(agent, "attach_caption", lambda *a, **k: None)
    with agent.lock:
        q = agent.load(agent.QUEUE_FILE, {}); q["a1"]["status"] = "pending"; q["a1"]["_force"] = True; agent.save(agent.QUEUE_FILE, q)
    agent.handle_decision("now:a1", "schedule")
    assert agent.load(agent.QUEUE_FILE, {})["a1"]["status"] == "posted"

def test_failed_post_goes_back_to_queue(monkeypatch, sandbox):
    agent.save(agent.QUEUE_FILE, {"a1": _card("pending", _force=True)})
    def boom(*a): raise RuntimeError("Instagram said no")
    monkeypatch.setattr(agent, "publish", boom)
    agent.handle_decision("now:a1", "schedule")
    assert agent.load(agent.QUEUE_FILE, {})["a1"]["status"] == "scheduled"
    assert any("Instagram said no" in m for m in sandbox)

# ---------------- posting & music health ----------------
def _at(h, m=0):
    d = dt.datetime.now(agent.IST).date()
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=agent.IST)

def _pending(n=3):
    agent.save(agent.QUEUE_FILE, {f"p{i}": {"text": "x", "status": "pending"} for i in range(n)})

def test_keeps_reminding_every_2_hours(sandbox, monkeypatch):
    monkeypatch.setattr(agent, "tg_buttons", lambda m, r: sandbox.append(m))
    _pending()
    assert agent.approval_reminder(_at(10, 0))
    assert agent.approval_reminder(_at(11, 0)) is None      # too soon
    assert agent.approval_reminder(_at(12, 5))              # 2 hours later: again
    assert "waiting for your approval" in sandbox[-1]

def test_reminds_every_30_min_before_post_time(sandbox, monkeypatch):
    monkeypatch.setattr(agent, "tg_buttons", lambda m, r: sandbox.append(m))
    monkeypatch.setattr(agent, "posted_on", lambda d: 0)
    _pending()
    assert agent.approval_reminder(_at(14, 30))
    assert agent.approval_reminder(_at(15, 1))
    assert "can't go" in sandbox[-1]

def test_no_reminder_at_night_or_when_nothing_waits(sandbox, monkeypatch):
    monkeypatch.setattr(agent, "tg_buttons", lambda m, r: sandbox.append(m))
    _pending()
    assert agent.approval_reminder(_at(23, 30)) is None
    agent.save(agent.QUEUE_FILE, {})
    assert agent.approval_reminder(_at(10, 0)) is None

def test_old_cards_get_songs_from_the_whole_list(monkeypatch):
    monkeypatch.setattr(agent, "music_on", lambda: True)
    agent.MY_MUSIC.mkdir()
    for i in range(2): (agent.MY_MUSIC / f"song{i}.mp3").write_bytes(b"x")
    agent.save(agent.MUSIC_PREFS, {"fav": {str(100 + i): {"title": f"Saved {i}", "artist": "A"} for i in range(19)}, "block": []})
    agent.save(agent.QUEUE_FILE, {f"c{i}": {"text": "t", "status": "pending",
                                            "music": {"audio_id": f"file:song{i % 2}.mp3"}} for i in range(10)})
    agent.fix_music_once()
    ids = [v["music"]["audio_id"] for v in agent.load(agent.QUEUE_FILE, {}).values()]
    assert len(set(ids)) == 10

def test_never_posts_only_hashtags(monkeypatch):
    monkeypatch.setattr(agent, "write_caption", lambda t: "A real caption paragraph written for this card.")
    assert agent.full_caption({"text": "q", "caption": ""}).startswith("A real caption")

# ---------------- second page + several Telegram people ----------------
def test_many_telegram_chats(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111, 222")
    agent.save(agent.SETTINGS_FILE, {"extra_chats": ["333"]})
    assert agent.CHAT_IDS() == ["111", "222", "333"] and agent.ADMIN_CHAT() == "111"

def test_white_card(tmp_path, monkeypatch):
    monkeypatch.setenv("CARD_THEME", "white"); monkeypatch.setenv("CARD_HANDLE", "@digraj.sir.inspires")
    out = tmp_path / "w.jpg"; render.render("You can start late and still win.", out)
    im = Image.open(out).convert("L")
    assert im.getpixel((20, 20)) > 240 and im.getextrema()[0] < 60     # white page, dark text

def test_page_keeps_its_own_files(tmp_path):
    import subprocess, sys
    code = ("import agent,sys; print(agent.PAGE, agent.QUEUE_FILE.parent.name, agent.MY_MUSIC.parent == agent.HERE)")
    out = subprocess.run([sys.executable, "-c", f"import sys; sys.argv=['agent.py','--page','testpage']; {code}"],
                         cwd=agent.HERE, capture_output=True, text=True).stdout.strip().splitlines()[-1].split()
    import shutil; shutil.rmtree(agent.HERE / "pages" / "testpage", ignore_errors=True)
    assert out == ["testpage", "testpage", "True"]

def _make_page(name="inspires", port=2116, cards=None):
    d = agent.HERE / "pages" / name; d.mkdir(parents=True, exist_ok=True)
    (d / ".env").write_text(f"IG_USER_ID=123\nPORT={port}\n", encoding="utf-8")
    (d / "queue.json").write_text(json.dumps(cards or {}), encoding="utf-8")
    return d

def test_same_bot_routes_to_second_page(monkeypatch):
    import shutil
    d = _make_page(cards={"abc12345": {"text": "x", "status": "pending", "tg_msgs": [501]}})
    try:
        monkeypatch.setattr(agent, "PAGE", "")
        assert agent.other_pages() == {"inspires": 2116}
        assert agent.route_to_page({"callback_query": {"data": "ok:abc12345"}}) == "inspires"
        assert agent.route_to_page({"callback_query": {"data": "ok:zzzzzzzz"}}) is None
        assert agent.route_to_page({"callback_query": {"data": "all:ok@inspires"}}) == "inspires"
        assert agent.route_to_page({"callback_query": {"data": "all:ok"}}) is None
        assert agent.route_to_page({"message": {"text": "caption badlo", "reply_to_message": {"message_id": 501}}}) == "inspires"
        m = {"message": {"text": "page 2 aaj 3 post"}}
        assert agent.route_to_page(m) == "inspires" and m["message"]["text"] == "aaj 3 post"
        m = {"message": {"text": "inspires: 10 quote banao"}}
        assert agent.route_to_page(m) == "inspires" and m["message"]["text"] == "10 quote banao"
        assert agent.route_to_page({"message": {"text": "aaj 3 post"}}) is None      # main page by default
    finally:
        shutil.rmtree(d, ignore_errors=True)

def test_fixed_post_times(monkeypatch):
    monkeypatch.setenv("POST_TIMES", "06:00,14:00")
    d = dt.date(2027, 1, 5)
    assert [t.strftime("%H:%M") for t in agent.slot_times(d)] == ["06:00", "14:00"]

def test_coloured_designs(tmp_path):
    import designs
    for style, col in (("bold", "red"), ("soft", "pink"), ("editorial", "deep blue")):
        out = tmp_path / f"{style}.jpg"
        designs.render_design(style, "Phone: 7 hours\nBooks: 0 minutes\nAnd we wonder why.", out, col, "– Digraj Singh Rajput")
        im = Image.open(out); assert im.size == (1080, 1350)

def test_few_songs_get_topped_up(monkeypatch):
    agent.MY_MUSIC.mkdir()
    for i in range(2): (agent.MY_MUSIC / f"song{i}.mp3").write_bytes(b"x")
    monkeypatch.setattr(agent, "extra_songs", lambda: [{"audio_id": str(900 + i), "title": f"Calm {i}",
                                                       "display_artist": "X", "download_url": ""} for i in range(10)])
    assert len(agent.all_my_songs()) == 12

def test_portal_and_analytics_pages(monkeypatch):
    import shutil
    d = _make_page()
    (d / "page.conf").write_text("PAGE_LABEL=@digraj.sir.inspires\nPORT=2116\n", encoding="utf-8")
    try:
        monkeypatch.setattr(agent, "PAGE", "")
        monkeypatch.delenv("IG_USER_ID", raising=False)
        class R:
            def json(self): return {"label": "@digraj.sir.inspires", "account": {"username": "digraj.sir.inspires",
                     "followers_count": 120, "media_count": 3}, "agent": {"waiting": 4},
                     "media": [{"id": "1", "like_count": 10, "comments_count": 2, "reach": 300, "timestamp": "2026-12-28T10:00"}]}
        monkeypatch.setattr(agent.requests, "get", lambda *a, **k: R())
        c = agent.app.test_client()
        html = c.get("/").get_data(as_text=True)
        assert "@digraj.sir.inspires" in html and "Analytics" in html
        html = c.get("/analytics?all=1").get_data(as_text=True)
        assert "Instagram keys not added yet" in html and "120" in html and "300" in html and "Engagement" in html
        assert "Instagram keys not added yet" in c.get("/analytics").get_data(as_text=True)
        assert "/p/inspires/analytics" in html
    finally:
        shutil.rmtree(d, ignore_errors=True)

def test_second_channel_on_same_address(monkeypatch):
    import shutil
    d = _make_page()
    (d / "page.conf").write_text("PAGE_LABEL=@digraj.sir.inspires\nPORT=2116\n", encoding="utf-8")
    try:
        monkeypatch.setattr(agent, "PAGE", "")
        class R:
            status_code = 200
            headers = {"Content-Type": "text/html; charset=utf-8"}
            text = "<a href='/music'>m</a><img src='/img/ab12'><form method=post action=/act></form><a href='http://localhost:2115/'>x</a>"
            content = text.encode()
        seen = {}
        def fake_get(url, **k): seen["url"] = url; return R()
        monkeypatch.setattr(agent.requests, "get", fake_get)
        html = agent.app.test_client().get("/p/inspires/").get_data(as_text=True)
        assert seen["url"] == "http://127.0.0.1:2116/"
        assert "href='/p/inspires/music'" in html and "src='/p/inspires/img/ab12'" in html
        assert "action=/p/inspires/act" in html and "href='http://localhost:2115/'" in html
    finally:
        shutil.rmtree(d, ignore_errors=True)

def test_second_page_never_uses_main_instagram_account(tmp_path):
    import subprocess, sys, shutil
    d = agent.HERE / "pages" / "safetest"; d.mkdir(parents=True, exist_ok=True)
    (d / "page.conf").write_text("PORT=2199\n", encoding="utf-8")
    try:
        code = "import sys; sys.argv=['agent.py','--page','safetest']; import agent; print(repr(agent.E('IG_USER_ID')), agent.E('PORT'))"
        env = dict(__import__("os").environ, IG_USER_ID="MAIN_ACCOUNT", IG_ACCESS_TOKEN="MAIN_TOKEN", PORT="2115")
        out = subprocess.run([sys.executable, "-c", code], cwd=agent.HERE, env=env, capture_output=True, text=True).stdout.strip().splitlines()[-1].split()
        assert out == ["None", "2199"]
    finally:
        shutil.rmtree(d, ignore_errors=True)

def test_every_approved_card_gets_a_different_random_song(monkeypatch):
    monkeypatch.setattr(agent, "all_my_songs", lambda: [{"audio_id": str(i), "title": f"S{i}", "display_artist": "A",
                                                        "download_url": "u"} for i in range(10)])
    monkeypatch.setattr(agent, "_queues_everywhere", lambda: [agent.load(agent.QUEUE_FILE, {})])
    agent.save(agent.QUEUE_FILE, {f"c{i}": {"text": "t", "status": "pending", "made_at": str(i),
                                            "music": {"audio_id": "0"}} for i in range(8)})
    agent.approve_all()
    songs = [v["music"]["audio_id"] for v in agent.load(agent.QUEUE_FILE, {}).values()]
    assert len(set(songs)) == 8          # 8 approved posts, 8 different songs

def test_song_player_link_is_fresh():
    assert agent.song_src({"audio_id": "123", "title": "Elevate", "artist": "X", "preview": "https://old"}).startswith("/song/123?")
    assert agent.song_src({"audio_id": "file:a.mp3", "preview": "/mymusic/a.mp3"}) == "/mymusic/a.mp3"

def test_stats_refresh_saves_numbers(monkeypatch):
    monkeypatch.setenv("IG_USER_ID", "1"); monkeypatch.setenv("IG_ACCESS_TOKEN", "t")
    monkeypatch.setattr(agent, "STATS_FILE", agent.SETTINGS_FILE.parent / "stats.json")
    class R:
        def __init__(self, d): self.d = d
        def json(self): return self.d
    def fake(url, params=None, **k):
        if url.endswith("/media"): return R({"data": [{"id": "9", "like_count": 5, "comments_count": 1, "media_type": "VIDEO"}]})
        if url.endswith("/insights"): return R({"data": [{"name": "reach", "values": [{"value": 200}]},
                                                         {"name": "views", "values": [{"value": 900}]}]})
        return R({"username": "digrajsir.says", "followers_count": 5000, "media_count": 40})
    monkeypatch.setattr(agent.requests, "get", fake)
    agent.refresh_stats()
    d = agent.ig_stats()
    assert d["account"]["followers_count"] == 5000 and d["media"][0]["reach"] == 200 and d["media"][0]["views"] == 900
    html = agent.app.test_client().get("/analytics").get_data(as_text=True)
    assert "5,000" in html and "900" in html and "3.0%" in html

def test_second_page_keys_survive_flask_dotenv(tmp_path):
    """Flask's app.run() used to re-load the main .env and give the 2nd page the main account's keys."""
    import subprocess, sys, shutil
    d = agent.HERE / "pages" / "safetest2"; d.mkdir(parents=True, exist_ok=True)
    (d / "page.conf").write_text("PORT=2198\n", encoding="utf-8")
    main_env = agent.HERE / ".env"; had = main_env.exists()
    if not had: main_env.write_text("IG_USER_ID=MAIN_ACCOUNT\nIG_MUSIC_TOKEN=MAIN_MUSIC\n", encoding="utf-8")
    try:
        code = ("import sys; sys.argv=['agent.py','--page','safetest2']; import agent, os; "
                "os.environ['IG_USER_ID']='MAIN_ACCOUNT'; os.environ['IG_MUSIC_TOKEN']='MAIN_MUSIC'; "
                "print(repr(agent.E('IG_USER_ID')), repr(agent.E('IG_MUSIC_TOKEN')), agent.music_on())")
        out = subprocess.run([sys.executable, "-c", code], cwd=agent.HERE, capture_output=True, text=True).stdout.strip().splitlines()[-1]
        assert out == "None None False"
        assert "load_dotenv=False" in (agent.HERE / "agent.py").read_text(encoding="utf-8")
    finally:
        shutil.rmtree(d, ignore_errors=True)
        if not had: main_env.unlink()

def test_listen_and_keys(monkeypatch, tmp_path):
    assert agent.understand("gaana sunao")[0] == "ls" and agent.understand("gaana badlo")[0] == "mu"
    monkeypatch.setattr(agent, "DATA", tmp_path)
    (tmp_path / ".env").write_text("PAGE_LABEL=x\nIG_USER_ID=\n", encoding="utf-8")
    agent._save_keys({"IG_USER_ID": "17841400000000000", "IG_MUSIC_TOKEN": "abc"})
    txt = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "PAGE_LABEL=x" in txt and "IG_USER_ID=17841400000000000" in txt and "IG_MUSIC_TOKEN=abc" in txt
    html = agent.app.test_client().get("/keys").get_data(as_text=True)
    assert "Save keys" in html and "type=password" in html

def test_voice_bans_ai_templates():
    v = agent.VOICE
    assert "BANNED TEMPLATES" in v and "Pick one" in v and "observation" in v.lower()

def test_second_page_may_share_the_facebook_key_but_not_the_account(tmp_path):
    import subprocess, sys, shutil
    d = agent.HERE / "pages" / "safetest3"; d.mkdir(parents=True, exist_ok=True)
    (d / "page.conf").write_text("PORT=2197\nIG_USER_ID=222\nIG_MUSIC_TOKEN=SHARED\n", encoding="utf-8")
    main_env = agent.HERE / ".env"; had = main_env.exists()
    if not had: main_env.write_text("IG_USER_ID=111\nIG_MUSIC_TOKEN=SHARED\n", encoding="utf-8")
    try:
        code = ("import sys; sys.argv=['agent.py','--page','safetest3']; import agent; "
                "print(agent.E('IG_USER_ID'), agent.E('IG_MUSIC_TOKEN'))")
        out = subprocess.run([sys.executable, "-c", code], cwd=agent.HERE, capture_output=True, text=True).stdout.strip().splitlines()[-1]
        assert out == "222 SHARED"
        (d / "page.conf").write_text("PORT=2197\nIG_USER_ID=111\nIG_MUSIC_TOKEN=SHARED\n", encoding="utf-8")
        out = subprocess.run([sys.executable, "-c", code], cwd=agent.HERE, capture_output=True, text=True).stdout.strip().splitlines()[-1]
        assert out == "None None"
    finally:
        shutil.rmtree(d, ignore_errors=True)
        if not had: main_env.unlink()

def test_cut_off_ai_reply_still_gives_lines():
    raw = '```json\n["The people who are meant for you will never make you beg.", "the new rich:\\n- calm mornings\\n- real friends", "Some people only lov'
    got = agent.parse_lines(raw)
    assert got[0].startswith("The people who are meant") and got[1].startswith("the new rich:")
