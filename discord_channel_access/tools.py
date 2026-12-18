"""Discord channel access plugin tools."""

from __future__ import annotations

import contextlib
import json
import mimetypes
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence
from urllib.parse import urljoin, urlsplit

import requests

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_API_HOST = "discord.com"
DISCORD_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
MAX_ATTACHMENT_REDIRECTS = 5
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
TEXT_CHANNEL_TYPES = {0, 5}
THREAD_CHANNEL_TYPES = {10, 11, 12}
ARCHIVABLE_PARENT_TYPES = {0, 5, 15, 16}
MESSAGEABLE_CHANNEL_TYPES = TEXT_CHANNEL_TYPES | THREAD_CHANNEL_TYPES

_SNOWFLAKE_RE = re.compile(r"\A[0-9]+\Z")
_BLOCKED_PATH_PARTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker", ".git"})
_SENSITIVE_FILENAMES = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "authorized_keys",
        "known_hosts",
        "credentials",
        "netrc",
        "passwd",
        "shadow",
    }
)
_SENSITIVE_NAME_PREFIXES = ("id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.", ".env")
_SENSITIVE_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ovpn", ".ppk")


class DiscordRequestError(RuntimeError):
    """Raised when the Discord API returns a non-success response."""

    def __init__(self, status_code: int, message: str, payload: Any | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class DiscordRESTClient:
    """Small synchronous Discord REST wrapper for history export tasks."""

    def __init__(
        self,
        token: str,
        *,
        session: requests.Session | Any | None = None,
        sleep_fn=time.sleep,
        timeout: float = 30.0,
        max_retries: int = 3,
    ):
        self.token = (token or "").strip()
        self.session = session or requests.Session()
        self.sleep_fn = sleep_fn
        self.timeout = timeout
        self.max_retries = max_retries

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        stream: bool = False,
        url: str | None = None,
        json_body: dict | None = None,
        data: dict | None = None,
        files: Sequence[tuple[str, tuple[str, Any, str]]] | None = None,
        include_auth: bool = True,
        allow_redirects: bool | None = None,
    ):
        target_url = url or f"{DISCORD_API_BASE}{path}"
        attempts = 0
        headers: dict[str, str] = {}
        if include_auth:
            if not _is_discord_api_url(target_url):
                raise ValueError(f"Refusing to send Discord bot token to non-API URL: {target_url}")
            headers["Authorization"] = f"Bot {self.token}"

        while True:
            request_kwargs: dict[str, Any] = {
                "headers": headers,
                "params": params,
                "timeout": self.timeout,
                "stream": stream,
            }
            if allow_redirects is not None:
                request_kwargs["allow_redirects"] = allow_redirects
            if json_body is not None:
                request_kwargs["json"] = json_body
            if data is not None:
                request_kwargs["data"] = data
            if files is not None:
                request_kwargs["files"] = files

            response = self.session.request(method, target_url, **request_kwargs)
            if response.status_code == 429 and attempts < self.max_retries:
                retry_after: float | None = None
                try:
                    payload = response.json() or {}
                    if isinstance(payload, dict) and payload.get("retry_after") is not None:
                        retry_after = float(payload["retry_after"])
                except Exception:
                    retry_after = None
                if retry_after is None and getattr(response, "headers", None):
                    header_retry = response.headers.get("Retry-After") or response.headers.get("retry-after")
                    if header_retry is not None:
                        try:
                            retry_after = float(header_retry)
                        except Exception:
                            retry_after = None
                retry_after = max(0.0, 1.0 if retry_after is None else retry_after)
                if hasattr(response, "close"):
                    response.close()
                _rewind_files(files)
                self.sleep_fn(retry_after)
                attempts += 1
                continue

            if response.status_code >= 400:
                payload = None
                message = getattr(response, "text", "") or f"Discord API error {response.status_code}"
                try:
                    payload = response.json()
                    if isinstance(payload, dict) and payload.get("message"):
                        message = str(payload["message"])
                except Exception:
                    payload = None
                if hasattr(response, "close"):
                    response.close()
                raise DiscordRequestError(response.status_code, message, payload=payload)

            return response

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        data: dict | None = None,
        files: Sequence[tuple[str, tuple[str, Any, str]]] | None = None,
    ):
        response = self._request(method, path, params=params, json_body=json_body, data=data, files=files)
        try:
            return response.json()
        except Exception as exc:
            raise DiscordRequestError(response.status_code, f"Invalid JSON response: {exc}") from exc

    def list_guilds(self) -> list[dict]:
        payload = self._request_json("GET", "/users/@me/guilds")
        return payload if isinstance(payload, list) else []

    def get_channel(self, channel_id: str) -> dict:
        channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
        channel = self._request_json("GET", f"/channels/{channel_id}")
        guild_name = None
        guild_id = str(channel.get("guild_id")) if channel.get("guild_id") is not None else None
        if guild_id:
            try:
                for guild in self.list_guilds():
                    if str(guild.get("id")) == guild_id:
                        guild_name = guild.get("name")
                        break
            except Exception:
                guild_name = None
        return _decorate_channel(channel, guild_name=guild_name)

    def list_channels(
        self,
        guild_id: str | None = None,
        include_archived_threads: bool = False,
    ) -> list[dict]:
        guild_id = _validate_snowflake(guild_id, "guild_id", required=False)
        guilds = self.list_guilds()
        if guild_id:
            guilds = [g for g in guilds if str(g.get("id")) == guild_id]
            if not guilds:
                guilds = [{"id": guild_id, "name": guild_id}]

        accessible: list[dict] = []
        for guild in guilds:
            gid = _validate_snowflake(guild.get("id"), "guild_id", required=True)
            gname = guild.get("name") or gid
            candidates = self._list_candidate_channels(gid, gname, include_archived_threads=include_archived_threads)
            for channel in candidates:
                if self._channel_has_history_access(channel["id"]):
                    accessible.append(channel)

        accessible.sort(key=lambda item: ((item.get("guild_name") or ""), item.get("name") or "", item.get("id") or ""))
        return accessible

    def _list_candidate_channels(
        self,
        guild_id: str,
        guild_name: str,
        *,
        include_archived_threads: bool = False,
    ) -> list[dict]:
        guild_id = _validate_snowflake(guild_id, "guild_id", required=True)
        payload = self._request_json("GET", f"/guilds/{guild_id}/channels")
        channels = payload if isinstance(payload, list) else []
        candidates = [
            _decorate_channel(channel, guild_name=guild_name)
            for channel in channels
            if int(channel.get("type", -1)) in TEXT_CHANNEL_TYPES
        ]

        try:
            threads_payload = self._request_json("GET", f"/guilds/{guild_id}/threads/active")
            for thread in threads_payload.get("threads", []) if isinstance(threads_payload, dict) else []:
                if int(thread.get("type", -1)) in THREAD_CHANNEL_TYPES:
                    candidates.append(_decorate_channel(thread, guild_name=guild_name))
        except DiscordRequestError as exc:
            if exc.status_code not in (403, 404):
                raise

        if include_archived_threads:
            parent_channels = [
                _decorate_channel(channel, guild_name=guild_name)
                for channel in channels
                if int(channel.get("type", -1)) in ARCHIVABLE_PARENT_TYPES
            ]
            for parent in parent_channels:
                candidates.extend(self._list_archived_threads(parent, guild_name=guild_name))

        deduped: dict[str, dict] = {}
        for channel in candidates:
            deduped[channel["id"]] = channel
        return list(deduped.values())

    def _list_archived_threads(self, parent_channel: dict, *, guild_name: str) -> list[dict]:
        results: list[dict] = []
        parent_id = _validate_snowflake(parent_channel.get("id"), "channel_id", required=True)
        endpoints = [
            f"/channels/{parent_id}/threads/archived/public",
            f"/channels/{parent_id}/users/@me/threads/archived/private",
        ]
        for endpoint in endpoints:
            try:
                payload = self._request_json("GET", endpoint, params={"limit": 100})
            except DiscordRequestError as exc:
                if exc.status_code in (403, 404):
                    continue
                raise
            threads = payload.get("threads", []) if isinstance(payload, dict) else []
            for thread in threads:
                if int(thread.get("type", -1)) in THREAD_CHANNEL_TYPES:
                    results.append(_decorate_channel(thread, guild_name=guild_name))
        return results

    def _channel_has_history_access(self, channel_id: str) -> bool:
        channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
        try:
            self._request_json("GET", f"/channels/{channel_id}/messages", params={"limit": 1})
            return True
        except DiscordRequestError as exc:
            if exc.status_code in (403, 404):
                return False
            raise

    def read_messages(
        self,
        channel_id: str,
        *,
        limit: int = 50,
        before: str | None = None,
        after: str | None = None,
    ) -> dict:
        channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
        before = _validate_snowflake(before, "before", required=False)
        after = _validate_snowflake(after, "after", required=False)
        channel = self.get_channel(channel_id)
        messages = list(self.iter_messages(channel_id, before=before, after=after, max_messages=limit))
        return {"channel": channel, "messages": messages, "count": len(messages)}

    def create_message(
        self,
        channel_id: str,
        *,
        content: str | None = None,
        reply_to_message_id: str | None = None,
        attachment_paths: Sequence[str | Path] | None = None,
    ) -> dict:
        channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
        reply_to_message_id = _validate_snowflake(reply_to_message_id, "reply_to_message_id", required=False)
        cleaned_content = (content or "").strip()
        raw_paths = list(attachment_paths or [])
        if not cleaned_content and not raw_paths:
            raise ValueError("content or attachment_paths is required")

        paths = [_validate_attachment_path(path) for path in raw_paths]

        payload: dict[str, Any] = {}
        if cleaned_content:
            payload["content"] = cleaned_content
        if reply_to_message_id:
            payload["message_reference"] = {"message_id": reply_to_message_id}

        if not paths:
            message = self._request_json("POST", f"/channels/{channel_id}/messages", json_body=payload)
            return _normalize_message(message)

        files: list[tuple[str, tuple[str, Any, str]]] = []
        handles: list[Any] = []
        try:
            for index, path in enumerate(paths):
                if not path.is_file():
                    raise FileNotFoundError(f"Attachment not found: {path}")
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                handle = path.open("rb")
                handles.append(handle)
                files.append((f"files[{index}]", (path.name, handle, content_type)))

            message = self._request_json(
                "POST",
                f"/channels/{channel_id}/messages",
                data={"payload_json": json.dumps(payload)},
                files=files,
            )
            return _normalize_message(message)
        finally:
            for handle in handles:
                handle.close()

    def iter_messages(
        self,
        channel_id: str,
        *,
        before: str | None = None,
        after: str | None = None,
        max_messages: int | None = None,
    ) -> Iterator[dict]:
        channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
        before = _validate_snowflake(before, "before", required=False)
        after = _validate_snowflake(after, "after", required=False)
        remaining = max_messages if max_messages and max_messages > 0 else None
        before_cursor = before
        after_int = _snowflake_int(after) if after else None
        collected: list[dict] = []
        stop = False

        while not stop:
            page_limit = min(100, remaining) if remaining else 100
            params = {"limit": page_limit}
            if before_cursor:
                params["before"] = before_cursor

            page = self._request_json("GET", f"/channels/{channel_id}/messages", params=params)
            if not page:
                break

            for raw in page:
                message_id = str(raw.get("id"))
                if after_int is not None and _snowflake_int(message_id) <= after_int:
                    stop = True
                    break
                collected.append(_normalize_message(raw))
                if remaining is not None:
                    remaining -= 1
                    if remaining <= 0:
                        stop = True
                        break

            if stop:
                break
            if len(page) < page_limit:
                break
            before_cursor = str(page[-1].get("id"))

        collected.reverse()
        yield from collected

    def download_attachment(self, url: str, destination: Path) -> Path:
        current_url = _validate_cdn_url(url)
        redirects = 0
        while True:
            response = self._request(
                "GET",
                "",
                url=current_url,
                stream=True,
                include_auth=False,
                allow_redirects=False,
            )
            with _close_response(response):
                if response.status_code in REDIRECT_STATUS_CODES:
                    headers = getattr(response, "headers", None) or {}
                    location = headers.get("Location") or headers.get("location")
                    if not location:
                        raise DiscordRequestError(
                            response.status_code,
                            "Redirect response missing Location header",
                        )
                    if redirects >= MAX_ATTACHMENT_REDIRECTS:
                        raise DiscordRequestError(
                            response.status_code,
                            "Too many redirects while downloading attachment",
                        )
                    current_url = _validate_cdn_url(urljoin(current_url, str(location)))
                    redirects += 1
                    continue

                if response.status_code >= 300:
                    raise DiscordRequestError(
                        response.status_code,
                        f"Unexpected HTTP status {response.status_code} while downloading attachment",
                    )

                destination.parent.mkdir(parents=True, exist_ok=True)
                if hasattr(response, "iter_content"):
                    with destination.open("wb") as handle:
                        for chunk in response.iter_content(chunk_size=65536):
                            if chunk:
                                handle.write(chunk)
                else:
                    destination.write_bytes(response.content)
                return destination


