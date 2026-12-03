# agent-row-details

A Claude Code mod that adds each subagent's model and token count to its row in the agent list:

```
Explore · haiku-5-5 · Reading config files · 45.2k tokens
```

The row shows the agent's name (else its type), its model, the first line of what it is doing, and its tokens: its latest request's input plus all its output. Claude Code refreshes the count every five seconds.

## Install

At a Claude Code prompt:

```
/plugin install agent-row-details --marketplace dsfaccini/davids-ai-toolset
```

Answer `y` to add the marketplace, then pick a scope.

The mod draws the whole row, so remove any `subagentStatusLine` from your settings.

## Develop

```
claude plugin validate .
claude plugin test .
claude --plugin-dir .
```
