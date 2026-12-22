"""Google Drive tool for reading and writing Drive files via the REST API.

Registers eight LLM-callable tools:
- ``gdrive_list_shared_drives`` -- list shared drives the account can see
- ``gdrive_search``             -- search files/folders, including shared drives
- ``gdrive_read_file``          -- read a file's text content (exports Google Docs/Sheets/Slides)
- ``gdrive_upload_file``        -- create a new file from inline text or a local path
- ``gdrive_update_file``        -- replace the content of an existing file
- ``gdrive_create_folder``      -- create a folder in My Drive or a shared drive folder
- ``gdrive_move_file``          -- move a file to a different folder
- ``gdrive_archive_file``       -- move a superseded file into an 'archive' subfolder of
  its current parent (created on first use); nothing is ever deleted

Authentication uses an OAuth refresh token for an installed/desktop client.
Credentials are read at call time from, in order of precedence:

1. env vars ``GOOGLE_DRIVE_CLIENT_ID`` / ``GOOGLE_DRIVE_CLIENT_SECRET`` /
   ``GOOGLE_DRIVE_REFRESH_TOKEN``
2. a JSON file at ``GOOGLE_DRIVE_TOKEN_FILE`` in the google-auth
   "authorized user" shape (keys: client_id, client_secret, refresh_token)

Access tokens are minted on demand from the refresh token and cached in
memory until shortly before they expire.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

from agent.secret_scope import get_secret_str
from hermes_constants import hermes_home_key

logger = logging.getLogger(__name__)

_TOKEN_URI = "https://oauth2.googleapis.com/token"
_API = "https://www.googleapis.com/drive/v3"
_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"

# Cached access token: (token, expires_at_epoch)
# Access tokens keyed by profile home and credential identity, so one process
# serving several profiles never hands one account's token to another.
_ACCESS_TOKENS: dict[tuple[str, str], tuple[str, float]] = {}

# Max bytes returned by gdrive_read_file, to keep tool output bounded.
_MAX_READ_BYTES = 200_000

# Google-native types and the plain format they export to.
_EXPORT_MIME = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}

# Shared-drive flags applied to every call so Team/Shared drives are visible.
_DRIVE_FLAGS = {
    "supportsAllDrives": "true",
    "includeItemsFromAllDrives": "true",
}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _get_credentials() -> dict[str, str]:
    """Return {client_id, client_secret, refresh_token}, empty strings if unset."""
    creds = {
        "client_id": get_secret_str("GOOGLE_DRIVE_CLIENT_ID"),
        "client_secret": get_secret_str("GOOGLE_DRIVE_CLIENT_SECRET"),
        "refresh_token": get_secret_str("GOOGLE_DRIVE_REFRESH_TOKEN"),
    }
    if all(creds.values()):
        return creds

    path = get_secret_str("GOOGLE_DRIVE_TOKEN_FILE")
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for key in ("client_id", "client_secret", "refresh_token"):
                if not creds[key]:
                    creds[key] = data.get(key, "") or ""
        except Exception as e:
            logger.error("Could not read GOOGLE_DRIVE_TOKEN_FILE %s: %s", path, e)
    return creds


def _check_gdrive_available() -> bool:
    """Tool is only available when a usable refresh token is configured."""
    creds = _get_credentials()
    return bool(
        creds["client_id"] and creds["client_secret"] and creds["refresh_token"]
    )


def _run_async(coro):
    """Run a coroutine from sync context, whether or not a loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # A loop is already running in this thread; run the coroutine in its own.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


async def _get_access_token() -> str:
    """Return a valid access token, minting a new one from the refresh token."""
    creds = _get_credentials()
    if not (creds["client_id"] and creds["client_secret"] and creds["refresh_token"]):
        raise RuntimeError(
            "Google Drive credentials are not configured "
            "(set GOOGLE_DRIVE_REFRESH_TOKEN or GOOGLE_DRIVE_TOKEN_FILE)"
        )
    identity = hashlib.sha256(
        f"{creds['client_id']}\0{creds['refresh_token']}".encode("utf-8")
    ).hexdigest()
    cache_key = (hermes_home_key(), identity)
    token, expires_at = _ACCESS_TOKENS.get(cache_key, ("", 0.0))
    if token and time.time() < expires_at - 60:
        return token

    import aiohttp

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": creds["refresh_token"],
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(_TOKEN_URI, data=payload) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Token refresh failed ({resp.status}): {body}")
            data = json.loads(body)

    token = data["access_token"]
    _ACCESS_TOKENS[cache_key] = (token, time.time() + int(data.get("expires_in", 3600)))
    return token


