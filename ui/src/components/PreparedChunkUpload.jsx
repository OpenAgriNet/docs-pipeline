import React, { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '../auth/AuthProvider'
import { Button } from './ui/button'
import { fetchJson } from '../lib/pipelineUi'
import CsvTransferHelp from './CsvTransferHelp'

const INPUT_CLASS = 'w-full rounded-md border border-border bg-background px-3 py-2 text-sm'
const CHUNK_LIMIT = 25 * 1024 * 1024
const PDF_LIMIT = 100 * 1024 * 1024

export default function PreparedChunkUpload({ onBusyChange }) {
  const { hasPermission, instances } = useAuth()
  const navigate = useNavigate()
  const [instance, setInstance] = useState(instances.length === 1 ? instances[0] : '')
  const [filename, setFilename] = useState('')
  const [documentId, setDocumentId] = useState('')
  const [chunks, setChunks] = useState(null)
  const [pdf, setPdf] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [savedWorkflow, setSavedWorkflow] = useState('')
  const sending = useRef(false)
  const active = useRef(true)
  const request = useRef(null)
  const pdfInput = useRef(null)
  const canUpload = hasPermission('upload')

  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
      request.current?.abort()
      onBusyChange(false)
    }
  }, [onBusyChange])

  function chooseFile(event, sourcePdf = false) {
    const file = event.target.files?.[0] || null
    const setter = sourcePdf ? setPdf : setChunks
    setError('')
    if (!file) { setter(null); return }
    const validType = sourcePdf ? /\.pdf$/i.test(file.name) : /\.(json|csv)$/i.test(file.name)
    const limit = sourcePdf ? PDF_LIMIT : CHUNK_LIMIT
    if (!validType || !file.size || file.size > limit) {
      setter(null)
      event.target.value = ''
      setError(`${sourcePdf ? 'Source PDF' : 'Chunks file'} must be a non-empty ${sourcePdf ? 'PDF' : 'JSON or CSV'} file, at most ${limit / 1024 / 1024} MB.`)
      return
    }
    setter(file)
    if (!sourcePdf && !filename) setFilename(file.name)
  }

  async function submit(event) {
    event.preventDefault()
    if (sending.current || !canUpload || savedWorkflow) return
    if (!chunks || !instance.trim() || !documentId.trim() || !filename.trim()) {
      setError('Choose chunks and provide the tenant, new document ID and document filename.')
      return
    }
    sending.current = true
    request.current = new AbortController()
    setBusy(true)
    onBusyChange(true)
    setError('')
    const data = new FormData()
    data.append('instance', instance.trim())
    data.append('document_id', documentId.trim())
    data.append('filename', filename.trim())
    data.append('chunks', chunks)
    if (pdf) data.append('source_pdf', pdf)
    try {
      const receipt = await fetchJson('/documents/import-chunks', { method: 'POST', body: data, signal: request.current.signal })
      if (!receipt || typeof receipt.workflow_id !== 'string' || !receipt.workflow_id) {
        throw new Error('The server did not return an import receipt. Check Documents before submitting again.')
      }
      if (active.current) navigate(`/documents/${encodeURIComponent(receipt.workflow_id)}?tab=chunks`)
    } catch (failure) {
      if (!active.current) return
      const workflow = failure.detail?.workflow_id
      if (typeof workflow === 'string' && workflow) setSavedWorkflow(workflow)
      setError(failure.status ? failure.message : 'Upload could not be confirmed. Check Documents before submitting again.')
    } finally {
      if (active.current) { setBusy(false); onBusyChange(false) }
      sending.current = false
    }
  }

  return (
    <form onSubmit={submit} className="p-6 max-w-2xl mx-auto space-y-5">
      <div>
        <h1 className="text-2xl font-serif font-semibold">Import prepared chunks</h1>
        <p className="text-sm text-muted-foreground mt-2">Create a new document in the configured DEV index. Existing documents are never replaced.</p>
        <p className="text-sm text-muted-foreground mt-2">Text must already be split into chunks and translated as needed. OCR, translation and chunking are skipped. A source PDF is optional and supplies preview, not search content.</p>
      </div>
      {!canUpload && <p role="alert">You do not have permission to upload documents.</p>}
      <fieldset disabled={busy || !canUpload || Boolean(savedWorkflow)} className="space-y-4 disabled:opacity-70">
        <label className="block text-sm space-y-1"><span>Tenant</span>
          {instances.length ? <select required value={instance} onChange={e => setInstance(e.target.value)} className={INPUT_CLASS}>
            <option value="">Select tenant</option>{instances.map(value => <option key={value} value={value}>{value}</option>)}
          </select> : <input required maxLength={255} value={instance} onChange={e => setInstance(e.target.value)} className={INPUT_CLASS} />}
        </label>
        <label className="block text-sm space-y-1"><span>New document ID</span><input required maxLength={255} value={documentId} onChange={e => setDocumentId(e.target.value)} className={INPUT_CLASS} /></label>
        <label className="block text-sm space-y-1"><span>Document filename</span><input required maxLength={255} value={filename} onChange={e => setFilename(e.target.value)} className={INPUT_CLASS} /></label>
        <label className="block text-sm space-y-1"><span>Prepared chunks — JSON or CSV (max 25 MB)</span><input type="file" accept=".json,.csv" required onChange={chooseFile} className={INPUT_CLASS} /></label>
        <p className="text-xs text-muted-foreground">JSON is recommended for exact transfer. Spreadsheet apps may change CSV values.</p>
        <CsvTransferHelp />
        <label className="block text-sm space-y-1"><span>Optional source PDF (max 100 MB)</span><input ref={pdfInput} type="file" accept=".pdf" onChange={e => chooseFile(e, true)} className={INPUT_CLASS} /></label>
        {pdf && <Button type="button" variant="outline" onClick={() => { setPdf(null); pdfInput.current.value = '' }}>Remove source PDF</Button>}
        <p className="text-xs text-muted-foreground">JSON needs chunk_number and text for each chunk; CSV needs those columns. With a PDF, every chunk also needs valid page_start and page_end values. The server validates the complete file before saving.</p>
        <Button type="submit" disabled={!chunks} className="w-full">{busy ? 'Submitting import…' : 'Import to DEV'}</Button>
      </fieldset>
      {error && <div role="alert" className="rounded-md border border-destructive/40 p-3 text-sm space-y-2"><p className="whitespace-pre-wrap break-words">{error}</p>
        {savedWorkflow ? <Link className="underline" to={`/documents/${encodeURIComponent(savedWorkflow)}?tab=chunks`}>Open saved or existing document</Link> : <Link className="underline" to="/documents">Check Documents</Link>}
      </div>}
    </form>
  )
}
