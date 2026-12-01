"""Cliente mínimo para la API de identificación de ACRCloud.

Solo recibe una muestra de audio que el propietario envía al iniciar la publicación.
El contenido no se escribe en disco ni se registra en logs.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings

# 2 MB queda por debajo del límite de ACRCloud (<5 MB) y del umbral habitual
# FILE_UPLOAD_MAX_MEMORY_SIZE de Django (2.5 MB), para evitar temporales en disco.
MAX_SAMPLE_BYTES = 2_000_000
MAX_RESPONSE_BYTES = 1_000_000
ENDPOINT = "/v1/identify"
SIGNATURE_VERSION = "1"
DATA_TYPE = "audio"


class ACRCloudError(Exception):
    """Error seguro de integración: no contiene el audio ni credenciales."""


class ACRCloudNotConfigured(ACRCloudError):
    pass


class ACRCloudUnavailable(ACRCloudError):
    pass


class InvalidSample(ACRCloudError):
    pass


@dataclass(frozen=True)
class ACRCloudMatch:
    title: str
    artist: str
    album: str
    score: int | None


def _configuration() -> tuple[str, str, str, float]:
    host = str(getattr(settings, "ACRCLOUD_HOST", "") or "").strip().lower()
    access_key = str(getattr(settings, "ACRCLOUD_ACCESS_KEY", "") or "").strip()
    access_secret = str(getattr(settings, "ACRCLOUD_ACCESS_SECRET", "") or "").strip()

    # El host procede de configuración de despliegue, nunca de la petición HTTP.
    # Se acepta el host regional de ACRCloud, no URLs arbitrarias ni IP privadas.
    valid_host = bool(
        re.fullmatch(r"[a-z0-9.-]{1,253}", host)
        and (host.endswith(".acrcloud.com") or host.endswith(".acrcloud.cn"))
    )
    if not (valid_host and access_key and access_secret):
        raise ACRCloudNotConfigured("ACRCloud no está configurado correctamente.")

    try:
        timeout = float(getattr(settings, "ACRCLOUD_TIMEOUT_SECONDS", 8))
    except (TypeError, ValueError) as exc:
        raise ACRCloudNotConfigured("El timeout de ACRCloud no es válido.") from exc
    if not 1 <= timeout <= 30:
        raise ACRCloudNotConfigured("El timeout de ACRCloud debe estar entre 1 y 30 segundos.")
    return host, access_key, access_secret, timeout


def _multipart_body(fields: dict[str, str], sample: bytes) -> tuple[str, bytes]:
    boundary = f"musiclock-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="sample"; filename="sample.mp3"\r\n'
            "Content-Type: audio/mpeg\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(sample)
    parts.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(parts)


def _text(value, limit: int = 150) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def identify_audio(sample: bytes) -> ACRCloudMatch | None:
    """Identifica una muestra MP3. None significa que ACRCloud no encontró coincidencia."""
    if not isinstance(sample, bytes) or not sample:
        raise InvalidSample("La muestra de audio está vacía.")
    if len(sample) > MAX_SAMPLE_BYTES:
        raise InvalidSample("La muestra supera el límite permitido.")

    host, access_key, access_secret, timeout = _configuration()
    timestamp = str(int(time.time()))
    string_to_sign = "\n".join(
        ("POST", ENDPOINT, access_key, DATA_TYPE, SIGNATURE_VERSION, timestamp)
    )
    signature = base64.b64encode(
        hmac.new(
            access_secret.encode("ascii"),
            string_to_sign.encode("ascii"),
            digestmod=hashlib.sha1,
        ).digest()
    ).decode("ascii")

    fields = {
        "access_key": access_key,
        "sample_bytes": str(len(sample)),
        "timestamp": timestamp,
        "signature": signature,
        "data_type": DATA_TYPE,
        "signature_version": SIGNATURE_VERSION,
    }
    content_type, body = _multipart_body(fields, sample)
    request = Request(
        f"https://{host}{ENDPOINT}",
        data=body,
        headers={"Content-Type": content_type, "Accept": "application/json"},
        method="POST",
    )

    try:
        with urlopen(request, timeout=timeout) as response:
            raw_response = response.read(MAX_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise ACRCloudUnavailable("No fue posible consultar ACRCloud.") from exc

    if len(raw_response) > MAX_RESPONSE_BYTES:
        raise ACRCloudUnavailable("La respuesta de ACRCloud supera el tamaño permitido.")
    try:
        payload = json.loads(raw_response.decode("utf-8"))
        provider_status = payload["status"]
        code = int(provider_status["code"])
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ACRCloudUnavailable("ACRCloud devolvió una respuesta inválida.") from exc

    if code == 1001:
        return None
    if code != 0:
        # Incluye errores de firma, credenciales, cuota, argumentos y servicio.
        # Se falla de forma cerrada: un error del proveedor nunca autoriza a publicar.
        raise ACRCloudUnavailable(f"ACRCloud devolvió el código {code}.")

    try:
        music = payload["metadata"]["music"]
        if not isinstance(music, list) or not music:
            raise ValueError("La respuesta no incluye metadata.music")
        best = max(music, key=lambda item: float(item.get("score", 0) or 0))
        artists = best.get("artists", [])
        artist_names = [
            _text(artist.get("name"), 150)
            for artist in artists
            if isinstance(artist, dict) and artist.get("name")
        ] if isinstance(artists, list) else []
        album_data = best.get("album") or {}
        score_value = best.get("score")
        score = int(score_value) if isinstance(score_value, (int, float)) else None
        return ACRCloudMatch(
            title=_text(best.get("title")),
            artist="; ".join(artist_names)[:150],
            album=_text(album_data.get("name")) if isinstance(album_data, dict) else "",
            score=max(0, min(100, score)) if score is not None else None,
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ACRCloudUnavailable("ACRCloud devolvió metadatos de identificación inválidos.") from exc
