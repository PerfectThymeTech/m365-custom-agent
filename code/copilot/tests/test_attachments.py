import asyncio
import logging
import os
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import pytest
from app.copilot.activity_shape import activity_shape
from azure.ai.contentunderstanding.models import DocumentContent
from azure.core.exceptions import ClientAuthenticationError, HttpResponseError
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core import TurnContext
from opentelemetry.instrumentation.utils import is_http_instrumentation_enabled

BOT = "11111111-1111-1111-1111-111111111111"
HOME = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
HOST = "contoso-my.sharepoint.com"
TARGET = "/files/O'Brien%2freport%20%25.pdf?sig=a%2Bb&x=1&x=2&TeMpAuTh=private"
LINK = f"https://{HOST}{TARGET}"


@pytest.fixture(scope="module")
def app():
    with patch.dict(
        os.environ,
        BASE_URL="example.invalid",
        APPLICATIONINSIGHTS_CONNECTION_STRING="test",
        USER_AUTHORIZATION_GRAPH_OAUTH_CONNECTION_NAME="test",
        AZURE_CONTENT_UNDERSTANDING_ENDPOINT="https://example.invalid",
        AZURE_CONTENT_UNDERSTANDING_API_KEY="test",
        AZURE_COSMOS_ENDPOINT="",
        AZURE_COSMOS_DATABASE_ID="test",
        AZURE_AI_FOUNDRY_PROJECT_ENDPOINT="https://example.services.ai.azure.com/api/projects/test",
        AZURE_AI_FOUNDRY_PROJECT_ID="test",
        AZURE_OPENAI_ENDPOINT="https://example.invalid/",
        AUTH_TYPE="UserManagedIdentity",
        CLIENT_ID=BOT,
        MANAGED_IDENTITY_CLIENT_ID="33333333-3333-3333-3333-333333333333",
        TENANT_ID=HOME,
    ):
        from app.copilot import common, handler_msteams, handler_webchat
        from app.files import downloads
        from app.models.agents import UserConversationStoreItem, UserStateStoreItem
        from app.models.attachments import AttachmentContent

        yield SimpleNamespace(
            downloads=downloads,
            common=common,
            teams=handler_msteams.MSTeamsHandler,
            webchat=handler_webchat.WebchatHandler,
            state=UserStateStoreItem,
            conversation=UserConversationStoreItem,
            content=AttachmentContent,
        )


def file(name="report.pdf", link=LINK, **fields):
    return {
        "name": name,
        "contentType": "application/vnd.microsoft.teams.file.download.info",
        "content": {"downloadUrl": link, "uniqueId": "id", "fileType": "pdf", **fields},
    }


def context(*attachments, channel="msteams"):
    activity = Activity.model_validate(
        {
            "type": "message",
            "id": "message",
            "from": {"id": "user"},
            "conversation": {"id": "chat"},
            "channelId": channel,
            "channelData": {"tenant": {"id": HOME}},
            "attachments": list(attachments),
        }
    )
    stream = Mock(_ended=False, end_stream=AsyncMock())
    return SimpleNamespace(activity=activity, streaming_response=stream)


