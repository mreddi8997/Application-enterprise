"""Deploy a Petclinic JAR through the existing ALB release rule."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


HEALTH_TIMEOUT = 720
CANARY_SECONDS = 600
METRIC_DELAY_SECONDS = 120
CHECK_INTERVAL = 15
RELEASE_NAME = re.compile(r"petclinic-rel-[0-9a-f]{12}")
MANAGED_TAG = {"Key": "PetclinicManagedRelease", "Value": "jenkins"}


def aws(service, operation, extra=(), **payload):
    command = ["aws", "--no-cli-pager", "--region", os.environ["AWS_REGION"], "--output", "json",
               "--cli-connect-timeout", "12", "--cli-read-timeout", "25", service, operation, *extra]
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


def read_rule(rule_arn):
    rule = only(aws("elbv2", "describe-rules", RuleArns=[rule_arn])["Rules"], "release rule")
    condition = only(rule["Conditions"], "release rule condition")
    if (rule["IsDefault"] or condition["Field"] != "path-pattern"
            or condition.get("PathPatternConfig", {}).get("Values", condition.get("Values")) != ["/*"]):
        raise RuntimeError("The release rule must match /* before deployment")
    action = only(rule["Actions"], "release rule action")
    if action["Type"] != "forward":
        raise RuntimeError("The release rule must have one forward action")
    return action


def weights(action):
    if "ForwardConfig" not in action:
        return {action["TargetGroupArn"]: 100}
    return {target["TargetGroupArn"]: target.get("Weight", 1)
            for target in action["ForwardConfig"]["TargetGroups"]}


def route(rule_arn, groups):
    action = {
        "Type": "forward",
        "ForwardConfig": {
            "TargetGroups": [{"TargetGroupArn": arn, "Weight": weight} for arn, weight in groups.items()],
            "TargetGroupStickinessConfig": {"Enabled": False},
        },
    }
    aws("elbv2", "modify-rule", RuleArn=rule_arn, Actions=[action])
    if weights(read_rule(rule_arn)) != groups:
        raise RuntimeError("The ALB release rule did not report the requested weights")


def target_health(target_arn):
    return {item["Target"]["Id"]: item["TargetHealth"]["State"]
            for item in aws("elbv2", "describe-target-health", TargetGroupArn=target_arn)["TargetHealthDescriptions"]}


def asg(name):
    groups = aws("autoscaling", "describe-auto-scaling-groups", AutoScalingGroupNames=[name])["AutoScalingGroups"]
    return groups[0] if groups else None


def green_is_healthy(name, target_arn, expected):
    group = asg(name)
    if not group:
        return False
    targets = target_health(target_arn)
    instances = group["Instances"]
    return len(instances) >= expected and all(
        instance["LifecycleState"] == "InService"
        and instance["HealthStatus"] == "Healthy"
        and targets.get(instance["InstanceId"]) == "healthy"
        for instance in instances
    )


def smoke(url):
    # New connections with no target-group cookies exercise normal ALB routing.
    for _ in range(4):
        request = Request(url, headers={"User-Agent": "Petclinic-Jenkins-Canary/1.0", "Connection": "close"})
        with urlopen(request, timeout=10) as response:
            if response.status != 200:
                raise RuntimeError(f"Smoke probe returned HTTP {response.status}")
            response.read(512)


def metrics(lb_arn, target_arn, start, end):
    dimensions = [
        {"Name": "LoadBalancer", "Value": lb_arn.split(":loadbalancer/", 1)[1]},
        {"Name": "TargetGroup", "Value": target_arn.split(":", 5)[5]},
    ]
    names = {
        "success": "HTTPCode_Target_2XX_Count",
        "server_errors": "HTTPCode_Target_5XX_Count",
        "connection_errors": "TargetConnectionErrorCount",
    }
    queries = [
        {"Id": key, "MetricStat": {
            "Metric": {"Namespace": "AWS/ApplicationELB", "MetricName": name, "Dimensions": dimensions},
            "Period": 60, "Stat": "Sum",
        }, "ReturnData": True} for key, name in names.items()
    ]
    result = aws("cloudwatch", "get-metric-data", MetricDataQueries=queries,
                 StartTime=start.isoformat(), EndTime=end.isoformat(), ScanBy="TimestampAscending")
    totals = {}
    for entry in result["MetricDataResults"]:
        if entry["StatusCode"] != "Complete":
            raise RuntimeError(f"Incomplete CloudWatch result for {entry['Id']}")
        totals[entry["Id"]] = sum(entry.get("Values", []))
    if set(totals) != set(names):
        raise RuntimeError("CloudWatch did not return all canary metric queries")
    if totals["server_errors"] or totals["connection_errors"]:
        raise RuntimeError(f"Green reported canary errors: {totals}")
    return totals["success"]


def monitor_canary(name, target_arn, capacity, lb_arn, url):
    start = datetime.now(timezone.utc)
    end = start + timedelta(seconds=CANARY_SECONDS)
    deadline = time.monotonic() + CANARY_SECONDS + METRIC_DELAY_SECONDS
    print("Monitoring green at 10% for ten minutes, then allowing time for CloudWatch delivery")
    while True:
        if not green_is_healthy(name, target_arn, capacity):
            raise RuntimeError("A green target became unhealthy during the canary")
        smoke(url)
        successful = metrics(lb_arn, target_arn, start, min(datetime.now(timezone.utc), end))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(CHECK_INTERVAL, remaining))
    if not successful:
        raise RuntimeError("CloudWatch recorded zero green HTTP 2xx responses")
    print(f"Green recorded {int(successful)} HTTP 2xx responses during the ten-minute canary")


def cleanup(name, target_arn):
    if not RELEASE_NAME.fullmatch(name):
        return
    tg_tags = only(aws("elbv2", "describe-tags", ResourceArns=[target_arn])["TagDescriptions"], "target group tag set")
    if MANAGED_TAG not in tg_tags["Tags"]:
        raise RuntimeError(f"Refusing to delete unowned target group {target_arn}")
    group = asg(name)
    if group:
        tags = {tag["Key"]: tag["Value"] for tag in group["Tags"]}
        if (tags.get(MANAGED_TAG["Key"]) != MANAGED_TAG["Value"]
                or tags.get("PetclinicReleaseGroup") != name
                or set(group["TargetGroupARNs"]) != {target_arn}):
            raise RuntimeError(f"Refusing to delete unexpected Auto Scaling group {name}")
        aws("autoscaling", "delete-auto-scaling-group", AutoScalingGroupName=name, ForceDelete=True)
        deadline = time.monotonic() + 240
        while asg(name):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out deleting retired group {name}")
            time.sleep(10)
    for _ in range(18):
        group = only(aws("elbv2", "describe-target-groups", TargetGroupArns=[target_arn])["TargetGroups"],
                     "retired target group")
        if not group.get("LoadBalancerArns"):
            aws("elbv2", "delete-target-group", TargetGroupArn=target_arn)
            return
        time.sleep(5)
    raise RuntimeError(f"Retired target group {target_arn} is still attached")


def prepare():
    account = os.environ["AWS_ACCOUNT_ID"]
    region = os.environ["AWS_REGION"]
    if aws("sts", "get-caller-identity")["Account"] != account:
        raise RuntimeError(f"The Jenkins agent must authenticate to AWS account {account}")
    rule_arn = os.environ["RELEASE_RULE_ARN"].strip()
    if not rule_arn.startswith(f"arn:aws:elasticloadbalancing:{region}:{account}:listener-rule/app/petclinic-alb/"):
        raise RuntimeError("Set RELEASE_RULE_ARN to the petclinic_release_rule_arn Terraform output")
    original = read_rule(rule_arn)
    previous = weights(original)
    blue = [arn for arn, weight in previous.items() if weight > 0]
    if len(blue) != 1 or len(previous) > 2:
        raise RuntimeError("Finish or roll back the existing traffic split before starting a new release")
    if "healthy" not in target_health(blue[0]).values():
        raise RuntimeError("The active blue target group has no healthy targets")

    listener_arn = rule_arn.rsplit("/", 1)[0].replace(":listener-rule/", ":listener/", 1)
    listener = only(aws("elbv2", "describe-listeners", ListenerArns=[listener_arn])["Listeners"], "release listener")
    lb_arn = listener["LoadBalancerArn"]
    lb = only(aws("elbv2", "describe-load-balancers", LoadBalancerArns=[lb_arn])["LoadBalancers"], "Petclinic ALB")
    public_url = os.environ.get("PUBLIC_URL", "").strip()
    if not public_url and listener["Protocol"] == "HTTP":
        public_url = f"http://{lb['DNSName']}:{listener['Port']}"
    parsed = urlsplit(public_url)
    if (not parsed.hostname or parsed.scheme != listener["Protocol"].lower()
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.username or parsed.password
            or (parsed.port or (443 if parsed.scheme == "https" else 80)) != listener["Port"]):
        raise RuntimeError("PUBLIC_URL must be the base URL for the active Petclinic listener")
    url = public_url.rstrip("/") + "/vets.html"
    smoke(url)

    baseline = asg(os.environ["BASE_ASG"])
    if not baseline or baseline["DesiredCapacity"] < 1:
        raise RuntimeError("The Terraform baseline Auto Scaling group must have running capacity")
    template = {key: baseline["LaunchTemplate"][key] for key in ("LaunchTemplateId", "Version")}
    version = only(aws("ec2", "describe-launch-template-versions", LaunchTemplateId=template["LaunchTemplateId"],
                       Versions=[template["Version"]])["LaunchTemplateVersions"], "launch template version")
    template["Version"] = str(version["VersionNumber"])
    data = version["LaunchTemplateData"]
    if (data.get("MetadataOptions", {}).get("InstanceMetadataTags") != "enabled"
            or b"/usr/local/lib/petclinic-bootstrap.sh" not in base64.b64decode(data.get("UserData", ""))):
        raise RuntimeError("Apply the Terraform launch template update before deploying a release")
    return rule_arn, original, blue[0], lb_arn, url, baseline, template


def deploy(artifact, commit):
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not artifact.is_file():
        raise RuntimeError("The built JAR and its Git commit are required")
    rule_arn, original, blue, lb_arn, url, baseline, template = prepare()
    previous = weights(original)
    name = "petclinic-rel-" + uuid4().hex[:12]
    bucket = os.environ["RELEASE_BUCKET"].strip()
    prefix = os.environ["RELEASE_PREFIX"].strip().rstrip("/")
    if not bucket or not prefix or prefix.startswith("/"):
        raise RuntimeError("Set RELEASE_BUCKET and RELEASE_PREFIX to the Terraform release artifact settings")
    key = f"{prefix}/releases/{commit}-{name}/app.jar"
    with artifact.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    aws("s3api", "put-object", extra=("--body", str(artifact)), Bucket=bucket, Key=key,
        IfNoneMatch="*", Metadata={"git-commit": commit, "sha256": digest})
    print(f"Uploaded immutable artifact s3://{bucket}/{key}")

    source = only(aws("elbv2", "describe-target-groups", TargetGroupArns=[blue])["TargetGroups"], "blue target group")
    fields = ("Port", "Protocol", "ProtocolVersion", "VpcId", "TargetType", "HealthCheckProtocol",
              "HealthCheckPort", "HealthCheckPath", "HealthCheckIntervalSeconds", "HealthCheckTimeoutSeconds",
              "HealthyThresholdCount", "UnhealthyThresholdCount", "Matcher")
    settings = {field: source[field] for field in fields if field in source}
    candidate = only(aws("elbv2", "create-target-group", Name=name, Tags=[MANAGED_TAG], **settings)["TargetGroups"],
                     "green target group")["TargetGroupArn"]
    capacity = baseline["DesiredCapacity"]
    warmup = {blue: 100, candidate: 0}
    canary = {blue: 90, candidate: 10}
    promoted = {blue: 0, candidate: 100}

    try:
        tags = {
            MANAGED_TAG["Key"]: MANAGED_TAG["Value"], "Name": name, "PetclinicReleaseGroup": name,
            "PetclinicReleaseKey": key, "PetclinicReleaseSha256": digest,
        }
        if any(len(value) > 256 for value in tags.values()):
            raise RuntimeError("A release tag exceeds the EC2 tag value limit")
        if weights(read_rule(rule_arn)) != previous:
            raise RuntimeError("The release rule changed while preparing green")
        aws("autoscaling", "create-auto-scaling-group", AutoScalingGroupName=name, LaunchTemplate=template,
            MinSize=baseline["MinSize"], MaxSize=baseline["MaxSize"], DesiredCapacity=capacity,
            VPCZoneIdentifier=baseline["VPCZoneIdentifier"], TargetGroupARNs=[candidate],
            HealthCheckType="ELB", HealthCheckGracePeriod=max(300, baseline["HealthCheckGracePeriod"]),
            LifecycleHookSpecificationList=[{
                "LifecycleHookName": "petclinic-release-ready",
                "LifecycleTransition": "autoscaling:EC2_INSTANCE_LAUNCHING",
                "HeartbeatTimeout": 600, "DefaultResult": "ABANDON",
            }],
            Tags=[{"Key": key, "Value": value, "PropagateAtLaunch": True} for key, value in tags.items()])
        route(rule_arn, warmup)
        print(f"Waiting for {capacity} green target(s) to become healthy in {name} at 0%")
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while not green_is_healthy(name, candidate, capacity):
            if time.monotonic() >= deadline:
                raise RuntimeError("Green did not become healthy before the deployment deadline")
            time.sleep(CHECK_INTERVAL)
        route(rule_arn, canary)
        monitor_canary(name, candidate, capacity, lb_arn, url)
        if weights(read_rule(rule_arn)) != canary:
            raise RuntimeError("The release rule changed during the canary")
        route(rule_arn, promoted)
        smoke(url)
    except BaseException:
        try:
            current = weights(read_rule(rule_arn))
            if current in (warmup, canary, promoted):
                aws("elbv2", "modify-rule", RuleArn=rule_arn, Actions=[original])
                if weights(read_rule(rule_arn)) != previous:
                    raise RuntimeError("Could not verify the previous ALB weights")
                print("Restored the previous ALB routing")
            elif current != previous:
                raise RuntimeError("The release rule changed externally; leaving green for investigation")
            cleanup(name, candidate)
        except Exception as recovery_error:
            print(f"Recovery needs attention: {recovery_error}", file=sys.stderr)
        raise

    print(f"Promoted {name} to 100%. Previous target group retained at 0%: {blue}")
    for retired in previous.keys() - {blue}:
        retired_name = retired.split(":targetgroup/", 1)[1].split("/", 1)[0]
        if RELEASE_NAME.fullmatch(retired_name):
            try:
                cleanup(retired_name, retired)
            except RuntimeError as error:
                print(f"Retired release cleanup needs attention: {error}", file=sys.stderr)


def interrupt(_signum, _frame):
    raise RuntimeError("Deployment interrupted")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    try:
        if len(sys.argv) != 3:
            raise RuntimeError("Usage: blue-green.py <built-jar> <git-commit>")
        deploy(Path(sys.argv[1]), sys.argv[2])
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Petclinic deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
