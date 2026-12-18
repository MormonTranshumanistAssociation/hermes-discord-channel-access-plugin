import json
import sys
from pathlib import Path

import pytest

from discord_channel_access import register
from discord_channel_access import tools as plugin_tools


GUILD_ID = "100000000000000001"
CHANNEL_TEXT_ID = "200000000000000001"
CHANNEL_NEWS_ID = "200000000000000002"
CHANNEL_VOICE_ID = "200000000000000003"
CHANNEL_RANDOM_ID = "200000000000000004"
THREAD_ID = "300000000000000001"
MSG_1_ID = "400000000000000001"
MSG_2_ID = "400000000000000002"
MSG_PARENT_ID = "400000000000000003"
MSG_NEW_ID = "400000000000000004"
MSG_AUDIO_ID = "400000000000000005"


class DummyContext:
    def __init__(self):
        self.tools = []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)


class FakeResponse:
    def __init__(self, status_code, payload=None, text="", headers=None, content=b""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.headers = headers or {"content-type": "application/json"}
        self.content = content
        self.closed = False

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def iter_content(self, chunk_size=65536):
        if not self.content:
            return
        for idx in range(0, len(self.content), chunk_size):
            yield self.content[idx : idx + chunk_size]

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def test_register_requires_discord_bot_token(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="DISCORD_BOT_TOKEN"):
        register(DummyContext())


def test_register_registers_four_tools(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    ctx = DummyContext()

    register(ctx)

    assert [tool["name"] for tool in ctx.tools] == [
        "discord_list_channels",
        "discord_read_messages",
        "discord_download_messages",
        "discord_send_message",
    ]


def test_request_json_retries_on_rate_limit():
    sleeps = []
    responses = [
        FakeResponse(429, payload={"retry_after": 0.25}),
        FakeResponse(200, payload={"ok": True}),
    ]

    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, headers=None, params=None, timeout=None, stream=False):
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "stream": stream,
                }
            )
            return responses.pop(0)

    session = Session()
    client = plugin_tools.DiscordRESTClient("test-token", session=session, sleep_fn=sleeps.append)

    payload = client._request_json("GET", "/users/@me")

    assert payload == {"ok": True}
    assert sleeps == [0.25]
    assert len(session.calls) == 2
    assert session.calls[0]["headers"]["Authorization"] == "Bot test-token"


def test_list_channels_filters_inaccessible_channels(monkeypatch):
    client = plugin_tools.DiscordRESTClient("test-token", session=object(), sleep_fn=lambda *_: None)

    def fake_request_json(method, path, params=None):
        assert method == "GET"
        if path == "/users/@me/guilds":
            return [{"id": GUILD_ID, "name": "Guild One"}]
        if path == f"/guilds/{GUILD_ID}/channels":
            return [
                {"id": CHANNEL_TEXT_ID, "guild_id": GUILD_ID, "name": "general", "type": 0},
                {"id": CHANNEL_NEWS_ID, "guild_id": GUILD_ID, "name": "announcements", "type": 5},
                {"id": CHANNEL_VOICE_ID, "guild_id": GUILD_ID, "name": "voice", "type": 2},
            ]
        if path == f"/guilds/{GUILD_ID}/threads/active":
            return {
                "threads": [
                    {
                        "id": THREAD_ID,
                        "guild_id": GUILD_ID,
                        "parent_id": CHANNEL_TEXT_ID,
                        "name": "incident-thread",
                        "type": 11,
                    }
                ]
            }
        if path == f"/channels/{CHANNEL_TEXT_ID}/messages":
            return [{"id": MSG_1_ID}]
        if path == f"/channels/{THREAD_ID}/messages":
            return []
        if path == f"/channels/{CHANNEL_NEWS_ID}/messages":
            raise plugin_tools.DiscordRequestError(403, "Forbidden")
        raise AssertionError(f"Unexpected request: {path}")

    monkeypatch.setattr(client, "_request_json", fake_request_json)

    channels = client.list_channels()

    assert [channel["id"] for channel in channels] == [CHANNEL_TEXT_ID, THREAD_ID]
    assert channels[0]["guild_name"] == "Guild One"
    assert channels[1]["parent_id"] == CHANNEL_TEXT_ID


