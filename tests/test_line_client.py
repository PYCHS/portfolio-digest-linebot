from uuid import UUID

import pytest
import requests

from src.line_client import LINE_MESSAGE_LIMIT, LINE_TEXT_LIMIT, push_message

PUSH_URL = "https://api.line.me/v2/bot/message/push"


def test_happy_path_returns_true(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    ok, err = push_message(text="hello", group_id="C123", access_token="tok")
    assert ok is True
    assert err is None


def test_authorization_header_is_bearer_token(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    push_message(text="hi", group_id="C1", access_token="my-secret-token")
    assert requests_mock.last_request.headers["Authorization"] == "Bearer my-secret-token"


def test_request_body_has_correct_shape(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    push_message(text="hi", group_id="GROUP-X", access_token="t")
    body = requests_mock.last_request.json()
    assert body == {"to": "GROUP-X", "messages": [{"type": "text", "text": "hi"}]}


def test_request_has_uuid_retry_key(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    push_message(text="hi", group_id="C1", access_token="t")
    retry_key = requests_mock.last_request.headers["X-Line-Retry-Key"]
    assert str(UUID(retry_key)) == retry_key


def test_independent_pushes_use_distinct_retry_keys(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})

    # Even identical digests sent independently must not be deduplicated as
    # retries of an earlier delivery.
    for _ in range(2):
        assert push_message(
            text="hello", group_id="C1", access_token="synthetic-token"
        ) == (True, None)

    first, second = requests_mock.request_history
    first_key = first.headers["X-Line-Retry-Key"]
    second_key = second.headers["X-Line-Retry-Key"]
    assert str(UUID(first_key)) == first_key
    assert str(UUID(second_key)) == second_key
    assert first_key != second_key
    assert first.json() == second.json()


def test_401_returns_failure_with_line_error_message(requests_mock):
    requests_mock.post(
        PUSH_URL,
        status_code=401,
        json={"message": "Authentication failed"},
    )
    ok, err = push_message(text="hi", group_id="C1", access_token="bad")
    assert ok is False
    assert "401" in err
    assert "Authentication failed" in err


@pytest.mark.parametrize("status", [400, 401, 403, 429])
def test_client_error_returns_immediately_without_retry(
    requests_mock, monkeypatch, status
):
    def unexpected_backoff(_seconds):
        pytest.fail("client errors must not enter the retry backoff")

    monkeypatch.setattr("src.line_client.time.sleep", unexpected_backoff)
    requests_mock.post(
        PUSH_URL,
        [
            {"status_code": status, "json": {"message": "Request rejected"}},
            {"status_code": 200, "json": {}},
        ],
    )

    ok, err = push_message(text="hi", group_id="C1", access_token="synthetic-token")

    assert ok is False
    assert err == f"HTTP {status}: Request rejected"
    assert requests_mock.call_count == 1


def test_500_retries_once_then_returns_failure(requests_mock, monkeypatch):
    monkeypatch.setattr("src.line_client.time.sleep", lambda _: None)
    requests_mock.post(PUSH_URL, status_code=500, text="Internal Server Error")
    ok, err = push_message(text="hi", group_id="C1", access_token="t")
    assert ok is False
    assert "500" in err
    assert requests_mock.call_count == 2


def test_timeout_retry_reuses_key_and_accepts_prior_delivery(requests_mock, monkeypatch):
    monkeypatch.setattr("src.line_client.time.sleep", lambda _: None)
    requests_mock.post(
        PUSH_URL,
        [
            {"exc": requests.exceptions.ConnectTimeout},
            {
                "status_code": 409,
                "headers": {"X-Line-Accepted-Request-Id": "accepted-request"},
                "json": {"message": "The retry key is already accepted"},
            },
        ],
    )

    ok, err = push_message(text="hi", group_id="C1", access_token="t")

    assert ok is True
    assert err is None
    assert requests_mock.call_count == 2
    first, second = requests_mock.request_history
    assert first.headers["X-Line-Retry-Key"] == second.headers["X-Line-Retry-Key"]


def test_server_error_retry_preserves_split_payload_and_key(requests_mock, monkeypatch):
    delays = []
    monkeypatch.setattr("src.line_client.time.sleep", delays.append)
    requests_mock.post(
        PUSH_URL,
        [
            {"status_code": 503, "json": {"message": "Unavailable"}},
            {"status_code": 200, "json": {}},
        ],
    )
    text = "x" * LINE_TEXT_LIMIT + "\nSecond part"

    ok, err = push_message(text=text, group_id="C1", access_token="t")

    assert ok is True
    assert err is None
    first, second = requests_mock.request_history
    assert first.headers["X-Line-Retry-Key"] == second.headers["X-Line-Retry-Key"]
    assert first.json() == second.json()
    assert first.json()["to"] == "C1"
    chunks = [message["text"] for message in second.json()["messages"]]
    assert len(chunks) == 2
    assert all(len(chunk) <= LINE_TEXT_LIMIT for chunk in chunks)
    assert "".join(chunks) == text
    assert delays == [0.5]


def test_conflict_without_acceptance_header_is_not_success(requests_mock, monkeypatch):
    delays = []
    monkeypatch.setattr("src.line_client.time.sleep", delays.append)
    requests_mock.post(
        PUSH_URL, status_code=409, json={"message": "Conflict"}
    )

    ok, err = push_message(text="hi", group_id="C1", access_token="test-token")

    assert ok is False
    assert err == "HTTP 409: Conflict"
    assert requests_mock.call_count == 1
    assert delays == []


def test_non_object_json_error_body_returns_failure(requests_mock):
    requests_mock.post(PUSH_URL, status_code=502, json=["unexpected"])
    ok, err = push_message(text="hi", group_id="C1", access_token="t")
    assert ok is False
    assert err == "HTTP 502"


def test_network_error_returns_failure_without_status(requests_mock):
    requests_mock.post(PUSH_URL, exc=requests.exceptions.ConnectTimeout)
    ok, err = push_message(text="hi", group_id="C1", access_token="t")
    assert ok is False
    assert "network" in err.lower()


def test_message_over_limit_is_split_in_one_push(requests_mock):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    long_text = "x" * (LINE_TEXT_LIMIT - 10) + "\n" + "y" * 20

    ok, err = push_message(text=long_text, group_id="C1", access_token="t")

    assert ok is True
    assert err is None
    body = requests_mock.last_request.json()
    chunks = [message["text"] for message in body["messages"]]
    assert len(chunks) == 2
    assert all(len(chunk) <= LINE_TEXT_LIMIT for chunk in chunks)
    assert "".join(chunks) == long_text
    assert requests_mock.call_count == 1


@pytest.mark.parametrize("parts", [1, LINE_MESSAGE_LIMIT])
@pytest.mark.parametrize("early_newline", [False, True])
def test_exact_message_capacity_is_sent_without_losing_text(
    requests_mock, parts, early_newline
):
    requests_mock.post(PUSH_URL, status_code=200, json={})
    text = "摘" * (LINE_TEXT_LIMIT * parts)
    if early_newline:
        # At full capacity, cutting early at this newline would require an
        # extra message. The splitter must use the available space instead.
        text = text[:10] + "\n" + text[11:]

    ok, err = push_message(text=text, group_id="C1", access_token="t")

    assert ok is True
    assert err is None
    messages = requests_mock.last_request.json()["messages"]
    assert len(messages) == parts
    assert all(message["type"] == "text" for message in messages)
    assert all(len(message["text"]) == LINE_TEXT_LIMIT for message in messages)
    assert "".join(message["text"] for message in messages) == text
    assert requests_mock.call_count == 1


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("😀" * 2501, 2),
        ("摘" * 4999 + "😀", 2),
        ("😀" * 12499 + "摘\n", 5),
    ],
    ids=["emoji-over-one-part", "mixed-boundary", "exact-five-parts"],
)
def test_supplementary_unicode_respects_utf16_message_limits(
    requests_mock, text, parts
):
    requests_mock.post(PUSH_URL, status_code=200, json={})

    ok, err = push_message(text=text, group_id="C1", access_token="synthetic-token")

    assert (ok, err) == (True, None)
    chunks = [message["text"] for message in requests_mock.last_request.json()["messages"]]
    assert len(chunks) == parts
    assert all(0 < len(chunk.encode("utf-16-le")) // 2 <= LINE_TEXT_LIMIT for chunk in chunks)
    assert "".join(chunks) == text
    assert requests_mock.call_count == 1


def test_emoji_over_combined_utf16_limit_is_rejected_without_request(requests_mock):
    ok, err = push_message(
        text="😀" * 12501, group_id="C1", access_token="synthetic-token"
    )

    assert ok is False
    assert "too long" in err
    assert requests_mock.request_history == []


def test_message_over_combined_limit_rejected_without_network_call(requests_mock):
    # Deliberately no mock registration — if the function tried to send,
    # requests-mock would raise NoMockAddress. We verify nothing is sent.
    long_text = "x" * (LINE_TEXT_LIMIT * LINE_MESSAGE_LIMIT + 1)
    ok, err = push_message(text=long_text, group_id="C1", access_token="t")

    assert ok is False
    assert "too long" in err
    assert requests_mock.request_history == []


def test_error_message_does_not_leak_token_or_group_id(requests_mock):
    requests_mock.post(
        PUSH_URL,
        status_code=403,
        json={"message": "Forbidden for C-supersecret using tok-supersecret"},
    )
    ok, err = push_message(
        text="hi", group_id="C-supersecret", access_token="tok-supersecret"
    )
    assert ok is False
    assert "supersecret" not in err
    assert err == "HTTP 403: Forbidden for [redacted] using [redacted]"


def test_plain_text_error_message_does_not_leak_secrets(requests_mock):
    requests_mock.post(
        PUSH_URL,
        status_code=502,
        text="Proxy rejected tok-supersecret for C-supersecret",
    )
    ok, err = push_message(
        text="hi", group_id="C-supersecret", access_token="tok-supersecret"
    )
    assert ok is False
    assert "supersecret" not in err
    assert err == "HTTP 502: Proxy rejected [redacted] for [redacted]"
