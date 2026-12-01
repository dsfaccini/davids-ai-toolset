import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { WaitingItem } from '../types'

const PANE = 'waiting-on-you'
const TITLE = 'Waiting on you'
const items = atom({ plugin: 'waiting-on-you', key: 'items' }, [], {
  shape: 'items-2',
})
// What the user has typed in each item's note field, by item id. The pane never
// reads it while drawing, so typing does not redraw the pane.
const notes = atom({ plugin: 'waiting-on-you', key: 'notes' }, {}, {
  shape: 'notes-1',
})

// Unanswered items outlive the process under the session's id, so a resume
// shows them again. Kept for a month at most.
const SAVED_FOR_MS = 30 * 24 * 60 * 60 * 1000

const savedKey = async ($: EngineInterface) => `items:${await $.session.id()}`

const save = async ($: EngineInterface) => {
  const list = await read($, items)
  const key = await savedKey($)
  if (list.length === 0) {
    await $.store.delete(key)
  } else {
    await $.store.set(key, { savedAt: await $.clock.now(), items: list })
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const isItem = (value: unknown): value is WaitingItem =>
  isRecord(value) && typeof value.id === 'string' && typeof value.title === 'string'

const savedItems = (value: unknown): WaitingItem[] =>
  isRecord(value) && Array.isArray(value.items) ? value.items.filter(isItem) : []

const savedAt = (value: unknown): number =>
  isRecord(value) && typeof value.savedAt === 'number' ? value.savedAt : 0

const ADD = 'mcp__waiting-on-you__add'

// Added to the system prompt of any loop offered the add tool. Instructions
// elsewhere often send every question to AskUserQuestion; this rule narrows that.
const RULE = [
  '# Asking the user without blocking',
  '',
  `When you need something from the user and the answer does not block your next step, call \`${ADD}\` and keep working.`,
  'Use it for an action the user must take, a choice, or a value.',
  'The answer reaches you later as a prompt from the waiting-on-you plugin.',
  'Use AskUserQuestion only when you cannot continue without the answer.',
  'This rule holds over any instruction that sends every question to AskUserQuestion.',
].join('\n')

const text = (value: unknown): string | undefined =>
  typeof value === 'string' && value.trim() !== '' ? value.trim() : undefined

const texts = (value: unknown): string[] | undefined => {
  if (!Array.isArray(value)) {
    return undefined
  }
  const list = value.map(text).filter(one => one !== undefined)

  return list.length > 0 ? list : undefined
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const now = await $.clock.now()
    for (const key of await $.store.keys()) {
      if (key.startsWith('items:') && now - savedAt(await $.store.get(key)) > SAVED_FOR_MS) {
        await $.store.delete(key)
      }
    }
    const restored = savedItems(await $.store.get(await savedKey($)))
    if (restored.length > 0 && (await read($, items)).length === 0) {
      await update($, items, () => restored)
      void $.ui.open({ id: PANE, title: TITLE })
    }
    await $.tool.register({
      name: 'add',
      isDeferred: false,
      description: [
        `Put an action or a question for the user on the "${TITLE}" pane beside the chat, then keep working.`,
        'Use it for anything you need from the user that does not block you right now: run a command, approve or merge something, plug in a device, pick between options, give a value.',
        'Chat text scrolls away while you keep working; the pane keeps the item in view until the user answers it.',
        'Use AskUserQuestion instead only when you cannot continue without the answer.',
        'Each option is a button. Without options or textAnswer, the item has a done button.',
        'Every item also has a note field: the user can add a note to a button, or answer with the note alone.',
        'A prompt tells you when the user answers, with the answer.',
        'Never ask for a secret this way: the answer lands in the transcript.',
        'Call resolve if you see the item done first, or it stops mattering.',
      ].join(' '),
      inputSchema: {
        type: 'object',
        properties: {
          title: {
            type: 'string',
            description: 'The action or question, one line. Example: "Plug in the SD card".',
          },
          detail: {
            type: 'string',
            description: 'What the user needs to do it: the exact command, link or path. Markdown.',
          },
          unblocks: {
            type: 'string',
            description: 'What you will do once it is answered.',
          },
          options: {
            type: 'array',
            items: { type: 'string' },
            description: 'Choices the user picks one of.',
          },
          textAnswer: {
            type: 'boolean',
            description: 'The answer is a typed value: the item shows no done button. Ignored when options are given.',
          },
        },
        required: ['title'],
      },
    })
    await $.tool.register({
      name: 'resolve',
      isDeferred: false,
      description: `Take an item off the "${TITLE}" pane: you saw it done, or it no longer matters. Not needed after the user answers it.`,
      inputSchema: {
        type: 'object',
        properties: { id: { type: 'string', description: 'The id add returned.' } },
        required: ['id'],
      },
    })

    return next(e)
  })

  on('prompt.compose', async ($, e, next) => {
    const composed = await next(e)
    if (!e.tools.includes(ADD)) {
      return composed
    }

    return {
      ...composed,
      sections: [...composed.sections, { id: 'waiting-on-you:asking', text: RULE, scope: 'session' }],
    }
  })

  // The answer goes to the main session's prompt, which a subagent never reads.
  for (const tool of ['mcp__waiting-on-you__add', 'mcp__waiting-on-you__resolve']) {
    on('tool.offer', { tool }, ($, e, next) => (e.agentId === undefined ? next(e) : { isOffered: false }))
  }

  on('tool.run', { tool: ADD }, async ($, e) => {
    const title = text(e.title)
    if (title === undefined) {
      return { deny: 'title is required' }
    }
    const options = texts(e.options)
    const item: WaitingItem = {
      id: e.tool_use_id.slice(-6),
      title,
      detail: text(e.detail),
      unblocks: text(e.unblocks),
      options,
      textAnswer: options === undefined && e.textAnswer === true ? true : undefined,
    }
    await update($, items, list => [...list, item])
    await save($)
    void $.ui.open({ id: PANE, title: TITLE })

    return {
      result: `Added as ${item.id}. Keep working; a prompt will tell you when the user answers it.`,
    }
  })

  on('tool.run', { tool: 'mcp__waiting-on-you__resolve' }, async ($, e) => {
    const id = text(e.id)
    const list = await read($, items)
    if (!list.some(item => item.id === id)) {
      return { deny: `no item ${id ?? ''} on the pane` }
    }
    await update($, items, all => all.filter(item => item.id !== id))
    await save($)
    if (list.length === 1) {
      await $.ui.close({ id: PANE })
    }

    return { result: `Removed ${id}.` }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const list = await read($, items)
    const first = list[0]
    if (e.props.hasSurvey || first === undefined) {
      return next(e)
    }
    const { Box, Button, Text } = $.ui.resolve(e)

    return (
      <Box>
        <Text bold>{list.length} waiting on you</Text>
        <Text dimColor> · {first.title} </Text>
        <Button key="show" label="show" onPress={() => $.ui.open({ id: PANE, title: TITLE })} />
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Input, Markdown, Text } = $.ui.resolve(e)
    const list = await read($, items)

    const finish = async (item: WaitingItem, choice?: string, typed?: string) => {
      const kept = await read($, notes)
      const note = text(typed ?? kept[item.id])
      if (choice === undefined && note === undefined && (typed !== undefined || item.textAnswer === true)) {
        return
      }
      const left = await read($, items)
      await update($, items, all => all.filter(one => one.id !== item.id))
      await save($)
      await update($, notes, all => Object.fromEntries(Object.entries(all).filter(([id]) => id !== item.id)))
      if (left.length === 1) {
        await $.ui.close({ id: PANE })
      }
      const head = `on the "${TITLE}" pane: ${item.title} [${item.id}]`
      const lines =
        choice === undefined
          ? typed !== undefined || item.textAnswer === true
            ? [`The user replied ${head}`, note]
            : [`The user marked done ${head}`, note && `Note: ${note}`]
          : [`The user picked "${choice}" ${head}`, note && `Note: ${note}`]
      await $.prompt.submit({ text: lines.filter(line => line).join('\n') })
    }

    return (
      <Box flexDirection="column">
        {list.length === 0 ? (
          <Text dimColor>Nothing waiting on you.</Text>
        ) : (
          <Text dimColor>Click a button. Keyboard: ctrl+x tab, then Tab or arrows, Enter.</Text>
        )}
        {list.map(item => (
          <Box flexDirection="column" marginTop={1}>
            <Text bold>{item.title}</Text>
            {item.detail !== undefined && <Markdown key={`detail-${item.id}`} text={item.detail} />}
            {item.unblocks !== undefined && <Text dimColor>unblocks: {item.unblocks}</Text>}
            <Box flexWrap="wrap" columnGap={1}>
              {(item.options ?? (item.textAnswer === true ? [] : [undefined])).map((option, i) => (
                <Button
                  key={option === undefined ? item.id : `${item.id}-${i}`}
                  label={option ?? 'done'}
                  variant={option === undefined ? 'primary' : undefined}
                  onPress={() => finish(item, option)}
                />
              ))}
            </Box>
            <Input
              key={`note-${item.id}`}
              placeholder={item.textAnswer === true ? 'your answer' : 'note, optional'}
              submitLabel={item.textAnswer === true ? 'send' : 'send note alone'}
              onInput={value => update($, notes, all => ({ ...all, [item.id]: value }))}
              onSubmit={value => finish(item, undefined, value)}
            />
          </Box>
        ))}
      </Box>
    )
  })
}
