#!/usr/bin/env bash
# Set up a Nebius project for nebius_serverless, as an admin of it:
#
#   ns-developers       people who run ns: editor on the project
#   ns-pipeline         service account ns.login(project=...) runs as, key in
#                       sa-key-ns-pipeline, group ns-pipeline-runners
#   image-pusher        service account image builds push as, registry.editor on
#                       generated-images only, key in sa-key-image-pusher
#
# Usage: new_project.sh <project-id> [member-id ...]
#   member-id: useraccount-... of each developer. Keys expire after KEY_DAYS (90).
#   The names are the same in every project: ns.login(project=...) needs them.
#
# Safe to run again: what exists is kept, and only what is missing is made. A
# key secret that exists is not replaced (rotate keys by hand).
# Details: docs/guides/project-setup.md
set -euo pipefail

PROJECT=${1:?usage: new_project.sh <project-id> [member-id ...]}
PIPELINE=ns-pipeline
shift
DAYS=${KEY_DAYS:-90}
EXPIRES=$(date -u -v+"${DAYS}"d +%Y-%m-%dT00:00:00Z 2>/dev/null ||
  date -u -d "+${DAYS} days" +%Y-%m-%dT00:00:00Z)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

say() { echo "$*" >&2; }
ident() { jq -r '.metadata.id // empty'; }
# The id of what a get-by-name finds, or nothing.
found() { "$@" --format json 2>/dev/null | ident || true; }

group() { # group <name>: its id, made when missing
  local id
  id=$(found nebius iam group get-by-name --parent-id "$PROJECT" --name "$1")
  if [ -z "$id" ]; then
    id=$(nebius iam group create --parent-id "$PROJECT" --name "$1" --format json | ident)
    say "created group $1"
  else
    say "exists  group $1"
  fi
  echo "$id"
}

account() { # account <name>: the service account's id, made when missing
  local id
  id=$(found nebius iam service-account get-by-name --parent-id "$PROJECT" --name "$1")
  if [ -z "$id" ]; then
    id=$(nebius iam service-account create --parent-id "$PROJECT" --name "$1" --format json | ident)
    say "created service account $1"
  else
    say "exists  service account $1"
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

key_secret() { # key_secret <account-id> <name>: sa-key-<name>'s id; a new key when missing
  local id
  id=$(found nebius secretstash secret get-by-name --parent-id "$PROJECT" --name "sa-key-$2")
  if [ -n "$id" ]; then
    say "exists  secret sa-key-$2 (its key is kept)"
    echo "$id"
    return
  fi
  nebius iam auth-public-key generate --service-account-id "$1" \
    --expires-at "$EXPIRES" --output "$TMP/key.json" >/dev/null
  nebius secretstash secret create --parent-id "$PROJECT" --name "sa-key-$2" \
    --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . "$TMP/key.json")}]" \
    --format json | ident
  rm -f "$TMP/key.json"
  say "created secret sa-key-$2 (key expires $EXPIRES)"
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

# 1. People who run ns
DEVS=$(group ns-developers)
permit "$DEVS" "$PROJECT" editor
for person in "$@"; do member "$DEVS" "$person"; done

# 2. The pipeline service account: jobs, the task bucket, its own key
SA=$(account "$PIPELINE")
RUNNERS=$(group ns-pipeline-runners)
member "$RUNNERS" "$SA"
permit "$RUNNERS" "$PROJECT" editor
SA_KEY=$(key_secret "$SA" "$PIPELINE")
permit "$RUNNERS" "$SA_KEY" secretstash.payload-viewer
permit "$DEVS" "$SA_KEY" secretstash.payload-viewer

# 3. The push account: registry.editor on generated-images only
REGISTRY=$(registry generated-images)
PUSHER=$(account image-pusher)
PUSHERS=$(group ns-image-pushers)
member "$PUSHERS" "$PUSHER"
permit "$PUSHERS" "$REGISTRY" registry.editor
PUSHER_KEY=$(key_secret "$PUSHER" image-pusher)
permit "$DEVS" "$PUSHER_KEY" secretstash.payload-viewer

echo "Done. Sign in with:"
echo "  ns.login(project=\"$PROJECT\")"
