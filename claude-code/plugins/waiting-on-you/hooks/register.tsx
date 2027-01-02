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
// Active open items for this session mirrored into $.store so other Claude Code sessions
// can inspect open peer items via `list(all: true)` and detect duplicates on `add`.
const openKey = async ($: EngineInterface) => `open:${await $.session.id()}`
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
const LIST = 'mcp__waiting-on-you__list'

// Added to the system prompt of any loop offered the add tool. Instructions
// elsewhere often send every question to AskUserQuestion; this rule narrows that.
const RULE = [
  '# Asking the user without blocking',
  '',
  `When you need something from the user and the answer does not block your next step, call \`${ADD}\` and keep working.`,
  'Use it for an action the user must take, a choice, or a value.',
  'The answer reaches you later as a prompt from the waiting-on-you plugin.',
  'Use AskUserQuestion only when you cannot continue without the answer.',
  `Before calling \`${ADD}\` for an ask that a peer agent may already have raised, call \`${LIST}\` with \`all: true\` to inspect open items across sessions, so the user does not receive duplicate items.`,
  `When \`${ADD}\` rejects a likely duplicate of an open item, skip adding if the existing item covers the ask, or pass \`allowDuplicate: true\` if the ask is distinct.`,
  'When coordinating peer agents on a single-select choice, keep one coordinator-owned item with `route` (or leave the peer\'s existing open item in place) instead of opening a duplicate item.',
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

type PeerOpenEntry = {
  id: string
  title: string
  detail?: string
  watch?: string
  dismissOn?: number[]
  watchEnded?: string
  route?: Route
  sessionId?: string
  paneId?: string
  herdrSession?: string
  agentName?: string
  agentKind?: string
  cwd?: string
}

type DuplicatePeerMatch = {
  entry: PeerOpenEntry
  reasons: string[]
}

const SHARED_PEERS_TIMEOUT_MS = 2_000

// Best-effort bridge between Claude Code's $.store and the shared Python state folder
// (`antigravity.json` + sibling `claude-open.json`), so Antigravity/Codex/Muse/Pax and
// Claude Code sessions see each other's open items on `list(all: true)` and `add`.
const SHARED_PEERS_SCRIPT = `import fcntl, json, os, secrets, sys, time
from pathlib import Path

def state_dir():
    override = os.environ.get("WAITING_ON_YOU_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser().resolve().parent
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "waiting-on-you"

def state_file():
    override = os.environ.get("WAITING_ON_YOU_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return state_dir() / "antigravity.json"

def herdr_session():
    explicit = os.environ.get("HERDR_SESSION", "").strip()
    if explicit:
        return explicit
    sock_raw = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if not sock_raw:
        return None
    sock = Path(os.path.realpath(sock_raw))
    if sock.name != "herdr.sock":
        return None
    if sock.parent.parent.name == "sessions" and sock.parent.name:
        return sock.parent.name
    return "default"

def norm_sec(raw):
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return 0.0
    v = float(raw)
    return v / 1000.0 if v > 1e11 else v

mode = sys.argv[2]
now = time.time()
cutoff = now - 30 * 24 * 60 * 60
claude_path = state_dir() / "claude-open.json"

if mode == "write":
    sess_id = sys.argv[3]
    raw_items = json.loads(bytes.fromhex(sys.argv[4]).decode("utf-8"))
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = claude_path.with_suffix(".json.lock")
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data = {"version": 1, "sessions": {}}
            if claude_path.is_file():
                try:
                    loaded = json.loads(claude_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and isinstance(loaded.get("sessions"), dict):
                        data["sessions"] = loaded["sessions"]
                except (OSError, ValueError):
                    pass
            sessions = {
                k: v for k, v in data["sessions"].items()
                if isinstance(k, str) and isinstance(v, dict)
                and (norm_sec(v.get("savedAt")) == 0.0 or norm_sec(v.get("savedAt")) >= cutoff)
            }
            if raw_items:
                entry = {"savedAt": now, "items": raw_items}
                pane = os.environ.get("HERDR_PANE_ID", "").strip()
                if pane:
                    entry["paneId"] = pane
                hs = herdr_session()
                if hs:
                    entry["herdrSession"] = hs
                cwd = os.getcwd()
                if cwd:
                    entry["cwd"] = cwd
                sessions[sess_id] = entry
            else:
                sessions.pop(sess_id, None)
            data["sessions"] = sessions
            tmp = claude_path.with_name(f".{claude_path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
            tmp.write_text(json.dumps(data, indent=2) + "\\n", encoding="utf-8")
            os.replace(tmp, claude_path)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
elif mode == "read":
    out = []
    sf = state_file()
    if sf.is_file():
        try:
            raw = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict) and isinstance(raw.get("items"), list):
            for it in raw["items"]:
                if not isinstance(it, dict):
                    continue
                iid = it.get("id")
                title = it.get("title")
                if not isinstance(iid, str) or not isinstance(title, str):
                    continue
                created = norm_sec(it.get("createdAt"))
                if created > 0.0 and created < cutoff:
                    continue
                entry = {"id": iid, "title": title}
                if isinstance(it.get("detail"), str):
                    entry["detail"] = it["detail"]
                if isinstance(it.get("conversationId"), str):
                    entry["sessionId"] = it["conversationId"]
                if isinstance(it.get("paneId"), str):
                    entry["paneId"] = it["paneId"]
                if isinstance(it.get("herdrSession"), str):
                    entry["herdrSession"] = it["herdrSession"]
                if isinstance(it.get("cwd"), str):
                    entry["cwd"] = it["cwd"]
                if isinstance(it.get("watch"), str):
                    entry["watch"] = it["watch"]
                if isinstance(it.get("dismissOn"), list):
                    entry["dismissOn"] = [c for c in it["dismissOn"] if isinstance(c, int) and not isinstance(c, bool)]
                ws = it.get("watchState")
                if ws == "exited" and isinstance(it.get("watchExitCode"), int):
                    entry["watchEnded"] = f"exited {it['watchExitCode']}"
                elif ws == "stopped":
                    entry["watchEnded"] = "stopped"
                if isinstance(it.get("route"), dict):
                    entry["route"] = it["route"]
                out.append(entry)
    if claude_path.is_file():
        try:
            raw_cc = json.loads(claude_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_cc = None
        if isinstance(raw_cc, dict) and isinstance(raw_cc.get("sessions"), dict):
            for sid, sval in raw_cc["sessions"].items():
                if not isinstance(sid, str) or not isinstance(sval, dict):
                    continue
                sa = norm_sec(sval.get("savedAt"))
                if sa > 0.0 and sa < cutoff:
                    continue
                sitems = sval.get("items")
                if not isinstance(sitems, list):
                    continue
                for it in sitems:
                    if not isinstance(it, dict):
                        continue
                    iid = it.get("id")
                    title = it.get("title")
                    if not isinstance(iid, str) or not isinstance(title, str):
                        continue
                    entry = {"id": iid, "title": title, "sessionId": sid, "agentKind": "claude"}
                    if isinstance(it.get("detail"), str):
                        entry["detail"] = it["detail"]
                    if isinstance(sval.get("paneId"), str):
                        entry["paneId"] = sval["paneId"]
                    if isinstance(sval.get("herdrSession"), str):
                        entry["herdrSession"] = sval["herdrSession"]
                    if isinstance(sval.get("cwd"), str):
                        entry["cwd"] = sval["cwd"]
                    if isinstance(it.get("route"), dict):
                        entry["route"] = it["route"]
                    out.append(entry)
    print(json.dumps(out))`

const parsePeerEntry = (raw: unknown): PeerOpenEntry | undefined => {
  if (!isRecord(raw)) {
    return undefined
  }
  const id = text(raw.id)
  const title = text(raw.title)
  if (id === undefined || title === undefined) {
    return undefined
  }
  const dismissOn = Array.isArray(raw.dismissOn)
    ? raw.dismissOn.filter((entry): entry is number => typeof entry === 'number' && Number.isInteger(entry))
    : undefined
  const routeRaw = raw.route
  const routeAgent = isRecord(routeRaw) ? text(routeRaw.agent) : undefined
  const routeRef = isRecord(routeRaw) ? text(routeRaw.ref) : undefined
  const route: Route | undefined =
    routeAgent !== undefined && routeRef !== undefined ? { agent: routeAgent, ref: routeRef } : undefined
  return {
    id,
    title,
    detail: text(raw.detail),
    watch: text(raw.watch),
    dismissOn: dismissOn && dismissOn.length > 0 ? dismissOn : undefined,
    watchEnded: text(raw.watchEnded),
    route,
    sessionId: text(raw.sessionId),
    paneId: text(raw.paneId),
    herdrSession: text(raw.herdrSession),
    agentName: text(raw.agentName),
    agentKind: text(raw.agentKind),
    cwd: text(raw.cwd),
  }
}

const syncSharedPeersFile = async (
  $: EngineInterface,
  sessionId: string,
  openItems: readonly WaitingItem[],
): Promise<void> => {
  try {
    await $.process.run(
      [
        'python3',
        '-c',
        SHARED_PEERS_SCRIPT,
        'waiting-on-you-shared-peers',
        'write',
        sessionId,
        hex(JSON.stringify(openItems)),
      ],
      { timeoutMs: SHARED_PEERS_TIMEOUT_MS },
    )
  } catch {
    // Cross-harness mirror is best-effort; $.store remains authoritative for Claude Code sessions.
  }
}

const readSharedPeersFile = async ($: EngineInterface): Promise<PeerOpenEntry[]> => {
  try {
    const ran = await $.process.run(
      ['python3', '-c', SHARED_PEERS_SCRIPT, 'waiting-on-you-shared-peers', 'read'],
      { timeoutMs: SHARED_PEERS_TIMEOUT_MS },
    )
    if (ran.exitCode !== 0 || ran.stdout.trim() === '') {
      return []
    }
    const parsed: unknown = JSON.parse(ran.stdout)
    if (!Array.isArray(parsed)) {
      return []
    }
    return parsed.map(parsePeerEntry).filter((entry): entry is PeerOpenEntry => entry !== undefined)
  } catch {
    return []
  }
}

const syncOpenStore = async (
  $: EngineInterface,
  openItems: readonly WaitingItem[],
  { writeFile = true }: { writeFile?: boolean } = {},
): Promise<void> => {
  const sessionId = await $.session.id()
  const key = `open:${sessionId}`
  if (openItems.length > 0) {
    await $.store.set(key, { savedAt: await $.clock.now(), sessionId, items: [...openItems] })
  } else {
    await $.store.delete(key)
  }
  if (writeFile) {
    await syncSharedPeersFile($, sessionId, openItems)
  }
}

const collectAllOpenEntries = async (
  $: EngineInterface,
): Promise<{ currentSessionId: string; entries: PeerOpenEntry[] }> => {
  const currentSessionId = await $.session.id()
  const now = await $.clock.now()
  const ownItems = await read($, items)
  const merged = new Map<string, PeerOpenEntry>()
  const put = (entry: PeerOpenEntry) => {
    const key = `${entry.sessionId ?? ''}:${entry.id}`
    const existing = merged.get(key)
    if (existing === undefined) {
      merged.set(key, entry)
      return
    }
    merged.set(key, {
      ...existing,
      paneId: existing.paneId ?? entry.paneId,
      herdrSession: existing.herdrSession ?? entry.herdrSession,
      agentName: existing.agentName ?? entry.agentName,
      agentKind: existing.agentKind ?? entry.agentKind,
      cwd: existing.cwd ?? entry.cwd,
      detail: existing.detail ?? entry.detail,
      route: existing.route ?? entry.route,
    })
  }
  for (const item of ownItems) {
    put({
      id: item.id,
      title: item.title,
      detail: item.detail,
      watch: item.watch,
      dismissOn: item.dismissOn,
      watchEnded: item.watchEnded,
      route: item.route,
      sessionId: currentSessionId,
      agentKind: 'claude',
    })
  }
  for (const key of await $.store.keys()) {
    if (!key.startsWith('open:')) {
      continue
    }
    const peerSessionId = key.slice('open:'.length)
    if (peerSessionId === currentSessionId) {
      continue
    }
    const value = await $.store.get(key)
    if (now - savedAt(value) > SAVED_FOR_MS) {
      continue
    }
    for (const item of savedItems(value)) {
      put({
        id: item.id,
        title: item.title,
        detail: item.detail,
        watch: item.watch,
        dismissOn: item.dismissOn,
        watchEnded: item.watchEnded,
        route: item.route,
        sessionId: peerSessionId,
        agentKind: 'claude',
      })
    }
  }
  for (const ext of await readSharedPeersFile($)) {
    put(ext)
  }
  return { currentSessionId, entries: [...merged.values()] }
}

const DUP_STOPWORDS = new Set([
  'a', 'about', 'after', 'all', 'also', 'an', 'and', 'any', 'are', 'as', 'at',
  'be', 'been', 'before', 'being', 'but', 'by', 'can', 'could', 'do',
  'does', 'for', 'from', 'has', 'have', 'he', 'her', 'here', 'him', 'his', 'how',
  'i', 'if', 'in', 'into', 'is', 'it', 'its', 'just', 'me', 'more', 'my', 'need',
  'needed', 'needs', 'no', 'not', 'now', 'of', 'on', 'one', 'only', 'onto', 'or',
  'our', 'out', 'over', 'please', 'ready', 'she', 'should', 'so', 'some', 'still',
  'than', 'that', 'the', 'their', 'them', 'then', 'there', 'these', 'they', 'this',
  'to', 'under', 'up', 'us', 'waiting', 'was', 'we', 'were', 'what', 'when',
  'where', 'which', 'who', 'will', 'with', 'would', 'yes', 'you', 'your',
])

const DUP_GENERIC_COMMANDS = new Set([
  'allowduplicate: true',
  'allow_duplicate=true',
  'bun test',
  'cargo test',
  'false',
  'git pull',
  'git push',
  'git status',
  'ls',
  'main',
  'make',
  'make test',
  'no',
  'npm test',
  'prefix+y',
  'pwd',
  'pytest',
  'true',
  'uv sync',
  'yes',
  '/woy',
])

const DUP_GENERIC_HYPHEN_WORDS = new Set([
  'cross-session',
  'dry-run',
  'end-to-end',
  'follow-up',
  'multi-select',
  'non-blocking',
  'one-off',
  'pre-commit',
  're-run',
  'read-only',
  'waiting-on-you',
])

type DupFeatures = {
  normTitle: string
  normDetail: string
  titleTokens: Set<string>
  urls: Set<string>
  repoPrRefs: Set<string>
  barePrNums: Set<string>
  runIds: Set<string>
  approvalIds: Set<string>
  commands: Set<string>
}

const normalizeProse = (value: string): string => value.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()

const normalizeUrl = (rawUrl: string): { normalized: string; repoPr?: string; prNum?: string; runId?: string } => {
  const trimmed = rawUrl.replace(/[.,;:!?)\]}]+$/, '')
  try {
    const parsed = new URL(trimmed)
    const scheme = parsed.protocol.toLowerCase()
    const host = parsed.hostname.toLowerCase()
    const defaultPort = (scheme === 'http:' && parsed.port === '80') || (scheme === 'https:' && parsed.port === '443')
    const portPart = parsed.port && !defaultPort ? `:${parsed.port}` : ''
    let pathname = parsed.pathname.replace(/\/+$/, '')
    let repoPr: string | undefined
    let prNum: string | undefined
    let runId: string | undefined
    if (host === 'github.com') {
      const prMatch = /^\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/(pull|issues)\/(\d+)(?:\/(?:files|commits|checks))?$/i.exec(
        pathname,
      )
      if (prMatch?.[1] && prMatch[2] && prMatch[3]) {
        const repo = prMatch[1].toLowerCase()
        const kind = prMatch[2].toLowerCase()
        prNum = prMatch[3]
        repoPr = `${repo}#${prNum}`
        pathname = `/${repo}/${kind}/${prNum}`
      } else {
        const runMatch = /^\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/actions\/runs\/(\d{6,})(?:\/job\/\d+)?$/i.exec(
          pathname,
        )
        if (runMatch?.[1] && runMatch[2]) {
          runId = runMatch[2]
          pathname = `/${runMatch[1].toLowerCase()}/actions/runs/${runId}`
        }
      }
    }
    const keptParams = new URLSearchParams()
    for (const [k, v] of parsed.searchParams.entries()) {
      const low = k.toLowerCase()
      if (!low.startsWith('utm_') && low !== 'fbclid' && low !== 'gclid') {
        keptParams.append(k, v)
      }
    }
    const query = keptParams.toString()
    return {
      normalized: `${scheme}//${host}${portPart}${pathname}${query ? `?${query}` : ''}`,
      repoPr,
      prNum,
      runId,
    }
  } catch {
    return { normalized: trimmed.toLowerCase() }
  }
}

