---
name: work-through-todo
description: Use when asked to work through TODO.md in this project, or to resume that work after an interruption.
disable-model-invocation: true
---

# Work through TODO.md

Turn the open points of `TODO.md` into a few small, reviewed pull requests, without supervision. Group the
points first, then finish one group at a time, up to its pull request. The person reviews on GitHub while
you go on. Only the person merges, and nothing is pushed to `main`.

## The file

```markdown
- [ ] a point to do
- [ ] `todo/short-name` a point in progress on this branch
- [ ] #21 a point with an open pull request
- [ ] #21 a related point, in the same pull request
- [x] #19 a point whose pull request is merged
- [ ] BLOCKED a point that waits for the person
  - Question: what you need to know, or what failed and what you tried
  - Answer: written by the person

## Not for Claude

- [ ] something Claude must leave alone
```

- It is the only record of the progress, so write each change of state at once. It exists only in the main
  checkout, not in the worktrees.
- Read it again before every group, because the person edits it while you work.
- It is private, and the repository is public. In branches, commits and pull requests, describe a point in
  your own words, without personal details.

## Start or resume

1. Run `git fetch --prune`, then bring the file up to date:
   - **Number:** run `gh pr view <number> --json state,comments`. Merged: tick the point. Closed: if a
     comment of the person names the pull request that replaced it, write that number, otherwise block it.
   - **Branch:** the work was interrupted. If `gh pr list --state all --head <branch>` finds a pull request,
     write its number. Otherwise continue on that branch.
   - **`BLOCKED` with an answer:** remove the mark and do the point. If the question names a branch, write
     that branch and continue on it.
2. **Group** the points that have no mark, and leave out those under `Not for Claude`. Each group is one
   pull request:
   - **Together:** points that change the same code, or that need each other.
   - **Alone:** a point that adds a dependency, changes something people see, or moves files. The person
     may want to try it or refuse it, and moves hide other changes.
   - **Order:** first the groups that others build on.
3. Write the branch of each group before its points when you start that group, not earlier.

## For each group

1. **Create the branch** in its own worktree, after `git fetch`. Never switch branches in the main
   checkout: the running bot reads `config/` from there.

   ```bash
   git worktree add --no-track -b todo/<name> .claude/worktrees/<name> origin/main
   ```

   Start from `origin/todo/<other>` only if the group does not work without that open pull request. To
   continue an existing branch, use its worktree if `git worktree list` shows one, otherwise run
   `git worktree add .claude/worktrees/<name> todo/<name>`.
2. **Implement**, tests first, with as little code as possible. Prefer what the libraries already offer:
   read their current documentation. Update the documentation that the change makes wrong.
3. **Keep the diff small.** Change only the lines the points need. Write down the renames, moves and
   cleanups you notice, for the summary.
4. **Check** with `./check.sh`, then commit. For new behavior, break the code on purpose: a test must fail.
   Then restore it with `git restore`.
5. **Review** the whole diff of the group with a new agent, as described below. Reproduce each finding
   before you fix it: a bug with a failing test, a wrong sentence by comparing it with the code. Check and
   commit the fixes, then have them reviewed too.
6. **Push** with `git push -u origin todo/<name>` and **open the pull request**. Its base is the branch it
   started from, so that it shows only its own change. Use the sections Why, What changes, Before deploying,
   Checks and Review. Explain the choices you made, and say what you did not try, such as Telegram or a real
   model. If it builds on another one, write: "Merge #N first, with a merge commit, and delete its branch.
   GitHub then changes the base of this one to `main`."
7. **Write the number** in `TODO.md` in place of the branch. Then clean up with
   `git worktree remove .claude/worktrees/<name>` and `git branch -d todo/<name>`. If git refuses, something
   is not committed or not pushed: look at it, and never force.

## When you are stuck

Do not wait for an answer, and do not guess. Mark the point `BLOCKED`, write the question under it, and go on
with the next group. Block a point when:

- it adds a dependency that the point does not name;
- it can mean two things that lead to different results for the people who use the bot;
- it needs a secret, a payment, a deployment or a change to existing data;
- the same check still fails, or the review still finds a serious problem, after three attempts to fix it.

Decide everything else yourself. If other points of the group do not need the blocked one, finish them without
it. If the branch of a blocked point has commits, push it without a pull request, name it in the question and
clean up as in step 7.

Never get past a check by weakening it: no deleted or skipped tests, no ignored rules, no `--no-verify`.

## The review

The agent must not know this conversation. Give it its own copy, and remove the copy after the review:

```bash
git worktree add --detach .claude/worktrees/review-<name> todo/<name>
git worktree remove --force .claude/worktrees/review-<name>
```

Its prompt has:

- the points in the person's own words, and the command `git diff <base>...todo/<name>`;
- what to look for: what could go wrong in this change in particular, points that are missing or only half
  done, untrue claims in the documentation, tests that would pass without the change, and lines that no point
  needs;
- the limits: work only in the copy, read GitHub but do not push or post, do not read `.env` files, do not
  contact Telegram or a model provider;
- the answer: findings from the most severe, each with file and line, a concrete case, whether it was
  reproduced and a fix, then a verdict.

## At the end

Stop when every point has a number, is blocked, or is not for Claude. List the pull requests in the order to
merge them, the questions that wait for an answer, the cleanups you noticed, and what the person must try.
