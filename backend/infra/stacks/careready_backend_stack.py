import os

from aws_cdk import (
    BundlingOptions,
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_apigatewayv2_authorizers as apigwv2_auth
from aws_cdk import aws_apigatewayv2_integrations as apigwv2_int
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_wafv2 as wafv2
from constructs import Construct

# Lambda ソースへの相対パス
_SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "src")
_PUSH_SENDER_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "push_sender")


class CareReadyBackendStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # --- DynamoDB シングルテーブル ---
        table = dynamodb.Table(
            self,
            "MainTable",
            table_name="careready-main",
            partition_key=dynamodb.Attribute(
                name="PK", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="SK", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            # OPS-04(PGB 2026-08-12 承認): 本番の介護記録データ。
            # RPO ≤ 5分 を満たすため PITR、誤削除を防ぐため削除保護を有効にする。
            # 方針は veai-private の governance/backup-recovery-runbook.md §0.1。
            point_in_time_recovery=True,
            deletion_protection=True,
        )
        # GSI1: shareCode 解決用(PK=CODE#<shareCode>)
        table.add_global_secondary_index(
            index_name="GSI1",
            partition_key=dynamodb.Attribute(
                name="GSI1PK", type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # --- Cognito(施設スタッフ用)---
        user_pool = cognito.UserPool(
            self,
            "FacilityUserPool",
            user_pool_name="careready-facility",
            self_sign_up_enabled=False,  # 管理者がユーザー作成
            sign_in_aliases=cognito.SignInAliases(email=True),
            auto_verify=cognito.AutoVerifiedAttrs(email=True),
            standard_attributes=cognito.StandardAttributes(
                email=cognito.StandardAttribute(required=True, mutable=True),
            ),
            custom_attributes={
                "facilityId": cognito.StringAttribute(mutable=True),
            },
            # S2: パスワードポリシー強化(最低12文字・記号必須)
            password_policy=cognito.PasswordPolicy(
                min_length=12,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
                temp_password_validity=Duration.days(3),
            ),
            # S2: MFA — TOTP(app-based)を任意設定。施設スタッフの認証情報漏洩
            # 時の被害を限定する。SMSはコスト/信頼性から不使用。
            mfa=cognito.Mfa.OPTIONAL,
            mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True),
            removal_policy=RemovalPolicy.RETAIN,
        )
        user_pool_client = user_pool.add_client(
            "FacilityUserPoolClient",
            user_pool_client_name="careready-facility-web",
            auth_flows=cognito.AuthFlow(
                user_password=True,
                user_srp=True,
            ),
            access_token_validity=Duration.hours(1),
            id_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.days(30),
        )

        ocr_provider = os.environ.get("OCR_PROVIDER", "openai").lower()
        openai_secret_name = os.environ.get(
            "OPENAI_API_KEY_SECRET_NAME", "careready/openai-api-key"
        )
        openai_secret = secretsmanager.Secret.from_secret_name_v2(
            self,
            "OpenAiApiKeySecret",
            openai_secret_name,
        )

        # --- Lambda(単一関数+内部ルーター、boto3のみ=バンドル不要)---
        fn = lambda_.Function(
            self,
            "ApiFunction",
            function_name="careready-api",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(_SRC_DIR),
            timeout=Duration.seconds(20),
            memory_size=256,
            environment={
                "TABLE_NAME": table.table_name,
                "GSI1_NAME": "GSI1",
                "OCR_PROVIDER": ocr_provider,
                "OCR_MAX_BYTES": str(4 * 1024 * 1024),
                "OCR_DAILY_LIMIT": os.environ.get("OCR_DAILY_LIMIT", "20"),
                "OPENAI_OCR_MODEL": os.environ.get("OPENAI_OCR_MODEL", "gpt-5.6-luna"),
                "OPENAI_API_KEY_SECRET_ID": openai_secret_name,
                "TEXTRACT_REGION": os.environ.get("TEXTRACT_REGION", "us-east-1"),
            },
        )
        table.grant_read_write_data(fn)
        openai_secret.grant_read(fn)
        if ocr_provider == "textract":
            fn.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["textract:DetectDocumentText"],
                    resources=["*"],
                )
            )

        # --- フィードバック通知(SNS: 届いた声をメールに) ---
        feedback_topic = sns.Topic(
            self, "FeedbackTopic", topic_name="careready-feedback"
        )
        feedback_topic.grant_publish(fn)
        fn.add_environment("FEEDBACK_TOPIC_ARN", feedback_topic.topic_arn)
        CfnOutput(self, "FeedbackTopicArn", value=feedback_topic.topic_arn)

        # API Gateway は $LATEST ではなく固定バージョンを指す prod Alias を呼ぶ。
        # 旧バージョンを保持し、障害時に Alias の付け替えで復旧できるようにする。
        api_version = fn.current_version
        api_version.apply_removal_policy(RemovalPolicy.RETAIN)
        api_alias = lambda_.Alias(
            self,
            "ApiProdAlias",
            alias_name="prod",
            version=api_version,
        )

        # --- 予定リマインドの送信(毎日・Web Push) ---
        vapid_secret = secretsmanager.Secret.from_secret_name_v2(
            self, "VapidPrivateKey", "careready/vapid-private-key"
        )
        push_sender = lambda_.Function(
            self,
            "PushSender",
            function_name="careready-push-sender",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="sender.handler",
            code=lambda_.Code.from_asset(
                _PUSH_SENDER_DIR,
                bundling=BundlingOptions(
                    image=lambda_.Runtime.PYTHON_3_12.bundling_image,
                    command=[
                        "bash",
                        "-c",
                        "pip install -r requirements.txt -t /asset-output && cp -au . /asset-output",
                    ],
                ),
            ),
            timeout=Duration.seconds(120),
            memory_size=256,
            environment={
                "TABLE_NAME": table.table_name,
                "VAPID_SECRET_NAME": "careready/vapid-private-key",
                "VAPID_SUBJECT": "mailto:info@veai.jp",
            },
        )
        table.grant_read_write_data(push_sender)
        vapid_secret.grant_read(push_sender)
        # 毎日 JST 09:00 (UTC 00:00) に確認プッシュを送る
        events.Rule(
            self,
            "PushDailyRule",
            schedule=events.Schedule.cron(hour="0", minute="0"),
            targets=[targets.LambdaFunction(push_sender)],
        )

        alarm_action = cloudwatch_actions.SnsAction(feedback_topic)
        api_error_alarm = cloudwatch.Alarm(
            self,
            "ApiErrorAlarm",
            alarm_name="CareReady-ApiLambda-Errors",
            alarm_description="CareReady API Lambda returned one or more errors.",
            metric=fn.metric_errors(
                period=Duration.minutes(5),
                statistic="Sum",
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=(
                cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
            ),
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        api_error_alarm.add_alarm_action(alarm_action)

        push_error_alarm = cloudwatch.Alarm(
            self,
            "PushSenderErrorAlarm",
            alarm_name="CareReady-PushSender-Errors",
            alarm_description="CareReady scheduled push Lambda returned an error.",
            metric=push_sender.metric_errors(
                period=Duration.minutes(5),
                statistic="Sum",
            ),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=(
                cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
            ),
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        push_error_alarm.add_alarm_action(alarm_action)

        # --- API Gateway (HTTP API) ---
        cors = apigwv2.CorsPreflightOptions(
            allow_origins=["https://veai.jp", "http://localhost:8000"],
            allow_methods=[apigwv2.CorsHttpMethod.ANY],
            allow_headers=["content-type", "authorization"],
            max_age=Duration.hours(1),
        )
        http_api = apigwv2.HttpApi(
            self,
            "HttpApi",
            api_name="careready-api",
            cors_preflight=cors,
        )

        # --- API Gateway スロットリング(無料の DoS 対策) ---
        # WAF 保留中はここで IP 無差別の大量リクエストを抑制する。
        # 10 rps / burst 20 は現行トラフィックのピーク想定に対して十分な余裕。
        # L2 HttpStage には throttle プロパティがないため、L1 CfnStage の
        # default_route_settings に RouteSettingsProperty で設定する。
        if http_api.default_stage:
            cfn_stage = http_api.default_stage.node.default_child
            cfn_stage.default_route_settings = (
                apigwv2.CfnStage.RouteSettingsProperty(
                    throttling_rate_limit=10.0,
                    throttling_burst_limit=20,
                )
            )

            # cdk-nag APIG1: アクセスログ。プライバシーのため IP・利用者 ID・本文は
            # 記録しない(経路・状態・時間だけ)。保持は 30 日。
            request_log_group = logs.LogGroup(
                self,
                "RequestLogGroup",
                retention=logs.RetentionDays.ONE_MONTH,
            )
            cfn_stage.access_log_settings = apigwv2.CfnStage.AccessLogSettingsProperty(
                destination_arn=request_log_group.log_group_arn,
                format=(
                    '{"requestId":"$context.requestId",'
                    '"requestTime":"$context.requestTime",'
                    '"httpMethod":"$context.httpMethod",'
                    '"routeKey":"$context.routeKey",'
                    '"status":"$context.status",'
                    '"responseLength":"$context.responseLength",'
                    '"integrationLatency":"$context.integrationLatency"}'
                ),
            )

        # --- S1: WAF(Web ACL)— レートリミット + AWSマネージドルール ---
        # コスト判断(2026-08-17): パイロット前段階では約$7/月の WAF は過剰と判断し、
        # デフォルトでは無効化。施設パイロット開始時に `cdk deploy -c enable_waf=true`
        # で有効化する(コード変更不要)。決定は veai-private の decision-log に記録。
        enable_waf = self.node.try_get_context("enable_waf")
        if isinstance(enable_waf, str):
            enable_waf = enable_waf.lower() == "true"
        if enable_waf:
            web_acl = wafv2.CfnWebACL(
                self,
                "ApiWebAcl",
                name="careready-api-waf",
                scope="REGIONAL",
                default_action=wafv2.CfnWebACL.DefaultActionProperty(allow={}),
                visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                    cloud_watch_metrics_enabled=True,
                    metric_name="careready-api-waf",
                    sampled_requests_enabled=True,
                ),
                rules=[
                    # IP単位レートリミット: 5分間で300リクエスト超をブロック
                    wafv2.CfnWebACL.RuleProperty(
                        name="RateLimitPerIp",
                        priority=1,
                        action=wafv2.CfnWebACL.RuleActionProperty(block={}),
                        statement=wafv2.CfnWebACL.StatementProperty(
                            rate_based_statement=wafv2.CfnWebACL.RateBasedStatementProperty(
                                limit=300,
                                aggregate_key_type="IP",
                            )
                        ),
                        visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                            cloud_watch_metrics_enabled=True,
                            metric_name="careready-rate-limit",
                            sampled_requests_enabled=True,
                        ),
                    ),
                    # AWS Managed Rules: OWASP Top10 等の既知攻撃パターン
                    wafv2.CfnWebACL.RuleProperty(
                        name="AwsManagedRulesCommon",
                        priority=2,
                        override_action=wafv2.CfnWebACL.OverrideActionProperty(
                            none={}
                        ),
                        statement=wafv2.CfnWebACL.StatementProperty(
                            managed_rule_group_statement=wafv2.CfnWebACL.ManagedRuleGroupStatementProperty(
                                vendor_name="AWS",
                                name="AWSManagedRulesCommonRuleSet",
                            )
                        ),
                        visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                            cloud_watch_metrics_enabled=True,
                            metric_name="careready-common-rules",
                            sampled_requests_enabled=True,
                        ),
                    ),
                    # SQLインジェクション対策
                    wafv2.CfnWebACL.RuleProperty(
                        name="AwsManagedRulesSql",
                        priority=3,
                        override_action=wafv2.CfnWebACL.OverrideActionProperty(
                            none={}
                        ),
                        statement=wafv2.CfnWebACL.StatementProperty(
                            managed_rule_group_statement=wafv2.CfnWebACL.ManagedRuleGroupStatementProperty(
                                vendor_name="AWS",
                                name="AWSManagedRulesSQLiRuleSet",
                            )
                        ),
                        visibility_config=wafv2.CfnWebACL.VisibilityConfigProperty(
                            cloud_watch_metrics_enabled=True,
                            metric_name="careready-sqli-rules",
                            sampled_requests_enabled=True,
                        ),
                    ),
                ],
            )
            # WAF 関連付けはステージ単位の ARN(HTTP API のデフォルトステージ $default)
            api_stage_arn = (
                f"arn:{self.partition}:apigateway:{self.region}::"
                f"/apis/{http_api.api_id}/stages/$default"
            )
            wafv2.CfnWebACLAssociation(
                self,
                "ApiWebAclAssociation",
                resource_arn=api_stage_arn,
                web_acl_arn=web_acl.attr_arn,
            )

        integration = apigwv2_int.HttpLambdaIntegration(
            "ApiIntegration", api_alias
        )

        jwt_authorizer = apigwv2_auth.HttpUserPoolAuthorizer(
            "CognitoAuthorizer",
            user_pool,
            user_pool_clients=[user_pool_client],
        )

        # 公開ルート(redeem)
        http_api.add_routes(
            path="/v1/templates/redeem",
            methods=[apigwv2.HttpMethod.POST],
            integration=integration,
        )
        # 公開ルート(OCR): 画像は保存せず、候補抽出だけを返す。
        http_api.add_routes(
            path="/v1/ocr/items",
            methods=[apigwv2.HttpMethod.POST],
            integration=integration,
        )
        # 公開ルート(フィードバック): アプリ内フォームからのご意見を保存。
        http_api.add_routes(
            path="/v1/feedback",
            methods=[apigwv2.HttpMethod.POST],
            integration=integration,
        )
        # 公開ルート(プッシュ購読): 予定リマインドの購読/解除。
        http_api.add_routes(
            path="/v1/push/subscribe",
            methods=[apigwv2.HttpMethod.POST],
            integration=integration,
        )
        http_api.add_routes(
            path="/v1/push/unsubscribe",
            methods=[apigwv2.HttpMethod.POST],
            integration=integration,
        )
        # 施設テンプレ CRUD(Cognito JWT オーソライザー)
        http_api.add_routes(
            path="/v1/facility/templates",
            methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST],
            integration=integration,
            authorizer=jwt_authorizer,
        )
        http_api.add_routes(
            path="/v1/facility/templates/{tplId}",
            methods=[
                apigwv2.HttpMethod.GET,
                apigwv2.HttpMethod.PUT,
                apigwv2.HttpMethod.DELETE,
            ],
            integration=integration,
            authorizer=jwt_authorizer,
        )

        # --- Outputs ---
        CfnOutput(self, "ApiUrl", value=http_api.api_endpoint)
        CfnOutput(self, "ApiLambdaAliasArn", value=api_alias.function_arn)
        CfnOutput(self, "UserPoolId", value=user_pool.user_pool_id)
        CfnOutput(
            self, "UserPoolClientId", value=user_pool_client.user_pool_client_id
        )
        CfnOutput(self, "TableName", value=table.table_name)
