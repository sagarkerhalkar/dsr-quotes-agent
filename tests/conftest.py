import sys, pathlib, pytest
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent  # noqa: E402

@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Every test gets empty memory files and NO real Telegram / Instagram / AI calls."""
    for name in ("TASTE_FILE", "QUEUE_FILE", "SETTINGS_FILE", "MUSIC_USED", "MUSIC_PREFS"):
        monkeypatch.setattr(agent, name, tmp_path / (name.lower() + ".json"))
    monkeypatch.setattr(agent, "MY_MUSIC", tmp_path / "my_music")
    sent = []
    monkeypatch.setattr(agent, "tg_text", lambda m, *a, **k: sent.append(m))
    monkeypatch.setattr(agent, "notify", lambda m, *a, **k: sent.append(m))
    monkeypatch.setattr(agent, "has_ai", lambda: False)
    return sent
