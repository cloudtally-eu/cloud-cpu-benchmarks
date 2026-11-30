# Cloud CPU benchmarks

This repository contains the tools and results for CloudTally's comparison of Hetzner Cloud, AWS EC2, OVHcloud Public Cloud, Scaleway and DigitalOcean. From October to November 2026, the benchmark tested 85 fresh Ubuntu 24.04 servers across 17 plans, with five servers per plan. The article [Hetzner vs AWS: what the same work costs on 5 clouds](https://cloudtally.eu/blog/hetzner-vs-aws-cloud-cpu-benchmark) explains the results. A [German version](https://cloudtally.eu/de/blog/hetzner-vs-aws-cloud-cpu-benchmark) is also available.

## Reproduce the tables locally

The [November 2026 results](data/2026-11/results.csv) give one row per plan and metric. The [JSON results](data/2026-11/results.json) also include the scores for individual servers. The [price inputs](data/2026-11/prices.json) record the pricing assumptions and sources.

Use Python 3.10 or newer. The aggregator uses only the standard library. From the [November 2026 release](https://github.com/cloudtally-eu/cloud-cpu-benchmarks/releases/tag/2026-11), download `raw-results-2026-11.tar.gz` and `SHA256SUMS` into the repository checkout. Check the archive before you extract it. On macOS, use `shasum -a 256 -c SHA256SUMS` instead of `sha256sum`. You can recalculate the tables without a cloud account.

```sh
sha256sum -c SHA256SUMS
tar -xzf raw-results-2026-11.tar.gz
python3 aggregate.py raw-results --prices data/2026-11/prices.json --outdir reproduced
diff -u data/2026-11/results.csv reproduced/results.csv
diff -u data/2026-11/results.json reproduced/results.json
```

The archive contains each completed server run's metadata, per-repetition measurements, workload output, CPU samples and a copy of the guest script that ran on that server. AWS instance IDs and hostnames in CPU samples were removed. The dates, regions, availability zones, AMI IDs and measurements were retained. The archive also includes the final AWS t3 CPU credit samples and host CPU metrics where the provider returned them.

The aggregator takes the median of the repetitions on each server, then reports the median, lowest and highest results across the five servers on each plan. The main 7-Zip score uses the first three all-vCPU repetitions. The output reports sustained performance separately.

For build cost, the aggregator converts each build time to builds per hour before taking the medians and assumes 730 hours of continuous building per month. For the throughput tests, it divides the median throughput by the monthly price before VAT. The AWS t3 price used in the tables includes the CPU credit charge at sustained full load. The price file also records its base monthly price. OVHcloud d2-8 is priced with monthly billing. OVHcloud doesn't offer monthly billing for c3-8 and b3-16, so they are priced by the hour.

## Run the benchmark on a server

Use a fresh Ubuntu 24.04 VM on x86-64 or Arm64. The guest script installs packages, disables automatic package updates and runs the tests as root. Run it only on a VM you can delete after collecting the results.

Copy [`bench.sh`](bench.sh) to that VM and run it there as root. Substitute the provider, plan and region you selected.

```sh
bash bench.sh --provider hetzner --plan cx33 --region fsn1
```

Alternatively, generate cloud-init user data on your workstation with `./make-user-data.sh --provider hetzner --plan cx33 --region fsn1` and supply the output when creating the VM. The run is ready to collect when `/root/bench-done` exists. The output archive is `/root/bench-results.tar.gz`. You can also collect it over SSH with [`collect.sh`](collect.sh).

The guest runs 7-Zip with all vCPUs for 20 minutes, then with one thread. It builds Linux 6.6.60 for RISC-V twice, runs read-only PostgreSQL 16 queries with the data in memory, measures memory bandwidth with `mbw` and runs `sysbench cpu` with one thread and all vCPUs. Full and `--quick` runs are reported separately.

## Run with a provider CLI

Run the scripts from the repository root. The runners provision billable resources, collect the data and clean up the instances they created. Use a dedicated benchmark project or account. Pass an output directory separate from the published data and keep credentials in your environment. Set `CLOUD_BENCH_SSH_KEY` to your benchmark SSH key path, or use the default `~/.ssh/cloud-bench`.

Before creating anything, each runner checks the project or account for servers it didn't create and stops if it finds any. The AWS runner checks `eu-central-1` only. To run alongside servers you want to keep, list their IDs in `CLOUD_BENCH_KEEP_SERVERS`, separated by spaces or commas. The runners never change or delete servers they didn't create.

| Provider | CLI and credentials | Example |
|---|---|---|
| Hetzner Cloud | `hcloud`, `HCLOUD_TOKEN` and an SSH key registered in the project | `./run-hcloud.sh --type cx33 --location fsn1 --ssh-key cloud-bench --outdir results` |
| AWS EC2 | AWS CLI v2, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` for temporary credentials | `./run-aws.sh --type c8a.xlarge --ssh-cidr YOUR_IP/32 --outdir results` |
| OVHcloud Public Cloud | `openstack` with your region's OpenStack environment variables | `./run-ovh.sh --flavor c3-8 --region DE1 --outdir results` |
| Scaleway | `scw`, `SCW_ACCESS_KEY`, `SCW_SECRET_KEY`, `SCW_DEFAULT_PROJECT_ID` and `SCW_DEFAULT_ORGANIZATION_ID` | `./run-scw.sh --type COMPUTE3-X4C-8G --zone fr-par-1 --outdir results` |
| DigitalOcean | `doctl` and `DIGITALOCEAN_ACCESS_TOKEN` | `./run-do.sh --size s-4vcpu-8gb-intel --region fra1 --outdir results` |

For AWS, replace `YOUR_IP/32` with your workstation's public IPv4 CIDR. The runner uses `eu-central-1`. The measured plans, locations and test dates are in the raw metadata. Use five fresh servers per plan at different times of day to repeat the sampling method.

## Check the scripts

The unit tests use local fixtures and mocked provider CLIs.

```sh
python3 -m unittest discover -v
```

## Licences

The scripts and tests are under the [MIT License](LICENSE). This includes the copies of `bench.sh` in the raw-results archive. The results in `data/` and the measurements in the raw-results archive are under [Creative Commons Attribution 4.0 International](LICENSE-DATA) (CC BY 4.0).

When you reuse the data, credit it as "Cloud CPU benchmark, November 2026, by CloudTally" and link to this repository.
