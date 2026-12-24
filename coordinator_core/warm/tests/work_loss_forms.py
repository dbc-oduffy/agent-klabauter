"""Commands and the git form that destroys uncommitted work in them, else None: the one table that the engine
(`hooks/_unjudged_work_loss.py`) and the launcher (`warm/door/door_core.c`) are both held to. Question text; nothing
runs it."""

FORMS = {
    "git reset --hard": "git reset --hard",
    "git reset --h HEAD~1": "git reset --hard",
    "git clean -fd": "git clean -f",
    "git checkout .": "git checkout -- .",
    "git checkout -- .": "git checkout -- .",
    "git checkout HEAD -- ./": "git checkout -- .",
    "git checkout -f -- .": "git checkout -- .",
    "git checkout -f": "git checkout -f",
    "git checkout -f main": "git checkout -f",
    "git checkout -qf main": "git checkout -f",
    "git checkout --force main": "git checkout -f",
    "git checkout -b topic -f": "git checkout -f",
    "git -C sub checkout -f": "git checkout -f",
    "git switch -f main": "git switch -f",
    "git switch --force main": "git switch -f",
    "git switch --discard-changes main": "git switch -f",
    "git restore .": "git restore .",
    "git restore --source HEAD .": "git restore .",
    "git restore --staged --worktree .": "git restore .",
    "git restore -SW .": "git restore .",
    # What the engine passes by its text is never refused for lateness.
    "git restore --staged .": None,
    "git restore -S .": None,
    "git restore a.py": None,
    "git checkout -f -- a.py b.py": None,
    "git checkout -- a.py": None,
    "git checkout main": None,
    "git checkout -b topic": None,
    "git checkout -bfix": None,
    "git switch main": None,
    "git switch -c topic": None,
    "git switch -cfix": None,
    "git switch --force-create topic": None,
    "git switch --detach main": None,
    "git commit -m 'then git switch -f main'": None,
    "echo git checkout -f": None,
}

#: Form -> the variables that allow it.
OVERRIDES = {
    "recursive delete": ("COORDINATOR_ALLOW_RM",),
    "git reset --hard": ("COORDINATOR_ALLOW_ORPHAN", "COORDINATOR_OVERRIDE_GIT_REVERT"),
    "git clean -f": ("COORDINATOR_OVERRIDE_GIT_CLEAN",),
    "git checkout -f": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git checkout -- .": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git switch -f": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
    "git restore .": ("COORDINATOR_OVERRIDE_GIT_REVERT",),
}
