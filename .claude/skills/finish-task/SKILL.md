---
name: finish-task
description: Check a finished task, record it and get it ready to commit
argument-hint: "[task number, e.g. 1.1]"
disable-model-invocation: true
---

Finish task $ARGUMENTS. Show evidence. Don't just say it works.

1. Run the full test suite with a database and show the output, including skipped tests.
2. Go through each "Done when" line and show the command and output that proves it.
   If a line isn't met, stop and say which.
3. List anything in the diff that wasn't in the plan.
4. Update README.md if setup or behaviour changed.
5. In docs/plan.md, tick the task and add a short log entry: what changed,
   why it was done that way, and what is still open.
6. Ask me three questions about how the change works and why. Wait for my
   answers and correct anything I get wrong.
7. Suggest a commit message. Commit only when I say so. Never push unasked.
