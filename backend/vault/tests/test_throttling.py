"""Límites de escritura para operaciones de bóveda y publicación."""

import base64
import os
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APITestCase
from rest_framework.throttling import ScopedRateThrottle

from accounts.models import User
from vault.models import CopyrightReviewStatus, Song
from vault.tests.helpers import TempLocalStorageMixin

RATES = {
    "auth": "100/min",
    "comments": "100/min",
    "follow": "100/min",
    "vault_writes": "1/min",
    "vault_uploads": "1/min",
    "publishing": "1/min",
    "playback": "1/min",
    "sharing_writes": "100/min",
    "playlist_writes": "100/min",
    "account_keys": "100/min",
    "copyright_checks": "1/min",
}


def b64(size: int) -> str:
    return base64.b64encode(os.urandom(size)).decode()


@mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", RATES)
class VaultThrottleTests(TempLocalStorageMixin, APITestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.ana = User.objects.create_user(username="ana", email="ana@example.com", password="x")
        self.beto = User.objects.create_user(username="beto", email="beto@example.com", password="x")
        self.song = self.make_song(self.ana)
        self.client.force_authenticate(self.ana)

    def make_song(self, owner, title="Starlight"):
        return Song.objects.create(
            owner=owner,
            title=title,
            duration=10,
            size=1024,
            file_iv=b64(12),
            wrapped_file_key=b64(48),
            wrapped_key_iv=b64(12),
        )

    def upload(self):
        return self.client.post(
            reverse("songs"),
            {
                "file": SimpleUploadedFile("ciphertext.bin", b"x" * 1024, content_type="application/octet-stream"),
                "title": "New track",
                "artist": "Test artist",
                "duration": 10,
                "file_iv": b64(12),
                "wrapped_file_key": b64(48),
                "wrapped_key_iv": b64(12),
            },
            format="multipart",
        )

    def test_uploads_are_throttled_and_listing_does_not_consume_quota(self):
        for _ in range(4):
            self.assertEqual(self.client.get(reverse("songs")).status_code, 200)

        self.assertEqual(self.upload().status_code, 201)
        self.assertEqual(self.upload().status_code, 429)

    def test_upload_quota_is_per_user(self):
        self.assertEqual(self.upload().status_code, 201)
        self.assertEqual(self.upload().status_code, 429)

        self.client.force_authenticate(self.beto)
        self.assertEqual(self.upload().status_code, 201)

    def test_vault_mutations_share_a_scope(self):
        detail = reverse("song-detail", args=[self.song.uuid])
        favorite = reverse("song-favorite", args=[self.song.uuid])

        self.assertEqual(self.client.patch(detail, {"title": "Renamed"}, format="json").status_code, 200)
        self.assertEqual(self.client.put(favorite).status_code, 429)

    def test_publication_actions_are_limited_without_throttling_reads(self):
        publish = reverse("song-publish", args=[self.song.uuid])
        for _ in range(4):
            self.assertEqual(self.client.get(reverse("songs")).status_code, 200)

        self.song.copyright_review_status = CopyrightReviewStatus.NO_MATCH
        self.song.copyright_checked_file_iv = self.song.file_iv
        self.song.save(update_fields=["copyright_review_status", "copyright_checked_file_iv"])
        payload = {"file_key": b64(32), "file_iv": self.song.file_iv}
        self.assertEqual(self.client.put(publish, payload, format="json").status_code, 200)
        self.assertEqual(self.client.put(publish, payload, format="json").status_code, 429)

    def test_copyright_checks_have_a_dedicated_throttle_scope(self):
        url = reverse("song-copyright-check", args=[self.song.uuid])

        def payload():
            return {
                "file_iv": self.song.file_iv,
                "sample": SimpleUploadedFile("sample.mp3", b"ID3 test sample", content_type="audio/mpeg"),
            }

        with mock.patch("vault.acrcloud.identify_audio", return_value=None):
            self.assertEqual(self.client.post(url, payload(), format="multipart").status_code, 200)
            self.assertEqual(self.client.post(url, payload(), format="multipart").status_code, 429)

    def test_playback_events_are_throttled_but_history_reads_are_not(self):
        plays = reverse("song-plays", args=[self.song.uuid])
        history = reverse("history")

        for _ in range(4):
            self.assertEqual(self.client.get(history).status_code, 200)

        self.assertEqual(self.client.post(plays).status_code, 201)
        self.assertEqual(self.client.post(plays).status_code, 429)
