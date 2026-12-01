"""
Casos de uso de la bóveda (capa de aplicación).

El servidor recibe audio YA CIFRADO: no puede comprobar que sea un MP3 (eso lo
valida el navegador antes de cifrar). Lo que sí garantiza es la cuota y el
tamaño máximo por archivo del plan (BR-09, BR-10), y que la base de datos y el
almacenamiento de blobs queden consistentes entre sí.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from django.utils import timezone

from accounts.models import User

from .models import (
    Favorite,
    ListeningHistory,
    OriginalDownload,
    Song,
    Visibility,
    CopyrightReviewStatus,
    build_storage_key,
    rotated_storage_key,
)
from . import acrcloud
from .signals import schedule_blob_deletion
from .storage import get_blob_storage

# AES-GCM añade 16 bytes de tag: un cifrado más pequeño que esto no puede contener audio.
GCM_TAG_BYTES = 16


class UploadRejected(Exception):
    """La subida no cumple una regla de negocio. `code` lo usa el frontend para el mensaje."""

    code = "upload_rejected"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class FileTooLarge(UploadRejected):
    code = "file_too_large"


class QuotaExceeded(UploadRejected):
    code = "quota_exceeded"


class EmptyFile(UploadRejected):
    code = "empty_file"


class StorageUnavailable(Exception):
    """El almacenamiento de blobs (MinIO) falló. No es culpa del usuario: se puede reintentar."""


@dataclass(frozen=True)
class SongMetadata:
    title: str
    artist: str
    duration: int
    file_iv: str
    wrapped_file_key: str
    wrapped_key_iv: str


MAX_QUERY_LENGTH = 100


def own_songs(user: User) -> QuerySet[Song]:
    """
    Canciones del usuario anotadas con `is_favorite` y `favorited_at` (fecha en
    que la marcó, o None). Es la base de todas las consultas de la API.
    """
    marks = Favorite.objects.filter(user=user, song=OuterRef("pk"))
    return Song.objects.filter(owner=user).annotate(
        is_favorite=Exists(marks),
        favorited_at=Subquery(marks.values("created_at")[:1]),
    )


def songs_for(user: User, query: str = "", favorites_only: bool = False):
    """
    Canciones del usuario filtradas por título o artista. Normalmente las más
    recientes primero; con `favorites_only`, solo las favoritas, ordenadas por
    la fecha en que se marcaron (la más reciente primero).
    """
    songs = own_songs(user)
    query = query.strip()[:MAX_QUERY_LENGTH]
    if query:
        songs = songs.filter(Q(title__icontains=query) | Q(artist__icontains=query))
    if favorites_only:
        return songs.filter(is_favorite=True).order_by("-favorited_at", "-id")
    return songs.order_by("-creation_date", "-id")


def check_upload_allowed(user: User, size: int) -> None:
    """Reglas de tamaño y cuota. Se llama antes de leer el cuerpo y otra vez dentro de la transacción."""
    plan = user.active_plan
    if size <= GCM_TAG_BYTES:
        raise EmptyFile("El archivo está vacío.")
    if size > plan.max_file_size_bytes:
        raise FileTooLarge(f"El archivo supera el máximo de tu plan ({plan.max_file_size_bytes} bytes por archivo).")
    if size > user.storage_available:
        raise QuotaExceeded("No tienes espacio suficiente en tu plan para este archivo.")


def upload_song(user: User, data: BinaryIO, size: int, metadata: SongMetadata) -> Song:
    """
    Guarda el blob cifrado y su registro de forma atómica:
    - La fila del usuario se bloquea (SELECT … FOR UPDATE) para que dos subidas
      simultáneas no superen la cuota entre ambas.
    - Si falla el almacenamiento, no se crea nada en la base de datos.
    - Si falla la base de datos después de guardar el blob, el blob se borra.
    """
    storage = get_blob_storage()

    with transaction.atomic():
        locked_user = User.objects.select_for_update().select_related("active_plan").get(pk=user.pk)
        check_upload_allowed(locked_user, size)

        song = Song(owner=locked_user, size=size, **metadata.__dict__)
        song.storage_key = build_storage_key(locked_user.pk, song.uuid)

        try:
            storage.put(song.storage_key, data, size)
        except Exception as exc:
            raise StorageUnavailable(str(exc)) from exc
        try:
            song.save()
            User.objects.filter(pk=locked_user.pk).update(used_storage=F("used_storage") + size)
        except BaseException:
            storage.delete(song.storage_key)
            raise

    return song


# --- Descarga del blob cifrado (reproducción / descarga, días 7–8) ------------------


class SongNotFound(Exception):
    """No existe, o no es del usuario: ambos casos se responden igual (no revelar canciones ajenas)."""


class BlobMissing(Exception):
    """La fila existe pero el blob no está en el almacenamiento (inconsistencia que hay que investigar)."""


class DownloadLimitReached(Exception):
    """El usuario agotó las descargas originales permitidas en el mes calendario.

    Lleva el límite y el plan para que el mensaje salga de `Plan` y no de valores fijos.
    """

    def __init__(self, *, limit: int, plan_name: str):
        super().__init__(f"{plan_name}: {limit} descargas por mes")
        self.limit = limit
        self.plan_name = plan_name


def _current_month_window(at=None):
    """Inicio y fin exclusivos del mes actual en la zona horaria del proyecto."""
    local_now = timezone.localtime(at or timezone.now())
    start_naive = datetime(local_now.year, local_now.month, 1)
    if local_now.month == 12:
        end_naive = datetime(local_now.year + 1, 1, 1)
    else:
        end_naive = datetime(local_now.year, local_now.month + 1, 1)
    current_tz = timezone.get_current_timezone()
    return timezone.make_aware(start_naive, current_tz), timezone.make_aware(end_naive, current_tz)


def monthly_download_count(user: User, *, at=None) -> int:
    """Cantidad de descargas originales registradas en el mes calendario local."""
    start, end = _current_month_window(at)
    return OriginalDownload.objects.filter(
        user_id=user.pk,
        downloaded_at__gte=start,
        downloaded_at__lt=end,
    ).count()


@transaction.atomic
def consume_download_allowance(user: User) -> None:
    """Registra una descarga válida respetando el límite del plan.

    Se bloquea la fila del usuario para que dos descargas simultáneas no puedan
    consumir el último cupo al mismo tiempo (PostgreSQL, entorno de producción).
    Premium usa límite `None`, que significa descargas ilimitadas.
    """
    locked_user = User.objects.select_for_update().select_related("active_plan").get(pk=user.pk)
    limit = locked_user.active_plan.max_monthly_downloads
    used = monthly_download_count(locked_user)
    if limit is not None and used >= limit:
        raise DownloadLimitReached(limit=limit, plan_name=locked_user.active_plan.name)
    OriginalDownload.objects.create(user=locked_user)


def get_own_song(user: User, song_id) -> Song:
    song = own_songs(user).filter(uuid=song_id).first()
    if song is None:
        raise SongNotFound
    return song


def open_song_blob(user: User, song_id) -> tuple[Song, BinaryIO]:
    """
    Proxy de acceso (patrón Proxy, PlanMVP §3.1): valida que la canción sea del
    usuario antes de abrir el blob. Devuelve el blob CIFRADO; el servidor nunca
    descifra nada. (El acceso de un destinatario lo valida `sharing`, día 18.)
    """
    song = get_own_song(user, song_id)
    return song, open_blob(song)


def open_download(user: User, song: Song) -> BinaryIO:
    """
    Descarga original (BR-12) de una canción cuyo acceso YA se validó: abre el blob
    y solo entonces consume el cupo de `user` (un blob ausente no gasta descarga).
    La usan las tres rutas de descarga: propia, compartida y pública.
    """
    blob = open_blob(song)
    try:
        consume_download_allowance(user)
    except DownloadLimitReached:
        blob.close()
        raise
    return blob


def open_song_download_blob(user: User, song_id) -> tuple[Song, BinaryIO]:
    """Abre el blob propio y consume una descarga original, no una reproducción."""
    song = get_own_song(user, song_id)
    return song, open_download(user, song)


def open_blob(song: Song) -> BinaryIO:
    """
    Abre el blob CIFRADO de una canción cuyo acceso YA se validó (lo usan los
    proxies de `vault` y de `sharing`). Nunca llamarlo sin comprobar el acceso.
    """
    from .storage import BlobNotFound

    try:
        return get_blob_storage().open(song.storage_key)
    except BlobNotFound as exc:
        raise BlobMissing(song.storage_key) from exc
    except Exception as exc:
        raise StorageUnavailable(str(exc)) from exc


# --- Edición y eliminación (día 8) ----------------------------------------------------


def update_song(user: User, song_id, *, title: str | None = None, artist: str | None = None) -> Song:
    """Solo se editan metadatos en claro (D10); el audio y sus claves no cambian."""
    song = get_own_song(user, song_id)
    fields = []
    if title is not None:
        song.title = title
        fields.append("title")
    if artist is not None:
        song.artist = artist
        fields.append("artist")
    if fields:
        song.save(update_fields=fields)
    return song


def delete_song(user: User, song_id) -> None:
    """
    Borra la canción y libera su espacio en la cuota, de forma atómica. El blob
    se borra al confirmar la transacción (ver `vault/signals.py`).
    """
    from django.db.models.functions import Greatest

    with transaction.atomic():
        User.objects.select_for_update().filter(pk=user.pk).first()  # serializa con subidas simultáneas
        song = get_own_song(user, song_id)
        size = song.size
        song.delete()
        User.objects.filter(pk=user.pk).update(used_storage=Greatest(F("used_storage") - size, 0))


# --- Favoritos (día 11, MVP+) ---------------------------------------------------------


def set_favorite(user: User, song_id, favorite: bool) -> Song:
    """
    Marca o desmarca una canción propia como favorita. Es idempotente: marcar
    dos veces deja una sola marca y desmarcar algo no marcado no falla.
    Devuelve la canción con `is_favorite` / `favorited_at` actualizados.
    """
    song = get_own_song(user, song_id)
    if favorite:
        try:
            with transaction.atomic():
                Favorite.objects.get_or_create(user=user, song=song)
        except IntegrityError:
            pass  # otra petición simultánea la creó primero: el resultado es el mismo
    else:
        Favorite.objects.filter(user=user, song=song).delete()
    return get_own_song(user, song_id)


# --- Historial de reproducción (día 12, MVP+) -------------------------------------------


def record_play(user: User, song_id) -> ListeningHistory:
    """Registra que el usuario empezó a escuchar una canción propia (Estadísticas FR-01)."""
    song = get_own_song(user, song_id)
    return ListeningHistory.objects.create(user=user, song=song)


def history_for(user: User, distinct: bool = False) -> QuerySet[ListeningHistory]:
    """
    Reproducciones del usuario, la más reciente primero. Con `distinct`, solo la
    última reproducción de cada canción ("Reproducido recientemente" sin repetidos).
    Cada entrada lleva `song_is_favorite` / `song_favorited_at` para el corazón.
    """
    entries = ListeningHistory.objects.filter(user=user).select_related("song")
    if distinct:
        latest = (
            ListeningHistory.objects.filter(user=user, song=OuterRef("song"))
            .order_by("-played_at", "-id")
            .values("id")[:1]
        )
        entries = entries.filter(id=Subquery(latest))
    marks = Favorite.objects.filter(user=user, song=OuterRef("song"))
    return entries.annotate(
        song_is_favorite=Exists(marks),
        song_favorited_at=Subquery(marks.values("created_at")[:1]),
    ).order_by("-played_at", "-id")


def clear_history(user: User) -> int:
    """Borra todo el historial del usuario. Devuelve cuántas reproducciones se eliminaron."""
    deleted, _ = ListeningHistory.objects.filter(user=user).delete()
    return deleted
# --- Publicar y despublicar (D11, opción A) ---------------------------------------------


class StaleKey(Exception):
    """
    El navegador usó el material de una File Key que ya se rotó (p. ej. otra pestaña
    con la lista sin recargar). Lo usan publicar y compartir: si no se rechazara, la
    llave enviada no abriría el blob actual.
    """

    code = "stale_key"
    message = "La canción cambió desde que la cargaste. Recarga la lista e inténtalo de nuevo."


def check_fresh_key(song: Song, file_iv: str | None) -> None:
    """`file_iv` identifica la File Key con la que trabajó el navegador (cambia al rotarla)."""
    if file_iv is not None and file_iv != song.file_iv:
        raise StaleKey


class SongAlreadyPublic(Exception):
    code = "song_already_public"
    message = "La canción ya está publicada."


class CopyrightCheckRequired(Exception):
    code = "copyright_check_required"
    message = "Debes verificar la canción con ACRCloud antes de publicarla."


@dataclass(frozen=True)
class CopyrightDecision:
    status: str
    match: acrcloud.ACRCloudMatch | None = None


def check_song_copyright(user: User, song_id, file_iv: str, sample_file) -> CopyrightDecision:
    """Revisa una muestra temporal y liga el resultado al IV de la versión actual."""
    song = Song.objects.filter(owner=user, uuid=song_id).first()
    if song is None:
        raise SongNotFound
    if song.visibility != Visibility.PRIVATE:
        raise SongAlreadyPublic
    check_fresh_key(song, file_iv)

    # Una canción no cambia de bytes sin rotar su IV. Reutilizar una revisión válida
    # evita llamadas repetidas/costos a ACRCloud para la misma versión.
    if song.copyright_checked_file_iv == song.file_iv:
        if song.copyright_review_status == CopyrightReviewStatus.NO_MATCH:
            return CopyrightDecision(CopyrightReviewStatus.NO_MATCH)
        if song.copyright_review_status == CopyrightReviewStatus.MATCH:
            return CopyrightDecision(
                CopyrightReviewStatus.MATCH,
                acrcloud.ACRCloudMatch(
                    title=song.copyright_match_title,
                    artist=song.copyright_match_artist,
                    album="",
                    score=None,
                ),
            )

    sample_file.seek(0)
    sample = sample_file.read(acrcloud.MAX_SAMPLE_BYTES + 1)
    if len(sample) > acrcloud.MAX_SAMPLE_BYTES:
        raise acrcloud.InvalidSample("La muestra supera el límite de 2 MB.")
    match = acrcloud.identify_audio(sample)

    # No mantenemos una transacción abierta durante la llamada externa. Al volver,
    # bloqueamos la fila y verificamos que el audio no haya cambiado mientras se
    # consultaba ACRCloud.
    with transaction.atomic():
        locked = Song.objects.select_for_update().filter(owner=user, uuid=song_id).first()
        if locked is None:
            raise SongNotFound
        if locked.visibility != Visibility.PRIVATE:
            raise SongAlreadyPublic
        check_fresh_key(locked, file_iv)
        locked.copyright_checked_file_iv = locked.file_iv
        locked.copyright_checked_at = timezone.now()
        if match is None:
            locked.copyright_review_status = CopyrightReviewStatus.NO_MATCH
            locked.copyright_match_title = ""
            locked.copyright_match_artist = ""
            decision = CopyrightDecision(CopyrightReviewStatus.NO_MATCH)
        else:
            locked.copyright_review_status = CopyrightReviewStatus.MATCH
            locked.copyright_match_title = match.title
            locked.copyright_match_artist = match.artist
            decision = CopyrightDecision(CopyrightReviewStatus.MATCH, match)
        locked.save(update_fields=[
            "copyright_review_status", "copyright_checked_file_iv", "copyright_checked_at",
            "copyright_match_title", "copyright_match_artist",
        ])
    return decision


def publish_song(user: User, song_id, public_file_key: str, file_iv: str | None = None) -> Song:
    """
    Hace pública una canción propia. El navegador del dueño desenvuelve la File Key
    y la envía en claro; el servidor la guarda para que cualquier usuario pueda
    descifrar el blob (que no cambia). Es idempotente: si ya es pública, no cambia
    nada (ni la llave ni la fecha). Con `file_iv`, rechaza (`StaleKey`) una llave
    sacada de material ya rotado.

    Las filas de `sharing` se conservan: pasan a ser redundantes mientras sea
    pública, y al despublicarla se vuelven a envolver con la File Key nueva.
    """
    with transaction.atomic():
        song = Song.objects.select_for_update().filter(owner=user, uuid=song_id).first()
        if song is None:
            raise SongNotFound
        if song.visibility != Visibility.PUBLIC:
            check_fresh_key(song, file_iv)
            if (
                song.copyright_review_status != CopyrightReviewStatus.NO_MATCH
                or song.copyright_checked_file_iv != song.file_iv
            ):
                raise CopyrightCheckRequired
            song.visibility = Visibility.PUBLIC
            song.public_file_key = public_file_key
            song.published_at = timezone.now()
            song.save(update_fields=["visibility", "public_file_key", "published_at"])
    return get_own_song(user, song_id)


class RotationRejected(Exception):
    """El material de la rotación no corresponde al estado actual. `code` y `http_status` los usa la vista."""

    code = "rotation_rejected"
    http_status = 400

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class SizeMismatch(RotationRejected):
    code = "size_mismatch"


class SharesChanged(RotationRejected):
    code = "shares_changed"
    http_status = 409


@dataclass(frozen=True)
class KeyMaterial:
    """Material nuevo de una canción tras rotar su File Key (todo envuelto o público)."""

    file_iv: str
    wrapped_file_key: str
    wrapped_key_iv: str


def unpublish_song(
    user: User, song_id, data: BinaryIO, size: int, material: KeyMaterial, share_keys: dict[str, str]
) -> Song:
    """
    Vuelve privada una canción propia ROTANDO su File Key: la llave que el servidor
    vio al publicar (`public_file_key`) deja de abrir cualquier blob guardado.

    El navegador del dueño descifra el blob, lo vuelve a cifrar con una File Key
    nueva y la envuelve con su Master Key y con la clave pública de cada
    destinatario de `sharing`. Aquí, de forma atómica:
    - Se bloquea la fila de la canción (las comparticiones también la bloquean,
      así que nadie comparte ni revoca a mitad de la rotación).
    - El cifrado nuevo debe medir lo mismo que el viejo (mismo audio con AES-GCM):
      la cuota no cambia y no se cuela otro archivo.
    - `share_keys` debe traer exactamente los destinatarios actuales; si alguien
      compartió o revocó entretanto → `SharesChanged` (409) y el navegador reintenta.
    - Blob nuevo antes que la fila (con otro nombre); el viejo se borra al confirmar.

    Idempotente: si ya es privada no cambia nada. Lo que alguien ya descargó con
    la llave pública no se puede recuperar.
    """
    storage = get_blob_storage()

    with transaction.atomic():
        song = Song.objects.select_for_update().filter(owner=user, uuid=song_id).first()
        if song is None:
            raise SongNotFound
        if song.visibility == Visibility.PRIVATE:
            return get_own_song(user, song_id)
        if size != song.size:
            raise SizeMismatch("El archivo cifrado de nuevo no corresponde a esta canción.")

        shares = list(song.shares.select_related("recipient"))
        if set(share_keys) != {share.recipient.username for share in shares}:
            raise SharesChanged("Los accesos de la canción cambiaron mientras se despublicaba. Inténtalo de nuevo.")

        old_key = song.storage_key
        song.storage_key = rotated_storage_key(user.pk, song.uuid)
        try:
            storage.put(song.storage_key, data, size)
        except Exception as exc:
            raise StorageUnavailable(str(exc)) from exc
        try:
            song.file_iv = material.file_iv
            song.wrapped_file_key = material.wrapped_file_key
            song.wrapped_key_iv = material.wrapped_key_iv
            song.visibility = Visibility.PRIVATE
            song.public_file_key = ""
            song.published_at = None
            song.copyright_review_status = CopyrightReviewStatus.UNCHECKED
            song.copyright_checked_file_iv = ""
            song.copyright_checked_at = None
            song.copyright_match_title = ""
            song.copyright_match_artist = ""
            song.save(
                update_fields=[
                    "storage_key", "file_iv", "wrapped_file_key", "wrapped_key_iv",
                    "visibility", "public_file_key", "published_at",
                    "copyright_review_status", "copyright_checked_file_iv", "copyright_checked_at",
                    "copyright_match_title", "copyright_match_artist",
                ]
            )
            for share in shares:
                share.wrapped_file_key = share_keys[share.recipient.username]
                share.save(update_fields=["wrapped_file_key"])
        except BaseException:
            storage.delete(song.storage_key)
            raise
        schedule_blob_deletion(old_key)

    return get_own_song(user, song_id)