def test_read_messages_returns_chronological_normalized_messages(monkeypatch):
    client = plugin_tools.DiscordRESTClient("test-token", session=object(), sleep_fn=lambda *_: None)

    def fake_request_json(method, path, params=None):
        assert method == "GET"
        if path == f"/channels/{CHANNEL_TEXT_ID}":
            return {"id": CHANNEL_TEXT_ID, "guild_id": GUILD_ID, "name": "general", "type": 0}
        if path == f"/channels/{CHANNEL_TEXT_ID}/messages":
            return [
                {
                    "id": MSG_2_ID,
                    "content": "second",
                    "timestamp": "2026-03-19T16:01:00.000000+00:00",
                    "author": {"id": "500000000000000002", "username": "bob", "global_name": "Bob"},
                    "attachments": [
                        {
                            "id": "600000000000000001",
                            "filename": "note.txt",
                            "url": "https://cdn.discordapp.com/attachments/1/2/note.txt",
                            "size": 12,
                            "content_type": "text/plain",
                        }
                    ],
                    "embeds": [],
                },
                {
                    "id": MSG_1_ID,
                    "content": "first",
                    "timestamp": "2026-03-19T16:00:00.000000+00:00",
                    "author": {"id": "500000000000000001", "username": "alice", "global_name": None},
                    "attachments": [],
                    "embeds": [],
                },
            ]
        raise AssertionError(f"Unexpected request: {path}")

    monkeypatch.setattr(client, "_request_json", fake_request_json)

    result = client.read_messages(CHANNEL_TEXT_ID, limit=2)

    assert result["channel"]["id"] == CHANNEL_TEXT_ID
    assert [message["id"] for message in result["messages"]] == [MSG_1_ID, MSG_2_ID]
    assert result["messages"][0]["author"]["username"] == "alice"
    assert result["messages"][1]["attachments"][0]["filename"] == "note.txt"


def test_create_message_posts_json_payload():
    class Session:
        def __init__(self):
            self.calls = []

        def request(
            self,
            method,
            url,
            headers=None,
            params=None,
            timeout=None,
            stream=False,
            json=None,
            data=None,
            files=None,
        ):
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "timeout": timeout,
                    "stream": stream,
                    "json": json,
                    "data": data,
                    "files": files,
                }
            )
            return FakeResponse(
                200,
                payload={
                    "id": MSG_NEW_ID,
                    "content": "hello world",
                    "timestamp": "2026-03-31T17:00:00.000000+00:00",
                    "author": {"id": "500000000000000099", "username": "parley", "global_name": "Parley's Ghost"},
                    "attachments": [],
                    "embeds": [],
                },
            )

    session = Session()
    client = plugin_tools.DiscordRESTClient("test-token", session=session, sleep_fn=lambda *_: None)

    result = client.create_message(CHANNEL_TEXT_ID, content="hello world", reply_to_message_id=MSG_PARENT_ID)

    assert result["id"] == MSG_NEW_ID
    assert result["content"] == "hello world"
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith(f"/channels/{CHANNEL_TEXT_ID}/messages")
    assert call["json"]["content"] == "hello world"
    assert call["json"]["message_reference"]["message_id"] == MSG_PARENT_ID
    assert call["files"] is None


