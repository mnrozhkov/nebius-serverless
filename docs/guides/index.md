# Guides

One page per question that cuts across the examples.

## Compute and data

- [Choose a machine and pricing](machines.md): GPU and CPU selectors, on-demand or spot, restarts, and preemption.
- [Storage and files](storage.md): mount buckets, size the disk and `/dev/shm`, and send small files.
- [Secrets and private images](secrets.md): SecretStash secrets as env variables, private registries, and endpoint tokens.

## Execution and recovery

- [Reload, cancel, and retry safely](reload-cancel.md): come back to a job by id, cancel it, and retry a create without making two.
- [Progress, logs, and diagnostics](progress.md): what the calls print, how to quiet them, and where the logs are.
- [Async and notebooks](async.md): sync calls in notebooks, and the awaited twins for async code.

## Automation and configuration

- [Set up a project](project-setup.md): once per project, the rights, a pipeline service account, shared secrets and `image-pusher`.
- [Run in CI](ci.md): a service account and `ns.login`, without a CLI login.
- [YAML and the CLI](yaml-cli.md): keep recipes in YAML, and print the `nebius ai` command for any recipe.

To submit many jobs and wait for all of them, see the [batch example](../examples/batch.md).
