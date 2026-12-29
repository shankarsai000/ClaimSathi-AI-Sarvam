/**
 * Offline Store-and-Forward Capture Queue (IndexedDB + WebCrypto SHA-256 + Resumable Chunks) [S3.11][G-20].
 *
 * Persists captured frames immediately inside IndexedDB (`claimsathi_offline_capture_v1`) so
 * dead-zone cellular loss or tab reloads never drop claim evidence. On reconnect (`online` event),
 * drains pending frames in strict shot order (`wide_with_plate` -> `damaged_side` -> `close_up`),
 * linking close-ups to the uploaded parent `wide_with_plate` evidence_id via resumable
 * chunked upload endpoints (`init` -> `HEAD` offset check -> `PATCH` chunks -> `complete`).
 */

import { api } from '../api'

export type ShotRole = 'wide_with_plate' | 'damaged_side' | 'close_up'

export interface OfflineCaptureFrame {
  id: string
  claimId: string
  captureSessionId?: string | null
  shotRole: ShotRole
  parentWideEvidenceId?: string | null
  captureSource: 'live_camera' | 'gallery_upload'
  filename: string
  contentType: string
  blob: Blob
  sizeBytes: number
  clientSha256: string
  capturedAtClient: string
  clientGeoLat?: number | null
  clientGeoLon?: number | null
  status: 'pending' | 'uploading' | 'uploaded' | 'failed'
  uploadId?: string | null
  uploadedOffset: number
  serverEvidenceId?: string | null
  delayedUpload?: boolean
  uploadDelaySeconds?: number | null
  fastTrackEligible?: boolean
  lastError?: string | null
}

const DB_NAME = 'claimsathi_offline_capture_v1'
const DB_VERSION = 1
const STORE_NAME = 'capture_frames'

const SHOT_ORDER: Record<ShotRole, number> = {
  wide_with_plate: 0,
  damaged_side: 1,
  close_up: 2,
}

export async function computeSha256Hex(blob: Blob): Promise<string> {
  const buf = await blob.arrayBuffer()
  const digest = await crypto.subtle.digest('SHA-256', buf)
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('')
}

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION)
    req.onupgradeneeded = () => {
      const db = req.result
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        const store = db.createObjectStore(STORE_NAME, { keyPath: 'id' })
        store.createIndex('claimId', 'claimId', { unique: false })
        store.createIndex('status', 'status', { unique: false })
      }
    }
    req.onsuccess = () => resolve(req.result)
    req.onerror = () => reject(req.error || new Error('Failed to open IndexedDB capture queue'))
  })
}

export async function enqueueOfflineFrame(
  input: Omit<
    OfflineCaptureFrame,
    'id' | 'status' | 'uploadedOffset' | 'sizeBytes' | 'clientSha256' | 'capturedAtClient'
  > & {
    clientSha256?: string
    capturedAtClient?: string
  },
): Promise<OfflineCaptureFrame> {
  const clientSha256 = input.clientSha256 || (await computeSha256Hex(input.blob))
  const capturedAtClient = input.capturedAtClient || new Date().toISOString()
  const frame: OfflineCaptureFrame = {
    id: `OFF-${Date.now()}-${Math.random().toString(36).slice(2, 8).toUpperCase()}`,
    claimId: input.claimId,
    captureSessionId: input.captureSessionId ?? null,
    shotRole: input.shotRole,
    parentWideEvidenceId: input.parentWideEvidenceId ?? null,
    captureSource: input.captureSource,
    filename: input.filename,
    contentType: input.contentType || input.blob.type || 'image/jpeg',
    blob: input.blob,
    sizeBytes: input.blob.size,
    clientSha256,
    capturedAtClient,
    clientGeoLat: input.clientGeoLat ?? null,
    clientGeoLon: input.clientGeoLon ?? null,
    status: 'pending',
    uploadId: null,
    uploadedOffset: 0,
    serverEvidenceId: null,
    lastError: null,
  }
  const db = await openDb()
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readwrite')
    tx.objectStore(STORE_NAME).put(frame)
    tx.oncomplete = () => resolve()
    tx.onerror = () => reject(tx.error || new Error('IndexedDB put failed'))
  })
  db.close()
  return frame
}

export async function listOfflineFrames(claimId?: string): Promise<OfflineCaptureFrame[]> {
  const db = await openDb()
  const all = await new Promise<OfflineCaptureFrame[]>((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readonly')
    const store = tx.objectStore(STORE_NAME)
    const req = claimId ? store.index('claimId').getAll(claimId) : store.getAll()
    req.onsuccess = () => resolve((req.result as OfflineCaptureFrame[]) || [])
    req.onerror = () => reject(req.error || new Error('IndexedDB read failed'))
  })
  db.close()
  return all.sort((a, b) => {
    const roleDiff = (SHOT_ORDER[a.shotRole] ?? 9) - (SHOT_ORDER[b.shotRole] ?? 9)
    if (roleDiff !== 0) return roleDiff
    return a.capturedAtClient.localeCompare(b.capturedAtClient)
  })
}

export async function updateOfflineFrame(
  id: string,
  patch: Partial<OfflineCaptureFrame>,
): Promise<OfflineCaptureFrame | null> {
  const db = await openDb()
  const updated = await new Promise<OfflineCaptureFrame | null>((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readwrite')
    const store = tx.objectStore(STORE_NAME)
    const getReq = store.get(id)
    getReq.onsuccess = () => {
      const existing = getReq.result as OfflineCaptureFrame | undefined
      if (!existing) {
        resolve(null)
        return
      }
      const next = { ...existing, ...patch }
      store.put(next)
      tx.oncomplete = () => resolve(next)
    }
    getReq.onerror = () => reject(getReq.error || new Error('IndexedDB get failed'))
    tx.onerror = () => reject(tx.error || new Error('IndexedDB update failed'))
  })
  db.close()
  return updated
}

