import type { Origin, ProcessRunResult } from 'claude-code'
import { expect, test } from 'claude-code/testing'
import type { TestBody } from 'claude-code/testing'

type TestEngine = Parameters<TestBody>[0]
type Hooks = Parameters<TestBody>[1]

const mountPane = ($: TestEngine, isPromptCovered?: true) =>
  $.ui.mount({
    plugin: 'waiting-on-you',
    surface: 'terminal',
    component: 'Pane',
    requestId: 'waiting-on-you',
    props: {
      title: 'Waiting on you',
      isFocused: false,
      ...(isPromptCovered && { isPromptCovered }),
      bodyColumns: 40,
      placement: 'dock',
      scroll: { offset: 0, bodyRows: 20 },
      view: {},
    },
  })

// What a stubbed `$.process.run` answers: the child's result, or a rejection.
type RelayOutcome = { value: ProcessRunResult } | { deny: string }

const exited = (exitCode: number, stderr = ''): RelayOutcome => ({
  value: { exitCode, stdout: '', stderr, isStdoutTruncated: false, isStderrTruncated: false },
})

type TestMessage = {
  role: 'user' | 'assistant'
  text: string
  toolUses: {
    tool_use_id: string
    tool: string
    input: Record<string, unknown>
    isError?: true
  }[]
}

// Stands in for the engine: records each prompt the plugin submits and each pane it opens/closes,
// keeps the plugin's store in `stored`, and serves `messages` for `session.messages`.
const engine = (
  on: Hooks,
  {
    stored = new Map<string, unknown>(),
    sessionId = 'session-1',
    messages = [],
    drops = () => false,
    relays = () => exited(0),
    saves = () => exited(0),
    herdrSyncs = () => exited(0),
    externalPeers = () => [],
  }: {
    stored?: Map<string, unknown>
    sessionId?: string
    messages?: TestMessage[]
    drops?: (text: string) => boolean
    // `advance` moves the stubbed clock, as a run that waits out its timeout does.
    relays?: (advance: (ms: number) => void) => RelayOutcome
    // Stands in for the python3 save of an over-long note, as relays does for woy-relay.
    saves?: (advance: (ms: number) => void) => RelayOutcome
    // Stands in for the sh call that syncs the waiting_on_you token to herdr.
    herdrSyncs?: (count: number) => RelayOutcome
    // Stands in for read-only peer entries read from the shared Python state folder.
    externalPeers?: () => readonly Record<string, unknown>[]
  } = {},
) => {
  const submitted: string[] = []
  const commands: (readonly string[])[] = []
  const herdrCounts: number[] = []
  const peerWrites: Array<{ sessionId: string; items: unknown }> = []
  const contexts: (readonly string[])[] = []
  const opened: string[] = []
  const closed: string[] = []
  const openArgs: Array<{ placement?: string; focus?: boolean; closeOnEscape?: boolean }> = []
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
  on('ui.open', (_, e) => {
    opened.push(e.id)
    openArgs.push(e)

    return { value: { isPlaced: true } }
  })
  on('ui.close', (_, e) => {
    closed.push(e.id)

    return { value: undefined }
  })
  on('prompt.submit', (_, e) => {
    if (drops(e.text)) {
      return { drop: 'a hook beneath dropped it' }
    }
    submitted.push(e.text)
    contexts.push(e.context ?? [])

    return { text: e.text }
  })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: sessionId }))
  on('session.messages', () => ({ value: messages }))
  let now = CLOCK_START
  on('clock.now', () => ({ value: now }))
  on('process.run', (_, e) => {
    if (e.argv[0] === 'sh' && e.argv[3] === 'waiting-on-you-herdr') {
      const count = Number(e.argv[4] ?? NaN)
      herdrCounts.push(count)
      return herdrSyncs(count)
    }
    if (e.argv[0] === 'python3' && e.argv[3] === 'waiting-on-you-shared-peers') {
      if (e.argv[4] === 'read') {
        return {
          value: {
            exitCode: 0,
            stdout: JSON.stringify(externalPeers()),
            stderr: '',
            isStdoutTruncated: false,
            isStderrTruncated: false,
          },
        }
      }
      if (e.argv[4] === 'write') {
        const hexStr = e.argv[6] ?? ''
        const decoded = new TextDecoder().decode(
          new Uint8Array((hexStr.match(/../g) ?? []).map(pair => parseInt(pair, 16))),
        )
        peerWrites.push({ sessionId: e.argv[5] ?? '', items: JSON.parse(decoded) })
        return exited(0)
      }
    }
    commands.push(e.argv)

    const run = e.argv[0] === 'python3' ? saves : relays
    return run(ms => {
      now += ms
    })
  })

  return { submitted, contexts, opened, closed, openArgs, stored, commands, herdrCounts, peerWrites }
}

// The stubbed clock's first reading, and that time as the pane writes it: local, to the minute.
const CLOCK_START = 10_000_000_000
const STARTED = new Date(CLOCK_START).toLocaleString('sv-SE', {
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
})
const MINUTE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/

// The JSON a `woy-relay <hex>` argv carries.
const relayed = (argv: readonly string[] | undefined) => {
  const hex = argv?.length === 2 && argv[0] === 'woy-relay' && /^[0-9a-f]+$/.test(argv[1] ?? '') ? (argv[1] ?? '') : ''
  return JSON.parse(new TextDecoder().decode(new Uint8Array((hex.match(/../g) ?? []).map(pair => parseInt(pair, 16)))))
}

