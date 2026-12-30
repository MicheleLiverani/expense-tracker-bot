---
name: work-through-todo
description: Use when asked to work on TODO.md in this project, to go through its points, or to continue with the next one.
---

# Work through TODO.md

Do the open points of `TODO.md` on local branches, one after the other. Open the pull requests only at
the end, in the reconciliation: few, reviewed, and each with the smallest diff. Only the person merges.

## The file

```markdown
- [ ] a point to do
- [ ] `todo/short-name` a point that is done on this branch, without a pull request yet
- [ ] #21 a point with a pull request
- [ ] #21 a related point, in the same pull request
- [x] #19 a point whose pull request is merged

## Not for Claude

- [ ] something Claude must leave alone
```

- Read it again before every point, because the person edits it while you work.
- Do the open points without a prefix. Skip everything under `Not for Claude`.
- If a `todo/` branch exists but no point names it, that work was interrupted: continue it.
- For a point with a number, look at its pull request with `gh pr view <number> --json
  state,body,comments`. Merged: tick the point. Closed: if a comment names the one that replaced it,
  write that number instead, otherwise ask.
- It is private, and git ignores it. Do not copy personal details from it into a branch name, a commit
  or a pull request.

## For each point

Do first the points that others build on. Do not push, and do not open a pull request.

1. **Ask first** when the point adds a dependency, or can mean two different things. Go on with the next
   point while you wait. Otherwise decide, and explain the choice in the commit message.
2. **Branch** as `todo/<short-name>` from `origin/main`, after `git fetch`. If the point needs or changes
   code of another branch that is not merged, start from that branch.
3. **Implement**, tests first, with as little code as possible. Prefer what the libraries already offer:
   read their current documentation. Update the documentation that the change makes wrong.
4. **Keep the diff small.** Change only the lines the point needs. Leave out renames, moves, new wording
   and cleanups nearby, and tell the person about them at the end.
5. **Check** with `./check.sh`, and commit. Then break the new code on purpose: a test must fail.
   Restore it.
6. **Write the branch** in `TODO.md`, before the text of the point.

## Reconciliation

Start when every open point has a prefix or waits for an answer, or when the person asks for it. Look at
the real diffs of all the branches together, not at the plan.

1. **Decide what goes on.** Leave out a point, or a part of one, that repeats something the bot already
   does or that a later point made useless. Tell the person what and why, and keep its branch.
2. **Group** the rest. Each group is one pull request.
   - **Together:** points that change the same code, or that need each other.
   - **Alone**, even if it changes the same code: a point that adds a dependency, or something new that
     people see, such as a message or a table. The person may want to try it first, or refuse it.
   - **Alone:** a point that moves or renames files, because moves hide the other changes.
   - **Order:** first the groups that others build on, last those the person must try.
3. **Build the branch** of each group from `origin/main`. For each point run
   `git cherry-pick <where its branch started>..todo/<short-name>`, one command at a time: two ranges in
   one command lose commits. Start from the branch of another group only when it does not work without
   it.
4. **Cut the diff.** Read all of it, and take out each line that no point of the group needs, such as code
   that a later commit replaced. Then check again as above.
5. **Review** it with a new agent, as described below. Reproduce each finding before you fix it, with a
   test that failed before. Bring the fix to the groups that build on this one, and check them again.
6. **Push and open the pull request.** Its base is `main`, or the branch of the group it builds on, so
   that it shows only its own change. Use the sections Why, What changes, Before deploying, Review and
   Checks. List every point under What changes, and say what stays open and what you did not try, such as
   Telegram or a real model.
7. **If it builds on another one**, write in it: "Merge #N first, with a merge commit, and delete its
   branch. GitHub then changes the base of this one to `main`. Do not merge this one before that."
8. **Replace the branch with the number** in `TODO.md`, for every point of the group. Delete the local
   `todo/` branches whose commits are all in a pull request.

## The review

The agent must not know this conversation. Give it a copy outside the repository, because one inside
breaks `ty`, and remove it after the review:

```bash
git worktree add --detach <scratchpad>/review-<group> <branch>
git worktree remove --force <scratchpad>/review-<group>
```

Its prompt has:

- the points in the person's own words, and the `git diff` command for this group only;
- what could go wrong in this change in particular, points that are missing or only half done, untrue
  claims in the documentation, tests that would pass without the change, and lines that no point needs;
- the limits: work only in the copy, read GitHub but do not push or post, do not read `.env` files, do
  not contact Telegram or a model provider;
- the answer: findings from the most severe, each with file and line, a concrete case, whether it was
  reproduced and a fix, then a verdict.

## At the end

List the pull requests in the order to merge them, the points that were left out, the cleanups you
noticed, and what the person must try or decide.