def _token() -> str:
    return str(os.getenv("DISCORD_BOT_TOKEN", "")).strip()


def _build_client() -> DiscordRESTClient:
    token = _token()
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is required")
    return DiscordRESTClient(token)


def discord_list_channels(args: dict, **kwargs) -> str:
    try:
        guild_id = _validate_snowflake(args.get("guild_id"), "guild_id", required=False)
        include_archived_threads = _parse_bool(args.get("include_archived_threads"), default=False)
        client = _build_client()
        channels = client.list_channels(
            guild_id=guild_id,
            include_archived_threads=include_archived_threads,
        )
        return json.dumps({"count": len(channels), "channels": channels})
    except Exception as exc:
        return json.dumps({"error": f"Failed to list Discord channels: {exc}"})


def discord_read_messages(args: dict, **kwargs) -> str:
    try:
        channel_id = _validate_snowflake(args.get("channel_id"), "channel_id", required=True)
        before = _validate_snowflake(args.get("before"), "before", required=False)
        after = _validate_snowflake(args.get("after"), "after", required=False)
        limit = int(args.get("limit", 50) or 50)
        client = _build_client()
        result = client.read_messages(
            channel_id,
            limit=max(1, min(limit, 500)),
            before=before,
            after=after,
        )
        return json.dumps(result)
    except Exception as exc:
        return json.dumps({"error": f"Failed to read Discord messages: {exc}"})


