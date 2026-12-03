import React, { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  Bug,
  CheckCircle,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  ClipboardList,
  Database,
  Eye,
  ExternalLink,
  FileCode,
  FileText,
  Layers,
  Loader2,
  Pencil,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  Tag,
  Trash2,
} from 'lucide-react'
import { useAuth } from '../auth/AuthProvider'
import PipelineStepper from '../components/PipelineStepper'
import ChunkTagEditor from '../components/ChunkTagEditor'
import ChunkDownloadButton from '../components/ChunkDownloadButton'
import ChunkOriginalLiveDiff, {
  getChunkLiveText,
  getChunkOriginalText,
  isChunkDivergedFromOriginal,
} from '../components/ChunkOriginalLiveDiff'
import DomainTagBadges from '../components/DomainTagBadges'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '../components/ui/alert-dialog'
import { Checkbox } from '../components/ui/checkbox'
import PreparedImportStatus from '../components/PreparedImportStatus'
import SourcePdfPreview from '../components/SourcePdfPreview'
import { StageBadge } from '../components/StageBadge'
import { Badge } from '../components/ui/badge'
import { Button } from '../components/ui/button'
import { Input } from '../components/ui/input'
import { Skeleton } from '../components/ui/skeleton'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../components/ui/tabs'
import { Textarea } from '../components/ui/textarea'
import {
  fetchJson,
  formatCompactDateTime,
  getAuditActionOptions,
  getDocumentFileLabel,
  getDocumentListLabel,
  getDocumentMetaLabel,
  getStageLabel,
  collectDocumentTagLabels,
  summarizeAuditAction,
  summarizeAvailableAction,
} from '../lib/pipelineUi'

function getChunkEmptyMessage(doc) {
  const stage = doc?.stage
  if (stage === 'registered' || stage === 'ocr_processing') return 'Chunks are not available yet. The document is still moving through OCR.'
  if (stage === 'ocr_review') return 'Approve OCR before chunking can begin.'
  if (stage === 'translation_processing') return 'Translation is still running.'
  if (stage === 'translation_review') return 'Approve translation to continue into chunking.'
  if (stage === 'chunking') return 'Chunking is running. Cards appear here as chunks are created.'
  if (stage === 'failed') return 'Chunk data is blocked because the workflow failed.'
  return 'No chunk data is currently available for this document.'
}

function EmptyPanel({ icon: Icon, title, subtitle }) {
  return (
    <div className="p-12 text-center">
      <Icon className="h-8 w-8 mx-auto mb-3 text-muted-foreground/30" />
      <p className="text-sm font-medium text-foreground">{title}</p>
      {subtitle && <p className="text-xs text-muted-foreground mt-1">{subtitle}</p>}
    </div>
  )
}

function PanelNotice({ tone = 'error', title, message, onDismiss, compact = false }) {
  const toneClasses = tone === 'success'
    ? 'bg-success/10 border-success/20 text-success'
    : tone === 'warning'
      ? 'bg-warning/10 border-warning/20 text-warning'
      : 'bg-destructive/10 border-destructive/20 text-destructive'
  const Icon = tone === 'success' ? CheckCircle : AlertCircle

  return (
    <div
      className={`rounded-md border ${compact ? 'px-3 py-1.5 text-xs' : 'p-3 text-sm'} ${toneClasses}`}
      role={tone === 'error' ? 'alert' : 'status'}
    >
      <div className="flex items-start gap-2">
        <Icon className={`${compact ? 'h-3.5 w-3.5' : 'h-4 w-4'} shrink-0 mt-0.5`} />
        <div className="min-w-0 flex-1">
          {title ? <p className="font-medium">{title}</p> : null}
          <p className={title ? 'mt-0.5 break-words' : 'break-words'}>{message}</p>
        </div>
        {onDismiss ? (
          <button
            type="button"
            className="shrink-0 text-xs underline-offset-2 hover:underline opacity-80"
            onClick={onDismiss}
          >
            Dismiss
          </button>
        ) : null}
      </div>
    </div>
  )
}

function liveProgressPhaseLabel(phase) {
  if (phase === 'ocr') return 'OCR'
  if (phase === 'translation') return 'Translation'
  if (phase === 'chunking') return 'Chunking'
  if (phase === 'ingest') return 'Ingest'
  return phase || 'Processing'
}

function LiveProgressBanner({ progress }) {
  if (!progress) return null
  const done = Number(progress.done || 0)
  const totalRaw = progress.total
  const total = totalRaw == null || totalRaw === '' ? null : Number(totalRaw)
  const hasTotal = Number.isFinite(total) && total > 0
  const percent = hasTotal ? Math.max(0, Math.min(100, (done / total) * 100)) : null
  const unit = progress.unit || 'pages'
  const counts = hasTotal ? `${done}/${total}` : String(done)
  return (
    <div className="panel p-3 space-y-2" role="status">
      <div className="flex items-center justify-between gap-3 text-xs">
        <span className="font-medium text-foreground">
          {liveProgressPhaseLabel(progress.phase)} in progress
        </span>
        <span className="text-muted-foreground">
          {counts} {unit}
          {progress.stale ? ' · stale' : ''}
        </span>
      </div>
      <div className="h-2 rounded-full bg-muted overflow-hidden">
        <div
          className={`h-full bg-primary transition-all duration-500 ease-out ${percent == null ? 'animate-pulse' : ''}`}
          style={{ width: percent == null ? '18%' : `${percent}%` }}
        />
      </div>
      {percent != null ? (
        <p className="text-[11px] text-muted-foreground">{percent.toFixed(0)}%</p>
      ) : (
        <p className="text-[11px] text-muted-foreground">Total {unit} not known yet</p>
      )}
    </div>
  )
}

// Which permission each mutating action requires. Approvals / edits are
// review; anything that re-runs pipeline stages or touches the index is pipeline.
const ACTION_PERMISSION = {
  approve_ocr: 'review',
  approve_translation: 'review',
  approve_chunks: 'review',
  retry_ocr: 'pipeline',
  force_ocr: 'pipeline',
  retry_translation: 'pipeline',
  reingest_document: 'pipeline',
  mark_reindex_required: 'pipeline',
  clear_reindex_required: 'pipeline',
  disable_document: 'admin',
  restore_document: 'admin',
  set_enablement: 'admin',
  set_metadata: 'review',
}

