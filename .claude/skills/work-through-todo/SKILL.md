---
name: work-through-todo
description: Use when asked to work on TODO.md in this project, to go through its points, or to continue with the next one.
---

# Work through TODO.md

Turn each open point of `TODO.md` into its own reviewed pull request, from the top. Only the person
merges.

## The file

```markdown
- [ ] a point to do
- [ ] #21 a point with a pull request
- [x] #19 a point whose pull request is merged

## Not for Claude

- [ ] something Claude must leave alone
```

- Read it again before every point, because the person edits it while you work.
- Do the open points that have no number. Skip everything under `Not for Claude`.
- For a point with a number, look at its pull request with `gh pr view <number> --json state,body`.
  Merged: tick the point. Closed without merging: ask. Open without a Review section: review it first.
- It is private, and git ignores it. Do not copy personal details from it into a pull request.

## For each point

1. **Ask first** when the point adds a dependency, or can mean two different things. Go on with the next
   point while you wait. Otherwise decide, and explain the choice in the pull request.
2. **Branch** from `origin/main`, after `git fetch`. If the point needs or changes code of a pull request
   that is still open, branch from the last one of its stack instead.
3. **Implement**, tests first, with as little code as possible. Prefer what the libraries already
   offer: read their current documentation. Update the documentation that the change makes wrong.
4. **Check** with `./check.sh`, and commit. Then break the new code on purpose: a test must fail.
   Restore it.
5. **Open the pull request**, always with `main` as base. Use the sections Why, What changes, Before
   deploying and Checks. Say what you did not try, such as Telegram or a real model. If it builds on
   another one, write "merge #N first" and link
   `https://github.com/ml-itl/expense-tracker-bot/compare/<previous branch>...<branch>`.
6. **Write its number** in `TODO.md`, before the text of the point.
7. **Review** it with a new agent, as described below. You can start the next point meanwhile.
8. **Reproduce each finding** before you fix it. Commit the point in progress, then fix the finding on
   the branch of its own pull request, with a test that failed before. Merge that branch into the ones
   that build on it, check them again and push.
9. **Add a Review section** to the pull request, also when nothing was found. Say what was found and
   what stays open.

## The review

The agent must not know this conversation. Give it a copy outside the repository, because one inside
breaks `ty`, and remove it after the review:

```bash
git worktree add --detach <scratchpad>/review-<number> <branch>
git worktree remove --force <scratchpad>/review-<number>
```

Its prompt has:

- the point in the person's own words, the number of the pull request, and the `git diff` command for
  this change only;
- what could go wrong in this change in particular, untrue claims in the documentation, tests that
  would pass without the change, and code that can go;
- the limits: work only in the copy, read GitHub but do not push or post, do not read `.env` files, do
  not contact Telegram or a model provider;
- the answer: findings from the most severe, each with file and line, a concrete case, whether it was
  reproduced and a fix, then a verdict.

## At the end

List the pull requests in the order to merge them, and what the person must try or decide.