def discord_download_messages(args: dict, **kwargs) -> str:
    try:
        scope = str(args.get("scope") or ("channel" if args.get("channel_id") else "all")).strip().lower()
        download_attachments = _parse_bool(args.get("download_attachments"), default=False)
        include_archived_threads = _parse_bool(args.get("include_archived_threads"), default=False)
        client = _build_client()
        result = export_history(
            client,
            scope=scope,
            channel_id=args.get("channel_id"),
            guild_id=args.get("guild_id"),
            output_dir=args.get("output_dir"),
            export_format=str(args.get("export_format", "jsonl") or "jsonl").lower(),
            download_attachments=download_attachments,
            include_archived_threads=include_archived_threads,
            max_messages_per_channel=int(args.get("max_messages_per_channel", 0) or 0),
            before=args.get("before"),
            after=args.get("after"),
        )
        return json.dumps(result)
    except Exception as exc:
        return json.dumps({"error": f"Failed to export Discord messages: {exc}"})


def discord_send_message(args: dict, **kwargs) -> str:
    try:
        channel_id = _validate_snowflake(args.get("channel_id"), "channel_id", required=True)
        reply_to_message_id = _validate_snowflake(
            args.get("reply_to_message_id"), "reply_to_message_id", required=False
        )
        attachment_paths = [
            str(_validate_attachment_path(path))
            for path in _normalize_attachment_paths(args.get("attachment_paths"))
        ]
        client = _build_client()
        message = client.create_message(
            channel_id,
            content=args.get("content"),
            reply_to_message_id=reply_to_message_id,
            attachment_paths=attachment_paths,
        )
        return json.dumps({"success": True, "message": message})
    except Exception as exc:
        return json.dumps({"error": f"Failed to send Discord message: {exc}"})