@pytest.fixture
def io(app, monkeypatch):
    identity = MagicMock()
    token = AsyncMock(return_value=SimpleNamespace(token="private-token"))
    identity.return_value.__aenter__.return_value.get_token = token
    monkeypatch.setattr(app.downloads, "ManagedIdentityCredential", identity)
    clock = Mock()
    clock.now.return_value = datetime(2027, 2, 28, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(app.downloads, "datetime", clock)
    response = MagicMock(status=200, read=AsyncMock(return_value=b"private-document"))
    response.__aenter__.return_value = response

    def request(*args, **kwargs):
        assert not is_http_instrumentation_enabled()
        return response

    get = Mock(side_effect=request)
    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    stream = AsyncMock()
    monkeypatch.setattr(app.common, "stream_string_in_chunks", stream)
    analyze = Mock()
    analyze.return_value.result.return_value.contents = [
        DocumentContent(markdown="private-text")
    ]
    monkeypatch.setattr(
        "app.files.extraction.ContentUnderstandingClient.begin_analyze_binary", analyze
    )
    return SimpleNamespace(
        identity=identity,
        token=token,
        get=get,
        response=response,
        clock=clock,
        stream=stream,
        analyze=analyze,
    )


def download(app, link=LINK, channel_tenant=HOME, **fields):
    content = app.content.model_validate(file(link=link, **fields)["content"])
    return asyncio.run(
        app.downloads.download_teams_file(content, {"tenant": {"id": channel_tenant}})
    )


def messages(io):
    return "".join(call.args[1] for call in io.stream.await_args_list)


@pytest.mark.parametrize(
    "channel,kind,expected",
    [
        ("msteams:COPILOT", "message", 1),
        ("msteams:COPILOT", "invoke", 0),
        ("msteams", "message", 1),
        ("msteams", "invoke", 0),
        ("webchat", "message", 0),
    ],
)
def test_incoming_shape_before_sdk(app, monkeypatch, caplog, channel, kind, expected):
    from app.api.v1.endpoints import messages as endpoint

    payload = {
        "channelId": channel,
        "type": kind,
        "id": "private-id",
        "text": "private prompt",
        "attachments": [file("private.pdf"), {"contentType": "private/type"}],
        "entities": [{"type": "mention"}, {"type": "private-entity"}],
        "channelData": {"private-key": {"fileReference": {"id": "private-id"}}},
    }
    request = SimpleNamespace(json=AsyncMock(return_value=payload))

    async def process(**kwargs):
        assert kwargs["request"] is request
        assert kwargs["agent_application"] is endpoint.copilot_apps[channel]
        records = [
            r
            for r in caplog.records
            if getattr(r, "code", "") == "COPILOT_MESSAGE_SHAPE"
        ]
        assert len(records) == expected
        if records:
            record = records[0]
            assert record.levelno == logging.INFO
            assert record.raw_channel == channel
            assert record.copilot_source == (
                "explicit" if channel == "msteams:COPILOT" else "not_detected"
            )
            assert record.attachment_count == 2
            assert record.attachment_types == payload["attachments"][0]["contentType"]
            assert record.attachment_unknown_types == 1
            assert record.attachment_file_keys == "downloadUrl,fileType,uniqueId"
            assert record.entity_types == "mention"
            assert record.entity_unknown_types == 1
            assert record.channel_file_keys == "fileReference"
            assert "private" not in str(vars(record))
            assert HOST not in str(vars(record))
        return "processed"

    monkeypatch.setattr(endpoint, "start_agent_process", process)
    assert asyncio.run(endpoint.post_message(request, Mock())) == "processed"
    request.json.assert_awaited_once()


@pytest.mark.parametrize("entity_type", ["ProductInfo", "productInfo"])
def test_raw_teams_copilot_shape_precedes_sdk_normalization(
    app, monkeypatch, caplog, entity_type
):
    from app.api.v1.endpoints import messages as endpoint

    payload = {
        "type": "message",
        "channelId": "msteams",
        "id": "private-id",
        "timestamp": "2026-12-17T15:00:00.125+01:00",
        "from": {"id": "private-user"},
        "conversation": {"id": "private-chat"},
        "text": "private prompt",
        "entities": [{"type": "clientInfo"}, {"type": entity_type, "id": "COPILOT"}],
        "channelData": {"tenant": {"id": "private-tenant"}},
    }
    original = deepcopy(payload)
    request = SimpleNamespace(json=AsyncMock(return_value=payload))

    async def process(**kwargs):
        assert kwargs["request"] is request
        assert kwargs["agent_application"] is endpoint.copilot_apps["msteams"]
        assert payload == original
        (record,) = [
            r
            for r in caplog.records
            if getattr(r, "code", "") == "COPILOT_MESSAGE_SHAPE"
        ]
        assert record.raw_channel == "msteams"
        assert record.copilot_source == "productInfo"
        assert record.entity_types == "ProductInfo,clientInfo"
        assert record.attachment_count == 0
        assert record.activity_age_ms == 4875
        assert "private" not in str(vars(record))
        assert payload["timestamp"] not in str(vars(record))
        activity = Activity.model_validate(payload)
        assert activity.channel_id == "msteams:COPILOT"

    monkeypatch.setattr(endpoint, "start_agent_process", process)
    with patch("app.copilot.activity_shape.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 17, 14, 0, 5, tzinfo=UTC)
        asyncio.run(endpoint.post_message(request, Mock()))
    assert payload == original


@pytest.mark.parametrize("timestamp", [None, [], "private", "2026-12-17T14:00:00"])
def test_unknown_first_product_and_invalid_timestamps_are_not_logged(timestamp):
    shape = activity_shape(
        {
            "channelId": "msteams",
            "timestamp": timestamp,
            "entities": [
                {"type": "productInfo", "id": "private-product"},
                {"type": "ProductInfo", "id": "COPILOT"},
            ],
        }
    )
    assert shape["copilot_source"] == "other_product"
    assert "activity_age_ms" not in shape
    assert "private" not in str(shape)


def test_shape_finds_references_without_attachments_and_hides_dynamic_keys():
    shape = activity_shape(
        {
            "private.pdf": {"value": [{"fileId": "private-id"}]},
            "entities": [
                {"type": "clientInfo", "private": [{"driveItem": {"id": "private"}}]}
            ],
            "channelData": {"context": {"private": {"files": [{"contentUrl": LINK}]}}},
        }
    )
    assert shape["attachment_count"] == 0
    assert shape["activity_keys"] == "channelData,entities"
    assert shape["activity_file_keys"] == "fileId"
    assert shape["entity_keys"] == "driveItem,id,type"
    assert shape["entity_file_keys"] == "driveItem"
    assert shape["channel_file_keys"] == "contentUrl,files"
    for prefix in ("activity", "entity", "channel"):
        assert shape[f"{prefix}_unknown_keys"] == 1
    assert "private" not in str(shape)
    assert not shape["shape_truncated"]


def test_shape_distinguishes_absent_and_malformed_collections():
    empty = activity_shape({})
    assert empty["attachment_count"] == empty["entity_count"] == 0
    malformed = activity_shape(
        {"attachments": None, "entities": {}, "channelData": "unexpected"}
    )
    assert malformed["attachment_count"] == malformed["entity_count"] == -1
    assert not malformed["channel_is_object"]
    mixed = activity_shape(
        {"attachments": [None, {"contentType": []}], "entities": [1, {"type": {}}]}
    )
    assert mixed["attachment_unknown_types"] == mixed["entity_unknown_types"] == 2


def test_shape_bounds_inspection_without_losing_counts_or_other_sections():
    nested = {"fileId": "private"}
    for _ in range(1000):
        nested = {"context": nested}
    shape = activity_shape(
        {
            "attachments": [None] * 10000,
            "entities": [nested],
            "channelData": {"fileReference": {}},
        }
    )
    assert shape["shape_truncated"]
    assert shape["attachment_count"] == 10000
    assert shape["attachment_unknown_types"] == 32
    assert not shape["entity_file_keys"]
    assert shape["channel_file_keys"] == "fileReference"


def test_bearer_preserves_signed_target_and_prefers_file_tenant(app, io, caplog):
    caplog.set_level(logging.DEBUG)
    assert (
        download(app, channel_tenant=OTHER, tenantId=HOME.upper())
        == b"private-document"
    )
    io.identity.assert_called_once_with(client_id=BOT)
    io.token.assert_awaited_once_with(f"https://{HOST}/.default")
    url = io.get.call_args.args[0]
    assert url.raw_path_qs == TARGET
    io.get.assert_called_once_with(
        url, headers={"Authorization": "Bearer private-token"}, allow_redirects=False
    )
    assert is_http_instrumentation_enabled()
    assert any(
        getattr(r, "auth_mode", None) == "bearer" and r.has_tempauth
        for r in caplog.records
    )
    assert "private" not in str([vars(r) for r in caplog.records])


def test_activity_tenant_and_bearer_without_tempauth_after_cutoff(app, io, caplog):
    io.clock.now.return_value = datetime(2027, 3, 2, tzinfo=UTC)
    download(app, "https://contoso.sharepoint.com/sites/a/file")
    io.token.assert_awaited_once_with("https://contoso.sharepoint.com/.default")
    assert io.get.call_args.kwargs["headers"]["Authorization"] == "Bearer private-token"
    assert any(
        getattr(r, "auth_mode", None) == "bearer" and not r.has_tempauth
        for r in caplog.records
    )


@pytest.mark.parametrize("tenant,channel", [(OTHER, HOME), ("", HOME), (None, None)])
def test_missing_or_foreign_tenant_does_not_send_home_token(app, io, tenant, channel):
    with pytest.raises(app.downloads.FileDownloadError, match="tenant"):
        download(app, tenantId=tenant, channel_tenant=channel)
    io.identity.assert_not_called()
    io.get.assert_not_called()


def test_client_secret_cannot_supply_file_credentials(app, io, monkeypatch):
    monkeypatch.setattr(app.downloads.settings, "AUTH_TYPE", "ClientSecret")
    with pytest.raises(app.downloads.FileDownloadError, match="managed identity"):
        download(app)
    io.identity.assert_not_called()
    io.get.assert_not_called()


@pytest.mark.parametrize(
    "link",
    [
        "http://contoso.sharepoint.com/file",
        "https://contoso.sharepoint.com.example.org/file",
        "https://notsharepoint.com/file",
        "https://user@contoso.sharepoint.com/file",
        "https://contoso.sharepoint.com:444/file",
        "https://contoso.sharepoint.com/file#fragment",
        "https://contoso.sharepoint.com/\r\nfile",
        "https://[invalid/file",
    ],
)
def test_reject_untrusted_destination_before_token_or_get(app, io, link):
    with pytest.raises(app.downloads.FileDownloadError, match="Invalid Teams"):
        download(app, link)
    io.identity.assert_not_called()
    io.get.assert_not_called()


def test_token_failure_before_cutoff_uses_original_tempauth_link(app, io, caplog):
    io.token.side_effect = ClientAuthenticationError("private-error")
    download(app)
    io.token.assert_awaited_once()
    url = io.get.call_args.args[0]
    assert url.raw_path_qs == TARGET
    io.get.assert_called_once_with(url, headers={}, allow_redirects=False)
    assert any(getattr(r, "auth_mode", None) == "tempauth" for r in caplog.records)
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "query,at_cutoff",
    [("", False), ("?x=tempauth&nottempauth=value", False), ("?tempauth=value", True)],
)
def test_token_failure_without_eligible_fallback_never_downloads(
    app, io, query, at_cutoff
):
    if at_cutoff:
        io.clock.now.return_value = datetime(2027, 3, 1, tzinfo=UTC)
    io.token.side_effect = ClientAuthenticationError("private-error")
    with pytest.raises(app.downloads.FileDownloadError, match="authentication failed"):
        download(app, f"https://{HOST}/file{query}")
    io.get.assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 403, 404, 429, 500])
