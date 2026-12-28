# How ns signs in: accounts, groups, tokens

You sign in as yourself with `ns.login()`. ns then works as a service
account, and your own token stays on your machine.

```text
                     ┌─▶  ns-pipeline   ─▶  flow and task jobs
you ─▶ ns.login ─────┤
                     └─▶  image-pusher  ─▶  image builds
```

## 1. Service accounts

Each project has two. The names are the same in every project.

| Account | Does | May |
| --- | --- | --- |
| `ns-pipeline` | starts jobs, uses the task bucket | edit the project |
| `image-pusher` | pushes images | write to the registry `generated-images`, nothing else |

They are separate so that an image build can never start jobs or read
secrets.

## 2. Groups

| Group | Members | Role |
| --- | --- | --- |
| `ns-pipeline-users` | people who run pipelines | `admin` on the two accounts, not on the project |
| `ns-pipeline-runners` | `ns-pipeline` | `editor` on the project, plus read access to each shared secret it needs |
| `ns-image-pushers` | `image-pusher` | `registry.editor` on `generated-images` |

To let a person run pipelines, add them to `ns-pipeline-users`. They also
need the usual `editor` role on the project for their own work.

## 3. Tokens and keys

| | Token | Key |
| --- | --- | --- |
| What it is | a pass that ends soon | makes new tokens |
| Made by | every login | only a login with `pipeline_key_expiry` |
| Lives | until your own Nebius login ends, 12 hours at most | exactly as long as you say |
| Who can get it | `ns-pipeline-users` | admins of the project |

A token made from a key lives 12 hours, also when the key ends sooner.
Neither is ever stored in SecretStash.

## 4. Which login to use

```python
# A flow that ends today: no key
ns.login()

# A flow that runs for days: a temporary key, for project admins
ns.login(pipeline_key_expiry="72h")

# A project that is not set up: you, with your own token
ns.login(use_personal_token=True)
```

These work in the project of the active Nebius CLI profile. For another
project, pass `project="project-…"` or `profile="name"`. In code that others
run, always name the project.

Without `ns.login`, everything runs as you.

The flow's `timeout` must be shorter than its token or key lives. ns
refuses a longer one before any job starts.

## 5. What each job gets

| Job | Nebius credential |
| --- | --- |
| Flow | a token of `ns-pipeline`, or the key when the login made one |
| Image build | a token of `image-pusher` |
| Task | none: only the secrets named in `secrets=[…]` |

As yourself this is different, and ns warns:

- **Flow:** it gets your own token, with `use_personal_token=True` and also
  without `ns.login`.
- **Image build:** when you may not act as `image-pusher`, it gets your own
  token with `use_personal_token=True`. Without `ns.login` it is refused.

## 6. Set up a project

An admin runs this once. It makes the accounts, groups and registry:

```bash
examples/setup/new_project.sh project-…
```

Then the admin adds each person to `ns-pipeline-users`, with the command that
the script prints.

## 7. Limits today

- **Every editor of the project can read a flow job's token or key**, and
  act as `ns-pipeline` until it ends.
- **The key is a temporary solution.** Later a flow job should renew its own
  token from `http://metadata.nebius.internal/v1/iam/sa/token`. That does
  not work right in jobs yet. When it does, no key is needed.