def test_create_message_with_attachments_uses_multipart_payload(tmp_path):
    audio_path = tmp_path / "reply.ogg"
    audio_path.write_bytes(b"voice-bytes")

    class Session:
        def __init__(self):
            self.calls = []

        def request(
            self,
            method,
            url,
            headers=None,
            params=None,
            timeout=None,
            stream=False,
            json=None,
            data=None,
            files=None,
        ):
            file_entries = []
            for name, payload in files or []:
                filename, fh, content_type = payload
                file_entries.append(
                    {
                        "name": name,
                        "filename": filename,
                        "content_type": content_type,
                        "content": fh.read(),
                    }
                )
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "timeout": timeout,
                    "stream": stream,
                    "json": json,
                    "data": data,
                    "files": file_entries,
                }
            )
            return FakeResponse(
                200,
                payload={
                    "id": MSG_AUDIO_ID,
                    "content": "voice reply",
                    "timestamp": "2026-03-31T17:01:00.000000+00:00",
                    "author": {"id": "500000000000000099", "username": "parley", "global_name": "Parley's Ghost"},
                    "attachments": [
                        {
                            "id": "600000000000000001",
                            "filename": "reply.ogg",
                            "url": "https://cdn.discordapp.com/attachments/1/2/reply.ogg",
                            "size": 11,
                            "content_type": "audio/ogg",
                        }
                    ],
                    "embeds": [],
                },
            )

    session = Session()
    client = plugin_tools.DiscordRESTClient("test-token", session=session, sleep_fn=lambda *_: None)

    result = client.create_message(CHANNEL_TEXT_ID, content="voice reply", attachment_paths=[audio_path])

    assert result["id"] == MSG_AUDIO_ID
    call = session.calls[0]
    assert call["json"] is None
    assert json.loads(call["data"]["payload_json"])["content"] == "voice reply"
    assert call["files"][0]["name"] == "files[0]"
    assert call["files"][0]["filename"] == "reply.ogg"
    assert call["files"][0]["content"] == b"voice-bytes"


def test_create_message_with_attachments_rewinds_streams_on_429_retry(tmp_path):
    first_path = tmp_path / "reply.ogg"
    first_path.write_bytes(b"voice-bytes")
    second_path = tmp_path / "notes.txt"
    second_path.write_bytes(b"second-payload")

    sleeps = []
    responses = [
        FakeResponse(429, payload={"retry_after": 0.1}),
        FakeResponse(
            200,
            payload={
                "id": MSG_AUDIO_ID,
                "content": "retry upload",
                "timestamp": "2026-03-31T17:01:00.000000+00:00",
                "author": {"id": "500000000000000099", "username": "parley", "global_name": "Parley's Ghost"},
                "attachments": [],
                "embeds": [],
            },
        ),
    ]

    class Session:
        def __init__(self):
            self.calls = []

        def request(
            self,
            method,
            url,
            headers=None,
            params=None,
            timeout=None,
            stream=False,
            json=None,
            data=None,
            files=None,
        ):
            # Simulate real requests behavior: consume each stream without rewinding it.
            file_entries = []
            for name, payload in files or []:
                filename, fh, content_type = payload
                file_entries.append(
                    {
                        "name": name,
                        "filename": filename,
                        "content_type": content_type,
                        "content": fh.read(),
                    }
                )
            self.calls.append({"files": file_entries})
            return responses.pop(0)

    session = Session()
    client = plugin_tools.DiscordRESTClient("test-token", session=session, sleep_fn=sleeps.append)

    result = client.create_message(
        CHANNEL_TEXT_ID,
        content="retry upload",
        attachment_paths=[first_path, second_path],
    )

    assert result["id"] == MSG_AUDIO_ID
    assert sleeps == [0.1]
    assert len(session.calls) == 2
    assert [entry["content"] for entry in session.calls[0]["files"]] == [b"voice-bytes", b"second-payload"]
    assert [entry["content"] for entry in session.calls[1]["files"]] == [b"voice-bytes", b"second-payload"]


