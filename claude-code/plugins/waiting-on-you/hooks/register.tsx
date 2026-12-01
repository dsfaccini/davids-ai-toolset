import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { WaitingItem } from '../types'

const PANE = 'waiting-on-you'
const TITLE = 'Waiting on you'
const items = atom({ plugin: 'waiting-on-you', key: 'items' }, [], {
  shape: 'items-2',
})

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
    await $.tool.register({
      name: 'add',
      isDeferred: false,
      description: [
        `Put an action or a question for the user on the "${TITLE}" pane beside the chat, then keep working.`,
        'Use it for anything you need from the user that does not block you right now: run a command, approve or merge something, plug in a device, pick between options, give a value.',
        'Chat text scrolls away while you keep working; the pane keeps the item in view until the user answers it.',
        'Use AskUserQuestion instead only when you cannot continue without the answer.',
        'With neither options nor textAnswer, the user marks the item done. A prompt tells you when they do, with their answer.',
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
            description: 'The user types a value. Ignored when options are given.',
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

  // The answer goes to the main session's prompt, which a subagent never reads.
  for (const tool of ['mcp__waiting-on-you__add', 'mcp__waiting-on-you__resolve']) {
    on('tool.offer', { tool }, ($, e, next) => (e.agentId === undefined ? next(e) : { isOffered: false }))
  }

  on('tool.run', { tool: 'mcp__waiting-on-you__add' }, async ($, e) => {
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
    const { Box, Button, Input, Markdown, Select, Text } = $.ui.resolve(e)
    const list = await read($, items)

    const finish = async (item: WaitingItem, answer?: string) => {
      const left = await read($, items)
      await update($, items, all => all.filter(one => one.id !== item.id))
      if (left.length === 1) {
        await $.ui.close({ id: PANE })
      }
      const head = `on the "${TITLE}" pane: ${item.title} [${item.id}]`
      await $.prompt.submit({
        text: answer === undefined ? `The user marked done ${head}` : `The user answered ${head}\n${answer}`,
      })
    }

    return (
      <Box flexDirection="column">
        {list.length === 0 && <Text dimColor>Nothing waiting on you.</Text>}
        {list.map(item => (
          <Box flexDirection="column" marginBottom={1}>
            <Box>
              {item.options === undefined && item.textAnswer !== true && (
                <Button key={item.id} label="done" onPress={() => finish(item)} />
              )}
              <Text bold> {item.title}</Text>
            </Box>
            {item.detail !== undefined && <Markdown key={`detail-${item.id}`} text={item.detail} />}
            {item.options !== undefined && (
              <Select
                key={`pick-${item.id}`}
                options={item.options.map((option, i) => ({ key: `${i}`, value: option, label: option }))}
                onSelect={value => finish(item, value)}
              />
            )}
            {item.textAnswer === true && (
              <Input
                key={`text-${item.id}`}
                placeholder="type, then Enter"
                submitLabel="send"
                onSubmit={value => (value.trim() === '' ? undefined : finish(item, value.trim()))}
              />
            )}
            {item.unblocks !== undefined && <Text dimColor>unblocks: {item.unblocks}</Text>}
          </Box>
        ))}
      </Box>
    )
  })
}
