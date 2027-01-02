import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Route, WaitingItem } from '../types'

const PANE = 'waiting-on-you'
const TITLE = 'Waiting on you'
// Full-screen over the chat wherever the surface seats it that way (the
// comfortable shape on a phone); docked beside the chat where it does not.
// Escape closes it as the person's own close does; a typed, unsent note
// survives that close (see the draft helpers below), so leaving loses nothing.
const openFull = { id: PANE, title: TITLE, placement: 'full', focus: true, closeOnEscape: true } as const
const items = atom({ plugin: 'waiting-on-you', key: 'items' }, [], {
  shape: 'items-2',
})
const dismissing = atom({ plugin: 'waiting-on-you', key: 'dismissing' }, [], {
  shape: 'dismissing-1',
})
const selections = atom({ plugin: 'waiting-on-you', key: 'selections' }, {}, {
  shape: 'selections-1',
})
// What the user has typed in each item's note field, by item id. It is not in
// $.state, where reading it while drawing would redraw the pane on each key.
const drafts = new Map<string, string>()
// The same drafts mirrored into $.store, so a note typed but not sent survives
// closing the pane or restarting Claude Code. The Map above stays what the pane
// reads (store writes per key must not redraw it); the mirror is written whole
// on each change, so concurrent writes cannot clobber each other.
const persistedDrafts: Record<string, string> = {}
const draftsKey = async ($: EngineInterface) => `drafts:${await $.session.id()}`

const savedDrafts = (value: unknown): Record<string, string> =>
  isRecord(value) && isRecord(value.notes)
    ? Object.fromEntries(
        Object.entries(value.notes).filter(
          (entry): entry is [string, string] => typeof entry[1] === 'string' && entry[1] !== '',
        ),
      )
    : {}

const persistDrafts = async ($: EngineInterface): Promise<void> => {
  await $.store.set(await draftsKey($), { savedAt: await $.clock.now(), notes: { ...persistedDrafts } })
}

const setDraft = async ($: EngineInterface, id: string, textValue: string): Promise<void> => {
  if (textValue !== '') {
    drafts.set(id, textValue)
    persistedDrafts[id] = textValue
  } else {
    drafts.delete(id)
    delete persistedDrafts[id]
  }
  await persistDrafts($)
}
// Lines for the agent about items the user dismissed, or answered through a
// relay, attached to the next prompt so neither starts a turn.
const asideNotes: string[] = []
// How each background task this process heard end did so, by task id, so add can
// refuse to watch a task that already ended.
const endedTasks = new Map<string, TaskEnd>()

const noteKey = (item: WaitingItem) => `note-${item.id}`

const noteLabels = (item: WaitingItem) =>
  item.textAnswer === true
    ? { placeholder: 'your answer', submitLabel: 'send' }
    : { placeholder: 'note, optional', submitLabel: 'send note alone' }

// One-time migration and expiry cleanup for items stored under the session id.
const SAVED_FOR_MS = 30 * 24 * 60 * 60 * 1000

const savedKey = async ($: EngineInterface) => `items:${await $.session.id()}`
// The ids of the items the user dismissed, or answered through a relay, in a
// session. Neither leaves a line in the transcript, so a resume that replays a
// transcript reads these, every session's.
const dismissedKey = async ($: EngineInterface) => `dismissed:${await $.session.id()}`

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const isItem = (value: unknown): value is WaitingItem =>
  isRecord(value) && typeof value.id === 'string' && typeof value.title === 'string'

const savedItems = (value: unknown): WaitingItem[] =>
  isRecord(value) && Array.isArray(value.items) ? value.items.filter(isItem) : []

const savedAt = (value: unknown): number =>
  isRecord(value) && typeof value.savedAt === 'number' ? value.savedAt : 0

const savedIds = (value: unknown): string[] =>
  isRecord(value) && Array.isArray(value.ids) ? value.ids.filter((id): id is string => typeof id === 'string') : []

const ADD = 'mcp__waiting-on-you__add'
const RESOLVE = 'mcp__waiting-on-you__resolve'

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

const toRoute = (value: unknown, options: readonly string[] | undefined): Route | undefined => {
  const agent = isRecord(value) ? text(value.agent) : undefined
  const ref = isRecord(value) ? text(value.ref) : undefined
  if (!isRecord(value) || agent === undefined || ref === undefined || options === undefined) {
    return undefined
  }
  const followups = Object.fromEntries(
    options.flatMap(option => {
      const followup = isRecord(value.followups) ? text(value.followups[option]) : undefined
      return followup === undefined ? [] : [[option, followup]]
    }),
  )

  return { agent, ref, followups: Object.keys(followups).length > 0 ? followups : undefined }
}

