import base64
import hashlib
import hmac
import io
import json
from unittest import mock

from django.test import SimpleTestCase, override_settings

from vault import acrcloud


@override_settings(
    ACRCLOUD_HOST="identify-eu-west-1.acrcloud.com",
    ACRCLOUD_ACCESS_KEY="test-access-key",
    ACRCLOUD_ACCESS_SECRET="test-access-secret",
    ACRCLOUD_TIMEOUT_SECONDS="8",
)
class ACRCloudClientTests(SimpleTestCase):
    def response(self, payload):
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    def test_builds_signed_multipart_request_and_extracts_best_match(self):
        sample = b"ID3-audio-sample"
        body = {
            "status": {"code": 0, "msg": "Success"},
            "metadata": {
                "music": [
                    {
                        "title": "Track A",
                        "artists": [{"name": "Artist A"}],
                        "album": {"name": "Album A"},
                        "score": 74,
                    },
                    {
                        "title": "Track B",
                        "artists": [{"name": "Artist B"}],
                        "album": {"name": "Album B"},
                        "score": 99,
                    },
                ]
            },
        }

        def fake_urlopen(request, timeout):
            self.assertEqual(request.full_url, "https://identify-eu-west-1.acrcloud.com/v1/identify")
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(timeout, 8.0)
            self.assertIn("multipart/form-data; boundary=", request.headers["Content-type"])
            request_body = request.data
            self.assertIn(b'name="sample_bytes"\r\n\r\n' + str(len(sample)).encode(), request_body)
            self.assertIn(b'filename="sample.mp3"', request_body)
            self.assertIn(sample, request_body)

            timestamp_marker = b'name="timestamp"\r\n\r\n'
            timestamp_start = request_body.index(timestamp_marker) + len(timestamp_marker)
            timestamp = request_body[timestamp_start:request_body.index(b"\r\n", timestamp_start)].decode()
            signature_marker = b'name="signature"\r\n\r\n'
            signature_start = request_body.index(signature_marker) + len(signature_marker)
            signature = request_body[signature_start:request_body.index(b"\r\n", signature_start)].decode()
            to_sign = "\n".join(("POST", "/v1/identify", "test-access-key", "audio", "1", timestamp))
            expected = base64.b64encode(
                hmac.new(b"test-access-secret", to_sign.encode("ascii"), hashlib.sha1).digest()
            ).decode()
            self.assertEqual(signature, expected)
            return self.response(body)

        with mock.patch("vault.acrcloud.urlopen", side_effect=fake_urlopen):
            result = acrcloud.identify_audio(sample)

        self.assertEqual(result.title, "Track B")
        self.assertEqual(result.artist, "Artist B")
        self.assertEqual(result.album, "Album B")
        self.assertEqual(result.score, 99)

    def test_code_1001_means_no_match(self):
        with mock.patch("vault.acrcloud.urlopen", return_value=self.response({"status": {"code": 1001}})):
            self.assertIsNone(acrcloud.identify_audio(b"sample"))

    def test_provider_error_fails_closed(self):
        with mock.patch("vault.acrcloud.urlopen", return_value=self.response({"status": {"code": 3003}})):
            with self.assertRaises(acrcloud.ACRCloudUnavailable):
                acrcloud.identify_audio(b"sample")

    def test_network_error_fails_closed(self):
        with mock.patch("vault.acrcloud.urlopen", side_effect=TimeoutError):
            with self.assertRaises(acrcloud.ACRCloudUnavailable):
                acrcloud.identify_audio(b"sample")

    def test_invalid_or_missing_credentials_fail_closed(self):
        with override_settings(ACRCLOUD_ACCESS_SECRET=""):
            with self.assertRaises(acrcloud.ACRCloudNotConfigured):
                acrcloud.identify_audio(b"sample")

    def test_host_must_be_an_acrcloud_domain(self):
        with override_settings(ACRCLOUD_HOST="http://127.0.0.1:8000"):
            with self.assertRaises(acrcloud.ACRCloudNotConfigured):
                acrcloud.identify_audio(b"sample")

    def test_empty_and_oversized_samples_are_rejected_before_network_call(self):
        with mock.patch("vault.acrcloud.urlopen") as urlopen:
            with self.assertRaises(acrcloud.InvalidSample):
                acrcloud.identify_audio(b"")
            with self.assertRaises(acrcloud.InvalidSample):
                acrcloud.identify_audio(b"x" * (acrcloud.MAX_SAMPLE_BYTES + 1))
        urlopen.assert_not_called()