const extractDupFeatures = (title: string, detail?: string): DupFeatures => {
  const normTitle = normalizeProse(title)
  const normDetail = detail !== undefined ? normalizeProse(detail) : ''
  const titleTokens = new Set(
    normTitle
      .split(/\s+/)
      .filter(tok => tok !== '' && (tok.length >= 2 || /^\d+$/.test(tok)) && !DUP_STOPWORDS.has(tok)),
  )
  const fullText = detail !== undefined ? `${title}\n${detail}` : title
  const urls = new Set<string>()
  const repoPrRefs = new Set<string>()
  const barePrNums = new Set<string>()
  const runIds = new Set<string>()
  const approvalIds = new Set<string>()
  const commands = new Set<string>()

  for (const match of fullText.matchAll(/https?:\/\/[^\s<>()[\]"'`]+/gi)) {
    const info = normalizeUrl(match[0])
    if (info.normalized !== '') {
      urls.add(info.normalized)
    }
    if (info.repoPr !== undefined) {
      repoPrRefs.add(info.repoPr)
    }
    if (info.prNum !== undefined) {
      barePrNums.add(info.prNum)
    }
    if (info.runId !== undefined) {
      runIds.add(info.runId)
    }
  }
  for (const match of fullText.matchAll(/(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#(\d+)\b/g)) {
    if (match[1] && match[2]) {
      repoPrRefs.add(`${match[1].toLowerCase()}#${match[2]}`)
      barePrNums.add(match[2])
    }
  }
  for (const match of fullText.matchAll(/\b(?:pr|pull\s+request|issue)\s*#?(\d+)\b/gi)) {
    if (match[1]) {
      barePrNums.add(match[1])
    }
  }
  for (const match of fullText.matchAll(/(?<![A-Za-z0-9/_-])#(\d{2,})\b/g)) {
    if (match[1]) {
      barePrNums.add(match[1])
    }
  }
  for (const match of fullText.matchAll(/\brun(?:\s+id)?\s*[:=#]?\s*(\d{6,})\b/gi)) {
    if (match[1]) {
      runIds.add(match[1])
    }
  }
  for (const match of fullText.matchAll(/\bscro\s+approval\s+(?:wait|approve|deny|show|status)\s+([A-Za-z0-9_-]{4,})\b/gi)) {
    if (match[1]) {
      approvalIds.add(match[1].toLowerCase())
    }
  }
  for (const match of fullText.matchAll(/\b(?:approval|request|job|deploy|deployment)\s*(?:id|#)?\s*[:=#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{5,})\b/gi)) {
    if (match[1] && /\d/.test(match[1])) {
      approvalIds.add(match[1].toLowerCase())
    }
  }
  for (const match of fullText.matchAll(/\b(?:apr|appr|req|job|dep|tx|tok)[_-][A-Za-z0-9]{5,}\b/gi)) {
    approvalIds.add(match[0].toLowerCase())
  }
  for (const match of fullText.matchAll(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi)) {
    approvalIds.add(match[0].toLowerCase())
  }
  for (const match of fullText.matchAll(/\bdavid-cmd\s+(?:wait|create|run)\s+([A-Za-z0-9][A-Za-z0-9_-]+)\b/gi)) {
    if (match[1]) {
      commands.add(match[1].toLowerCase())
    }
  }
  for (const match of fullText.matchAll(/(?:~|\$HOME|\/Users\/[^/\s]+|\/home\/[^/\s]+)\/\.local\/bin\/([A-Za-z0-9][A-Za-z0-9_-]+)/g)) {
    if (match[1]) {
      commands.add(match[1].toLowerCase())
    }
  }
  for (const match of fullText.matchAll(/\brun\s+`?([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`?/gi)) {
    const word = match[1]?.toLowerCase()
    if (word !== undefined && !DUP_GENERIC_HYPHEN_WORDS.has(word)) {
      commands.add(word)
    }
  }
  for (const match of fullText.matchAll(/`([^`\n]{3,120})`/g)) {
    let span = (match[1] ?? '').trim().replace(/\s+/g, ' ')
    if (span.startsWith('$ ')) {
      span = span.slice(2).trim()
    }
    const lowered = span.toLowerCase()
    if (lowered === '' || DUP_GENERIC_COMMANDS.has(lowered) || lowered.startsWith('-')) {
      continue
    }
    if (
      lowered.includes(' ') ||
      ((lowered.includes('_') || lowered.includes('-')) && lowered.length >= 4 && !DUP_GENERIC_HYPHEN_WORDS.has(lowered))
    ) {
      commands.add(lowered)
    }
  }

  return { normTitle, normDetail, titleTokens, urls, repoPrRefs, barePrNums, runIds, approvalIds, commands }
}

const sortedShared = (left: ReadonlySet<string>, right: ReadonlySet<string>): string[] =>
  [...left].filter(entry => right.has(entry)).sort()

const matchDuplicateReasons = (title: string, detail: string | undefined, peer: PeerOpenEntry): string[] => {
  const cand = extractDupFeatures(title, detail)
  const other = extractDupFeatures(peer.title, peer.detail)
  const reasons: string[] = []

  const sharedUrls = sortedShared(cand.urls, other.urls)
  if (sharedUrls[0] !== undefined) {
    reasons.push(`matching URL ${sharedUrls[0]}`)
  }
  let prConflict = false
  if (cand.repoPrRefs.size > 0 && other.repoPrRefs.size > 0) {
    const sharedRepoPrs = sortedShared(cand.repoPrRefs, other.repoPrRefs)
    if (sharedRepoPrs[0] !== undefined) {
      reasons.push(`matching PR/issue ${sharedRepoPrs[0]}`)
    } else {
      prConflict = true
    }
  } else if (cand.barePrNums.size > 0 && other.barePrNums.size > 0) {
    const sharedNums = sortedShared(cand.barePrNums, other.barePrNums)
    if (sharedNums[0] !== undefined) {
      reasons.push(`matching PR/issue #${sharedNums[0]}`)
    } else {
      prConflict = true
    }
  }
  const sharedRuns = sortedShared(cand.runIds, other.runIds)
  if (sharedRuns[0] !== undefined) {
    reasons.push(`matching run ID ${sharedRuns[0]}`)
  }
  const sharedIds = sortedShared(cand.approvalIds, other.approvalIds)
  if (sharedIds[0] !== undefined) {
    reasons.push(`matching ID ${sharedIds[0]}`)
  }
  const sharedCmds = sortedShared(cand.commands, other.commands)
  if (sharedCmds[0] !== undefined) {
    reasons.push(`matching command \`${sharedCmds[0]}\``)
  }
  if (reasons.length > 0) {
    return reasons
  }

  const hasConflict =
    prConflict ||
    (cand.runIds.size > 0 && other.runIds.size > 0 && sharedRuns.length === 0) ||
    (cand.approvalIds.size > 0 && other.approvalIds.size > 0 && sharedIds.length === 0) ||
    (cand.urls.size > 0 && other.urls.size > 0 && sharedUrls.length === 0) ||
    (cand.commands.size > 0 && other.commands.size > 0 && sharedCmds.length === 0)
  if (hasConflict) {
    return []
  }

  if (cand.normTitle.length >= 3 && cand.normTitle === other.normTitle) {
    return ['same title']
  }
  if (cand.titleTokens.size > 0 && other.titleTokens.size > 0) {
    const sharedTokens = sortedShared(cand.titleTokens, other.titleTokens)
    const unionSize = cand.titleTokens.size + other.titleTokens.size - sharedTokens.length
    const minLen = Math.min(cand.titleTokens.size, other.titleTokens.size)
    if (
      (sharedTokens.length >= 2 && sharedTokens.length / unionSize >= 0.6) ||
      (minLen >= 3 && sharedTokens.length / minLen >= 0.8)
    ) {
      return ['similar title']
    }
  }
  if (cand.normDetail.length >= 24 && cand.normDetail === other.normDetail) {
    return ['same detail']
  }
  return []
}

const findDuplicatePeers = (
  title: string,
  detail: string | undefined,
  entries: readonly PeerOpenEntry[],
): DuplicatePeerMatch[] => {
  const matches: DuplicatePeerMatch[] = []
  for (const entry of entries) {
    const reasons = matchDuplicateReasons(title, detail, entry)
    if (reasons.length > 0) {
      matches.push({ entry, reasons })
    }
  }
  return matches
}

const formatOwnerTag = (entry: PeerOpenEntry, currentSessionId: string): string => {
  const parts: string[] = []
  if (entry.sessionId !== undefined && entry.sessionId === currentSessionId) {
    parts.push('this session')
  }
  if (entry.agentName !== undefined && entry.agentKind !== undefined) {
    parts.push(`agent: ${entry.agentName} (${entry.agentKind})`)
  } else if (entry.agentName !== undefined) {
    parts.push(`agent: ${entry.agentName}`)
  } else if (entry.agentKind !== undefined) {
    parts.push(`agent: ${entry.agentKind}`)
  }
  if (entry.paneId !== undefined) {
    const paneTag =
      entry.herdrSession !== undefined && entry.herdrSession !== 'default'
        ? `${entry.herdrSession}/${entry.paneId}`
        : entry.paneId
    parts.push(`pane: ${paneTag}`)
  }
  if (entry.sessionId !== undefined) {
    parts.push(`session: ${entry.sessionId}`)
  }
  if (parts.length === 0) {
    const base = entry.cwd?.split('/').filter(Boolean).pop()
    parts.push(base ? `cwd: ${base}` : 'unattributed')
  }
  if (entry.route !== undefined) {
    parts.push(`route: ${entry.route.agent}`)
  }
  return parts.join(', ')
}

const peerWatchLine = (entry: PeerOpenEntry): string | undefined =>
  entry.watch === undefined
    ? undefined
    : entry.watchEnded !== undefined
      ? `watch ${entry.watchEnded}`
      : `clears itself when its watch exits${entry.dismissOn === undefined ? '' : ` ${entry.dismissOn.join(' or ')}`}`

const formatDuplicateWarning = (matches: readonly DuplicatePeerMatch[], currentSessionId: string): string => {
  const lines = ['Not added: possible duplicate of existing open waiting-on-you item(s):']
  for (const match of matches) {
    const owner = formatOwnerTag(match.entry, currentSessionId)
    lines.push(`- [${match.entry.id}] ${match.entry.title} (owner: ${owner}; matched: ${match.reasons.join(', ')})`)
  }
  lines.push(
    'Check whether that existing item already covers your ask (or call list(all: true) to inspect all open items). If this is a distinct ask, call add with allowDuplicate: true.',
  )
  return lines.join('\n')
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
  let remainingItems: WaitingItem[] = []
  await update(
    $,
    items,
    all => {
      const left = all.filter(one => one.id !== id)
      isTaken = left.length < all.length
      remainingItems = left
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
    await syncOpenStore($, remainingItems)
    await syncHerdr($, remainingItems.length)
    if (remainingItems.length === 0) {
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
        (key.startsWith('items:') || key.startsWith('dismissed:') || key.startsWith('drafts:') || key.startsWith('open:')) &&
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
      await syncOpenStore($, openItems)
      void $.ui.open(openFull)
    } else if ((await $.store.get(await openKey($))) !== undefined) {
      await syncOpenStore($, openItems)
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
        'Checks open items across all sessions for likely duplicates and rejects matches unless allowDuplicate is true.',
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
          allowDuplicate: {
            type: 'boolean',
            description:
              'Set true to add the item even when an open item in this or another session looks like a duplicate.',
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
      description: `Take an item off the "${TITLE}" pane: you saw it done, or it no longer matters. Not needed after the user answers it. Only removes items owned by this session.`,
      inputSchema: {
        type: 'object',
        properties: { id: { type: 'string', description: 'The id add returned.' } },
        required: ['id'],
      },
    })
    await $.tool.register({
      name: 'list',
      isDeferred: false,
      description: `List currently open items on the "${TITLE}" pane. By default returns only this session's open items; pass all: true to inspect open items across all sessions in the shared store, tagged with owning session, agent, and pane.`,
      inputSchema: {
        type: 'object',
        properties: {
          all: {
            type: 'boolean',
            description:
              'When true, list open items across all sessions in the shared store with owner metadata. Defaults to false (this session only).',
          },
        },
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
        let remainingItems: WaitingItem[] = []
        let countChanged = false
        await update(
          $,
          items,
          all => {
            const settled = settle(all, ends)
            notes.splice(asides.length, Infinity, ...settled.notes)
            isEmptied = all.length > 0 && settled.left.length === 0
            remainingItems = settled.left
            countChanged = settled.left.length !== all.length
            return settled.left
          },
          { lasts: 'transcript' },
        )
        if (countChanged) {
          await syncOpenStore($, remainingItems)
          await syncHerdr($, remainingItems.length)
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
  for (const tool of ['mcp__waiting-on-you__add', 'mcp__waiting-on-you__resolve', 'mcp__waiting-on-you__list']) {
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
    if (e.allowDuplicate !== true) {
      const { currentSessionId, entries } = await collectAllOpenEntries($)
      const matches = findDuplicatePeers(item.title, item.detail, entries)
      if (matches.length > 0) {
        return { deny: formatDuplicateWarning(matches, currentSessionId) }
      }
    }
    const createdAt = await $.clock.now()
    let updatedItems: WaitingItem[] = []
    await update(
      $,
      items,
      list => {
        const nextList = [...list, { ...item, createdAt }]
        updatedItems = nextList
        return nextList
      },
      { lasts: 'transcript' },
    )
    await syncOpenStore($, updatedItems)
    await syncHerdr($, updatedItems.length)
    void $.ui.open(openFull)

    return {
      result: `Added as ${item.id}. Keep working; a prompt will tell you when the user answers it.`,
    }
  })

  on('tool.run', { tool: RESOLVE }, async ($, e) => {
    const id = text(e.id)
    const list = await read($, items)
    if (!list.some(item => item.id === id)) {
      if (id !== undefined) {
        const { currentSessionId, entries } = await collectAllOpenEntries($)
        const peer = entries.find(entry => entry.id === id)
        if (peer !== undefined) {
          return {
            deny: `Item ${id} belongs to another session (${formatOwnerTag(peer, currentSessionId)}); resolve only removes items owned by this session.`,
          }
        }
      }
      return { deny: `no item ${id ?? ''} on the pane` }
    }
    let remainingItems: WaitingItem[] = []
    await update(
      $,
      items,
      all => {
        const left = all.filter(item => item.id !== id)
        remainingItems = left
        return left
      },
      { lasts: 'transcript' },
    )
    await syncOpenStore($, remainingItems)
    await syncHerdr($, remainingItems.length)
    if (remainingItems.length === 0) {
      await $.ui.close({ id: PANE })
    }

    return { result: `Removed ${id}.` }
  })

  on('tool.run', { tool: LIST }, async ($, e) => {
    if (e.all === true) {
      const { currentSessionId, entries } = await collectAllOpenEntries($)
      if (entries.length === 0) {
        return { result: 'Nothing waiting on you.' }
      }
      const lines = entries.map(entry => {
        const owner = formatOwnerTag(entry, currentSessionId)
        const wl = peerWatchLine(entry)
        const meta = wl !== undefined ? `owner: ${owner}; ${wl}` : `owner: ${owner}`
        return `- [${entry.id}] ${entry.title} (${meta})`
      })
      return { result: lines.join('\n') }
    }
    const list = await read($, items)
    if (list.length === 0) {
      return { result: 'Nothing waiting on you.' }
    }
    const lines = list.map(item => {
      const wl = watchLine(item)
      return `- [${item.id}] ${item.title}${wl !== undefined ? ` (${wl})` : ''}`
    })
    return { result: lines.join('\n') }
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