def test_discord_send_message_returns_error_when_missing_content_and_attachments(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    result = json.loads(plugin_tools.discord_send_message({"channel_id": CHANNEL_TEXT_ID}))

    assert "error" in result
    assert "content or attachment_paths" in result["error"]


def test_discord_send_message_uses_client(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    class FakeClient:
        def create_message(self, channel_id, *, content=None, reply_to_message_id=None, attachment_paths=None):
            assert channel_id == CHANNEL_TEXT_ID
            assert content == "hello"
            assert reply_to_message_id == MSG_1_ID
            assert attachment_paths == []
            return {
                "id": MSG_NEW_ID,
                "content": "hello",
                "timestamp": "2026-03-31T17:02:00.000000+00:00",
                "author": {"id": "500000000000000099", "username": "parley", "display_name": "Parley's Ghost"},
                "attachments": [],
                "embeds": [],
            }

    monkeypatch.setattr(plugin_tools, "_build_client", lambda: FakeClient())

    result = json.loads(
        plugin_tools.discord_send_message(
            {"channel_id": CHANNEL_TEXT_ID, "content": "hello", "reply_to_message_id": MSG_1_ID}
        )
    )

    assert result["success"] is True
    assert result["message"]["id"] == MSG_NEW_ID


def test_export_history_writes_channel_transcript_and_manifest(tmp_path):
    class FakeClient:
        def get_channel(self, channel_id):
            assert channel_id == CHANNEL_TEXT_ID
            return {
                "id": CHANNEL_TEXT_ID,
                "guild_id": GUILD_ID,
                "guild_name": "Guild One",
                "name": "general",
                "type": 0,
            }

        def iter_messages(self, channel_id, before=None, after=None, max_messages=None):
            assert channel_id == CHANNEL_TEXT_ID
            return iter(
                [
                    {
                        "id": MSG_1_ID,
                        "timestamp": "2026-03-19T16:00:00Z",
                        "content": "hello",
                        "author": {"id": "500000000000000001", "username": "alice", "display_name": "Alice"},
                        "attachments": [
                            {
                                "id": "600000000000000001",
                                "filename": "hello.txt",
                                "url": "https://cdn.discordapp.com/attachments/1/2/hello.txt",
                                "content_type": "text/plain",
                                "size": 5,
                            }
                        ],
                        "embeds": [],
                    },
                    {
                        "id": MSG_2_ID,
                        "timestamp": "2026-03-19T16:01:00Z",
                        "content": "world",
                        "author": {"id": "500000000000000002", "username": "bob", "display_name": "Bob"},
                        "attachments": [],
                        "embeds": [],
                    },
                ]
            )

        def download_attachment(self, url, destination):
            destination.write_bytes(b"hello")
            return destination

    result = plugin_tools.export_history(
        FakeClient(),
        scope="channel",
        channel_id=CHANNEL_TEXT_ID,
        output_dir=tmp_path,
        export_format="jsonl",
        download_attachments=True,
    )

    manifest_path = Path(result["manifest_path"])
    transcript_path = Path(result["channels"][0]["transcript_path"])
    attachment_path = Path(result["channels"][0]["attachments"][0]["local_path"])

    assert manifest_path.exists()
    assert transcript_path.exists()
    assert attachment_path.exists()
    assert "600000000000000001" in attachment_path.name

    lines = transcript_path.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["id"] == MSG_1_ID

    manifest = json.loads(manifest_path.read_text())
    assert manifest["scope"] == "channel"
    assert manifest["total_messages"] == 2


def test_export_history_all_scope_writes_one_transcript_per_channel(tmp_path):
    class FakeClient:
        def list_channels(self, guild_id=None, include_archived_threads=False):
            assert guild_id is None
            return [
                {"id": CHANNEL_TEXT_ID, "guild_id": GUILD_ID, "guild_name": "Guild One", "name": "general", "type": 0},
                {"id": CHANNEL_RANDOM_ID, "guild_id": GUILD_ID, "guild_name": "Guild One", "name": "random", "type": 0},
            ]

        def get_channel(self, channel_id):
            return {"id": channel_id, "guild_id": GUILD_ID, "guild_name": "Guild One", "name": channel_id, "type": 0}

        def iter_messages(self, channel_id, before=None, after=None, max_messages=None):
            return iter(
                [
                    {
                        "id": MSG_1_ID,
                        "timestamp": "2026-03-19T16:00:00Z",
                        "content": f"message from {channel_id}",
                        "author": {"id": "500000000000000001", "username": "alice", "display_name": "Alice"},
                        "attachments": [],
                        "embeds": [],
                    }
                ]
            )

        def download_attachment(self, url, destination):
            raise AssertionError("Attachments should not be downloaded in this test")

    result = plugin_tools.export_history(
        FakeClient(),
        scope="all",
        output_dir=tmp_path,
        export_format="json",
        download_attachments=False,
    )

    manifest = json.loads(Path(result["manifest_path"]).read_text())
    transcript_paths = [Path(channel["transcript_path"]) for channel in result["channels"]]

    assert manifest["scope"] == "all"
    assert manifest["channels_exported"] == 2
    assert all(path.exists() for path in transcript_paths)


def test_download_attachment_omits_auth_disables_redirects_and_closes_response(tmp_path):
    response = FakeResponse(200, content=b"attachment-bytes")

    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, headers=None, params=None, timeout=None, stream=False, allow_redirects=None):
            self.calls.append(
                {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "stream": stream,
                    "allow_redirects": allow_redirects,
                }
            )
            return response

    session = Session()
    client = plugin_tools.DiscordRESTClient("super-secret-bot-token", session=session, sleep_fn=lambda *_: None)
    dest = tmp_path / "out" / "file.bin"

    written = client.download_attachment("https://cdn.discordapp.com/attachments/1/2/file.bin", dest)

    assert written == dest
    assert dest.read_bytes() == b"attachment-bytes"
    assert response.closed is True
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["stream"] is True
    assert call["allow_redirects"] is False
    assert not any(key.lower() == "authorization" for key in (call["headers"] or {}))


def test_download_attachment_follows_verified_cdn_redirect_without_auth(tmp_path):
    redirect_resp = FakeResponse(
        302,
        headers={"Location": "https://media.discordapp.net/attachments/1/2/file.png"},
    )
    final_resp = FakeResponse(200, content=b"png-data")
    queue = [redirect_resp, final_resp]

    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, headers=None, params=None, timeout=None, stream=False, allow_redirects=None):
            self.calls.append({"url": url, "headers": headers, "allow_redirects": allow_redirects})
            return queue.pop(0)

    session = Session()
    client = plugin_tools.DiscordRESTClient("super-secret-bot-token", session=session, sleep_fn=lambda *_: None)
    dest = tmp_path / "file.png"

    client.download_attachment("https://cdn.discordapp.com/attachments/1/2/file.png", dest)

    assert dest.read_bytes() == b"png-data"
    assert redirect_resp.closed is True
    assert final_resp.closed is True
    assert len(session.calls) == 2
    assert session.calls[0]["url"] == "https://cdn.discordapp.com/attachments/1/2/file.png"
    assert session.calls[1]["url"] == "https://media.discordapp.net/attachments/1/2/file.png"
    for call in session.calls:
        assert call["allow_redirects"] is False
        assert not any(key.lower() == "authorization" for key in (call["headers"] or {}))


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://cdn.discordapp.com/attachments/1/2/file.png",
        "https://evil.example/file.png",
        "https://cdn.discordapp.com.evil.example/file.png",
        "https://discord.com/api/v10/users/@me",
        "https://user:pass@cdn.discordapp.com/attachments/1/2/file.png",
        "https://cdn.discordapp.com:8443/attachments/1/2/file.png",
        "file:///etc/passwd",
        "",
    ],
)
def test_download_attachment_rejects_disallowed_urls(tmp_path, bad_url):
    class Session:
        def request(self, *args, **kwargs):
            raise AssertionError("Should not make any HTTP request for disallowed attachment URL")

    client = plugin_tools.DiscordRESTClient("super-secret-bot-token", session=Session(), sleep_fn=lambda *_: None)

    with pytest.raises(ValueError, match="Unsupported Discord attachment URL"):
        client.download_attachment(bad_url, tmp_path / "file.bin")


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example/steal-token",
        "http://cdn.discordapp.com/attachments/1/2/downgraded.png",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
