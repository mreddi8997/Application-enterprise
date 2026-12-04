import base64
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = spec_from_file_location("rolling_update", Path(__file__).with_name("rolling-update.py"))
release_pipeline = module_from_spec(spec)
spec.loader.exec_module(release_pipeline)


class RollingUpdateTest(unittest.TestCase):
    def setUp(self):
        self.group = "petclinic_app_asg"
        self.alarm = f"{self.group}-release-target-5xx"
        self.target_group = "arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/petclinic/abc"
        environment = patch.dict(os.environ, {
            "AWS_ACCOUNT_ID": "123456789012", "AWS_REGION": "us-east-2",
            "BASE_ASG": self.group, "RELEASE_BUCKET": "petclinic-releases", "RELEASE_PREFIX": "petclinic/",
        })
        environment.start()
        self.addCleanup(environment.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.artifact = Path(directory.name) / "app.jar"
        self.artifact.write_bytes(b"the tested build")
        self.manifest = self.artifact.with_name("release.json")
        self.commit = "0" * 40
        self.calls = []
        self.alarm_state = "OK"
        self.previous_has_bootstrap = True
        self.refresh_statuses = iter([None, "Pending", "InProgress", "Baking", "Successful"])
        for patcher in (
            patch.object(release_pipeline, "aws", side_effect=self.aws),
            patch.object(release_pipeline.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def aws(self, service, operation, **payload):
        self.calls.append((service, operation, payload))
        match operation:
            case "put-object":
                return {}
            case "get-caller-identity":
                return {"Account": os.environ["AWS_ACCOUNT_ID"]}
            case "describe-auto-scaling-groups":
                return {"AutoScalingGroups": [{
                    "LaunchTemplate": {"LaunchTemplateId": "lt-test", "Version": "1"},
                    "HealthCheckType": "ELB", "TargetGroupARNs": [self.target_group], "DesiredCapacity": 1,
                    "Instances": [{"InstanceId": "i-test", "LifecycleState": "InService", "HealthStatus": "Healthy"}],
                }]}
            case "describe-target-health":
                return {"TargetHealthDescriptions": [
                    {"Target": {"Id": "i-test"}, "TargetHealth": {"State": "healthy"}},
                ]}
            case "describe-alarms":
                return {"MetricAlarms": [{
                    "StateValue": self.alarm_state, "Namespace": "AWS/ApplicationELB",
                    "MetricName": "HTTPCode_Target_5XX_Count", "Dimensions": [
                        {"Name": "TargetGroup", "Value": "targetgroup/petclinic/abc"},
                    ],
                }]}
            case "describe-instance-refreshes":
                if "InstanceRefreshIds" not in payload:
                    return {"InstanceRefreshes": []}
                status = next(self.refresh_statuses)
                return {"InstanceRefreshes": [{"Status": status, "PercentageComplete": 100}] if status else []}
            case "describe-launch-template-versions":
                if payload["Versions"] == ["1"]:
                    previous = b"/usr/local/lib/petclinic-bootstrap.sh" if self.previous_has_bootstrap else b""
                    return {"LaunchTemplateVersions": [{
                        "VersionNumber": 1, "LaunchTemplateData": {"UserData": base64.b64encode(previous).decode()},
                    }]}
                config = {"write_files": [{
                    "path": release_pipeline.MANIFEST_PATH,
                    "content": json.dumps({
                        "bucket": os.environ["RELEASE_BUCKET"], "prefix": "petclinic/", "region": "us-east-2",
                        "artifact_key": None, "artifact_sha256": None,
                    }),
                }], "runcmd": [["/usr/local/lib/petclinic-bootstrap.sh"]]}
                user_data = base64.b64encode(("#cloud-config\n" + json.dumps(config)).encode()).decode()
                return {"LaunchTemplateVersions": [{"VersionNumber": 2, "LaunchTemplateData": {"UserData": user_data}}]}
            case "create-launch-template-version":
                return {"LaunchTemplateVersion": {"VersionNumber": 3}}
            case "start-instance-refresh":
                return {"InstanceRefreshId": "test-refresh"}
            case _:
                self.fail(f"Unexpected AWS operation {service} {operation}")

    def payload(self, operation):
        return next(payload for _, name, payload in self.calls if name == operation)

    def test_refresh_uses_the_published_build_and_aws_rollback(self):
        release_pipeline.publish(self.artifact, self.commit, self.manifest)
        self.artifact.unlink()
        release_pipeline.deploy(self.manifest)

        digest = hashlib.sha256(b"the tested build").hexdigest()
        release = json.loads(self.manifest.read_text())
        published = self.payload("put-object")
        self.assertEqual(published["IfNoneMatch"], "*")
        self.assertEqual(published["Key"], release["key"])
        self.assertEqual(published["Metadata"]["sha256"], digest)
        self.assertEqual([payload["Versions"] for _, operation, payload in self.calls
                          if operation == "describe-launch-template-versions"], [["1"], ["$Default"]])
        request = self.payload("create-launch-template-version")
        self.assertEqual(request["SourceVersion"], "2")
        data = base64.b64decode(request["LaunchTemplateData"]["UserData"]).decode().split("\n", 1)[1]
        config = json.loads(data)
        manifest = json.loads(config["write_files"][0]["content"])
        self.assertEqual(manifest["artifact_key"], release["key"])
        self.assertEqual(manifest["artifact_sha256"], digest)
        self.assertEqual(config["bootcmd"][0][-1], f"/var/lib/petclinic/releases/{digest}")

        request = self.payload("start-instance-refresh")
        self.assertEqual(request["AutoScalingGroupName"], self.group)
        self.assertEqual(request["DesiredConfiguration"], {"LaunchTemplate": {"LaunchTemplateId": "lt-test", "Version": "3"}})
        self.assertTrue(request["Preferences"]["AutoRollback"])
        self.assertEqual(request["Preferences"]["AlarmSpecification"]["Alarms"], [self.alarm])
        self.assertEqual(request["Preferences"]["MinHealthyPercentage"], 100)
        self.assertEqual(request["Preferences"]["MaxHealthyPercentage"], 100)
        self.assertEqual(request["Preferences"]["BakeTime"], 300)

    def test_active_alarm_blocks_release_before_creating_version(self):
        release_pipeline.publish(self.artifact, self.commit, self.manifest)
        self.alarm_state = "ALARM"
        with self.assertRaisesRegex(RuntimeError, "must be OK"):
            release_pipeline.deploy(self.manifest)
        self.assertNotIn("create-launch-template-version", [name for _, name, _ in self.calls])
        self.assertNotIn("start-instance-refresh", [name for _, name, _ in self.calls])

    def test_rollback_keeps_the_previous_version_and_fails_the_job(self):
        release_pipeline.publish(self.artifact, self.commit, self.manifest)
        self.refresh_statuses = iter(["InProgress", "RollbackInProgress", "RollbackSuccessful"])
        with self.assertRaisesRegex(RuntimeError, "rolled back .* version 1"):
            release_pipeline.deploy(self.manifest)

    def test_legacy_rollback_template_blocks_refresh(self):
        release_pipeline.publish(self.artifact, self.commit, self.manifest)
        self.previous_has_bootstrap = False
        with self.assertRaisesRegex(RuntimeError, "lacks the Petclinic bootstrap"):
            release_pipeline.deploy(self.manifest)
        self.assertNotIn("start-instance-refresh", [name for _, name, _ in self.calls])
