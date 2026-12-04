"""Publish the tested Petclinic JAR and deploy it on the existing ASG."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4


MANIFEST_PATH = "/etc/petclinic/release.json"
ACTIVE_REFRESH_STATES = {"Pending", "InProgress", "Baking", "Cancelling", "RollbackInProgress"}
RELEASE_BOOT_GATE = """\
install -d -m 0755 /etc/systemd/system/petclinic.service.d
printf '%s\\n' '[Unit]' "ConditionPathExists=$1" > /etc/systemd/system/petclinic.service.d/60-release.conf
systemctl daemon-reload
if [ ! -f "$1" ]; then
    systemctl stop petclinic.service
fi
"""


def aws(service, operation, extra=(), **payload):
    command = [
        "aws", "--no-cli-pager", "--region", os.environ["AWS_REGION"], "--output", "json",
        "--cli-connect-timeout", "12", "--cli-read-timeout", "25", service, operation, *extra,
    ]
    if payload:
        command.extend(["--cli-input-json", json.dumps(payload)])
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    if result.returncode:
        raise RuntimeError(f"{service} {operation}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def only(items, description):
    if len(items) != 1:
        raise RuntimeError(f"Expected one {description}, found {len(items)}")
    return items[0]


def release_destination():
    bucket = os.environ["RELEASE_BUCKET"].strip()
    prefix = os.environ["RELEASE_PREFIX"].strip().rstrip("/")
    if not bucket or not prefix or prefix.startswith("/"):
        raise RuntimeError("Set RELEASE_BUCKET and RELEASE_PREFIX to the Terraform release settings")
    return bucket, prefix


def publish(artifact, commit, manifest_path):
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not artifact.is_file():
        raise RuntimeError("The tested JAR and its full Git commit are required")
    bucket, prefix = release_destination()
    key = f"{prefix}/releases/{commit}-{uuid4().hex[:12]}/app.jar"
    with artifact.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    aws("s3api", "put-object", extra=("--body", str(artifact)), Bucket=bucket, Key=key,
        ExpectedBucketOwner=os.environ["AWS_ACCOUNT_ID"], IfNoneMatch="*",
        Metadata={"git-commit": commit, "sha256": digest})
    manifest_path.write_text(json.dumps({
        "bucket": bucket, "key": key, "sha256": digest, "commit": commit,
    }, indent=2) + "\n", encoding="utf-8")
    print(f"Published the tested JAR to s3://{bucket}/{key} (SHA-256 {digest})")


def load_release(manifest_path):
    release = json.loads(manifest_path.read_text(encoding="utf-8"))
    bucket, prefix = release_destination()
    path = re.escape(f"{prefix}/releases/{release['commit']}-") + r"[a-f0-9]{12}/app\.jar"
    if (release["bucket"] != bucket or not re.fullmatch(r"[a-f0-9]{40}", release["commit"])
            or not re.fullmatch(path, release["key"]) or not re.fullmatch(r"[a-f0-9]{64}", release["sha256"])):
        raise RuntimeError("The release manifest must refer to a published Petclinic JAR")
    return release


def read_asg(name):
    result = aws("autoscaling", "describe-auto-scaling-groups", AutoScalingGroupNames=[name])
    return only(result["AutoScalingGroups"], "Petclinic Auto Scaling group")


def preflight(name, alarm_name):
    if aws("sts", "get-caller-identity")["Account"] != os.environ["AWS_ACCOUNT_ID"]:
        raise RuntimeError("The Jenkins agent is authenticated to a different AWS account")
    group = read_asg(name)
    template = group.get("LaunchTemplate") or {}
    if not template.get("Version", "").isdigit():
        raise RuntimeError("The existing ASG must use a numbered launch template version for rollback")
    if group["HealthCheckType"] != "ELB":
        raise RuntimeError("Apply the Terraform ELB health check change to the existing ASG first")
    target = only(group["TargetGroupARNs"], "Petclinic target group")
    healthy = {
        item["Target"]["Id"]
        for item in aws("elbv2", "describe-target-health", TargetGroupArn=target)["TargetHealthDescriptions"]
        if item["TargetHealth"]["State"] == "healthy"
    }
    serving = {
        item["InstanceId"] for item in group["Instances"]
        if item["LifecycleState"] == "InService" and item["HealthStatus"] == "Healthy"
    }
    if not group["DesiredCapacity"] or len(healthy & serving) < group["DesiredCapacity"]:
        raise RuntimeError("The existing ASG does not have its desired number of healthy ALB targets")
    alarm = only(aws("cloudwatch", "describe-alarms", AlarmNames=[alarm_name])["MetricAlarms"],
                 "Petclinic release alarm")
    if (alarm["StateValue"] != "OK"
            or alarm["Namespace"] != "AWS/ApplicationELB"
            or alarm["MetricName"] != "HTTPCode_Target_5XX_Count"
            or {"Name": "TargetGroup", "Value": target.split(":")[-1]} not in alarm["Dimensions"]):
        raise RuntimeError(f"Release alarm {alarm_name} must be OK and monitor this target group's 5xx errors")
    refreshes = aws("autoscaling", "describe-instance-refreshes", extra=("--no-paginate",),
                    AutoScalingGroupName=name, MaxRecords=1)["InstanceRefreshes"]
    if any(refresh["Status"] in ACTIVE_REFRESH_STATES for refresh in refreshes):
        raise RuntimeError(f"An instance refresh is already active on {name}")
    return template


def release_user_data(base_user_data, release):
    try:
        header, payload = base64.b64decode(base_user_data, validate=True).decode("utf-8").split("\n", 1)
        if header != "#cloud-config":
            raise ValueError("Invalid cloud-config header")
        config = json.loads(payload)
        entry = only([item for item in config["write_files"] if item["path"] == MANIFEST_PATH],
                     "instance release manifest")
        boot_release = json.loads(entry["content"])
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("Apply the Terraform rolling-deployment launch template changes first") from error
    if ("artifact_key" not in boot_release or boot_release["bucket"] != release["bucket"]
            or boot_release["region"] != os.environ["AWS_REGION"]
            or not release["key"].startswith(boot_release["prefix"].rstrip("/") + "/releases/")):
        raise RuntimeError("The default launch template release bucket, prefix, or region does not match the build")
    boot_release.update(artifact_key=release["key"], artifact_sha256=release["sha256"])
    entry["content"] = json.dumps(boot_release, separators=(",", ":"))
    ready_path = f"/var/lib/petclinic/releases/{release['sha256']}"
    config.setdefault("bootcmd", []).append(["sh", "-ec", RELEASE_BOOT_GATE, "petclinic-release", ready_path])
    rendered = ("#cloud-config\n" + json.dumps(config, separators=(",", ":"))).encode("utf-8")
    if len(rendered) > 16_384:
        raise RuntimeError("The release launch template exceeds the EC2 user-data limit")
    return base64.b64encode(rendered).decode("ascii")


def wait_for_refresh(name, refresh_id, version, previous_version):
    last_report = None
    visibility_deadline = time.monotonic() + 60
    while True:
        result = aws("autoscaling", "describe-instance-refreshes", AutoScalingGroupName=name,
                     InstanceRefreshIds=[refresh_id])
        refreshes = result["InstanceRefreshes"]
        if not refreshes and last_report is None and time.monotonic() < visibility_deadline:
            time.sleep(15)
            continue
        refresh = only(refreshes, f"instance refresh {refresh_id}")
        status = refresh["Status"]
        report = (status, refresh.get("PercentageComplete"), refresh.get("StatusReason", ""))
        if report != last_report:
            print(f"Instance Refresh {refresh_id} | {status} | {report[1]}% | {report[2]}")
            last_report = report
        if status == "Successful":
            print(f"{name} finished rolling out launch template version {version}")
            return
        if status == "RollbackSuccessful":
            raise RuntimeError(f"AWS rolled back {name} to launch template version {previous_version}")
        if status not in ACTIVE_REFRESH_STATES:
            raise RuntimeError(f"Instance Refresh ended with {status}: {report[2]}")
        time.sleep(15)


def deploy(manifest_path):
    release = load_release(manifest_path)
    name = os.environ["BASE_ASG"]
    alarm_name = f"{name}-release-target-5xx"
    template = preflight(name, alarm_name)
    template_id = template["LaunchTemplateId"]
    previous = only(aws("ec2", "describe-launch-template-versions", LaunchTemplateId=template_id,
                        Versions=[template["Version"]])["LaunchTemplateVersions"], "rollback launch template version")
    previous_bootstrap = base64.b64decode(previous["LaunchTemplateData"].get("UserData", ""), validate=True)
    if b"/usr/local/lib/petclinic-bootstrap.sh" not in previous_bootstrap:
        raise RuntimeError(
            f"Launch template version {template['Version']} lacks the Petclinic bootstrap. "
            "Establish the known-good rollback baseline from infra/README.md before refreshing."
        )
    base = only(aws("ec2", "describe-launch-template-versions", LaunchTemplateId=template_id,
                    Versions=["$Default"])["LaunchTemplateVersions"], "Terraform default launch template version")
    user_data = release_user_data(base["LaunchTemplateData"].get("UserData", ""), release)
    version = str(aws("ec2", "create-launch-template-version", LaunchTemplateId=template_id,
                      SourceVersion=str(base["VersionNumber"]), ClientToken=uuid4().hex,
                      VersionDescription=f"Petclinic {release['commit']} {release['sha256'][:12]}",
                      LaunchTemplateData={"UserData": user_data})["LaunchTemplateVersion"]["VersionNumber"])
    result = aws("autoscaling", "start-instance-refresh", AutoScalingGroupName=name, Strategy="Rolling",
                 DesiredConfiguration={"LaunchTemplate": {"LaunchTemplateId": template_id, "Version": version}},
                 Preferences={
                     "MinHealthyPercentage": 100, "MaxHealthyPercentage": 100,
                     "InstanceWarmup": 180, "BakeTime": 300, "AutoRollback": True,
                     "AlarmSpecification": {"Alarms": [alarm_name]},
                 })
    refresh_id = result["InstanceRefreshId"]
    print(f"Started {refresh_id} on {name} from version {template['Version']} to {version}. "
          f"Rollback alarm: {alarm_name}")
    wait_for_refresh(name, refresh_id, version, template["Version"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    publishing = modes.add_parser("publish")
    publishing.add_argument("artifact", type=Path)
    publishing.add_argument("commit")
    publishing.add_argument("manifest", type=Path)
    deploying = modes.add_parser("deploy")
    deploying.add_argument("manifest", type=Path)
    args = parser.parse_args()
    if args.mode == "publish":
        publish(args.artifact, args.commit, args.manifest)
    else:
        deploy(args.manifest)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Petclinic release failed: {error}", file=sys.stderr)
        sys.exit(1)
