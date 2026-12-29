import type {
  TranscriptResponse,
  VoiceTranscribeResponse,
  EvidenceNarrationRequest,
  EvidenceNarrationResponse,
  ExtractSlotsResponse,
  ConverseTurnRequest,
  ConverseTurnResponse,
  ClaimCreateRequest,
  ClaimCreateResponse,
  ClaimDetailResponse,
  ClaimListResponse,
  DashboardStats,
  HealthResponse,
  RegisterRequest,
  LoginRequest,
  AuthResponse,
  UserProfile,
  VaultSummaryResponse,
  CaptureSessionResponse,
  EvidenceAssetRecord,
  ReportRecord,
  InsurerSubmissionResponse,
  ClaimRecord,
  EvidenceVerificationReport,
  EvidenceVerificationHistoryResponse,
  GovernanceMetricsResponse,
  WhatsappHandoffResponse,
  MotorAdjusterPlaceholders,
  UploadIntentResponse,
  EvidenceConfirmResponse,
  EvidenceJobStatusResponse,
} from './types'

const BASE = '/api'
const CSRF_COOKIE_NAME = 'claimsathi_csrf'

// Strictly in-memory session state (S2.9 / A3 — zero JWT strings persisted in localStorage)
let inMemoryAccessToken: string | null = null
let inMemoryUser: UserProfile | null = null
let refreshInFlight: Promise<AuthResponse | null> | null = null

export function getCsrfToken(): string | null {
  if (typeof document === 'undefined' || !document.cookie) return null
  const prefix = `${CSRF_COOKIE_NAME}=`
  for (const rawCookie of document.cookie.split(';')) {
    const trimmed = rawCookie.trim()
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length))
    }
  }
  return null
}

export function getStoredToken(): string | null {
  return inMemoryAccessToken
}

export function getStoredUser(): UserProfile | null {
  return inMemoryUser
}

export function setStoredAuth(token: string, user: UserProfile) {
  inMemoryAccessToken = token || null
  inMemoryUser = user
  window.dispatchEvent(new Event('claimsathi-auth-change'))
}

export function updateStoredUser(user: UserProfile) {
  inMemoryUser = user
  window.dispatchEvent(new Event('claimsathi-auth-change'))
}

export function clearStoredAuth() {
  inMemoryAccessToken = null
  inMemoryUser = null
  window.dispatchEvent(new Event('claimsathi-auth-change'))
}

function buildAuthHeaders(method?: string, extra?: HeadersInit): Record<string, string> {
  const headers: Record<string, string> = {}
  if (inMemoryAccessToken) {
    headers.Authorization = `Bearer ${inMemoryAccessToken}`
  }
  const upperMethod = (method || 'GET').toUpperCase()
  if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(upperMethod)) {
    const csrf = getCsrfToken()
    if (csrf) {
      headers['X-CSRF-Token'] = csrf
    }
  }
  if (extra) {
    if (extra instanceof Headers) {
      extra.forEach((v, k) => {
        headers[k] = v
      })
    } else if (Array.isArray(extra)) {
      for (const [k, v] of extra) {
        headers[k] = v
      }
    } else {
      Object.assign(headers, extra)
    }
  }
  return headers
}

async function performRefresh(): Promise<AuthResponse | null> {
  const csrf = getCsrfToken()
  if (!csrf) return null
  try {
    const resp = await fetch(`${BASE}/auth/refresh`, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': csrf,
      },
    })
    if (!resp.ok) {
      return null
    }
    const data = (await resp.json()) as AuthResponse
    setStoredAuth(data.access_token, data.user)
    return data
  } catch {
    return null
  }
}

export async function refreshSession(): Promise<AuthResponse | null> {
  if (!refreshInFlight) {
    refreshInFlight = performRefresh().finally(() => {
      refreshInFlight = null
    })
  }
  return refreshInFlight
}

async function request<T>(url: string, options?: RequestInit, retried = false): Promise<T> {
  const method = options?.method || 'GET'
  const resp = await fetch(`${BASE}${url}`, {
    ...options,
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...buildAuthHeaders(method, options?.headers),
    },
  })
  if (!resp.ok) {
    const isAuthRoute =
      url.includes('/auth/login') || url.includes('/auth/register') || url.includes('/auth/refresh')
    if (resp.status === 401 && !isAuthRoute) {
      if (!retried) {
        const refreshed = await refreshSession()
        if (refreshed) {
          return request<T>(url, options, true)
        }
      }
      clearStoredAuth()
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('claimsathi-session-expired'))
      }
    }
    const err = await resp.json().catch(() => ({ detail: resp.statusText }))
    throw new Error(err.detail || `Request failed: ${resp.status}`)
  }
  return resp.json()
}

