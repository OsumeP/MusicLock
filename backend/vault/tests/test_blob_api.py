import io
import os
import uuid
from datetime import timedelta
from unittest import mock

from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import Plan, User
from vault.models import OriginalDownload, Song
from vault.storage import get_blob_storage
from vault.tests.helpers import TempLocalStorageMixin


class SongBlobApiTests(TempLocalStorageMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.ana = User.objects.create_user(username="ana", email="ana@example.com", password="x")
        self.beto = User.objects.create_user(username="beto", email="beto@example.com", password="x")
        self.ciphertext = os.urandom(200_000)  # > un bloque de streaming
        self.song = Song.objects.create(
            owner=self.ana,
            title="Starlight",
            duration=10,
            size=len(self.ciphertext),
            file_iv="aXY=",
            wrapped_file_key="a2V5",
            wrapped_key_iv="aXY=",
        )
        get_blob_storage().put(self.song.storage_key, io.BytesIO(self.ciphertext), len(self.ciphertext))
        self.client.force_authenticate(self.ana)

    def download(self, song_id=None):
        return self.client.get(reverse("song-blob", args=[song_id or self.song.uuid]))

    def download_original(self, song_id=None):
        return self.client.get(reverse("song-download", args=[song_id or self.song.uuid]))

    def test_owner_gets_the_exact_ciphertext_with_private_headers(self):
        response = self.download()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.ciphertext)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["Content-Length"], str(len(self.ciphertext)))
        self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_requires_authentication(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.download().status_code, 401)

    def test_another_user_gets_404_not_403(self):
        # Mismo resultado que para una canción inexistente: no se revela que existe.
        self.client.force_authenticate(self.beto)

        response = self.download()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "not_found")
        self.assertEqual(response.json(), self.download(uuid.uuid4()).json())

    def test_missing_blob_is_reported_and_logged(self):
        get_blob_storage().delete(self.song.storage_key)

        with self.assertLogs("vault.views", level="ERROR"):
            response = self.download()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "blob_missing")

    def test_storage_down_is_503(self):
        with mock.patch("vault.storage.LocalBlobStorage.open", side_effect=OSError("MinIO caído")), self.assertLogs(
            "vault.views", level="ERROR"
        ):
            response = self.download()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "storage_unavailable")

    def test_numeric_ids_are_not_accepted(self):
        response = self.client.get(f"/api/songs/{self.song.pk}/blob")
        self.assertEqual(response.status_code, 404)

    def test_playback_blob_does_not_consume_an_original_download(self):
        response = self.download()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.ciphertext)
        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 0)

    def test_original_download_counts_one_successful_download(self):
        response = self.download_original()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.ciphertext)
        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 1)

    def test_free_plan_rejects_the_eleventh_original_download_in_a_month(self):
        for _ in range(10):
            response = self.download_original()
            self.assertEqual(response.status_code, 200)
            b"".join(response.streaming_content)

        rejected = self.download_original()

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(rejected.json()["code"], "download_limit_reached")
        self.assertEqual(rejected.json()["limit"], 10)
        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 10)

    def test_the_rejection_message_follows_the_limit_configured_in_the_plan(self):
        Plan.objects.filter(code=Plan.FREE).update(max_monthly_downloads=3)
        OriginalDownload.objects.bulk_create([OriginalDownload(user=self.ana) for _ in range(3)])

        rejected = self.download_original()

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(rejected.json()["limit"], 3)
        self.assertIn("3 descargas", rejected.json()["detail"])
        self.assertIn("Free", rejected.json()["detail"])

    def test_premium_plan_has_unlimited_original_downloads(self):
        self.ana.active_plan = Plan.objects.get(code=Plan.PREMIUM)
        self.ana.save(update_fields=["active_plan"])

        for _ in range(12):
            response = self.download_original()
            self.assertEqual(response.status_code, 200)
            b"".join(response.streaming_content)

        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 12)

    def test_previous_month_downloads_do_not_consume_the_current_month_quota(self):
        OriginalDownload.objects.create(user=self.ana, downloaded_at=timezone.now() - timedelta(days=40))

        response = self.download_original()

        self.assertEqual(response.status_code, 200)
        b"".join(response.streaming_content)
        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 2)

    def test_missing_blob_does_not_consume_a_download(self):
        get_blob_storage().delete(self.song.storage_key)

        with self.assertLogs("vault.views", level="ERROR"):
            response = self.download_original()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(OriginalDownload.objects.filter(user=self.ana).count(), 0)

    def test_download_limit_is_applied_to_the_requesting_user(self):
        self.client.force_authenticate(self.beto)

        response = self.download_original()

        self.assertEqual(response.status_code, 404)
        self.assertEqual(OriginalDownload.objects.count(), 0)

    def test_me_exposes_monthly_download_usage_and_plan_limits(self):
        OriginalDownload.objects.create(user=self.ana)

        response = self.client.get(reverse("me"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plan"]["max_monthly_downloads"], 10)
        self.assertEqual(response.json()["plan"]["max_shared_recipients"], 5)
        self.assertEqual(response.json()["monthly_downloads_used"], 1)
        self.assertEqual(response.json()["monthly_downloads_remaining"], 9)