def test_http_failure_never_retries_reads_or_analyzes(app, io, status):
    io.response.status = status
    state = asyncio.run(app.teams.handle_attachments(context(file()), app.state()))
    io.get.assert_called_once()
    io.response.read.assert_not_awaited()
    io.analyze.assert_not_called()
    assert not state.file_uploaded and not state.document_extraction_results.documents
    assert "File not added" in messages(io) and "100%" not in messages(io)


def test_mixed_files_preserve_prior_state_and_keep_sensitive_data_out_of_logs(
    app, io, caplog
):
    caplog.set_level(logging.DEBUG)
    state = app.state()
    asyncio.run(app.teams.handle_attachments(context(file("prior.pdf")), state))
    io.stream.reset_mock()
    io.analyze.reset_mock()
    malformed = file("malformed.pdf")
    del malformed["content"]["uniqueId"]
    ctx = context(
        malformed,
        file("foreign.pdf", tenantId=OTHER),
        file("good.pdf"),
        file("empty.pdf"),
        file("error.pdf"),
    )
    io.analyze.side_effect = [
        io.analyze.return_value,
        Mock(result=Mock(return_value=SimpleNamespace(contents=[]))),
        HttpResponseError("private-error"),
    ]
    asyncio.run(app.teams.handle_attachments(ctx, state))
    assert [d.title for d in state.document_extraction_results.documents] == [
        "prior.pdf",
        "good.pdf",
    ]
    assert not app.state().document_extraction_results.documents
    assert state.file_uploaded and io.analyze.call_count == 3
    assert io.analyze.call_args.kwargs["binary_input"] == b"private-document"
    text = messages(io)
    assert text.count("File not added") == 4 and text.count("100%") == 1
    assert "Added to the context: `good.pdf`." in text
    assert "private" not in text + str([vars(r) for r in caplog.records])