const ROUTE = {
  agent: 'gates-mgr',
  ref: 'enqueue #42 by an outside author?',
  followups: { yes: 'Enqueue #42 with --author-approved.', ignored: 'not an option' },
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
  expect((await pane.find({ type: 'Text', text: MINUTE }))?.text).toBe(STARTED)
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

test('a note at the cap stays inline and runs no save', async ($, on) => {
  const { submitted, commands } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_cap001',
    title: 'Name the bucket',
    textAnswer: true,
  })
  const note = 'y'.repeat(4000)

  const pane = await mountPane($)
  await pane.input({ key: 'note-cap001', text: note })

  expect(submitted).toEqual([`The user replied on the "Waiting on you" pane: Name the bucket [cap001]\n${note}`])
  expect(commands).toEqual([])
  await pane.unmount()
})

test('a note over the cap is saved to a file and the answer names it', async ($, on) => {
  const savedPath = '/state/waiting-on-you/replies/reply-over01-10000000000-1.txt'
  const { submitted, commands } = engine(on, {
    saves: () => ({
      value: { exitCode: 0, stdout: `${savedPath}\n`, stderr: '', isStdoutTruncated: false, isStderrTruncated: false },
    }),
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_over01',
    title: 'Paste the log',
    textAnswer: true,
  })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_pick99',
    title: 'Which region?',
    options: ['fsn1', 'hel1'],
  })
  const reply = 'x'.repeat(4001)
  const note = 'z'.repeat(5000)

  const pane = await mountPane($)
  await pane.input({ key: 'note-over01', text: reply })
  await pane.input({ key: 'note-pick99', text: note, kind: 'change' })
  await pane.press({ key: 'pick99-1' })

  expect(submitted).toEqual([
    `The user replied on the "Waiting on you" pane: Paste the log [over01]\nReply saved to ${savedPath} (4001 characters) because it is long; read that file for the full text.`,
    `The user picked "hel1" on the "Waiting on you" pane: Which region? [pick99]\nNote: saved to ${savedPath} (5000 characters) because it is long; read that file for the full text.`,
  ])
  expect(commands.length).toBe(2)
  expect(commands[0][0]).toBe('python3')
  expect(commands[0][1]).toBe('-c')
  expect(commands[0][3]).toMatch(/^reply-over01-10000000000-\d+\.txt$/)
  const fromHex = (value: string) =>
    new TextDecoder().decode(Uint8Array.from([...value.matchAll(/../g)].map(one => parseInt(one[0], 16))))
  expect(fromHex(commands[0][4])).toBe(reply)
  expect(fromHex(commands[1][4])).toBe(note)
  await pane.unmount()
})

test('a note over the cap stays inline when the save cannot run', async ($, on) => {
  const outcomes: ((advance: (ms: number) => void) => RelayOutcome)[] = [
    () => exited(1, 'python3: cannot write the reply\n'),
    () => ({ deny: 'python3: not found' }),
  ]
  const { submitted, commands } = engine(on, {
    saves: advance => (outcomes.shift() ?? (() => ({ deny: 'no outcome left' })))(advance),
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_svfl01',
    title: 'First log',
    textAnswer: true,
  })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_svdn01',
    title: 'Second log',
    textAnswer: true,
  })
  const first = 'a'.repeat(4001)
  const second = 'b'.repeat(4002)

  const pane = await mountPane($)
  await pane.input({ key: 'note-svfl01', text: first })
  await pane.input({ key: 'note-svdn01', text: second })

  expect(submitted).toEqual([
    `The user replied on the "Waiting on you" pane: First log [svfl01]\n${first}`,
    `The user replied on the "Waiting on you" pane: Second log [svdn01]\n${second}`,
  ])
  expect(commands.length).toBe(2)
  await pane.unmount()
})

test('under a dialog the note field takes the keys itself, a digit included', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_dlg001', title: 'Merge the PR' })

  const pane = await mountPane($, true)
  expect(await pane.find({ type: 'Input' })).toBeUndefined()
  for (const key of ['return', '2', 'space', 'left', 'lateer', 'backspace', 'backspace', 'r', '\u001b[2~']) {
    await pane.key({ key, in: 'note-dlg001' })
  }
  await pane.key({ key: 'u', ctrl: true, in: 'note-dlg001' })
  await pane.key({ key: 'space', in: 'note-dlg001' })
  await pane.key({ key: 'typo', in: 'note-dlg001' })
  await pane.key({ key: 'backspace', meta: true, in: 'note-dlg001' })
  await pane.key({ key: 'extra', in: 'note-dlg001' })
  await pane.key({ key: 'w', ctrl: true, in: 'note-dlg001' })
  await pane.key({ key: 'return', shift: true, in: 'note-dlg001' })
  await pane.key({ key: 'line2', in: 'note-dlg001' })
  expect(submitted).toEqual([])
  await pane.key({ key: 'return', in: 'note-dlg001' })

  expect(submitted).toEqual(['The user replied on the "Waiting on you" pane: Merge the PR [dlg001]\n2 later \nline2'])
  await pane.unmount()
})

test('the note Input sets rows > 1 so Shift+Enter inserts a newline instead of submitting', async ($, on) => {
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_rows01', title: 'Multi-line note' })

  const pane = await mountPane($)
  const input = await pane.find({ type: 'Input', key: 'note-rows01' })
  expect(Number(input?.props.rows ?? 0)).toBeGreaterThan(1)
  await pane.unmount()
})

test('a half-typed note carries over when a dialog opens and closes', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_half01', title: 'Merge the PR' })

  const before = await mountPane($)
  await before.input({ key: 'note-half01', text: 'after', kind: 'change' })
  await before.unmount()
  const during = await mountPane($, true)
  await during.key({ key: 'space', in: 'note-half01' })
  await during.key({ key: 'CI', in: 'note-half01' })
  await during.unmount()
  const after = await mountPane($)
  expect((await after.find({ type: 'Input', key: 'note-half01' }))?.props.value).toBe('after CI')
  await after.press({ key: 'half01' })

  expect(submitted).toEqual([
    'The user marked done on the "Waiting on you" pane: Merge the PR [half01]\nNote: after CI',
  ])
  await after.unmount()
})

