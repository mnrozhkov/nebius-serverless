---
search:
  boost: 2
---

# Reference

The user-facing surface of `nebius_serverless`. Import it as `ns`.

```python
import nebius_serverless as ns
```

| Area | Look up |
| --- | --- |
| [Jobs](jobs.md) | [`JobSpec`](jobs.md#jobspec) · [`JobSpec.from_yaml`](jobs.md#jobspecfrom_yaml) · [`Job`](jobs.md#job) · [`Job.dry_run`](jobs.md#jobdry_run) · [`Job.create`](jobs.md#jobcreate) · [`Job.wait`](jobs.md#jobwait) · [`Job.cancel`](jobs.md#jobcancel) · [`jobs.get`](jobs.md#jobsget) |
| [Endpoints](endpoints.md) | [`EndpointSpec`](endpoints.md#endpointspec) · [`Endpoint`](endpoints.md#endpoint) · [`Endpoint.create`](endpoints.md#endpointcreate) · [`Endpoint.wait`](endpoints.md#endpointwait) · [`stop`](endpoints.md#endpointstop) · [`start`](endpoints.md#endpointstart) · [`delete`](endpoints.md#endpointdelete) · [`endpoints.get`](endpoints.md#endpointsget) |
| [Tasks](tasks.md) | [`Task`](tasks.md#task) · [`Task.submit`](tasks.md#tasksubmit) · [`Task.dry_run`](tasks.md#taskdry_run) · [`Task.clone`](tasks.md#taskclone) · [caller keys](tasks.md#caller-keys) · [`TaskRun`](tasks.md#taskrun) · [`tasks.get`](tasks.md#tasksget) |
| [Images](images.md) | [`Image`](images.md#image) · [`Image.build`](images.md#imagebuild) |
| [Session and auth](session.md) | [`configure`](session.md#configure) · [`whoami`](session.md#whoami) · [`close`](session.md#close) · [`configure_logging`](session.md#configure_logging) · [`diagnostics`](session.md#diagnostics) |

- [CLI and API map](cli-api-map.md): each spec field's `nebius ai` flag and API field.
- [Errors](errors.md): the exceptions this package raises, and what to do about each.

## Everywhere

Constructing a `JobSpec`, `EndpointSpec`, `Job`, `Endpoint`, `Image`, or `Task`, loading YAML, or importing the package does not authenticate, upload, or create. Only `create()` creates a job or an endpoint. The Nebius SDK is imported on the call that resolves a profile or contacts Nebius.

Logs stay on the CLI: `nebius ai job logs <id>`. This package does not stream them.

Synchronous methods also work inside a running event loop, such as a Jupyter cell: there they run on a worker thread and block until they end. The awaited twins (`create_async`, `get_async`, `wait_async`, `cancel_async`, `jobs.get_async`) keep the loop responsive. Cancelling an await does not cancel the cloud job. Only `cancel` / `cancel_async` does.

## Supported imports

These imports are supported, and changes to them are called out in the release notes:

| Import | For |
| --- | --- |
| `import nebius_serverless as ns`, and every name in `ns.__all__` | Everyone. `ns.JobSpec`, `ns.Task`, `ns.jobs.get(id)`, `ns.tasks.get(id)`, and the rest on these pages. |
| `nebius_serverless.errors` | The same exceptions as `ns.Error` and its subclasses. |
| `nebius_serverless.integrations.<name>` | An integration, such as `nebius_serverless.integrations.prefect`. |
| `nebius_serverless.tasks.driver` | Writing an integration: the names in its `__all__`. |

The package is organized by feature: `jobs/`, `endpoints/`, `images/`, `tasks/`, shared code in `core/`, and progress output in `ui/`. Those modules are importable, but they are implementation: a function there is not supported because it can be imported, and it may move or change in any release. `tests/test_boundaries.py` checks which package may import which, and `tests/test_public_api.py` checks that the names above do not change by accident.

