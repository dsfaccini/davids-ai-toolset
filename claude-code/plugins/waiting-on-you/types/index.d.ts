export type WaitingItem = {
  id: string
  title: string
  detail?: string
  unblocks?: string
  options?: string[]
  textAnswer?: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'waiting-on-you': {
      items: Shaped<WaitingItem[]>
      notes: Shaped<Record<string, string>>
    }
  }
}