def _normalize_attachment_paths(raw: Any) -> list[str]:
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        value = raw.strip()
        return [value] if value else []
    return [str(item).strip() for item in raw if str(item).strip()]


def export_history(
    client: Any,
    *,
    scope: str,
    channel_id: str | None = None,
    guild_id: str | None = None,
    output_dir: str | Path | None = None,
    export_format: str = "jsonl",
    download_attachments: bool = False,
    include_archived_threads: bool = False,
    max_messages_per_channel: int = 0,
    before: str | None = None,
    after: str | None = None,
) -> dict:
    export_format = export_format.lower().strip()
    if export_format not in {"jsonl", "json", "markdown"}:
        raise ValueError("export_format must be one of: jsonl, json, markdown")

    scope = scope.lower().strip()
    validated_before = _validate_snowflake(before, "before", required=False)
    validated_after = _validate_snowflake(after, "after", required=False)
    validated_channel_id: str | None = None
    validated_guild_id: str | None = None
    if scope == "channel":
        validated_channel_id = _validate_snowflake(channel_id, "channel_id", required=True)
    elif scope == "guild":
        validated_guild_id = _validate_snowflake(guild_id, "guild_id", required=True)
    elif scope != "all":
        raise ValueError("scope must be one of: channel, guild, all")

    out_dir = _resolve_output_dir(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if scope == "channel":
        channels = [client.get_channel(validated_channel_id)]
    elif scope == "guild":
        channels = client.list_channels(guild_id=validated_guild_id, include_archived_threads=include_archived_threads)
    else:
        channels = client.list_channels(include_archived_threads=include_archived_threads)

    channel_results: list[dict] = []
    total_messages = 0
    for channel in channels:
        channel_slug = _slugify(f"{channel.get('guild_name', 'discord')}-{channel.get('name', channel['id'])}-{channel['id']}")
        channel_dir = out_dir / channel_slug
        channel_dir.mkdir(parents=True, exist_ok=True)

        messages = list(
            client.iter_messages(
                str(channel["id"]),
                before=validated_before,
                after=validated_after,
                max_messages=max_messages_per_channel or None,
            )
        )
        attachment_records: list[dict] = []
        if download_attachments:
            attachment_records = _download_message_attachments(client, messages, channel_dir / "attachments")

        transcript_path = channel_dir / f"messages.{_extension_for(export_format)}"
        _write_transcript(transcript_path, messages, export_format)

        total_messages += len(messages)
        channel_results.append(
            {
                "channel": channel,
                "message_count": len(messages),
                "transcript_path": str(transcript_path),
                "attachments": attachment_records,
            }
        )

    manifest = {
        "scope": scope,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "output_dir": str(out_dir),
        "channels_exported": len(channel_results),
        "total_messages": total_messages,
        "channels": [
            {
                "channel": result["channel"],
                "message_count": result["message_count"],
                "transcript_path": result["transcript_path"],
                "attachment_count": len(result["attachments"]),
            }
            for result in channel_results
        ],
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))

    return {
        "success": True,
        "scope": scope,
        "output_dir": str(out_dir),
        "manifest_path": str(manifest_path),
        "channels_exported": len(channel_results),
        "total_messages": total_messages,
        "channels": channel_results,
    }