export const api = {
  health: () => request<HealthResponse>('/health'),

  // ── Phase 1: Customer Registration, Login, OTP & Vault ──
  register: async (data: RegisterRequest): Promise<AuthResponse> => {
    const res = await request<AuthResponse>('/auth/register', {
      method: 'POST',
      body: JSON.stringify(data),
    })
    setStoredAuth(res.access_token, res.user)
    return res
  },

  requestOtp: (identifier: string) =>
    request<{ identifier: string; otp_sent: boolean; demo_otp_code: string; message: string }>(
      '/auth/request-otp',
      {
        method: 'POST',
        body: JSON.stringify({ identifier }),
      },
    ),

  login: async (data: LoginRequest): Promise<AuthResponse> => {
    const res = await request<AuthResponse>('/auth/login', {
      method: 'POST',
      body: JSON.stringify(data),
    })
    setStoredAuth(res.access_token, res.user)
    return res
  },

  refreshSession,

  getMe: () => request<UserProfile>('/auth/me'),

  getVault: (customerId?: string) =>
    request<VaultSummaryResponse>(
      customerId ? `/auth/vault?customer_id=${encodeURIComponent(customerId)}` : '/auth/vault',
    ),

  logout: async (): Promise<void> => {
    try {
      await request('/auth/logout', { method: 'POST' })
    } catch {
      // Ignore network errors on logout
    } finally {
      clearStoredAuth()
    }
  },

  // ── Phase 2 & 3: Live Sarvam Saaras v4 STT & Stateful Conversation ──
  transcribeVoice: async (
    audioBlob: Blob | File,
    filename: string = 'recording.wav',
    demo: boolean = false,
    languageCode?: string,
    knownFields?: Record<string, string | null>,
    history?: Array<{ sender: 'user' | 'assistant'; text: string }>,
    expectedField?: string | null,
    knownMotorSlots?: Record<string, any>,
  ): Promise<VoiceTranscribeResponse> => {
    const formData = new FormData()
    formData.append('audio_file', audioBlob, filename)
    formData.append('demo', demo ? 'true' : 'false')
    if (languageCode) {
      formData.append('language_code', languageCode)
    }
    if (knownFields) {
      formData.append('known_fields_json', JSON.stringify(knownFields))
    }
    if (knownMotorSlots && Object.keys(knownMotorSlots).length > 0) {
      formData.append('known_motor_slots_json', JSON.stringify(knownMotorSlots))
    }
    if (history && history.length > 0) {
      formData.append('history_json', JSON.stringify(history))
    }
    if (expectedField) {
      formData.append('expected_field', expectedField)
    }

    const resp = await fetch(`${BASE}/voice/transcribe`, {
      method: 'POST',
      credentials: 'include',
      headers: buildAuthHeaders('POST'),
      body: formData,
    })

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Voice transcription failed with status ${resp.status}`)
    }
    return resp.json()
  },

  converseClaimTurn: async (
    req: ConverseTurnRequest,
  ): Promise<ConverseTurnResponse> => {
    return request<ConverseTurnResponse>('/v1/voice/converse', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  synthesizeSpeech: async (
    text: string,
    options?: { language?: string; voice?: string; speed?: number; demo?: boolean },
  ): Promise<Blob> => {
    const resp = await fetch(`${BASE}/voice/speak`, {
      method: 'POST',
      credentials: 'include',
      headers: buildAuthHeaders('POST', { 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        text,
        language: options?.language,
        voice: options?.voice,
        speed: options?.speed ?? 1.0,
        demo: options?.demo ?? false,
      }),
    })

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Speech synthesis failed with status ${resp.status}`)
    }
    return resp.blob()
  },

  extractVoiceSlots: async (
    text: string,
    language: string = 'indic-auto',
  ): Promise<ExtractSlotsResponse> => {
    return request<ExtractSlotsResponse>('/v1/voice/extract-slots', {
      method: 'POST',
      body: JSON.stringify({ text, language }),
    })
  },

  narrateEvidence: async (
    req: EvidenceNarrationRequest,
  ): Promise<EvidenceNarrationResponse> => {
    return request<EvidenceNarrationResponse>('/v1/voice/narrate-evidence', {
      method: 'POST',
      body: JSON.stringify(req),
    })
  },

  transcribe: (language = 'hi-en') =>
    request<TranscriptResponse>('/claims/transcribe', {
      method: 'POST',
      body: JSON.stringify({ use_mock: true, language }),
    }),

  extractTextIntake: (text: string, language = 'en-IN') =>
    request<{
      transcript: string
      detected_language: string
      fields: any[]
      missing_fields: string[]
      assistant_dialogue: string
      assistant_speech_text: string
      assistant_language: string
      claimed_vehicle_type?: 'two_wheeler' | 'four_wheeler' | null
      vehicle_registration?: string | null
      damage_keywords?: string[]
      incident_description?: string | null
    }>('/claims/extract-text', {
      method: 'POST',
      body: JSON.stringify({ text, language }),
    }),

  validateFieldAnswer: (targetField: string, answer: string, language = 'en-IN') =>
    request<{
      is_valid_for_target: boolean
      english_value: string | null
      routed_fields: Record<string, string>
      error_prompt: string | null
      detected_language: string
    }>('/claims/validate-field-answer', {
      method: 'POST',
      body: JSON.stringify({ target_field: targetField, answer, language }),
    }),

  // ── Phase 3 & 4: Evidence Collection & Integrity Engine ──
  startCaptureSession: (claimId: string, captureType = 'guided_video_and_photo') =>
    request<CaptureSessionResponse>('/evidence/capture-session', {
      method: 'POST',
      body: JSON.stringify({ claim_id: claimId, capture_type: captureType }),
    }),

  uploadEvidence: async (
    claimId: string,
    file: Blob | File,
    filename: string,
    captureMethod: string = 'upload_photo',
    captureSessionId?: string,
    extra?: {
      shotRole?: 'wide_with_plate' | 'damaged_side' | 'close_up'
      parentWideEvidenceId?: string
      captureSource?: 'live_camera' | 'gallery_upload'
      capturedAtClient?: string
      clientSha256?: string
    },
  ): Promise<EvidenceAssetRecord> => {
    const formData = new FormData()
    formData.append('file', file, filename)
    formData.append('capture_method', captureMethod)
    if (captureSessionId) {
      formData.append('capture_session_id', captureSessionId)
    }
    if (extra?.shotRole) formData.append('shot_role', extra.shotRole)
    if (extra?.parentWideEvidenceId) formData.append('parent_wide_evidence_id', extra.parentWideEvidenceId)
    if (extra?.captureSource) formData.append('capture_source', extra.captureSource)
    if (extra?.capturedAtClient) formData.append('captured_at_client', extra.capturedAtClient)
    if (extra?.clientSha256) formData.append('client_sha256', extra.clientSha256)

    const resp = await fetch(`${BASE}/evidence/${encodeURIComponent(claimId)}/upload`, {
      method: 'POST',
      credentials: 'include',
      headers: buildAuthHeaders('POST'),
      body: formData,
    })

    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Evidence upload failed with status ${resp.status}`)
    }
    return resp.json()
  },

  listClaimEvidence: (claimId: string) =>
    request<EvidenceAssetRecord[]>(`/evidence/${encodeURIComponent(claimId)}`),

  createMediaTicket: (claimId: string) =>
    request<{ ticket: string; claim_id: string; expires_in: number }>(
      `/claims/${encodeURIComponent(claimId)}/media-ticket`,
      { method: 'POST' }
    ),

  getEvidenceFileUrl: (claimId: string, evidenceId: string, ticket?: string) => {
    const base = `${BASE}/evidence/${encodeURIComponent(claimId)}/file/${encodeURIComponent(evidenceId)}`
    return ticket ? `${base}?ticket=${encodeURIComponent(ticket)}` : base
  },

  downloadReportPdf: async (claimId: string, version?: string): Promise<Blob> => {
    const url = `${BASE}/claims/${encodeURIComponent(claimId)}/report/pdf${version ? `?version=${encodeURIComponent(version)}` : ''}`
    const resp = await fetch(url, {
      credentials: 'include',
      headers: buildAuthHeaders('GET'),
    })
    if (!resp.ok) {
      throw new Error(`PDF download failed with status ${resp.status}`)
    }
    return resp.blob()
  },

  downloadReportJson: async (claimId: string, version?: string): Promise<any> => {
    const url = `${BASE}/claims/${encodeURIComponent(claimId)}/report/json${version ? `?version=${encodeURIComponent(version)}` : ''}`
    const resp = await fetch(url, {
      credentials: 'include',
      headers: buildAuthHeaders('GET'),
    })
    if (!resp.ok) {
      throw new Error(`JSON download failed with status ${resp.status}`)
    }
    return resp.json()
  },

  // ── Phase 5, 6 & 7: Claims, Confirmation, 9-Section Dossier, PDF & Mock Insurer Gateway ──
  createClaim: (data: ClaimCreateRequest) =>
    request<ClaimCreateResponse>('/claims/', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  updateAndConfirmClaim: (claimId: string, updates: Record<string, any>) =>
    request<ClaimRecord>(`/claims/${encodeURIComponent(claimId)}`, {
      method: 'PUT',
      body: JSON.stringify(updates),
    }),

  updateAdjusterAssessment: (claimId: string, payload: Partial<MotorAdjusterPlaceholders>) =>
    request<ClaimRecord>(`/claims/${encodeURIComponent(claimId)}/adjuster-assessment`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),

  generateReport: (claimId: string) =>
    request<ReportRecord>(`/claims/${encodeURIComponent(claimId)}/report`, {
      method: 'POST',
    }),

  getLatestReport: (claimId: string) =>
    request<ReportRecord>(`/claims/${encodeURIComponent(claimId)}/report`),

  getReportPdfUrl: (claimId: string, version?: string, ticket?: string) => {
    const params = new URLSearchParams()
    if (version) params.set('version', version)
    if (ticket) params.set('ticket', ticket)
    const qs = params.toString()
    return `${BASE}/claims/${encodeURIComponent(claimId)}/report/pdf${qs ? `?${qs}` : ''}`
  },

  getReportLocalizedUrl: (claimId: string, lang: string = 'en', download: boolean = false, ticket?: string) => {
    const params = new URLSearchParams()
    params.set('lang', lang)
    if (download) params.set('download', 'true')
    if (ticket) params.set('ticket', ticket)
    return `${BASE}/claims/${encodeURIComponent(claimId)}/report/localized?${params.toString()}`
  },

  getReportJsonUrl: (claimId: string, version?: string, ticket?: string) => {
    const params = new URLSearchParams()
    if (version) params.set('version', version)
    if (ticket) params.set('ticket', ticket)
    const qs = params.toString()
    return `${BASE}/claims/${encodeURIComponent(claimId)}/report/json${qs ? `?${qs}` : ''}`
  },

  openReportWithTicket: async (
    claimId: string,
    kind: 'pdf' | 'json' | 'localized',
    opts?: { version?: string; lang?: string; download?: boolean },
  ): Promise<void> => {
    const { ticket } = await api.createMediaTicket(claimId)
    let url = ''
    if (kind === 'pdf') {
      url = api.getReportPdfUrl(claimId, opts?.version, ticket)
    } else if (kind === 'json') {
      url = api.getReportJsonUrl(claimId, opts?.version, ticket)
    } else {
      url = api.getReportLocalizedUrl(claimId, opts?.lang || 'en', Boolean(opts?.download), ticket)
    }
    window.open(url, '_blank', 'noopener,noreferrer')
  },

  submitToInsurer: (claimId: string, recipient = 'DEMO_INSURER_A') =>
    request<InsurerSubmissionResponse>(`/claims/${encodeURIComponent(claimId)}/submit-insurer`, {
      method: 'POST',
      body: JSON.stringify({
        recipient,
        submission_channel: 'Official insurer API',
        customer_authorized: true,
      }),
    }),

  getClaim: (id: string) => request<ClaimDetailResponse>(`/claims/${encodeURIComponent(id)}`),

  listClaims: (customerId?: string) =>
    request<ClaimListResponse>(
      customerId ? `/claims/?customer_id=${encodeURIComponent(customerId)}` : '/claims/',
    ),

  getStats: () => request<DashboardStats>('/claims/stats'),

  // ── Sprint 1.4 / 1.5 / 1.6: 5-Stage Evidence Verification & INR Cost Estimate ──
  verifyEvidenceV1: async (
    file: File,
    claimedVehicleType: 'four_wheeler' | 'two_wheeler' = 'four_wheeler',
    vehicleMakeModel?: string,
    claimedRegistration?: string,
    captureSessionId?: string,
    captureMethod: string = 'upload_photo',
    lockSessionOnVerify: boolean = false,
  ): Promise<EvidenceVerificationReport> => {
    const formData = new FormData()
    formData.append('file', file)
    formData.append('claimed_vehicle_type', claimedVehicleType)
    if (vehicleMakeModel && vehicleMakeModel.trim()) {
      formData.append('vehicle_make_model', vehicleMakeModel.trim())
    }
    if (claimedRegistration && claimedRegistration.trim()) {
      formData.append('claimed_registration', claimedRegistration.trim())
    }
    if (captureSessionId && captureSessionId.trim()) {
      formData.append('capture_session_id', captureSessionId.trim())
      formData.append('capture_method', captureMethod)
      formData.append('lock_session_on_verify', String(lockSessionOnVerify))
    }
    const resp = await fetch(`${BASE}/v1/evidence/verify`, {
      method: 'POST',
      credentials: 'include',
      headers: buildAuthHeaders('POST'),
      body: formData,
    })
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Verification failed: ${resp.status}`)
    }
    return resp.json()
  },

  createEvidenceUploadIntent: (payload: {
    claim_id?: string | null
    filename: string
    content_type?: string
    max_bytes?: number
  }) =>
    request<UploadIntentResponse>('/v1/evidence/upload-intent', {
      method: 'POST',
      body: JSON.stringify({
        claim_id: payload.claim_id || undefined,
        filename: payload.filename,
        content_type: payload.content_type || 'application/octet-stream',
        max_bytes: payload.max_bytes,
      }),
    }),

  confirmEvidenceUpload: (
    evidenceId: string,
    payload: {
      claimed_vehicle_type?: 'four_wheeler' | 'two_wheeler'
      vehicle_make_model?: string
      claimed_registration?: string
      capture_session_id?: string
      capture_method?: string
      idempotency_key?: string
    } = {},
  ) =>
    request<EvidenceConfirmResponse>(`/v1/evidence/${encodeURIComponent(evidenceId)}/confirm`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getEvidenceJobStatus: (jobId: string) =>
    request<EvidenceJobStatusResponse>(`/v1/evidence/jobs/${encodeURIComponent(jobId)}`),

  verifyEvidenceAsyncV1: async (
    file: File,
    claimedVehicleType: 'four_wheeler' | 'two_wheeler' = 'four_wheeler',
    options?: {
      claimId?: string | null
      vehicleMakeModel?: string
      claimedRegistration?: string
      captureSessionId?: string
      captureMethod?: string
      lockSessionOnVerify?: boolean
    },
    onProgress?: (stageLabel: string) => void,
  ): Promise<EvidenceVerificationReport> => {
    try {
      onProgress?.('Preparing secure object storage upload...')
      const intent = await api.createEvidenceUploadIntent({
        claim_id: options?.claimId || undefined,
        filename: file.name || 'upload.jpg',
        content_type: file.type || 'image/jpeg',
        max_bytes: Math.max(file.size + 1024, 15 * 1024 * 1024),
      })

      onProgress?.('Uploading untouched original to Indian-region WORM vault...')
      const putResp = await fetch(intent.upload_url, {
        method: intent.method || 'PUT',
        headers: intent.headers || { 'Content-Type': file.type || 'image/jpeg' },
        body: file,
      })
      if (!putResp.ok) {
        throw new Error(`Presigned PUT failed (${putResp.status})`)
      }

      onProgress?.('Queueing asynchronous verification job...')
      const confirmed = await api.confirmEvidenceUpload(intent.evidence_id, {
        claimed_vehicle_type: claimedVehicleType,
        vehicle_make_model: options?.vehicleMakeModel?.trim() || undefined,
        claimed_registration: options?.claimedRegistration?.trim() || undefined,
        capture_session_id: options?.captureSessionId?.trim() || undefined,
        capture_method: options?.captureMethod || 'upload_photo',
      })

      const sseResp = await fetch(`${BASE}/v1/evidence/jobs/${encodeURIComponent(confirmed.job_id)}/events?max_seconds=30`, {
        credentials: 'include',
        headers: buildAuthHeaders('GET'),
      })

      if (sseResp.ok && sseResp.body) {
        const reader = sseResp.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        while (true) {
          const { done, value } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          const chunks = buffer.split('\n\n')
          buffer = chunks.pop() || ''
          for (const chunk of chunks) {
            const dataLine = chunk.split('\n').find((l) => l.startsWith('data:'))
            if (!dataLine) continue
            try {
              const evt = JSON.parse(dataLine.slice(5).trim())
              if (evt.current_stage) onProgress?.(`Processing: ${evt.current_stage}`)
              if (evt.status === 'succeeded' && evt.verification) {
                return evt.verification
              }
              if (evt.status === 'dead_letter') {
                throw new Error(evt.last_error || 'Verification worker failed.')
              }
            } catch {
              // ignore keepalive / non-JSON frame
            }
          }
        }
      }

      // Fallback poll until terminal state
      for (let i = 0; i < 30; i++) {
        const job = await api.getEvidenceJobStatus(confirmed.job_id)
        onProgress?.(`Processing: ${job.current_stage || job.status}`)
        if (job.status === 'succeeded' && job.verification) {
          return job.verification
        }
        if (job.status === 'dead_letter') {
          throw new Error(job.last_error || 'Verification failed after retries.')
        }
        await new Promise((r) => setTimeout(r, 500))
      }
      throw new Error('Timed out waiting for async verification worker.')
    } catch {
      // Compatibility fallback if browser direct-to-S3 CORS or live-session lock uses /verify
      onProgress?.('Running verification pipeline...')
      return api.verifyEvidenceV1(
        file,
        claimedVehicleType,
        options?.vehicleMakeModel,
        options?.claimedRegistration,
        options?.captureSessionId,
        options?.captureMethod || 'upload_photo',
        Boolean(options?.lockSessionOnVerify),
      )
    }
  },

  createWhatsappLiveCameraHandoff: (
    claimId?: string | null,
    phone?: string,
    claimedRegistration?: string,
  ) =>
    request<WhatsappHandoffResponse>('/v1/evidence/whatsapp-handoff', {
      method: 'POST',
      body: JSON.stringify({
        claim_id: claimId || undefined,
        phone: phone || undefined,
        claimed_registration: claimedRegistration || undefined,
      }),
    }),

  getEvidenceHistoryV1: (limit: number = 25) =>
    request<EvidenceVerificationHistoryResponse>(`/v1/evidence/history?limit=${limit}`),

  getGovernanceMetricsV1: () =>
    request<GovernanceMetricsResponse>('/v1/evidence/governance-metrics'),

  getEvidenceVerificationByIdV1: (evidenceId: string) =>
    request<EvidenceVerificationReport>(`/v1/evidence/${encodeURIComponent(evidenceId)}`),

  // ── Sprint 1.7 / 2.1: Reviewer Decision Override (with IRDAI Tagging) & Official Claim Creation ──
  overrideEvidenceDecision: (
    evidenceId: string,
    newDecision: 'PASS' | 'REJECT',
    reviewerNote: string = 'Manual adjuster review completed.',
    overrideReasonTag: string = 'FALSE_POSITIVE_GENUINE_DAMAGE',
  ) =>
    request<EvidenceVerificationReport>(`/v1/evidence/${encodeURIComponent(evidenceId)}/override`, {
      method: 'POST',
      body: JSON.stringify({
        new_decision: newDecision,
        reviewer_note: reviewerNote,
        override_reason_tag: overrideReasonTag,
      }),
    }),

  createClaimFromEvidence: (
    evidenceId: string,
    data: {
      policy_number?: string
      vehicle_registration?: string
      incident_description?: string
    } = {},
  ) =>
    request<EvidenceVerificationReport>(
      `/v1/evidence/${encodeURIComponent(evidenceId)}/create-claim`,
      {
        method: 'POST',
        body: JSON.stringify({
          policy_number: data.policy_number || 'POL-IND-2026-8841',
          vehicle_registration: data.vehicle_registration || 'KA-01-MJ-2026',
          incident_description:
            data.incident_description || 'Automated AI damage assessment submission.',
        }),
      },
    ),

  // ── Stage 3 S3.5 / S3.11: Resumable Chunked Upload & Quarantine Inspection ──
  initResumableUpload: (payload: {
    claim_id: string
    filename: string
    content_type: string
    total_bytes: number
    chunk_size_bytes?: number
    client_sha256?: string
    shot_role?: 'wide_with_plate' | 'damaged_side' | 'close_up'
    parent_wide_evidence_id?: string
    capture_source?: 'live_camera' | 'gallery_upload'
    capture_session_id?: string
    captured_at_client?: string
    client_geo_lat?: number
    client_geo_lon?: number
  }) =>
    request<{
      upload_id: string
      evidence_id: string
      uploaded_offset: number
      total_bytes: number
      chunk_size_bytes: number
      status: string
    }>('/v1/evidence/resumable/init', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getResumableUploadOffset: async (uploadId: string): Promise<number> => {
    const resp = await fetch(`${BASE}/v1/evidence/resumable/${encodeURIComponent(uploadId)}`, {
      method: 'HEAD',
      credentials: 'include',
      headers: buildAuthHeaders('HEAD'),
    })
    if (!resp.ok) {
      throw new Error(`HEAD resumable upload failed (${resp.status})`)
    }
    return Number(resp.headers.get('Upload-Offset') || '0')
  },

  uploadResumableChunk: async (
    uploadId: string,
    offset: number,
    chunk: Blob,
  ): Promise<{ upload_id: string; uploaded_offset: number; total_bytes: number; remaining_bytes: number }> => {
    const resp = await fetch(`${BASE}/v1/evidence/resumable/${encodeURIComponent(uploadId)}`, {
      method: 'PATCH',
      credentials: 'include',
      headers: buildAuthHeaders('PATCH', {
        'Upload-Offset': String(offset),
        'Content-Type': 'application/octet-stream',
      }),
      body: chunk,
    })
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Resumable chunk upload failed (${resp.status})`)
    }
    return resp.json()
  },

  completeResumableUpload: (uploadId: string) =>
    request<{
      upload_id: string
      evidence_id: string
      claim_id: string
      server_sha256: string
      client_sha256_matched: boolean | null
      delayed_upload: boolean
      upload_delay_seconds: number | null
      fast_track_eligible: boolean
      quarantined: boolean
      status: string
    }>(`/v1/evidence/resumable/${encodeURIComponent(uploadId)}/complete`, {
      method: 'POST',
    }),

  getQuarantinedEvidence: (claimId?: string) =>
    request<{ total: number; items: any[] }>(
      claimId
        ? `/v1/evidence/quarantine?claim_id=${encodeURIComponent(claimId)}`
        : '/v1/evidence/quarantine',
    ),

  // Stage 3 Prompt 3.5: Language Capability Gate, Read-Back Confirmation & Ledger Consents
  getSupportedLanguages: () =>
    request<{
      default_language: string
      auto_detect_supported: boolean
      privacy_notice_version: string
      enabled_languages: Array<{
        code: string
        short_code: string
        name: string
        native_name: string
        stt_provider: string | null
        tts_voice: string | null
        privacy_notice_version: string | null
        privacy_notice_sha256: string | null
        enabled_for_users: boolean
      }>
      all_languages: Array<{
        code: string
        short_code: string
        name: string
        native_name: string
        enabled_for_users: boolean
        disabled_reason: string | null
      }>
    }>('/v1/languages'),

  confirmVoiceReadback: (payload: {
    claim_id?: string
    utterance: string
    language: string
    fields: Record<string, string | null | undefined>
    native_transcript?: string
    working_translation_english?: string
  }) =>
    request<{
      action: string
      readback_state: string
      statement_confirmed: boolean
      updated_fields: Record<string, string | null>
      corrected_fields: Record<string, string>
      cleared_fields: string[]
      readback_prompt: string | null
      language: string
      statement_ledger_seq: number | null
      statement_confirmed_ledger_seq: number | null
    }>('/v1/voice/readback/confirm', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  recordClaimConsent: (
    claimId: string,
    payload: {
      consent_type: 'dpdp_intake' | 'biometric_or_voice' | 'live_camera' | 'digilocker'
      language: string
      shown_or_played_hash?: string
      otp_reference?: string
    },
  ) =>
    request<{
      consent_id: string
      claim_id: string
      consent_type: string
      language: string
      privacy_notice_version: string
      shown_or_played_hash: string
      otp_reference: string | null
      withdrawn: boolean
      timestamp: string
      ledger_entry_seq: number
    }>(`/claims/${encodeURIComponent(claimId)}/consents`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  withdrawClaimConsent: (claimId: string, consentId: string, withdrawalReason?: string) =>
    request<{
      consent_id: string
      claim_id: string
      consent_type: string
      language: string
      withdrawn: boolean
      withdrawn_at: string
      withdrawal_reason: string
      ledger_entry_seq: number
    }>(`/claims/${encodeURIComponent(claimId)}/consents/${encodeURIComponent(consentId)}/withdraw`, {
      method: 'POST',
      body: JSON.stringify({
        withdrawal_reason: withdrawalReason || 'user_requested_1click_withdrawal',
      }),
    }),

  getClaimConsents: (claimId: string) =>
    request<{
      claim_id: string
      query_count: number
      total_events: number
      consents: Array<{
        consent_id: string
        consent_type: string
        language: string
        privacy_notice_version: string
        shown_or_played_hash: string | null
        otp_reference: string | null
        granted_at: string | null
        withdrawn: boolean
        withdrawn_at: string | null
        ledger_seq_granted: number | null
        ledger_seq_withdrawn: number | null
      }>
      events: any[]
    }>(`/claims/${encodeURIComponent(claimId)}/consents`),

  getReviewerQueue: () =>
    request<{
      total: number
      automated_decline_possible: boolean
      queue: Array<{
        claim_id: string
        organisation_id: string
        status: string
        vehicle_type: string
        vehicle_make_model: string | null
        composite_risk_score: number
        triage_outcome: 'fast_track' | 'desk_review' | 'field_survey'
        triage_decision_table_version: string
        reason_codes: string[]
        reasons: string[]
        story_consistency: 'consistent' | 'unclear' | 'inconsistent'
        story_consistency_reasons: string[]
        estimate_band_high_inr: number
        evidence_count: number
        override_count: number
        automated_decline_possible: boolean
        created_at: string
      }>
    }>('/v1/reviewer/queue'),

  getReviewerMetrics: () =>
    request<{
      total_overrides: number
      false_positive_overrides: number
      false_negative_overrides: number
      fp_rate: number
      fn_rate: number
      reason_code_breakdown: Record<string, number>
      pending_golden_export_count: number
      automated_decline_possible: boolean
    }>('/v1/reviewer/metrics'),

  submitReviewerOverride: (
    claimId: string,
    payload: {
      new_decision: string
      reason_code: string
      note: string
      ai_original_outcome?: string
    }
  ) =>
    request<{
      override_id: string
      claim_id: string
      ai_original_outcome: string
      new_decision: string
      override_kind: string
      reason_code: string
      reviewer_note_anonymized: string
      ledger_seq: number | null
      feedback_recorded: boolean
    }>(`/v1/reviewer/claims/${encodeURIComponent(claimId)}/override`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  exportReviewerOverrides: () =>
    request<{ exported_count: number; output_file: string | null }>('/v1/reviewer/overrides/export', {
      method: 'POST',
    }),

  // ── Stage 5 S5.1: Multi-Org B2B Filer Workspace ──
  onboardOrganisation: async (payload: {
    org_name: string
    org_type: 'garage' | 'fleet' | 'agent' | 'insurer' | 'surveyor_firm'
    admin_name: string
    admin_email: string
    admin_phone: string
    password: string
    brand_primary_hex?: string
    support_footer_text?: string
  }) => {
    const res = await request<{
      organisation: {
        id: string
        name: string
        org_type: string
        display_name: string
        brand_primary_hex: string
        brand_logo_key: string | null
        support_footer_text: string | null
      }
      user: UserProfile
      access_token: string
      token_type: string
    }>('/v1/organisations/onboard', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
    setStoredAuth(res.access_token, res.user)
    return res
  },

  getOrganisation: (orgId: string) =>
    request<{
      id: string
      name: string
      org_type: string
      status: string
      processing_mode: string
      display_name: string
      brand_primary_hex: string
      brand_logo_key: string | null
      support_footer_text: string | null
      member_count: number
    }>(`/v1/organisations/${encodeURIComponent(orgId)}`),

  listOrganisationStaff: (orgId: string) =>
    request<{
      organisation_id: string
      staff: Array<{
        user_id: string
        name: string
        email: string
        phone_masked: string
        role: string
        status: string
        created_at: string
      }>
    }>(`/v1/organisations/${encodeURIComponent(orgId)}/staff`),

  inviteOrganisationStaff: (
    orgId: string,
    payload: { name: string; email: string; phone: string; password: string; role: string },
  ) =>
    request<{
      user_id: string
      organisation_id: string
      name: string
      email: string
      role: string
      status: string
    }>(`/v1/organisations/${encodeURIComponent(orgId)}/staff`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  updateOrganisationMembership: (
    orgId: string,
    userId: string,
    payload: { role?: string; status?: string },
  ) =>
    request<{ user_id: string; organisation_id: string; role: string; status: string }>(
      `/v1/organisations/${encodeURIComponent(orgId)}/memberships/${encodeURIComponent(userId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    ),

  updateOrganisationBranding: (
    orgId: string,
    payload: {
      display_name?: string
      brand_primary_hex?: string
      brand_logo_key?: string | null
      support_footer_text?: string | null
    },
  ) =>
    request<{
      id: string
      name: string
      org_type: string
      status: string
      display_name: string
      brand_primary_hex: string
      brand_logo_key: string | null
      support_footer_text: string | null
    }>(`/v1/organisations/${encodeURIComponent(orgId)}/branding`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),

  listOrganisationClaims: (
    orgId: string,
    filters?: { triage_status?: string; delayed?: boolean; quarantined?: boolean },
  ) => {
    const params = new URLSearchParams()
    if (filters?.triage_status) params.set('triage_status', filters.triage_status)
    if (filters?.delayed !== undefined) params.set('delayed', String(filters.delayed))
    if (filters?.quarantined !== undefined) params.set('quarantined', String(filters.quarantined))
    const qs = params.toString()
    return request<{
      organisation_id: string
      total: number
      claims: Array<{
        claim_id: string
        organisation_id: string
        policy_reference: string
        vehicle_type: string
        vehicle_make_model: string | null
        status: string
        triage_outcome: 'fast_track' | 'desk_review' | 'field_survey'
        delayed_upload: boolean
        quarantined: boolean
        evidence_count: number
        on_behalf: {
          filer_user_id: string
          consent_status: string
          customer_phone_masked: string
        } | null
        created_at: string
      }>
    }>(`/v1/organisations/${encodeURIComponent(orgId)}/claims${qs ? `?${qs}` : ''}`)
  },

  createOnBehalfClaim: (
    orgId: string,
    payload: {
      customer_phone: string
      customer_email?: string
      policy_reference: string
      insurer_name?: string
      policy_type?: string
      incident_date: string
      incident_location: string
      vehicle_type: string
      vehicle_make_model?: string
      claimed_registration?: string
      damage_description: string
      language?: string
    },
  ) =>
    request<{
      claim_id: string
      organisation_id: string
      filer_user_id: string
      consent_status: string
      masked_phone: string
      consent_link: string
      link_token: string
      expires_at: string
      dev_otp_code?: string
    }>(`/v1/organisations/${encodeURIComponent(orgId)}/claims/on-behalf`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  verifyOnBehalfOtp: (
    claimId: string,
    payload: { link_token: string; otp_code: string; language?: string },
  ) =>
    request<{
      claim_id: string
      organisation_id?: string
      filer_user_id: string
      consent_status: string
      consent_ledger_id: string
      otp_reference?: string
      ledger_entry_seq: number | null
      consented_at?: string
      already_consented?: boolean
    }>(`/v1/organisations/on-behalf/${encodeURIComponent(claimId)}/verify-otp`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  downloadClaimExportBundle: async (claimId: string, version?: string): Promise<Blob> => {
    const qs = version ? `?version=${encodeURIComponent(version)}` : ''
    const resp = await fetch(`${BASE}/claims/${encodeURIComponent(claimId)}/export-bundle${qs}`, {
      method: 'GET',
      credentials: 'include',
      headers: buildAuthHeaders('GET'),
    })
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }))
      throw new Error(err.detail || `Bundle export failed (${resp.status})`)
    }
    return resp.blob()
  },
}
