import logging

from django.http import StreamingHttpResponse

from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.throttling import WriteThrottleMixin

from . import acrcloud, services, stats
from .serializers import (
    CopyrightCheckSerializer,
    HistoryEntrySerializer,
    ListeningStatsSerializer,
    PublishSerializer,
    SongSerializer,
    SongUpdateSerializer,
    SongUploadSerializer,
    UnpublishSerializer,
)

logger = logging.getLogger(__name__)

# Margen para los campos de texto del multipart además del archivo.
MULTIPART_OVERHEAD_BYTES = 64 * 1024


def rejected(error: services.UploadRejected) -> Response:
    http_status = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE if isinstance(error, services.FileTooLarge) else status.HTTP_400_BAD_REQUEST
    return Response({"detail": error.message, "code": error.code}, status=http_status)


class SongPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class SongListCreateView(WriteThrottleMixin, APIView):
    parser_classes = [MultiPartParser]
    throttle_scope = "vault_uploads"

    def get(self, request):
        """
        GET /api/songs?q=&favorites=&page=&page_size= — canciones del usuario, más
        recientes primero. `q` busca en título y artista (metadatos en claro, D10);
        `favorites=1` deja solo las favoritas, ordenadas por fecha de marcado.
        Solo se listan las canciones propias: no hay forma de pedir las de otro usuario.
        """
        songs = services.songs_for(
            request.user,
            query=request.query_params.get("q", ""),
            favorites_only=request.query_params.get("favorites") in ("1", "true"),
        )
        paginator = SongPagination()
        page = paginator.paginate_queryset(songs, request, view=self)
        return paginator.get_paginated_response(SongSerializer(page, many=True).data)

    def post(self, request):
        """POST /api/songs — sube una canción ya cifrada en el navegador."""
        # Rechazo temprano por Content-Length, antes de que Django lea todo el cuerpo.
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
        if declared > request.user.active_plan.max_file_size_bytes + MULTIPART_OVERHEAD_BYTES:
            return rejected(services.FileTooLarge("El archivo supera el máximo de tu plan."))

        serializer = SongUploadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        upload = data.pop("file")

        try:
            song = services.upload_song(
                request.user,
                upload,
                upload.size,
                services.SongMetadata(**data),
            )
        except services.UploadRejected as error:
            return rejected(error)
        except services.StorageUnavailable:
            logger.exception("Fallo del almacenamiento al subir una canción")
            return _storage_unavailable()

        return Response(SongSerializer(song).data, status=status.HTTP_201_CREATED)


