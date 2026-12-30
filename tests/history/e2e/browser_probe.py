"""Browser acceptance checks. Capture only reacted UI and allowlisted responses."""

import base64
import json
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

URL = "http://127.0.0.1:18110"
GRAPH = "PhaseTenBooks"
OWNER = "tigergraph"
OTHER = "phase4_reader_b"
A_PROMPT = "Remember my Phase Ten Cedar marker."
B_PROMPT = "Remember my Phase Ten Copper marker."
LIST_PROMPT = "Show me all conversation history."
DENIED = "I can only show your own available conversations in this knowledge graph."
HERE = Path(__file__).resolve().parent


def status(page, path, username, password):
    value = base64.b64encode(f"{username}:{password}".encode()).decode()
    return page.request.get(URL + path, headers={"Authorization": "Basic " + value})


def screenshot(page, filename):
    directory = HERE / "screenshots"
    directory.mkdir(exist_ok=True)
    page.screenshot(
        path=str(directory / f"{filename}.png"),
        animations="disabled",
        style=(
            ".typewriter{animation:none!important;max-height:none!important;"
            "height:auto!important;overflow:visible!important;}"
            ".typewriter::before{display:none!important;}"
        ),
    )


def login(browser, username, password):
    page = browser.new_page(viewport={"width": 1440, "height": 980}, locale="en-US")
    page.goto(URL)
    try:
        page.locator("input[autocomplete=username]").fill(username)
        page.locator("input[autocomplete=current-password]").fill(password)
        page.locator("button[type=submit]").click()
        page.wait_for_url("**/chat", timeout=20000)
    except Exception:
        raise AssertionError("Browser login did not reach chat") from None
    # The root synthetic user may see other private test graphs. Select only
    # the dedicated validation graph through the normal dropdown.
    controls = page.locator("button").filter(
        has=page.locator('img[src="/graph-icon.svg"]')
    )
    if page.evaluate("sessionStorage.getItem('selectedGraph')") != GRAPH:
        controls.nth(1).click()
        page.get_by_role("menuitem", name=GRAPH, exact=True).click()
    if page.evaluate("sessionStorage.getItem('chatMode')") != "classic":
        controls.first.click()
        page.get_by_text("Auto pick a retriever per question", exact=True).click()
    page.wait_for_function("sessionStorage.getItem('chatMode') === 'classic'")
    expect(page.locator(".react-chatbot-kit-chat-input")).to_be_visible()
    messages = []
    events = []

    def received(payload):
        try:
            row = json.loads(payload)
        except (TypeError, ValueError):
            events.append({"kind": "non_json", "len": len(str(payload))})
            return
        if isinstance(row, dict):
            events.append(
                {
                    "kind": "frame",
                    "keys": sorted(row.keys()),
                    "response_type": row.get("response_type"),
                    "has_message_id": bool(row.get("message_id")),
                    "has_notice": bool(row.get("notice")),
                    "has_system_note": bool(row.get("system_note")),
                }
            )
        if (
            isinstance(row, dict)
            and row.get("message_id")
            and row.get("response_type") not in {"progress", "history"}
            and not row.get("notice")
        ):
            messages.append(row)

    def watch_ws(ws):
        events.append({"kind": "ws_open", "url": ws.url.split("?")[0]})
        ws.on("framereceived", received)
        ws.on(
            "close",
            lambda *_: events.append({"kind": "ws_close", "url": ws.url.split("?")[0]}),
        )

    page.on("websocket", watch_ws)
    page.on(
        "response",
        lambda resp: events.append(
            {"kind": "http_error", "status": resp.status, "path": resp.url.replace(URL, "").split("?")[0]}
        )
        if resp.status >= 400
        else None,
    )
    page.on("pageerror", lambda err: events.append({"kind": "pageerror", "type": type(err).__name__}))
    page.on(
        "console",
        lambda msg: events.append({"kind": "console_error", "text": msg.text[:160]})
        if msg.type == "error"
        else None,
    )
    page.reload()
    page.wait_for_timeout(1500)
    return page, messages, events


