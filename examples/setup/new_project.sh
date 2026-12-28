#!/usr/bin/env bash
# Set up a Nebius project for nebius_serverless, as an admin of it.
#
#   ns-pipeline          service account that ns.login(project=...) runs as
#   image-pusher         service account that image builds push as
#   ns-pipeline-runners  group of ns-pipeline: editor
#   ns-image-pushers     group of image-pusher: registry.editor on
#                        generated-images only
#   ns-pipeline-users    group of the people who run pipelines: admin on the two
#                        accounts only, so ns.login can get their tokens
#
# Usage: new_project.sh <project-id>
#
# It adds no people and makes no keys. At the end it prints how to add people.
# Safe to run again: what exists is kept, and only what is missing is made.
# Details: docs/guides/project-setup.md
set -euo pipefail

[ $# -eq 1 ] || { echo "usage: new_project.sh <project-id>" >&2; exit 2; }
PROJECT=$1
for tool in nebius jq; do
  command -v "$tool" >/dev/null || { echo "$tool is not installed" >&2; exit 1; }
done

say() { echo "$*" >&2; }
# Bash ignores set -e inside $(...), so the functions below that return an id
# stop with this when a step fails. The CLI has printed why.
fail() { say "FAILED  $*"; exit 1; }
ident() { jq -r '.metadata.id // empty'; }
# The id of what a get-by-name finds, or nothing.
found() { "$@" --format json 2>/dev/null | ident || true; }

group() { # group <project-id> <name>: its id, made when missing
  local id
  id=$(found nebius iam group get-by-name --parent-id "$1" --name "$2")
  if [ -z "$id" ]; then
    id=$(nebius iam group create --parent-id "$1" --name "$2" --format json | ident) &&
      [ -n "$id" ] || fail "to create group $2"
    say "created group $2"
  else
    say "exists  group $2"
  fi
  echo "$id"
}

account() { # account <project-id> <name>: the service account's id, made when missing
  local id
  id=$(found nebius iam service-account get-by-name --parent-id "$1" --name "$2")
  if [ -z "$id" ]; then
    id=$(nebius iam service-account create --parent-id "$1" --name "$2" --format json | ident) &&
      [ -n "$id" ] || fail "to create service account $2"
    say "created service account $2"
  else
    say "exists  service account $2"
  fi
  echo "$id"
}

member() { # member <group-id> <member-id>
  if nebius iam group-membership list-members --parent-id "$1" --page-size 1000 --format json |
    jq -e --arg m "$2" '(.memberships // .items // []) | any(.spec.member_id == $m)' >/dev/null; then
    return
  fi
  nebius iam group-membership create --parent-id "$1" --member-id "$2" >/dev/null
  say "added   $2 to $1"
}

permit() { # permit <group-id> <resource-id> <role>
  if nebius iam access-permit list --parent-id "$1" --page-size 1000 --format json |
    jq -e --arg r "$2" --arg role "$3" \
      '(.items // []) | any(.spec.resource_id == $r and .spec.role == $role)' >/dev/null; then
    return
  fi
  nebius iam access-permit create --parent-id "$1" --resource-id "$2" --role "$3" >/dev/null
  say "granted $3 on $2 to $1"
}

registry() { # registry <name>: its id, made when missing
  local id
  id=$(found nebius registry get-by-name --parent-id "$PROJECT" --name "$1")
  if [ -z "$id" ]; then
    nebius registry create --parent-id "$PROJECT" --name "$1" >/dev/null ||
      fail "to create registry $1"
    id=$(found nebius registry get-by-name --parent-id "$PROJECT" --name "$1")
    [ -n "$id" ] || fail "to find registry $1 after creating it"
    say "created registry $1"
  else
    say "exists  registry $1"
  fi
  echo "$id"
}

# 1. The pipeline service account: jobs, the task bucket
RUNNERS=$(group "$PROJECT" ns-pipeline-runners)
PIPELINE=$(account "$PROJECT" ns-pipeline)
member "$RUNNERS" "$PIPELINE"
permit "$RUNNERS" "$PROJECT" editor

# 2. The push account: registry.editor on generated-images only
PUSHERS=$(group "$PROJECT" ns-image-pushers)
PUSHER=$(account "$PROJECT" image-pusher)
member "$PUSHERS" "$PUSHER"
REGISTRY=$(registry generated-images)
permit "$PUSHERS" "$REGISTRY" registry.editor

# 3. The group for people: admin on the two accounts, to act as them
USERS=$(group "$PROJECT" ns-pipeline-users)
permit "$USERS" "$PIPELINE" admin
permit "$USERS" "$PUSHER" admin

cat <<END
Done. Now, by hand:

Add each person who runs pipelines (they also need editor on the project):
  nebius iam group-membership create --parent-id $USERS --member-id useraccount-...

Let ns-pipeline read each shared secret that your tasks and flows use:
  nebius iam access-permit create --parent-id $RUNNERS --role secretstash.payload-viewer --resource-id mbsec-...

Then they sign in with:
  ns.login(project="$PROJECT")
END
