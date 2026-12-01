import type { Origin } from 'claude-code'
import { expect, test } from 'claude-code/testing'

test('an added item shows in the band and pane; done tells the agent', async ($, on) => {
  const submitted: string[] = []
  const closed: string[] = []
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

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const added = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_0000abc123',
    title: 'Plug in the SD card',
    detail: 'Then run `ls /Volumes/SD256`',
  })
  expect(added.result).toBe(
    'Added as abc123. Keep working; a prompt will tell you when the user answers it.',
  )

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

  const pane = await $.ui.mount({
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
  expect((await pane.find({ type: 'Text', text: /SD card/ }))?.text).toBe(' Plug in the SD card')
  await pane.press({ key: 'abc123' })

  expect(submitted).toEqual([
    'The user marked done on the "Waiting on you" pane: Plug in the SD card [abc123]',
  ])
  expect(closed).toEqual(['waiting-on-you'])
  expect((await pane.find({ type: 'Text' }))?.text).toBe('Nothing waiting on you.')
  await pane.unmount()
})

test('resolve takes an item off without a prompt', async ($, on) => {
  const submitted: string[] = []
  on('tool.register', (_, e) => ({ value: { tool: `mcp__waiting-on-you__${e.name}` } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.close', () => ({ value: undefined }))
  on('prompt.submit', (_, e) => {
    submitted.push(e.text)

    return { text: e.text }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_xyz789', title: 'Merge the PR' })
  const resolved = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'xyz789' })
  const missing = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'xyz789' })

  expect(resolved.result).toBe('Removed xyz789.')
  expect(missing.isError).toBe(true)
  expect(missing.text).toBe('no item xyz789 on the pane')
  expect(submitted).toEqual([])
})


test('a pick and a typed value come back as answers', async ($, on) => {
  const submitted: string[] = []
  on('tool.register', (_, e) => ({ value: { tool: `mcp__waiting-on-you__${e.name}` } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.close', () => ({ value: undefined }))
  on('prompt.submit', (_, e) => {
    submitted.push(e.text)

    return { text: e.text }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_pick01',
    title: 'Which region?',
    options: ['fsn1', 'hel1'],
  })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_text01',
    title: 'Name the bucket',
    textAnswer: true,
  })

  const pane = await $.ui.mount({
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
  expect(await pane.find({ type: 'Button', key: 'pick01' })).toBeUndefined()
  await pane.select({ key: 'pick-pick01', value: 'hel1' })
  await pane.input({ key: 'text-text01', text: '  ' })
  await pane.input({ key: 'text-text01', text: 'logs-eu' })

  expect(submitted).toEqual([
    'The user answered on the "Waiting on you" pane: Which region? [pick01]\nhel1',
    'The user answered on the "Waiting on you" pane: Name the bucket [text01]\nlogs-eu',
  ])
  await pane.unmount()
})

test('a subagent is not offered the tools', async ($, on) => {
  on('tool.offer', () => ({ isOffered: true }))
  const provider: Origin = { plugin: 'waiting-on-you', tier: 'user' }

  const main = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list' })
  const sub = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list', agentId: 'a1' })

  expect(main.isOffered).toBe(true)
  expect(sub.isOffered).toBe(false)
})