async def _api_request(
    method: str,
    url: str,
    params: Optional[dict] = None,
    json_body: Optional[dict] = None,
    data: Optional[bytes] = None,
    content_type: Optional[str] = None,
    as_text: bool = False,
):
    """Make an authenticated Drive API request."""
    import aiohttp

    token = await _get_access_token()
    headers = {"Authorization": f"Bearer {token}"}
    if content_type:
        headers["Content-Type"] = content_type

    async with aiohttp.ClientSession() as session:
        async with session.request(
            method, url, params=params, json=json_body, data=data, headers=headers
        ) as resp:
            if resp.status >= 400:
                raise RuntimeError(
                    f"Drive API {resp.status}: {(await resp.text())[:500]}"
                )
            if as_text:
                # Read at most one byte past the cap so a large file is never fully buffered.
                raw = await resp.content.read(_MAX_READ_BYTES + 1)
                truncated = len(raw) > _MAX_READ_BYTES
                text = raw[:_MAX_READ_BYTES].decode("utf-8", errors="replace")
                return text, truncated
            return await resp.json()


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------


async def _async_list_shared_drives() -> list:
    data = await _api_request("GET", f"{_API}/drives", params={"pageSize": 100})
    return [{"id": d["id"], "name": d["name"]} for d in data.get("drives", [])]


async def _async_search(query: str, page_size: int, drive_id: str) -> list:
    params = {
        "q": query,
        "pageSize": str(page_size),
        "fields": "files(id,name,mimeType,modifiedTime,size,parents,webViewLink)",
        "orderBy": "modifiedTime desc",
        **_DRIVE_FLAGS,
    }
    if drive_id:
        params["driveId"] = drive_id
        params["corpora"] = "drive"
    else:
        params["corpora"] = "allDrives"
    data = await _api_request("GET", f"{_API}/files", params=params)
    return data.get("files", [])


async def _async_read_file(file_id: str) -> dict:
    meta = await _api_request(
        "GET",
        f"{_API}/files/{file_id}",
        params={"fields": "id,name,mimeType,size,webViewLink", **_DRIVE_FLAGS},
    )
    mime = meta.get("mimeType", "")

    if mime in _EXPORT_MIME:
        text, truncated = await _api_request(
            "GET",
            f"{_API}/files/{file_id}/export",
            params={"mimeType": _EXPORT_MIME[mime], **_DRIVE_FLAGS},
            as_text=True,
        )
    elif mime.startswith("application/vnd.google-apps"):
        raise RuntimeError(f"{meta.get('name')} is a {mime}, which has no text export")
    else:
        text, truncated = await _api_request(
            "GET",
            f"{_API}/files/{file_id}",
            params={"alt": "media", **_DRIVE_FLAGS},
            as_text=True,
        )

    return {
        "id": meta.get("id"),
        "name": meta.get("name"),
        "mimeType": mime,
        "webViewLink": meta.get("webViewLink"),
        "truncated": truncated,
        "content": text,
    }


def _resolve_body(content: str, local_path: str) -> bytes:
    if local_path:
        if not os.path.isfile(local_path):
            raise RuntimeError(f"No such file: {local_path}")
        with open(local_path, "rb") as fh:
            return fh.read()
    return content.encode("utf-8")


async def _async_upload_file(
    name: str, content: str, local_path: str, folder_id: str, mime_type: str
) -> dict:
    body = _resolve_body(content, local_path)
    metadata: dict[str, Any] = {"name": name}
    if folder_id:
        metadata["parents"] = [folder_id]

    created = await _api_request(
        "POST",
        f"{_API}/files",
        params={"fields": "id,name,webViewLink", **_DRIVE_FLAGS},
        json_body=metadata,
    )
    return await _async_update_file(
        created["id"],
        content="",
        local_path="",
        raw=body,
        mime_type=mime_type,
        _meta=created,
    )