test('a table wider than the pane becomes one bullet per row; a table that fits and a fenced one stay', async ($, on) => {
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const wide = [
    'By model:',
    '',
    '| Period | Model | Hit the cap |',
    '|---|---|---|',
    '| 11/26 to 12/08 | `glm-5.3-flash` | 4.5% |',
    '| since #47 | `deepseek-v4.1-flash-fast` | |',
    '',
    'Then ship.',
  ].join('\n')
  const fits = '| a | b |\n|:-|-:|\n| 1 | 2 |'
  const fenced = ['```', '| Period | Model | Hit the cap | Median requests |', '|---|---|---|---|', '```'].join('\n')
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_wide01', title: 'Wide', detail: wide })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_fits01', title: 'Fits', detail: fits })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_fenc01', title: 'Fenced', detail: fenced })

  const pane = await mountPane($)
  const detail = async (id: string) => (await pane.find({ type: 'Markdown', key: `detail-${id}` }))?.props.text

  expect(await detail('wide01')).toBe(
    [
      'By model:',
      '',
      '- Period: 11/26 to 12/08 · Model: `glm-5.3-flash` · Hit the cap: 4.5%',
      '- Period: since #47 · Model: `deepseek-v4.1-flash-fast`',
      '',
      'Then ship.',
    ].join('\n'),
  )
  expect(await detail('fits01')).toBe(fits)
  expect(await detail('fenc01')).toBe(fenced)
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

test('items open the pane full-screen and a note typed there is sent with done', async ($, on) => {
  const { submitted, openArgs } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_full01',
    title: 'On the phone',
  })

  expect(openArgs.map(open => [open.placement, open.focus, open.closeOnEscape])).toEqual([['full', true, true]])

  const pane = await $.ui.mount({
    plugin: 'waiting-on-you',
    surface: 'terminal',
    component: 'Pane',
    requestId: 'waiting-on-you',
    props: {
      title: 'Waiting on you',
      isFocused: true,
      bodyColumns: 40,
      placement: 'full',
      scroll: { offset: 0, bodyRows: 20 },
      view: {},
    },
  })
  await pane.input({ key: 'note-full01', text: 'from the modal', kind: 'change' })
  await pane.press({ key: 'full01' })

  expect(submitted).toEqual([
    'The user marked done on the "Waiting on you" pane: On the phone [full01]\nNote: from the modal',
  ])
  await pane.unmount()
})

test('a note typed before a restart is back in its field and clears on answer', async ($, on) => {
  const stored = new Map<string, unknown>([
    ['items:session-1', { savedAt: 9_999_000_000, items: [{ id: 'drft01', title: 'Half written' }] }],
    ['drafts:session-1', { savedAt: 9_999_000_000, notes: { drft01: 'half written note' } }],
  ])
  const { submitted } = engine(on, { stored })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const pane = await mountPane($)
  await pane.press({ key: 'drft01' })

  expect(submitted).toEqual([
    'The user marked done on the "Waiting on you" pane: Half written [drft01]\nNote: half written note',
  ])
  const drafts = stored.get('drafts:session-1') as { notes: Record<string, string> }
  expect(drafts.notes).toEqual({})
  await pane.unmount()
})

test('a subagent is not offered the tools', async ($, on) => {
  on('tool.offer', () => ({ isOffered: true }))
  const provider: Origin = { plugin: 'waiting-on-you', tier: 'user' }

  const main = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list' })
  const sub = await $.tool.offer({ tool: 'mcp__waiting-on-you__add', provider, for: 'list', agentId: 'a1' })
  const subList = await $.tool.offer({ tool: 'mcp__waiting-on-you__list', provider, for: 'list', agentId: 'a1' })

  expect(main.isOffered).toBe(true)
  expect(sub.isOffered).toBe(false)
  expect(subList.isOffered).toBe(false)
})

test('a resumed session migrates legacy stored items into transcript state and drops expired keys', async ($, on) => {
  const stored = new Map<string, unknown>([
    ['items:session-1', { savedAt: 9_999_000_000, items: [{ id: 'old001', title: 'Plug in the SD card' }] }],
    ['items:gone', { savedAt: 0, items: [{ id: 'old002', title: 'Expired' }] }],
  ])
  const { submitted, opened } = engine(on, { stored })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  expect(stored.has('items:session-1')).toBe(false)
  expect(stored.has('items:gone')).toBe(false)
  expect(stored.has('open:session-1')).toBe(true)
  expect(opened).toEqual(['waiting-on-you'])
  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /SD card/ }))?.text).toBe('Plug in the SD card')
  await pane.press({ key: 'old001' })

  expect(stored.has('open:session-1')).toBe(false)
  expect(submitted).toEqual(['The user marked done on the "Waiting on you" pane: Plug in the SD card [old001]'])
  await pane.unmount()
})

test('a resumed session with transcript-kept items opens the pane right away', async ($, on) => {
  const { opened } = engine(on)
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_0000kept01', title: 'Approve the deploy' })
  opened.length = 0

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  expect(opened).toEqual(['waiting-on-you'])
  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /Approve the deploy/ }))?.text).toBe('Approve the deploy')
  expect((await pane.find({ type: 'Text', text: MINUTE }))?.text).toBe(STARTED)
  await pane.unmount()
})

