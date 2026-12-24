# Proposal: authorization (who may do what)

Status: proposal. Parts are implemented on branch `ns==0.4.0` (the
`image-pusher` account, preflight checks); the role setup below is a
recommendation for projects that run ns pipelines. Companion to
[`secret_proposal.md`](secret_proposal.md), which covers *who you are*
(authentication) and *what a job gets* (secrets). This note covers *what
each identity may do*, and what ns does when it may not.

## In short

- Nebius grants rights to **groups**, never to an account directly: an
  access permit is *(group, role, resource)*, where the resource is the
  tenant, a project, or one resource (a registry, a bucket, a secret).
- ns has four kinds of actor: **you** (a developer), a **pipeline service
  account** (flows), **`image-pusher`** (image builds), and **CI**.
- Each should get the least it needs, **on the project or the resource,
  never the tenant**.
- **Reading a key is becoming its account.** Whoever can read
  `sa-key-<name>` can act as that service account; grant it per secret.

## 1. The Nebius model, as it matters here

| Concept | What it is | Verified here |
| --- | --- | --- |
| Group | holds members: users and service accounts | yes |
| Access permit | *(group, role, resource)*: tenant, project, or one resource | yes |
| Default groups | `admins`, `editors`, `viewers`, `auditors`, tenant-wide | yes |
| General roles | `viewer`, `editor`, `admin` (`auditor` deprecated) | docs |
| Service roles | narrower: `registry.editor`, `secretstash.payload-viewer`, `storage.object-editor`, `storage.editor`, … | yes, in use in the tenant |
| Per-resource grants | a permit on one registry, one bucket, or **one secret** | yes: all three exist in the tenant |
| Impersonation | exchange your token for a service account's | yes; the docs require **admin** in the tenant or project |

Two consequences shape the rest:

- **Serverless AI has no narrow role.** Creating jobs and endpoints needs
  the general `editor` on the project (or tenant). So every actor that
  creates jobs gets a project-wide `editor`; narrowing happens through
  *where* it is granted (one project) and through separate service roles
  for secrets.
- **Secret payloads are a separate right.** `secretstash.payload-viewer`
  is granted on its own; an account that is denied it cannot read values
  even with other roles (the `image-pusher` token was denied listing
  secrets).

## 2. What each ns operation needs

The creator's rights are what count: jobs have no identity, and Nebius
resolves a job's secret references at start on behalf of whoever created
it.

