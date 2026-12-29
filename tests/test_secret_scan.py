from __future__ import annotations

from pathlib import Path

from agent_harbor import secret_scan

ROOT = Path(__file__).resolve().parents[1]


def test_detects_token_shapes(tmp_path):
    # Fake values built at runtime so no realistic secret is stored in the repo.
    fake_tg = "123456789:" + "A" * 35
    fake_gh = "ghp_" + "x" * 36
    fake_pat = "github_pat_" + "y" * 60
    fake_key = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"  # split so this file never matches
    assert set(secret_scan.scan_text(fake_tg)) == {"telegram-bot-token"}
    assert set(secret_scan.scan_text(fake_gh)) == {"github-token"}
    assert set(secret_scan.scan_text(fake_pat)) == {"github-fine-grained-token"}
    assert set(secret_scan.scan_text(fake_key)) == {"private-key-block"}
    f = tmp_path / "leak.txt"
    f.write_text(f"token={fake_tg}\n")
    assert secret_scan.scan([tmp_path]) == [(f, "telegram-bot-token")]
    assert secret_scan.main(["x", str(tmp_path)]) == 1


def test_ignores_harmless_text(tmp_path):
    f = tmp_path / "ok.txt"
    f.write_text("TELEGRAM_BOT_TOKEN=\nbot id 1234567890\nghp_short\n")
    assert secret_scan.scan([tmp_path]) == []
    assert secret_scan.main(["x", str(tmp_path)]) == 0


def test_repo_contains_no_secrets():
    findings = secret_scan.scan([ROOT])
    assert findings == [], findings