const texts = (value: unknown): string[] | undefined => {
  if (!Array.isArray(value)) {
    return undefined
  }
  const list = value.map(text).filter(one => one !== undefined)

  return list.length > 0 ? list : undefined
}

const toItem = (id: string, input: Readonly<Record<string, unknown>>): WaitingItem | undefined => {
  const title = text(input.title)
  if (title === undefined) {
    return undefined
  }
  const options = texts(input.options)
  const multiSelect = options !== undefined && input.multiSelect === true ? true : undefined
  const watch = text(input.watch)
  const dismissOn = Array.isArray(input.dismissOn) ? input.dismissOn.filter(Number.isInteger) : []

  return {
    id,
    title,
    detail: text(input.detail),
    unblocks: text(input.unblocks),
    options,
    multiSelect,
    textAnswer: options === undefined && input.textAnswer === true ? true : undefined,
    watch,
    dismissOn: watch !== undefined && dismissOn.length > 0 ? dismissOn : undefined,
    route: multiSelect === true ? undefined : toRoute(input.route, options),
  }
}

// How a background task ended: an exit code, or stopped (killed, still running
// when the session ended, or a subagent cut off at its turn limit). A task that
// reports no code (a subagent, a Monitor whose stream ended) exits 0 when it
// completed and 1 when it failed.
type TaskEnd = { exit: number } | { stopped: true }

const describeEnd = (end: TaskEnd): string => ('exit' in end ? `exited ${end.exit}` : 'stopped')

const tag = (block: string, name: string): string[] =>
  [...block.matchAll(new RegExp(`<${name}>([\\s\\S]*?)</${name}>`, 'g'))].map(match => (match[1] ?? '').trim())

// Reads Claude Code's <task-notification> blocks: each names its task ids, its
// status (completed, failed, killed, stopped) and, in its summary, the exit code:
// "completed (exit code 1: ...)" for a command, "script failed (exit 2)" for a
// Monitor. Status alone misleads: grep's exit 1 arrives as completed. The summary
// quotes the task's description first, which the agent wrote and may itself say
// "exit code 0", so only what follows the closing quote is read.
const taskEnds = (prompt: string): Map<string, TaskEnd> => {
  const ends = new Map<string, TaskEnd>()
  for (const block of tag(prompt, 'task-notification')) {
    const status = tag(block, 'status')[0]
    const summary = tag(block, 'summary')[0] ?? ''
    const outcome = summary.slice(summary.lastIndexOf('"') + 1)
    if (status === undefined || /is waiting on its own background work/.test(outcome)) {
      continue
    }
    const code = /exit(?: code)? (-?\d+)/.exec(outcome)?.[1]
    const end: TaskEnd | undefined =
      status === 'killed' || status === 'stopped' || /turn limit/.test(outcome)
        ? { stopped: true }
        : code !== undefined
          ? { exit: Number(code) }
          : status === 'completed'
            ? { exit: 0 }
            : status === 'failed'
              ? { exit: 1 }
              : undefined
    if (end !== undefined) {
      for (const id of tag(block, 'task-id')) {
        ends.set(id, end)
      }
    }
  }

  return ends
}

const clears = (item: WaitingItem, end: TaskEnd): boolean =>
  'exit' in end && (item.dismissOn === undefined || item.dismissOn.includes(end.exit))

// Applies ended tasks to the items watching them: a clearing exit takes the item
// off, any other end marks it. Returns what is left and a line per item for the agent.
const settle = (list: readonly WaitingItem[], ends: ReadonlyMap<string, TaskEnd>) => {
  const notes: string[] = []
  const left = list.flatMap(item => {
    const end = item.watch === undefined || item.watchEnded !== undefined ? undefined : ends.get(item.watch)
    if (end === undefined) {
      return [item]
    }
    const head = `waiting-on-you: task ${item.watch} ${describeEnd(end)}, so the item "${item.title}" [${item.id}]`
    if (clears(item, end)) {
      notes.push(`${head} left the pane.`)
      return []
    }
    notes.push(`${head} stays on the pane until the user answers it or you resolve it.`)
    return [{ ...item, watchEnded: describeEnd(end) }]
  })

  return { left, notes }
}

const pad = (value: number): string => String(value).padStart(2, '0')

// When the item was added, in local time to the minute.
const createdLine = (ms: number): string => {
  const at = new Date(ms)
  return `${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`
}

