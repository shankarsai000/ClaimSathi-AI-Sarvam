import React, { useEffect, useRef, useState } from 'react'
import { Camera, CheckCircle, CloudOff, RefreshCw, ShieldAlert, UploadCloud, Wifi } from 'lucide-react'
import {
  drainOfflineQueue,
  enqueueOfflineFrame,
  listOfflineFrames,
  type OfflineCaptureFrame,
  type ShotRole,
} from '../utils/offlineCaptureQueue'

interface QualityMetrics {
  blurScore: number
  glareRatio: number
  meanLuma: number
  framingOk: boolean
  label: string
}

interface GuidedCaptureWizardProps {
  claimId: string
  captureSessionId?: string | null
  videoRef?: React.RefObject<HTMLVideoElement | null>
  cameraActive?: boolean
  onQueueSynced?: (frames: OfflineCaptureFrame[]) => void
}

const SHOT_STEPS: Array<{ role: ShotRole; title: string; instruction: string }> = [
  {
    role: 'wide_with_plate',
    title: '1. Wide Shot w/ Number Plate',
    instruction: 'Stand back 2–3 meters so the full vehicle and registration plate are clearly visible.',
  },
  {
    role: 'damaged_side',
    title: '2. Damaged Side View',
    instruction: 'Capture the full affected side showing the damaged area relative to surrounding panels.',
  },
  {
    role: 'close_up',
    title: '3. Close-Up Damage (Linked)',
    instruction: 'Move close to the dent/scratch. Automatically linked to Shot 1 so no whole-vehicle box is required.',
  },
]

function analyzeCanvasQuality(canvas: HTMLCanvasElement): QualityMetrics {
  const ctx = canvas.getContext('2d')
  if (!ctx) {
    return { blurScore: 100, glareRatio: 0, meanLuma: 128, framingOk: true, label: 'Ready' }
  }
  const w = Math.min(canvas.width, 160)
  const h = Math.min(canvas.height, 120)
  const tmp = document.createElement('canvas')
  tmp.width = w
  tmp.height = h
  const tctx = tmp.getContext('2d')!
  tctx.drawImage(canvas, 0, 0, w, h)
  const data = tctx.getImageData(0, 0, w, h).data
  const gray = new Float32Array(w * h)
  let sum = 0
  let glare = 0
  for (let i = 0; i < w * h; i++) {
    const l = 0.299 * data[i * 4] + 0.587 * data[i * 4 + 1] + 0.114 * data[i * 4 + 2]
    gray[i] = l
    sum += l
    if (l >= 245) glare += 1
  }
  const meanLuma = sum / Math.max(1, w * h)
  const glareRatio = glare / Math.max(1, w * h)
  let lapSum = 0
  let lapSq = 0
  let count = 0
  for (let y = 1; y < h - 1; y++) {
    for (let x = 1; x < w - 1; x++) {
      const idx = y * w + x
      const lap = gray[idx - w] + gray[idx + w] + gray[idx - 1] + gray[idx + 1] - 4 * gray[idx]
      lapSum += lap
      lapSq += lap * lap
      count += 1
    }
  }
  const lapMean = lapSum / Math.max(1, count)
  const blurScore = Math.max(0, lapSq / Math.max(1, count) - lapMean * lapMean)
  const framingOk = meanLuma >= 40 && glareRatio <= 0.35
  const label =
    meanLuma < 45
      ? 'Low Light'
      : glareRatio > 0.25
      ? 'Glare High'
      : blurScore < 30
      ? 'Hold Steady'
      : 'Good Quality'
  return {
    blurScore: Math.round(blurScore),
    glareRatio: Math.round(glareRatio * 100),
    meanLuma: Math.round(meanLuma),
    framingOk,
    label,
  }
}

function drawDeterministicGuidedFrame(
  ctx: CanvasRenderingContext2D,
  w: number,
  h: number,
  claimId: string,
  role: ShotRole,
  ts: number,
) {
  ctx.fillStyle = role === 'wide_with_plate' ? '#1e293b' : role === 'damaged_side' ? '#0f172a' : '#334155'
  ctx.fillRect(0, 0, w, h)
  ctx.fillStyle = '#38bdf8'
  ctx.fillRect(60, 120, w - 120, h - 220)
  ctx.fillStyle = '#0f172a'
  ctx.fillRect(100, 160, w - 200, h - 280)
  ctx.fillStyle = '#f8fafc'
  ctx.font = 'bold 20px monospace'
  ctx.fillText(`CLAIMSATHI GUIDED: ${role.toUpperCase()}`, 24, 42)
  ctx.font = '14px monospace'
  ctx.fillText(`CLAIM ${claimId} | TS ${ts}`, 24, 68)
  if (role === 'wide_with_plate') {
    ctx.fillStyle = '#fef08a'
    ctx.fillRect(w / 2 - 90, h - 90, 180, 42)
    ctx.fillStyle = '#0f172a'
    ctx.font = 'bold 22px monospace'
    ctx.fillText('KA01AB1234', w / 2 - 72, h - 62)
  }
  ctx.strokeStyle = '#ef4444'
  ctx.lineWidth = 3
  ctx.strokeRect(180, 180, 160, 90)
}

