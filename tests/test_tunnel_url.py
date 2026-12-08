from pathlib import Path

from scripts.watch_tunnel_url import extract_url, write_if_found
from scripts.env_key_set import key_set


def test_extracts_trycloudflare_url():
    log = """
2026-11-30 INF +--------------------------------------------------------------------------------------------+
2026-11-30 INF |  Your quick Tunnel has been created! Visit it at (it is https):                           |
2026-11-30 INF |  https://random-words-here.trycloudflare.com                                               |
2026-11-30 INF +--------------------------------------------------------------------------------------------+
"""
    assert extract_url(log) == "https://random-words-here.trycloudflare.com"
    assert extract_url("no url here") is None


def test_write_hub_url(tmp_path: Path):
    log = tmp_path / "tunnel.out.log"
    log.write_text("ready https://abc-def.trycloudflare.com ok\n", encoding="utf-8")
    out = tmp_path / "hub_url.txt"
    url = write_if_found([log], out)
    assert url == "https://abc-def.trycloudflare.com"
    assert out.read_text(encoding="utf-8").strip() == url


def test_env_key_set(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=\nHUB_PORT=8000\n", encoding="utf-8")
    assert key_set(env, "GEMINI_API_KEY") is False
    env.write_text("GEMINI_API_KEY=secret-value\n", encoding="utf-8")
    assert key_set(env, "GEMINI_API_KEY") is True



SAMPLE_ERR_LOG = """
2026-11-30T20:01:00Z INF Requesting new quick Tunnel
2026-11-30T20:01:01Z INF +--------------------------------------------------------------------------------------------+
2026-11-30T20:01:01Z INF |  Your quick Tunnel has been created! Visit it at (it is https):                           |
2026-11-30T20:01:01Z INF |  https://old-words-here.trycloudflare.com                                                 |
2026-11-30T20:01:01Z INF +--------------------------------------------------------------------------------------------+
2026-11-30T21:15:00Z INF Requesting new quick Tunnel
2026-11-30T21:15:02Z INF +--------------------------------------------------------------------------------------------+
2026-11-30T21:15:02Z INF |  Your quick Tunnel has been created! Visit it at (it is https):                           |
2026-11-30T21:15:02Z INF |  https://new-words-here.trycloudflare.com                                                 |
2026-11-30T21:15:02Z INF +--------------------------------------------------------------------------------------------+
"""


def test_extracts_newest_url_after_new_tunnel_request():
    from scripts.watch_tunnel_url import extract_url

    assert extract_url(SAMPLE_ERR_LOG) == "https://new-words-here.trycloudflare.com"


def test_write_hub_url_from_err_log_box_table(tmp_path: Path):
    err = tmp_path / "tunnel.err.log"
    err.write_text(SAMPLE_ERR_LOG, encoding="utf-8")
    out = tmp_path / "hub_url.txt"
    url = write_if_found([tmp_path / "tunnel.out.log", err], out)
    assert url == "https://new-words-here.trycloudflare.com"
    assert out.read_text(encoding="utf-8").strip() == url


def test_does_not_keep_old_url_when_new_session_has_no_url_yet():
    from scripts.watch_tunnel_url import extract_url

    log = (
        "INF Requesting new quick Tunnel\n"
        "INF |  https://old-words-here.trycloudflare.com   |\n"
        "INF Requesting new quick Tunnel\n"
        "INF starting\n"
    )
    assert extract_url(log) is None
