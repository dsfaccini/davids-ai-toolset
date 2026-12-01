import type { Origin } from 'claude-code'
import { expect, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

type TestEngine = Parameters<TestBody>[0]
type Hooks = Parameters<TestBody>[1]

const mountPane = ($: TestEngine) =>
  $.ui.mount({
    plugin: 'waiting-on-you',
    surface: 'terminal',
    component: 'Pane',
    requestId: 'waiting-on-you',
    props: {
      title: 'Waiting on you',
      isFocused: false,
      bodyColumns: 40,
      placement: 'dock',
      scroll: { offset: 0, bodyRows: 20 },
      view: {},
    },
  })

// Stands in for the engine: records each prompt the plugin submits and each pane it closes,
// and keeps the plugin's store in `stored`.
const engine = (on: Hooks, stored = new Map<string, unknown>()) => {
  const submitted: string[] = []
  const closed: string[] = []
  on('store.get', (_, e) => ({ value: stored.get(e.key) }))
  on('store.set', (_, e) => {
    stored.set(e.key, e.value)

    return { value: undefined }
  })
  on('store.delete', (_, e) => {
    stored.delete(e.key)

    return { value: undefined }
  })
  on('store.keys', () => ({ value: [...stored.keys()] }))
  on('tool.register', (_, e) => ({ value: { tool: `mcp__waiting-on-you__${e.name}` } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.close', (_, e) => {
    closed.push(e.id)

    return { value: undefined }
  })
  on('prompt.submit', (_, e) => {
    submitted.push(e.text)

    return { text: e.text }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: 'session-1' }))
  on('clock.now', () => ({ value: 10_000_000_000 }))

  return { submitted, closed, stored }
}

test('an added item shows in the band and pane; done tells the agent', async ($, on) => {
  const { submitted, closed } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const added = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_0000abc123',
    title: 'Plug in the SD card',
    detail: 'Then run `ls /Volumes/SD256`',
  })
  expect(added.result).toBe('Added as abc123. Keep working; a prompt will tell you when the user answers it.')

  const band = await $.ui.mount({
    plugin: 'waiting-on-you',
    surface: 'terminal',
    component: 'AbovePrompt',
    props: {
      hasSurvey: false,
      isCollapsed: false,
      isWorking: false,
      maxRows: 1,
      bodyColumns: 80,
      scroll: { offset: 0, bodyRows: 1 },
      view: {},
    },
  })
  expect((await band.find({ type: 'Text', text: /waiting on you/ }))?.text).toBe('1 waiting on you')
  await band.unmount()

  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /SD card/ }))?.text).toBe('Plug in the SD card')
  await pane.press({ key: 'abc123' })

  expect(submitted).toEqual(['The user marked done on the "Waiting on you" pane: Plug in the SD card [abc123]'])
  expect(closed).toEqual(['waiting-on-you'])
  expect((await pane.find({ type: 'Text' }))?.text).toBe('Nothing waiting on you.')
  await pane.unmount()
})

test('a pick carries the note typed beside it; Enter sends a note alone', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_pick01',
    title: 'Which region?',
    options: ['fsn1', 'hel1'],
  })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_done01', title: 'Merge the PR' })

  const pane = await mountPane($)
  expect(await pane.find({ type: 'Button', key: 'pick01' })).toBeUndefined()
  await pane.input({ key: 'note-pick01', text: 'EU only for now', kind: 'change' })
  await pane.press({ key: 'pick01-1' })
  await pane.input({ key: 'note-done01', text: '  ' })
  await pane.input({ key: 'note-done01', text: 'CI is red, not merging' })

  expect(submitted).toEqual([
    'The user picked "hel1" on the "Waiting on you" pane: Which region? [pick01]\nNote: EU only for now',
    'The user replied on the "Waiting on you" pane: Merge the PR [done01]\nCI is red, not merging',
  ])
  await pane.unmount()
})

test('a text answer has no done button and needs text', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_text01',
    title: 'Name the bucket',
    textAnswer: true,
  })

  const pane = await mountPane($)
  expect(await pane.find({ type: 'Button', key: 'text01' })).toBeUndefined()
  await pane.input({ key: 'note-text01', text: '' })
  await pane.input({ key: 'note-text01', text: 'logs-eu' })

  expect(submitted).toEqual(['The user replied on the "Waiting on you" pane: Name the bucket [text01]\nlogs-eu'])
  await pane.unmount()
})

test('resolve takes an item off without a prompt', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_xyz789', title: 'Merge the PR' })
  const resolved = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'xyz789' })
  const missing = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'xyz789' })

  expect(resolved.result).toBe('Removed xyz789.')
  expect(missing.isError).toBe(true)
  expect(missing.text).toBe('no item xyz789 on the pane')
  expect(submitted).toEqual([])
})

test('a subagent is not offered the tools', async ($, on) => {
  on('tool.offer', () => ({ isOffered: true }))
  const provider: Origin = { plugin: 'waiting-on-you', tier: 'user' }

  const main = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list' })
  const sub = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list', agentId: 'a1' })

  expect(main.isOffered).toBe(true)
  expect(sub.isOffered).toBe(false)
})

test('a resumed session shows the items it left unanswered', async ($, on) => {
  const stored = new Map<string, unknown>([
    ['items:session-1', { savedAt: 9_999_000_000, items: [{ id: 'old001', title: 'Plug in the SD card' }] }],
    ['items:gone', { savedAt: 0, items: [{ id: 'old002', title: 'Expired' }] }],
  ])
  const { submitted } = engine(on, stored)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  expect([...stored.keys()]).toEqual(['items:session-1'])
  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /SD card/ }))?.text).toBe('Plug in the SD card')
  await pane.press({ key: 'old001' })

  expect(submitted).toEqual(['The user marked done on the "Waiting on you" pane: Plug in the SD card [old001]'])
  expect(stored.size).toBe(0)
  await pane.unmount()
})

test('the system prompt gets the rule only where the add tool is offered', async ($, on) => {
  on('prompt.compose', () => ({ sections: [{ id: 'intro', text: 'core', scope: 'shared' }] }))
  const compose = (tools: string[]) =>
    $.prompt.compose({
      model: 'claude-opus-5-5',
      promptModel: 'claude-opus-5-5',
      surfaces: ['terminal'],
      tools,
      outputStyle: null,
      traits: [],
    })

  const main = await compose(['Bash', 'mcp__waiting-on-you__add'])
  const sub = await compose(['Bash'])

  expect(main.sections.map(section => section.id)).toEqual(['intro', 'waiting-on-you:asking'])
  expect(main.sections[1]?.text).toContain('Use AskUserQuestion only when you cannot continue without the answer.')
  expect(sub.sections.map(section => section.id)).toEqual(['intro'])
})