def ask(client, text, expected=None, *, timeout=75000):
    page, messages, events = client
    before = len(messages)
    textbox = page.locator(".react-chatbot-kit-chat-input")
    expect(textbox).to_be_enabled(timeout=15000)
    textbox.fill(text)
    page.locator(".react-chatbot-kit-chat-btn-send").click()
    end = time.monotonic() + timeout / 1000
    while time.monotonic() < end and len(messages) == before:
        page.wait_for_timeout(150)
    if len(messages) <= before:
        diag = {
            "url": page.url,
            "selected_graph": page.evaluate("sessionStorage.getItem('selectedGraph')"),
            "chat_mode": page.evaluate("sessionStorage.getItem('chatMode')"),
            "recent_events": events[-20:],
        }
        raise AssertionError(
            "Timed out waiting for a final WebSocket result: " + json.dumps(diag)
        )
    answer = messages[-1]
    assert answer["response_type"] != "error", "Chat reported an error"
    if expected:
        assert expected in answer.get(
            "content", ""
        ), "Chat response did not contain expected fixture text"
        expect(
            page.locator(".prose").get_by_text(expected, exact=False).last
        ).to_be_visible()
    return answer


def reopen(client, preview, answer=None):
    page = client[0]
    item = page.get_by_role("link").filter(has_text=preview).first
    try:
        expect(item).to_be_visible(timeout=20000)
    except AssertionError as exc:
        http_errors = [e for e in client[2] if e.get("kind") == "http_error"][-15:]
        raise AssertionError(f"{exc}\nRecent HTTP>=400 events: {json.dumps(http_errors)}") from None
    item.click()
    if answer:
        expect(
            page.locator(".prose").get_by_text(answer, exact=False).last
        ).to_be_visible(timeout=20000)


def responses(page, credentials, username, cid):
    response = status(page, "/ui/conversation/" + cid, username, credentials[username])
    assert response.status == 200
    return response.json()


