---
description: Set up agent-kit on this machine. Shows a checklist, asks a few questions, runs each step that needs no person and gives the user each login command.
disable-model-invocation: true
---

Run setup from any folder, with a time limit of ten minutes. It clones the kit to `~/.agent-kit/agent-kit` and prints one checklist line per item. It stops at the first item that needs the user. When a project is there, setup first updates the kit and every project.

```sh
AGENT_KIT_SHELL_PATH="$PATH" uv run --no-project --python '>=3.11' "${CLAUDE_PLUGIN_ROOT}/setup.py"
```

If `uv` is missing, give the user `curl -LsSf https://astral.sh/uv/install.sh | sh` to run in their terminal. Say that uv runs setup and the kit's tests. Wait until they say it is done, then run setup again.

Show the user the update, if any, and the checklist as printed. The user may know nothing about the kit, so use the explanations that setup prints. Then act on the `Next:` line and the lines below it. Run setup again after each step, and add any answers as flags. Setup saves answers, so pass each one once. Only a yes repeats two of them.

- `Next: answer these questions:`: ask each listed question with AskUserQuestion, with the default as the first option. Use the words of the line, but leave the flag out. The user can type another value.
  - `--hubs`: the folder for your projects. Offer `~/dev` (default) or another folder.
  - `--engines`: which AI writes the code. Offer Claude alone (`claude`, default) or Claude with Codex as the reviewer (`claude,codex`). Codex needs a ChatGPT plan.
  - `--repo`: the first project's `OWNER/NAME` on GitHub. Offer the printed default. The user can name a new repository or one that exists.
  - `--visibility`: offer public (default) or private. Everyone can read a public repository. A private one needs a paid GitHub plan, because the kit protects the main branch. For a repository that exists, ask what it is now.
- `Next: answer yes or no: ...`: show the user the whole question with every line below it, and ask it with AskUserQuestion. Always wait for the user's own answer to this question. An earlier answer, such as the name of the repository, is not a yes. Setup does not ask for a repository that exists and misses nothing on GitHub. It starts with that one at once.
  - **Yes:** run setup again with the two flags in the `yes:` line. Only this creates the repository, or starts with one that misses parts on GitHub.
  - **No:** ask for another repository name or another visibility, and pass the new answer. Setup then asks again. If the user wants neither, stop.
- `Next: you run: COMMAND`: give the user that one command to run in their own terminal, with the reason below it. Wait until they say it is done, then run setup again to check it. Never run a login yourself and never copy credentials.
- `Next: fix ITEM:`: show the indented lines and help the user fix the item. When the lines ask for another answer, ask it as above. Then run setup again. When the lines say that kit work runs now, setup changed nothing. Tell the user to try again later, and stop.

Stop when setup prints `Setup is complete`. Show the user every line from there to the end. They give the project's folder and the command to run in their own terminal. The last line is the first sentence to type in the new session.
