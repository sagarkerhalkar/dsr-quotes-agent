# DSR Quotes Agent (@digrajsir.says)

Every day it reads the latest DSR / Next Toppers YouTube videos, writes social-science + motivation one-liners in Digraj sir's voice, makes the black tweet-card image, and sends it to you on **Telegram** (WhatsApp optional). It posts to Instagram **only after you tap "Approve & Post"**.

## How you use it each day
- 8:30 AM IST: if you haven't messaged the bot in 24h, you get one message "Samples ready" — reply **YES** and the samples arrive (WhatsApp rule)
- 10 samples arrive on Telegram (change `QUOTES_PER_DAY`, max 25)
- Each has 3 buttons: **✅ Post** (goes live on Instagram), **🔄 Change** (I make a new version of that one), **❌ Reject**
- Only 2 can go live per day (`DAILY_POST_LIMIT`); extra approvals wait for tomorrow
- Have an idea? Just type it on WhatsApp in Hinglish (e.g. `padhai boring lagti hai par result boring nahi hota`). You get back an **English card and a Hindi card**; approve the one you want. On Telegram use `/quote your idea`.
- Want your words exactly as typed (English or Hindi)? WhatsApp: `EXACT your text` · Telegram: `/exact your text`
- Want it now instead of 9 AM? Telegram: `/run`

## One-time setup (about 1 hour)
1. **Install:** Python 3.10+, then `pip install -r requirements.txt`
2. **Copy** `.env.example` to `.env` and fill in the keys below.
3. **AI key (optional, free):** without any key the agent runs FREE from `quotes_bank.json` (130 ready quotes, 10 new per day). For Hinglish → English + Hindi, 🔄 Change and YouTube reading, add a free Gemini key from aistudio.google.com → *Get API key*. Later, a paid Claude key (console.anthropic.com) can replace it for better quality.
4. **YouTube key:** Google Cloud Console → enable "YouTube Data API v3" → create API key. Check the channel handles in `YOUTUBE_HANDLES`.
5. **Telegram bot (main channel):** message @BotFather → `/newbot` → copy the token. Send your bot any message, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` to see your `chat.id`.
6. **Instagram:** switch @digrajsir.says to a Professional (Creator/Business) account and link it to a Facebook Page. In developers.facebook.com create an app, add *Instagram Graph API*, generate a long-lived token with `instagram_basic, instagram_content_publish, pages_show_list`. Get `IG_USER_ID` from `/me/accounts?fields=instagram_business_account`.
7. **Image hosting:** free key from api.imgbb.com (Instagram requires a public image link).
8. **WhatsApp (optional, leave empty to skip):** use a separate number for the bot (new SIM is easiest), or connect your existing WhatsApp Business app number via *coexistence*. Create a **Utility** message template named `daily_samples_ready` with text like "Today's DSR post samples are ready. Reply YES to see them." and wait for Meta to approve it. in the same Meta app add *WhatsApp* → copy the phone number ID and token. Set webhook URL to `https://<your-server>/whatsapp` with your `WHATSAPP_VERIFY_TOKEN`, subscribe to `messages`.
9. **Run on Windows (auto-starts after every restart):** download this folder, open PowerShell **as Administrator** in it and run `powershell -ExecutionPolicy Bypass -File .\install.ps1`. To remove: `uninstall.ps1`. Log: `agent.log`.
   **Run elsewhere:** `python agent.py`. Keep it on a server that's always on (Railway, Render, a small VPS, or an office PC).

## Files
- `agent.py` – fetching, quote writing, approvals, Instagram posting
- `render.py` – the image template (`python render.py "text" out.jpg` to make one by hand)
- `quotes_bank.json` – ready-made quotes for free mode (add your own lines anytime)
- `channels.json` – which YouTube channels the agent reads (only Digraj sir's are switched on)
- `assets/header.png` – DSR photo, name, handle and blue tick taken from your sample post
- `queue.json` – log of every quote and whether it was posted, rejected or pending

## Safety
- Only your Telegram chat ID and your WhatsApp number can approve. Nothing is posted without approval.
- Instagram allows 50 API posts per 24 hours per account.
