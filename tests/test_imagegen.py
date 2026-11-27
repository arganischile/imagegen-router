import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import imagegen  # noqa: E402


def test_size_portrait_ratios():
    assert imagegen.infer_size("poster 9:16 de una taza") == "1024x1536"
    assert imagegen.infer_size("formato 4:5 para feed") == "1024x1536"
    assert imagegen.infer_size("a vertical photo") == "1024x1536"


def test_size_landscape_ratios():
    assert imagegen.infer_size("banner 16:9") == "1536x1024"
    assert imagegen.infer_size("a landscape view") == "1536x1024"


def test_size_default_square():
    assert imagegen.infer_size("a red apple on a table") == "1024x1024"


def test_parse_reset_reads_codex_message():
    msg = "ERROR: You've hit your usage limit. try again at Sep 6th, 2026 10:24 PM."
    ts = time.localtime(imagegen._parse_reset(msg))
    assert (ts.tm_year, ts.tm_mon, ts.tm_mday, ts.tm_hour, ts.tm_min) == (2026, 9, 6, 22, 24)


def test_parse_reset_without_date_retries_in_about_3h():
    ts = imagegen._parse_reset("something unreadable")
    assert 2.9 * 3600 < ts - time.time() < 3.1 * 3600


def test_quota_pattern():
    assert imagegen.QUOTA_PAT.search("You've hit your usage limit")
    assert not imagegen.QUOTA_PAT.search("network unreachable")


def test_apimart_key_from_env(monkeypatch):
    monkeypatch.setenv("APIMART_API_KEY", "sk-test")
    assert imagegen._apimart_key() == "sk-test"