test('a session continued under a new id recovers open items by replaying session messages', async ($, on) => {
  const stored = new Map<string, unknown>([
    [
      'items:old-session',
      {
        savedAt: 9_999_000_000,
        items: [{ id: 'fwd001', title: 'Upgrade the server now?', options: ['Later', 'Now'] }],
      },
    ],
  ])
  const messages: TestMessage[] = [
    {
      role: 'assistant',
      text: '',
      toolUses: [
        { tool_use_id: 'toolu_0000done01', tool: 'mcp__waiting-on-you__add', input: { title: 'Answered item' } },
        { tool_use_id: 'toolu_0000resv01', tool: 'mcp__waiting-on-you__add', input: { title: 'Resolved item' } },
        { tool_use_id: 'toolu_0000err001', tool: 'mcp__waiting-on-you__add', input: { title: 'Denied add' }, isError: true },
        {
          tool_use_id: 'toolu_0000fwd001',
          tool: 'mcp__waiting-on-you__add',
          input: { title: 'Upgrade the server now?', options: ['Later', 'Now'], unblocks: 'deploy test' },
        },
      ],
    },
    {
      role: 'assistant',
      text: '',
      toolUses: [{ tool_use_id: 'toolu_0000r1', tool: 'mcp__waiting-on-you__resolve', input: { id: 'resv01' } }],
    },
    {
      role: 'user',
      text: [
        'The waiting-on-you plugin sent a message:',
        'The user marked done on the "Waiting on you" pane: Answered item [done01]',
        '',
        'This is how Claude Code surfaces a prompt a plugin submits between turns.',
      ].join('\n'),
      toolUses: [],
    },
  ]

  const { submitted, opened } = engine(on, { stored, sessionId: 'new-session', messages })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  expect(opened).toEqual(['waiting-on-you'])
  const pane = await mountPane($)
  expect(await pane.find({ type: 'Text', text: /Answered item/ })).toBeUndefined()
  expect(await pane.find({ type: 'Text', text: /Resolved item/ })).toBeUndefined()
  expect(await pane.find({ type: 'Text', text: /Denied add/ })).toBeUndefined()
  expect((await pane.find({ type: 'Text', text: /Upgrade the server/ }))?.text).toBe('Upgrade the server now?')
  // A transcript row carries no time, so a replayed item shows none.
  expect(await pane.find({ type: 'Text', text: MINUTE })).toBeUndefined()
  await pane.press({ key: 'fwd001-0' })

  expect(submitted).toEqual(['The user picked "Later" on the "Waiting on you" pane: Upgrade the server now? [fwd001]'])
  await pane.unmount()
})

test('items updates are marked lasts: transcript', async ($, on) => {
  const keptFlags: Array<string | undefined> = []
  on('state.set', (_, e, next) => {
    if (e.plugin === 'waiting-on-you' && e.key === 'items') {
      keptFlags.push(e.lasts)
    }

    return next(e)
  })
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_0000abc123', title: 'Check CI' })
  await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'abc123' })

  expect(keptFlags).toEqual(['transcript', 'transcript'])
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

const notification = (lines: string[]) =>
  ['<task-notification>', ...lines, '</task-notification>'].join('\n')

const shellEnd = (taskId: string, end: string) =>
  notification([
    `<task-id>${taskId}</task-id>`,
    `<status>${end.startsWith('failed') ? 'failed' : 'completed'}</status>`,
    `<summary>Background command "Wait for approval, exit code 9 in the name" ${end}</summary>`,
  ])

const taskNotice = ($: TestEngine, text: string) => $.prompt.submit({ text, wait: false, origin: { kind: 'task-notification' } })

test('a watch task that exits with a listed code clears its item and tells the agent beside the notification', async ($, on) => {
  const { submitted, contexts, closed } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_watch1',
    title: 'Approve the push',
    watch: 'bapprove1',
    dismissOn: [0, 3],
  })
  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /clears itself/ }))?.text).toBe(
    'clears itself when its watch exits 0 or 3',
  )
  await pane.unmount()

  await taskNotice($, shellEnd('bother1', 'completed (exit code 0)'))
  await taskNotice($, shellEnd('bapprove1', 'failed with exit code 3'))

  expect(contexts.at(-1)).toEqual([
    'waiting-on-you: task bapprove1 exited 3, so the item "Approve the push" [watch1] left the pane.',
  ])
  expect(closed).toEqual(['waiting-on-you'])
  expect(submitted).toHaveLength(2)
  const after = await mountPane($)
  expect((await after.find({ type: 'Text' }))?.text).toBe('Nothing waiting on you.')
  await after.unmount()
})

test('an unlisted exit or a stopped watch leaves the item, marked, and the agent is told', async ($, on) => {
  const { contexts } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_grep01',
    title: 'Merge the PR',
    watch: 'bgrep1',
    dismissOn: [0],
  })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_stop01', title: 'Plug in the card', watch: 'bstop1' })

  await taskNotice($, shellEnd('bgrep1', 'completed (exit code 1: No matches found)'))
  await taskNotice(
    $,
    notification([
      '<task-id>bstop1</task-id>',
      '<task-id>__orphan_summary__:shell</task-id>',
      '<status>stopped</status>',
      "<summary>Background shell command didn't finish before the previous session ended</summary>",
    ]),
  )

  expect(contexts).toEqual([
    [
      'waiting-on-you: task bgrep1 exited 1, so the item "Merge the PR" [grep01] stays on the pane until the user answers it or you resolve it.',
    ],
    [
      'waiting-on-you: task bstop1 stopped, so the item "Plug in the card" [stop01] stays on the pane until the user answers it or you resolve it.',
    ],
  ])
  const pane = await mountPane($)
  expect((await pane.find({ type: 'Text', text: /its watch exited 1/ }))?.text).toBe(
    'its watch exited 1, so it stays until you answer',
  )
  expect((await pane.find({ type: 'Text', text: /its watch stopped/ }))?.text).toBe(
    'its watch stopped, so it stays until you answer',
  )
  await pane.unmount()
  const refused = await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_late01', title: 'Late', watch: 'bgrep1' })
  expect(refused.isError).toBe(true)
  expect(refused.text).toBe('task bgrep1 already exited 1; add the item without watch if the user still needs to act')
})