def _download_message_attachments(client: Any, messages: list[dict], attachments_dir: Path) -> list[dict]:
    records: list[dict] = []
    attachments_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = attachments_dir.resolve()
    used_names: set[str] = set()
    for message in messages:
        message_id = _safe_filename(str(message.get("id") or "message"))
        for index, attachment in enumerate(message.get("attachments", []), start=1):
            attachment_id = str(attachment.get("id") or "").strip()
            raw_name = str(attachment.get("filename") or "").replace("\\", "/")
            base_name = Path(raw_name).name if raw_name else ""
            if base_name in ("", ".", ".."):
                base_name = "attachment"
            id_part = _safe_filename(attachment_id) if attachment_id else str(index)
            candidate = _safe_filename(f"{message_id}-{id_part}-{base_name}")
            if candidate in used_names:
                candidate = _safe_filename(f"{message_id}-{id_part}-{index}-{base_name}")
            used_names.add(candidate)
            local_path = (resolved_dir / candidate).resolve()
            if not local_path.is_relative_to(resolved_dir) or local_path == resolved_dir:
                raise ValueError(f"Unsafe attachment filename: {raw_name}")
            client.download_attachment(attachment["url"], local_path)
            attachment_record = dict(attachment)
            attachment_record["local_path"] = str(local_path)
            records.append(attachment_record)
    return records


