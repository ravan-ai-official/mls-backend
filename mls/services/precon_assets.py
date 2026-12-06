"""Pre-construction photo/PDF uploads (Django admin + studio).

Assets prefer the configured GCS media bucket (same default_storage as estate
uploads). Cloudinary remains a fallback when GCS is not configured.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone

logger = logging.getLogger(__name__)

ATTACHMENT_URL_MAX_LENGTH = 2000


class PreconAssetStorageError(Exception):
    """Raised when storage rejects an upload or returns an unusable URL."""


def _first_nonempty(*values: Any) -> str:
    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def gcs_media_configured() -> bool:
    """True when Django default storage is the GCS media bucket."""
    return bool(getattr(settings, "ESTATE_IMAGE_STORAGE_CONFIGURED", False))


def cloudinary_credentials_present() -> bool:
    """True when Cloudinary can accept an upload (env or settings overlay)."""
    if _first_nonempty(os.environ.get("CLOUDINARY_URL")):
        return True
    cloud = getattr(settings, "CLOUDINARY", None) or {}
    storage = getattr(settings, "CLOUDINARY_STORAGE", None) or {}
    name = _first_nonempty(
        os.environ.get("CLOUDINARY_CLOUD_NAME"),
        cloud.get("CLOUD_NAME") if isinstance(cloud, dict) else "",
        storage.get("CLOUD_NAME") if isinstance(storage, dict) else "",
    )
    key = _first_nonempty(
        os.environ.get("CLOUDINARY_API_KEY"),
        cloud.get("API_KEY") if isinstance(cloud, dict) else "",
        storage.get("API_KEY") if isinstance(storage, dict) else "",
    )
    secret = _first_nonempty(
        os.environ.get("CLOUDINARY_API_SECRET"),
        cloud.get("API_SECRET") if isinstance(cloud, dict) else "",
        storage.get("API_SECRET") if isinstance(storage, dict) else "",
    )
    return bool(name and key and secret)


def precon_asset_storage_configured() -> bool:
    """Runtime check — GCS first, then Cloudinary (including console overlay)."""
    if gcs_media_configured():
        return True
    if cloudinary_credentials_present():
        return True
    return bool(getattr(settings, "PRECON_ASSET_STORAGE_CONFIGURED", False))


def _ensure_cloudinary_config() -> None:
    """Push env/settings credentials into the Cloudinary SDK before upload."""
    import cloudinary

    # Prefer CLOUDINARY_URL when present (SDK reads it from the environment).
    if _first_nonempty(os.environ.get("CLOUDINARY_URL")):
        cloudinary.config(secure=True)
        return
    cloud = getattr(settings, "CLOUDINARY", None) or {}
    storage = getattr(settings, "CLOUDINARY_STORAGE", None) or {}
    name = _first_nonempty(
        os.environ.get("CLOUDINARY_CLOUD_NAME"),
        cloud.get("CLOUD_NAME") if isinstance(cloud, dict) else "",
        storage.get("CLOUD_NAME") if isinstance(storage, dict) else "",
    )
    key = _first_nonempty(
        os.environ.get("CLOUDINARY_API_KEY"),
        cloud.get("API_KEY") if isinstance(cloud, dict) else "",
        storage.get("API_KEY") if isinstance(storage, dict) else "",
    )
    secret = _first_nonempty(
        os.environ.get("CLOUDINARY_API_SECRET"),
        cloud.get("API_SECRET") if isinstance(cloud, dict) else "",
        storage.get("API_SECRET") if isinstance(storage, dict) else "",
    )
    if name and key and secret:
        cloudinary.config(cloud_name=name, api_key=key, api_secret=secret, secure=True)


def _validate_delivery_url(url: str) -> str:
    text = str(url or "").strip()
    if not (text.startswith("https://") or text.startswith("http://")):
        raise PreconAssetStorageError("Storage did not return an absolute delivery URL.")
    if len(text) > ATTACHMENT_URL_MAX_LENGTH:
        raise PreconAssetStorageError("Storage delivery URL is too long to store.")
    return text


def _upload_to_gcs(upload, *, folder: str) -> str:
    original_name = str(getattr(upload, "name", "") or "asset")
    base_name = os.path.basename(original_name).replace(" ", "_") or "asset"
    stamped_name = f"{folder.strip('/')}/{timezone.now():%Y/%m}/{uuid4().hex}-{base_name}"
    try:
        stored_path = default_storage.save(stamped_name, upload)
        raw_url = default_storage.url(stored_path)
    except Exception:
        logger.exception("Pre-con GCS upload failed folder=%s", folder)
        raise PreconAssetStorageError("GCS upload failed.") from None
    return _validate_delivery_url(raw_url)


def _upload_to_cloudinary(upload, *, folder: str) -> str:
    from cloudinary import uploader as cloudinary_uploader
    from cloudinary.exceptions import Error as CloudinaryError

    _ensure_cloudinary_config()
    try:
        uploaded = cloudinary_uploader.upload(
            upload,
            resource_type="auto",
            folder=folder,
            use_filename=True,
            unique_filename=True,
        )
    except CloudinaryError:
        logger.exception("Pre-con Cloudinary upload failed folder=%s", folder)
        raise PreconAssetStorageError("Cloudinary upload failed.") from None

    return _validate_delivery_url(str(uploaded.get("secure_url") or ""))


def upload_precon_asset(upload, *, folder: str) -> str:
    """Upload ``upload`` and return its absolute delivery URL.

    Uses GCS when ``GS_BUCKET_NAME`` is set; otherwise falls back to Cloudinary.
    """
    if not precon_asset_storage_configured():
        raise RuntimeError("precon_asset_storage_not_configured")

    if hasattr(upload, "seek"):
        try:
            upload.seek(0)
        except (OSError, ValueError):
            pass

    if gcs_media_configured():
        return _upload_to_gcs(upload, folder=folder)
    return _upload_to_cloudinary(upload, folder=folder)
