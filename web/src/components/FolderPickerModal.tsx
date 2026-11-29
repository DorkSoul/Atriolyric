import { useEffect, useState } from 'react'
import { api } from '../api'
import { errorMessage } from '../errorMessage'
import type { FolderList } from '../types'
import { FolderIcon } from './BrowseIcons'
import { Modal } from './Modal'

interface Props {
  /** Where to start: the path already typed, when it is absolute. */
  startPath: string
  onPick: (path: string) => void
  onClose: () => void
}

/** Browse the folders the server can see and pick one as a library root. */
export function FolderPickerModal({ startPath, onPick, onClose }: Props) {
  const [listing, setListing] = useState<FolderList | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)

  async function open(path: string | undefined, fallBackToTop = false) {
    setLoading(true)
    try {
      setListing(await api.adminListFolders(path))
      setError(null)
    } catch (e) {
      // A typed path that does not exist yet: start from the top instead.
      if (fallBackToTop) return open(undefined)
      setError(errorMessage(e, 'Could not open that folder.'))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    const typed = startPath.trim()
    void open(typed.startsWith('/') ? typed : undefined, typed.startsWith('/'))
    // Loads once, from where the picker was opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const here = listing?.path ?? ''
  const join = (name: string) => (here.endsWith('/') ? here + name : `${here}/${name}`)

  return (
    <Modal title="Choose a folder" onClose={onClose} className="folder-picker" history subtitle={<span className="folder-picker-path">{here || '…'}</span>}>
      <div className="folder-picker-body" aria-busy={loading}>
        {error && <p className="login-error" role="alert">{error}</p>}
        <ul className="folder-picker-list" aria-label="Folders">
          {listing?.parent != null && (
            <li>
              <button type="button" onClick={() => open(listing.parent!)} disabled={loading}>
                <FolderIcon aria-hidden="true" /> ..
                <span className="visually-hidden"> (up one folder)</span>
              </button>
            </li>
          )}
          {listing?.folders.map((name) => (
            <li key={name}>
              <button type="button" onClick={() => open(join(name))} disabled={loading}>
                <FolderIcon aria-hidden="true" /> {name}
              </button>
            </li>
          ))}
        </ul>
        {listing && listing.folders.length === 0 && <p className="folder-picker-note">No folders inside this one.</p>}
        {listing?.truncated && <p className="folder-picker-note">Only the first {listing.folders.length} folders are shown.</p>}
        <div className="confirm-dialog-actions">
          <button type="button" onClick={onClose}>Cancel</button>
          <button
            type="button"
            className="confirm-dialog-primary"
            disabled={!listing || loading}
            onClick={() => {
              onPick(here)
              onClose()
            }}
          >
            Use this folder
          </button>
        </div>
      </div>
    </Modal>
  )
}