def _write_transcript(path: Path, messages: list[dict], export_format: str) -> None:
    if export_format == "jsonl":
        path.write_text("\n".join(json.dumps(message, ensure_ascii=False) for message in messages) + ("\n" if messages else ""))
        return
    if export_format == "json":
        path.write_text(json.dumps(messages, indent=2, ensure_ascii=False))
        return

    lines = [f"# Discord export ({len(messages)} messages)", ""]
    for message in messages:
        author = (
            message.get("author", {}).get("display_name")
            or message.get("author", {}).get("username")
            or "unknown"
        )
        timestamp = message.get("timestamp", "")
        lines.append(f"## {author} — {timestamp}")
        lines.append("")
        lines.append(message.get("content", ""))
        if message.get("attachments"):
            lines.append("")
            lines.append("Attachments:")
            for attachment in message["attachments"]:
                lines.append(f"- {attachment.get('filename')} — {attachment.get('url')}")
        lines.append("")
    path.write_text("\n".join(lines))


def _decorate_channel(channel: dict, *, guild_name: str | None = None) -> dict:
    return {
        "id": str(channel.get("id")),
        "guild_id": str(channel.get("guild_id")) if channel.get("guild_id") is not None else None,
        "guild_name": guild_name,
        "name": channel.get("name") or str(channel.get("id")),
        "type": int(channel.get("type", -1)) if channel.get("type") is not None else None,
        "parent_id": str(channel.get("parent_id")) if channel.get("parent_id") is not None else None,
        "topic": channel.get("topic"),
        "archived": bool(((channel.get("thread_metadata") or {}).get("archived")) if isinstance(channel.get("thread_metadata"), dict) else False),
    }


def _normalize_message(message: dict) -> dict:
    author = message.get("author") or {}
    return {
        "id": str(message.get("id")),
        "timestamp": message.get("timestamp"),
        "edited_timestamp": message.get("edited_timestamp"),
        "content": message.get("content") or "",
        "author": {
            "id": str(author.get("id")) if author.get("id") is not None else None,
            "username": author.get("username"),
            "display_name": author.get("global_name") or author.get("display_name") or author.get("username"),
        },
        "attachments": [
            {
                "id": str(attachment.get("id")) if attachment.get("id") is not None else None,
                "filename": attachment.get("filename"),
                "url": attachment.get("url"),
                "content_type": attachment.get("content_type"),
                "size": attachment.get("size"),
            }
            for attachment in (message.get("attachments") or [])
        ],
        "embeds": [
            {
                "type": embed.get("type"),
                "title": embed.get("title"),
                "description": embed.get("description"),
                "url": embed.get("url"),
            }
            for embed in (message.get("embeds") or [])
        ],
    }


def _get_hermes_home() -> Path:
    try:
        from hermes_cli.config import get_hermes_home
    except ImportError:
        return Path(os.getenv("HERMES_HOME", "~/.hermes")).expanduser()
    return Path(get_hermes_home()).expanduser()


def _default_output_dir() -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return _get_hermes_home() / "downloads" / "discord-history" / timestamp


def _is_discord_api_url(url: str) -> bool:
    parsed = urlsplit(str(url or "").strip())
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() == DISCORD_API_HOST
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.startswith("/api/")
    )


def _validate_cdn_url(url: str) -> str:
    cleaned = str(url or "").strip()
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in DISCORD_CDN_HOSTS
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.path
    ):
        raise ValueError(f"Unsupported Discord attachment URL: {url}")
    return cleaned


@contextlib.contextmanager
def _close_response(response: Any) -> Iterator[Any]:
    with contextlib.ExitStack() as stack:
        if hasattr(response, "__enter__") and hasattr(response, "__exit__"):
            yield stack.enter_context(response)
        else:
            if hasattr(response, "close"):
                stack.callback(response.close)
            yield response


def _rewind_files(files: Sequence[tuple[str, Any]] | None) -> None:
    if not files:
        return
    for _, file_spec in files:
        handle = file_spec[1] if isinstance(file_spec, tuple) and len(file_spec) >= 2 else file_spec
        if hasattr(handle, "seek"):
            handle.seek(0)


