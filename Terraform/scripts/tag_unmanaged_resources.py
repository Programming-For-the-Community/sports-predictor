"""Tags this project's resources that Terraform can't: CloudWatch dashboards
(no tags argument in the hashicorp/aws 5.x provider), the log groups AWS
creates itself, and the Terraform state bucket. Run from
.github/workflows/tf_install.yml after `terraform apply`.

A resource that can't be tagged prints a warning; it never fails the deploy.

Usage: python3 tag_unmanaged_resources.py <project> <region> <state-bucket> <tag=value> [<tag=value> ...]
"""
import json
import subprocess
import sys

# (log group name prefix, Component)
LOG_GROUP_PREFIXES = [
    ("/aws/bedrock-agentcore/runtimes/{project_underscored}_assistant_", "assistant"),
    ("/aws/ecs/containerinsights/{project}-", "observability"),
]


def _aws(*args: str) -> str:
    return subprocess.run(["aws", *args], check=True, capture_output=True, text=True).stdout


def _listed(key: str, *args: str) -> list[dict]:
    """The rows under `key`; empty (with a warning) if the listing fails."""
    try:
        return json.loads(_aws(*args, "--output", "json"))[key]
    except subprocess.CalledProcessError as exc:
        print(f"::warning::Could not list {key} to tag: {exc.stderr.strip()}")
        return []


def _tag(label: str, *args: str) -> None:
    try:
        _aws(*args)
        print(f"Tagged {label}")
    except subprocess.CalledProcessError as exc:
        print(f"::warning::Could not tag {label}: {exc.stderr.strip()}")


def tag_dashboards(project: str, region: str, tags: dict[str, str]) -> None:
    pairs = [f"Key={k},Value={v}" for k, v in {**tags, "Component": "observability"}.items()]
    for dashboard in _listed(
        "DashboardEntries", "cloudwatch", "list-dashboards", "--dashboard-name-prefix", f"{project}-", "--region", region,
    ):
        _tag(
            f"dashboard {dashboard['DashboardName']}",
            "cloudwatch", "tag-resource", "--resource-arn", dashboard["DashboardArn"], "--region", region, "--tags", *pairs,
        )


def tag_log_groups(project: str, region: str, tags: dict[str, str]) -> None:
    for template, component in LOG_GROUP_PREFIXES:
        prefix = template.format(project=project, project_underscored=project.replace("-", "_"))
        for group in _listed(
            "logGroups", "logs", "describe-log-groups", "--log-group-name-prefix", prefix, "--region", region,
        ):
            _tag(
                f"log group {group['logGroupName']}",
                "logs", "tag-resource", "--resource-arn", group["arn"].removesuffix(":*"), "--region", region,
                "--tags", json.dumps({**tags, "Component": component}),
            )


def tag_state_bucket(bucket: str, tags: dict[str, str]) -> None:
    tag_set = [{"Key": k, "Value": v} for k, v in {**tags, "Component": "storage"}.items()]
    _tag(f"bucket {bucket}", "s3api", "put-bucket-tagging", "--bucket", bucket, "--tagging", json.dumps({"TagSet": tag_set}))


def main() -> None:
    project, region, state_bucket, *tag_args = sys.argv[1:]
    tags = {**dict(arg.split("=", 1) for arg in tag_args), "Sport": "shared"}
    tag_dashboards(project, region, tags)
    tag_log_groups(project, region, tags)
    tag_state_bucket(state_bucket, tags)


if __name__ == "__main__":
    main()