const watchLine = (item: WaitingItem): string | undefined =>
  item.watch === undefined
    ? undefined
    : item.watchEnded !== undefined
      ? `its watch ${item.watchEnded}, so it stays until you answer`
      : `clears itself when its watch exits${item.dismissOn === undefined ? '' : ` ${item.dismissOn.join(' or ')}`}`

// A terminal can't scroll a pane sideways, and Markdown draws a table at full
// width, so a table wider than the pane wraps the tail of each row onto the
// next line. Such a table becomes one bullet per row; one that fits stays.
const FENCE = /^\s*(```|~~~)/
const DELIMITER_ROW = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/

const cells = (row: string): string[] =>
  row
    .trim()
    .replace(/^\|/, '')
    .replace(/(?<!\\)\|$/, '')
    .split(/(?<!\\)\|/)
    .map(cell => cell.trim().replace(/\\\|/g, '|'))

// Terminal cells a cell's text takes once its code and bold marks are drawn.
// A code point from U+1100 counts two, wide or not, so the guess errs wide.
const cellWidth = (cell: string): number =>
  [...cell.replace(/`|\*\*|__/g, '')].reduce((sum, char) => sum + ((char.codePointAt(0) ?? 0) >= 0x1100 ? 2 : 1), 0)

const tableWidth = (header: string[], rows: string[][]): number =>
  header.reduce((sum, _, i) => sum + Math.max(...[header, ...rows].map(row => cellWidth(row[i] ?? ''))) + 3, 1)

const bullet = (header: string[], row: string[]): string =>
  row.flatMap((cell, i) => (cell === '' ? [] : [header[i] ? `${header[i]}: ${cell}` : cell])).join(' · ')

const fitTables = (markdown: string, columns: number): string => {
  const lines = markdown.split('\n')
  const out: string[] = []
  let fence: string | undefined
  let i = 0
  while (i < lines.length) {
    const line = lines[i] ?? ''
    const marker = FENCE.exec(line)?.[1]
    if (marker !== undefined) {
      fence = fence === undefined ? marker : fence === marker ? undefined : fence
    }
    const delimiter = lines[i + 1]
    if (
      fence !== undefined ||
      !line.includes('|') ||
      delimiter === undefined ||
      !delimiter.includes('|') ||
      !DELIMITER_ROW.test(delimiter)
    ) {
      out.push(line)
      i += 1
      continue
    }
    let end = i + 2
    while (end < lines.length && (lines[end] ?? '').includes('|') && (lines[end] ?? '').trim() !== '') {
      end += 1
    }
    const header = cells(line)
    const rows = lines.slice(i + 2, end).map(cells)
    if (tableWidth(header, rows) <= columns) {
      out.push(...lines.slice(i, end))
    } else {
      out.push(...rows.map(row => bullet(header, row)).filter(item => item !== '').map(item => `- ${item}`))
    }
    i = end
  }

  return out.join('\n')
}

type SessionMessage = {
  role: string
  text: string
  toolUses: readonly {
    tool_use_id: string
    tool: string
    input: unknown
    isError?: boolean
  }[]
}

const ANSWER_LINE = new RegExp(`^The user (?:marked done|replied|picked ".*") on the "${TITLE}" pane: .+ \\[([^\\]\\s]+)\\]$`)

const fromMessages = (messages: readonly SessionMessage[]): WaitingItem[] => {
  const open = new Map<string, WaitingItem>()
  for (const message of messages) {
    if (message.role === 'assistant') {
      for (const use of message.toolUses) {
        if (use.isError === true || !isRecord(use.input)) {
          continue
        }
        if (use.tool === ADD) {
          const item = toItem(use.tool_use_id.slice(-6), use.input)
          if (item !== undefined) {
            open.set(item.id, item)
          }
        } else if (use.tool === RESOLVE) {
          const id = text(use.input.id)
          if (id !== undefined) {
            open.delete(id)
          }
        }
      }
    } else if (message.role === 'user') {
      for (const line of message.text.split('\n')) {
        const match = ANSWER_LINE.exec(line)
        if (match?.[1] !== undefined) {
          open.delete(match[1])
        }
      }
      // A task notification replays as a user message: it ends watches again.
      const ends = taskEnds(message.text)
      for (const [id, end] of ends) {
        endedTasks.set(id, end)
      }
      const { left } = settle([...open.values()], ends)
      open.clear()
      for (const item of left) {
        open.set(item.id, item)
      }
    }
  }

  return [...open.values()]
}