def test_download_attachment_blocks_cross_host_or_insecure_redirect(tmp_path, redirect_target):
    redirect_resp = FakeResponse(302, headers={"Location": redirect_target})

    class Session:
        def __init__(self):
            self.calls = []

        def request(self, method, url, headers=None, params=None, timeout=None, stream=False, allow_redirects=None):
            self.calls.append(url)
            return redirect_resp

    session = Session()
    client = plugin_tools.DiscordRESTClient("super-secret-bot-token", session=session, sleep_fn=lambda *_: None)

    with pytest.raises(ValueError, match="Unsupported Discord attachment URL"):
        client.download_attachment("https://cdn.discordapp.com/attachments/1/2/file.png", tmp_path / "file.png")

    assert len(session.calls) == 1
    assert redirect_resp.closed is True
    assert not (tmp_path / "file.png").exists()


def test_download_attachment_closes_response_when_streaming_fails(tmp_path):
    class BrokenStreamResponse(FakeResponse):
        def iter_content(self, chunk_size=65536):
            yield b"partial"
            raise OSError("network dropped")

    response = BrokenStreamResponse(200)

    class Session:
        def request(self, *args, **kwargs):
            return response

    client = plugin_tools.DiscordRESTClient("test-token", session=Session(), sleep_fn=lambda *_: None)

    with pytest.raises(OSError, match="network dropped"):
        client.download_attachment("https://cdn.discordapp.com/attachments/1/2/file.png", tmp_path / "file.png")

    assert response.closed is True


