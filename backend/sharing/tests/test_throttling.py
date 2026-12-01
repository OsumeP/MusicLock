"""Throttling de escrituras de compartición de canciones."""

from unittest import mock

from django.core.cache import cache
from django.urls import reverse
from rest_framework.throttling import ScopedRateThrottle

from sharing.tests.test_sharing_api import SharingTestCase, shared_key

RATES = {
    "auth": "100/min",
    "comments": "100/min",
    "follow": "100/min",
    "vault_writes": "100/min",
    "vault_uploads": "100/min",
    "publishing": "100/min",
    "playback": "100/min",
    "sharing_writes": "1/min",
    "playlist_writes": "100/min",
    "account_keys": "100/min",
}


@mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", RATES)
class SharingThrottleTests(SharingTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_share_and_revoke_share_one_quota_but_listing_does_not_consume_it(self):
        self.assertEqual(self.share(username="beto").status_code, 201)
        for _ in range(4):
            self.assertEqual(self.shares().status_code, 200)

        response = self.client.delete(reverse("song-share", args=[self.song.uuid, "beto"]))
        self.assertEqual(response.status_code, 429)

    def test_sharing_quota_is_per_user(self):
        self.assertEqual(self.share(username="beto").status_code, 201)
        self.assertEqual(self.share(username="carla").status_code, 429)

        other_song = self.make_song(self.beto, title="Beto track")
        self.client.force_authenticate(self.beto)
        response = self.client.put(
            reverse("song-share", args=[other_song.uuid, "carla"]),
            {"wrapped_file_key": shared_key()},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
