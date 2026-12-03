import assert from 'node:assert/strict'
import { test } from 'node:test'
import React from 'react'
import { act, create } from 'react-test-renderer'
import useImportStatus from './useImportStatus.js'

async function harness(t) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const requests = []
  const fetcher = (path, { signal }) => new Promise((resolve, reject) => requests.push({ path, signal, resolve, reject }))
  let state, root
  function Probe({ workflow = 'a', revision = 0 }) { state = useImportStatus(workflow, fetcher, revision); return null }
  await act(async () => { root = create(React.createElement(Probe)) })
  t.after(async () => { await act(async () => root.unmount()); t.mock.timers.reset() })
  return { requests, get state() { return state }, update: async props => act(async () => root.update(React.createElement(Probe, props))),
    tick: async () => act(async () => t.mock.timers.tick(3000)), finish: async (index, receipt) => act(async () => requests[index].resolve(receipt)) }
}
const receipt = (workflow_id = 'a', import_status = 'queued') => ({ workflow_id, import_status, query_enabled: import_status === 'verified' })

test('polls sequentially, preserves server failure/cleanup truth and recovers', async t => {
  const h = await harness(t)
  await h.tick(); assert.equal(h.requests.length, 1)
  await h.finish(0, receipt()); await h.tick(); assert.equal(h.requests.length, 2)
  await act(async () => h.requests[1].reject(Error('offline')))
  assert.equal(h.state.receipt.import_status, 'queued'); assert.equal(h.state.error, 'offline')
  await h.tick(); await h.finish(2, { ...receipt('a', 'cleanup_failed'), cleanup_required: true })
  assert(h.state.receipt.cleanup_required); assert.equal(h.state.error, '')
  await h.tick(); await h.finish(3, receipt('a', 'verified'))
  assert(h.state.receipt.query_enabled)
})

test('navigation aborts and ignores late responses from the previous document', async t => {
  const h = await harness(t)
  await h.update({ workflow: 'b' }); assert(h.requests[0].signal.aborted)
  await h.finish(1, receipt('b')); await h.finish(0, receipt('a', 'verified'))
  assert.equal(h.state.receipt.workflow_id, 'b'); assert.equal(h.state.receipt.import_status, 'queued')
})

test('retry refresh hides the old verified receipt until the new read completes', async t => {
  const h = await harness(t)
  await h.finish(0, receipt('a', 'verified'))
  await h.update({ revision: 1 }); assert.equal(h.state.receipt, null)
  await h.finish(1, receipt()); assert.equal(h.state.receipt.import_status, 'queued')
})

for (const invalid of [null, {}, receipt('b'), { ...receipt(), query_enabled: 'true' }, receipt('a', 'completed')]) {
  test(`rejects malformed status ${JSON.stringify(invalid)}`, async t => {
    const h = await harness(t); await h.finish(0, invalid)
    assert.equal(h.state.receipt, null); assert.match(h.state.error, /invalid import status/)
  })
}