export async function removeOfflineFrame(id: string): Promise<void> {
  const db = await openDb()
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readwrite')
    tx.objectStore(STORE_NAME).delete(id)
    tx.oncomplete = () => resolve()
    tx.onerror = () => reject(tx.error || new Error('IndexedDB delete failed'))
  })
  db.close()
}

export interface DrainSummary {
  uploaded: number
  failed: number
  pendingRemaining: number
  frames: OfflineCaptureFrame[]
}

let activeDrainPromise: Promise<DrainSummary> | null = null

export async function drainOfflineQueue(opts?: {
  claimId?: string
  chunkSizeBytes?: number
  onUpdate?: (frames: OfflineCaptureFrame[]) => void
}): Promise<DrainSummary> {
  if (activeDrainPromise) return activeDrainPromise

  const chunkSizeBytes = opts?.chunkSizeBytes ?? 262144
  const run = async (): Promise<DrainSummary> => {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      const cur = await listOfflineFrames(opts?.claimId)
      return {
        uploaded: cur.filter((f) => f.status === 'uploaded').length,
        failed: cur.filter((f) => f.status === 'failed').length,
        pendingRemaining: cur.filter((f) => f.status === 'pending' || f.status === 'failed').length,
        frames: cur,
      }
    }

    const frames = await listOfflineFrames(opts?.claimId)
    let uploadedCount = 0
    let failedCount = 0
    const wideIdByClaim: Record<string, string> = {}

    for (const f of frames) {
      if (f.shotRole === 'wide_with_plate' && f.status === 'uploaded' && f.serverEvidenceId) {
        wideIdByClaim[f.claimId] = f.serverEvidenceId
      }
    }

    for (const frame of frames) {
      if (frame.status === 'uploaded') continue
      try {
        const parentWideId =
          frame.parentWideEvidenceId ||
          (frame.shotRole === 'close_up' ? wideIdByClaim[frame.claimId] || null : null)

        await updateOfflineFrame(frame.id, {
          status: 'uploading',
          parentWideEvidenceId: parentWideId,
          lastError: null,
        })

        let uploadId = frame.uploadId || null
        let offset = frame.uploadedOffset || 0
        if (!uploadId) {
          const initRes = await api.initResumableUpload({
            claim_id: frame.claimId,
            filename: frame.filename,
            content_type: frame.contentType,
            total_bytes: frame.blob.size,
            chunk_size_bytes: chunkSizeBytes,
            client_sha256: frame.clientSha256,
            shot_role: frame.shotRole,
            parent_wide_evidence_id: parentWideId || undefined,
            capture_source: frame.captureSource,
            capture_session_id: frame.captureSessionId || undefined,
            captured_at_client: frame.capturedAtClient,
            client_geo_lat: frame.clientGeoLat ?? undefined,
            client_geo_lon: frame.clientGeoLon ?? undefined,
          })
          uploadId = initRes.upload_id
          offset = initRes.uploaded_offset
          await updateOfflineFrame(frame.id, { uploadId, uploadedOffset: offset })
        } else {
          // Resume from authoritative server offset
          offset = await api.getResumableUploadOffset(uploadId)
        }

        while (offset < frame.blob.size) {
          const end = Math.min(frame.blob.size, offset + chunkSizeBytes)
          const chunk = frame.blob.slice(offset, end)
          const patchRes = await api.uploadResumableChunk(uploadId, offset, chunk)
          offset = patchRes.uploaded_offset
          await updateOfflineFrame(frame.id, { uploadedOffset: offset })
        }

        const doneRes = await api.completeResumableUpload(uploadId)
        await updateOfflineFrame(frame.id, {
          status: 'uploaded',
          serverEvidenceId: doneRes.evidence_id,
          delayedUpload: Boolean(doneRes.delayed_upload),
          uploadDelaySeconds: doneRes.upload_delay_seconds ?? null,
          fastTrackEligible: Boolean(doneRes.fast_track_eligible),
          uploadedOffset: frame.blob.size,
          lastError: null,
        })
        if (frame.shotRole === 'wide_with_plate' && doneRes.evidence_id) {
          wideIdByClaim[frame.claimId] = doneRes.evidence_id
        }
        uploadedCount += 1
      } catch (err: any) {
        failedCount += 1
        await updateOfflineFrame(frame.id, {
          status: 'failed',
          lastError: err?.message || 'Resumable upload interrupted',
        })
      }
      if (opts?.onUpdate) {
        opts.onUpdate(await listOfflineFrames(opts?.claimId))
      }
    }

    const finalFrames = await listOfflineFrames(opts?.claimId)
    if (opts?.onUpdate) opts.onUpdate(finalFrames)
    return {
      uploaded: uploadedCount,
      failed: failedCount,
      pendingRemaining: finalFrames.filter((f) => f.status !== 'uploaded').length,
      frames: finalFrames,
    }
  }

  activeDrainPromise = run().finally(() => {
    activeDrainPromise = null
  })
  return activeDrainPromise
}

// Register read-only diagnostic / drain handle for deterministic E2E inspection
if (typeof window !== 'undefined') {
  ;(window as any).__claimsathiOfflineQueue = {
    listFrames: listOfflineFrames,
    drain: drainOfflineQueue,
  }
}