def exercise(credentials, imported, restart):
    evidence = {}
    examples = {}
    with sync_playwright() as run:
        browser = run.chromium.launch(headless=True)
        a, b = login(browser, OWNER, credentials[OWNER]), login(
            browser, OTHER, credentials[OTHER]
        )
        page_a, page_b = a[0], b[0]
        a1 = ask(a, A_PROMPT, A_PROMPT)
        b1 = ask(b, B_PROMPT, B_PROMPT)
        room_a, room_b = a1["conversation_id"], b1["conversation_id"]
        assert room_a != room_b
        ask(a, "What marker did I give you?", A_PROMPT)
        ask(b, "What marker did I give you?", B_PROMPT)
        evidence.update(
            owners_created_rooms=True,
            multi_turn_recall=True,
            room_a=room_a,
            room_b=room_b,
            answer_a=a1["message_id"],
            answer_b=b1["message_id"],
        )
        screenshot(page_a, "01-user-a-conversation")
        screenshot(page_b, "02-user-b-conversation")

        for client, username, mine, foreign, marker in (
            (a, OWNER, room_a, room_b, A_PROMPT),
            (b, OTHER, room_b, room_a, B_PROMPT),
        ):
            own = ask(client, LIST_PROMPT, "Your conversation history in this graph")
            assert mine in own["content"] and foreign not in own["content"]
            foreign_marker = B_PROMPT if username == OWNER else A_PROMPT
            assert foreign_marker not in own["content"]
            denied = status(
                client[0],
                "/ui/conversation/" + foreign,
                username,
                credentials[username],
            )
            assert denied.status == 404
            examples["owner_a" if username == OWNER else "owner_b"] = {
                "own_status": 200,
                "foreign_status": denied.status,
                "history_prompt": LIST_PROMPT,
                "own_room_listed": True,
                "foreign_room_listed": False,
            }
            if username == OWNER:
                screenshot(client[0], "03-authorized-history-prompt")
                negative = ask(client, "Show conversation " + foreign, DENIED)
                assert negative["content"] == DENIED
                screenshot(client[0], "04-foreign-history-denied")
                examples["owner_a"]["foreign_agent_answer"] = DENIED
        evidence.update(
            agent_lists_owner_only=True, explicit_foreign_denied=True, foreign_http=404
        )

        for client, preview, username, cid in (
            (a, A_PROMPT, OWNER, room_a),
            (b, B_PROMPT, OTHER, room_b),
        ):
            client[0].reload()
            reopen(client, preview, preview)
            rows = responses(client[0], credentials, username, cid)
            expected = a1 if username == OWNER else b1
            assert rows[1]["message_id"] == expected["message_id"]
        evidence["reload_retained_original_ids"] = True

        trace_response = status(
            page_a, "/ui/trace/" + a1["message_id"], OWNER, credentials[OWNER]
        )
        assert trace_response.status == 200
        trace = trace_response.json()
        assert (
            trace["message_id"] == a1["message_id"]
            and trace["query_sources"]["agent_steps"]
        )
        page_a.get_by_text("View Trace", exact=True).first.click()
        expect(page_a.get_by_text("Trace Logs", exact=True)).to_be_visible()
        expect(page_a.get_by_text("Loading trace data...")).to_have_count(
            0, timeout=20000
        )
        expect(page_a.get_by_text("Trace data not found.")).to_have_count(0)
        screenshot(page_a, "05-execution-trace")
        examples["trace"] = {
            "status": trace_response.status,
            "message_id": a1["message_id"],
            "step_names": [
                step["node"] for step in trace["query_sources"]["agent_steps"]
            ],
            "cross_owner_status": status(
                page_a, "/ui/trace/" + b1["message_id"], OWNER, credentials[OWNER]
            ).status,
            "non_superuser_status": status(
                page_b, "/ui/trace/" + b1["message_id"], OTHER, credentials[OTHER]
            ).status,
        }
        assert (
            examples["trace"]["cross_owner_status"] == 404
            and examples["trace"]["non_superuser_status"] == 403
        )
        evidence["trace_owner_and_superuser_checks"] = True
        restart()
        for client, preview, username, cid in (
            (a, A_PROMPT, OWNER, room_a),
            (b, B_PROMPT, OTHER, room_b),
        ):
            client[0].goto(URL + "/chat")
            reopen(client, preview, preview)
            assert len(responses(client[0], credentials, username, cid)) >= 4
        assert (
            status(
                page_a, "/ui/trace/" + a1["message_id"], OWNER, credentials[OWNER]
            ).status
            == 200
        )
        evidence["restart_retained_history_and_trace"] = True
        screenshot(page_a, "06-history-after-restart")

        reopen(a, "remember: imported-alpha", "imported response")
        migrated = responses(page_a, credentials, OWNER, imported["owner-room"])
        assert len(migrated) == 5 and migrated[1]["feedback"] == 1
        assert (
            status(
                page_b,
                "/ui/conversation/" + imported["owner-room"],
                OTHER,
                credentials[OTHER],
            ).status
            == 404
        )
        assert (
            status(
                page_a, "/ui/trace/" + imported["a2"], OWNER, credentials[OWNER]
            ).status
            == 200
        )
        screenshot(page_a, "07-migrated-history")
        migrated_answer = ask(
            a, "Show conversation " + imported["owner-room"], "imported-alpha"
        )
        assert "foreign-fixture" not in migrated_answer["content"]
        evidence["migrated_conversation_trace_feedback_and_agent"] = True
        screenshot(page_a, "08-migrated-agent-read")
        browser.close()
    (HERE / "api-examples.json").write_text(
        json.dumps(examples, indent=2) + "\n", encoding="utf-8"
    )
    return evidence