def _validate_snowflake(value: Any, field_name: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{field_name} is required")
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: must be a numeric Discord snowflake ID")
    text = str(value).strip(" \t")
    if not text:
        if required:
            raise ValueError(f"{field_name} is required")
        return None
    if not _SNOWFLAKE_RE.fullmatch(text):
        raise ValueError(f"Invalid {field_name}: must be a numeric Discord snowflake ID")
    return text


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        raise ValueError(f"Invalid boolean value: {value!r}")
    if isinstance(value, str):
        normalized = value.strip().lower()
        if not normalized:
            return default
        if normalized in ("true", "1", "yes", "y", "on"):
            return True
        if normalized in ("false", "0", "no", "n", "off"):
            return False
        raise ValueError(f"Invalid boolean value: {value!r}")
    raise ValueError(f"Invalid boolean value: {value!r}")


def _configured_allowed_dirs() -> list[Path] | None:
    raw = os.getenv("DISCORD_ALLOWED_ATTACHMENT_DIRS", "").strip()
    if not raw:
        return None
    dirs = [Path(entry.strip()).expanduser().resolve() for entry in raw.split(os.pathsep) if entry.strip()]
    return dirs or None


def _allowed_attachment_dirs() -> list[Path]:
    configured = _configured_allowed_dirs()
    if configured is not None:
        return configured
    hermes_home = _get_hermes_home()
    candidates = [
        hermes_home / "audio_cache",
        hermes_home / "downloads",
        hermes_home / "exports",
        Path("/tmp"),
        Path(tempfile.gettempdir()),
    ]
    return [path.expanduser().resolve() for path in candidates]


def _allowed_output_dirs() -> list[Path]:
    hermes_home = _get_hermes_home()
    configured = _configured_allowed_dirs()
    if configured is not None:
        candidates = [
            hermes_home / "downloads",
            hermes_home / "exports",
            *configured,
        ]
    else:
        candidates = [
            hermes_home / "downloads",
            hermes_home / "exports",
            Path("/tmp"),
            Path(tempfile.gettempdir()),
        ]
    return [path.expanduser().resolve() for path in candidates]


def _is_sensitive_filename(name: str) -> bool:
    lower = name.lower()
    if lower in _SENSITIVE_FILENAMES:
        return True
    if any(lower.startswith(prefix) for prefix in _SENSITIVE_NAME_PREFIXES):
        return True
    if any(lower.endswith(ext) for ext in _SENSITIVE_EXTENSIONS):
        return True
    return False


def _validate_confined_path(raw_path: str | Path, *, allowed_roots: Sequence[Path], kind: str) -> Path:
    if isinstance(raw_path, str) and not raw_path.strip():
        raise ValueError(f"{kind} path must not be empty")
    expanded = Path(raw_path).expanduser()
    resolved = expanded.resolve()

    matched_root: Path | None = None
    for root in allowed_roots:
        resolved_root = root.expanduser().resolve()
        if resolved.is_relative_to(resolved_root):
            matched_root = resolved_root
            break
    if matched_root is None:
        raise ValueError(f"{kind} path is outside allowed directories: {raw_path}")

    for part in (*expanded.parts, *resolved.parts):
        if part.lower() in _BLOCKED_PATH_PARTS:
            raise ValueError(f"{kind} path references a blocked directory: {raw_path}")

    relative_parts = resolved.relative_to(matched_root).parts
    for part in relative_parts:
        if part.startswith(".") or _is_sensitive_filename(part):
            raise ValueError(f"{kind} path references a sensitive file or dotfile: {raw_path}")

    if expanded.name and (expanded.name.startswith(".") or _is_sensitive_filename(expanded.name)):
        raise ValueError(f"{kind} path references a sensitive file or dotfile: {raw_path}")

    return resolved


def _validate_attachment_path(raw_path: str | Path) -> Path:
    return _validate_confined_path(raw_path, allowed_roots=_allowed_attachment_dirs(), kind="Attachment")


def _resolve_output_dir(output_dir: str | Path | None) -> Path:
    if output_dir is None or (isinstance(output_dir, str) and not output_dir.strip()):
        return _default_output_dir().expanduser().resolve()
    return _validate_confined_path(output_dir, allowed_roots=_allowed_output_dirs(), kind="Output directory")


def _extension_for(export_format: str) -> str:
    return {"jsonl": "jsonl", "json": "json", "markdown": "md"}[export_format]


def _slugify(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return slug or "discord-export"


def _safe_filename(value: str) -> str:
    return _slugify(value)


def _snowflake_int(value: str | None) -> int:
    if value is None:
        return 0
    try:
        return int(str(value))
    except Exception:
        return 0
