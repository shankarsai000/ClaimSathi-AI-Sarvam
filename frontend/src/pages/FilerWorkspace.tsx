import React, { useEffect, useState, useCallback } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  Building2,
  Users,
  FilePlus2,
  Download,
  ShieldCheck,
  Palette,
  RefreshCw,
  CheckCircle2,
  AlertTriangle,
  KeyRound,
  X,
} from 'lucide-react'
import { api, getStoredUser } from '../api'
import type { UserProfile } from '../types'

type WorkspaceTab = 'claims' | 'on_behalf' | 'settings' | 'onboard'

interface OrgInfo {
  id: string
  name: string
  org_type: string
  status: string
  display_name: string
  brand_primary_hex: string
  brand_logo_key: string | null
  support_footer_text: string | null
  member_count?: number
}

interface StaffMember {
  user_id: string
  name: string
  email: string
  phone_masked: string
  role: string
  status: string
  created_at: string
}

interface OrgClaimRow {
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
}

const HEX_RE = /^#[0-9A-Fa-f]{6}$/

export default function FilerWorkspace() {
  const [searchParams] = useSearchParams()
  const [user, setUser] = useState<UserProfile | null>(getStoredUser())
  const [tab, setTab] = useState<WorkspaceTab>('claims')
  const [org, setOrg] = useState<OrgInfo | null>(null)
  const [claims, setClaims] = useState<OrgClaimRow[]>([])
  const [staff, setStaff] = useState<StaffMember[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  // Filters
  const [triageFilter, setTriageFilter] = useState('')
  const [delayedFilter, setDelayedFilter] = useState<string>('')
  const [quarantinedFilter, setQuarantinedFilter] = useState<string>('')
  const [downloadingId, setDownloadingId] = useState<string | null>(null)

  // On-behalf claim form
  const [obForm, setObForm] = useState({
    customer_phone: '',
    customer_email: '',
    policy_reference: '',
    insurer_name: 'Bharat General Insurance',
    policy_type: 'Comprehensive Motor Policy',
    incident_date: new Date().toISOString().slice(0, 10),
    incident_location: '',
    vehicle_type: 'four_wheeler',
    vehicle_make_model: '',
    claimed_registration: '',
    damage_description: '',
    language: 'en-IN',
  })

  // OTP Modal state
  const [otpModal, setOtpModal] = useState<{
    claimId: string
    linkToken: string
    maskedPhone?: string
    consentLink?: string
    devOtp?: string
    otpInput: string
    verifiedResult?: {
      filer_user_id: string
      otp_reference?: string
      ledger_entry_seq: number | null
    }
  } | null>(null)

  // Branding state
  const [brandForm, setBrandForm] = useState({
    display_name: '',
    brand_primary_hex: '#2563EB',
    brand_logo_key: '',
    support_footer_text: '',
  })

  // Staff invite state
  const [inviteForm, setInviteForm] = useState({
    name: '',
    email: '',
    phone: '',
    password: '',
    role: 'filer',
  })

  // Self-serve onboarding state
  const [onboardForm, setOnboardForm] = useState({
    org_name: '',
    org_type: 'garage' as 'garage' | 'fleet' | 'agent' | 'insurer' | 'surveyor_firm',
    admin_name: '',
    admin_email: '',
    admin_phone: '',
    password: '',
    brand_primary_hex: '#0F766E',
    support_footer_text: '',
  })

  const activeOrgId = user?.org_id || ''
  const userRole = (user?.role || '').toLowerCase()
  const isOrgAdmin = userRole === 'org_admin' || userRole === 'platform_admin'
  const canManageClaims = ['filer', 'adjuster', 'surveyor', 'reviewer', 'org_admin', 'platform_admin'].includes(userRole)
  const safeAccent = HEX_RE.test(org?.brand_primary_hex || '') ? (org?.brand_primary_hex as string) : '#2563EB'

  useEffect(() => {
    const onAuth = () => setUser(getStoredUser())
    window.addEventListener('claimsathi-auth-change', onAuth)
    return () => window.removeEventListener('claimsathi-auth-change', onAuth)
  }, [])

  // Support direct OTP verification link query parameters
  useEffect(() => {
    const cid = searchParams.get('on_behalf_claim')
    const token = searchParams.get('link_token')
    if (cid && token) {
      setOtpModal({
        claimId: cid,
        linkToken: token,
        otpInput: '',
      })
    }
  }, [searchParams])

  const loadWorkspaceData = useCallback(async () => {
    if (!activeOrgId) return
    setLoading(true)
    setError(null)
    try {
      const filters: { triage_status?: string; delayed?: boolean; quarantined?: boolean } = {}
      if (triageFilter) filters.triage_status = triageFilter
      if (delayedFilter === 'true') filters.delayed = true
      if (delayedFilter === 'false') filters.delayed = false
      if (quarantinedFilter === 'true') filters.quarantined = true
      if (quarantinedFilter === 'false') filters.quarantined = false

      const [orgRes, claimsRes, staffRes] = await Promise.all([
        api.getOrganisation(activeOrgId),
        api.listOrganisationClaims(activeOrgId, filters).catch(() => ({ organisation_id: activeOrgId, total: 0, claims: [] })),
        api.listOrganisationStaff(activeOrgId).catch(() => ({ organisation_id: activeOrgId, staff: [] })),
      ])
      setOrg(orgRes)
      setBrandForm({
        display_name: orgRes.display_name || orgRes.name,
        brand_primary_hex: orgRes.brand_primary_hex || '#2563EB',
        brand_logo_key: orgRes.brand_logo_key || '',
        support_footer_text: orgRes.support_footer_text || '',
      })
      setClaims(claimsRes.claims)
      setStaff(staffRes.staff)
    } catch (e: any) {
      setError(e?.message || 'Unable to load organisation workspace.')
    } finally {
      setLoading(false)
    }
  }, [activeOrgId, triageFilter, delayedFilter, quarantinedFilter])

  useEffect(() => {
    if (activeOrgId) {
      loadWorkspaceData()
    } else {
      setTab('onboard')
    }
  }, [activeOrgId, loadWorkspaceData])

  const handleDownloadBundle = async (claimId: string) => {
    setDownloadingId(claimId)
    setError(null)
    try {
      const blob = await api.downloadClaimExportBundle(claimId)
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `ClaimSathi_Bundle_${claimId}.zip`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
      setNotice(`Exported signed PDF/A-3B + canonical JSON + BSA Sec 63(4) ZIP bundle for ${claimId}.`)
    } catch (e: any) {
      setError(e?.message || 'Failed to download export bundle.')
    } finally {
      setDownloadingId(null)
    }
  }

  const handleCreateOnBehalf = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!activeOrgId) return
    setError(null)
    setNotice(null)
    try {
      const res = await api.createOnBehalfClaim(activeOrgId, {
        customer_phone: obForm.customer_phone,
        customer_email: obForm.customer_email || undefined,
        policy_reference: obForm.policy_reference,
        insurer_name: obForm.insurer_name,
        policy_type: obForm.policy_type,
        incident_date: obForm.incident_date,
        incident_location: obForm.incident_location,
        vehicle_type: obForm.vehicle_type,
        vehicle_make_model: obForm.vehicle_make_model || undefined,
        claimed_registration: obForm.claimed_registration || undefined,
        damage_description: obForm.damage_description,
        language: obForm.language,
      })
      setOtpModal({
        claimId: res.claim_id,
        linkToken: res.link_token,
        maskedPhone: res.masked_phone,
        consentLink: res.consent_link,
        devOtp: res.dev_otp_code,
        otpInput: res.dev_otp_code || '',
      })
      await loadWorkspaceData()
    } catch (err: any) {
      setError(err?.message || 'Could not initiate on-behalf claim.')
    }
  }

  const handleVerifyOtp = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!otpModal) return
    setError(null)
    try {
      const res = await api.verifyOnBehalfOtp(otpModal.claimId, {
        link_token: otpModal.linkToken,
        otp_code: otpModal.otpInput,
        language: obForm.language,
      })
      setOtpModal({
        ...otpModal,
        verifiedResult: {
          filer_user_id: res.filer_user_id,
          otp_reference: res.otp_reference,
          ledger_entry_seq: res.ledger_entry_seq,
        },
      })
      setNotice(`Customer OTP consent recorded in ledger (seq #${res.ledger_entry_seq ?? 'N/A'}) for ${otpModal.claimId}.`)
      await loadWorkspaceData()
    } catch (err: any) {
      setError(err?.message || 'OTP verification failed.')
    }
  }

  const handleSaveBranding = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!activeOrgId) return
    setError(null)
    setNotice(null)
    if (!HEX_RE.test(brandForm.brand_primary_hex)) {
      setError('Brand accent must be a valid 6-digit hex color (e.g. #0F766E).')
      return
    }
    try {
      const updated = await api.updateOrganisationBranding(activeOrgId, {
        display_name: brandForm.display_name,
        brand_primary_hex: brandForm.brand_primary_hex,
        brand_logo_key: brandForm.brand_logo_key || null,
        support_footer_text: brandForm.support_footer_text || null,
      })
      setOrg(updated)
      setNotice('Safe white-label branding updated (CSS variable applied, raw HTML/CSS blocked).')
    } catch (err: any) {
      setError(err?.message || 'Failed to update branding.')
    }
  }

  const handleInviteStaff = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!activeOrgId) return
    setError(null)
    setNotice(null)
    try {
      const added = await api.inviteOrganisationStaff(activeOrgId, inviteForm)
      setNotice(`Added ${added.name} (${added.role}) to ${org?.display_name || activeOrgId}.`)
      setInviteForm({ name: '', email: '', phone: '', password: '', role: 'filer' })
      await loadWorkspaceData()
    } catch (err: any) {
      setError(err?.message || 'Staff invite failed.')
    }
  }

  const handleUpdateMember = async (memberId: string, role?: string, status?: string) => {
    if (!activeOrgId) return
    setError(null)
    try {
      await api.updateOrganisationMembership(activeOrgId, memberId, { role, status })
      setNotice(`Updated membership for ${memberId}.`)
      await loadWorkspaceData()
    } catch (err: any) {
      setError(err?.message || 'Membership update failed.')
    }
  }

  const handleOnboardOrg = async (e: React.FormEvent) => {
    e.preventDefault()
    setError(null)
    setNotice(null)
    try {
      const res = await api.onboardOrganisation({
        ...onboardForm,
        support_footer_text: onboardForm.support_footer_text || undefined,
      })
      setUser(res.user)
      setOrg(res.organisation as OrgInfo)
      setNotice(`Organisation '${res.organisation.display_name}' onboarded! Signed in as org_admin.`)
      setTab('claims')
    } catch (err: any) {
      setError(err?.message || 'Organisation onboarding failed.')
    }
  }

  const triageBadge = (outcome: OrgClaimRow['triage_outcome']) => {
    if (outcome === 'fast_track') return 'bg-emerald-50 text-emerald-700 border-emerald-200'
    if (outcome === 'field_survey') return 'bg-amber-50 text-amber-800 border-amber-200'
    return 'bg-blue-50 text-blue-700 border-blue-200'
  }

  return (
    <div
      className="space-y-6"
      style={{ '--brand-accent': safeAccent } as React.CSSProperties}
    >
      {/* Tenant-branded Header */}
      <div className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div className="flex items-center gap-3.5">
          <div
            className="w-12 h-12 rounded-xl flex items-center justify-center text-white font-bold shadow-xs"
            style={{ backgroundColor: 'var(--brand-accent)' }}
          >
            <Building2 className="w-6 h-6" />
          </div>
          <div>
            <h1 className="text-xl font-bold text-gray-900">
              {org ? org.display_name : 'B2B Filer Workspace'}
            </h1>
            <p className="text-xs text-gray-500 mt-0.5">
              {org
                ? `${org.org_type.toUpperCase()} • ${org.id} • Role: ${userRole || 'member'} • ${org.member_count ?? staff.length} staff`
                : 'Self-serve onboarding for garages, fleets, agents, and surveyor firms.'}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          {activeOrgId && (
            <button
              type="button"
              onClick={loadWorkspaceData}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-gray-200 text-xs font-semibold text-gray-700 hover:bg-gray-50"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              Refresh
            </button>
          )}
          <span
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-semibold text-white"
            style={{ backgroundColor: 'var(--brand-accent)' }}
          >
            <ShieldCheck className="w-3.5 h-3.5" />
            Tenant Isolated (RLS)
          </span>
        </div>
      </div>

      {/* Feedback banners */}
      {error && (
        <div className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-xs text-red-700 flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}
      {notice && (
        <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-xs text-emerald-800 flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{notice}</span>
        </div>
      )}

      {/* Workspace Tabs */}
      <div className="flex items-center gap-2 border-b border-gray-200 overflow-x-auto pb-2">
        {[
          { id: 'claims' as WorkspaceTab, label: 'Org Claims', icon: ShieldCheck, show: Boolean(activeOrgId) },
          { id: 'on_behalf' as WorkspaceTab, label: 'File On Behalf (OTP)', icon: FilePlus2, show: Boolean(activeOrgId) && canManageClaims },
          { id: 'settings' as WorkspaceTab, label: 'Staff & Branding', icon: Users, show: Boolean(activeOrgId) },
          { id: 'onboard' as WorkspaceTab, label: 'Onboard New Org', icon: Building2, show: true },
        ]
          .filter((t) => t.show)
          .map(({ id, label, icon: Icon }) => (
            <button
              key={id}
              type="button"
              onClick={() => setTab(id)}
              className={`inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-semibold whitespace-nowrap transition-colors ${
                tab === id
                  ? 'text-white shadow-xs'
                  : 'bg-white border border-gray-200 text-gray-600 hover:bg-gray-50'
              }`}
              style={tab === id ? { backgroundColor: 'var(--brand-accent)' } : undefined}
            >
              <Icon className="w-3.5 h-3.5" />
              {label}
            </button>
          ))}
      </div>

      {/* TAB 1: Org Claims Table */}
      {tab === 'claims' && activeOrgId && (
        <div className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 space-y-4">
          <div className="flex flex-wrap items-center gap-3">
            <select
              value={triageFilter}
              onChange={(e) => setTriageFilter(e.target.value)}
              className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs font-medium text-gray-700"
            >
              <option value="">All Triage Outcomes</option>
              <option value="fast_track">Fast Track</option>
              <option value="desk_review">Desk Review</option>
              <option value="field_survey">Field Survey</option>
            </select>
            <select
              value={delayedFilter}
              onChange={(e) => setDelayedFilter(e.target.value)}
              className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs font-medium text-gray-700"
            >
              <option value="">Delayed Upload: Any</option>
              <option value="true">Delayed Only</option>
              <option value="false">On-Time Only</option>
            </select>
            <select
              value={quarantinedFilter}
              onChange={(e) => setQuarantinedFilter(e.target.value)}
              className="rounded-lg border border-gray-300 px-3 py-1.5 text-xs font-medium text-gray-700"
            >
              <option value="">Quarantine: Any</option>
              <option value="true">Quarantined Only</option>
              <option value="false">Clean Only</option>
            </select>
            <span className="ml-auto text-xs text-gray-500 font-semibold">
              {claims.length} claim{claims.length === 1 ? '' : 's'}
            </span>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="bg-gray-50 border-y border-gray-200 text-gray-600 uppercase tracking-wider text-[10px]">
                <tr>
                  <th className="py-2.5 px-3">Claim / Policy</th>
                  <th className="py-2.5 px-3">Vehicle</th>
                  <th className="py-2.5 px-3">Triage</th>
                  <th className="py-2.5 px-3">Flags</th>
                  <th className="py-2.5 px-3">Consent Attribution</th>
                  <th className="py-2.5 px-3 text-right">Export Bundle</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {claims.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="py-8 text-center text-gray-400">
                      No organisation claims match the active filters.
                    </td>
                  </tr>
                ) : (
                  claims.map((c) => (
                    <tr key={c.claim_id} className="hover:bg-gray-50/70">
                      <td className="py-3 px-3">
                        <div className="font-bold text-gray-900">{c.claim_id}</div>
                        <div className="text-[11px] text-gray-500">{c.policy_reference}</div>
                      </td>
                      <td className="py-3 px-3">
                        <div className="font-medium text-gray-800">{c.vehicle_make_model || c.vehicle_type}</div>
                        <div className="text-[11px] text-gray-500">{c.evidence_count} evidence file(s)</div>
                      </td>
                      <td className="py-3 px-3">
                        <span className={`inline-flex px-2 py-0.5 rounded-full border font-semibold text-[11px] ${triageBadge(c.triage_outcome)}`}>
                          {c.triage_outcome.replace('_', ' ')}
                        </span>
                      </td>
                      <td className="py-3 px-3 space-x-1">
                        {c.delayed_upload && (
                          <span className="inline-flex px-2 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-semibold">
                            Delayed
                          </span>
                        )}
                        {c.quarantined && (
                          <span className="inline-flex px-2 py-0.5 rounded bg-red-100 text-red-700 text-[10px] font-semibold">
                            Quarantined
                          </span>
                        )}
                        {!c.delayed_upload && !c.quarantined && (
                          <span className="text-gray-400 text-[11px]">Clean</span>
                        )}
                      </td>
                      <td className="py-3 px-3">
                        {c.on_behalf ? (
                          <div>
                            <span
                              className={`inline-flex px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                                c.on_behalf.consent_status === 'consented'
                                  ? 'bg-emerald-100 text-emerald-800'
                                  : 'bg-amber-100 text-amber-800'
                              }`}
                            >
                              {c.on_behalf.consent_status}
                            </span>
                            <div className="text-[10px] text-gray-500 mt-0.5">
                              Filer: {c.on_behalf.filer_user_id} • {c.on_behalf.customer_phone_masked}
                            </div>
                          </div>
                        ) : (
                          <span className="text-gray-400 text-[11px]">Direct claimant</span>
                        )}
                      </td>
                      <td className="py-3 px-3 text-right">
                        <button
                          type="button"
                          disabled={downloadingId === c.claim_id}
                          onClick={() => handleDownloadBundle(c.claim_id)}
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[11px] font-semibold text-white disabled:opacity-60"
                          style={{ backgroundColor: 'var(--brand-accent)' }}
                        >
                          <Download className="w-3.5 h-3.5" />
                          {downloadingId === c.claim_id ? 'Bundling...' : 'ZIP Bundle'}
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 2: File On Behalf */}
      {tab === 'on_behalf' && activeOrgId && canManageClaims && (
        <form
          onSubmit={handleCreateOnBehalf}
          className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 space-y-4"
        >
          <div>
            <h2 className="text-sm font-bold text-gray-900">File Claim On Behalf of Vehicle Owner</h2>
            <p className="text-xs text-gray-500">
              Creates the claim in <code>awaiting_customer_otp_consent</code> status and sends a single-use OTP link.
              Ledger consent is attributed to both your filer ID and the customer OTP reference.
            </p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Customer Phone *</span>
              <input
                required
                value={obForm.customer_phone}
                onChange={(e) => setObForm({ ...obForm, customer_phone: e.target.value })}
                placeholder="+919876543210"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Customer Email</span>
              <input
                value={obForm.customer_email}
                onChange={(e) => setObForm({ ...obForm, customer_email: e.target.value })}
                placeholder="owner@example.com"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Policy Reference *</span>
              <input
                required
                value={obForm.policy_reference}
                onChange={(e) => setObForm({ ...obForm, policy_reference: e.target.value })}
                placeholder="POL-IND-2026-001"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Registration Plate</span>
              <input
                value={obForm.claimed_registration}
                onChange={(e) => setObForm({ ...obForm, claimed_registration: e.target.value })}
                placeholder="KA03AB1234"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Incident Date *</span>
              <input
                required
                type="date"
                value={obForm.incident_date}
                onChange={(e) => setObForm({ ...obForm, incident_date: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Incident Location *</span>
              <input
                required
                value={obForm.incident_location}
                onChange={(e) => setObForm({ ...obForm, incident_location: e.target.value })}
                placeholder="Bengaluru Indiranagar"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Vehicle Type</span>
              <select
                value={obForm.vehicle_type}
                onChange={(e) => setObForm({ ...obForm, vehicle_type: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              >
                <option value="four_wheeler">Four Wheeler</option>
                <option value="two_wheeler">Two Wheeler</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Make / Model</span>
              <input
                value={obForm.vehicle_make_model}
                onChange={(e) => setObForm({ ...obForm, vehicle_make_model: e.target.value })}
                placeholder="Maruti Suzuki Baleno"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
          </div>
          <label className="block space-y-1 text-xs">
            <span className="font-semibold text-gray-700">Damage Description *</span>
            <textarea
              required
              rows={3}
              value={obForm.damage_description}
              onChange={(e) => setObForm({ ...obForm, damage_description: e.target.value })}
              placeholder="Describe observed damage and incident summary..."
              className="w-full rounded-lg border border-gray-300 px-3 py-2"
            />
          </label>
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-bold text-white"
            style={{ backgroundColor: 'var(--brand-accent)' }}
          >
            <KeyRound className="w-4 h-4" />
            Create On-Behalf Claim & Send OTP Link
          </button>
        </form>
      )}

      {/* TAB 3: Staff & Safe White-Label Branding */}
      {tab === 'settings' && activeOrgId && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Branding Card */}
          <form
            onSubmit={handleSaveBranding}
            className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 space-y-4 text-xs"
          >
            <div className="flex items-center gap-2">
              <Palette className="w-4 h-4 text-gray-700" />
              <h2 className="text-sm font-bold text-gray-900">Safe White-Label Branding</h2>
            </div>
            <p className="text-gray-500">
              Applies tenant accent via CSS variable <code>--brand-accent</code>. Raw HTML/CSS and javascript: URLs are strictly rejected.
            </p>
            <label className="block space-y-1">
              <span className="font-semibold text-gray-700">Display Name</span>
              <input
                disabled={!isOrgAdmin}
                value={brandForm.display_name}
                onChange={(e) => setBrandForm({ ...brandForm, display_name: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2 disabled:bg-gray-50"
              />
            </label>
            <div className="flex items-center gap-3">
              <label className="space-y-1 flex-1">
                <span className="font-semibold text-gray-700">Brand Accent Hex</span>
                <input
                  disabled={!isOrgAdmin}
                  value={brandForm.brand_primary_hex}
                  onChange={(e) => setBrandForm({ ...brandForm, brand_primary_hex: e.target.value })}
                  placeholder="#0F766E"
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 font-mono disabled:bg-gray-50"
                />
              </label>
              <input
                type="color"
                disabled={!isOrgAdmin}
                value={HEX_RE.test(brandForm.brand_primary_hex) ? brandForm.brand_primary_hex : '#2563EB'}
                onChange={(e) => setBrandForm({ ...brandForm, brand_primary_hex: e.target.value.toUpperCase() })}
                className="w-10 h-10 mt-5 rounded border border-gray-300 cursor-pointer"
              />
            </div>
            <label className="block space-y-1">
              <span className="font-semibold text-gray-700">Logo S3 Key or HTTPS URL</span>
              <input
                disabled={!isOrgAdmin}
                value={brandForm.brand_logo_key}
                onChange={(e) => setBrandForm({ ...brandForm, brand_logo_key: e.target.value })}
                placeholder="brands/my-garage/logo.png"
                className="w-full rounded-lg border border-gray-300 px-3 py-2 disabled:bg-gray-50"
              />
            </label>
            <label className="block space-y-1">
              <span className="font-semibold text-gray-700">Support Footer Text</span>
              <input
                disabled={!isOrgAdmin}
                value={brandForm.support_footer_text}
                onChange={(e) => setBrandForm({ ...brandForm, support_footer_text: e.target.value })}
                placeholder="24x7 Claims Assistance Desk"
                className="w-full rounded-lg border border-gray-300 px-3 py-2 disabled:bg-gray-50"
              />
            </label>
            {isOrgAdmin && (
              <button
                type="submit"
                className="px-4 py-2 rounded-lg text-xs font-bold text-white"
                style={{ backgroundColor: 'var(--brand-accent)' }}
              >
                Save Safe Branding
              </button>
            )}
          </form>

          {/* Staff Management Card */}
          <div className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 space-y-4 text-xs">
            <div className="flex items-center gap-2">
              <Users className="w-4 h-4 text-gray-700" />
              <h2 className="text-sm font-bold text-gray-900">Organisation Staff ({staff.length})</h2>
            </div>

            <div className="divide-y divide-gray-100 border border-gray-200 rounded-xl overflow-hidden">
              {staff.map((m) => (
                <div key={m.user_id} className="p-3 flex items-center justify-between gap-2 bg-white">
                  <div>
                    <div className="font-bold text-gray-900">{m.name}</div>
                    <div className="text-[11px] text-gray-500">
                      {m.email} • {m.phone_masked}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    {isOrgAdmin ? (
                      <>
                        <select
                          value={m.role}
                          onChange={(e) => handleUpdateMember(m.user_id, e.target.value, undefined)}
                          className="rounded border border-gray-300 px-2 py-1 text-[11px]"
                        >
                          <option value="filer">filer</option>
                          <option value="adjuster">adjuster</option>
                          <option value="surveyor">surveyor</option>
                          <option value="reviewer">reviewer</option>
                          <option value="org_admin">org_admin</option>
                          <option value="auditor_readonly">auditor_readonly</option>
                        </select>
                        <button
                          type="button"
                          onClick={() =>
                            handleUpdateMember(m.user_id, undefined, m.status === 'active' ? 'suspended' : 'active')
                          }
                          className={`px-2 py-1 rounded text-[10px] font-semibold ${
                            m.status === 'active'
                              ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                              : 'bg-red-50 text-red-700 border border-red-200'
                          }`}
                        >
                          {m.status}
                        </button>
                      </>
                    ) : (
                      <span className="px-2 py-0.5 rounded bg-gray-100 text-gray-700 text-[11px] font-semibold">
                        {m.role} ({m.status})
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>

            {isOrgAdmin && (
              <form onSubmit={handleInviteStaff} className="pt-3 border-t border-gray-100 space-y-2.5">
                <div className="font-bold text-gray-800">Invite Staff Member</div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  <input
                    required
                    placeholder="Full Name"
                    value={inviteForm.name}
                    onChange={(e) => setInviteForm({ ...inviteForm, name: e.target.value })}
                    className="rounded-lg border border-gray-300 px-2.5 py-1.5"
                  />
                  <input
                    required
                    type="email"
                    placeholder="staff@garage.example"
                    value={inviteForm.email}
                    onChange={(e) => setInviteForm({ ...inviteForm, email: e.target.value })}
                    className="rounded-lg border border-gray-300 px-2.5 py-1.5"
                  />
                  <input
                    required
                    placeholder="+919800001111"
                    value={inviteForm.phone}
                    onChange={(e) => setInviteForm({ ...inviteForm, phone: e.target.value })}
                    className="rounded-lg border border-gray-300 px-2.5 py-1.5"
                  />
                  <input
                    required
                    type="password"
                    placeholder="Temporary Password"
                    value={inviteForm.password}
                    onChange={(e) => setInviteForm({ ...inviteForm, password: e.target.value })}
                    className="rounded-lg border border-gray-300 px-2.5 py-1.5"
                  />
                </div>
                <div className="flex items-center gap-2">
                  <select
                    value={inviteForm.role}
                    onChange={(e) => setInviteForm({ ...inviteForm, role: e.target.value })}
                    className="rounded-lg border border-gray-300 px-2.5 py-1.5"
                  >
                    <option value="filer">filer</option>
                    <option value="adjuster">adjuster</option>
                    <option value="surveyor">surveyor</option>
                    <option value="reviewer">reviewer</option>
                    <option value="org_admin">org_admin</option>
                    <option value="auditor_readonly">auditor_readonly</option>
                  </select>
                  <button
                    type="submit"
                    className="px-3.5 py-1.5 rounded-lg text-xs font-bold text-white"
                    style={{ backgroundColor: 'var(--brand-accent)' }}
                  >
                    Invite Staff
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      )}

      {/* TAB 4: Self-Serve Org Onboarding */}
      {tab === 'onboard' && (
        <form
          onSubmit={handleOnboardOrg}
          className="bg-white rounded-2xl border border-gray-200 shadow-xs p-5 space-y-4 text-xs"
        >
          <div>
            <h2 className="text-sm font-bold text-gray-900">Self-Serve B2B Organisation Onboarding</h2>
            <p className="text-gray-500">
              Creates a dedicated RLS-isolated tenant workspace and founding <code>org_admin</code> account.
            </p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Organisation Name *</span>
              <input
                required
                value={onboardForm.org_name}
                onChange={(e) => setOnboardForm({ ...onboardForm, org_name: e.target.value })}
                placeholder="Apex Certified Garage"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Organisation Type</span>
              <select
                value={onboardForm.org_type}
                onChange={(e) => setOnboardForm({ ...onboardForm, org_type: e.target.value as any })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              >
                <option value="garage">Garage / Workshop</option>
                <option value="fleet">Fleet Operator</option>
                <option value="agent">Insurance Agent</option>
                <option value="surveyor_firm">Surveyor Firm</option>
                <option value="insurer">Insurer Desk</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Admin Name *</span>
              <input
                required
                value={onboardForm.admin_name}
                onChange={(e) => setOnboardForm({ ...onboardForm, admin_name: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Admin Email *</span>
              <input
                required
                type="email"
                value={onboardForm.admin_email}
                onChange={(e) => setOnboardForm({ ...onboardForm, admin_email: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Admin Phone *</span>
              <input
                required
                value={onboardForm.admin_phone}
                onChange={(e) => setOnboardForm({ ...onboardForm, admin_phone: e.target.value })}
                placeholder="+919800001001"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Password *</span>
              <input
                required
                type="password"
                value={onboardForm.password}
                onChange={(e) => setOnboardForm({ ...onboardForm, password: e.target.value })}
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Brand Accent Hex</span>
              <input
                value={onboardForm.brand_primary_hex}
                onChange={(e) => setOnboardForm({ ...onboardForm, brand_primary_hex: e.target.value })}
                placeholder="#0F766E"
                className="w-full rounded-lg border border-gray-300 px-3 py-2 font-mono"
              />
            </label>
            <label className="space-y-1">
              <span className="font-semibold text-gray-700">Support Footer Text</span>
              <input
                value={onboardForm.support_footer_text}
                onChange={(e) => setOnboardForm({ ...onboardForm, support_footer_text: e.target.value })}
                placeholder="Apex Claims Support Desk"
                className="w-full rounded-lg border border-gray-300 px-3 py-2"
              />
            </label>
          </div>
          <button
            type="submit"
            className="px-4 py-2 rounded-lg text-xs font-bold text-white"
            style={{ backgroundColor: 'var(--brand-accent)' }}
          >
            Create Organisation Workspace
          </button>
        </form>
      )}

      {/* Footer note */}
      {org?.support_footer_text && (
        <div className="text-center text-[11px] text-gray-500 border-t border-gray-200 pt-3">
          {org.support_footer_text}
        </div>
      )}

      {/* Customer OTP Consent Modal */}
      {otpModal && (
        <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-xl max-w-md w-full p-5 space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-bold text-gray-900">Customer OTP Consent Verification</h3>
              <button
                type="button"
                onClick={() => setOtpModal(null)}
                className="p-1 rounded hover:bg-gray-100 text-gray-500"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <p className="text-xs text-gray-600">
              Claim <strong>{otpModal.claimId}</strong>
              {otpModal.maskedPhone ? ` for ${otpModal.maskedPhone}` : ''} is awaiting customer OTP consent.
            </p>
            {otpModal.devOtp && (
              <div className="rounded-lg bg-amber-50 border border-amber-200 px-3 py-2 text-[11px] text-amber-900">
                Non-production dev OTP: <strong className="font-mono">{otpModal.devOtp}</strong>
              </div>
            )}
            {otpModal.verifiedResult ? (
              <div className="rounded-xl bg-emerald-50 border border-emerald-200 p-3 text-xs text-emerald-900 space-y-1">
                <div className="font-bold">Consent Recorded in Immutable Evidence Ledger</div>
                <div>Ledger Seq: #{otpModal.verifiedResult.ledger_entry_seq ?? 'N/A'}</div>
                <div>Filer User ID: {otpModal.verifiedResult.filer_user_id}</div>
                <div>Customer OTP Ref: {otpModal.verifiedResult.otp_reference}</div>
              </div>
            ) : (
              <form onSubmit={handleVerifyOtp} className="space-y-3 text-xs">
                <label className="block space-y-1">
                  <span className="font-semibold text-gray-700">Customer 6-digit OTP</span>
                  <input
                    required
                    value={otpModal.otpInput}
                    onChange={(e) => setOtpModal({ ...otpModal, otpInput: e.target.value })}
                    placeholder="Enter OTP"
                    className="w-full rounded-lg border border-gray-300 px-3 py-2 font-mono"
                  />
                </label>
                <button
                  type="submit"
                  className="w-full py-2 rounded-lg text-xs font-bold text-white"
                  style={{ backgroundColor: 'var(--brand-accent)' }}
                >
                  Verify Customer OTP & Record Ledger Consent
                </button>
              </form>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
