// Where a pressed option goes without the agent: the herdr agent that asked, its
// own text for the ask, and per option the instruction sent with that answer.
export type Route = {
  agent: string
  ref: string
  followups?: Record<string, string>
}

export type WaitingItem = {
  id: string
  title: string
  detail?: string
  unblocks?: string
  options?: string[]
  multiSelect?: boolean
  textAnswer?: boolean
  // When add ran, in ms since the epoch; absent on an item rebuilt from the transcript.
  createdAt?: number
  // The id of the background task whose exit clears the item.
  watch?: string
  // The exit codes that clear it; absent, any exit does.
  dismissOn?: number[]
  // How the watch ended when it left the item on the pane: "exited 3", "stopped".
  watchEnded?: string
  route?: Route
}

declare module 'claude-code' {
  interface PluginState {
    'waiting-on-you': {
      items: Shaped<WaitingItem[]>
      // Ids of the items whose dismiss waits for the user's confirmation.
      dismissing: Shaped<string[]>
      // Selected 0-based option indices per multi-select item id.
      selections: Shaped<Record<string, number[]>>
    }
  }
}