def test_request_refuses_to_send_bot_token_to_non_api_url():
    class Session:
        def request(self, *args, **kwargs):
            raise AssertionError("Should never contact non-API URL with bot auth")

    client = plugin_tools.DiscordRESTClient("super-secret-bot-token", session=Session(), sleep_fn=lambda *_: None)

    with pytest.raises(ValueError, match="Refusing to send Discord bot token"):
        client._request("GET", "", url="https://evil.example/leak")


def test_attachment_paths_confines_to_allowed_dirs_and_blocks_secrets(tmp_path, monkeypatch):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    ok_file = allowed_dir / "reply.ogg"
    ok_file.write_bytes(b"ok")
    outside_file = outside_dir / "secret.txt"
    outside_file.write_bytes(b"top-secret")

    escaping_symlink = allowed_dir / "innocent.ogg"
    escaping_symlink.symlink_to(outside_file)

    secret_key = allowed_dir / "server.key"
    secret_key.write_text("PRIVATE KEY")
    secret_pem = allowed_dir / "cert.pem"
    secret_pem.write_text("CERT")
    dotenv = allowed_dir / ".env"
    dotenv.write_text("DISCORD_BOT_TOKEN=secret")
    ssh_key = allowed_dir / "id_ed25519"
    ssh_key.write_text("OPENSSH PRIVATE KEY")
    ssh_dir = allowed_dir / ".ssh"
    ssh_dir.mkdir()
    ssh_cfg = ssh_dir / "config"
    ssh_cfg.write_text("Host *")
    aws_dir = allowed_dir / ".aws"
    aws_dir.mkdir()
    aws_creds = aws_dir / "credentials"
    aws_creds.write_text("[default]")
    symlink_to_key = allowed_dir / "voice.ogg"
    symlink_to_key.symlink_to(secret_key)

    monkeypatch.setenv("DISCORD_ALLOWED_ATTACHMENT_DIRS", str(allowed_dir))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    # Allowed file validates cleanly
    assert plugin_tools._validate_attachment_path(ok_file) == ok_file.resolve()

    blocked_paths = [
        outside_file,
        Path("/etc/passwd"),
        escaping_symlink,
        secret_key,
        secret_pem,
        dotenv,
        ssh_key,
        ssh_cfg,
        aws_creds,
        symlink_to_key,
    ]
    for blocked in blocked_paths:
        with pytest.raises(ValueError):
            plugin_tools._validate_attachment_path(blocked)

        result = json.loads(
            plugin_tools.discord_send_message(
                {"channel_id": CHANNEL_TEXT_ID, "attachment_paths": [str(blocked)]}
            )
        )
        assert "error" in result


