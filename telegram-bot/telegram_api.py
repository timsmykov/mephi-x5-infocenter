import json
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4


class ApiError(Exception):
    def __init__(self, method, code=None, retry_after=0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"{method}: HTTP {code}" if code else f"{method}: ошибка соединения")


def encode_request(fields, uploads):
    if not uploads:
        return json.dumps(fields, ensure_ascii=False).encode(), "application/json"

    boundary = uuid4().hex
    parts = []
    for field, value in fields.items():
        serialized = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n'
            f'{serialized}\r\n'.encode()
        )
    for field, (filename, mime_type, content) in uploads.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\nContent-Type: {mime_type}\r\n\r\n'.encode()
            + content + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Telegram:
    def __init__(self, token):
        self.api = f"https://api.telegram.org/bot{token}"
        self.files = f"https://api.telegram.org/file/bot{token}"

    def download(self, file_id, limit):
        info = self.call("getFile", {"file_id": file_id}, timeout=6)
        path = info.get("file_path", "")
        if not re.fullmatch(r"(?:[\w-]+/)*[\w-]+(?:\.[\w]+)?", path):
            raise ApiError("getFile")
        if info.get("file_size", 0) > limit:
            raise ApiError("getFile", 413)
        try:
            with urlopen(f"{self.files}/{path}", timeout=8) as response:
                data = response.read(limit + 1)
        except (HTTPException, OSError, ValueError):
            raise ApiError("download") from None
        if len(data) > limit:
            raise ApiError("download", 413)
        if not data or (info.get("file_size") and len(data) != info["file_size"]):
            raise ApiError("download")
        return data

    def call(self, method, fields=None, *, uploads=None, timeout=12):
        data, content_type = encode_request(fields or {}, uploads)
        request = Request(f"{self.api}/{method}", data=data, headers={"Content-Type": content_type})
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
        except HTTPError as error:
            retry_after = 0
            if error.code == 429:
                try:
                    retry_after = json.load(error).get("parameters", {}).get("retry_after", 0)
                except (ValueError, OSError):
                    pass
            raise ApiError(method, error.code, retry_after) from None
        except (HTTPException, URLError, OSError, ValueError):
            raise ApiError(method) from None

        if not payload.get("ok"):
            raise ApiError(method, payload.get("error_code"),
                           payload.get("parameters", {}).get("retry_after", 0))
        return payload["result"]