async def _async_update_file(
    file_id: str,
    content: str = "",
    local_path: str = "",
    raw: Optional[bytes] = None,
    mime_type: str = "",
    _meta: Optional[dict] = None,
) -> dict:
    body = raw if raw is not None else _resolve_body(content, local_path)
    updated = await _api_request(
        "PATCH",
        f"{_UPLOAD_API}/files/{file_id}",
        params={
            "uploadType": "media",
            "fields": "id,name,webViewLink,size",
            **_DRIVE_FLAGS,
        },
        data=body,
        content_type=mime_type or "application/octet-stream",
    )
    if _meta:
        updated.setdefault("name", _meta.get("name"))
    return updated


# Name of the subfolder gdrive_archive_file moves superseded files into.
_ARCHIVE_FOLDER_NAME = "archive"


async def _async_create_folder(name: str, parent_id: str) -> dict:
    metadata: dict[str, Any] = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if parent_id:
        metadata["parents"] = [parent_id]
    return await _api_request(
        "POST",
        f"{_API}/files",
        params={"fields": "id,name,webViewLink", **_DRIVE_FLAGS},
        json_body=metadata,
    )


async def _async_move_file(file_id: str, folder_id: str) -> dict:
    meta = await _api_request(
        "GET",
        f"{_API}/files/{file_id}",
        params={"fields": "id,name,parents", **_DRIVE_FLAGS},
    )
    old_parents = ",".join(meta.get("parents", []))
    params = {"fields": "id,name,parents,webViewLink", **_DRIVE_FLAGS}
    if old_parents:
        params["removeParents"] = old_parents
    return await _api_request(
        "PATCH",
        f"{_API}/files/{file_id}",
        params={**params, "addParents": folder_id},
        json_body={},
    )


async def _async_find_or_create_archive_folder(parent_id: str) -> dict:
    """Return the 'archive' subfolder of parent_id, creating it on first use."""
    folders = await _async_search(
        f"'{parent_id}' in parents and mimeType = 'application/vnd.google-apps.folder' "
        f"and name = '{_ARCHIVE_FOLDER_NAME}' and trashed = false",
        10,
        "",
    )
    for f in folders:
        if f.get("name") == _ARCHIVE_FOLDER_NAME:
            return f
    return await _async_create_folder(_ARCHIVE_FOLDER_NAME, parent_id)