test('the dismiss button asks first; a dismiss starts no turn and the agent reads it beside the next prompt', async ($, on) => {
  const { submitted, contexts, closed } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_dism01', title: 'Merge the PR' })

  const pane = await mountPane($)
  await pane.press({ key: 'dismiss-dism01' })
  expect(await pane.find({ type: 'Button', key: 'dism01' })).toBeUndefined()
  await pane.press({ key: 'dismiss-no-dism01' })
  expect(await pane.find({ type: 'Button', key: 'dism01' })).toBeDefined()
  await pane.press({ key: 'dismiss-dism01' })
  await pane.press({ key: 'dismiss-yes-dism01' })

  expect(submitted).toEqual([])
  expect(closed).toEqual(['waiting-on-you'])
  expect((await pane.find({ type: 'Text' }))?.text).toBe('Nothing waiting on you.')
  await pane.unmount()

  await $.prompt.submit({ text: 'next thing', wait: false, origin: { kind: 'composer' } })
  await $.prompt.submit({ text: 'and another', wait: false, origin: { kind: 'composer' } })
  expect(contexts).toEqual([
    ['waiting-on-you: the user dismissed the item "Merge the PR" [dism01] without answering it.'],
    [],
  ])
})

const ended = (taskId: string, status: string, summary: string) =>
  notification([`<task-id>${taskId}</task-id>`, `<status>${status}</status>`, `<summary>${summary}</summary>`])

test('exit codes come from after the quoted description, for commands, Monitors and agents', async ($, on) => {
  const { contexts } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const watch = async (id: string, task: string, dismissOn?: number[]) =>
    $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: `toolu_${id}`, title: id, watch: task, dismissOn })
  await watch('mon001', 'bmon1', [0])
  await watch('lim001', 'alim1')
  await watch('kil001', 'bkil1')
  await watch('agt001', 'aagt1')

  await taskNotice($, ended('bmon1', 'failed', 'Monitor "poll until merged, exit code 0 when merged" script failed (exit 2)'))
  await taskNotice($, ended('alim1', 'completed', 'Agent "triage" stopped at its 40-turn limit (partial result returned)'))
  await taskNotice($, ended('bkil1', 'killed', 'Background command "wait for CI" was stopped'))
  await taskNotice($, ended('aagt1', 'completed', 'Agent "review" is waiting on its own background work'))
  await taskNotice($, ended('aagt1', 'failed', 'Agent "review" failed: an API error'))

  expect(contexts.map(lines => lines.join('\n').replace(/ so the item .*/, ''))).toEqual([
    'waiting-on-you: task bmon1 exited 2,',
    'waiting-on-you: task alim1 stopped,',
    'waiting-on-you: task bkil1 stopped,',
    '',
    'waiting-on-you: task aagt1 exited 1,',
  ])
  expect(contexts[4]?.[0]).toContain('left the pane')
})

test('add refuses a dismissOn without an integer', async ($, on) => {
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const refused = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_empty1',
    title: 'Merge',
    watch: 'bx',
    dismissOn: [],
  })
  expect(refused.isError).toBe(true)
  expect(refused.text).toBe('dismissOn needs at least one integer exit code; leave it out to clear the item on any exit')
})

test('a double press dismisses once, and a dropped prompt keeps the dismissal for the next one', async ($, on) => {
  const { contexts, stored } = engine(on, { drops: text => text === 'blocked' })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_twice1', title: 'Merge the PR' })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_other1', title: 'Plug in the card' })

  const pane = await mountPane($)
  await pane.press({ key: 'dismiss-twice1' })
  await Promise.all([pane.press({ key: 'dismiss-yes-twice1' }), pane.press({ key: 'dismiss-yes-twice1' })])
  expect((await pane.find({ type: 'Text', text: /Plug in/ }))?.text).toBe('Plug in the card')
  await pane.unmount()

  await $.prompt.submit({ text: 'blocked', wait: false, origin: { kind: 'composer' } })
  await $.prompt.submit({ text: 'next', wait: false, origin: { kind: 'composer' } })
  expect(contexts).toEqual([['waiting-on-you: the user dismissed the item "Merge the PR" [twice1] without answering it.']])
  expect(stored.get('dismissed:session-1')).toEqual({ savedAt: 10_000_000_000, ids: ['twice1'] })
})

test('a transcript replay drops dismissed and watch-cleared items and remembers the ended task', async ($, on) => {
  const stored = new Map<string, unknown>([['dismissed:session-1', { savedAt: 9_999_000_000, ids: ['gone01'] }]])
  const add = (id: string, input: Record<string, unknown>) => ({
    tool_use_id: `toolu_0000${id}`,
    tool: 'mcp__waiting-on-you__add',
    input,
  })
  const messages: TestMessage[] = [
    {
      role: 'assistant',
      text: '',
      toolUses: [
        add('gone01', { title: 'Dismissed' }),
        add('clr001', { title: 'Cleared', watch: 'bclr1', dismissOn: [0] }),
        add('kept01', { title: 'Kept', watch: 'bkept1', dismissOn: [0] }),
      ],
    },
    { role: 'user', text: shellEnd('bclr1', 'completed (exit code 0)'), toolUses: [] },
    { role: 'user', text: shellEnd('bkept1', 'failed with exit code 3'), toolUses: [] },
  ]
  engine(on, { stored, messages })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const pane = await mountPane($)
  expect(await pane.find({ type: 'Text', text: /^Dismissed$/ })).toBeUndefined()
  expect(await pane.find({ type: 'Text', text: /^Cleared$/ })).toBeUndefined()
  expect((await pane.find({ type: 'Text', text: /its watch/ }))?.text).toBe('its watch exited 3, so it stays until you answer')
  await pane.unmount()
  const refused = await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_late02', title: 'Late', watch: 'bclr1' })
  expect(refused.text).toBe('task bclr1 already exited 0; add the item without watch if the user still needs to act')
})

