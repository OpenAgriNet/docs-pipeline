import { useEffect, useState } from 'react'

const STATES = new Set(['prepared', 'queued', 'indexing', 'verified', 'start_unknown', 'failed', 'cleanup_failed'])

// Poll sequentially, abort on navigation and never render another document's receipt.
export default function useImportStatus(workflowId, fetcher, revision = 0) {
  const [result, setResult] = useState({ key: null, receipt: null, error: '' })
  const key = JSON.stringify([workflowId, revision])
  useEffect(() => {
    if (!workflowId) return undefined
    const controller = new AbortController()
    let active = true
    let timer
    async function poll() {
      try {
        const receipt = await fetcher(`/documents/${encodeURIComponent(workflowId)}/import-status`, { signal: controller.signal })
        if (!receipt || receipt.workflow_id !== workflowId || !STATES.has(receipt.import_status) || typeof receipt.query_enabled !== 'boolean') {
          throw new Error('The server returned an invalid import status.')
        }
        if (active) setResult({ key, receipt, error: '' })
      } catch (error) {
        if (active) setResult(previous => ({ key, receipt: previous.key === key ? previous.receipt : null, error: error.message }))
      } finally {
        if (active) timer = setTimeout(poll, 3000)
      }
    }
    poll()
    return () => { active = false; controller.abort(); clearTimeout(timer) }
  }, [workflowId, fetcher, key])
  return result.key === key ? result : { receipt: null, error: '' }
}