def test_export_history_confines_output_dir_and_blocks_escapes(tmp_path, monkeypatch):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()

    escape_link = allowed_dir / "escape"
    escape_link.symlink_to(outside_dir)

    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("DISCORD_ALLOWED_ATTACHMENT_DIRS", str(allowed_dir))

    class StubClient:
        def list_channels(self, guild_id=None, include_archived_threads=False):
            return []

    for bad_dir in [outside_dir, Path("/etc/discord-exports"), escape_link, allowed_dir / ".ssh"]:
        with pytest.raises(ValueError):
            plugin_tools.export_history(StubClient(), scope="all", output_dir=bad_dir)

    # Configured allowed dir succeeds
    res = plugin_tools.export_history(StubClient(), scope="all", output_dir=allowed_dir / "run-1")
    assert res["success"] is True
    assert Path(res["manifest_path"]).exists()


@pytest.mark.parametrize(
    "bad_id",
    [
        "../users/@me",
        "123/messages",
        "123?limit=1",
        "channel-1",
        "123456\n",
        "123456\r\n",
        "123 456",
        "١٢٣٤٥",
        True,
    ],
)
def test_snowflake_validation_rejects_invalid_ids(bad_id, monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    class FailSession:
        def request(self, *args, **kwargs):
            raise AssertionError("Should not reach HTTP layer with invalid snowflake ID")

    client = plugin_tools.DiscordRESTClient("test-token", session=FailSession(), sleep_fn=lambda *_: None)

    with pytest.raises(ValueError, match="snowflake"):
        client.get_channel(bad_id)
    with pytest.raises(ValueError, match="snowflake"):
        client.list_channels(guild_id=bad_id)
    with pytest.raises(ValueError, match="snowflake"):
        client.read_messages(CHANNEL_TEXT_ID, before=bad_id)
    with pytest.raises(ValueError, match="snowflake"):
        client.read_messages(CHANNEL_TEXT_ID, after=bad_id)
    with pytest.raises(ValueError, match="snowflake"):
        client.create_message(CHANNEL_TEXT_ID, content="hi", reply_to_message_id=bad_id)
    with pytest.raises(ValueError, match="snowflake"):
        plugin_tools.export_history(client, scope="channel", channel_id=bad_id, output_dir=tmp_path)
    with pytest.raises(ValueError, match="snowflake"):
        plugin_tools.export_history(client, scope="guild", guild_id=bad_id, output_dir=tmp_path)

    for fn, args in [
        (plugin_tools.discord_list_channels, {"guild_id": bad_id}),
        (plugin_tools.discord_read_messages, {"channel_id": bad_id}),
        (plugin_tools.discord_send_message, {"channel_id": bad_id, "content": "hi"}),
        (plugin_tools.discord_download_messages, {"scope": "channel", "channel_id": bad_id}),
    ]:
        payload = json.loads(fn(args))
        assert "error" in payload
        assert "snowflake" in payload["error"]


def test_download_message_attachments_prevents_duplicate_overwrite_and_traversal(tmp_path):
    payloads = {
        "https://cdn.discordapp.com/attachments/1/1/image.png": b"img-1",
        "https://cdn.discordapp.com/attachments/1/2/image.png": b"img-2",
        "https://cdn.discordapp.com/attachments/1/3/image.png": b"img-3",
        "https://cdn.discordapp.com/attachments/1/4/image.png": b"img-4",
        "https://cdn.discordapp.com/attachments/1/5/traversal": b"trav-1",
        "https://cdn.discordapp.com/attachments/1/6/win-traversal": b"trav-2",
    }

    class FakeClient:
        def download_attachment(self, url, destination):
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payloads[url])
            return destination

    messages = [
        {
            "id": MSG_1_ID,
            "attachments": [
                {"id": "9001", "filename": "image.png", "url": "https://cdn.discordapp.com/attachments/1/1/image.png"},
                {"id": "9002", "filename": "image.png", "url": "https://cdn.discordapp.com/attachments/1/2/image.png"},
                {"id": None, "filename": "image.png", "url": "https://cdn.discordapp.com/attachments/1/3/image.png"},
                {"id": None, "filename": "image.png", "url": "https://cdn.discordapp.com/attachments/1/4/image.png"},
                {"id": "9005", "filename": "../../etc/passwd", "url": "https://cdn.discordapp.com/attachments/1/5/traversal"},
                {
                    "id": "9006",
                    "filename": "..\\..\\evil.txt",
                    "url": "https://cdn.discordapp.com/attachments/1/6/win-traversal",
                },
            ],
        }
    ]

    attachments_dir = tmp_path / "attachments"
    records = plugin_tools._download_message_attachments(FakeClient(), messages, attachments_dir)

    assert len(records) == 6
    paths = [Path(record["local_path"]) for record in records]
    assert len(set(paths)) == 6
    for path, expected in zip(paths, [b"img-1", b"img-2", b"img-3", b"img-4", b"trav-1", b"trav-2"]):
        assert path.parent == attachments_dir.resolve()
        assert path.read_bytes() == expected


