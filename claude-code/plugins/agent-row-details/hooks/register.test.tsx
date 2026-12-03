import type { AgentInfo, On } from 'claude-code'
import type { Engine } from 'claude-code/testing'
import { expect, test } from 'claude-code/testing'

const AGENT: AgentInfo = {
  id: 'a1', description: 'Find callers', type: 'Explore', status: 'running', kind: 'local_agent',
  taskStatus: 'running', label: 'Reading config files\nsecond line', startTime: 0, cwd: '/',
  model: 'claude-haiku-5-5', tokenCount: 0, tokenSamples: [], hasRow: true,
}

async function bodyFor($: Engine, on: On, agent: AgentInfo) {
  let body: string | undefined
  on('ui.render', { component: 'AgentRow' }, (_$, e) => {
    body = e.props.body
    return { type: 'Box' }
  })
  const ui = await $.ui.mount({ plugin: 'agent-row-details', component: 'AgentRow', props: { ...agent, rowIds: [agent.id], isHidden: false }, surface: 'terminal' })
  await ui.unmount()
  return body
}

test('a row shows type, model, first label line and tokens', async ($, on) => {
  const body = await bodyFor($, on, { ...AGENT, tokenCount: 45_230 })
  expect(body).toBe('Explore · \u001b[38;5;183mhaiku-5-5\u001b[0m · Reading config files · 45.2k tokens')
})

test('a named agent before its first reading shows no tokens', async ($, on) => {
  const body = await bodyFor($, on, { ...AGENT, name: 'scout', model: undefined })
  expect(body).toBe('scout · Reading config files')
})
