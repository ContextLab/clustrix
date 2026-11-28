# Credential Setup for Real-World Testing

This guide explains how to supply credentials to the Clustrix real-world test
suite, both for local development (environment variables) and for GitHub
Actions (repository secrets).

Clustrix has four execution backends: `local`, `ssh`, `slurm` and
`huggingface` (HuggingFace **Jobs**). Only SSH/SLURM and HuggingFace need
credentials at all. `clustrix.credential_manager` reads the `SSH_*` and `HF_*`
variables and nothing else.

Clustrix does not support the PBS, SGE, Kubernetes, AWS, GCP, Azure or Lambda
Cloud backends; each is tracked in its own issue
([#140-#146](https://github.com/ContextLab/clustrix/issues/140)). Cloud
credentials are still described at the end of this page for one reason only:
the standalone `scripts/aws/` cleanup utilities read AWS credentials directly
through boto3.

## Local development

The cluster tests (`test_local_sshd_slurm.py` and the other `test_*_real.py`
files that submit jobs) read only `CLUSTRIX_TEST_SSH_HOST`,
`CLUSTRIX_TEST_SSH_PORT`, `CLUSTRIX_TEST_SSH_USER` and `CLUSTRIX_TEST_SSH_KEY`;
see [Real-World Testing](REAL_WORLD_TESTING.md). The rest of this section is
about the test suite's credential manager,
`tests/real_world/credential_manager.py`, which looks in two places, in order.

### 1. `~/.clustrix/.env`

Read through `clustrix.credential_manager` (the file lives in the config
directory, `$CLUSTRIX_CONFIG_DIR` if set), together with the process
environment:

```bash
# ~/.clustrix/.env - DO NOT COMMIT TO GIT
SSH_HOST=ssh.example.edu
SSH_USERNAME=user
SSH_PASSWORD=your-password
SSH_PRIVATE_KEY_PATH=/path/to/private-key
SSH_PORT=22

HF_TOKEN=your-hf-token
HF_USERNAME=your-hf-username
```

`HUGGINGFACE_TOKEN` and `HUGGINGFACE_USERNAME` are accepted as alternative
spellings of the last two.

### 2. Exported `TEST_*` variables

For a target that is not in that file. Nothing loads these from a `.env` in
the project root; export them:

```bash
export TEST_SSH_HOST="ssh.example.edu"
export TEST_SSH_USERNAME="user"
export TEST_SSH_PASSWORD="your-password"
export TEST_SSH_PRIVATE_KEY_PATH="/path/to/private-key"

export TEST_SLURM_HOST="slurm.example.edu"
export TEST_SLURM_USERNAME="user"
export TEST_SLURM_PASSWORD="your-password"

export HF_TOKEN="your-token"
export HF_USERNAME="your-hf-username"
```

### 3. Check what is visible

```bash
python scripts/run_real_world_tests.py --check-creds
```

This prints one line per service (SSH, SLURM, HuggingFace) saying whether
usable credentials were found. 1Password support was removed from clustrix;
credentials come from the environment, from `<config dir>/.env`, or from
GitHub Actions secrets.

## GitHub Actions

`.github/workflows/real-world-tests.yml` has two jobs:

- **Real sshd and SLURM.** Builds its own cluster with
  `scripts/setup_local_slurm.sh` inside an Ubuntu 24.04 container and runs
  `pytest tests/real_world/ -m real_world` against it. It needs no secret.
  Manual (`workflow_dispatch`) only.
- **HF Jobs smoke test.** Submits one `cpu-basic` job through `@cluster` and
  checks the returned value. It needs the `HF_TOKEN` repository secret
  (`Settings → Secrets and variables → Actions`), a token with `job.write` in
  the target namespace, and is skipped when the secret is absent.

`HF_TOKEN` is the only secret the workflow references. Adding cluster or
cloud-provider secrets has no effect, because no workflow reads them.

## Running tests

### Locally

```bash
# Check credentials
python scripts/run_real_world_tests.py --check-creds

# Run one category at a time
python scripts/run_real_world_tests.py --filesystem
python scripts/run_real_world_tests.py --ssh     # needs CLUSTRIX_TEST_SSH_HOST/_USER/_KEY

# Everything
python scripts/run_real_world_tests.py --all
```

### In GitHub Actions

The `Real-World Tests` workflow's HuggingFace job uses a real token and
submits a real job. It runs on a pull request whose branch is in this
repository, and on a manual start, and every run waits for a maintainer
named in the `hf-jobs` environment to approve it in the Actions tab. A pull
request from a fork never runs it: the trigger is `pull_request` (no secrets
for forks) and the job's `if:` requires the branch to be in this repository.
There is no schedule. The cluster job runs only when you start the workflow
by hand:

1. Open the `Actions` tab
2. Select `Real-World Tests`
3. Click `Run workflow`, and again to confirm

## Security practices

- Keep `.env` files out of version control. `.gitignore` lists `.env` and
  `.env.*`.
- Use scoped, short-lived credentials for testing rather than your everyday
  ones.
- Rotate anything that has been exported into a shell history or a CI log.
- Give test accounts the least privilege that lets the tests pass. A
  HuggingFace token needs `job.write` in one namespace, not organization-wide
  write.
- In GitHub Actions, use repository secrets rather than plain `env:` values in
  the workflow file, and keep secret access scoped to the workflows that need
  it.

To rotate a credential: create the new credential, update your `.env` and the repository
secrets, run `--check-creds`, then revoke the old one.

## Troubleshooting

### Variables are not being picked up

```bash
# Is it set in this shell?
echo "$TEST_SSH_HOST"

# What can the suite find?
python scripts/run_real_world_tests.py --check-creds
```

The only `.env` file read is `~/.clustrix/.env` (or `$CLUSTRIX_CONFIG_DIR/.env`);
a `.env` in the working directory is not loaded.

### SSH permission failures

```bash
ls -la ~/.ssh/
chmod 600 ~/.ssh/id_rsa

ssh -vvv user@ssh.example.edu
```

Clustrix verifies host keys by default. If a host is genuinely new, add it to
`~/.ssh/known_hosts` rather than turning verification off.

### GitHub Actions failures

Check the run's logs under the `Actions` tab. A job that skipped rather than
failed usually means the secret it gates on is missing from the repository.

## AWS credentials for the cleanup scripts

`scripts/aws/cleanup_resources.py` and `scripts/aws/destroy_cluster.py` tear
down leftover AWS resources. They talk to boto3 directly and are unrelated to
any clustrix backend. They use boto3's own credential chain (the `AWS_*`
environment variables, `~/.aws/credentials`, or an instance profile), not
`~/.clustrix/.env`.
