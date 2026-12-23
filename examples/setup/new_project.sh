#!/usr/bin/env bash
# Set up a Nebius project for nebius_serverless, once, as an admin of it:
#
#   ns-developers       people who run ns: editor on the project
#   ns-pipeline         service account flows run as
#                       (ns.login(service_account="ns-pipeline")), key in
#                       sa-key-ns-pipeline, group ns-pipeline-runners
#   image-pusher        service account image builds push as, registry.editor on
#                       generated-images only, key in sa-key-image-pusher
#
# Usage: new_project.sh <project-id> [member-id ...]
#   member-id: useraccount-... of each developer. Keys expire after KEY_DAYS (90).
#   The names are the same in every project; PIPELINE=<name> gives the
#   pipeline account another one.
# Details: docs/guides/project-setup.md
set -euo pipefail

PROJECT=${1:?usage: new_project.sh <project-id> [member-id ...]}
PIPELINE=${PIPELINE:-ns-pipeline}
shift
DAYS=${KEY_DAYS:-90}
EXPIRES=$(date -u -v+"${DAYS}"d +%Y-%m-%dT00:00:00Z 2>/dev/null ||
  date -u -d "+${DAYS} days" +%Y-%m-%dT00:00:00Z)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

ident() { jq -r .metadata.id; }
group() { nebius iam group create --parent-id "$PROJECT" --name "$1" --format json | ident; }
account() { nebius iam service-account create --parent-id "$PROJECT" --name "$1" --format json | ident; }
member() { nebius iam group-membership create --parent-id "$1" --member-id "$2" >/dev/null; }
permit() { nebius iam access-permit create --parent-id "$1" --resource-id "$2" --role "$3" >/dev/null; }

key_secret() { # key_secret <account-id> <name>: a key in sa-key-<name>, as text
  nebius iam auth-public-key generate --service-account-id "$1" \
    --expires-at "$EXPIRES" --output "$TMP/key.json" >/dev/null
  nebius secretstash secret create --parent-id "$PROJECT" --name "sa-key-$2" \
    --secret-version-payload "[{\"key\": \"key\", \"string_value\": $(jq -Rs . "$TMP/key.json")}]" \
    --format json | ident
  rm -f "$TMP/key.json"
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
nebius registry create --parent-id "$PROJECT" --name generated-images >/dev/null
REGISTRY=$(nebius registry get-by-name --parent-id "$PROJECT" --name generated-images \
  --format json | ident)
PUSHER=$(account image-pusher)
PUSHERS=$(group ns-image-pushers)
member "$PUSHERS" "$PUSHER"
permit "$PUSHERS" "$REGISTRY" registry.editor
PUSHER_KEY=$(key_secret "$PUSHER" image-pusher)
permit "$DEVS" "$PUSHER_KEY" secretstash.payload-viewer

echo "Done. Keys expire $EXPIRES. Run flows with:"
echo "  ns.login(service_account=\"$PIPELINE\")"
