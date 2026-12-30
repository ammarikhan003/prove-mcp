---
name: start-task
description: Plan one task from docs/plan.md before any code is written
argument-hint: "[task number, e.g. 1.1]"
disable-model-invocation: true
---

Plan task $ARGUMENTS from docs/plan.md. Do not edit any files yet.

1. Read the task, then the code and tests it touches.
2. Check that `git status` is clean and earlier tasks are ticked. If not, stop and say so.
3. If the task is a bug fix, reproduce the bug and show the output.
4. Reply with:
   - what will change, file by file
   - the tests you will write, and what each one proves
   - anything in the task that is unclear or that you disagree with
   - how I can check the result myself
5. Wait for my approval.

After approval, create the branch `task-$ARGUMENTS`, write the tests first,
confirm they fail, then make them pass. Stay inside the task. Put other
problems under "Found along the way" in docs/plan.md.
