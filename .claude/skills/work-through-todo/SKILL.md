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

- [ ] something only the person can do
```

- Read it again before every point, because the person edits it while you work.
- Do the points that have no number. Skip everything under `Not for Claude`.
- Tick the points whose pull request is merged (`gh pr view <number> --json state`).
- It is a private file: never commit it.

## For each point

1. **Branch** from `main`. If the point needs a pull request that is still open, or changes the same
   code, branch from that one instead.
2. **Ask first** when the point adds a dependency, or can mean two different things. Otherwise decide,
   and explain the choice in the pull request.
3. **Implement**, tests first, with as little code as possible. Prefer what the libraries already
   offer: read their current documentation. Update `README.md`, `CLAUDE.md` and `.env.example`.
4. **Check** with `./check.sh`. Then break the new code on purpose: a test must fail.
5. **Open the pull request**, always with `main` as base. Use the sections Why, What changes, Before
   deploying and Checks. Say what you did not try, such as Telegram or a real model. If it builds on
   another one, write "merge #N first" and link
   `https://github.com/ml-itl/expense-tracker-bot/compare/<previous branch>...<branch>`.
6. **Write its number** in `TODO.md`, before the text of the point.
7. **Review** it with a new agent, as described below. You can start the next point meanwhile.
8. **Reproduce each finding** before you fix it. Fix it on the branch of its own pull request, with a
   test that failed before. Merge that branch into the ones that build on it, check them again and
   push. Add a Review section that says what was found and what stays open.

## The review

The agent must not know this conversation. Give it a copy outside the repository, because one inside
breaks `ty`, and remove it at the end:

```bash
git worktree add --detach <scratchpad>/review-<number> <branch>
```

Its prompt has:

- the point in the person's own words, the number of the pull request, and the `git diff` command for
  this change only;
- what could go wrong in this change in particular, untrue claims in the documentation, tests that
  would pass without the change, and code that can go;
- the limits: work only in the copy, do not push or post, do not read `.env` files, do not contact
  Telegram, a model provider or any other service;
- the answer: findings from the most severe, each with file and line, a concrete case, whether it was
  reproduced and a fix, then a verdict.

## At the end

List the pull requests in the order to merge them, what the person must try or decide, and what each
one needs when it is deployed.
