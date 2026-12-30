---
name: work-through-todo
description: Use when asked to work on TODO.md in this project, to go through its points, or to continue with the next one.
---

# Work through TODO.md

Turn the open points of `TODO.md` into as few reviewed pull requests as make sense: related points
share one. Only the person merges.

## The file

```markdown
- [ ] a point to do
- [ ] #21 a point with a pull request
- [ ] #21 a related point, in the same pull request
- [x] #19 a point whose pull request is merged

## Not for Claude

- [ ] something Claude must leave alone
```

- Read it again before every group, because the person edits it while you work.
- Do the open points that have no number. Skip everything under `Not for Claude`.
- For a point with a number, look at its pull request with `gh pr view <number> --json
  state,body,comments`. Merged: tick the point. Closed: if a comment names the one that replaced it,
  write that number instead, otherwise ask. Open without a Review section: review it first.
- It is private, and git ignores it. Do not copy personal details from it into a pull request.

## Group the points

Before any code, read all the open points and the code they touch, and put them in groups. Each group is
one pull request. Tell the person the groups in a short list, then go on without waiting.

- **Together:** points that change the same code, or that need each other. Points that change no
  behaviour, such as tests, structure and simplification, go together too.
- **Alone**, even if it changes the same code: a point that adds a dependency, or something new that
  people see, such as a message or a table. The person may want to try it first, or refuse it, and that
  must not hold up the others.
- **Order:** first the groups that others build on, last those the person must try.

If a new point fits a group whose pull request is still open, add it there, and review the new part. If
two open pull requests turn out to change the same code, tell the person and propose to join them.

## For each group

1. **Ask first** when a point adds a dependency, or can mean two different things. Go on with the next
   group while you wait. Otherwise decide, and explain the choice in the pull request.
2. **Branch** from `origin/main`, after `git fetch`. Only if the group needs or changes code of a pull
   request that is still open, branch from the last one of its stack instead.
3. **Implement** one point after the other, each in its own commit, tests first, with as little code as
   possible. Prefer what the libraries already offer: read their current documentation. Update the
   documentation that the change makes wrong.
4. **Check** with `./check.sh`, and commit. Then break the new code on purpose: a test must fail.
   Restore it.
5. **Open the pull request**, always with `main` as base. Use the sections Why, What changes, Before
   deploying and Checks, and list every point under What changes. Say what you did not
   try, such as Telegram or a real model. If it builds on another one, write "merge #N first, with a
   merge commit" and link
   `https://github.com/ml-itl/expense-tracker-bot/compare/<previous branch>...<branch>`.
6. **Write its number** in `TODO.md`, before the text of every point of the group.
7. **Review** it with a new agent, as described below. You can start the next group meanwhile.
8. **Reproduce each finding** before you fix it. Commit the work in progress, then fix the finding on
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

- the points in the person's own words, the number of the pull request, and the `git diff` command for
  this change only;
- what could go wrong in this change in particular, points that are missing or only half
  done, untrue claims in the documentation, tests that would pass without the change, and code that can
  go;
- the limits: work only in the copy, read GitHub but do not push or post, do not read `.env` files, do
  not contact Telegram or a model provider;
- the answer: findings from the most severe, each with file and line, a concrete case, whether it was
  reproduced and a fix, then a verdict.

## At the end

List the pull requests in the order to merge them, and what the person must try or decide.
