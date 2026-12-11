export type WaitingItem = {
  id: string
  title: string
  detail?: string
  unblocks?: string
  options?: string[]
  textAnswer?: boolean
  // The id of the background task whose exit clears the item.
  watch?: string
  // The exit codes that clear it; absent, any exit does.
  dismissOn?: number[]
  // How the watch ended when it left the item on the pane: "exited 3", "stopped".
  watchEnded?: string
}

declare module 'claude-code' {
  interface PluginState {
    'waiting-on-you': {
      items: Shaped<WaitingItem[]>
      // Ids of the items whose dismiss waits for the user's confirmation.
      dismissing: Shaped<string[]>
    }
  }
}