async def _async_archive_file(file_id: str) -> dict:
    """Move a file into an 'archive' subfolder of its current parent. Never deletes."""
    meta = await _api_request(
        "GET",
        f"{_API}/files/{file_id}",
        params={"fields": "id,name,mimeType,parents", **_DRIVE_FLAGS},
    )
    parents = meta.get("parents", [])
    if not parents:
        raise RuntimeError(f"{meta.get('name')} has no parent folder to archive from")
    primary_parent = parents[0]
    archive = await _async_find_or_create_archive_folder(primary_parent)
    moved = await _api_request(
        "PATCH",
        f"{_API}/files/{file_id}",
        params={
            "addParents": archive["id"],
            "removeParents": ",".join(parents),
            "fields": "id,name,parents,webViewLink",
            **_DRIVE_FLAGS,
        },
        json_body={},
    )
    return {
        "id": moved.get("id"),
        "name": moved.get("name"),
        "archived_into": archive["id"],
        "archive_folder_name": _ARCHIVE_FOLDER_NAME,
        "previous_parents": parents,
        "webViewLink": moved.get("webViewLink"),
    }


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _handle_list_shared_drives(args: dict, **kw) -> str:
    try:
        return json.dumps({"result": _run_async(_async_list_shared_drives())})
    except Exception as e:
        logger.error("gdrive_list_shared_drives error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_search(args: dict, **kw) -> str:
    query = args.get("query", "").strip()
    if not query:
        return json.dumps({"error": "Missing required parameter: query"})
    page_size = max(1, min(int(args.get("page_size", 25)), 100))
    try:
        files = _run_async(_async_search(query, page_size, args.get("drive_id", "")))
        return json.dumps({"result": files, "count": len(files)})
    except Exception as e:
        logger.error("gdrive_search error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_read_file(args: dict, **kw) -> str:
    file_id = args.get("file_id", "").strip()
    if not file_id:
        return json.dumps({"error": "Missing required parameter: file_id"})
    try:
        return json.dumps({"result": _run_async(_async_read_file(file_id))})
    except Exception as e:
        logger.error("gdrive_read_file error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_upload_file(args: dict, **kw) -> str:
    name = args.get("name", "").strip()
    content = args.get("content", "")
    local_path = args.get("local_path", "").strip()
    if not name:
        return json.dumps({"error": "Missing required parameter: name"})
    if not content and not local_path:
        return json.dumps({"error": "Provide either content or local_path"})
    try:
        result = _run_async(
            _async_upload_file(
                name,
                content,
                local_path,
                args.get("folder_id", "").strip(),
                args.get("mime_type", "").strip(),
            )
        )
        return json.dumps({"result": result})
    except Exception as e:
        logger.error("gdrive_upload_file error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_update_file(args: dict, **kw) -> str:
    file_id = args.get("file_id", "").strip()
    content = args.get("content", "")
    local_path = args.get("local_path", "").strip()
    if not file_id:
        return json.dumps({"error": "Missing required parameter: file_id"})
    if not content and not local_path:
        return json.dumps({"error": "Provide either content or local_path"})
    try:
        result = _run_async(
            _async_update_file(
                file_id,
                content=content,
                local_path=local_path,
                mime_type=args.get("mime_type", "").strip(),
            )
        )
        return json.dumps({"result": result})
    except Exception as e:
        logger.error("gdrive_update_file error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_create_folder(args: dict, **kw) -> str:
    name = args.get("name", "").strip()
    if not name:
        return json.dumps({"error": "Missing required parameter: name"})
    try:
        result = _run_async(
            _async_create_folder(name, args.get("parent_id", "").strip())
        )
        return json.dumps({"result": result})
    except Exception as e:
        logger.error("gdrive_create_folder error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_move_file(args: dict, **kw) -> str:
    file_id = args.get("file_id", "").strip()
    folder_id = args.get("folder_id", "").strip()
    if not file_id:
        return json.dumps({"error": "Missing required parameter: file_id"})
    if not folder_id:
        return json.dumps({"error": "Missing required parameter: folder_id"})
    try:
        return json.dumps({"result": _run_async(_async_move_file(file_id, folder_id))})
    except Exception as e:
        logger.error("gdrive_move_file error: %s", e)
        return json.dumps({"error": str(e)})


def _handle_archive_file(args: dict, **kw) -> str:
    file_id = args.get("file_id", "").strip()
    if not file_id:
        return json.dumps({"error": "Missing required parameter: file_id"})
    try:
        return json.dumps({"result": _run_async(_async_archive_file(file_id))})
    except Exception as e:
        logger.error("gdrive_archive_file error: %s", e)
        return json.dumps({"error": str(e)})


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

GDRIVE_LIST_SHARED_DRIVES_SCHEMA = {
    "name": "gdrive_list_shared_drives",
    "description": (
        "List the Google Shared Drives this account can access, with their ids. "
        "Use the id as drive_id in gdrive_search to scope a search to one drive."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}

GDRIVE_SEARCH_SCHEMA = {
    "name": "gdrive_search",
    "description": (
        "Search Google Drive, including shared drives, using Drive query syntax. "
        "Examples: \"name contains 'playbook'\", "
        "\"'FOLDER_ID' in parents and trashed = false\", "
        "\"mimeType = 'application/vnd.google-apps.document'\". "
        "Returns id, name, mimeType, modifiedTime and webViewLink for each match."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Drive API v3 query string.",
            },
            "drive_id": {
                "type": "string",
                "description": "Optional shared drive id to scope the search to.",
            },
            "page_size": {
                "type": "integer",
                "description": "Maximum results to return (1-100, default 25).",
            },
        },
        "required": ["query"],
    },
}

GDRIVE_READ_FILE_SCHEMA = {
    "name": "gdrive_read_file",
    "description": (
        "Read the text content of a Drive file by id. Google Docs export as plain "
        "text, Sheets as CSV, Slides as plain text; other files are read as-is. "
        "Output is capped at 200KB and the result flags when it was truncated."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {"type": "string", "description": "Drive file id."},
        },
        "required": ["file_id"],
    },
}

GDRIVE_UPLOAD_FILE_SCHEMA = {
    "name": "gdrive_upload_file",
    "description": (
        "Create a new file in Google Drive from inline text or a local file path. "
        "Pass folder_id to place it in a specific folder or shared drive folder."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "File name to create in Drive."},
            "content": {
                "type": "string",
                "description": "Inline text content to upload.",
            },
            "local_path": {
                "type": "string",
                "description": "Path to a local file to upload instead of inline content.",
            },
            "folder_id": {
                "type": "string",
                "description": "Destination folder id. Omit for the account's My Drive root.",
            },
            "mime_type": {
                "type": "string",
                "description": "MIME type of the content, e.g. text/markdown or image/png.",
            },
        },
        "required": ["name"],
    },
}

GDRIVE_UPDATE_FILE_SCHEMA = {
    "name": "gdrive_update_file",
    "description": (
        "Replace the content of an existing Drive file, keeping its id, name and "
        "sharing. Provide either inline content or a local file path."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {"type": "string", "description": "Drive file id to overwrite."},
            "content": {"type": "string", "description": "New inline text content."},
            "local_path": {
                "type": "string",
                "description": "Path to a local file to upload instead of inline content.",
            },
            "mime_type": {
                "type": "string",
                "description": "MIME type of the new content.",
            },
        },
        "required": ["file_id"],
    },
}

GDRIVE_CREATE_FOLDER_SCHEMA = {
    "name": "gdrive_create_folder",
    "description": (
        "Create a folder in Google Drive. Pass parent_id to nest it inside an "
        "existing folder, including shared drive folders. Returns the new folder's id."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Folder name to create."},
            "parent_id": {
                "type": "string",
                "description": "Parent folder id. Omit for the account's My Drive root.",
            },
        },
        "required": ["name"],
    },
}

