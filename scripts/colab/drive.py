"""A Google Drive v3 client for listing and transferring Colab artifacts."""

import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from urllib.parse import quote
from uuid import uuid4

import httpx

from .auth import AccessTokenProvider, https_url, json_object, redact, validate_quota_project

_FILES = "https://www.googleapis.com/drive/v3/files"
_UPLOAD_FILES = "https://www.googleapis.com/upload/drive/v3/files"
_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
_FILE_FIELDS = "id,name,mimeType,size,modifiedTime,parents"
_MULTIPART_LIMIT = 5 * 1024**2
_UPLOAD_CHUNK_SIZE = 4 * 1024**2


class DriveError(RuntimeError):
    """An actionable Drive error that excludes credentials and response bodies."""


def _query_string(value: str) -> str:
    """Quote a Drive query literal, escaping backslashes before apostrophes."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _file_id(metadata: dict) -> str:
    """Require an ID in metadata returned by a Drive create or list request."""
    identifier = metadata.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise DriveError("Google Drive response is missing a file ID.")
    return identifier


def _upload_session(location: str | None) -> httpx.URL:
    """Keep resumable upload requests on the trusted Google upload origin."""
    if not location:
        raise DriveError("Google Drive did not return a resumable upload URL.")
    origin = httpx.URL(_UPLOAD_FILES)
    try:
        url = origin.join(location)
    except (ValueError, httpx.InvalidURL):
        raise DriveError("Google Drive returned an invalid resumable upload URL.") from None
    https_url(str(url), "Drive resumable upload")
    if (url.host, url.port) != (origin.host, origin.port):
        raise DriveError("Google Drive returned a resumable upload URL on a different origin.")
    return url


class DriveClient:
    """Use an injected HTTP client and authorized-user or static Google credentials."""

    def __init__(
        self,
        client: httpx.Client,
        tokens: AccessTokenProvider,
        *,
        quota_project: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        """Set the quota project from the argument, environment, or credentials."""
        self._client = client
        self._tokens = tokens
        self._timeout = timeout
        project = quota_project or os.environ.get("OPENINVEST_COLAB_QUOTA_PROJECT") or tokens.quota_project_id
        project = validate_quota_project(project)
        self._quota_headers = {"x-goog-user-project": project} if project else {}

    @contextmanager
    def _request(self, method, url, *, operation, headers=None, allow_resume=False, **kwargs) -> Iterator[httpx.Response]:
        """Open a response stream and retry unauthorized requests once if refreshable."""
        for refresh in (False, True):
            token = self._tokens.get_token(force_refresh=refresh)
            request_headers = {**(headers or {}), **self._quota_headers, "Authorization": f"Bearer {token}"}
            try:
                with self._client.stream(
                    method, url, headers=request_headers, timeout=self._timeout, follow_redirects=False, **kwargs,
                ) as response:
                    status = response.status_code
                    if status == 401 and not refresh and self._tokens.can_refresh:
                        continue
                    if not response.is_success and not (allow_resume and status == 308):
                        raise DriveError(f"Google Drive {operation} failed (HTTP {status}).")
                    yield response
                    return
            except httpx.HTTPError as exc:
                raise DriveError(f"Google Drive {operation} failed ({type(exc).__name__}).") from None

    def _files(self, query: str, page_size: int) -> Iterator[dict]:
        """Iterate filtered results across Drive pages, including empty intermediate pages."""
        if not 1 <= page_size <= 1000:
            raise DriveError("Drive page size must be between 1 and 1000.")
        params = {"q": query, "pageSize": page_size, "fields": f"nextPageToken,incompleteSearch,files({_FILE_FIELDS})"}
        seen = set()
        while True:
            with self._request("GET", _FILES, operation="file listing", params=params) as response:
                payload = json_object(response.read(), "Drive file listing")
            files = payload.get("files", [])
            if payload.get("incompleteSearch") or not isinstance(files, list) or not all(isinstance(item, dict) for item in files):
                raise DriveError("Google Drive returned an incomplete or invalid file listing.")
            yield from files
            page = payload.get("nextPageToken")
            if not page:
                return
            if not isinstance(page, str) or page in seen:
                raise DriveError("Google Drive returned an invalid continuation token.")
            seen.add(page)
            params["pageToken"] = page

    def find_folder(self, name: str, parent_id: str | None = None) -> str | None:
        """Look up an untrashed folder by exact name and parent, defaulting to the root."""
        query = (
            f"trashed = false and mimeType = '{_FOLDER_MIME_TYPE}' "
            f"and name = {_query_string(name)} and {_query_string(parent_id or 'root')} in parents"
        )
        folder = next(self._files(query, 50), None)
        return _file_id(folder) if folder is not None else None

    def ensure_folder(self, name: str, parent_id: str | None = None) -> str:
        """Find a matching folder or create it under the requested parent."""
        existing = self.find_folder(name, parent_id)
        if existing is not None:
            return existing
        metadata = {"name": name, "mimeType": _FOLDER_MIME_TYPE}
        if parent_id is not None:
            metadata["parents"] = [parent_id]
        with self._request("POST", _FILES, operation="folder creation", params={"fields": "id"}, json=metadata) as response:
            return _file_id(json_object(response.read(), "Drive folder metadata"))

    def list_files(self, folder_id: str | None = None, page_size: int = 50) -> list[dict]:
        """List untrashed files, optionally limited to the direct children of a folder."""
        query = "trashed = false"
        if folder_id is not None:
            query += f" and {_query_string(folder_id)} in parents"
        return list(self._files(query, page_size))

    def upload_file(
        self,
        local_path: Path,
        remote_name: str | None = None,
        folder_id: str | None = None,
        content_type: str = "application/octet-stream",
    ) -> dict:
        """Upload a regular file and return Drive metadata for the uploaded file."""
        path = local_path.expanduser()
        if not path.is_file():
            raise DriveError("Drive upload requires a readable regular file.")
        if not re.fullmatch(r"[ -~]+", content_type):
            raise DriveError("Invalid Drive upload content type.")
        metadata = {"name": path.name if remote_name is None else remote_name}
        if folder_id is not None:
            metadata["parents"] = [folder_id]
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if size <= _MULTIPART_LIMIT:
                data = source.read(size + 1)
                if len(data) != size:
                    raise DriveError("The local file size changed during the Drive upload.")
                uploaded = self._upload_multipart(data, metadata, content_type)
            else:
                uploaded = self._upload_resumable(source, size, metadata, content_type)
        _file_id(uploaded)
        return uploaded

    def _upload_multipart(self, data: bytes, metadata: dict, content_type: str) -> dict:
        """Send metadata and bytes in a single multipart/related request."""
        boundary = uuid4().hex
        marker = f"--{boundary}\r\n".encode("ascii")
        body = b"".join((
            marker, b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
            json.dumps(metadata).encode("utf-8"), b"\r\n", marker,
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii"), data,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        ))
        with self._request(
            "POST", _UPLOAD_FILES, operation="multipart upload", params={"uploadType": "multipart", "fields": _FILE_FIELDS},
            headers={"Content-Type": f"multipart/related; boundary={boundary}"}, content=body,
        ) as response:
            return json_object(response.read(), "Drive upload metadata")

    def _upload_resumable(self, source: BinaryIO, size: int, metadata: dict, content_type: str) -> dict:
        """Create a resumable session and upload chunks from the server's acknowledged offsets."""
        with self._request(
            "POST", _UPLOAD_FILES, operation="resumable upload setup",
            params={"uploadType": "resumable", "fields": _FILE_FIELDS}, json=metadata,
            headers={"X-Upload-Content-Type": content_type, "X-Upload-Content-Length": str(size)},
        ) as response:
            url = _upload_session(response.headers.get("Location"))

        offset = 0
        stalled = False
        while offset < size:
            source.seek(offset)
            length = min(_UPLOAD_CHUNK_SIZE, size - offset)
            chunk = source.read(length)
            if len(chunk) != length or os.fstat(source.fileno()).st_size != size:
                raise DriveError("The local file size changed during the Drive upload.")
            end = offset + length
            with self._request(
                "PUT", url, operation="upload chunk", allow_resume=True, content=chunk,
                headers={"Content-Type": content_type, "Content-Range": f"bytes {offset}-{end - 1}/{size}"},
            ) as response:
                if response.status_code != 308:
                    if end != size:
                        raise DriveError("Google Drive completed an upload before receiving the whole file.")
                    return json_object(response.read(), "Drive upload metadata")
                received = response.headers.get("Range")
            match = re.fullmatch(r"bytes=0-([0-9]{1,20})", received or "")
            next_offset = int(match[1]) + 1 if match else 0
            if (received is not None and match is None) or not offset <= next_offset <= end or next_offset >= size:
                raise DriveError("Google Drive returned an invalid resumable upload range.")
            if stalled and next_offset == offset:
                raise DriveError("Google Drive did not acknowledge progress on the upload.")
            stalled = next_offset == offset
            offset = next_offset
        raise DriveError("Google Drive did not return upload metadata.")

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        """Stream bytes into a private temporary file and replace the destination on success."""
        if file_id in ("", ".", ".."):
            raise DriveError("A valid Drive file ID is required.")
        dest = dest_path.expanduser()
        with self._request("GET", f"{_FILES}/{quote(file_id, safe='')}", operation="file download", params={"alt": "media"}) as response:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="wb", dir=dest.parent, delete=False) as output:
                temp = Path(output.name)
                try:
                    for chunk in response.iter_bytes(chunk_size=1024**2):
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                    output.close()
                    os.replace(temp, dest)
                finally:
                    output.close()
                    temp.unlink(missing_ok=True)
        return dest

    def safe_summary(self, value):
        """Remove any known OAuth secrets from data displayed on the command line."""
        return redact(value, self._tokens.secret_values())
