"""Runs the plugin against a local mock of the Postyard API.

    uv run --python 3.12 --with pytest==9.2.0 pytest tests

Hermes itself is not needed: its two modules the plugin imports are replaced by stand-ins.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import types
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MAILBOX = "0198c0de-0000-7000-8000-000000000001"
MESSAGE = "0198c0de-0000-7000-8000-000000000002"
DRAFT = "0198c0de-0000-7000-8000-000000000003"
KEY = "py_live_test"


class Api(BaseHTTPRequestHandler):
    """A read_draft key: reads and drafts work, and every send answers missing_scope."""

    def _answer(self, status: int, body: dict | None) -> None:
        raw = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.server.calls.append((self.command, self.path, body))
        message = {"id": DRAFT, "mailbox_id": MAILBOX, "direction": "draft", "subject": "Re: Order", "to": ["a@b.example"], "cc": [], "bcc": []}
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._answer(401, {"error": {"code": "unauthenticated", "message": "bad key", "request_id": "r0"}})
        if self.path == "/v1/me":
            return self._answer(200, {"scopes": ["mail.read", "mail.draft"], "restriction": {"type": "mailboxes", "ids": [MAILBOX]}})
        if self.path.startswith("/v1/conversations?"):
            return self._answer(200, {"items": [], "next_cursor": None})
        if self.path == f"/v1/messages/{DRAFT}" and self.server.draft is not None:
            return self._answer(200, {"message": {**message, **self.server.draft}, "attachments": []})
        if self.path == f"/v1/messages/{MESSAGE}":
            received = {**message, "id": MESSAGE, "direction": "inbound"}
            detail = {"message": received, "text": "x" * 60_000, "html": "<p>x</p>", "attachments": []}
            return self._answer(200, detail)
        if self.path == f"/v1/messages/{MESSAGE}/reply-drafts":
            return self._answer(201, message)
        if self.path == f"/v1/messages/{MESSAGE}/handled":
            return self._answer(204, None)
        if self.path == f"/v1/drafts/{DRAFT}/send":
            return self._answer(403, {"error": {"code": "missing_scope", "message": "needs mail.send", "request_id": "r1"}})
        return self._answer(404, {"error": {"code": "not_found", "message": "not found", "request_id": "r2"}})

    do_GET = do_POST = _handle

    def log_message(self, *args) -> None:
        pass


class Context:
    def __init__(self, settings: dict) -> None:
        self.settings, self.tools, self.hooks = settings, {}, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, name, toolset, schema, handler, check_fn=None):
        self.tools[name] = types.SimpleNamespace(schema=schema, handler=handler, check_fn=check_fn)

    def register_hook(self, name, callback):
        self.hooks[name] = callback


@pytest.fixture
def plugin(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    server.calls, server.draft = [], {}
    secrets = {"POSTYARD_API_KEY": KEY}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stand_ins = {
        "agent": {}, "agent.secret_scope": {"get_secret": secrets.get},
        "hermes_cli": {}, "hermes_cli.urllib_security": {"open_credentialed_url": urllib.request.urlopen},
    }
    for name, names in stand_ins.items():
        module = types.ModuleType(name)
        module.__dict__.update(names)
        monkeypatch.setitem(sys.modules, name, module)
    # Imported anew for each test, so that its modules use this test's stand-ins.
    for name in [name for name in sys.modules if name.startswith("postyard_plugin")]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location("postyard_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "postyard_plugin", module)
    spec.loader.exec_module(module)
    ctx = Context({"base_url": f"http://127.0.0.1:{server.server_port}"})
    module.register(ctx)
    ctx.calls, ctx.server, ctx.secrets, ctx.module = server.calls, server, secrets, module
    ctx.run = lambda name, **args: json.loads(ctx.tools[name].handler(args, task_id="t"))
    yield ctx
    server.shutdown()
    server.server_close()


def test_reads_and_drafts(plugin):
    assert plugin.run("postyard_status")["key_can_send"] is False
    plugin.run("postyard_list_conversations", mailbox_id=MAILBOX, include_handled=False, query="late order")
    assert plugin.calls[-1][1] == f"/v1/conversations?limit=25&mailbox_id={MAILBOX}&q=late+order&include_handled=false"
    message = plugin.run("postyard_get_message", message_id=MESSAGE)
    assert len(message["text"]) == 50_000 and message["truncated"] is True and "html" not in message
    draft = plugin.run("postyard_create_reply_draft", message_id=MESSAGE, text="On its way.")
    assert draft["sent"] is False and draft["draft"]["id"] == DRAFT
    assert plugin.calls[-1] == ("POST", f"/v1/messages/{MESSAGE}/reply-drafts", {"text": "On its way.", "reply_all": False})
    assert plugin.run("postyard_mark_handled", message_id=MESSAGE) == {"handled": True}


def test_sending_is_off_until_the_user_turns_it_on(plugin):
    send = plugin.tools["postyard_send_draft"]
    assert send.check_fn() is False
    assert plugin.run("postyard_send_draft", draft_id=DRAFT)["error"]["code"] == "send_disabled"
    assert plugin.calls == []
    plugin.settings["enable_send"] = True
    assert send.check_fn() is True
    # Turning the tool on changes nothing for a read_draft key: the server refuses.
    error = plugin.run("postyard_send_draft", draft_id=DRAFT)["error"]
    assert (error["code"], error["status"], error["request_id"]) == ("missing_scope", 403, "r1")


def test_a_send_is_approved_by_its_recipients_and_subject(plugin):
    approval = plugin.hooks["pre_tool_call"]
    ask = lambda draft_id=DRAFT: approval(tool_name="postyard_send_draft", args={"draft_id": draft_id}, task_id="t")
    assert approval(tool_name="postyard_create_draft", args={}) is None
    assert ask()["action"] == "block" and plugin.calls == []  # sending is off
    plugin.settings["enable_send"] = True

    plugin.server.draft = {"to": ["a@b.example", "b@b.example"], "cc": ["c@b.example"], "bcc": ["d@b.example"]}
    first = ask()
    assert first["action"] == "approve" and plugin.calls[-1][:2] == ("GET", f"/v1/messages/{DRAFT}")
    assert "To: a@b.example, b@b.example. Cc: c@b.example. Bcc: d@b.example. Subject: \"Re: Order\"." in first["message"]
    # A standing approval is for this content only.
    plugin.server.draft["bcc"] = []
    second = ask()
    assert second["rule_key"] != first["rule_key"] and "Bcc: nobody" in second["message"]
    plugin.server.draft["to"] = ["x@" + "y" * 240 + ".example"]
    assert ask()["rule_key"] != second["rule_key"] and "y.example. Cc" in ask()["message"]
    # The subject is a sender's text: it can't add lines to the prompt or reverse it.
    plugin.server.draft["subject"] = "Re:\n\x1b[2K\u202e\". Cc: boss@b.example" + "x" * 500
    message = ask()["message"]
    assert message.isprintable() and len(message) < 800 and '\\". Cc: boss' in message


def test_a_draft_that_cannot_be_shown_is_not_sent(plugin, monkeypatch, caplog):
    plugin.settings["enable_send"] = True
    approval = plugin.hooks["pre_tool_call"]
    ask = lambda draft_id: approval(tool_name="postyard_send_draft", args={"draft_id": draft_id})
    assert ask(None)["action"] == ask("not-an-id")["action"] == "block"
    assert approval(tool_name="postyard_send_draft", args=None)["action"] == "block"
    assert ask(MESSAGE)["action"] == "block"  # not a draft
    plugin.server.draft = {"to": [], "cc": []}
    assert ask(DRAFT)["action"] == "block"  # nobody to show
    plugin.server.draft = None
    assert ask(DRAFT)["action"] == "block"  # 404
    plugin.secrets.clear()
    assert ask(DRAFT)["action"] == "block"
    monkeypatch.setattr(plugin.module.tools.Client, "request", lambda *args, **kwargs: {}["secret"])
    assert ask(DRAFT)["action"] == "block"
    assert "KeyError" in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("key", ["py_live_a\ns3cret", "py_live_a\r\nX: s3cret", "py_live_s3cret b", "py_live_\x00s3cret", "sk-s3cret"])
def test_a_malformed_key_is_never_sent_or_logged(plugin, caplog, key):
    caplog.set_level(logging.DEBUG)
    plugin.settings["enable_send"] = True
    plugin.secrets["POSTYARD_API_KEY"] = key
    result = plugin.run("postyard_status")
    blocked = plugin.hooks["pre_tool_call"](tool_name="postyard_send_draft", args={"draft_id": DRAFT})
    assert result["error"]["code"] == "invalid_key" and blocked["action"] == "block"
    assert plugin.calls == []
    for text in (caplog.text, json.dumps(result), json.dumps(blocked)):
        assert "s3cret" not in text


def test_an_unexpected_error_is_logged_by_type_only(plugin, monkeypatch, caplog):
    def fail(request, timeout):
        raise ValueError(f"Invalid header value {request.get_header('Authorization')!r}")

    monkeypatch.setattr(plugin.module.client, "open_credentialed_url", fail)
    assert plugin.run("postyard_status")["error"]["code"] == "internal"
    assert "ValueError" in caplog.text and KEY not in caplog.text and "Invalid header" not in caplog.text



def test_ids_and_urls_are_checked_before_any_request(plugin):
    error = plugin.run("postyard_get_message", message_id=f"{MESSAGE}/../../api-keys")["error"]
    assert error["code"] == "invalid"
    plugin.settings["base_url"] = "http://mail.example.com"
    assert plugin.run("postyard_status")["error"]["code"] == "invalid_base_url"
    assert plugin.calls == []


def test_the_declared_tools_are_the_registered_ones(plugin):
    manifest = (ROOT / "plugin.yaml").read_text()
    for name in plugin.tools:
        assert f"- {name}\n" in manifest