// Syncs the open item count to herdr (`waiting_on_you` pane token) so the pane,
// its tab, and its workspace show the peach indicator dot and count. Runs via
// `sh -c` so the child reads HERDR_PANE_ID / HERDR_BIN_PATH / PATH directly and
// exits 0 cleanly when running outside herdr or when herdr is absent.
const HERDR_SYNC_TIMEOUT_MS = 2_000
const HERDR_SYNC_SCRIPT = [
  'if [ "${WAITING_ON_YOU_SKIP_HERDR:-}" = 1 ] || [ -z "${HERDR_PANE_ID:-}" ]; then exit 0; fi',
  'h="${HERDR_BIN_PATH:-}"',
  'if [ -z "$h" ] || [ ! -f "$h" ]; then h=$(command -v herdr 2>/dev/null || true); fi',
  '[ -n "$h" ] || exit 0',
  'if [ "$1" -gt 0 ]; then',
  '  exec "$h" pane report-metadata "$HERDR_PANE_ID" --source waiting-on-you --token "waiting_on_you=$1"',
  'else',
  '  exec "$h" pane report-metadata "$HERDR_PANE_ID" --source waiting-on-you --clear-token waiting_on_you',
  'fi',
].join('\n')

const syncHerdr = async ($: EngineInterface, openCount: number): Promise<void> => {
  try {
    await $.process.run(['sh', '-c', HERDR_SYNC_SCRIPT, 'waiting-on-you-herdr', String(openCount)], {
      timeoutMs: HERDR_SYNC_TIMEOUT_MS,
    })
  } catch {
    // Metadata sync is best-effort; never fail a tool call or UI press.
  }
}

const toggleSelection = async ($: EngineInterface, id: string, index: number): Promise<void> => {
  await update($, selections, current => {
    const existing = current[id] ?? []
    const nextList = existing.includes(index)
      ? existing.filter(one => one !== index)
      : [...existing, index].sort((a, b) => a - b)
    if (nextList.length === 0) {
      const { [id]: _removed, ...rest } = current
      return rest
    }
    return { ...current, [id]: nextList }
  })
}

// Takes an item off the pane, and closes the pane when it held the last one.
// False when the item was gone already, as on a second press before the redraw.
const take = async ($: EngineInterface, id: string): Promise<boolean> => {
  let isTaken = false
  let remainingCount = 0
  await update(
    $,
    items,
    all => {
      const left = all.filter(one => one.id !== id)
      isTaken = left.length < all.length
      remainingCount = left.length
      return left
    },
    { lasts: 'transcript' },
  )
  await update($, selections, current => {
    if (!(id in current)) {
      return current
    }
    const { [id]: _removed, ...rest } = current
    return rest
  })
  await setDraft($, id, '')
  if (isTaken) {
    await syncHerdr($, remainingCount)
    if (remainingCount === 0) {
      await $.ui.close({ id: PANE })
    }
  }

  return isTaken
}

const remember = async ($: EngineInterface, id: string) => {
  const key = await dismissedKey($)
  const ids = savedIds(await $.store.get(key))
  await $.store.set(key, { savedAt: await $.clock.now(), ids: [...ids, id] })
}

const hex = (value: string): string =>
  [...new TextEncoder().encode(value)].map(byte => byte.toString(16).padStart(2, '0')).join('')

const lastLine = (value: string): string =>
  value.trim().split('\n').filter(line => line.trim() !== '').pop() ?? 'no output'

const RELAY_TIMEOUT_MS = 60_000

// Sends a pressed option to the agent the route names, through a `woy-relay`
// command on PATH that confirms delivery. It runs as a process, by argv with no
// shell, and the payload goes hex-encoded. Undefined once woy-relay exited 0;
// otherwise why the answer goes to this session as a prompt instead.
const relay = async ($: EngineInterface, item: WaitingItem, route: Route, choice: string): Promise<string | undefined> => {
  const payload = { agent: route.agent, ref: route.ref, choice, title: item.title, followup: route.followups?.[choice] }
  const startedAt = await $.clock.now()
  try {
    const ran = await $.process.run(['woy-relay', hex(JSON.stringify(payload))], { timeoutMs: RELAY_TIMEOUT_MS })
    return ran.exitCode === 0
      ? undefined
      : `woy-relay exited ${ran.exitCode}, delivery unconfirmed: ${lastLine(ran.stderr)}`
  } catch (error) {
    // The run rejects when woy-relay cannot start, or when it is still running at the timeout,
    // with a message the engine heads with "<plugin>: $.process.run: ".
    const reason = (error instanceof Error ? error.message : String(error)).replace(/^.*?\$\.process\.run: /, '')
    return (await $.clock.now()) - startedAt >= RELAY_TIMEOUT_MS
      ? `woy-relay timed out after ${RELAY_TIMEOUT_MS / 1000} s, delivery unconfirmed: ${reason}`
      : `woy-relay did not start: ${reason}`
  }
}