GDRIVE_MOVE_FILE_SCHEMA = {
    "name": "gdrive_move_file",
    "description": (
        "Move a Drive file or folder into a different folder by id. Works between "
        "My Drive and shared drives when the account has access on both sides."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {
                "type": "string",
                "description": "Drive file or folder id to move.",
            },
            "folder_id": {"type": "string", "description": "Destination folder id."},
        },
        "required": ["file_id", "folder_id"],
    },
}

GDRIVE_ARCHIVE_FILE_SCHEMA = {
    "name": "gdrive_archive_file",
    "description": (
        "Archive a superseded Drive file: move it into an 'archive' subfolder of the "
        "folder it currently sits in, creating that subfolder on first use. Nothing is "
        "deleted. Use this instead of deleting when replacing a file with a new version, "
        "so the live folder holds only the current version."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {"type": "string", "description": "Drive file id to archive."},
        },
        "required": ["file_id"],
    },
}


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

from tools.registry import registry

registry.register(
    name="gdrive_list_shared_drives",
    toolset="googledrive",
    schema=GDRIVE_LIST_SHARED_DRIVES_SCHEMA,
    handler=_handle_list_shared_drives,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_search",
    toolset="googledrive",
    schema=GDRIVE_SEARCH_SCHEMA,
    handler=_handle_search,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_read_file",
    toolset="googledrive",
    schema=GDRIVE_READ_FILE_SCHEMA,
    handler=_handle_read_file,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_upload_file",
    toolset="googledrive",
    schema=GDRIVE_UPLOAD_FILE_SCHEMA,
    handler=_handle_upload_file,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_update_file",
    toolset="googledrive",
    schema=GDRIVE_UPDATE_FILE_SCHEMA,
    handler=_handle_update_file,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_create_folder",
    toolset="googledrive",
    schema=GDRIVE_CREATE_FOLDER_SCHEMA,
    handler=_handle_create_folder,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_move_file",
    toolset="googledrive",
    schema=GDRIVE_MOVE_FILE_SCHEMA,
    handler=_handle_move_file,
    check_fn=_check_gdrive_available,
    emoji="📁",
)

registry.register(
    name="gdrive_archive_file",
    toolset="googledrive",
    schema=GDRIVE_ARCHIVE_FILE_SCHEMA,
    handler=_handle_archive_file,
    check_fn=_check_gdrive_available,
    emoji="📁",
)
