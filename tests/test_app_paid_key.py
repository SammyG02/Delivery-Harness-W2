"""19 Dec: in Larkspur tries 3 and 4 the ticket-handling apps billed the user's own OpenRouter key instead of 10
Academy's $3 key: model_env() did not pass OPENROUTER_PAID_API_KEY to the app processes, so their paid calls fell
back to OPENROUTER_API_KEY (the $3 key showed $0.40 used, the user's key $2.94)."""
from harness import deploy


def test_apps_get_the_paid_key_too(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "old")
    monkeypatch.setenv("OPENROUTER_PAID_API_KEY", "paid")
    env = deploy.model_env()
    assert env["OPENROUTER_PAID_API_KEY"] == "paid" and env["OPENROUTER_API_KEY"] == "old"