def _storage_unavailable() -> Response:
    return Response(
        {"detail": "El almacenamiento no está disponible. Inténtalo de nuevo en unos minutos.", "code": "storage_unavailable"},
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


def _iter_blob(blob, chunk_size: int = 64 * 1024):
    try:
        while chunk := blob.read(chunk_size):
            yield chunk
    finally:
        blob.close()


def serve_encrypted_blob(open_authorized):
    """
    Respuesta común de los proxies de blobs (propio en `vault`, compartido en
    `sharing`). `open_authorized()` valida el acceso y devuelve (song, blob), o
    lanza SongNotFound / BlobMissing / StorageUnavailable.
    """
    try:
        song, blob = open_authorized()
    except services.SongNotFound:
        return _not_found()
    except services.DownloadLimitReached as error:
        # 403 y no 429: es una cuota del plan, no un límite de frecuencia (throttling).
        return Response(
            {
                "detail": f"Alcanzaste las {error.limit} descargas originales de este mes en el plan {error.plan_name}.",
                "code": "download_limit_reached",
                "limit": error.limit,
            },
            status=status.HTTP_403_FORBIDDEN,
        )
    except services.BlobMissing as error:
        logger.error("Falta el blob de una canción existente: %s", error)
        return Response(
            {"detail": "El archivo cifrado no está disponible.", "code": "blob_missing"},
            status=status.HTTP_404_NOT_FOUND,
        )
    except services.StorageUnavailable:
        logger.exception("Fallo del almacenamiento al leer una canción")
        return _storage_unavailable()

    response = StreamingHttpResponse(_iter_blob(blob), content_type="application/octet-stream")
    response["Content-Length"] = str(song.size)
    # Bytes cifrados, pero aun así privados: ni proxies ni caché del navegador.
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


class SongBlobView(APIView):
    """
    GET /api/songs/{id}/blob — el audio CIFRADO, en streaming, solo para su dueño.
    Una canción ajena o inexistente responde 404 (no se revela si existe).
    """

    def get(self, request, song_id):
        return serve_encrypted_blob(lambda: services.open_song_blob(request.user, song_id))


class SongDownloadView(APIView):
    """GET /api/songs/{id}/download — descarga original con cuota mensual Free."""

    def get(self, request, song_id):
        return serve_encrypted_blob(lambda: services.open_song_download_blob(request.user, song_id))


def _not_found() -> Response:
    return Response({"detail": "Canción no encontrada.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)


class SongDetailView(WriteThrottleMixin, APIView):
    """
    PATCH  /api/songs/{id} — editar título y/o artista.
    DELETE /api/songs/{id} — eliminar la canción, su blob y liberar la cuota.
    Canciones ajenas: 404 (igual que inexistentes).
    """

    throttle_scope = "vault_writes"

    def patch(self, request, song_id):
        serializer = SongUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            song = services.update_song(request.user, song_id, **serializer.validated_data)
        except services.SongNotFound:
            return _not_found()
        return Response(SongSerializer(song).data)

    def delete(self, request, song_id):
        try:
            services.delete_song(request.user, song_id)
        except services.SongNotFound:
            return _not_found()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SongFavoriteView(WriteThrottleMixin, APIView):
    """
    PUT    /api/songs/{id}/favorite — marcar como favorita (idempotente).
    DELETE /api/songs/{id}/favorite — quitar la marca (idempotente).
    Ambas responden la canción actualizada. Canciones ajenas: 404.
    """

    throttle_scope = "vault_writes"

    def put(self, request, song_id):
        return self._set(request, song_id, favorite=True)

    def delete(self, request, song_id):
        return self._set(request, song_id, favorite=False)

    def _set(self, request, song_id, *, favorite: bool) -> Response:
        try:
            song = services.set_favorite(request.user, song_id, favorite)
        except services.SongNotFound:
            return _not_found()
        return Response(SongSerializer(song).data)

def _stale_key() -> Response:
    error = services.StaleKey()
    return Response({"detail": error.message, "code": error.code}, status=status.HTTP_409_CONFLICT)


class SongCopyrightCheckView(WriteThrottleMixin, APIView):
    """POST /api/songs/{id}/copyright-check: revisa una muestra de una canción propia."""

    parser_classes = [MultiPartParser]
    throttle_scope = "copyright_checks"

    def post(self, request, song_id):
        # Limita el cuerpo antes de que DRF parsee el multipart.
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
        if declared > acrcloud.MAX_SAMPLE_BYTES + MULTIPART_OVERHEAD_BYTES:
            return Response(
                {"detail": "La muestra supera el límite de 2 MB.", "code": "sample_too_large"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        request_data = request.data
        uploaded_sample = request_data.get("sample")
        if getattr(uploaded_sample, "size", 0) > acrcloud.MAX_SAMPLE_BYTES:
            return Response(
                {"detail": "La muestra supera el límite de 2 MB.", "code": "sample_too_large"},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        serializer = CopyrightCheckSerializer(data=request_data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            decision = services.check_song_copyright(
                request.user,
                song_id,
                data["file_iv"],
                data["sample"],
            )
        except services.SongNotFound:
            return _not_found()
        except services.StaleKey:
            return _stale_key()
        except services.SongAlreadyPublic:
            return Response(
                {"detail": "La canción ya está publicada.", "code": "song_already_public"},
                status=status.HTTP_409_CONFLICT,
            )
        except acrcloud.InvalidSample as error:
            return Response(
                {"detail": str(error), "code": "invalid_sample"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except acrcloud.ACRCloudNotConfigured:
            logger.error("ACRCloud no está configurado; se bloqueó una publicación")
            return Response(
                {"detail": "La verificación de derechos no está configurada.", "code": "acrcloud_not_configured"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except acrcloud.ACRCloudUnavailable:
            logger.warning("ACRCloud no está disponible; se bloqueó una publicación")
            return Response(
                {"detail": "No fue posible verificar la canción. Inténtalo de nuevo más tarde.", "code": "copyright_check_unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if decision.status == "match" and decision.match is not None:
            match = decision.match
            return Response({
                "status": "match",
                "match": {
                    "title": match.title,
                    "artist": match.artist,
                    "album": match.album,
                    "score": match.score,
                },
            })
        return Response({"status": "no_match", "match": None})


class SongPublishView(WriteThrottleMixin, APIView):
    """
    PUT /api/songs/{id}/publish — hace pública la canción tras una revisión ACRCloud
    sin coincidencias. Body: {"file_key": "<base64>", "file_iv": "<base64>"}.
    Idempotente; responde la canción actualizada.
    Canciones ajenas: 404. Material ya rotado: 409 `stale_key`.
    Para volverla privada: POST /api/songs/{id}/unpublish (rota la File Key).
    """

    throttle_scope = "publishing"

    def put(self, request, song_id):
        serializer = PublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            song = services.publish_song(request.user, song_id, data["file_key"], file_iv=data.get("file_iv"))
        except services.SongNotFound:
            return _not_found()
        except services.StaleKey:
            return _stale_key()
        except services.CopyrightCheckRequired:
            error = services.CopyrightCheckRequired()
            return Response({"detail": error.message, "code": error.code}, status=status.HTTP_409_CONFLICT)
        return Response(SongSerializer(song).data)


class SongUnpublishView(WriteThrottleMixin, APIView):
    """
    POST /api/songs/{id}/unpublish (multipart) — vuelve privada la canción ROTANDO su
    File Key (ver `services.unpublish_song`): `file` (cifrado nuevo), `file_iv`,
    `wrapped_file_key`, `wrapped_key_iv` y `share_keys` (JSON). Idempotente si ya es
    privada. Errores: 404 ajena, 400 `size_mismatch`, 409 `shares_changed`, 503 almacenamiento.
    """

    throttle_scope = "publishing"

    parser_classes = [MultiPartParser]

    def post(self, request, song_id):
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
        if declared > request.user.active_plan.max_file_size_bytes + MULTIPART_OVERHEAD_BYTES:
            return rejected(services.FileTooLarge("El archivo supera el máximo de tu plan."))

        serializer = UnpublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        upload = data["file"]
        try:
            song = services.unpublish_song(
                request.user,
                song_id,
                upload,
                upload.size,
                services.KeyMaterial(
                    file_iv=data["file_iv"],
                    wrapped_file_key=data["wrapped_file_key"],
                    wrapped_key_iv=data["wrapped_key_iv"],
                ),
                data["share_keys"],
            )
        except services.SongNotFound:
            return _not_found()
        except services.RotationRejected as error:
            return Response({"detail": error.message, "code": error.code}, status=error.http_status)
        except services.StorageUnavailable:
            logger.exception("Fallo del almacenamiento al despublicar una canción")
            return _storage_unavailable()
        return Response(SongSerializer(song).data)


class SongPlaysView(WriteThrottleMixin, APIView):
    """POST /api/songs/{id}/plays — registra una reproducción (la llama el reproductor al empezar a sonar)."""

    throttle_scope = "playback"

    def post(self, request, song_id):
        try:
            entry = services.record_play(request.user, song_id)
        except services.SongNotFound:
            return _not_found()
        entry = services.history_for(request.user).get(pk=entry.pk)
        return Response(HistoryEntrySerializer(entry).data, status=status.HTTP_201_CREATED)


class HistoryView(WriteThrottleMixin, APIView):
    """
    GET    /api/history?distinct=&page=&page_size= — reproducciones propias, la más
           reciente primero; `distinct=1` deja solo la última de cada canción.
    DELETE /api/history — borra todo el historial del usuario.
    """

    throttle_scope = "vault_writes"

    def get(self, request):
        entries = services.history_for(request.user, distinct=request.query_params.get("distinct") in ("1", "true"))
        paginator = SongPagination()
        page = paginator.paginate_queryset(entries, request, view=self)
        return paginator.get_paginated_response(HistoryEntrySerializer(page, many=True).data)

    def delete(self, request):
        services.clear_history(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class StatsView(APIView):
    """
    GET /api/stats?period=7d|30d|all — estadísticas personales (Estadísticas FR-02 a
    FR-05): totales, top de canciones, top de artistas y reproducciones por día.
    """

    def get(self, request):
        period = request.query_params.get("period", "7d")
        try:
            result = stats.listening_stats(request.user, period)
        except stats.PremiumRequired:
            return Response(
                {
                    "detail": "Las estadísticas avanzadas están disponibles únicamente con el plan Premium.",
                    "code": "premium_required",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        except stats.InvalidPeriod:
            return Response(
                {"detail": "`period` debe ser 7d, 30d o all.", "code": "invalid_period"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(ListeningStatsSerializer(result).data)