// A note longer than this reaches the agent as a saved file instead of inline text, as in the
// shared Python store. The count is the JS string length.
// The mod has no filesystem API, so saveLongNote runs python3 by argv through $.process.run:
// the note goes hex-encoded, as the relay payload does, and the process prints the saved path
// under the same state folder the Python store uses. Undefined when python3 cannot run or the
// save fails, so the caller keeps the note inline instead of losing it.
const NOTE_OVERFLOW_CHARS = 4000
const SAVE_TIMEOUT_MS = 10_000
let saveCount = 0

const SAVE_SCRIPT = `import os, sys
data = bytes.fromhex(sys.argv[2])
override = os.environ.get("WAITING_ON_YOU_STATE_FILE")
if override:
    base = os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(override))), "replies")
else:
    base = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "waiting-on-you", "replies")
os.makedirs(base, exist_ok=True)
path = os.path.join(base, sys.argv[1])
with open(path, "wb") as reply_file:
    reply_file.write(data + b"\\n")
print(path)`

const saveLongNote = async ($: EngineInterface, item: WaitingItem, note: string): Promise<string | undefined> => {
  saveCount++
  const name = `reply-${item.id}-${await $.clock.now()}-${saveCount}.txt`
  try {
    const ran = await $.process.run(['python3', '-c', SAVE_SCRIPT, name, hex(note)], { timeoutMs: SAVE_TIMEOUT_MS })
    if (ran.exitCode !== 0) {
      return undefined
    }
    const path = lastLine(ran.stdout)
    return path === 'no output' ? undefined : path
  } catch {
    return undefined
  }
}

const finish = async ($: EngineInterface, item: WaitingItem, choice?: string | readonly string[], typed?: string) => {
  const chosen = choice === undefined ? [] : typeof choice === 'string' ? [choice] : [...choice]
  const note = text(typed ?? drafts.get(item.id))
  if (item.multiSelect === true && chosen.length === 0 && typed === undefined) {
    return
  }
  if (chosen.length === 0 && note === undefined && (typed !== undefined || item.textAnswer === true)) {
    return
  }
  if (!(await take($, item.id))) {
    return
  }
  const singleChoice = chosen.length === 1 ? chosen[0] : undefined
  const { route } = item
  const why =
    route === undefined
      ? undefined
      : chosen.length === 0
        ? 'the user answered without picking an option'
        : singleChoice === undefined
          ? 'the user picked multiple options'
          : note !== undefined
            ? 'the user added a note'
            : await relay($, item, route, singleChoice)
  if (route !== undefined && singleChoice !== undefined && why === undefined) {
    asideNotes.push(
      `waiting-on-you: the user picked "${singleChoice}" on the item "${item.title}" [${item.id}]; woy-relay delivered it to ${route.agent}.`,
    )
    await remember($, item.id)
    return
  }
  const savedPath =
    note !== undefined && note.length > NOTE_OVERFLOW_CHARS ? await saveLongNote($, item, note) : undefined
  const savedNote =
    savedPath !== undefined && note !== undefined
      ? `saved to ${savedPath} (${note.length} characters) because it is long; read that file for the full text`
      : undefined
  const noteLine =
    note === undefined ? undefined : savedNote !== undefined ? `Note: ${savedNote}.` : `Note: ${note}`
  const replyLine = savedNote !== undefined ? `Reply ${savedNote}.` : note
  const head = `on the "${TITLE}" pane: ${item.title} [${item.id}]`
  const picked = chosen.map(one => `"${one}"`).join(', ')
  const lines =
    chosen.length === 0
      ? typed !== undefined || item.textAnswer === true
        ? [`The user replied ${head}`, replyLine]
        : [`The user marked done ${head}`, noteLine]
      : [`The user picked ${picked} ${head}`, noteLine]
  const routed = route && why && `Routed to ${route.agent}, not relayed: ${why}.`
  // This plugin's own prompt skips its prompt.submit hook, so the lines waiting for
  // the next prompt go in its text.
  const asides = asideNotes.splice(0)
  const result = await $.prompt.submit({ text: [...lines, routed, ...asides].filter(line => line).join('\n') })
  if ('drop' in result) {
    asideNotes.unshift(...asides)
  }
}

