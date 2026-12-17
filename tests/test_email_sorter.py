"""Tests for the email sorter that need no Gmail account and no Gemini key.

Gmail is replaced by a small fake service and Gemini by a stub, so the whole pipeline
(fetch -> known-sender rules -> AI classification -> labels) runs offline.
"""
import importlib
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def sorter(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    sys.modules.pop("email_sorter", None)
    mod = importlib.import_module("email_sorter")
    mod.ai_failures = 0
    return mod


class _Call:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result() if callable(self._result) else self._result


class FakeGmail:
    """Just enough of the Gmail API for the sorter."""

    def __init__(self, messages):
        self.messages_data = {m["id"]: m for m in messages}
        self.label_list = [{"id": "L0", "name": "INBOX"}]
        self.applied = {}

    def users(self):
        return self

    # users().messages()
    def messages(self):
        outer = self

        class Messages:
            def list(self, **kw):
                return _Call({"messages": [{"id": i} for i in outer.messages_data]})

            def get(self, userId, id, format):
                m = outer.messages_data[id]
                return _Call({"snippet": m["snippet"], "payload": {"headers": [
                    {"name": "Subject", "value": m["subject"]}, {"name": "From", "value": m["sender"]}]}})

            def modify(self, userId, id, body):
                outer.applied.setdefault(id, []).extend(body["addLabelIds"])
                return _Call({})

        return Messages()

    # users().labels()
    def labels(self):
        outer = self

        class Labels:
            def list(self, userId):
                return _Call(lambda: {"labels": list(outer.label_list)})

            def create(self, userId, body):
                label = {"id": f"L{len(outer.label_list)}", "name": body["name"]}
                outer.label_list.append(label)
                return _Call(label)

        return Labels()


def stub_gemini(mod, monkeypatch, reply=None, error=None):
    calls = []

    def generate_content(model, contents):
        calls.append(model)
        if error:
            raise error
        return types.SimpleNamespace(text=reply)

    monkeypatch.setattr(mod.client.models, "generate_content", generate_content)
    return calls


def test_uses_a_current_model_by_default(sorter):
    assert sorter.GEMINI_MODEL == "gemini-flash-latest"


def test_model_can_be_pinned_with_env(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    sys.modules.pop("email_sorter", None)
    assert importlib.import_module("email_sorter").GEMINI_MODEL == "gemini-3.5-flash-lite"


def test_known_sender_rules_match_sender_or_subject(sorter):
    keyword, category = next(iter(sorter.KNOWN_SENDERS.items()))
    assert sorter.check_known_sender({"sender": f"x@{keyword}", "subject": "hi"}) == category
    assert sorter.check_known_sender({"sender": "nobody@nowhere.test", "subject": "zzqx"}) is None


def test_ai_reply_is_mapped_to_a_known_category(sorter, monkeypatch):
    calls = stub_gemini(sorter, monkeypatch, reply="  Bank & Finance\n")
    email = {"sender": "a@b.test", "subject": "Statement", "snippet": "Your statement"}
    assert sorter.classify_with_ai(email) == "Bank & Finance"
    assert calls == ["gemini-flash-latest"]


def test_unrecognised_ai_reply_becomes_other(sorter, monkeypatch):
    stub_gemini(sorter, monkeypatch, reply="Something else entirely")
    assert sorter.classify_with_ai({"sender": "a", "subject": "b", "snippet": "c"}) == "Other"
    assert sorter.ai_failures == 0


def test_ai_errors_are_counted_not_hidden(sorter, monkeypatch):
    stub_gemini(sorter, monkeypatch, error=RuntimeError("404 model not found"))
    assert sorter.classify_with_ai({"sender": "a", "subject": "b", "snippet": "c"}) == "Other"
    assert sorter.ai_failures == 1


def test_full_run_labels_every_email(sorter, monkeypatch, capsys):
    keyword, known_category = next(iter(sorter.KNOWN_SENDERS.items()))
    gmail = FakeGmail([
        {"id": "m1", "sender": f"alerts@{keyword}", "subject": "update", "snippet": "..."},
        {"id": "m2", "sender": "friend@mail.test", "subject": "Dinner?", "snippet": "Are you free"},
    ])
    monkeypatch.setattr(sorter, "get_gmail_service", lambda: gmail)
    stub_gemini(sorter, monkeypatch, reply="Important / Personal")

    sorter.run_email_sorter()

    names = {l["id"]: l["name"] for l in gmail.label_list}
    assert [names[i] for i in gmail.applied["m1"]] == [f"AI-Sorted/{known_category}"]
    assert [names[i] for i in gmail.applied["m2"]] == ["AI-Sorted/Important / Personal"]
    assert "WARNING" not in capsys.readouterr().out


def test_full_run_warns_when_gemini_fails(sorter, monkeypatch, capsys):
    gmail = FakeGmail([{"id": "m1", "sender": "friend@mail.test", "subject": "zzqx", "snippet": "hi"}])
    monkeypatch.setattr(sorter, "get_gmail_service", lambda: gmail)
    stub_gemini(sorter, monkeypatch, error=RuntimeError("404 model not found"))

    sorter.run_email_sorter()

    out = capsys.readouterr().out
    assert "1 Gemini call(s) failed" in out
