import type { ClientModule } from 'claude-code'

// The keys that reach onKey as a word and type nothing.
const NAMED = new Set(['up', 'down', 'left', 'right', 'home', 'end', 'pageup', 'pagedown', 'delete', 'tab'])

const deleteWord = (value: string): string => {
  const chars = [...value]
  while (chars.length > 0 && /\s/.test(chars[chars.length - 1] ?? '')) {
    chars.pop()
  }
  while (chars.length > 0 && !/\s/.test(chars[chars.length - 1] ?? '')) {
    chars.pop()
  }

  return chars.join('')
}

type Props = { text: string; placeholder: string; submitLabel: string }

// An item's note field while a dialog holds the keyboard. An Input gets no keys
// then; a Client that listens for keys gets them after a click.
const NoteField: ClientModule<Props, { text: string; isActive: boolean }> = (props, surface) => {
  const { Text } = surface.elements
  if (surface.state === undefined) {
    let text = props.text
    surface.setState({ text, isActive: false })
    // No event says the keys went back to the dialog; a click elsewhere at least
    // takes the pointer out.
    surface.onPointer(e => {
      if (e.type === 'down' || e.type === 'leave') {
        surface.setState({ text, isActive: e.type === 'down' })
      }
    })
    surface.onKey(({ key, shift, ctrl, meta }) => {
      if (key === 'return') {
        if (!shift) {
          surface.post({ text, isSubmitted: true })
          return
        }
        text += '\n'
      } else if ((key === 'backspace' && (meta || ctrl)) || (ctrl && key === 'w')) {
        text = deleteWord(text)
      } else if (key === 'backspace') {
        text = [...text].slice(0, -1).join('')
      } else if (key === 'space') {
        text += ' '
      } else if (ctrl || meta || NAMED.has(key) || /\p{Cc}/u.test(key)) {
        return
      } else {
        text += key
      }
      surface.setState({ text, isActive: true })
      surface.post({ text })
    })
  }
  const { text, isActive } = surface.state ?? { text: props.text, isActive: false }

  if (!isActive) {
    return <Text dimColor={text === ''}>{text === '' ? props.placeholder : text}</Text>
  }

  return (
    <Text>
      {text}
      <Text inverse> </Text>
      <Text dimColor> ⏎ {props.submitLabel}</Text>
    </Text>
  )
}

export default NoteField
