import { useState, type ReactNode } from 'react'

import type { Plan } from '../api/auth'
import { ApiError } from '../api/client'
import { setFavorite, type Song } from '../api/songs'
import { useAuth } from '../auth/session'
import { AddToPlaylistModal } from '../playlists/AddToPlaylistModal'
import { ShareSongModal } from '../sharing/ShareSongModal'
import { usePlayer } from '../player/playerContext'
import { DeleteSongModal } from './DeleteSongModal'
import { downloadOriginalSong } from './downloadSong'
import { EditSongModal } from './EditSongModal'
import { PublishSongModal } from './PublishSongModal'

import type { RowActions } from './SongTable'

export interface Notice {
  tone: 'error' | 'info'
  text: string
}

/** Aviso de cuota agotada (BR-12) con el límite que define el plan, no un valor fijo. */
export function downloadLimitMessage(plan: Plan): string {
  const limit = plan.maxMonthlyDownloads
  return limit == null
    ? `Alcanzaste el límite de descargas originales del plan ${plan.name} este mes.`
    : `Alcanzaste las ${limit} descargas originales que permite el plan ${plan.name} este mes. Podrás volver a descargar el próximo mes.`
}

/**
 * Acciones de las filas de canciones (descargar, añadir a playlist, compartir, editar, eliminar, favorito),
 * compartidas por "Mis Archivos" y "Favoritos".
 *
 * - `onSongChanged`: aplicar un cambio a la lista visible sin recargarla (favorito optimista).
 * - `onReload`: recargar la lista (tras editar, eliminar o confirmar un favorito, si la página lo necesita).
 * - `reloadOnFavorite`: en "Favoritos", desmarcar debe hacer desaparecer la fila.
 * - `onPlaylistsChanged`: se llama al cerrar "Añadir a playlist" (el detalle de una playlist se recarga).
 */
export function useSongActions({
  onSongChanged,
  onReload,
  reloadOnFavorite = false,
  onPlaylistsChanged,
}: {
  onSongChanged: (song: Song) => void
  onReload: () => void
  reloadOnFavorite?: boolean
  onPlaylistsChanged?: () => void
}): {
  actions: Omit<Required<RowActions>, 'comments' | 'toggleFollow'>  
  downloadingId: string | null
  favoritePending: ReadonlySet<string>
  notice: Notice | null
  setNotice: (notice: Notice | null) => void
  modals: ReactNode
} {
  const { session, refreshUser } = useAuth()
  const player = usePlayer()
  const [editing, setEditing] = useState<Song | null>(null)
  const [deleting, setDeleting] = useState<Song | null>(null)
  const [addingToPlaylist, setAddingToPlaylist] = useState<Song | null>(null)
  const [sharing, setSharing] = useState<Song | null>(null)
  const [publishing, setPublishing] = useState<Song | null>(null)  
  const [downloadingId, setDownloadingId] = useState<string | null>(null)
  const [favoritePending, setFavoritePending] = useState<ReadonlySet<string>>(new Set())
  const [notice, setNotice] = useState<Notice | null>(null)

  function markPending(id: string, pending: boolean) {
    setFavoritePending((current) => {
      const next = new Set(current)
      if (pending) next.add(id)
      else next.delete(id)
      return next
    })
  }

  const actions: Omit<Required<RowActions>, 'comments' | 'toggleFollow'> = {
    async download(song) {
      if (session.status !== 'ready') return
      setDownloadingId(song.id)
      setNotice(null)
      try {
        await downloadOriginalSong(song, session.masterKey)
        // Actualiza el contador de cuota en el contexto; un fallo de /me no debe
        // convertir una descarga que ya terminó en un aviso de error.
        void refreshUser().catch(() => undefined)
      } catch (error) {
        setNotice({
          tone: 'error',
          text:
            error instanceof ApiError && error.code === 'download_limit_reached'
              ? downloadLimitMessage(session.user.plan)
              : `No se pudo descargar “${song.title}”.`,
        })
      } finally {
        setDownloadingId(null)
      }
    },
    addToPlaylist: setAddingToPlaylist,
    share: setSharing,
    publish: setPublishing,    
    edit: setEditing,
    remove: setDeleting,
    async toggleFavorite(song) {
      const wanted = !song.isFavorite
      // Optimista: el corazón cambia al instante y se revierte si la API falla.
      onSongChanged({ ...song, isFavorite: wanted })
      markPending(song.id, true)
      try {
        const saved = await setFavorite(song.id, wanted)
        onSongChanged(saved)
        player.updateSong(saved)
        if (reloadOnFavorite) onReload()
      } catch {
        onSongChanged(song)
        setNotice({
          tone: 'error',
          text: wanted ? `No se pudo añadir “${song.title}” a favoritos.` : `No se pudo quitar “${song.title}” de favoritos.`,
        })
      } finally {
        markPending(song.id, false)
      }
    },
  }

  const modals = (
    <>
      {addingToPlaylist && (
        <AddToPlaylistModal
          song={addingToPlaylist}
          onClose={() => {
            setAddingToPlaylist(null)
            onPlaylistsChanged?.()
          }}
        />
      )}

      {sharing && <ShareSongModal song={sharing} onClose={() => setSharing(null)} />}
      {publishing && (
        <PublishSongModal
          song={publishing}
          onClose={() => setPublishing(null)}
          onChanged={(song) => {
            onSongChanged(song)
            player.updateSong(song)
            setNotice({
              tone: 'info',
              text: song.visibility === 'public' ? `“${song.title}” ahora es pública.` : `“${song.title}” volvió a ser privada.`,
            })
          }}
        />
      )}
      {editing && (
        <EditSongModal
          song={editing}
          onClose={() => setEditing(null)}
          onSaved={(song) => {
            player.updateSong(song)
            setNotice({ tone: 'info', text: `Se guardaron los cambios de “${song.title}”.` })
            onReload()
          }}
        />
      )}

      {deleting && (
        <DeleteSongModal
          song={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={(song) => {
            player.forget(song.id)
            setNotice({ tone: 'info', text: `“${song.title}” se eliminó y se liberó su espacio.` })
            onReload()
            void refreshUser()
          }}
        />
      )}
    </>
  )

  return { actions, downloadingId, favoritePending, notice, setNotice, modals }
}