export default function DocumentOpsView() {
  const { workflowId } = useParams()
  const navigate = useNavigate()
  const { hasPermission } = useAuth()
  const canReview = hasPermission('review')
  const canPipeline = hasPermission('pipeline')
  const canAdmin = hasPermission('admin')
  const canRunAction = (action) => {
    const needed = ACTION_PERMISSION[action]
    return needed ? hasPermission(needed) : canReview
  }
  const [searchParams] = useSearchParams()
  const [doc, setDoc] = useState(null)
  const [pages, setPages] = useState([])
  const [chunks, setChunks] = useState([])
  const [marqoChunks, setMarqoChunks] = useState([])
  const [marqoStatus, setMarqoStatus] = useState(null)
  const [jobs, setJobs] = useState([])
  const [runtime, setRuntime] = useState(null)
  const [stageIo, setStageIo] = useState(null)
  const [panelErrors, setPanelErrors] = useState({})
  const [activeTab, setActiveTab] = useState('ocr')
  const [loading, setLoading] = useState(true)
  const [currentPage, setCurrentPage] = useState(1)
  // Ephemeral operator feedback. Must NOT be cleared by the 5s poll/load,
  // otherwise save/approve look like no-ops once the document is on screen.
  // `source: 'load'` errors are cleared on the next successful load; mutation
  // feedback (`source: 'mutation'`) survives until dismiss or the next action.
  const [status, setStatus] = useState(null) // { text, tone, source }
  const [pageEdits, setPageEdits] = useState({})
  const [chunkEdits, setChunkEdits] = useState({})
  const [autoTaggingDoc, setAutoTaggingDoc] = useState(false)
  const [editingTitle, setEditingTitle] = useState(false)
  const [titleDraft, setTitleDraft] = useState('')
  const [savingTitle, setSavingTitle] = useState(false)
  const [translationEdits, setTranslationEdits] = useState({})
  const [auditFilter, setAuditFilter] = useState('all')
  const [auditExpanded, setAuditExpanded] = useState(new Set())
  const [auditLogs, setAuditLogs] = useState([])
  const [highlightedChunk, setHighlightedChunk] = useState(null)
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false)
  const [showForceOcrConfirm, setShowForceOcrConfirm] = useState(false)
  const [forceOcrDiscardEdits, setForceOcrDiscardEdits] = useState(false)
  const [chunkPendingDelete, setChunkPendingDelete] = useState(null)
  const [lifecycleBusy, setLifecycleBusy] = useState(false)
  const currentWorkflow = useRef(workflowId)
  currentWorkflow.current = workflowId

  useEffect(() => {
    const tab = searchParams.get('tab')
    const chunk = searchParams.get('chunk')
    if (doc?.workflow_id === workflowId && doc.source_type === 'prepared_chunks') {
      setActiveTab(['chunks', 'index', 'debug', 'audit'].includes(tab) ? tab : 'chunks')
    } else if (tab) setActiveTab(tab)
    if (chunk) {
      const parsed = Number(chunk)
      setHighlightedChunk(Number.isFinite(parsed) ? parsed : null)
    } else {
      setHighlightedChunk(null)
    }
  }, [workflowId, searchParams, doc?.workflow_id, doc?.source_type])

  useEffect(() => {
    if (loading || activeTab !== 'chunks' || highlightedChunk == null) return
    if (!chunks.some(chunk => chunk.chunk_number === highlightedChunk)) return
    const frame = requestAnimationFrame(() => {
      document.getElementById(`chunk-card-${highlightedChunk}`)?.scrollIntoView({
        behavior: 'smooth',
        block: 'center',
      })
    })
    return () => cancelAnimationFrame(frame)
  }, [loading, activeTab, highlightedChunk, chunks])

  useEffect(() => {
    setStatus(null)
    load()
    const interval = setInterval(load, 5000)
    return () => clearInterval(interval)
  }, [workflowId])

  const hasLiveProgress = Boolean(runtime?.progress)
  const chunksInProgress = doc?.stage === 'chunking'
  useEffect(() => {
    if (!workflowId) return undefined
    if (!hasLiveProgress && !chunksInProgress) return undefined
    const tick = setInterval(async () => {
      try {
        const next = await fetchJson(`/documents/${workflowId}/runtime`)
        setRuntime(next)
        const phase = next?.progress?.phase || next?.progress?.stage
        if (chunksInProgress || phase === 'chunking' || phase === 'auto_tag' || next?.sqlite_stage === 'chunking') {
          const [nextChunks, nextDoc] = await Promise.all([
            fetchJson(`/documents/${workflowId}/chunks?include_excluded=true`),
            fetchJson(`/documents/${workflowId}`),
          ])
          if (Array.isArray(nextChunks)) setChunks(nextChunks)
          if (nextDoc) setDoc(nextDoc)
        }
      } catch {
        // Keep the last runtime snapshot if the ticker request fails.
      }
    }, 1000)
    return () => clearInterval(tick)
  }, [workflowId, hasLiveProgress, chunksInProgress])

  async function load() {
    try {
      const docData = await fetchJson(`/documents/${workflowId}`)
      if (currentWorkflow.current !== workflowId) return
      setDoc(docData)

      const results = await Promise.allSettled([
        fetchJson(`/documents/${workflowId}/pages`),
        fetchJson(`/documents/${workflowId}/chunks?include_excluded=true`),
        fetchJson(`/documents/${workflowId}/marqo`),
        fetchJson(`/documents/${workflowId}/jobs`),
        fetchJson(`/documents/${workflowId}/runtime`),
        fetchJson(`/documents/${workflowId}/stage-io`),
        fetchJson(`/documents/${workflowId}/audit?limit=100`),
      ])

      if (currentWorkflow.current !== workflowId) return
      const nextErrors = {}
      const assignResult = (result, setter, key, fallback, normalize) => {
        if (result.status === 'fulfilled') {
          setter(normalize ? normalize(result.value) : result.value)
          return
        }
        setter(fallback)
        nextErrors[key] = result.reason?.message || 'Unable to load this panel.'
      }

      assignResult(results[0], setPages, 'pages', [], value => Array.isArray(value) ? value : [])
      assignResult(results[1], setChunks, 'chunks', [], value => Array.isArray(value) ? value : [])
      if (results[2].status === 'fulfilled') {
        const marqoPayload = results[2].value || {}
        setMarqoStatus(marqoPayload)
        setMarqoChunks(Array.isArray(marqoPayload.hits) ? marqoPayload.hits : [])
      } else {
        setMarqoStatus(null)
        setMarqoChunks([])
        nextErrors.marqo = results[2].reason?.message || 'Unable to load this panel.'
      }
      assignResult(results[3], setJobs, 'jobs', [], value => Array.isArray(value) ? value : [])
      assignResult(results[4], setRuntime, 'runtime', null)
      assignResult(results[5], setStageIo, 'stageIo', null)
      if (results[6].status === 'fulfilled') setAuditLogs(results[6].value?.logs || [])
      else setAuditLogs([])
      setPanelErrors(nextErrors)
      // Recovered from a transient load failure — drop only load-owned banners.
      setStatus(prev => (prev?.source === 'load' ? null : prev))
    } catch (error) {
      if (currentWorkflow.current !== workflowId) return
      setDoc(null)
      setPanelErrors({})
      setStatus({ text: error.message, tone: 'error', source: 'load' })
    } finally {
      if (currentWorkflow.current === workflowId) setLoading(false)
    }
  }

  function setStatusMessage(text, tone = 'success') {
    setStatus(text ? { text, tone, source: 'mutation' } : null)
  }

  function clearStatus() {
    setStatus(null)
  }

  useEffect(() => {
    if (!status?.text || status.tone === 'error' || status.source === 'load') return undefined
    const timer = setTimeout(() => {
      setStatus(prev => (prev && prev.tone !== 'error' && prev.source !== 'load' ? null : prev))
    }, 2500)
    return () => clearTimeout(timer)
  }, [status])

  async function runAction(action) {
    clearStatus()
    try {
      if (action === 'force_ocr') {
        setForceOcrDiscardEdits(false)
        setShowForceOcrConfirm(true)
        return
      }
      if (action === 'mark_reindex_required') {
        await fetchJson(`/documents/${workflowId}/mark-reindex-required`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: 'Marked manually from document cockpit' }),
        })
      } else if (action === 'clear_reindex_required') {
        await fetchJson(`/documents/${workflowId}/clear-reindex-required`, { method: 'POST' })
      } else if (action === 'reingest_document') {
        await fetchJson(`/documents/${workflowId}/reingest`, { method: 'POST' })
      } else if (action === 'restore_document') {
        await fetchJson(`/documents/${workflowId}/restore`, { method: 'POST' })
      } else if (action === 'retry_ocr') {
        await fetchJson(`/documents/${workflowId}/retry-ocr`, { method: 'POST' })
      } else {
        await fetchJson(`/documents/${workflowId}/${action.replace(/_/g, '-')}`, { method: 'POST' })
      }
      const startsNextStage = action.startsWith('approve_') || action === 'retry_ocr' || action === 'reingest_document'
      if (!startsNextStage) {
        setStatusMessage(`${summarizeAvailableAction(action)} triggered.`)
      }
      load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    }
  }

  async function confirmForceOcr() {
    setLifecycleBusy(true)
    clearStatus()
    try {
      const params = new URLSearchParams({ force: 'true' })
      if (forceOcrDiscardEdits) params.set('discard_edits', 'true')
      await fetchJson(`/documents/${workflowId}/retry-ocr?${params.toString()}`, { method: 'POST' })
      setShowForceOcrConfirm(false)
      setForceOcrDiscardEdits(false)
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function deleteDocument() {
    setLifecycleBusy(true)
    clearStatus()
    try {
      const result = await fetchJson(`/documents/${workflowId}?remove_from_search=true`, { method: 'DELETE' })
      const excluded = result?.chunks_excluded ?? 0
      const marqo = result?.marqo_deleted ?? 0
      setStatusMessage(`Document deleted. ${excluded} chunk(s) off for queries; ${marqo} removed from Marqo. Restore later, then Include + Reingest to republish.`)
      setShowDeleteConfirm(false)
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function restoreDocument() {
    setLifecycleBusy(true)
    clearStatus()
    try {
      await fetchJson(`/documents/${workflowId}/restore`, { method: 'POST' })
      setStatusMessage('Document restored to the list. Still off for queries — turn Include on and reingest to republish.')
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function setQueryEnabled(enabled) {
    setLifecycleBusy(true)
    clearStatus()
    try {
      await fetchJson(`/documents/${workflowId}/query-enabled`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query_enabled: enabled }),
      })
      setStatusMessage(
        enabled
          ? 'Document included for queries (all chunks included). Reingest to republish to Marqo.'
          : 'Document excluded from queries — all chunks off and removed from Marqo.'
      )
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function setChunkExcluded(chunkNumber, excluded) {
    setLifecycleBusy(true)
    clearStatus()
    try {
      await fetchJson(`/documents/${workflowId}/chunks/${chunkNumber}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_excluded: excluded }),
      })
      setStatusMessage(excluded ? `Chunk ${chunkNumber} excluded from queries.` : `Chunk ${chunkNumber} included for queries (reingest to republish).`)
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function deleteChunk() {
    if (chunkPendingDelete == null) return
    const chunkNumber = chunkPendingDelete
    setLifecycleBusy(true)
    clearStatus()
    try {
      const result = await fetchJson(`/documents/${workflowId}/chunks/${chunkNumber}`, { method: 'DELETE' })
      const marqo = result?.marqo_deleted ? ' and removed from Marqo' : ''
      setStatusMessage(`Chunk ${chunkNumber} deleted${marqo}.`)
      setChunkPendingDelete(null)
      const next = { ...chunkEdits }
      delete next[chunkNumber]
      setChunkEdits(next)
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setLifecycleBusy(false)
    }
  }

  async function savePage(pageNumber, text) {
    try {
      await fetchJson(`/documents/${workflowId}/pages/${pageNumber}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ edited_markdown: text, is_reviewed: true })
      })
      setStatusMessage('Page saved')
      const next = { ...pageEdits }
      delete next[pageNumber]
      setPageEdits(next)
      load()
    } catch (err) {
      setStatusMessage(err.message, 'error')
    }
  }

  async function saveTranslation(pageNumber, text) {
    try {
      await fetchJson(`/documents/${workflowId}/pages/${pageNumber}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ edited_translation: text, translation_reviewed: true })
      })
      setStatusMessage('Translation saved')
      const next = { ...translationEdits }
      delete next[pageNumber]
      setTranslationEdits(next)
      load()
    } catch (err) {
      setStatusMessage(err.message, 'error')
    }
  }

  async function saveChunk(chunkNumber, text) {
    try {
      await fetchJson(`/documents/${workflowId}/chunks/${chunkNumber}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ edited_text: text, is_reviewed: true })
      })
      setStatusMessage(`Chunk ${chunkNumber} saved`)
      const next = { ...chunkEdits }
      delete next[chunkNumber]
      setChunkEdits(next)
      load()
    } catch (err) {
      setStatusMessage(err.message, 'error')
    }
  }

  async function resetChunkToOriginal(chunkNumber) {
    try {
      await fetchJson(`/documents/${workflowId}/chunks/${chunkNumber}/reset`, { method: 'POST' })
      const next = { ...chunkEdits }
      delete next[chunkNumber]
      setChunkEdits(next)
      setStatusMessage(`Chunk ${chunkNumber} reset to original parsed text`)
      await load()
    } catch (err) {
      setStatusMessage(err.message, 'error')
    }
  }

  function discardChunkDraft(chunkNumber) {
    const next = { ...chunkEdits }
    delete next[chunkNumber]
    setChunkEdits(next)
  }

  const REVIEW_APPROVE_STAGE = {
    approve_ocr: 'ocr_review',
    approve_translation: 'translation_review',
    approve_chunks: 'chunk_review',
    approve_ingestion: 'ready_for_ingestion',
  }
  const visibleActions = (doc?.available_actions || []).filter(
    action => !['retry_import', 'disable_document', 'restore_document', 'set_enablement', 'set_query_enabled', 'set_metadata', 'inspect_runtime', 'reconcile_document'].includes(action)
      && canRunAction(action)
      && (!REVIEW_APPROVE_STAGE[action] || doc?.stage === REVIEW_APPROVE_STAGE[action])
  )
  const hasSourcePdf = doc?.has_source_pdf !== false
  const sourcePageCount = hasSourcePdf ? Math.max(doc?.page_count || 0, pages.length) : 0
  const sortedPages = useMemo(() => [...pages].sort((a, b) => a.page_number - b.page_number), [pages])
  const reviewedPages = useMemo(() => pages.filter(p => p.is_reviewed).length, [pages])
  const reviewedChunks = useMemo(() => chunks.filter(c => c.is_reviewed).length, [chunks])
  const documentTagLabels = useMemo(() => collectDocumentTagLabels(chunks), [chunks])
  const taggedChunkCount = useMemo(
    () => chunks.filter(chunk => (chunk.domain_tags || []).length > 0).length,
    [chunks],
  )

  async function runAutoTagDocument() {
    try {
      setAutoTaggingDoc(true)
      const result = await fetchJson(`/documents/${workflowId}/auto-tag-chunks`, { method: 'POST' })
      setStatusMessage(`Auto-tagged ${result.tagged_chunks || 0} chunk(s) with ${result.total_tags || 0} tags`)
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setAutoTaggingDoc(false)
    }
  }

  function beginEditTitle() {
    setTitleDraft(doc?.display_name || getDocumentListLabel(doc) || '')
    setEditingTitle(true)
  }

  async function saveTitle() {
    if (!doc) return
    setSavingTitle(true)
    try {
      const updated = await fetchJson(`/documents/${workflowId}/metadata`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ display_name: titleDraft }),
      })
      setDoc(prev => ({ ...prev, ...updated }))
      setEditingTitle(false)
      setStatusMessage(updated.display_name ? `Display name set to “${updated.display_name}”` : 'Display name cleared (filename used)')
      await load()
    } catch (error) {
      setStatusMessage(error.message, 'error')
    } finally {
      setSavingTitle(false)
    }
  }
  const translatedPages = useMemo(
    () => pages.filter(p => p.translation_reviewed || p.translated_markdown || p.edited_translation).length,
    [pages]
  )
  const currentPageRecord = useMemo(
    () => sortedPages.find(p => p.page_number === currentPage) || sortedPages[0] || null,
    [sortedPages, currentPage]
  )

  useEffect(() => {
    if (!sortedPages.length) return
    if (!sortedPages.some(p => p.page_number === currentPage)) {
      setCurrentPage(sortedPages[0].page_number)
    }
  }, [sortedPages, currentPage])

  const filteredAudit = auditFilter === 'all' ? auditLogs : auditLogs.filter(e => e.action_type === auditFilter)
  const auditOptions = getAuditActionOptions(auditLogs)
  const currentPageLanguage = currentPageRecord?.detected_language || currentPageRecord?.language_detected || ''
  const translationEmptySubtitle = String(currentPageLanguage || '').toLowerCase().startsWith('en')
    ? 'No sections detected to translate on this page'
    : 'This page was not detected as needing translation'
  const currentPageOcrText = currentPageRecord
    ? (currentPageRecord.ocr_markdown ?? currentPageRecord.original_markdown ?? '')
    : ''
  const pageText = currentPageRecord ? (pageEdits[currentPage] ?? currentPageRecord.edited_markdown ?? currentPageOcrText ?? '') : ''
  const translationText = currentPageRecord ? (translationEdits[currentPage] ?? (currentPageRecord.edited_translation || currentPageRecord.translated_markdown || '')) : ''
  const isOcrPending = !currentPageRecord && (doc?.stage === 'registered' || doc?.stage === 'ocr_processing')
  const chunkingProgress = runtime?.chunking_progress || null
  const liveProgress = useMemo(() => {
    const progress = runtime?.progress
    if (!progress) return null
    let done = Number(progress.done || 0)
    const totalRaw = progress.total
    let total = totalRaw == null || totalRaw === '' ? null : Number(totalRaw)
    if (progress.phase === 'ocr') {
      const ocrDone = pages.filter((page) => String(
        page.original_markdown || page.edited_markdown || page.ocr_markdown || '',
      ).trim()).length
      done = Math.max(done, ocrDone)
    }
    if (progress.phase === 'translation') {
      // Remaining-work ticks use a smaller total than historical translated
      // pages. Mixing them produces 80/20 bars.
      if (total == null || translatedPages <= total) {
        done = Math.max(done, translatedPages)
      }
    }
    if (progress.phase === 'chunking' && chunkingProgress) {
      done = Math.max(done, Number(chunkingProgress.pages_processed || 0))
      const pagesTotal = Number(chunkingProgress.pages_total)
      if (Number.isFinite(pagesTotal) && pagesTotal > 0) {
        total = !Number.isFinite(total) || total <= 0 ? pagesTotal : Math.max(total, pagesTotal)
      }
    }
    if (!Number.isFinite(total) || total <= 0) total = null
    return { ...progress, done, total }
  }, [runtime?.progress, pages, translatedPages, chunkingProgress])
  const chunkingPercent = Math.max(0, Math.min(100, Number(chunkingProgress?.percent || 0)))
  const indexedChunkCount = Number.isFinite(marqoStatus?.indexed_chunk_count)
    ? marqoStatus.indexed_chunk_count
    : marqoChunks.length
  const hasIndexedChunks = indexedChunkCount > 0
  const syncState = doc?.reindex_required
    ? 'stale'
    : (marqoStatus?.status === 'indexed' && hasIndexedChunks ? 'synced' : 'missing')

  if (loading) {
    return (
      <div className="p-6 space-y-4">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-4 w-48" />
        <div className="flex gap-4">
          <Skeleton className="h-[500px] w-[380px]" />
          <Skeleton className="h-[500px] flex-1" />
        </div>
      </div>
    )
  }

  if (!doc) {
    return (
      <div className="p-6">
        <PanelNotice tone={status?.tone || 'error'} message={status?.text || 'Document not found.'} />
      </div>
    )
  }

  return (
    <div className="flex flex-col h-[calc(100vh-3rem)]">
      {/* Header */}
      <div className="shrink-0 border-b border-border bg-card px-4 py-3 space-y-3">
        <div className="flex items-center gap-3">
          <Button variant="ghost" size="icon" onClick={() => navigate('/documents')}>
            <ArrowLeft className="h-4 w-4" />
          </Button>
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              {editingTitle ? (
                <div className="flex items-center gap-2 flex-wrap min-w-0 flex-1">
                  <Input
                    value={titleDraft}
                    onChange={e => setTitleDraft(e.target.value)}
                    className="h-8 max-w-md text-sm"
                    maxLength={200}
                    autoFocus
                    disabled={savingTitle}
                    onKeyDown={e => {
                      if (e.key === 'Enter') saveTitle()
                      if (e.key === 'Escape') setEditingTitle(false)
                    }}
                  />
                  <Button size="sm" className="h-7 text-xs" disabled={savingTitle || !canReview} onClick={saveTitle}>
                    {savingTitle ? <Loader2 className="h-3 w-3 animate-spin" /> : <Save className="h-3 w-3 mr-1" />}
                    Save
                  </Button>
                  <Button size="sm" variant="ghost" className="h-7 text-xs" disabled={savingTitle} onClick={() => setEditingTitle(false)}>
                    Cancel
                  </Button>
                </div>
              ) : (
                <>
                  <h1 className="text-lg font-serif font-semibold text-foreground truncate max-w-[400px]">{getDocumentListLabel(doc)}</h1>
                  {canReview && !doc.is_disabled && (
                    <Button variant="ghost" size="icon" className="h-7 w-7 shrink-0" title="Edit display name" onClick={beginEditTitle}>
                      <Pencil className="h-3.5 w-3.5" />
                    </Button>
                  )}
                </>
              )}
              <Badge variant={doc.authoritative ? 'default' : 'secondary'} className="text-[10px]">
                {doc.source_type === 'prepared_chunks' ? 'Prepared import' : doc.authoritative ? 'Authoritative' : 'Legacy'}
              </Badge>
              {doc.is_disabled && <Badge variant="destructive" className="text-[10px]">Deleted</Badge>}
              {doc.query_enabled === false && !doc.is_disabled && (
                <Badge variant="secondary" className="text-[10px]">Queries off</Badge>
              )}
              {marqoStatus?.search_available ? (
                <Badge variant="success" className="text-[10px]">In search</Badge>
              ) : marqoStatus && marqoStatus.status !== 'no_index' ? (
                <Badge variant="secondary" className="text-[10px]">Not in search</Badge>
              ) : null}
              {doc.failed && <Badge variant="destructive" className="text-[10px]">Failed</Badge>}
              {doc.processing && (
                <Badge variant="info" className="text-[10px]">
                  <Loader2 className="h-2.5 w-2.5 mr-0.5 animate-spin" />
                  Processing
                </Badge>
              )}
            </div>
            <div className="flex items-center gap-3 mt-1 text-xs text-muted-foreground flex-wrap">
              <span className="font-mono">{getDocumentMetaLabel(doc)}</span>
              <span>·</span>
              <span className="truncate max-w-[200px]">{getDocumentFileLabel(doc)}</span>
              <span>·</span>
              <span>{doc.page_count || pages.length} pages ({reviewedPages} reviewed)</span>
              <span>·</span>
              <span>{doc.chunk_count || chunks.length} chunks ({reviewedChunks} reviewed)</span>
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {doc.reindex_required && (
              <div className="reindex-banner text-xs py-1.5 px-2.5">
                <RefreshCw className="h-3.5 w-3.5 text-warning" />
                <span>Reindex required</span>
              </div>
            )}
          </div>
        </div>

        {liveProgress ? <LiveProgressBanner progress={liveProgress} /> : null}

        {status?.text ? (
          <PanelNotice
            tone={status.tone || 'success'}
            message={status.text}
            compact={status.tone !== 'error'}
            onDismiss={clearStatus}
          />
        ) : null}

        <div className="flex items-center justify-between gap-4 overflow-x-auto">
          {doc.source_type !== 'prepared_chunks' && <PipelineStepper currentStage={doc.stage} hasPages={pages.length > 0} hasChunks={chunks.length > 0} />}
          <div className="flex items-center gap-1.5 shrink-0">
            {chunks.length > 0 && (
              <Button
                size="sm"
                variant="outline"
                className="h-7 text-xs"
                onClick={runAutoTagDocument}
                disabled={autoTaggingDoc || !canReview}
              >
                <Tag className="h-3.5 w-3.5 mr-1" />
                {autoTaggingDoc ? 'Tagging…' : taggedChunkCount > 0 ? 'Re-tag all chunks' : 'Auto-tag all chunks'}
              </Button>
            )}
            {visibleActions.slice(0, 4).map(action => (
              <Button
                key={action}
                size="sm"
                variant={action.includes('approve') ? 'success' : action.includes('reindex') ? 'warning' : 'outline'}
                className="h-7 text-xs"
                onClick={() => runAction(action)}
              >
                {summarizeAvailableAction(action)}
              </Button>
            ))}
          </div>
        </div>

        {documentTagLabels.length > 0 && (
          <div className="flex items-start gap-2 rounded-md border border-border bg-muted/30 px-3 py-2">
            <Tag className="h-3.5 w-3.5 mt-0.5 shrink-0 text-muted-foreground" />
            <div className="min-w-0 space-y-1">
              <p className="text-[11px] font-medium text-muted-foreground uppercase tracking-wide">
                Domain tags · {taggedChunkCount}/{chunks.length} chunks tagged
              </p>
              <DomainTagBadges tags={documentTagLabels} limit={12} />
            </div>
          </div>
        )}

        {canAdmin && (
          <div className="flex flex-wrap items-center gap-4 rounded-md border border-border bg-muted/20 px-3 py-2.5">
            <div className="min-w-0">
              <p className="text-[11px] font-medium text-muted-foreground uppercase tracking-wide">Include & delete</p>
              <p className="text-xs text-muted-foreground mt-0.5">
                Include works like chunk Include: off cascades to every chunk and clears Marqo. Delete hides the doc and fully removes it from Marqo — restore + Include + Reingest to bring search back.
              </p>
            </div>
            <div className="flex items-center gap-3 ml-auto flex-wrap">
              <label className="flex items-center gap-1.5 text-xs text-foreground">
                <Checkbox
                  checked={doc.query_enabled !== false}
                  disabled={lifecycleBusy || !!doc.is_disabled}
                  onCheckedChange={(checked) => setQueryEnabled(!!checked)}
                />
                Include
              </label>
              {doc.is_disabled ? (
                <Button size="sm" variant="outline" className="h-7 text-xs" disabled={lifecycleBusy} onClick={restoreDocument}>
                  <RotateCcw className="h-3.5 w-3.5 mr-1" />
                  Restore
                </Button>
              ) : (
                <Button size="sm" variant="destructive" className="h-7 text-xs" disabled={lifecycleBusy} onClick={() => setShowDeleteConfirm(true)}>
                  <Trash2 className="h-3.5 w-3.5 mr-1" />
                  Delete
                </Button>
              )}
            </div>
          </div>
        )}
      </div>

      {/* Main content */}
      <div className="flex-1 overflow-hidden flex">
        {/* Left: Source preview */}
        <div className="hidden lg:flex w-[380px] shrink-0 border-r border-border flex-col bg-muted/30">
          <div className="px-4 py-3 border-b border-border bg-surface-warm flex items-center justify-between">
            <span className="text-xs font-medium text-foreground">Source Preview</span>
            <div className="flex items-center gap-1">
              <Button
                variant="ghost" size="icon" className="h-6 w-6"
                aria-label="Previous source page"
                disabled={!hasSourcePdf || currentPage <= 1}
                onClick={() => setCurrentPage(p => Math.max(1, p - 1))}
              >
                <ChevronLeft className="h-3.5 w-3.5" />
              </Button>
              <span className="text-xs text-muted-foreground tabular-nums min-w-[60px] text-center">
                {hasSourcePdf ? `${currentPage} / ${sourcePageCount || 1}` : 'No PDF'}
              </span>
              <Button
                variant="ghost" size="icon" className="h-6 w-6"
                aria-label="Next source page"
                disabled={!hasSourcePdf || currentPage >= sourcePageCount}
                onClick={() => setCurrentPage(p => Math.min(sourcePageCount, p + 1))}
              >
                <ChevronRight className="h-3.5 w-3.5" />
              </Button>
            </div>
          </div>
          <div className="flex-1 min-h-0 flex flex-col">
            {hasSourcePdf ? <SourcePdfPreview workflowId={workflowId} currentPage={currentPage} /> :
              <p className="p-4 text-sm text-muted-foreground">No source PDF attached. Chunks are available below; source page navigation is disabled.</p>}
            <div className="px-3 py-2 border-t border-border bg-card/70 flex items-center justify-between">
              <p className="text-[10px] text-muted-foreground/80 truncate">
                {hasSourcePdf ? `Page ${currentPage} of ${getDocumentFileLabel(doc)}` : 'No source PDF attached'}
              </p>
              {currentPageRecord && (
                <Badge variant={currentPageRecord.is_reviewed ? 'success' : 'secondary'} className="text-[10px]">
                  {currentPageRecord.is_reviewed ? 'reviewed' : 'pending'}
                </Badge>
              )}
            </div>
          </div>
        </div>

        {/* Right: Tabs */}
        <div className="flex-1 overflow-hidden flex flex-col">
          {doc.source_type === 'prepared_chunks' && <PreparedImportStatus key={workflowId} doc={doc} onRefresh={load} />}
          <Tabs value={activeTab} onValueChange={setActiveTab} className="flex-1 flex flex-col overflow-hidden">
            <div className="shrink-0 border-b border-border px-4 bg-card">
              <TabsList className="h-10 bg-transparent gap-1 -mb-px">
                {doc.source_type !== 'prepared_chunks' && <>
                <TabsTrigger value="ocr" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <Eye className="h-3.5 w-3.5 mr-1.5" />OCR
                </TabsTrigger>
                <TabsTrigger value="translation" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <Layers className="h-3.5 w-3.5 mr-1.5" />Translation
                </TabsTrigger>
                </>}
                <TabsTrigger value="chunks" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <FileCode className="h-3.5 w-3.5 mr-1.5" />
                  Chunks
                  {taggedChunkCount > 0 && (
                    <Badge variant="secondary" className="ml-1.5 text-[10px] h-4 px-1">{taggedChunkCount}</Badge>
                  )}
                </TabsTrigger>
                <TabsTrigger value="index" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <Database className="h-3.5 w-3.5 mr-1.5" />Index
                </TabsTrigger>
                <TabsTrigger value="debug" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <Bug className="h-3.5 w-3.5 mr-1.5" />Debug
                </TabsTrigger>
                <TabsTrigger value="audit" className="text-xs data-[state=active]:border-b-2 data-[state=active]:border-primary rounded-none">
                  <ClipboardList className="h-3.5 w-3.5 mr-1.5" />Audit
                </TabsTrigger>
              </TabsList>
            </div>

            <div className="flex-1 overflow-auto">
              {/* OCR Review */}
              <TabsContent value="ocr" className="mt-0 h-full">
                <div className="p-4 space-y-4">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-3">
                      <span className="text-sm font-medium text-foreground">Page {currentPage}</span>
                      {currentPageRecord && (
                        <Badge variant={currentPageRecord.is_reviewed ? 'success' : 'secondary'}>
                          {currentPageRecord.is_reviewed ? 'reviewed' : 'pending'}
                        </Badge>
                      )}
                      <span className="text-xs text-muted-foreground">
                        {reviewedPages}/{sortedPages.length} pages reviewed
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <Button variant="ghost" size="sm" onClick={() => {
                        const next = { ...pageEdits }
                        delete next[currentPage]
                        setPageEdits(next)
                      }}>
                        <RotateCcw className="h-3.5 w-3.5 mr-1" />Reset
                      </Button>
                      <Button size="sm" disabled={!canReview} onClick={() => savePage(currentPage, pageText)}>
                        <Save className="h-3.5 w-3.5 mr-1" />Save
                      </Button>
                    </div>
                  </div>

                  {pageEdits[currentPage] !== undefined && (
                    <div className="reindex-banner text-xs">
                      <AlertTriangle className="h-3.5 w-3.5 text-warning" />
                      Editing this page may require rechunking and reindexing
                    </div>
                  )}

                  {doc.error_message && (
                    <PanelNotice title="Document Error" message={doc.error_message} />
                  )}

                  {isOcrPending && !liveProgress && (
                    <div className="reindex-banner">
                      <Loader2 className="h-4 w-4 text-info animate-spin shrink-0" />
                      <div className="text-sm min-w-0">
                        <p className="font-medium text-foreground">OCR is in progress</p>
                        <p className="text-xs text-muted-foreground mt-0.5 break-words">
                          Stage: {runtime?.temporal?.current_stage || runtime?.sqlite_stage || doc.stage}
                          {runtime?.temporal?.status ? ` · Temporal: ${runtime.temporal.status}` : ''}
                          {jobs[0]?.started_at ? ` · Started: ${formatCompactDateTime(jobs[0].started_at)}` : ''}
                        </p>
                      </div>
                    </div>
                  )}

                  {currentPageRecord ? (
                    <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
                      <div>
                        <label className="text-xs font-medium text-muted-foreground block mb-1.5">Original OCR Output</label>
                        <div className="rounded-md border border-border bg-muted/30 p-3 text-sm font-mono whitespace-pre-wrap min-h-[300px] text-muted-foreground">
                          {currentPageOcrText || '(No OCR output)'}
                        </div>
                      </div>
                      <div>
                        <label className="text-xs font-medium text-muted-foreground block mb-1.5">Edited Text</label>
                        <Textarea
                          value={pageText}
                          onChange={e => setPageEdits({ ...pageEdits, [currentPage]: e.target.value })}
                          className="min-h-[300px] font-mono text-sm resize-y"
                        />
                      </div>
                    </div>
                  ) : (
                    <EmptyPanel icon={FileText} title="No page data available yet" subtitle="OCR content will appear here after the stage emits page markdown" />
                  )}

                  <div className="flex items-center justify-center gap-1 flex-wrap">
                    {sortedPages.map(p => (
                      <button
                        key={p.page_number}
                        className={`w-7 h-7 rounded text-xs font-medium transition-colors ${
                          currentPage === p.page_number
                            ? 'bg-primary text-primary-foreground'
                            : p.is_reviewed
                            ? 'bg-success/10 text-success hover:bg-success/20'
                            : 'bg-muted text-muted-foreground hover:bg-accent'
                        }`}
                        onClick={() => setCurrentPage(p.page_number)}
                      >
                        {p.page_number}
                      </button>
                    ))}
                  </div>
                </div>
              </TabsContent>

              {/* Translation Review */}
              <TabsContent value="translation" className="mt-0 h-full">
                <div className="p-4 space-y-4">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-3">
                      <span className="text-sm font-medium text-foreground">Translation Review — Page {currentPage}</span>
                      <span className="text-xs text-muted-foreground">{translatedPages} of {sortedPages.length} pages translated</span>
                    </div>
                    <div className="flex items-center gap-2">
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={!canPipeline}
                        onClick={() => runAction('retry_translation')}
                      >
                        <RefreshCw className="h-3.5 w-3.5 mr-1" />Retry Translation
                      </Button>
                    </div>
                  </div>

                  {currentPageRecord && (currentPageRecord.translated_markdown || currentPageRecord.edited_translation) ? (
                    <div className="space-y-4">
                      <div className="flex items-center gap-3 text-xs text-muted-foreground">
                        {currentPageLanguage && (
                          <span>Language: <strong className="text-foreground">{String(currentPageLanguage).toUpperCase()}</strong></span>
                        )}
                        {currentPageRecord.translation_provider && (
                          <>
                            <span>·</span>
                            <span>Provider: {currentPageRecord.translation_provider}</span>
                            <span>·</span>
                            <span>Model: {currentPageRecord.translation_model}</span>
                          </>
                        )}
                      </div>

                      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
                        <div>
                          <label className="text-xs font-medium text-muted-foreground block mb-1.5">Original OCR Text</label>
                          <div className="rounded-md border border-border bg-muted/30 p-3 text-sm font-mono whitespace-pre-wrap min-h-[250px] text-muted-foreground">
                            {currentPageOcrText || '(No OCR output)'}
                          </div>
                        </div>
                        <div>
                          <label className="text-xs font-medium text-muted-foreground block mb-1.5">Translated Text (Editable)</label>
                          <Textarea
                            value={translationText}
                            onChange={e => setTranslationEdits({ ...translationEdits, [currentPage]: e.target.value })}
                            className="min-h-[250px] font-mono text-sm resize-y"
                          />
                        </div>
                      </div>

                      {translationEdits[currentPage] !== undefined && (
                        <div className="reindex-banner text-xs">
                          <AlertTriangle className="h-3.5 w-3.5 text-warning" />
                          Changes to translations will require rechunking and reindexing downstream
                        </div>
                      )}

                      <div className="flex items-center gap-2">
                        <Button variant="ghost" size="sm" onClick={() => {
                          const next = { ...translationEdits }
                          delete next[currentPage]
                          setTranslationEdits(next)
                        }}>
                          <RotateCcw className="h-3.5 w-3.5 mr-1" />Reset
                        </Button>
                        <Button size="sm" disabled={!canReview} onClick={() => saveTranslation(currentPage, translationText)}>
                          <Save className="h-3.5 w-3.5 mr-1" />Save
                        </Button>
                      </div>
                    </div>
                  ) : (
                    <EmptyPanel
                      icon={Layers}
                      title={`No translation for page ${currentPage}`}
                      subtitle={translationEmptySubtitle}
                    />
                  )}

                  <div className="flex items-center justify-center gap-1 flex-wrap">
                    {sortedPages.map(p => {
                      const translated = p.translation_reviewed || p.translated_markdown || p.edited_translation
                      return (
                        <button
                          key={p.page_number}
                          className={`w-7 h-7 rounded text-xs font-medium transition-colors ${
                            currentPage === p.page_number
                              ? 'bg-primary text-primary-foreground'
                              : translated
                              ? 'bg-stage-translation/15 text-stage-translation hover:bg-stage-translation/25'
                              : 'bg-muted text-muted-foreground hover:bg-accent'
                          }`}
                          onClick={() => setCurrentPage(p.page_number)}
                        >
                          {p.page_number}
                        </button>
                      )
                    })}
                  </div>
                </div>
              </TabsContent>

              {/* Chunks Review */}
              <TabsContent value="chunks" className="mt-0 h-full">
                <div className="p-4 space-y-3">
                  {doc.stage === 'chunking' && (
                    <div className="panel p-3 space-y-2">
                      <div className="flex items-center justify-between text-xs">
                        <span className="font-medium text-foreground">Chunking in progress</span>
                        <span className="text-muted-foreground">
                          {chunks.length} streamed
                          {chunkingProgress
                            ? ` · ${chunkingProgress.pages_processed || 0}/${chunkingProgress.pages_total || 0} pages`
                            : ''}
                        </span>
                      </div>
                      {chunkingProgress && !liveProgress && (
                        <>
                          <div className="h-2 rounded-full bg-muted overflow-hidden">
                            <div
                              className="h-full bg-primary transition-all duration-500 ease-out"
                              style={{ width: `${chunkingPercent}%` }}
                            />
                          </div>
                          <p className="text-[11px] text-muted-foreground">{chunkingPercent.toFixed(0)}%</p>
                        </>
                      )}
                      <p className="text-[11px] text-muted-foreground">
                        Chunk cards stream in as they are created. Approve unlocks after auto-tag finishes.
                      </p>
                    </div>
                  )}

                  <div className="flex flex-wrap items-center gap-3">
                    <span className="text-sm font-medium text-foreground">{chunks.length} chunks</span>
                    <span className="text-xs text-muted-foreground">
                      {reviewedChunks} reviewed · {chunks.filter(c => c.reindex_dirty).length} dirty
                    </span>
                    <div className="ml-auto">
                      <ChunkDownloadButton
                        path={`/documents/${encodeURIComponent(workflowId)}/chunks/export?include_excluded=true`}
                        label="Download saved chunks"
                        disabled={chunks.length === 0}
                      />
                      <p className="mt-1 text-xs text-muted-foreground">Includes excluded chunks; saved text only.</p>
                    </div>
                  </div>

                  {chunks.filter(c => c.reindex_dirty).length > 0 && (
                    <div className="reindex-banner text-xs">
                      <RefreshCw className="h-3.5 w-3.5 text-warning shrink-0" />
                      <span>{chunks.filter(c => c.reindex_dirty).length} chunk(s) have been edited — reindexing required to sync search</span>
                    </div>
                  )}

                  {chunks.length > 0 ? (
                    <div className="space-y-2">
                      {chunks.map(chunk => {
                        const draft = chunkEdits[chunk.chunk_number]
                        const live = getChunkLiveText(chunk, draft)
                        const persistedLive = getChunkLiveText(chunk, undefined)
                        const diverged = isChunkDivergedFromOriginal(chunk, draft)
                        const draftDirty = draft !== undefined && draft !== persistedLive
                        const hasSavedEdit = Boolean(
                          chunk.edited_text != null
                          && chunk.edited_text !== ''
                          && chunk.edited_text !== getChunkOriginalText(chunk)
                        )

                        return (
                        <div
                          key={chunk.chunk_number}
                          id={`chunk-card-${chunk.chunk_number}`}
                          className={`panel scroll-mt-4 transition-shadow ${
                            chunk.reindex_dirty || diverged ? 'border-warning/40' : ''
                          } ${
                            chunk.is_excluded ? 'opacity-70' : ''
                          } ${
                            highlightedChunk === chunk.chunk_number
                              ? 'ring-2 ring-primary/70 shadow-md bg-primary/5'
                              : ''
                          }`}
                        >
                          <div className="px-4 py-2.5 border-b border-border bg-surface-warm space-y-2">
                            <div className="flex items-center justify-between gap-2 flex-wrap">
                              <div className="flex items-center gap-3 flex-wrap">
                                <span className="text-xs font-medium">Chunk {chunk.chunk_number}</span>
                                <span className="text-xs text-muted-foreground">
                                  {chunk.page_start && chunk.page_end ? `Pages ${chunk.page_start}–${chunk.page_end}` : 'No page reference'}
                                </span>
                                {chunk.is_reviewed && <Badge variant="success" className="text-[10px]">Reviewed</Badge>}
                                {diverged && <Badge variant="warning" className="text-[10px]">Edited</Badge>}
                                {chunk.reindex_dirty && <Badge variant="warning" className="text-[10px]">Dirty</Badge>}
                                {chunk.is_excluded && <Badge variant="destructive" className="text-[10px]">Excluded</Badge>}
                              </div>
                              <div className="flex items-center gap-2 flex-wrap">
                                <label className="flex items-center gap-1.5 text-[10px] text-muted-foreground">
                                  <Checkbox
                                    checked={!chunk.is_excluded}
                                    disabled={lifecycleBusy || !canReview || !!doc.is_disabled || doc.query_enabled === false || chunksInProgress}
                                    onCheckedChange={(checked) => setChunkExcluded(chunk.chunk_number, !checked)}
                                  />
                                  Include
                                </label>
                                <Button variant="ghost" size="sm" className="h-6 text-[10px]"
                                  disabled={!hasSourcePdf || !Number.isInteger(chunk.page_start) || chunk.page_start < 1 || chunk.page_start > sourcePageCount}
                                  title={hasSourcePdf ? 'Open the source page' : 'No source PDF attached'}
                                  onClick={() => setCurrentPage(chunk.page_start)}
                                >
                                  Jump to source
                                </Button>
                                {draftDirty && (
                                  <Button
                                    size="sm"
                                    className="h-6 text-[10px]"
                                    disabled={!canReview || !!doc.is_disabled || chunksInProgress}
                                    onClick={() => saveChunk(chunk.chunk_number, live)}
                                  >
                                    <Save className="h-3 w-3 mr-0.5" />
                                    Save
                                  </Button>
                                )}
                                {draftDirty && (
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    className="h-6 text-[10px]"
                                    title="Discard unsaved draft"
                                    onClick={() => discardChunkDraft(chunk.chunk_number)}
                                  >
                                    Discard
                                  </Button>
                                )}
                                {(hasSavedEdit || diverged) && (
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    className="h-6 text-[10px]"
                                    disabled={!canReview || !!doc.is_disabled || chunksInProgress}
                                    title="Reset live text to original parsed chunk"
                                    onClick={() => {
                                      if (hasSavedEdit) resetChunkToOriginal(chunk.chunk_number)
                                      else discardChunkDraft(chunk.chunk_number)
                                    }}
                                  >
                                    <RotateCcw className="h-3 w-3 mr-0.5" />
                                    Reset to original
                                  </Button>
                                )}
                                {canAdmin && (
                                  <Button
                                    variant="ghost"
                                    size="sm"
                                    className="h-6 text-[10px] text-destructive hover:text-destructive"
                                    disabled={lifecycleBusy || !!doc.is_disabled || chunksInProgress}
                                    onClick={() => setChunkPendingDelete(chunk.chunk_number)}
                                  >
                                    <Trash2 className="h-3 w-3 mr-0.5" />
                                    Delete
                                  </Button>
                                )}
                              </div>
                            </div>
                            <DomainTagBadges chunk={chunk} />
                          </div>
                          <div className="p-3 space-y-2">
                            <ChunkOriginalLiveDiff
                              chunk={chunk}
                              draft={draft}
                              disabled={!canReview || !!doc.is_disabled || chunksInProgress}
                              onDraftChange={value => setChunkEdits({ ...chunkEdits, [chunk.chunk_number]: value })}
                            />
                            <ChunkTagEditor
                              workflowId={workflowId}
                              chunk={chunk}
                              disabled={!canReview || !!doc.is_disabled || chunksInProgress}
                              onSaved={load}
                              onMessage={(text, tone = 'success') => setStatusMessage(text, tone)}
                            />
                          </div>
                        </div>
                        )
                      })}
                    </div>
                  ) : (
                    <EmptyPanel
                      icon={FileCode}
                      title={getChunkEmptyMessage(doc)}
                      subtitle={
                        doc.stage === 'chunking' && chunkingProgress && !liveProgress
                          ? `Chunking ${chunkingPercent.toFixed(0)}% · ${chunkingProgress.pages_processed || 0}/${chunkingProgress.pages_total || 0} pages · ${chunkingProgress.chunks_emitted || 0} chunks`
                          : 'Chunks will be generated after the chunking stage completes'
                      }
                    />
                  )}
                </div>
              </TabsContent>

              {/* Index State */}
              <TabsContent value="index" className="mt-0 h-full">
                <div className="p-4 space-y-4">
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-medium text-foreground">Ingestion & Index State</span>
                    <div className="flex gap-2">
                      <Button size="sm" variant="outline" disabled={!canPipeline} onClick={() => runAction('reingest_document')}>
                        <RefreshCw className="h-3.5 w-3.5 mr-1" />Reingest
                      </Button>
                    </div>
                  </div>

                  <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
                    <div className="stat-card">
                      <p className="text-xs text-muted-foreground uppercase tracking-wider">Indexed Chunks</p>
                      <p className="text-xl font-semibold font-serif mt-1">{indexedChunkCount}</p>
                    </div>
                    <div className="stat-card">
                      <p className="text-xs text-muted-foreground uppercase tracking-wider">Index</p>
                      <p className="text-sm font-mono mt-1">{marqoStatus?.index_name || doc.index_status?.[0]?.index_name || 'primary-docs'}</p>
                    </div>
                    <div className={`stat-card ${doc.reindex_required ? 'border-warning/40 bg-warning/5' : ''}`}>
                      <p className="text-xs text-muted-foreground uppercase tracking-wider">Search availability</p>
                      <p className="text-sm font-medium mt-1">
                        {marqoStatus?.search_available ? (
                          <span className="text-success flex items-center gap-1">
                            <CheckCircle className="h-3.5 w-3.5" />In search
                          </span>
                        ) : (
                          <span className="text-muted-foreground flex items-center gap-1">
                            <AlertCircle className="h-3.5 w-3.5" />Not in search
                          </span>
                        )}
                      </p>
                      <p className="text-[11px] text-muted-foreground mt-1">
                        Independent of pipeline stage ({doc.stage || 'unknown'})
                      </p>
                    </div>
                    <div className={`stat-card ${doc.reindex_required ? 'border-warning/40 bg-warning/5' : ''}`}>
                      <p className="text-xs text-muted-foreground uppercase tracking-wider">Index freshness</p>
                      <p className="text-sm font-medium mt-1">
                        {syncState === 'stale' ? (
                          <span className="text-warning flex items-center gap-1">
                            <AlertTriangle className="h-3.5 w-3.5" />Stale
                          </span>
                        ) : syncState === 'synced' ? (
                          <span className="text-success flex items-center gap-1">
                            <CheckCircle className="h-3.5 w-3.5" />Matches SQLite
                          </span>
                        ) : (
                          <span className="text-muted-foreground flex items-center gap-1">
                            <AlertCircle className="h-3.5 w-3.5" />No live hits
                          </span>
                        )}
                      </p>
                    </div>
                  </div>

                  {doc.reindex_required && (
                    <div className="reindex-banner">
                      <RefreshCw className="h-4 w-4 text-warning shrink-0" />
                      <div className="text-sm">
                        <p className="font-medium text-foreground">Document edits have made search data stale</p>
                        <p className="text-xs text-muted-foreground mt-0.5">
                          Reindexing is required to sync edited content with the search index
                        </p>
                      </div>
                      <Button size="sm" variant="warning" className="ml-auto shrink-0" disabled={!canPipeline} onClick={() => runAction('reingest_document')}>
                        Reindex Now
                      </Button>
                    </div>
                  )}

                  {hasIndexedChunks ? (
                    <div className="panel">
                      <div className="panel-header">
                        <span className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
                          Indexed Chunks ({indexedChunkCount})
                        </span>
                      </div>
                      <div className="divide-y divide-border">
                        {marqoChunks.slice(0, 6).map((chunk, i) => (
                          <div key={chunk._id || chunk.chunk_number || i} className="px-4 py-2.5 flex items-center gap-3 text-sm">
                            <span className="text-xs font-mono text-muted-foreground">#{chunk.chunk_num || chunk.chunk_number}</span>
                            <span className="text-xs truncate flex-1">{String(chunk.text ?? chunk.original_text ?? '').slice(0, 80)}...</span>
                            <Badge variant="success" className="text-[10px] shrink-0">Synced</Badge>
                          </div>
                        ))}
                      </div>
                    </div>
                  ) : (
                    <EmptyPanel
                      icon={Database}
                      title="No indexed data"
                      subtitle="Content will appear here after the document completes ingestion"
                    />
                  )}
                </div>
              </TabsContent>

              {/* Debug / Runtime */}
              <TabsContent value="debug" className="mt-0 h-full">
                <div className="p-4 space-y-4">
                  <span className="text-sm font-medium text-foreground">Runtime & Debug</span>

                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <div className="panel p-4 space-y-3">
                      <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">Document State</h3>
                      <div className="space-y-2 text-sm">
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">SQLite Stage</span>
                          <StageBadge stage={runtime?.sqlite_stage || doc.stage} compact />
                        </div>
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">Temporal Stage</span>
                          <StageBadge stage={runtime?.temporal?.current_stage || doc.stage} compact />
                        </div>
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">Run ID</span>
                          <span className="font-mono text-xs">{runtime?.temporal?.run_id || doc.current_job_id || 'none'}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">Failed</span>
                          <span className="text-xs">{doc.failed ? 'Yes' : 'No'}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-muted-foreground">Reindex Required</span>
                          <span className={`text-xs ${doc.reindex_required ? 'text-warning font-medium' : ''}`}>
                            {doc.reindex_required ? 'Yes' : 'No'}
                          </span>
                        </div>
                        {doc.error_message && (
                          <PanelNotice title="Document Error" message={doc.error_message} />
                        )}
                      </div>
                    </div>

                    <div className="panel p-4 space-y-3">
                      <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">Stage I/O Summary</h3>
                      {panelErrors.stageIo ? (
                        <PanelNotice title="Stage I/O Unavailable" message={panelErrors.stageIo} />
                      ) : (stageIo?.stages || []).length ? (
                        <div className="divide-y divide-border">
                          {(stageIo.stages || []).map(stage => (
                            <div key={stage.stage} className="py-2 flex items-center gap-3 text-xs">
                              <StageBadge stage={stage.stage} compact />
                              <span className="text-muted-foreground flex-1">
                                {stage.input_artifacts?.length || 0} inputs · {stage.output_artifacts?.length || 0} outputs
                              </span>
                            </div>
                          ))}
                        </div>
                      ) : (
                        <p className="text-xs text-muted-foreground">No stage I/O records available.</p>
                      )}
                    </div>
                  </div>

                  <div className="panel">
                    <div className="panel-header">
                      <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">Job History</h3>
                    </div>
                    {panelErrors.jobs ? (
                      <div className="p-4">
                        <PanelNotice title="Job History Unavailable" message={panelErrors.jobs} />
                      </div>
                    ) : jobs.length > 0 ? (
                      <div className="divide-y divide-border">
                        {jobs.map(run => (
                          <div key={run.id} className="px-4 py-2.5 flex items-center gap-3 text-sm">
                            <span className="font-mono text-xs text-muted-foreground">{run.id}</span>
                            <span className="capitalize">{run.job_type}</span>
                            <Badge variant={run.status === 'running' ? 'info' : run.status === 'completed' ? 'success' : 'destructive'} className="text-[10px]">
                              {run.status}
                            </Badge>
                            {run.error_message && (
                              <span className="text-xs text-destructive truncate max-w-[200px]" title={run.error_message}>
                                {run.error_message}
                              </span>
                            )}
                            <span className="ml-auto text-xs text-muted-foreground">
                              {formatCompactDateTime(run.started_at)}
                            </span>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <EmptyPanel icon={Play} title="No jobs recorded" />
                    )}
                  </div>
                </div>
              </TabsContent>

              {/* Audit */}
              <TabsContent value="audit" className="mt-0 h-full">
                <div className="p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="text-sm font-medium text-foreground">Document Audit Log</span>
                    {auditLogs.length > 0 && (
                      <select
                        className="rounded-md border border-input bg-background px-3 py-1 text-xs"
                        value={auditFilter}
                        onChange={e => setAuditFilter(e.target.value)}
                      >
                        <option value="all">All ({auditLogs.length})</option>
                        {auditOptions.map(option => (
                          <option key={option.value} value={option.value}>{option.label} ({option.count})</option>
                        ))}
                      </select>
                    )}
                  </div>
                  <div className="panel divide-y divide-border">
                    {filteredAudit.length > 0 ? filteredAudit.map(entry => (
                      <div key={entry.id} className="px-4 py-2.5">
                        <div className="flex items-center gap-3 text-sm">
                          <Badge variant="secondary" className="text-[10px] capitalize whitespace-nowrap">
                            {summarizeAuditAction(entry.action_type)}
                          </Badge>
                          <span className="text-xs text-muted-foreground">{entry.actor}</span>
                          <span className="ml-auto text-xs text-muted-foreground">
                            {formatCompactDateTime(entry.timestamp)}
                          </span>
                          <button
                            className="text-muted-foreground hover:text-foreground transition-colors"
                            onClick={() => {
                              const next = new Set(auditExpanded)
                              if (next.has(entry.id)) next.delete(entry.id)
                              else next.add(entry.id)
                              setAuditExpanded(next)
                            }}
                          >
                            {auditExpanded.has(entry.id) ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
                          </button>
                        </div>
                        {auditExpanded.has(entry.id) && (
                          <div className="mt-2 space-y-2">
                            {entry.metadata && (
                              <div className="p-2 rounded-md bg-muted/50 text-xs font-mono whitespace-pre-wrap text-muted-foreground">
                                {typeof entry.metadata === 'string' ? entry.metadata : JSON.stringify(entry.metadata, null, 2)}
                              </div>
                            )}
                            {(entry.old_value || entry.new_value) && (
                              <div className="grid grid-cols-2 gap-2">
                                <div className="p-2 rounded-md bg-destructive/5 border border-destructive/10">
                                  <span className="text-[10px] font-medium text-destructive uppercase block mb-1">Before</span>
                                  <pre className="text-[10px] font-mono text-muted-foreground whitespace-pre-wrap">
                                    {entry.old_value || '(empty)'}
                                  </pre>
                                </div>
                                <div className="p-2 rounded-md bg-success/5 border border-success/10">
                                  <span className="text-[10px] font-medium text-success uppercase block mb-1">After</span>
                                  <pre className="text-[10px] font-mono text-muted-foreground whitespace-pre-wrap">
                                    {entry.new_value || '(empty)'}
                                  </pre>
                                </div>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    )) : (
                      <EmptyPanel icon={ClipboardList} title="No audit entries" subtitle="Actions on this document will be recorded here" />
                    )}
                  </div>
                </div>
              </TabsContent>
            </div>
          </Tabs>
        </div>
      </div>

      <AlertDialog open={showDeleteConfirm} onOpenChange={setShowDeleteConfirm}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete this document?</AlertDialogTitle>
            <AlertDialogDescription>
              Soft-hides the document, turns Include off on every chunk, and fully removes those chunks from Marqo.
              Restore brings it back to the list only — turn Include on and reingest to republish search.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={lifecycleBusy}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={lifecycleBusy}
              onClick={(event) => {
                event.preventDefault()
                deleteDocument()
              }}
            >
              {lifecycleBusy ? 'Deleting…' : 'Delete document'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={showForceOcrConfirm}
        onOpenChange={(open) => {
          if (!open && !lifecycleBusy) {
            setShowForceOcrConfirm(false)
            setForceOcrDiscardEdits(false)
          }
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Force re-OCR all pages?</AlertDialogTitle>
            <AlertDialogDescription>
              Clears saved OCR pages for this document and runs OCR again. Use this when quality is bad —
              plain &quot;Retry OCR&quot; only resumes and skips pages already in SQLite. Prior MinIO OCR
              exports are kept. Translation for these pages will need a later retry if it already ran.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <label className="flex items-start gap-2 text-sm text-foreground px-1">
            <input
              type="checkbox"
              className="mt-1"
              checked={forceOcrDiscardEdits}
              onChange={(event) => setForceOcrDiscardEdits(event.target.checked)}
              disabled={lifecycleBusy}
            />
            <span>Also discard page edits and review notes (default keeps them).</span>
          </label>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={lifecycleBusy}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={lifecycleBusy || !canPipeline}
              onClick={(event) => {
                event.preventDefault()
                confirmForceOcr()
              }}
            >
              {lifecycleBusy ? 'Starting…' : 'Force re-OCR'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog
        open={chunkPendingDelete != null}
        onOpenChange={(open) => {
          if (!open && !lifecycleBusy) setChunkPendingDelete(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete chunk {chunkPendingDelete}?</AlertDialogTitle>
            <AlertDialogDescription>
              Permanently removes this chunk from the document and from Marqo. Chunk numbers are not renumbered.
              Include off only hides a chunk from search — this deletes it for good. Re-chunk the document if you need it back.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={lifecycleBusy}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={lifecycleBusy}
              onClick={(event) => {
                event.preventDefault()
                deleteChunk()
              }}
            >
              {lifecycleBusy ? 'Deleting…' : 'Delete chunk'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
