import base64
import os
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase

from accounts.models import User
from vault import acrcloud
from vault.models import CopyrightReviewStatus, Song, Visibility
from vault.tests.helpers import TempLocalStorageMixin


def b64(num_bytes: int) -> str:
    return base64.b64encode(os.urandom(num_bytes)).decode("ascii")


class CopyrightCheckApiTests(TempLocalStorageMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="ana", email="ana@example.com", password="x")
        self.other = User.objects.create_user(username="beto", email="beto@example.com", password="x")
        self.song = Song.objects.create(
            owner=self.owner,
            title="Starlight",
            duration=180,
            size=1024,
            file_iv=b64(12),
            wrapped_file_key=b64(48),
            wrapped_key_iv=b64(12),
        )
        self.client.force_authenticate(self.owner)

    def url(self, song=None):
        return reverse("song-copyright-check", args=[(song or self.song).uuid])

    def post_check(self, *, file_iv=None, sample=b"ID3 test sample", song=None):
        return self.client.post(
            self.url(song),
            {
                "file_iv": file_iv or self.song.file_iv,
                "sample": SimpleUploadedFile("sample.mp3", sample, content_type="audio/mpeg"),
            },
            format="multipart",
        )

    def test_no_match_is_saved_and_bound_to_current_file_iv(self):
        with mock.patch("vault.acrcloud.identify_audio", return_value=None) as identify:
            response = self.post_check()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "no_match", "match": None})
        identify.assert_called_once_with(b"ID3 test sample")
        self.song.refresh_from_db()
        self.assertEqual(self.song.copyright_review_status, CopyrightReviewStatus.NO_MATCH)
        self.assertEqual(self.song.copyright_checked_file_iv, self.song.file_iv)
        self.assertIsNotNone(self.song.copyright_checked_at)

    def test_match_is_saved_and_returns_identification(self):
        match = acrcloud.ACRCloudMatch("Known Track", "Known Artist", "Known Album", 98)
        with mock.patch("vault.acrcloud.identify_audio", return_value=match):
            response = self.post_check()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "match",
            "match": {"title": "Known Track", "artist": "Known Artist", "album": "Known Album", "score": 98},
        })
        self.song.refresh_from_db()
        self.assertEqual(self.song.copyright_review_status, CopyrightReviewStatus.MATCH)
        self.assertEqual(self.song.copyright_match_title, "Known Track")
        self.assertEqual(self.song.copyright_match_artist, "Known Artist")

    def test_cached_result_does_not_call_paid_api_again_for_same_iv(self):
        with mock.patch("vault.acrcloud.identify_audio", return_value=None) as identify:
            first = self.post_check()
            second = self.post_check(sample=b"different sample")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        identify.assert_called_once()

    def test_another_users_song_is_hidden_as_not_found(self):
        self.client.force_authenticate(self.other)
        with mock.patch("vault.acrcloud.identify_audio") as identify:
            response = self.post_check()
        self.assertEqual(response.status_code, 404)
        identify.assert_not_called()

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        response = self.post_check()
        self.assertEqual(response.status_code, 401)

    def test_stale_file_iv_is_rejected(self):
        response = self.post_check(file_iv=b64(12))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "stale_key")

    def test_public_song_cannot_be_checked_again(self):
        self.song.visibility = Visibility.PUBLIC
        self.song.public_file_key = b64(32)
        from django.utils import timezone
        self.song.published_at = timezone.now()
        self.song.save(update_fields=["visibility", "public_file_key", "published_at"])

        with mock.patch("vault.acrcloud.identify_audio") as identify:
            response = self.post_check()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "song_already_public")
        identify.assert_not_called()

    def test_provider_unavailable_keeps_song_unchecked(self):
        with mock.patch("vault.acrcloud.identify_audio", side_effect=acrcloud.ACRCloudUnavailable):
            response = self.post_check()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "copyright_check_unavailable")
        self.song.refresh_from_db()
        self.assertEqual(self.song.copyright_review_status, CopyrightReviewStatus.UNCHECKED)

    def test_missing_configuration_keeps_song_unchecked(self):
        with mock.patch("vault.acrcloud.identify_audio", side_effect=acrcloud.ACRCloudNotConfigured):
            response = self.post_check()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "acrcloud_not_configured")
        self.song.refresh_from_db()
        self.assertEqual(self.song.copyright_review_status, CopyrightReviewStatus.UNCHECKED)

    def test_sample_above_two_mb_is_rejected(self):
        response = self.post_check(sample=b"x" * (acrcloud.MAX_SAMPLE_BYTES + 1))
        self.assertEqual(response.status_code, 413)
