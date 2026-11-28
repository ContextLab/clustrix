# 2026-11-27 — real hardware runs; remote environments rebuilt on uv

Branch `dev`. Picks up `notes/HANDOFF.md` (the laptop session it asked for).
Nothing committed yet at the time of writing — see "State" below.

## Decisions the maintainer made this session

1. **It must not matter what the remote machine has.** clustrix always builds
   its own environment (caller's Python minor version, caller's pins), runs
   the job through it, and leaves the host alone. Conda cannot be assumed.
2. Tool: **uv**, bootstrapped by clustrix into `<remote_work_dir>/tools/`
   (pinned 0.13.10, SHA-256 embedded).
3. **Named environments are removed** (`conda_env_name`, `environment=`), and
   with them `python_executable`, `package_manager`, `use_two_venv`.
4. A pin with no build for the worker's platform is **skipped and logged**;
   the job is refused only if its own code imports that package.
5. HF `t4-small` run approved (billed to `contextlab`).
6. discovery's ED25519 host key (SHA256:2YZn4SYL…6Begk) approved into
   `~/.ssh/known_hosts`.

## What was wrong before (found on tensor01/discovery)

- Any conda on the host won (`conda create -n`, envs in `~/.conda/envs`), even
  a system conda on Python 3.6; without conda the host needed a matching
  `python3.X`.
- With an NVIDIA driver, pinned torch was overwritten by an unpinned
  `conda install pytorch … pytorch-cuda` (or pip cu118); RAPIDS installed
  unasked. Failures swallowed.
- A named env still built both envs, then swapped in the named one; it also
  needed `dill` inside it (tensor01's `torch312` has none → 0/24).

## Real results

Old code: HF `cpu-basic` 18/18 (unaffected by the rewrite).

New builder, first implementation: tensor01 24/24 (torch 2.15.0+cu132 on an
RTX A6000, 4 loop pieces on devices 0-3); discovery `standard` 21/21;
discovery `gpuq` with 1 GPU/job 24/24 (A100 MIG slice; loop jobs on nodes
a01 and l40sx8).

After the fix round (build runner now enforces `venv_setup_timeout` itself and
reports a dropped connection as such) all three are being re-run with fresh
builds: outputs in the session scratchpad as `final-gpu1.txt`,
`final-slurm-standard.txt`, `final-slurm-gpuq.txt`; HF GPU in `hfgpu-run.txt`.
**Until those are read, the final code is not verified on real hardware.**

## How the runs were launched

- Local env: Python 3.12 venvs from `/opt/homebrew/bin/python3.12`
  (`pip install -e ".[dev]"`; a second one with `-e . torch numpy` for GPU
  targets). Base anaconda python is 3.9 — below the floor.
- tensor01: `CLUSTRIX_TEST_SSH_HOST=tensor01.dartmouth.edu`, `_USER=f002d6b`,
  `_KEY=~/.ssh/id_ed25519_clustrix_f002d6b_test_tensor01_gpu`, `_GPUS=1`.
- discovery: `CLUSTRIX_SLURM_PASSWORD` from keychain service
  `clustrix-ssh-slurm`; `CLUSTRIX_TEST_SLURM_PARTITION=standard` (or `gpuq`
  with `_GPUS=1`); `CLUSTRIX_TEST_SLURM_REMOTE_DIR=/dartfs-hpc/scratch/f002d6b/clustrix_usecases`
  (home has ~12 GB free of 50). No modules needed.
- HF: `HF_TOKEN` from keychain service `huggingface-token`,
  `CLUSTRIX_HF_NAMESPACE=contextlab`.
- Needs GlobalProtect VPN.

## State / to do

- [ ] Read the three final runs + HF `t4-small`; save outputs under
      `docs/evidence/` (check for secrets first).
- [ ] Correct the "not run on real hardware" statements (CLAUDE.md GPU
      paragraph, `parallel_loops.rst` ~530, `index.rst` ~93, CHANGELOG
      ~127/179/744) to exactly what the runs showed.
- [ ] Re-run `docs/source/tutorials/03_ssh_cluster.ipynb` on a real host: its
      recorded log cells are from the old builder.
- [ ] Widget screenshots are stale (fields removed); verify in a real Jupyter,
      light and dark.
- [ ] `tests/real_world` (Linux sshd+SLURM container) not run on the new code.
- [ ] `python scripts/pre_push_check.py`, then commit. Do not push/PR unless
      asked.
- [ ] Ask the maintainer: delete `notes/` as HANDOFF.md says (conflicts with
      the global keep-notes rule)? Remove the ~120 stale `clustrix_venv*`
      conda envs on tensor01 and 17 on discovery left by old versions?
- Known soft spots in the new builder: tree-kill on timeout uses `pgrep`;
  first build counts the uv + Python download against `venv_setup_timeout`;
  unit suite now needs network (it really downloads uv and CPython).
