"""Private Cloudinary video storage and streaming helpers for EdoVoice."""

import os
import re
import time

import cloudinary
import cloudinary.uploader
import cloudinary.utils
import urllib3


# Reusable HTTP connection pool.
_HTTP_POOL = urllib3.PoolManager(
    num_pools=4,
    maxsize=8,
    block=True,
)

_CONNECT_TIMEOUT = 60.0
_READ_TIMEOUT = 30.0
_UPLOAD_READ_TIMEOUT = 180.0
_SIGNED_URL_LIFETIME_SECONDS = 300
_STREAM_CHUNK_SIZE = 64 * 1024

# Cloudinary requires every chunk except the last to be > 5 MB.
_UPLOAD_CHUNK_SIZE = 6000000  # 6 MB

_ALLOWED_FORMATS = {
    "mp4",
    "mov",
    "avi",
    "mkv",
    "webm",
}

_PUBLIC_ID_PATTERN = re.compile(
    r"edovoice/(reports|resolutions)/[A-Za-z0-9_-]+"
)

_RANGE_PATTERN = re.compile(
    r"^bytes=(?:\d+-\d*|-\d+)(?:\s*,\s*(?:\d+-\d*|-\d+))*$"
)


def cloudinary_is_configured():
    """Return True only when all required Cloudinary credentials exist."""
    return all(
        os.environ.get(name, "").strip()
        for name in (
            "CLOUDINARY_CLOUD_NAME",
            "CLOUDINARY_API_KEY",
            "CLOUDINARY_API_SECRET",
        )
    )


def _configure_cloudinary():
    """Configure the SDK using server-side environment variables."""
    if not cloudinary_is_configured():
        raise RuntimeError(
            "Cloudinary credentials are not fully configured."
        )

    cloudinary.config(
        cloud_name=os.environ["CLOUDINARY_CLOUD_NAME"].strip(),
        api_key=os.environ["CLOUDINARY_API_KEY"].strip(),
        api_secret=os.environ["CLOUDINARY_API_SECRET"].strip(),
        secure=True,
    )


def _validate_public_id(public_id):
    """Accept only EdoVoice report and resolution video identifiers."""
    if (
        not isinstance(public_id, str)
        or not _PUBLIC_ID_PATTERN.fullmatch(public_id)
    ):
        raise ValueError("Invalid Cloudinary public ID format.")


def _validate_video_format(video_format):
    """Accept only formats supported by the EdoVoice upload policy."""
    if (
        not isinstance(video_format, str)
        or video_format.lower() not in _ALLOWED_FORMATS
    ):
        raise ValueError("Unsupported video format.")

    return video_format.lower()


def upload_video(file_path, public_id):
    """
    Upload a locally validated video as an authenticated Cloudinary asset.

    Uses Cloudinary's chunked upload (upload_large) so that a single
    network stall does not abort the whole transfer. Returns safe asset
    metadata. Never returns a delivery URL.
    """
    if not isinstance(file_path, str) or not os.path.isfile(file_path):
        raise ValueError("The video file does not exist.")

    _validate_public_id(public_id)

    _configure_cloudinary()

    file_size = os.path.getsize(file_path)
    upload_started = time.monotonic()

    try:
        result = cloudinary.uploader.upload_large(
            file_path,
            resource_type="video",
            type="authenticated",
            public_id=public_id,
            overwrite=False,
            unique_filename=False,
            use_filename=False,
            chunk_size=_UPLOAD_CHUNK_SIZE,
            timeout=_UPLOAD_READ_TIMEOUT,
        )
    except Exception as exc:
        elapsed = time.monotonic() - upload_started
        size_mb = file_size / (1024 * 1024)

        print(
            "Cloudinary video upload failed after "
            f"{elapsed:.1f} seconds "
            f"({size_mb:.2f} MB): {type(exc).__name__}"
        )
        raise

    elapsed = time.monotonic() - upload_started
    size_mb = file_size / (1024 * 1024)

    print(
        "Cloudinary video upload completed in "
        f"{elapsed:.1f} seconds "
        f"({size_mb:.2f} MB)."
    )

    if (
        not isinstance(result, dict)
        or result.get("public_id") != public_id
        or result.get("resource_type") != "video"
        or result.get("type") != "authenticated"
    ):
        raise RuntimeError(
            "Cloudinary returned unexpected video asset metadata."
        )

    return {
        "public_id": result["public_id"],
        "resource_type": "video",
        "delivery_type": "authenticated",
        "bytes": result.get("bytes"),
        "format": result.get("format"),
        "duration": result.get("duration"),
    }


def delete_video(public_id):
    """
    Delete only a specifically identified EdoVoice video asset.

    Intended for rollback of a newly uploaded asset.
    """
    _validate_public_id(public_id)

    _configure_cloudinary()

    return cloudinary.uploader.destroy(
        public_id,
        resource_type="video",
        type="authenticated",
        invalidate=False,
    )


def open_video_stream(
    public_id,
    video_format,
    range_header=None,
    method="GET",
):
    """
    Open a private Cloudinary video response for server-side streaming.

    The signed URL is generated and consumed on the server. It must never
    be returned to the browser or included in application responses.

    Returns an urllib3 HTTPResponse with preload_content disabled.
    The caller must close the response after streaming.
    """
    _validate_public_id(public_id)
    video_format = _validate_video_format(video_format)

    if not isinstance(method, str):
        raise ValueError("Invalid HTTP method.")

    method = method.upper()

    if method not in {"GET", "HEAD"}:
        raise ValueError("Unsupported video request method.")

    headers = {
        "Accept-Encoding": "identity",
    }

    if range_header is not None:
        if (
            not isinstance(range_header, str)
            or len(range_header) > 200
            or not _RANGE_PATTERN.fullmatch(range_header)
        ):
            raise ValueError("Invalid HTTP Range header.")

        headers["Range"] = range_header

    _configure_cloudinary()

    expires_at = int(time.time()) + _SIGNED_URL_LIFETIME_SECONDS

    signed_url = cloudinary.utils.private_download_url(
        public_id,
        video_format,
        resource_type="video",
        type="authenticated",
        expires_at=expires_at,
    )

    response = _HTTP_POOL.request(
        method,
        signed_url,
        headers=headers,
        preload_content=False,
        redirect=True,
        retries=False,
        timeout=urllib3.Timeout(
            connect=_CONNECT_TIMEOUT,
            read=_READ_TIMEOUT,
        ),
    )

    return response


def iter_video_chunks(response, chunk_size=_STREAM_CHUNK_SIZE):
    """
    Yield video bytes without loading the complete video into memory.

    The upstream response is closed when streaming completes, fails,
    or the generator is closed by the downstream client.
    """
    if response is None or not hasattr(response, "stream"):
        raise ValueError("Invalid upstream video response.")

    if (
        not isinstance(chunk_size, int)
        or isinstance(chunk_size, bool)
        or chunk_size < 1
        or chunk_size > 1024 * 1024
    ):
        raise ValueError("Invalid video stream chunk size.")

    try:
        yield from response.stream(
            amt=chunk_size,
            decode_content=False,
        )
    finally:
        close_video_stream(response)


def close_video_stream(response):
    """Close an upstream response and release its connection."""
    if response is None:
        return

    try:
        response.close()
    finally:
        release_connection = getattr(response, "release_conn", None)

        if callable(release_connection):
            release_connection()