@pytest.mark.parametrize(
    "channel", ["msteams", "msteams:COPILOT", "webchat", "default"]
)
def test_members_added_routes_to_upload_welcome(app, channel, monkeypatch, caplog):
    from app.api.v1.endpoints.messages import copilot_apps

    agent = copilot_apps[channel]
    activity = Activity.model_validate(
        {
            "type": "conversationUpdate",
            "id": "join",
            "channelId": channel,
            "from": {"id": "user"},
            "conversation": {"id": "chat"},
            "membersAdded": [{"id": "user"}],
        }
    )
    ctx = TurnContext(Mock(), activity)
    ctx.send_activity = AsyncMock()
    sign_in = AsyncMock(return_value=Mock(sign_in_complete=Mock(return_value=True)))
    monkeypatch.setattr(agent.auth, "_start_or_continue_sign_in", sign_in)

    asyncio.run(agent.on_turn(ctx))

    assert any(getattr(record, "code", None) == "ON_TURN" for record in caplog.records)
    assert sign_in.await_args.args[-1] == "GRAPH"
    ctx.send_activity.assert_awaited_once()
    expected = "unsupported channel" if channel == "default" else "upload a single PDF"
    assert expected in ctx.send_activity.await_args.args[0]


def test_failed_turn_does_not_answer_from_previous_files(app, io, monkeypatch):
    from app.copilot import activities_msteams

    state = app.state()
    asyncio.run(app.teams.handle_attachments(context(file()), state))
    state.suggested_actions = {"old": "old prompt"}
    before = state.store_item_to_json()
    history = app.conversation([{"role": "user", "content": "previous"}])
    turn = Mock(get_value=Mock(side_effect=[state, history]))
    ctx = context(file("failed.pdf"))
    io.get.side_effect = aiohttp.ClientConnectionError(LINK)
    agent = AsyncMock()
    monkeypatch.setattr(app.teams, "handle_agent_response", agent)
    scenario = Mock()
    monkeypatch.setattr(app.common, "ScenarioHandler", scenario)
    asyncio.run(activities_msteams.on_message(ctx, turn))
    ctx.streaming_response.end_stream.assert_awaited_once()
    agent.assert_not_awaited()
    scenario.assert_not_called()
    turn.set_value.assert_not_called()
    assert history.conversation_history == [{"role": "user", "content": "previous"}]
    assert state.store_item_to_json() == before
    assert "Download failed" in messages(io) and LINK not in messages(io)