def test_default_output_dir_falls_back_when_hermes_cli_unavailable(tmp_path, monkeypatch):
    fake_hermes = tmp_path / "hermes-home"
    monkeypatch.setenv("HERMES_HOME", str(fake_hermes))
    monkeypatch.setitem(sys.modules, "hermes_cli", None)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", None)

    out_dir = plugin_tools._default_output_dir()

    assert out_dir.parent == fake_hermes / "downloads" / "discord-history"


def test_export_history_expands_user_tilde_in_output_dir(tmp_path, monkeypatch):
    fake_home = tmp_path / "fakehome"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("HERMES_HOME", str(fake_home / ".hermes"))
    monkeypatch.delenv("DISCORD_ALLOWED_ATTACHMENT_DIRS", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli", None)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", None)

    class StubClient:
        def list_channels(self, guild_id=None, include_archived_threads=False):
            return []

    result = plugin_tools.export_history(
        StubClient(),
        scope="all",
        output_dir="~/.hermes/exports/my-export",
    )

    expected_dir = (fake_home / ".hermes" / "exports" / "my-export").resolve()
    assert Path(result["output_dir"]) == expected_dir
    assert (expected_dir / "manifest.json").exists()
    assert not Path("~").exists()


def test_boolean_flag_parsing_handles_string_false_and_zero(monkeypatch, tmp_path):
    for falsy in [False, 0, "false", "False", "FALSE", "0", "no", "off", "", None]:
        assert plugin_tools._parse_bool(falsy, default=False) is False
    for truthy in [True, 1, "true", "True", "1", "yes", "on"]:
        assert plugin_tools._parse_bool(truthy, default=False) is True
    with pytest.raises(ValueError, match="Invalid boolean"):
        plugin_tools._parse_bool("maybe")

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    captured = {}

    class FakeClient:
        def list_channels(self, guild_id=None, include_archived_threads=False):
            captured["list_archived"] = include_archived_threads
            return []

    monkeypatch.setattr(plugin_tools, "_build_client", lambda: FakeClient())
    list_res = json.loads(plugin_tools.discord_list_channels({"include_archived_threads": "false"}))
    assert list_res["count"] == 0
    assert captured["list_archived"] is False

    def fake_export_history(client, **kwargs):
        captured["export_kwargs"] = kwargs
        return {"success": True}

    monkeypatch.setattr(plugin_tools, "export_history", fake_export_history)
    dl_res = json.loads(
        plugin_tools.discord_download_messages(
            {
                "scope": "all",
                "output_dir": str(tmp_path),
                "download_attachments": "false",
                "include_archived_threads": "0",
            }
        )
    )
    assert dl_res["success"] is True
    assert captured["export_kwargs"]["download_attachments"] is False
    assert captured["export_kwargs"]["include_archived_threads"] is False
