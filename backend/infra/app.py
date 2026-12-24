#!/usr/bin/env python3
import os

import aws_cdk as cdk

from stacks.careready_backend_stack import CareReadyBackendStack

app = cdk.App()

CareReadyBackendStack(
    app,
    "CareReadyBackendStack",
    env=cdk.Environment(region="ap-northeast-1"),
)

# Opt-in security report (cdk-nag AWS Solutions rules). Off by default so the
# blocking synth step is unchanged; CI runs it as a separate non-blocking step.
if os.environ.get("CDK_NAG") == "1":
    from cdk_nag import AwsSolutionsChecks

    cdk.Aspects.of(app).add(AwsSolutionsChecks(reports=True, verbose=True))

app.synth()
