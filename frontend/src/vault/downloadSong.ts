/**
 * Descarga del MP3 original (Audio FR-05): se baja el cifrado, se descifra en
 * memoria y se entrega al navegador como un archivo .mp3. El servidor nunca ve
 * el archivo en claro.
 */

import { downloadSharedEncryptedSong, downloadSharedEncryptedSongOriginal } from '../api/sharing'
import { downloadEncryptedSong, downloadEncryptedSongOriginal, type Song } from '../api/songs'
import { getPrivateKey } from '../sharing/privateKey'
import { downloadCommunityEncryptedSong, downloadCommunityEncryptedSongOriginal } from '../api/community'
import { decryptAudio, decryptPublicAudio, decryptSharedAudio } from '../crypto'

/** "AC/DC: Live?" → "AC-DC- Live-" (caracteres no válidos en nombres de archivo de Windows/macOS/Linux). */
export function safeFileName(title: string): string {
  // Los caracteres de control se eliminan a propósito: no son válidos en nombres de archivo.
  // eslint-disable-next-line no-control-regex
  const cleaned = title.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '-').replace(/\s+/g, ' ').trim().slice(0, 120)
  return `${cleaned || 'cancion'}.mp3`
}

/**
 * Descifra la canción y devuelve el MP3 original (sin guardarlo). Propia: File
 * Key envuelta con mi Master Key. Compartida conmigo (`sharedBy`): File Key
 * envuelta con mi clave pública, que abre mi privada (a su vez envuelta con mi
 * Master Key). En ambos casos se descifra el MISMO blob del propietario.
 * Si es publica, lee la llave que viene con la cancion(no en el blob).
 */
export async function decryptSongToBlob(song: Song, masterKey: CryptoKey, signal?: AbortSignal): Promise<Blob> {
  if (song.sharedBy) {
    const [encrypted, privateKey] = await Promise.all([downloadSharedEncryptedSong(song.id, signal), getPrivateKey(masterKey)])
    return decryptSharedAudio(encrypted, { fileIv: song.fileIv, sharedFileKey: song.sharedBy.sharedFileKey }, privateKey)
  }
  if (song.publicInfo) {
    // Pública: la File Key viene en claro en la propia canción; no hace falta ninguna clave del usuario.
    const encrypted = await downloadCommunityEncryptedSong(song.id, signal)
    return decryptPublicAudio(encrypted, { fileIv: song.fileIv, publicFileKey: song.publicInfo.publicFileKey })
  }
  const encrypted = await downloadEncryptedSong(song.id, signal)
  return decryptAudio(encrypted, song, masterKey)
}

/** Variante para una descarga explícita: usa los endpoints `/download`, que consumen el cupo del plan (BR-12). */
async function decryptOriginalForDownload(song: Song, masterKey: CryptoKey): Promise<Blob> {
  if (song.sharedBy) {
    const [encrypted, privateKey] = await Promise.all([
      downloadSharedEncryptedSongOriginal(song.id),
      getPrivateKey(masterKey),
    ])
    return decryptSharedAudio(encrypted, { fileIv: song.fileIv, sharedFileKey: song.sharedBy.sharedFileKey }, privateKey)
  }
  if (song.publicInfo) {
    const encrypted = await downloadCommunityEncryptedSongOriginal(song.id)
    return decryptPublicAudio(encrypted, { fileIv: song.fileIv, publicFileKey: song.publicInfo.publicFileKey })
  }
  const encrypted = await downloadEncryptedSongOriginal(song.id)
  return decryptAudio(encrypted, song, masterKey)
}

/** Descifra y dispara la descarga del archivo original en el navegador. */
export async function downloadOriginalSong(song: Song, masterKey: CryptoKey): Promise<void> {
  const mp3 = await decryptOriginalForDownload(song, masterKey)
  const url = URL.createObjectURL(mp3)
  try {
    const link = document.createElement('a')
    link.href = url
    link.download = safeFileName(song.title)
    link.rel = 'noopener'
    document.body.append(link)
    link.click()
    link.remove()
  } finally {
    // Se libera en el siguiente ciclo: el navegador ya inició la descarga.
    setTimeout(() => URL.revokeObjectURL(url), 0)
  }
}
