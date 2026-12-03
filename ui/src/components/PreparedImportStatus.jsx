import React, { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from './ui/button'
import { useAuth } from '../auth/AuthProvider'
import { fetchJson } from '../lib/pipelineUi'
import useImportStatus from '../hooks/useImportStatus'

const LABELS = {
  prepared: 'Saved — publication not started', queued: 'Queued for DEV indexing',
  indexing: 'Indexing and verifying', start_unknown: 'Workflow start unconfirmed',
  failed: 'Import failed', cleanup_failed: 'Import failed — cleanup required', verified: 'Import verified',
}

export default function PreparedImportStatus({ doc, onRefresh }) {
  const { hasPermission } = useAuth()
  const [revision, setRevision] = useState(0)
  const { receipt, error } = useImportStatus(doc.workflow_id, fetchJson, revision)
  const [busy, setBusy] = useState(false)
  const [retryError, setRetryError] = useState('')
  const sending = useRef(false)
  const active = useRef(true)
  const request = useRef(null)
  const refreshDocument = useRef(onRefresh)
  refreshDocument.current = onRefresh
  useEffect(() => {
    if (receipt && ['verified', 'failed', 'cleanup_failed'].includes(receipt.import_status)) refreshDocument.current()
  }, [receipt?.import_status, receipt?.job_id, receipt?.query_enabled])
  useEffect(() => {
    active.current = true
    return () => { active.current = false; request.current?.abort() }
  }, [])
  async function retry() {
    if (sending.current) return
    sending.current = true
    setBusy(true)
    setRetryError('')
    request.current = new AbortController()
    try {
      await fetchJson(`/documents/${encodeURIComponent(doc.workflow_id)}/retry-import`, { method: 'POST', signal: request.current.signal })
    } catch (failure) { if (active.current) setRetryError(failure.message) }
    finally {
      if (active.current) { setRevision(value => value + 1); onRefresh(); setBusy(false) }
      sending.current = false
    }
  }
  const running = receipt && ['queued', 'indexing'].includes(receipt.import_status)
  const canRetry = receipt && !doc.is_disabled && !running && hasPermission('upload') && doc.available_actions?.includes('retry_import')
  return <section aria-label="Prepared import status" className="shrink-0 max-h-56 overflow-auto border-b border-border p-3 space-y-2 text-sm" aria-live="polite">
    <p className="font-medium">{busy ? 'Requesting import retry…' : receipt ? LABELS[receipt.import_status] : error ? 'Import status unavailable' : 'Checking import status…'}</p>
    {receipt && <p>{receipt.import_status === 'verified' && receipt.query_enabled && !doc.is_disabled ? 'Verified for DEV search.' : 'Search publication is not currently confirmed.'}</p>}
    {receipt?.runtime_unavailable && <p>Workflow service is unavailable. Showing the last known status.</p>}
    {receipt?.cleanup_required && <p>Some records may remain in the index. Retry to clean and republish this import.</p>}
    {(error || retryError || receipt?.error_message) && <p role="alert" className="text-destructive whitespace-pre-wrap break-words">{retryError || error || receipt.error_message}</p>}
    <div className="flex flex-wrap items-center gap-3">
      {canRetry && <Button type="button" size="sm" disabled={busy} onClick={retry}>Retry DEV import</Button>}
      <Link className="underline" to={`/documents/${encodeURIComponent(doc.workflow_id)}?tab=debug`}>View job history{receipt?.job_id ? ` (#${receipt.job_id})` : ''}</Link>
      <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setRevision(value => value + 1)}>Refresh status</Button>
    </div>
  </section>
}