test('a routed option pressed with no note goes through woy-relay; the agent reads it beside its next prompt', async ($, on) => {
  const { submitted, contexts, commands, stored } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_route1',
    title: 'Enqueue #42 "now"? $(rm -rf ~)',
    options: ['yes', 'no'],
    route: ROUTE,
  })

  const pane = await mountPane($)
  await pane.press({ key: 'route1-0' })
  expect(submitted).toEqual([])
  expect(commands.length).toBe(1)
  expect(relayed(commands[0])).toEqual({
    agent: 'gates-mgr',
    ref: 'enqueue #42 by an outside author?',
    choice: 'yes',
    title: 'Enqueue #42 "now"? $(rm -rf ~)',
    followup: 'Enqueue #42 with --author-approved.',
  })
  expect((await pane.find({ type: 'Text' }))?.text).toBe('Nothing waiting on you.')
  await pane.unmount()

  await $.prompt.submit({ text: 'next thing', wait: false, origin: { kind: 'composer' } })
  expect(contexts).toEqual([
    [
      'waiting-on-you: the user picked "yes" on the item "Enqueue #42 "now"? $(rm -rf ~)" [route1]; woy-relay delivered it to gates-mgr.',
    ],
  ])
  expect(stored.get('dismissed:session-1')).toEqual({ savedAt: 10_000_000_000, ids: ['route1'] })
})

test('a routed item answered with a note, a note alone, or a failed, timed-out or missing relay comes as a prompt saying why', async ($, on) => {
  const outcomes: ((advance: (ms: number) => void) => RelayOutcome)[] = [
    () => exited(3, 'herdr-send: gates-mgr took the message but started no turn\n'),
    advance => {
      advance(60_000)
      return { deny: 'still running after 60000 ms' }
    },
    () => ({ deny: 'woy-relay: not found' }),
  ]
  const { submitted, commands } = engine(on, {
    relays: advance => (outcomes.shift() ?? (() => ({ deny: 'no outcome left' })))(advance),
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  const add = (id: string) =>
    $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: `toolu_${id}`, title: id, options: ['yes', 'no'], route: ROUTE })
  for (const id of ['note01', 'alone1', 'fail01', 'slow01', 'none01']) {
    await add(id)
  }

  const pane = await mountPane($)
  await pane.input({ key: 'note-note01', text: 'only after CI', kind: 'change' })
  await pane.press({ key: 'note01-0' })
  await pane.input({ key: 'note-alone1', text: 'ask me tomorrow' })
  await pane.press({ key: 'fail01-1' })
  await pane.press({ key: 'slow01-0' })
  await pane.press({ key: 'none01-0' })
  await pane.unmount()

  expect(commands.length).toBe(3)
  expect(relayed(commands[0]).followup).toBeUndefined()
  expect(submitted).toEqual([
    'The user picked "yes" on the "Waiting on you" pane: note01 [note01]\nNote: only after CI\nRouted to gates-mgr, not relayed: the user added a note.',
    'The user replied on the "Waiting on you" pane: alone1 [alone1]\nask me tomorrow\nRouted to gates-mgr, not relayed: the user answered without picking an option.',
    'The user picked "no" on the "Waiting on you" pane: fail01 [fail01]\nRouted to gates-mgr, not relayed: woy-relay exited 3, delivery unconfirmed: herdr-send: gates-mgr took the message but started no turn.',
    'The user picked "yes" on the "Waiting on you" pane: slow01 [slow01]\nRouted to gates-mgr, not relayed: woy-relay timed out after 60 s, delivery unconfirmed: still running after 60000 ms.',
    'The user picked "yes" on the "Waiting on you" pane: none01 [none01]\nRouted to gates-mgr, not relayed: woy-relay did not start: woy-relay: not found.',
  ])
})

test('add refuses a route without options, an agent or a ref', async ($, on) => {
  engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  for (const [input, id] of [
    [{ route: ROUTE }, 'nopt01'],
    [{ options: ['a'], route: { ref: 'x' } }, 'noag01'],
    [{ options: ['a'], route: { agent: 'gates-mgr', ref: ' ' } }, 'noref1'],
  ] as const) {
    const refused = await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: `toolu_${id}`, title: 'Merge', ...input })
    expect(refused.text).toBe('route needs options, and an agent and a ref that are not empty')
  }
})

test('a transcript replay keeps a routed item routed and drops one relayed under an earlier session id', async ($, on) => {
  const stored = new Map<string, unknown>([['dismissed:session-0', { savedAt: 9_999_000_000, ids: ['sent01'] }]])
  const add = (id: string) => ({
    tool_use_id: `toolu_0000${id}`,
    tool: 'mcp__waiting-on-you__add',
    input: { title: id, options: ['yes', 'no'], route: ROUTE },
  })
  const { commands } = engine(on, { stored, messages: [{ role: 'assistant', text: '', toolUses: [add('sent01'), add('open01')] }] })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const pane = await mountPane($)
  expect(await pane.find({ type: 'Text', text: /^sent01$/ })).toBeUndefined()
  expect((await pane.find({ type: 'Text', text: /goes straight/ }))?.text).toBe('a pick with no note goes straight to gates-mgr')
  await pane.press({ key: 'open01-1' })
  await pane.unmount()
  expect(relayed(commands[0])).toMatchObject({ agent: 'gates-mgr', choice: 'no' })
})