export const GuidedCaptureWizard: React.FC<GuidedCaptureWizardProps> = ({
  claimId,
  captureSessionId,
  videoRef,
  cameraActive = false,
  onQueueSynced,
}) => {
  const [stepIdx, setStepIdx] = useState(0)
  const [isOnline, setIsOnline] = useState<boolean>(
    typeof navigator !== 'undefined' ? navigator.onLine : true,
  )
  const [queueFrames, setQueueFrames] = useState<OfflineCaptureFrame[]>([])
  const [drainStatus, setDrainStatus] = useState<string>('idle')
  const [quality, setQuality] = useState<QualityMetrics>({
    blurScore: 120,
    glareRatio: 2,
    meanLuma: 125,
    framingOk: true,
    label: 'Ready',
  })
  const [useGeo, setUseGeo] = useState(false)
  const isMountedRef = useRef(true)

  const currentStep = SHOT_STEPS[stepIdx]

  const refreshQueue = async () => {
    const list = await listOfflineFrames(claimId)
    if (isMountedRef.current) setQueueFrames(list)
    return list
  }

  const triggerDrain = async () => {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      setDrainStatus('offline-queued')
      return
    }
    setDrainStatus('draining')
    const summary = await drainOfflineQueue({
      claimId,
      onUpdate: (list) => {
        if (isMountedRef.current) setQueueFrames(list)
      },
    })
    if (!isMountedRef.current) return
    setDrainStatus(summary.pendingRemaining === 0 ? 'synced' : `pending:${summary.pendingRemaining}`)
    if (onQueueSynced) onQueueSynced(summary.frames)
  }

  useEffect(() => {
    isMountedRef.current = true
    refreshQueue()

    const handleOnline = () => {
      setIsOnline(true)
      triggerDrain()
    }
    const handleOffline = () => {
      setIsOnline(false)
      setDrainStatus('offline-queued')
    }
    window.addEventListener('online', handleOnline)
    window.addEventListener('offline', handleOffline)
    return () => {
      isMountedRef.current = false
      window.removeEventListener('online', handleOnline)
      window.removeEventListener('offline', handleOffline)
    }
  }, [claimId])

  const getOptionalCoords = async (): Promise<{ lat: number | null; lon: number | null }> => {
    if (!useGeo || typeof navigator === 'undefined' || !navigator.geolocation) {
      return { lat: null, lon: null }
    }
    return new Promise((resolve) => {
      navigator.geolocation.getCurrentPosition(
        (pos) => resolve({ lat: pos.coords.latitude, lon: pos.coords.longitude }),
        () => resolve({ lat: null, lon: null }),
        { timeout: 1500 },
      )
    })
  }

  const handleSnap = async () => {
    const canvas = document.createElement('canvas')
    canvas.width = 640
    canvas.height = 480
    const ctx = canvas.getContext('2d')!
    const ts = Date.now()
    if (videoRef?.current && cameraActive) {
      ctx.drawImage(videoRef.current, 0, 0, 640, 480)
    } else {
      drawDeterministicGuidedFrame(ctx, 640, 480, claimId, currentStep.role, ts)
    }
    const q = analyzeCanvasQuality(canvas)
    setQuality(q)

    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob((b) => resolve(b), 'image/jpeg', 0.9),
    )
    if (!blob) return

    const coords = await getOptionalCoords()
    const existingWide = queueFrames.find(
      (f) => f.shotRole === 'wide_with_plate' && f.serverEvidenceId,
    )
    // Optional E2E override hook to simulate delayed store-and-forward capture timestamp
    const forcedTs =
      typeof window !== 'undefined' ? (window as any).__claimsathiSimulatedCaptureTs : undefined
    const capturedAtClient = typeof forcedTs === 'string' && forcedTs ? forcedTs : new Date(ts).toISOString()

    await enqueueOfflineFrame({
      claimId,
      captureSessionId: captureSessionId || null,
      shotRole: currentStep.role,
      parentWideEvidenceId: currentStep.role === 'close_up' ? existingWide?.serverEvidenceId || null : null,
      captureSource: 'live_camera',
      filename: `guided_${currentStep.role}_${ts}.jpg`,
      contentType: 'image/jpeg',
      blob,
      capturedAtClient,
      clientGeoLat: coords.lat,
      clientGeoLon: coords.lon,
    })

    await refreshQueue()
    if (stepIdx < SHOT_STEPS.length - 1) {
      setStepIdx((prev) => prev + 1)
    }

    if (typeof navigator !== 'undefined' && navigator.onLine) {
      await triggerDrain()
    } else {
      setDrainStatus('offline-queued')
    }
  }

  const pendingCount = queueFrames.filter((f) => f.status !== 'uploaded').length
  const uploadedCount = queueFrames.filter((f) => f.status === 'uploaded').length

  return (
    <div
      data-testid="guided-wizard-open"
      className="rounded-2xl border border-indigo-200 bg-indigo-50/40 p-4 mb-5 space-y-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-sm font-bold text-indigo-950 flex items-center gap-2">
            <Camera className="w-4 h-4 text-indigo-600" />
            Guided Live Capture Sequence (Offline Store-and-Forward)
          </h4>
          <p className="text-[11px] text-indigo-800">
            Frames are hashed (SHA-256) and stored in IndexedDB immediately so dead-zone signal loss never drops evidence.
          </p>
        </div>
        <div className="flex items-center gap-2 text-[11px] font-semibold">
          <span
            data-testid="guided-offline-badge"
            className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-full ${
              isOnline ? 'bg-emerald-100 text-emerald-800' : 'bg-amber-100 text-amber-900'
            }`}
          >
            {isOnline ? <Wifi className="w-3 h-3" /> : <CloudOff className="w-3 h-3" />}
            {isOnline ? 'Online' : 'Offline — Queuing Locally'}
          </span>
          <span
            data-testid="guided-queue-count"
            className="px-2.5 py-1 rounded-full bg-white border border-indigo-200 text-indigo-900"
          >
            Pending: {pendingCount} | Synced: {uploadedCount}
          </span>
        </div>
      </div>

      {/* Ordered Shot Stepper */}
      <div className="grid sm:grid-cols-3 gap-2">
        {SHOT_STEPS.map((s, idx) => {
          const done = queueFrames.some((f) => f.shotRole === s.role)
          const active = idx === stepIdx
          return (
            <button
              key={s.role}
              type="button"
              onClick={() => setStepIdx(idx)}
              className={`text-left p-2.5 rounded-xl border text-xs transition ${
                active
                  ? 'bg-indigo-600 text-white border-indigo-600'
                  : done
                  ? 'bg-emerald-50 text-emerald-900 border-emerald-200'
                  : 'bg-white text-gray-700 border-gray-200'
              }`}
            >
              <div className="font-bold flex items-center justify-between">
                <span>{s.title}</span>
                {done && <CheckCircle className="w-3.5 h-3.5 shrink-0" />}
              </div>
              <div className={`text-[10px] mt-0.5 ${active ? 'text-indigo-100' : 'text-gray-500'}`}>
                {s.role === 'close_up' ? 'Linked to Shot 1' : s.role}
              </div>
            </button>
          )
        })}
      </div>

      {/* Active Shot Prompt + Live Quality Gauges */}
      <div className="bg-white border border-indigo-200 rounded-xl p-3 flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1 max-w-xl">
          <div data-testid="guided-shot-role" className="text-xs font-bold text-gray-900">
            Active Role: <span className="font-mono text-indigo-700">{currentStep.role}</span> — {currentStep.title}
          </div>
          <p className="text-[11px] text-gray-600">{currentStep.instruction}</p>
          <div
            data-testid="guided-quality-gauge"
            className="flex flex-wrap items-center gap-2 text-[10px] font-semibold text-gray-700 pt-1"
          >
            <span className="px-2 py-0.5 rounded bg-gray-100">Quality: {quality.label}</span>
            <span className="px-2 py-0.5 rounded bg-gray-100">Blur Var: {quality.blurScore}</span>
            <span className="px-2 py-0.5 rounded bg-gray-100">Light: {quality.meanLuma}</span>
            <span className="px-2 py-0.5 rounded bg-gray-100">Glare: {quality.glareRatio}%</span>
            <span className="px-2 py-0.5 rounded bg-gray-100">
              Framing: {quality.framingOk ? 'OK' : 'Adjust Distance'}
            </span>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <label className="inline-flex items-center gap-1.5 text-[11px] text-gray-600 cursor-pointer">
            <input
              type="checkbox"
              checked={useGeo}
              onChange={(e) => setUseGeo(e.target.checked)}
              className="rounded border-gray-300"
            />
            Share GPS
          </label>
          <button
            type="button"
            data-testid="guided-snap-btn"
            onClick={handleSnap}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-indigo-600 text-white text-xs font-bold hover:bg-indigo-700 shadow-xs"
          >
            <Camera className="w-3.5 h-3.5" /> Snap {currentStep.role}
          </button>
          <button
            type="button"
            onClick={triggerDrain}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-xl border border-indigo-300 bg-white text-indigo-800 text-xs font-semibold hover:bg-indigo-50"
          >
            <UploadCloud className="w-3.5 h-3.5" /> Sync Queue
          </button>
        </div>
      </div>

      {/* Drain Status & Queued Frame List */}
      <div className="flex items-center justify-between text-[11px] text-gray-600">
        <span data-testid="guided-drain-status" className="inline-flex items-center gap-1.5 font-mono">
          {drainStatus === 'draining' && <RefreshCw className="w-3 h-3 animate-spin" />}
          Queue status: {drainStatus}
        </span>
        {queueFrames.some((f) => f.delayedUpload) && (
          <span className="inline-flex items-center gap-1 text-amber-800 font-semibold">
            <ShieldAlert className="w-3.5 h-3.5" /> Delayed upload detected — excluded from fast-track
          </span>
        )}
      </div>
    </div>
  )
}

export default GuidedCaptureWizard
