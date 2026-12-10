"""Throttling de creación y modificaciones de playlists."""

from unittest import mock

from django.core.cache import cache
from django.urls import reverse
from rest_framework.throttling import ScopedRateThrottle

from playlists.tests.test_playlists_api import PlaylistTestCase

RATES = {
    "auth": "100/min",
    "comments": "100/min",
    "follow": "100/min",
    "vault_writes": "100/min",
    "vault_uploads": "100/min",
    "publishing": "100/min",
    "playback": "100/min",
    "sharing_writes": "100/min",
    "playlist_writes": "1/min",
    "account_keys": "100/min",
}


@mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", RATES)
class PlaylistThrottleTests(PlaylistTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_playlist_creation_and_membership_share_the_write_quota(self):
        for _ in range(4):
            self.assertEqual(self.client.get(reverse("playlists")).status_code, 200)

        created = self.client.post(reverse("playlists"), {"name": "Rutina"}, format="json")
        self.assertEqual(created.status_code, 201)
        playlist = created.json()["id"]

        song = self.make_song()
        response = self.client.put(reverse("playlist-song", args=[playlist, song.uuid]))
        self.assertEqual(response.status_code, 429)

    def test_playlist_write_quota_is_per_user(self):
        first = self.client.post(reverse("playlists"), {"name": "Ana"}, format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.client.post(reverse("playlists"), {"name": "Otra"}, format="json").status_code, 429)

        self.client.force_authenticate(self.beto)
        self.assertEqual(self.client.post(reverse("playlists"), {"name": "Beto"}, format="json").status_code, 201)