test("an answer's own prompt carries the relays and dismissals made since the last prompt", async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_sent02', title: 'sent02', options: ['yes'], route: ROUTE })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_next02', title: 'next02', options: ['yes'] })

  const pane = await mountPane($)
  await pane.press({ key: 'sent02-0' })
  await pane.press({ key: 'next02-0' })
  await pane.unmount()

  expect(submitted).toEqual([
    'The user picked "yes" on the "Waiting on you" pane: next02 [next02]\nwaiting-on-you: the user picked "yes" on the item "sent02" [sent02]; woy-relay delivered it to gates-mgr.',
  ])
})

test('herdr waiting_on_you token syncs on start, add, answer, dismiss, resolve, and watch clear', async ($, on) => {
  const { herdrCounts } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_hdr001', title: 'First' })
  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_hdr002',
    title: 'Second',
    watch: 'bhdr1',
    dismissOn: [0],
  })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_hdr003', title: 'Third' })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_hdr004', title: 'Fourth' })

  await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'hdr004' })
  await taskNotice($, shellEnd('bhdr1', 'completed (exit code 0)'))

  const pane = await mountPane($)
  await pane.press({ key: 'hdr001' })
  await pane.press({ key: 'dismiss-hdr003' })
  await pane.press({ key: 'dismiss-yes-hdr003' })
  await pane.unmount()

  expect(herdrCounts).toEqual([0, 1, 2, 3, 4, 3, 2, 1, 0])
})

test('restoring open items on session start syncs the herdr token and ignores sync failures', async ($, on) => {
  const stored = new Map<string, unknown>([
    [
      'items:session-1',
      {
        savedAt: 9_999_000_000,
        items: [
          { id: 'rst001', title: 'One' },
          { id: 'rst002', title: 'Two' },
        ],
      },
    ],
  ])
  const { submitted, herdrCounts } = engine(on, {
    stored,
    herdrSyncs: () => ({ deny: 'sh: not allowed' }),
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'rst001' })
  const pane = await mountPane($)
  await pane.press({ key: 'rst002' })
  await pane.unmount()

  expect(herdrCounts).toEqual([2, 1, 0])
  expect(submitted).toEqual(['The user marked done on the "Waiting on you" pane: Two [rst002]'])
})

test('multiSelect lets the user toggle multiple options and submit them with a note, and refuses route', async ($, on) => {
  const { submitted } = engine(on)
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const refused = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_mrte01',
    title: 'Bad route',
    options: ['a', 'b'],
    multiSelect: true,
    route: ROUTE,
  })
  expect(refused.isError).toBe(true)
  expect(refused.text).toBe('route does not support multiSelect')

  await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_mult01',
    title: 'Which checks?',
    options: ['lint', 'typecheck', 'e2e'],
    multiSelect: true,
  })

  const pane = await mountPane($)
  expect((await pane.find({ type: 'Button', key: 'mult01-0' }))?.props.label).toBe('[ ] lint')
  expect((await pane.find({ type: 'Button', key: 'submit-mult01' }))?.props.label).toBe('submit')

  // Pressing submit with nothing checked does nothing.
  await pane.press({ key: 'submit-mult01' })
  expect(submitted).toEqual([])

  // Toggle option 2, option 0, then uncheck and re-check option 2; submit carries note in option order.
  await pane.press({ key: 'mult01-2' })
  await pane.press({ key: 'mult01-0' })
  expect((await pane.find({ type: 'Button', key: 'mult01-0' }))?.props.label).toBe('[x] lint')
  expect((await pane.find({ type: 'Button', key: 'mult01-1' }))?.props.label).toBe('[ ] typecheck')
  expect((await pane.find({ type: 'Button', key: 'mult01-2' }))?.props.label).toBe('[x] e2e')
  expect((await pane.find({ type: 'Button', key: 'submit-mult01' }))?.props.label).toBe('submit (2)')
  await pane.input({ key: 'note-mult01', text: 'skip slow suite', kind: 'change' })
  await pane.press({ key: 'submit-mult01' })

  expect(submitted).toEqual([
    'The user picked "lint", "e2e" on the "Waiting on you" pane: Which checks? [mult01]\nNote: skip slow suite',
  ])
  await pane.unmount()
})

test('a transcript replay drops answered multiSelect items and preserves multiSelect on open items', async ($, on) => {
  const messages: TestMessage[] = [
    {
      role: 'assistant',
      text: '',
      toolUses: [
        {
          tool_use_id: 'toolu_0000msd001',
          tool: 'mcp__waiting-on-you__add',
          input: { title: 'Answered multi', options: ['a', 'b'], multiSelect: true },
        },
        {
          tool_use_id: 'toolu_0000mso001',
          tool: 'mcp__waiting-on-you__add',
          input: { title: 'Open multi', options: ['x', 'y'], multiSelect: true },
        },
      ],
    },
    {
      role: 'user',
      text: 'The user picked "a", "b" on the "Waiting on you" pane: Answered multi [msd001]',
      toolUses: [],
    },
  ]

  engine(on, { sessionId: 'replay-multi', messages })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const pane = await mountPane($)
  expect(await pane.find({ type: 'Text', text: /Answered multi/ })).toBeUndefined()
  expect((await pane.find({ type: 'Button', key: 'mso001-0' }))?.props.label).toBe('[ ] x')
  expect(await pane.find({ type: 'Button', key: 'submit-mso001' })).toBeDefined()
  await pane.unmount()
})