def test_mixed_upload_uses_session_without_saving_document_messages(
    app, io, monkeypatch
):
    from agents.usage import Usage
    from app.agents import root
    from app.copilot import activities_msteams

    state = app.state()
    previous = {"role": "user", "content": "previous"}
    history = app.conversation([previous])
    turn = Mock(get_value=Mock(side_effect=[state, history]))
    ctx = context(file("good.pdf"), file("foreign.pdf", tenantId=OTHER))
    ctx.activity.text = "summarize"
    scenario = AsyncMock()
    monkeypatch.setattr(app.common.ScenarioHandler, "send", scenario)
    monkeypatch.setitem(root.BACKGROUND_TASKS_DICT, ctx.activity.id, Mock())
    monkeypatch.setattr(
        activities_msteams,
        "get_suggested_actions_from_agent",
        AsyncMock(return_value=SimpleNamespace(suggested_actions=[])),
    )

    def run_streamed(*, input, session, run_config, **kwargs):
        assert not run_config.trace_include_sensitive_data
        assert [item["role"] for item in input] == ["developer", "user"]
        assert (
            "good.pdf" in input[0]["content"] and "private-text" in input[0]["content"]
        )

        async def events():
            assert await session.get_items() == [previous]
            await session.add_items(input)
            yield SimpleNamespace(type="completed")

        return SimpleNamespace(
            stream_events=events, context_wrapper=SimpleNamespace(usage=Usage())
        )

    monkeypatch.setattr(root.Runner, "run_streamed", staticmethod(run_streamed))
    asyncio.run(activities_msteams.on_message(ctx, turn))
    scenario.assert_awaited_once_with(context=ctx)
    assert history.conversation_history == [
        previous,
        {"role": "user", "content": "summarize"},
    ]
    turn.set_value.assert_any_call(
        path="ConversationState.user_conversation_store_item", value=history
    )
    turn.set_value.assert_any_call(
        path="ConversationState.user_state_store_item", value=state
    )


def test_webchat_never_uses_teams_credentials(app, io):
    link = "https://example.invalid/webchat?token=private"
    ctx = context(
        {"contentType": "application/pdf", "contentUrl": link, "name": "web.pdf"},
        channel="webchat",
    )
    state = asyncio.run(app.webchat.handle_attachments(ctx, app.state()))
    io.identity.assert_not_called()
    io.get.assert_called_once_with(link)
    assert (
        state.file_uploaded
        and state.document_extraction_results.documents[0].title == "web.pdf"
    )
