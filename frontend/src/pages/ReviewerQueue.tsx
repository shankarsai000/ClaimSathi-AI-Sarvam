import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, CheckCircle2, ClipboardCheck, Download, ShieldAlert, X } from 'lucide-react'
import { api } from '../api'

interface QueueItem {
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
  created_at: string
}

interface Metrics {
  total_overrides: number
  false_positive_overrides: number
  false_negative_overrides: number
  fp_rate: number
  fn_rate: number
  pending_golden_export_count: number
}

const OUTCOME_BADGE: Record<QueueItem['triage_outcome'], string> = {
  field_survey: 'bg-rose-50 text-rose-700 border-rose-200',
  desk_review: 'bg-amber-50 text-amber-700 border-amber-200',
  fast_track: 'bg-emerald-50 text-emerald-700 border-emerald-200',
}

const CONSISTENCY_BADGE: Record<QueueItem['story_consistency'], string> = {
  inconsistent: 'bg-rose-50 text-rose-700 border-rose-200',
  unclear: 'bg-amber-50 text-amber-700 border-amber-200',
  consistent: 'bg-emerald-50 text-emerald-700 border-emerald-200',
}

export default function ReviewerQueue() {
  const [items, setItems] = useState<QueueItem[]>([])
  const [metrics, setMetrics] = useState<Metrics | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [exportMsg, setExportMsg] = useState<string | null>(null)

  const [selected, setSelected] = useState<QueueItem | null>(null)
  const [newDecision, setNewDecision] = useState('desk_review')
  const [reasonCode, setReasonCode] = useState('FALSE_POSITIVE_GENUINE_DAMAGE')
  const [note, setNote] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const loadData = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [qRes, mRes] = await Promise.all([api.getReviewerQueue(), api.getReviewerMetrics()])
      setItems(qRes.queue)
      setMetrics(mRes)
    } catch (err: any) {
      setError(err?.message || 'Unable to load reviewer queue (reviewer/adjuster role required).')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadData()
  }, [loadData])

  const openOverride = (item: QueueItem) => {
    setSelected(item)
    setNewDecision(item.triage_outcome === 'field_survey' ? 'desk_review' : 'fast_track')
    setReasonCode('FALSE_POSITIVE_GENUINE_DAMAGE')
    setNote('')
  }

  const handleSubmitOverride = async () => {
    if (!selected || note.trim().length < 3) return
    setSubmitting(true)
    try {
      await api.submitReviewerOverride(selected.claim_id, {
        new_decision: newDecision,
        reason_code: reasonCode,
        note: note.trim(),
        ai_original_outcome: selected.triage_outcome,
      })
      setSelected(null)
      await loadData()
    } catch (err: any) {
      setError(err?.message || 'Failed to save override.')
    } finally {
      setSubmitting(false)
    }
  }

  const handleExport = async () => {
    setExportMsg(null)
    try {
      const res = await api.exportReviewerOverrides()
      setExportMsg(
        res.exported_count > 0
          ? `Exported ${res.exported_count} anonymized override(s) to ${res.output_file}.`
          : 'No unexported override records pending.'
      )
      await loadData()
    } catch (err: any) {
      setError(err?.message || 'Failed to export overrides.')
    }
  }

  return (
    <div className="max-w-[1440px] mx-auto px-4 sm:px-6 py-6 space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2">
            <ClipboardCheck className="w-6 h-6 text-brand-600" />
            Reviewer Work Queue
          </h1>
          <p className="text-sm text-gray-600 mt-1">
            Risk-ordered triage queue powered by versioned decision rules (<code className="text-xs bg-gray-100 px-1 rounded">triage_table_v1.yaml</code>).
          </p>
        </div>
        <button
          type="button"
          onClick={handleExport}
          className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-brand-600 text-white text-sm font-semibold hover:bg-brand-700 transition-colors"
        >
          <Download className="w-4 h-4" />
          Export Overrides to Staging JSONL
        </button>
      </div>

      <div className="rounded-xl border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-900 flex items-center gap-2">
        <CheckCircle2 className="w-4 h-4 text-blue-600 shrink-0" />
        <span>
          <strong>Zero Automated Decline:</strong> Automation outputs only{' '}
          <code>fast_track</code>, <code>desk_review</code>, or <code>field_survey</code>. Only an authorised human adjuster may decline a claim with a recorded reason.
        </span>
      </div>

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800 flex items-center gap-2">
          <ShieldAlert className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      {exportMsg && (
        <div className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
          {exportMsg}
        </div>
      )}

      {metrics && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
          <div className="bg-white rounded-xl border border-gray-200 p-4">
            <div className="text-xs font-semibold text-gray-500 uppercase">Total Overrides</div>
            <div className="text-2xl font-bold text-gray-900 mt-1">{metrics.total_overrides}</div>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4">
            <div className="text-xs font-semibold text-gray-500 uppercase">False-Positive Rate</div>
            <div className="text-2xl font-bold text-amber-700 mt-1">{(metrics.fp_rate * 100).toFixed(1)}%</div>
            <div className="text-xs text-gray-500">{metrics.false_positive_overrides} override(s)</div>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4">
            <div className="text-xs font-semibold text-gray-500 uppercase">False-Negative Rate</div>
            <div className="text-2xl font-bold text-rose-700 mt-1">{(metrics.fn_rate * 100).toFixed(1)}%</div>
            <div className="text-xs text-gray-500">{metrics.false_negative_overrides} override(s)</div>
          </div>
          <div className="bg-white rounded-xl border border-gray-200 p-4">
            <div className="text-xs font-semibold text-gray-500 uppercase">Pending Golden Export</div>
            <div className="text-2xl font-bold text-brand-700 mt-1">{metrics.pending_golden_export_count}</div>
          </div>
        </div>
      )}

      <div className="bg-white rounded-xl border border-gray-200 overflow-x-auto shadow-xs">
        <table className="min-w-full divide-y divide-gray-200 text-sm">
          <thead className="bg-gray-50">
            <tr>
              <th className="px-4 py-3 text-left font-semibold text-gray-600">Risk</th>
              <th className="px-4 py-3 text-left font-semibold text-gray-600">Claim</th>
              <th className="px-4 py-3 text-left font-semibold text-gray-600">Triage Outcome</th>
              <th className="px-4 py-3 text-left font-semibold text-gray-600">Story Check</th>
              <th className="px-4 py-3 text-left font-semibold text-gray-600">Reasons</th>
              <th className="px-4 py-3 text-right font-semibold text-gray-600">Action</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {loading ? (
              <tr>
                <td colSpan={6} className="px-4 py-8 text-center text-gray-500">
                  Loading risk-ordered queue...
                </td>
              </tr>
            ) : items.length === 0 ? (
              <tr>
                <td colSpan={6} className="px-4 py-8 text-center text-gray-500">
                  No claims currently queued for this organisation.
                </td>
              </tr>
            ) : (
              items.map((item) => (
                <tr key={item.claim_id} className="hover:bg-gray-50/70">
                  <td className="px-4 py-3 font-bold text-gray-900 whitespace-nowrap">
                    {item.composite_risk_score.toFixed(1)}
                  </td>
                  <td className="px-4 py-3">
                    <Link to={`/claims/${item.claim_id}`} className="font-semibold text-brand-700 hover:underline">
                      {item.claim_id}
                    </Link>
                    <div className="text-xs text-gray-500">
                      {item.vehicle_make_model || item.vehicle_type} · {item.evidence_count} file(s)
                    </div>
                  </td>
                  <td className="px-4 py-3 whitespace-nowrap">
                    <span className={`px-2.5 py-1 rounded-full text-xs font-semibold border ${OUTCOME_BADGE[item.triage_outcome]}`}>
                      {item.triage_outcome}
                    </span>
                  </td>
                  <td className="px-4 py-3 whitespace-nowrap">
                    <span className={`px-2.5 py-1 rounded-full text-xs font-semibold border ${CONSISTENCY_BADGE[item.story_consistency]}`}>
                      {item.story_consistency}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-xs text-gray-600 max-w-md">
                    <div className="flex flex-wrap gap-1 mb-1">
                      {item.reason_codes.map((code) => (
                        <code key={code} className="px-1.5 py-0.5 bg-gray-100 rounded text-[11px] text-gray-700">
                          {code}
                        </code>
                      ))}
                    </div>
                    {item.reasons[0]}
                  </td>
                  <td className="px-4 py-3 text-right whitespace-nowrap">
                    <button
                      type="button"
                      onClick={() => openOverride(item)}
                      className="px-3 py-1.5 rounded-lg border border-brand-200 text-brand-700 text-xs font-semibold hover:bg-brand-50"
                    >
                      Override ({item.override_count})
                    </button>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {selected && (
        <div className="fixed inset-0 z-50 bg-black/40 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-xl max-w-lg w-full p-6 space-y-4">
            <div className="flex items-start justify-between">
              <div>
                <h2 className="text-lg font-bold text-gray-900 flex items-center gap-2">
                  <AlertTriangle className="w-5 h-5 text-amber-600" />
                  Record Reviewer Override — {selected.claim_id}
                </h2>
                <p className="text-xs text-gray-500 mt-0.5">
                  AI triage outcome: <strong>{selected.triage_outcome}</strong> (logged to immutable ledger + anonymized dataset feedback).
                </p>
              </div>
              <button type="button" onClick={() => setSelected(null)} className="text-gray-400 hover:text-gray-600">
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="space-y-3">
              <div>
                <label className="block text-xs font-semibold text-gray-700 mb-1">Human Decision</label>
                <select
                  value={newDecision}
                  onChange={(e) => setNewDecision(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm"
                >
                  <option value="fast_track">fast_track</option>
                  <option value="desk_review">desk_review</option>
                  <option value="field_survey">field_survey</option>
                  <option value="closed_declined_human">closed_declined_human (human adjuster only)</option>
                </select>
              </div>

              <div>
                <label className="block text-xs font-semibold text-gray-700 mb-1">Reason Code</label>
                <select
                  value={reasonCode}
                  onChange={(e) => setReasonCode(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm"
                >
                  <option value="FALSE_POSITIVE_GENUINE_DAMAGE">FALSE_POSITIVE_GENUINE_DAMAGE</option>
                  <option value="FALSE_NEGATIVE_MISSED_RISK">FALSE_NEGATIVE_MISSED_RISK</option>
                  <option value="SURVEYOR_ESCALATION">SURVEYOR_ESCALATION</option>
                  <option value="POLICY_COVERAGE_REVIEW">POLICY_COVERAGE_REVIEW</option>
                  <option value="STORY_VERIFIED_BY_PHONE">STORY_VERIFIED_BY_PHONE</option>
                </select>
              </div>

              <div>
                <label className="block text-xs font-semibold text-gray-700 mb-1">Reviewer Note (PII scrubbed on export)</label>
                <textarea
                  rows={3}
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  placeholder="Explain the human review rationale..."
                  className="w-full rounded-lg border border-gray-300 px-3 py-2 text-sm"
                />
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => setSelected(null)}
                className="px-4 py-2 rounded-lg border border-gray-300 text-sm font-semibold text-gray-700 hover:bg-gray-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={submitting || note.trim().length < 3}
                onClick={handleSubmitOverride}
                className="px-4 py-2 rounded-lg bg-brand-600 text-white text-sm font-semibold hover:bg-brand-700 disabled:opacity-50"
              >
                {submitting ? 'Saving...' : 'Save Override'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