test('list defaults to this session and list(all: true) exposes peer Claude Code and shared-store sessions', async ($, on) => {
  const stored = new Map<string, unknown>([
    [
      'open:peer-claude-2',
      {
        savedAt: CLOCK_START - 1000,
        sessionId: 'peer-claude-2',
        items: [{ id: 'peer01', title: 'Approve DNS change', detail: 'https://example.com/dns/1' }],
      },
    ],
    [
      'open:expired-claude',
      {
        savedAt: 0,
        sessionId: 'expired-claude',
        items: [{ id: 'exp001', title: 'Expired peer item' }],
      },
    ],
  ])
  engine(on, {
    stored,
    sessionId: 'coord-1',
    externalPeers: () => [
      {
        id: 'agy001',
        title: 'Merge scro PR #42',
        detail: 'https://github.com/dsfaccini/scro/pull/42',
        sessionId: 'conv-agy-1',
        paneId: 'w5B:p2',
        agentName: 'backend-mgr',
        agentKind: 'agy',
      },
    ],
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__waiting-on-you__add', tool_use_id: 'toolu_own001', title: 'Confirm rollout window' })

  const ownDefault = await $.tool.call({ tool: 'mcp__waiting-on-you__list' })
  const ownFalse = await $.tool.call({ tool: 'mcp__waiting-on-you__list', all: false })
  expect(ownDefault.result).toBe('- [own001] Confirm rollout window')
  expect(ownFalse.result).toBe(ownDefault.result)

  const allRes = await $.tool.call({ tool: 'mcp__waiting-on-you__list', all: true })
  expect(allRes.result).toContain('- [own001] Confirm rollout window (owner: this session, agent: claude, session: coord-1)')
  expect(allRes.result).toContain('- [peer01] Approve DNS change (owner: agent: claude, session: peer-claude-2)')
  expect(allRes.result).toContain('- [agy001] Merge scro PR #42 (owner: agent: backend-mgr (agy), pane: w5B:p2, session: conv-agy-1)')
  expect(allRes.result).not.toContain('exp001')

  // Resolve refuses peer items and explains ownership.
  const denyPeer = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'peer01' })
  expect(denyPeer.isError).toBe(true)
  expect(denyPeer.text).toContain('belongs to another session')
  expect(denyPeer.text).toContain('peer-claude-2')

  const denyExt = await $.tool.call({ tool: 'mcp__waiting-on-you__resolve', id: 'agy001' })
  expect(denyExt.isError).toBe(true)
  expect(denyExt.text).toContain('belongs to another session')
  expect(denyExt.text).toContain('backend-mgr')
})

test('add rejects duplicates across sessions, allows distinct targets, and allows allowDuplicate override', async ($, on) => {
  const stored = new Map<string, unknown>([
    [
      'open:peer-claude-2',
      {
        savedAt: CLOCK_START - 1000,
        sessionId: 'peer-claude-2',
        items: [
          {
            id: 'peer10',
            title: 'Approve prod deploy',
            detail: 'Run `scro approval approve apr_9f82ab12` and `ashburn-upgrade`',
          },
          {
            id: 'peer11',
            title: 'Plug in the SD card',
          },
        ],
      },
    ],
  ])
  engine(on, {
    stored,
    sessionId: 'coord-1',
    externalPeers: () => [
      {
        id: 'agy042',
        title: 'Merge scro PR #42',
        detail: 'https://github.com/dsfaccini/scro/pull/42',
        sessionId: 'conv-agy-1',
        paneId: 'w5B:p2',
      },
    ],
  })
  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })

  const dupUrl = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_dup001',
    title: 'Review pull request',
    detail: 'https://github.com/dsfaccini/scro/pull/42/checks',
  })
  expect(dupUrl.isError).toBe(true)
  expect(dupUrl.text).toContain('agy042')
  expect(dupUrl.text).toContain('matching URL')
  expect(dupUrl.text).toContain('allowDuplicate: true')

  const dupId = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_dup002',
    title: 'Pending approval',
    detail: 'Approval apr_9f82ab12',
  })
  expect(dupId.isError).toBe(true)
  expect(dupId.text).toContain('peer10')
  expect(dupId.text).toContain('matching ID apr_9f82ab12')

  const dupCmd = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_dup003',
    title: 'Please run ashburn-upgrade',
  })
  expect(dupCmd.isError).toBe(true)
  expect(dupCmd.text).toContain('peer10')
  expect(dupCmd.text).toContain('matching command `ashburn-upgrade`')

  const dupTitle = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_dup004',
    title: 'Plug in SD card',
  })
  expect(dupTitle.isError).toBe(true)
  expect(dupTitle.text).toContain('peer11')
  expect(dupTitle.text).toContain('similar title')

  // Distinct PR number in same repo is not blocked.
  const okDistinct = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_ok0043',
    title: 'Merge scro PR #43',
    detail: 'https://github.com/dsfaccini/scro/pull/43',
  })
  expect(okDistinct.isError).toBeFalsy()
  expect(okDistinct.result).toContain('Added as ok0043')

  // Explicit allowDuplicate: true succeeds even on a duplicate match.
  const okOverride = await $.tool.call({
    tool: 'mcp__waiting-on-you__add',
    tool_use_id: 'toolu_ovr001',
    title: 'Plug in SD card',
    allowDuplicate: true,
  })
  expect(okOverride.isError).toBeFalsy()
  expect(okOverride.result).toContain('Added as ovr001')
})