| Operation | Needs | Role |
| --- | --- | --- |
| `ns.Job(...).create()`, `ns.Endpoint(...)` | create jobs / endpoints in the project | `editor` on the project |
| … with `secrets={NAME: id}` or `ns.Secret.existing` | read those secrets' payloads | `secretstash.payload-viewer` on each secret (or the project) |
| `ns.Task(...).submit()` | jobs, plus the task bucket `ns-workspace-<project>` (create once, read/write objects: over S3 with the identity's own token from your machine, no access key; mounted in jobs) | `editor` on the project, or `storage.object-editor` on the bucket for the objects |
| `ns.Image(...).build()` | jobs, the `generated-images` registry (create once, list) | `editor` on the project |
| … the push itself | push to the registry | `image-pusher` with `registry.editor`, or your own rights |
| … impersonating `image-pusher` | the token exchange | `admin` in the project or tenant |
| `ns.login(service_account="name")` | read `sa-key-<name>` | `secretstash.payload-viewer` on that secret |
| a flow job, as the service account | jobs, the task bucket, its own key, its tasks' secrets | `editor` on the project + `payload-viewer` on those secrets |
| `ns.whoami()` | read your own account | any |
| `from_file`, `from_value` | nothing beyond creating the job | — |

To verify: whether the general `editor` on a project includes secret
payloads (we assume not, and grant `payload-viewer` explicitly), and which
role may read a job with the `SECRET` view (that view returns injected
files, so it is a read right on every `from_file`/`from_value` secret).

## 3. Recommended setup

All groups live in the project; no tenant-wide grants.

| Group | Members | Permits |
| --- | --- | --- |
| `<project>-developers` | people who run ns | `editor` on the project; `secretstash.payload-viewer` on the shared secrets (`mlflow`, `prefect`, …) |
| `<project>-admins` | people who manage keys and accounts | `admin` on the project (also allows impersonating `image-pusher`) |
| `pipeline-runners` | the pipeline service account | `editor` on the project; `secretstash.payload-viewer` on `sa-key-<name>` and the secrets its tasks use |
| `image-pushers` | `image-pusher` | `registry.editor` on the project (or on `generated-images` only) |
| `ci-runners` | the CI service account | as `pipeline-runners`, with its own key |

```bash
# a group, a member, a permit (placeholders in …)
nebius iam group create --parent-id project-… --name pipeline-runners
nebius iam group-membership create --parent-id group-… --member-id serviceaccount-…
nebius iam access-permit create --parent-id group-… --resource-id project-… --role editor
# one secret only
nebius iam access-permit create --parent-id group-… --resource-id mbsec-… \
  --role secretstash.payload-viewer
```

Rules of thumb:

1. **Project, not tenant.** A tenant-wide `editor` lets a leaked key change
   every project in the tenant.
2. **Per-secret payload rights for keys.** `sa-key-<name>` should be
   readable by the account itself (it reads its own key in a flow job) and
   by the people who rotate it, not by every payload viewer of the project.
3. **One account per purpose.** Pushing images, running pipelines and CI
   each get their own account, so revoking one does not stop the others.
4. **Keys expire.** Create service-account keys with `--expires-at`; ns warns
   14 days before.

## 4. Escalation paths to keep in mind

| If someone can … | they can … |
| --- | --- |
| read `sa-key-<name>` | act as that service account, with all its rights, until the key is revoked |
| read a flow job with the `SECRET` view, or an `ns-flow-token-*` secret | act as whoever started a flow with a personal token, until that token expires (≤ 12 h) |
| read a job with the `SECRET` view | read its injected files: `from_file`/`from_value` secrets, an image build's push token |
| create jobs in the project | run code with any secret they may read, and pull the project's images |
| impersonate a service account (admins) | act as it without any key |

So the key secrets, and the right to view jobs' secret view, deserve the
same care as the accounts themselves.

## 5. What ns does about authorization

Implemented:

- **Fail before creating.** `submit` checks that the flow's service account
  can read the key version it hands over (`AccessError`: "cannot read its
  own key … grant it payload-viewer"); a binary key is refused at once.
- **Identity checks.** `ns.login(service_account=)` checks that the key
  names that account and that Nebius reports a service account of that
  name; a refused key leaves the process as you.
- **Least-privilege pushes.** Image builds use `image-pusher` when the
  caller may impersonate it, and say so; otherwise they fall back to the
  caller's token and say why ("no image-pusher service account", "cannot
  impersonate image-pusher").
- **Errors name the fix.** Access errors carry the operation, project,
  request id and a recovery line (for example "Image.build needs rights to
  manage Container Registry in this project. Run ns.whoami() …").
- **`dry_run()` shows the creator** (`created_as`), so who will create a job
  is visible before it is created.

Proposed:

1. **Recovery lines that name the role** for every `PERMISSION_DENIED`, from
   one table (section 2), instead of per-call wording.
2. **`ns.whoami(check=True)`**: try the cheap reads an operation needs (list
   jobs, the task bucket, the registry, the given secrets) and report what
   is missing, before a long build or a flow.
3. **Require a service account for remote flows** (removes the personal
   token in `ns-flow-token-<account>`, the second row of section 4).
4. **A note in `ns.login`** when the service account has a tenant-wide role
   (if its groups can be read), since that is the riskiest setup.

## 6. Findings in the project this was developed in

- The pipeline service account is in the tenant's default `editors` group:
  `editor` on the **whole tenant**. Its key, handed to every flow job, can
  change any project in the tenant. Recommended: remove it from `editors`
  and give it `pipeline-runners` (section 3).
- `secretstash.payload-viewer` is granted on the whole project, so every
  member of that group can read every `sa-key-*` secret. Recommended:
  per-secret grants for keys.
- `image-pusher` works as intended: `registry.editor` on the project; its
  token could list registries and images and was denied jobs, secrets,
  buckets, service accounts and compute.
- A static Container Registry key of the pipeline account was kept in a
  secret for manual builds and no longer used: long-lived, so revoke it.

## 7. Open questions

1. **Impersonation for non-admins.** The docs require `admin` to
   impersonate; granting `admin` to let developers use `image-pusher`
   defeats the purpose. Is there a per-account right to impersonate one
   service account? Until then, non-admins push with their own token.
2. **Who may read the `SECRET` view of a job?** It decides who can read
   injected secrets.
3. **Does the general `editor` include secret payloads?** If it does,
   per-secret grants do not narrow anything for editors.
4. **Custom roles.** If the tenant allows them, a "serverless-runner" role
   (jobs + task bucket, no compute or network) would replace the general
   `editor`.

Sources: [Roles for groups](https://docs.nebius.com/iam/authorization/roles),
[Managing jobs](https://docs.nebius.com/serverless/jobs/manage),
[Impersonation](https://docs.nebius.com/iam/service-accounts/impersonation),
[Container Registry authentication](https://docs.nebius.com/container-registry/authentication).
