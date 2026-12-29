import type { ClaimStatusType } from '../types'

const styles: Record<string, string> = {
  draft: 'bg-gray-100 text-gray-700',
  intake_in_progress: 'bg-yellow-100 text-yellow-800',
  intake_confirmed: 'bg-emerald-100 text-emerald-800',
  evidence_pending: 'bg-amber-100 text-amber-800',
  verification_in_progress: 'bg-indigo-100 text-indigo-800',
  dossier_ready: 'bg-purple-100 text-purple-800',
  queued_for_submission: 'bg-sky-100 text-sky-800',
  submitted_to_insurer: 'bg-blue-100 text-blue-800',
  acknowledged_by_insurer: 'bg-cyan-100 text-cyan-800',
  under_surveyor_review: 'bg-violet-100 text-violet-800',
  approved_for_settlement: 'bg-green-100 text-green-800',
  requires_action: 'bg-orange-100 text-orange-800',
  closed_declined_human: 'bg-rose-100 text-rose-800',
  withdrawn: 'bg-slate-100 text-slate-700',
  // Legacy aliases
  evidence_screened: 'bg-indigo-100 text-indigo-800',
  pending_info: 'bg-yellow-100 text-yellow-800',
  confirmed: 'bg-emerald-100 text-emerald-800',
  dossier_generated: 'bg-purple-100 text-purple-800',
  report_generated: 'bg-purple-100 text-purple-800',
  submitted: 'bg-blue-100 text-blue-800',
  archived: 'bg-slate-100 text-slate-700',
}

const labels: Record<string, string> = {
  draft: 'Draft',
  intake_in_progress: 'Intake In Progress',
  intake_confirmed: 'Intake Confirmed',
  evidence_pending: 'Evidence Pending',
  verification_in_progress: 'Verification In Progress',
  dossier_ready: 'Dossier Ready',
  queued_for_submission: 'Queued For Submission',
  submitted_to_insurer: 'Submitted To Insurer',
  acknowledged_by_insurer: 'Acknowledged By Insurer',
  under_surveyor_review: 'Under Surveyor Review',
  approved_for_settlement: 'Approved For Settlement',
  requires_action: 'Requires Action',
  closed_declined_human: 'Declined (Human Review)',
  withdrawn: 'Withdrawn',
  // Legacy aliases
  evidence_screened: 'Evidence Screened',
  pending_info: 'Pending Info',
  confirmed: 'Customer Confirmed',
  dossier_generated: 'Dossier Ready',
  report_generated: 'Dossier Ready',
  submitted: 'Submitted (Mock Gateway)',
  archived: 'Archived Vault',
}

export default function StatusBadge({ status }: { status: ClaimStatusType }) {
  const style = styles[status] || styles.draft
  const label = labels[status] || status
  return (
    <span className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-semibold ${style}`}>
      {label}
    </span>
  )
}
