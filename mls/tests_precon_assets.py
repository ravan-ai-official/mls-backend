from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings

from mls.services.precon_assets import (
    PreconAssetStorageError,
    precon_asset_storage_configured,
    upload_precon_asset,
)


class PreconAssetStorageTests(SimpleTestCase):
    databases = []

    @override_settings(ESTATE_IMAGE_STORAGE_CONFIGURED=True, PRECON_ASSET_STORAGE_CONFIGURED=True)
    def test_configured_when_gcs_bucket_present(self):
        self.assertTrue(precon_asset_storage_configured())

    @override_settings(ESTATE_IMAGE_STORAGE_CONFIGURED=False, PRECON_ASSET_STORAGE_CONFIGURED=False)
    @patch.dict("os.environ", {}, clear=False)
    def test_not_configured_without_gcs_or_cloudinary(self):
        with patch("mls.services.precon_assets.cloudinary_credentials_present", return_value=False):
            self.assertFalse(precon_asset_storage_configured())

    @override_settings(ESTATE_IMAGE_STORAGE_CONFIGURED=True, PRECON_ASSET_STORAGE_CONFIGURED=True)
    @patch("mls.services.precon_assets.default_storage")
    def test_uploads_to_gcs_media_bucket(self, default_storage):
        default_storage.save.return_value = "precon/studio/2026/03/abc-project.webp"
        default_storage.url.return_value = (
            "https://storage.googleapis.com/bucket/precon/studio/2026/03/abc-project.webp"
        )
        upload = SimpleUploadedFile("project.webp", b"test-image", content_type="image/webp")

        url = upload_precon_asset(upload, folder="precon/studio")

        self.assertTrue(url.startswith("https://storage.googleapis.com/"))
        default_storage.save.assert_called_once()
        saved_name = default_storage.save.call_args.args[0]
        self.assertTrue(saved_name.startswith("precon/studio/"))
        self.assertTrue(saved_name.endswith("-project.webp"))

    @override_settings(ESTATE_IMAGE_STORAGE_CONFIGURED=True, PRECON_ASSET_STORAGE_CONFIGURED=True)
    @patch("mls.services.precon_assets.default_storage")
    def test_raises_when_gcs_returns_relative_url(self, default_storage):
        default_storage.save.return_value = "precon/studio/file.webp"
        default_storage.url.return_value = "/media/precon/studio/file.webp"
        upload = SimpleUploadedFile("file.webp", b"x", content_type="image/webp")

        with self.assertRaises(PreconAssetStorageError):
            upload_precon_asset(upload, folder="precon/studio")

    @override_settings(ESTATE_IMAGE_STORAGE_CONFIGURED=False, PRECON_ASSET_STORAGE_CONFIGURED=True)
    @patch("mls.services.precon_assets.cloudinary_credentials_present", return_value=True)
    @patch("mls.services.precon_assets._upload_to_cloudinary")
    def test_falls_back_to_cloudinary_without_gcs(self, upload_cloudinary, _creds):
        upload_cloudinary.return_value = "https://res.cloudinary.com/example/image/upload/v1/x.webp"
        upload = SimpleUploadedFile("x.webp", b"x", content_type="image/webp")

        url = upload_precon_asset(upload, folder="precon/studio")

        self.assertEqual(url, upload_cloudinary.return_value)
        upload_cloudinary.assert_called_once()
