#!/usr/bin/env bash
# Set up a Nebius project for nebius_serverless, as an admin of its tenant.
#
# In the project:
#   ns-developers        group of the people who run ns: editor
#   ns-pipeline-runners  group of ns-pipeline: editor
#   ns-image-pushers     group of image-pusher: registry.editor on
#                        generated-images only
# In a new project "<project's name>-accounts", which holds only the accounts:
#   ns-pipeline          service account that ns.login(project=...) runs as
#   image-pusher         service account that image builds push as
#   ns-pipeline-users    group of the same people: admin there, so ns.login can
#                        make temporary keys of the two accounts for them
#
# Usage: new_project.sh <project-id> [member-id ...]
#   member-id: useraccount-... of each person.
#
# It makes no keys. Safe to run again: what exists is kept, and only what is
# missing is made. Details: docs/guides/project-setup.md
set -euo pipefail

PROJECT=${1:?usage: new_project.sh <project-id> [member-id ...]}
shift

say() { echo "$*" >&2; }
ident() { jq -r '.metadata.id // empty'; }
# The id of what a get-by-name finds, or nothing.
found() { "$@" --format json 2>/dev/null | ident || true; }

group() { # group <project-id> <name>: its id, made when missing
  local id
  id=$(found nebius iam group get-by-name --parent-id "$1" --name "$2")
  if [ -z "$id" ]; then
    id=$(nebius iam group create --parent-id "$1" --name "$2" --format json | ident)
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
    id=$(nebius iam service-account create --parent-id "$1" --name "$2" --format json | ident)
    say "created service account $2"
  else
    say "exists  service account $2"
  fi
  echo "$id"
}

member() { # member <group-id> <member-id>
  if nebius iam group-membership list-members --parent-id "$1" --format json |
    jq -e --arg m "$2" '(.memberships // .items // []) | any(.spec.member_id == $m)' >/dev/null; then
    return
  fi
  nebius iam group-membership create --parent-id "$1" --member-id "$2" >/dev/null
  say "added   $2 to $1"
}

permit() { # permit <group-id> <resource-id> <role>
  if nebius iam access-permit list --parent-id "$1" --format json |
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
    nebius registry create --parent-id "$PROJECT" --name "$1" >/dev/null
    id=$(found nebius registry get-by-name --parent-id "$PROJECT" --name "$1")
    say "created registry $1"
  else
    say "exists  registry $1"
  fi
  echo "$id"
}

# 1. The project for the accounts, next to this one
INFO=$(nebius iam v2 project get --id "$PROJECT" --format json)
TENANT=$(jq -r .metadata.parent_id <<<"$INFO")
NAME=$(jq -r .metadata.name <<<"$INFO")-accounts
ACCOUNTS=$(found nebius iam v2 project get-by-name --parent-id "$TENANT" --name "$NAME")
if [ -z "$ACCOUNTS" ]; then
  ACCOUNTS=$(nebius iam v2 project create --parent-id "$TENANT" --name "$NAME" \
    --region "$(jq -r .spec.region <<<"$INFO")" --format json | ident)
  say "created project $NAME"
else
  say "exists  project $NAME"
fi

# 2. People: editor here, admin where the accounts are
DEVS=$(group "$PROJECT" ns-developers)
permit "$DEVS" "$PROJECT" editor
USERS=$(group "$ACCOUNTS" ns-pipeline-users)
permit "$USERS" "$ACCOUNTS" admin
for person in "$@"; do
  member "$DEVS" "$person"
  member "$USERS" "$person"
done

# 3. The pipeline service account: jobs, the task bucket
RUNNERS=$(group "$PROJECT" ns-pipeline-runners)
PIPELINE=$(account "$ACCOUNTS" ns-pipeline)
member "$RUNNERS" "$PIPELINE"
permit "$RUNNERS" "$PROJECT" editor

# 4. The push account: registry.editor on generated-images only
PUSHERS=$(group "$PROJECT" ns-image-pushers)
PUSHER=$(account "$ACCOUNTS" image-pusher)
member "$PUSHERS" "$PUSHER"
REGISTRY=$(registry generated-images)
permit "$PUSHERS" "$REGISTRY" registry.editor

echo "Done. Members of ns-pipeline-users sign in with:"
echo "  ns.login(project=\"$PROJECT\")"
