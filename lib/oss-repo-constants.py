#   module.COORDINATOR_PUBLISH_URL
#   - This file is IMPORTED/EXECUTED ONLY for its module-level constants — it

# invariant: the handle appears only inside this owner/repo slug; the publish scrub keeps a slug and rewrites a bare handle.
COORDINATOR_PUBLISH_SLUG = "dbc-oduffy/agent-coordinator"
COORDINATOR_PUBLISH_OWNER, COORDINATOR_PUBLISH_REPO = COORDINATOR_PUBLISH_SLUG.split("/")
COORDINATOR_PUBLISH_URL = f"https://github.com/{COORDINATOR_PUBLISH_SLUG}.git"