// Takes an item off without an answer. It starts no turn: the agent reads that
// the user dismissed it beside the next prompt.
const dismiss = async ($: EngineInterface, item: WaitingItem) => {
  await update($, dismissing, all => all.filter(id => id !== item.id))
  if (!(await take($, item.id))) {
    return
  }
  asideNotes.push(`waiting-on-you: the user dismissed the item "${item.title}" [${item.id}] without answering it.`)
  await remember($, item.id)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const now = await $.clock.now()
    // Every session's, since a session continued under a new id replays the old transcript.
    const dismissed = new Set<string>()
    for (const key of await $.store.keys()) {
      const value = await $.store.get(key)
      if (
        (key.startsWith('items:') || key.startsWith('dismissed:') || key.startsWith('drafts:')) &&
        now - savedAt(value) > SAVED_FOR_MS
      ) {
        await $.store.delete(key)
      } else if (key.startsWith('dismissed:')) {
        savedIds(value).forEach(id => dismissed.add(id))
      }
    }
    if ((await read($, items)).length === 0) {
      const key = await savedKey($)
      const fromStore = savedItems(await $.store.get(key))
      const restored = (
        fromStore.length > 0
          ? fromStore
          : await $.session
              .messages()
              .then(fromMessages)
              .catch(() => [])
      ).filter(item => !dismissed.has(item.id))
      if (restored.length > 0) {
        await update($, items, () => restored, { lasts: 'transcript' })
      }
      if (fromStore.length > 0) {
        await $.store.delete(key)
      }
    }
    // Notes typed before a restart come back into their fields.
    const openItems = await read($, items)
    const storedDrafts = savedDrafts(await $.store.get(await draftsKey($)))
    for (const item of openItems) {
      const typed = storedDrafts[item.id]
      if (typed !== undefined) {
        drafts.set(item.id, typed)
      }
    }
    for (const id of Object.keys(persistedDrafts)) {
      delete persistedDrafts[id]
    }
    Object.assign(
      persistedDrafts,
      Object.fromEntries(
        openItems.flatMap(item => {
          const typed = storedDrafts[item.id]
          return typed === undefined ? [] : [[item.id, typed]]
        }),
      ),
    )
    if (openItems.length > 0) {
      void $.ui.open(openFull)
    }
    await syncHerdr($, openItems.length)
    await $.tool.register({
      name: 'add',
      isDeferred: false,
      description: [
        `Put an action or a question for the user on the "${TITLE}" pane, then keep working.`,
        'Use it for anything you need from the user that does not block you right now: run a command, approve or merge something, plug in a device, pick between options, give a value.',
        'Chat text scrolls away while you keep working; the pane keeps the item in view until the user answers it.',
        'Use AskUserQuestion instead only when you cannot continue without the answer.',
        'Each option is a button; set multiSelect to let the user toggle multiple options before submitting. Without options or textAnswer, the item has a done button.',
        'Every item also has a note field: the user can add a note to a button, or answer with the note alone.',
        'A prompt tells you when the user answers, with the answer.',
        'Never ask for a secret this way: the answer lands in the transcript.',
        'Call resolve if you see the item done first, or it stops mattering.',
        'When a background task you started watches for the thing itself (a PR merging, an approval), pass its id as watch: the item clears itself when the task exits with a code in dismissOn, or with any code when dismissOn is omitted. A stopped task leaves the item.',
        "The task's notification then tells you whether the item cleared.",
        'With route, a press on an option with no note goes straight to the agent the route names, and you read that it went beside your next prompt. Any other answer, or a relay that fails, reaches you as a prompt.',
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
            description: 'Choices the user picks one of (or multiple when multiSelect is true).',
          },
          multiSelect: {
            type: 'boolean',
            description: 'Allow the user to pick multiple options before submitting. Ignored when options are omitted.',
          },
          textAnswer: {
            type: 'boolean',
            description: 'The answer is a typed value: the item shows no done button. Ignored when options are given.',
          },
          watch: {
            type: 'string',
            description:
              'The id of a background task you started (a run_in_background command, a Monitor, a background agent) whose exit clears the item.',
          },
          dismissOn: {
            type: 'array',
            items: { type: 'integer' },
            description:
              'The exit codes of the watch task that clear the item, such as [0, 3] for an approval wait that exits 0 approved and 3 denied. Omitted, any exit clears it. A task that reports no exit code (a background agent, a Monitor whose stream ended) counts as 0 when it completes and 1 when it fails; an agent stopped at its turn limit counts as stopped.',
          },
          route: {
            type: 'object',
            description:
              'Where a pressed option goes without you: the herdr agent that asked (agent), its own text for the ask (ref), and optionally, per option, the instruction it gets with that answer (followups). Needs options. Leave it out when the answer needs your judgment.',
            properties: {
              agent: { type: 'string' },
              ref: { type: 'string' },
              followups: { type: 'object', additionalProperties: { type: 'string' } },
            },
            required: ['agent', 'ref'],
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

  // A background task's end clears the items that watch it, and the agent reads
  // what happened beside that task's notification. The user's dismissals and
  // relays since the last prompt go beside whatever prompt comes next.
  on('prompt.submit', async ($, e, next) => {
    if (e.command !== undefined) {
      return next(e)
    }
    // Taken now, so an answer pressed while this prompt is under way cannot send them again.
    const asides = asideNotes.splice(0)
    const notes = [...asides]
    if (e.origin.kind === 'task-notification') {
      const ends = taskEnds(e.text)
      for (const [id, end] of ends) {
        endedTasks.set(id, end)
      }
      if (settle(await read($, items), ends).notes.length > 0) {
        let isEmptied = false
        let remainingCount = 0
        let countChanged = false
        await update(
          $,
          items,
          all => {
            const settled = settle(all, ends)
            notes.splice(asides.length, Infinity, ...settled.notes)
            isEmptied = all.length > 0 && settled.left.length === 0
            remainingCount = settled.left.length
            countChanged = settled.left.length !== all.length
            return settled.left
          },
          { lasts: 'transcript' },
        )
        if (countChanged) {
          await syncHerdr($, remainingCount)
        }
        if (isEmptied) {
          await $.ui.close({ id: PANE })
        }
      }
    }
    const result = await next(notes.length === 0 ? e : { ...e, context: [...(e.context ?? []), notes.join('\n')] })
    // A dropped prompt reached nobody: its dismissals and relays wait for the next one.
    if ('drop' in result) {
      asideNotes.unshift(...asides)
    }

    return result
  })

  // The answer goes to the main session's prompt, which a subagent never reads.
  for (const tool of ['mcp__waiting-on-you__add', 'mcp__waiting-on-you__resolve']) {
    on('tool.offer', { tool }, ($, e, next) => (e.agentId === undefined ? next(e) : { isOffered: false }))
  }

  on('tool.run', { tool: ADD }, async ($, e) => {
    const item = toItem(e.tool_use_id.slice(-6), e)
    if (item === undefined) {
      return { deny: 'title is required' }
    }
    if (e.route !== undefined && item.multiSelect === true) {
      return { deny: 'route does not support multiSelect' }
    }
    if (e.route !== undefined && item.route === undefined) {
      return { deny: 'route needs options, and an agent and a ref that are not empty' }
    }
    if (item.watch !== undefined && e.dismissOn !== undefined && item.dismissOn === undefined) {
      return { deny: 'dismissOn needs at least one integer exit code; leave it out to clear the item on any exit' }
    }
    const ended = item.watch === undefined ? undefined : endedTasks.get(item.watch)
    if (ended !== undefined) {
      return { deny: `task ${item.watch} already ${describeEnd(ended)}; add the item without watch if the user still needs to act` }
    }
    const createdAt = await $.clock.now()
    let openCount = 0
    await update(
      $,
      items,
      list => {
        const nextList = [...list, { ...item, createdAt }]
        openCount = nextList.length
        return nextList
      },
      { lasts: 'transcript' },
    )
    await syncHerdr($, openCount)
    void $.ui.open(openFull)

    return {
      result: `Added as ${item.id}. Keep working; a prompt will tell you when the user answers it.`,
    }
  })

  on('tool.run', { tool: RESOLVE }, async ($, e) => {
    const id = text(e.id)
    const list = await read($, items)
    if (!list.some(item => item.id === id)) {
      return { deny: `no item ${id ?? ''} on the pane` }
    }
    let remainingCount = 0
    await update(
      $,
      items,
      all => {
        const left = all.filter(item => item.id !== id)
        remainingCount = left.length
        return left
      },
      { lasts: 'transcript' },
    )
    await syncHerdr($, remainingCount)
    if (remainingCount === 0) {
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
        <Button key="show" label="show" onPress={() => $.ui.open(openFull)} />
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Input, Markdown, Text } = $.ui.resolve(e)
    const list = await read($, items)
    const confirming = await read($, dismissing)
    const selectedMap = await read($, selections)
    // A dialog holds the keyboard, so an Input gets no keys: what the user types
    // there goes to the dialog, where a digit picks an option.
    const Client =
      e.surface === 'terminal' && e.props.isPromptCovered === true ? $.ui.resolve(e).Client : undefined

    return (
      <Box flexDirection="column">
        {list.length === 0 ? (
          <Text dimColor>Nothing waiting on you.</Text>
        ) : (
          <Text dimColor>
            {Client === undefined
              ? e.props.placement === 'full'
                ? 'Tap a button or a field. Escape closes.'
                : 'Click a button. Keyboard: ctrl+x tab, then Tab / Shift+Tab, Enter.'
              : 'Click a button or a field. Pasted text goes to the dialog.'}
          </Text>
        )}
        {list.map(item => (
          <Box flexDirection="column" marginTop={1}>
            {item.createdAt !== undefined && <Text dimColor>{createdLine(item.createdAt)}</Text>}
            <Box justifyContent="space-between" columnGap={1}>
              <Text bold>{item.title}</Text>
              <Button
                key={`dismiss-${item.id}`}
                label="✕"
                onPress={() => update($, dismissing, all => (all.includes(item.id) ? all : [...all, item.id]))}
              />
            </Box>
            {item.detail !== undefined && (
              <Markdown
                key={`detail-${item.id}`}
                text={e.surface === 'terminal' ? fitTables(item.detail, e.props.bodyColumns) : item.detail}
              />
            )}
            {item.unblocks !== undefined && <Text dimColor>unblocks: {item.unblocks}</Text>}
            {item.watch !== undefined && <Text dimColor>{watchLine(item)}</Text>}
            {item.route !== undefined && <Text dimColor>a pick with no note goes straight to {item.route.agent}</Text>}
            {confirming.includes(item.id) && (
              <Box flexWrap="wrap" columnGap={1}>
                <Text>Dismiss without answering? The agent reads it on its next turn.</Text>
                <Button key={`dismiss-yes-${item.id}`} label="dismiss" onPress={() => dismiss($, item)} />
                <Button
                  key={`dismiss-no-${item.id}`}
                  label="keep"
                  variant="primary"
                  onPress={() => update($, dismissing, all => all.filter(id => id !== item.id))}
                />
              </Box>
            )}
            {!confirming.includes(item.id) && item.options !== undefined && item.multiSelect === true && (
              <Box flexDirection="column">
                {item.options.map((option, i) => {
                  const picked = selectedMap[item.id] ?? []
                  const isChecked = picked.includes(i)
                  return (
                    <Button
                      key={`${item.id}-${i}`}
                      label={`${isChecked ? '[x]' : '[ ]'} ${option}`}
                      variant={isChecked ? 'primary' : undefined}
                      onPress={() => toggleSelection($, item.id, i)}
                    />
                  )
                })}
                <Button
                  key={`submit-${item.id}`}
                  label={
                    (selectedMap[item.id]?.length ?? 0) > 0
                      ? `submit (${selectedMap[item.id]?.length})`
                      : 'submit'
                  }
                  variant="primary"
                  onPress={() => {
                    const picked = (selectedMap[item.id] ?? [])
                      .map(idx => item.options?.[idx])
                      .filter((opt): opt is string => opt !== undefined)
                    return finish($, item, picked)
                  }}
                />
              </Box>
            )}
            {!confirming.includes(item.id) && item.options !== undefined && item.multiSelect !== true && (
              <Box flexDirection="column">
                {item.options.map((option, i) => (
                  <Button
                    key={`${item.id}-${i}`}
                    label={option}
                    onPress={() => finish($, item, option)}
                  />
                ))}
              </Box>
            )}
            {!confirming.includes(item.id) && item.options === undefined && item.textAnswer !== true && (
              <Box flexWrap="wrap" columnGap={1}>
                <Button key={item.id} label="done" variant="primary" onPress={() => finish($, item, undefined)} />
              </Box>
            )}
            {confirming.includes(item.id) ? undefined : Client === undefined ? (
              <Input
                key={noteKey(item)}
                value={drafts.get(item.id)}
                rows={3}
                {...noteLabels(item)}
                onInput={value => {
                  void setDraft($, item.id, value)
                }}
                onSubmit={value => finish($, item, undefined, value)}
              />
            ) : (
              <Client
                key={noteKey(item)}
                module="./note-field.tsx"
                width="100%"
                props={{ text: drafts.get(item.id) ?? '', ...noteLabels(item) }}
              />
            )}
          </Box>
        ))}
      </Box>
    )
  })

  // What a note-field.tsx posts: its text on each key, with isSubmitted on Enter.
  on('ui.message', async ($, e, next) => {
    const item = (await read($, items)).find(one => noteKey(one) === e.element)
    if (item !== undefined && isRecord(e.data) && typeof e.data.text === 'string') {
      await setDraft($, item.id, e.data.text)
      if (e.data.isSubmitted === true) {
        await finish($, item, undefined, e.data.text)
      }
    }

    return next(e)
  })
}
