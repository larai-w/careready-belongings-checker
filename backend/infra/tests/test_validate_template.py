"""Offline regression tests for the synthesized-template validator."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


VALIDATOR = Path(__file__).resolve().parents[1] / "validate_template.py"


def resource(kind, **props):
    return {"Type": f"AWS::{kind}", "Properties": props}


def alarm(name, target):
    return resource(
        "CloudWatch::Alarm",
        AlarmName=f"CareReady-{name}-Errors",
        Namespace="AWS/Lambda",
        MetricName="Errors",
        Threshold=1,
        TreatMissingData="notBreaching",
        AlarmActions=[{"Ref": "Topic"}],
        Dimensions=[{"Name": "FunctionName", "Value": target}],
    )


def resources():
    # Logical IDs deliberately do not encode the physical function names.
    return {
        "WorkerA": resource("Lambda::Function", FunctionName="careready-api"),
        "WorkerB": resource("Lambda::Function", FunctionName="careready-push-sender"),
        "Version": {
            **resource("Lambda::Version", FunctionName={"Ref": "WorkerA"}),
            "DeletionPolicy": "Retain",
            "UpdateReplacePolicy": "Retain",
        },
        "Alias": resource(
            "Lambda::Alias",
            Name="prod",
            FunctionName={"Ref": "WorkerA"},
            FunctionVersion={"Fn::GetAtt": ["Version", "Version"]},
        ),
        "Route": resource("ApiGatewayV2::Integration", IntegrationUri={"Ref": "Alias"}),
        "Topic": resource("SNS::Topic"),
        "ApiAlarm": alarm("ApiLambda", {"Ref": "WorkerA"}),
        "PushAlarm": alarm("PushSender", {"Ref": "WorkerB"}),
    }


class AlarmTargets(unittest.TestCase):
    def setUp(self):
        self.items = resources()
        self.api = self.items["ApiAlarm"]["Properties"]
        self.push = self.items["PushAlarm"]["Properties"]

    def check(self, error=None):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "template.json"
            path.write_text(json.dumps({"Resources": self.items}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(VALIDATOR), str(path)],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0 if error is None else 1, result)
        if error is not None:
            self.assertIn("CDK security contract failed:", result.stderr)
            self.assertIn(error, result.stderr)

    def test_matching_references(self):
        self.check()

    def test_matching_names(self):
        self.api["Dimensions"][0]["Value"] = "careready-api"
        self.push["Dimensions"][0]["Value"] = "careready-push-sender"
        self.check()

    def test_swapped_references(self):
        self.api["Dimensions"], self.push["Dimensions"] = (
            self.push["Dimensions"], self.api["Dimensions"]
        )
        self.check("CareReady-ApiLambda-Errors")

    def test_both_point_to_api(self):
        self.push["Dimensions"][0]["Value"] = {"Ref": "WorkerA"}
        self.check("CareReady-PushSender-Errors")

    def test_both_point_to_sender(self):
        self.api["Dimensions"][0]["Value"] = {"Ref": "WorkerB"}
        self.check("CareReady-ApiLambda-Errors")

    def test_wrong_literal(self):
        self.push["Dimensions"][0]["Value"] = "careready-api"
        self.check("CareReady-PushSender-Errors")

    def test_unresolved_or_indirect_target(self):
        for target in ("WorkerA", {"Ref": "Unknown"}, {"Ref": "Alias"},
                       {"Fn::Join": ["", [{"Ref": "WorkerA"}, "-other"]]}):
            with self.subTest(target=target):
                self.api["Dimensions"][0]["Value"] = target
                self.check("CareReady-ApiLambda-Errors")

    def test_missing_dimensions(self):
        del self.push["Dimensions"]
        self.check("CareReady-PushSender-Errors")

    def test_ambiguous_dimensions(self):
        self.push["Dimensions"].extend(self.api["Dimensions"])
        self.check("CareReady-PushSender-Errors")

    def test_wrong_dimension_name(self):
        self.api["Dimensions"][0]["Name"] = "Resource"
        self.check("CareReady-ApiLambda-Errors")

    def test_wrong_namespace(self):
        self.api["Namespace"] = "Example/Other"
        self.check("CareReady-ApiLambda-Errors")

    def test_unknown_function(self):
        del self.items["WorkerB"]
        self.check("careready-push-sender")

    def test_duplicate_function_name(self):
        self.items["Twin"] = self.items["WorkerB"]
        self.check("careready-push-sender")

    def test_duplicate_alarm_name(self):
        self.items["Twin"] = self.items["PushAlarm"]
        self.check("CareReady-PushSender-Errors")

    def test_existing_threshold_rule(self):
        self.push["Threshold"] = 2
        self.check("threshold")

    def test_existing_alias_rule(self):
        self.items["Route"]["Properties"]["IntegrationUri"] = {"Ref": "WorkerA"}
        self.check("prod alias")
