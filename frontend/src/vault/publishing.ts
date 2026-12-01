import { ApiError } from '../api/client'
import { listShares } from '../api/sharing'
import { checkSongCopyright, downloadEncryptedSong, publishSong, unpublishSong, type CopyrightMatch, type Song } from '../api/songs'
import { decryptAudio, exportFileKeyForPublishing, rotateFileKey } from '../crypto'

export type PublishStep = 'downloading' | 'decrypting' | 'checking' | 'publishing'

const COPYRIGHT_SAMPLE_SECONDS = 12
const COPYRIGHT_SAMPLE_MAX_BYTES = 2_000_000

export class CopyrightMatchError extends Error {
  readonly match: CopyrightMatch

  constructor(match: CopyrightMatch) {
    super('ACRCloud identificó una posible coincidencia en el catálogo musical.')
    this.name = 'CopyrightMatchError'
    this.match = match
  }
}

/**
 * Extrae el prefijo aproximado de 12 segundos de un MP3 descifrado, respetando
 * el máximo de 2 MB. ACRCloud identifica el audio desde el inicio de la muestra.
 */
export function createCopyrightSample(audio: Blob, durationSeconds: number): Blob {
  const duration = Math.max(1, durationSeconds)
  const ratio = Math.min(1, COPYRIGHT_SAMPLE_SECONDS / duration)
  const estimatedBytes = Math.ceil(audio.size * ratio)
  const sampleBytes = Math.max(1, Math.min(audio.size, estimatedBytes, COPYRIGHT_SAMPLE_MAX_BYTES))
  return audio.slice(0, sampleBytes, 'audio/mpeg')
}

/**
 * Publica una canción propia. Solo al iniciar esta acción se descifra el audio en
 * el navegador y se envía una muestra breve para revisión. La muestra completa
 * nunca se sube ni se almacena en MusicLock.
 */
export async function publishOwnSong(
  song: Song,
  masterKey: CryptoKey,
  { onStep }: { onStep?: (step: PublishStep) => void } = {},
): Promise<Song> {
  if (song.sharedBy || song.publicInfo) throw new Error('Solo se pueden publicar canciones propias.')

  onStep?.('downloading')
  const ciphertext = await downloadEncryptedSong(song.id)
  onStep?.('decrypting')
  const plaintext = await decryptAudio(ciphertext, song, masterKey, 'audio/mpeg')
  const sample = createCopyrightSample(plaintext, song.duration)

  onStep?.('checking')
  const review = await checkSongCopyright(song.id, sample, song.fileIv)
  if (review.status === 'match' && review.match) throw new CopyrightMatchError(review.match)

  onStep?.('publishing')
  const fileKey = await exportFileKeyForPublishing(song, masterKey)
  return publishSong(song.id, fileKey, song.fileIv)
}

/** Paso en curso al despublicar (para mostrar el progreso). */
export type UnpublishStep = 'downloading' | 'encrypting' | 'uploading'

/**
 * Despublica una canción propia ROTANDO su File Key (la que vio el servidor deja de
 * servir): descarga el blob, lo vuelve a cifrar con una llave nueva, la envuelve
 * para cada destinatario actual y lo sube todo de una vez. Si alguien compartió o
 * revocó entretanto (409 `shares_changed`), vuelve a pedir los accesos y reintenta
 * una vez con el mismo blob descargado.
 */
export async function unpublishOwnSong(
  song: Song,
  masterKey: CryptoKey,
  {
    onStep,
    onProgress,
    signal,
  }: { onStep?: (step: UnpublishStep) => void; onProgress?: (fraction: number) => void; signal?: AbortSignal } = {},
): Promise<Song> {
  if (song.sharedBy || song.publicInfo) throw new Error('Solo se pueden despublicar canciones propias.')

  onStep?.('downloading')
  const ciphertext = await downloadEncryptedSong(song.id, signal)

  for (let attempt = 1; ; attempt++) {
    const shares = await listShares(song.id, signal)
    onStep?.('encrypting')
    const recipients = shares.map((share) => ({ username: share.recipient, publicKey: share.recipientPublicKey }))
    const rotated = await rotateFileKey(ciphertext, song, masterKey, recipients)
    onStep?.('uploading')
    try {
      return await unpublishSong(song.id, rotated.encrypted, rotated.shareKeys, { onProgress, signal })
    } catch (error) {
      if (attempt < 2 && error instanceof ApiError && error.code === 'shares_changed') continue
      throw error
    }
  }
}
