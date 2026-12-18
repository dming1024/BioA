from bioa.core.logging import redact


def test_redacts_sk_token():
    assert "sk-" not in redact("token=sk-abc123456789")


def test_redacts_api_key():
    out = redact("api_key=supersecret")
    assert "supersecret" not in out
    assert "[REDACTED]" in out


def test_leaves_normal_text():
    assert redact("inspecting counts.csv") == "inspecting counts.csv"
