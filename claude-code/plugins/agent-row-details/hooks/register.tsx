import type { Register } from 'claude-code'

const LAVENDER = '\u001b[38;5;183m'
const RESET = '\u001b[0m'

const shortModel = (id: string) => id.replace(/^claude-/, '').replace(/-\d{8}$/, '')

function formatTokens(n: number): string {
  if (n < 1000) return `${n} tokens`
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)}k tokens`
  return `${(n / 1_000_000).toFixed(2)}M tokens`
}

export const register: Register = (on) => {
  on('ui.render', { component: 'AgentRow' }, ($, e, next) => {
    const { name, type, model, label, tokenCount } = e.props
    const body = [
      name ?? type,
      model && `${LAVENDER}${shortModel(model)}${RESET}`,
      label.split('\n')[0],
      tokenCount > 0 && formatTokens(tokenCount),
    ].filter(Boolean).join(' · ')
    return next({ ...e, props: { ...e.props, body } })
  })
}
