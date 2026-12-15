# Session details for Codex

Shows the functions of [agent-row-details](../../claude-code/plugins/agent-row-details) and [last-message-time](../../claude-code/plugins/last-message-time) in the Codex CLI footer.

- See recent subagents’ names, models, token counts, and the first line of each task.
- See the local time and elapsed time once the last message is at least 15 minutes old. Sending a message resets that timer.

## Install

With Codex CLI 0.177.4 or later and Python 3.10 or later on PATH:

```sh
codex plugin marketplace add dsfaccini/davids-ai-toolset
codex plugin add session-details@davids-ai-toolset
```

Use `/experimental` to enable **Custom status line**, then restart Codex. Review and trust the Session details hooks in `/hooks`. Open `/statusline`, choose **Choose a status line provider**, and select **Session details**. Codex uses one provider for the footer. Choose **Default status line** to switch back.

The provider reads the displayed thread’s subagents and saved turn times through the local Codex App Server. The hooks store message timestamps, model IDs, and token counts in `$CODEX_HOME/session-details.sqlite3`. Counts use the most recent request’s input plus all output recorded for that subagent since the hooks were enabled.

## Test

```sh
bash codex/session-details/run-tests.test.sh
```
