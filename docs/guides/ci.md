# Run in CI

Use a service account. Create an authorized key for it (`nebius iam auth-public-key generate`), store the key file's text as a CI secret, and make a CLI profile from it in the job:

```yaml
# .github/workflows/train.yml
jobs:
  train:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: curl -sSL https://storage.eu-north1.nebius.cloud/cli/install.sh | bash
      - run: pip install nebius-serverless
      - run: |
          echo "$NEBIUS_SA_KEY" > "$RUNNER_TEMP/sa.json"
          ~/.nebius/bin/nebius profile create ci --endpoint api.nebius.cloud \
            --service-account-file "$RUNNER_TEMP/sa.json" --parent-id "$NEBIUS_PROJECT"
          rm "$RUNNER_TEMP/sa.json"
        env:
          NEBIUS_SA_KEY: ${{ secrets.NEBIUS_SA_KEY }}
          NEBIUS_PROJECT: ${{ vars.NEBIUS_PROJECT }}
      - run: python train.py
```

```python
# train.py
import nebius_serverless as ns

ns.login(profile="ci")  # the profile's project; reads sa-key-ns-pipeline as "ci"
job = ns.Job(command=["python", "train.py"], image="…", gpu="h100", timeout="2h")
job.create()
job.wait()
```

The CI profile is a small account that only reads keys: `ns.login(profile="ci")` works in the profile's project (its `--parent-id`), reads `sa-key-ns-pipeline` as `ci` and runs as `ns-pipeline`, so rotating that key needs no change in CI. Grant the `ci` account `secretstash.payload-viewer` on `sa-key-ns-pipeline`, and on `sa-key-image-pusher` too: the login checks that images could be pushed, and fails otherwise. To run as the profile's own account instead, do not call `login`, and make `ci` the active profile (`nebius profile activate ci`) or pass `profile="ci"` on the call.

A short-lived token works too: set `NEBIUS_IAM_TOKEN` and pass `project=`; no `login` call is needed.

Without a CLI config file there is no profile to read a project from, so `create()` raises `ValidationError` until `project=` on the call, or `ns.login(project=…)`, names one. Add `ns.whoami()` as a first step: it checks the credentials and prints where jobs would go, without creating anything. `job.dry_run(server=True)` goes one step further: Nebius validates the request and creates nothing.

The order in which credentials are picked up is under [Which credentials a call uses](../reference/session.md#which-credentials-a-call-uses).
