"""V12: Parameterized Stage C2 Hybrid/Serverless Migration CDK v2 Project Generator.

Eliminates hours of hand-written CDK boilerplate and repeated ROLLBACK retries in Stage C2
by emitting a compliant, ready-to-synth AWS CDK v2 TypeScript skeleton straight from Stage B
deliverables (`migration_plan.json`, `b3_entry.json`, `baseline_spec.json`):

  - Single-AZ-concentrated VPC (`maxAzs: 2` for ALB/RDS subnet minimum, S3/DynamoDB Gateway Endpoints,
    NAT count driven by `entry.nat_gateway_enabled`)
  - Deduplicated ECS Fargate services keyed by `service_group` (SEED-COMP-21 coalescing) with
    ALB TargetGroup + health check (for public routing services) + CloudWatch LogGroup + non-root ready
  - Event-driven / HTTP Lambda functions (`lambda_event` / `lambda_http`) with module-level
    `RSI_LOG_LEVEL` / `RSI_RUN_TAG` / `RSI_VARIANT` env, SQS + DLQ, EventBridge bus, EventSource mappings
  - Managed DB matching `baseline_spec.db_engine` or explicit `db_replacement` override:
      * `rds_postgresql` (single-AZ RDS PG, symmetric `db.m6g.large` default, Secrets Manager)
      * `aurora_serverless_v2` (Aurora PG Serverless v2, min 0.5 ACU, auto-pause optional)
      * `dynamodb` (prefixed PAY_PER_REQUEST tables)
      * `none` (no managed primary DB)
  - S3 buckets with `removalPolicy: RemovalPolicy.DESTROY, autoDeleteObjects: true` (V5-OPT-1)
  - DynamoDB idempotency table (`PAY_PER_REQUEST`, TTL `ttl`, `RemovalPolicy.DESTROY`)
  - Stack tags `rsi:run`, `rsi:app`, `rsi:variant`, `rsi:stage=C2`
  - Safe overwrite guard: refuses to clobber existing `lib/migration-stack.ts` unless `force=True`
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from rsi_mono2esls.schemas import BaselineSpec, MigrationPlan


def _sanitize_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", str(raw or "svc")).strip()
    parts = [p.capitalize() for p in cleaned.split() if p]
    return "".join(parts) or "Svc"


def _sanitize_slug(raw: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", str(raw or "svc").lower()).strip("-") or "svc"


def _normalize_db_instance_type(db_instance_class: str) -> str:
    cls = (db_instance_class or "db.m6g.large").strip()
    return cls[3:] if cls.startswith("db.") else cls


def _infer_db_mode(baseline: BaselineSpec, db_replacement: str = "") -> str:
    override = (db_replacement or "").strip().lower()
    if override in ("rds_postgresql", "aurora_serverless_v2", "dynamodb", "none"):
        return override
    eng = (baseline.db_engine or "").strip().lower()
    if "dynamo" in eng:
        return "dynamodb"
    if "aurora" in eng:
        return "aurora_serverless_v2"
    if "postgres" in eng or "rds" in eng:
        return "rds_postgresql"
    return "none"


def summarize_migration_topology(
    plan: MigrationPlan,
    baseline: BaselineSpec,
    *,
    variant: str = "v0",
    db_replacement: str = "",
) -> dict[str, Any]:
    """Derive deduplicated Fargate service groups, Lambda units, queues, and S3 buckets from `plan`."""
    fargate_groups: dict[str, dict[str, Any]] = {}
    lambda_units: list[dict[str, Any]] = []
    needs_s3 = False
    needs_bus = False

    for unit_id, opt in sorted(plan.selected_units.items()):
        if not opt.extract:
            continue
        if opt.storage == "s3":
            needs_s3 = True
        if any(ix in ("sqs", "sns", "eventbridge") for ix in (opt.interactions_out or ())):
            needs_bus = True
        if opt.compute in ("ecs_fargate", "ecs_express"):
            group_name = _sanitize_slug(opt.service_group or unit_id)
            grp = fargate_groups.setdefault(
                group_name,
                {
                    "groupName": group_name,
                    "pascalId": _sanitize_id(group_name),
                    "units": [],
                    "publicRoute": False,
                    "computeForm": opt.compute,
                    "storage": opt.storage,
                },
            )
            grp["units"].append(unit_id)
            if opt.routing in ("alb_target", "apigw_integration", "public_function_url"):
                grp["publicRoute"] = True
        elif opt.compute in ("lambda_event", "lambda_http", "lambda_container"):
            needs_bus = needs_bus or opt.compute == "lambda_event"
            lambda_units.append(
                {
                    "unitId": unit_id,
                    "slug": _sanitize_slug(unit_id),
                    "pascalId": _sanitize_id(unit_id),
                    "compute": opt.compute,
                    "publicRoute": opt.compute == "lambda_http" and opt.routing != "no_external_route",
                    "hasQueue": opt.compute == "lambda_event",
                }
            )

    db_mode = _infer_db_mode(baseline, db_replacement=db_replacement)
    return {
        "variant": variant,
        "entryKind": plan.entry.entry_kind,
        "natEnabled": bool(plan.entry.nat_gateway_enabled),
        "privateSubnets": bool(plan.entry.vpc_private_subnets),
        "gatewayEndpoints": bool(plan.entry.s3_dynamodb_gateway_endpoints),
        "authCarrier": plan.entry.auth_carrier,
        "dbMode": db_mode,
        "dbInstanceClass": baseline.db_instance_class or "db.m6g.large",
        "dbInstanceTypeBare": _normalize_db_instance_type(baseline.db_instance_class or "db.m6g.large"),
        "region": baseline.region or "us-east-1",
        "primaryAz": baseline.primary_az or "us-east-1a",
        "logLevel": baseline.app_log_level or "INFO",
        "targetCpuPct": float(baseline.asg_target_utilization_pct or 70.0),
        "fargateGroups": list(fargate_groups.values()),
        "lambdaUnits": lambda_units,
        "needsS3": needs_s3,
        "needsBus": needs_bus or any(u["hasQueue"] for u in lambda_units),
    }


def _render_app_ts(stack_name: str, app_id: str, variant: str, run_tag: str, region: str) -> str:
    return f"""#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import {{ MigrationStack }} from '../lib/migration-stack';

const app = new cdk.App();
const stackName = app.node.tryGetContext('stackName') ?? '{stack_name}';
const runTag = app.node.tryGetContext('runTag') ?? '{run_tag}';
const appId = app.node.tryGetContext('appId') ?? '{app_id}';
const variant = app.node.tryGetContext('variant') ?? '{variant}';

const stack = new MigrationStack(app, stackName, {{
  stackName,
  env: {{
    account: process.env.CDK_DEFAULT_ACCOUNT,
    region: process.env.CDK_DEFAULT_REGION ?? '{region}',
  }},
}});

cdk.Tags.of(stack).add('rsi:run', runTag);
cdk.Tags.of(stack).add('rsi:app', appId);
cdk.Tags.of(stack).add('rsi:variant', variant);
cdk.Tags.of(stack).add('rsi:stage', 'C2');
"""


def _render_migration_stack_ts() -> str:
    return """import * as cdk from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as events from 'aws-cdk-lib/aws-events';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as lambdaEventSources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';

interface FargateGroupCfg {
  groupName: string;
  pascalId: string;
  units: string[];
  publicRoute: boolean;
  computeForm: string;
  storage: string;
}

interface LambdaUnitCfg {
  unitId: string;
  slug: string;
  pascalId: string;
  compute: string;
  publicRoute: boolean;
  hasQueue: boolean;
}

export class MigrationStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props?: cdk.StackProps) {
    super(scope, id, props);

    const stackName = this.node.tryGetContext('stackName') ?? id;
    const runTag = this.node.tryGetContext('runTag') ?? id;
    const variant = this.node.tryGetContext('variant') ?? 'v0';
    const primaryAz = this.node.tryGetContext('primaryAz') ?? 'us-east-1a';
    const natEnabled = Boolean(this.node.tryGetContext('natEnabled'));
    const gatewayEndpoints = Boolean(this.node.tryGetContext('gatewayEndpoints') ?? true);
    const dbMode: string = this.node.tryGetContext('dbMode') ?? 'none';
    const dbInstanceTypeBare: string = this.node.tryGetContext('dbInstanceTypeBare') ?? 'm6g.large';
    const dbName: string = this.node.tryGetContext('dbName') ?? 'appdb';
    const logLevel: string = this.node.tryGetContext('logLevel') ?? 'INFO';
    const appPort = Number(this.node.tryGetContext('appPort') ?? 8000);
    const healthPath: string = this.node.tryGetContext('healthPath') ?? '/health';
    const targetCpuPct = Number(this.node.tryGetContext('targetCpuPct') ?? 70);
    const fargateGroups: FargateGroupCfg[] = this.node.tryGetContext('fargateGroups') ?? [];
    const lambdaUnits: LambdaUnitCfg[] = this.node.tryGetContext('lambdaUnits') ?? [];
    const needsS3 = Boolean(this.node.tryGetContext('needsS3'));
    const needsBus = Boolean(this.node.tryGetContext('needsBus'));
    const minAcu = Number(this.node.tryGetContext('auroraMinAcu') ?? 0.5);
    const maxAcu = Number(this.node.tryGetContext('auroraMaxAcu') ?? 4);
    const imageTagPrefix: string = this.node.tryGetContext('imageTagPrefix') ?? stackName;

    // --------------------------------------------------------- VPC (H1 / F_n)
    const vpc = new ec2.Vpc(this, 'Vpc', {
      maxAzs: 2,
      natGateways: natEnabled ? 1 : 0,
      subnetConfiguration: [
        { name: 'Public', subnetType: ec2.SubnetType.PUBLIC, cidrMask: 24 },
        {
          name: 'Private',
          subnetType: natEnabled ? ec2.SubnetType.PRIVATE_WITH_EGRESS : ec2.SubnetType.PRIVATE_ISOLATED,
          cidrMask: 24,
        },
      ],
    });
    if (gatewayEndpoints) {
      vpc.addGatewayEndpoint('S3Endpoint', { service: ec2.GatewayVpcEndpointAwsService.S3 });
      vpc.addGatewayEndpoint('DdbEndpoint', { service: ec2.GatewayVpcEndpointAwsService.DYNAMODB });
    }

    const computeSg = new ec2.SecurityGroup(this, 'ComputeSg', {
      vpc,
      description: `${stackName} internal compute security group`,
      allowAllOutbound: true,
    });
    const dbSg = new ec2.SecurityGroup(this, 'DbSg', {
      vpc,
      description: `${stackName} managed database security group`,
      allowAllOutbound: false,
    });
    dbSg.addIngressRule(computeSg, ec2.Port.tcp(5432), 'PostgreSQL from compute');

    const privateSubnets: ec2.SubnetSelection = {
      subnetType: natEnabled ? ec2.SubnetType.PRIVATE_WITH_EGRESS : ec2.SubnetType.PRIVATE_ISOLATED,
    };

    // --------------------------------------------------------- S3 & DynamoDB (V5-OPT-1)
    const bucketNames: string[] = [];
    if (needsS3) {
      const assetsBucket = new s3.Bucket(this, 'AssetsBucket', {
        bucketName: `${stackName}-assets-${this.account}`.toLowerCase(),
        encryption: s3.BucketEncryption.S3_MANAGED,
        blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
        autoDeleteObjects: true,
      });
      bucketNames.push(assetsBucket.bucketName);
      new cdk.CfnOutput(this, 'AssetsBucketName', { value: assetsBucket.bucketName });
    }

    const idempotencyTable = new dynamodb.Table(this, 'IdempotencyTable', {
      tableName: `${stackName}-idempotency`,
      partitionKey: { name: 'idempotency_key', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'ttl',
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    new cdk.CfnOutput(this, 'IdempotencyTableName', { value: idempotencyTable.tableName });

    // --------------------------------------------------------- Managed DB (H5 / Q1.7)
    let dbEndpoint = '';
    let dbSecretArn = '';
    if (dbMode === 'rds_postgresql' || dbMode === 'aurora_serverless_v2') {
      const dbCreds = new secretsmanager.Secret(this, 'DbCredentials', {
        secretName: `${stackName}/db-master`,
        generateSecretString: {
          secretStringTemplate: JSON.stringify({ username: 'appadmin' }),
          generateStringKey: 'password',
          excludePunctuation: true,
          passwordLength: 24,
        },
      });
      dbSecretArn = dbCreds.secretArn;

      if (dbMode === 'aurora_serverless_v2') {
        const cluster = new rds.DatabaseCluster(this, 'PrimaryDb', {
          engine: rds.DatabaseClusterEngine.auroraPostgres({
            version: rds.AuroraPostgresEngineVersion.of('16.8', '16'),
          }),
          defaultDatabaseName: dbName,
          credentials: rds.Credentials.fromSecret(dbCreds),
          serverlessV2MinCapacity: minAcu,
          serverlessV2MaxCapacity: maxAcu,
          writer: rds.ClusterInstance.serverlessV2('Writer'),
          vpc,
          vpcSubnets: privateSubnets,
          securityGroups: [dbSg],
          backup: { retention: cdk.Duration.days(1) },
          removalPolicy: cdk.RemovalPolicy.DESTROY,
          deletionProtection: false,
        });
        dbEndpoint = cluster.clusterEndpoint.hostname;
      } else {
        const db = new rds.DatabaseInstance(this, 'PrimaryDb', {
          engine: rds.DatabaseInstanceEngine.postgres({
            version: rds.PostgresEngineVersion.of('16', '16'),
          }),
          instanceType: new ec2.InstanceType(dbInstanceTypeBare),
          databaseName: dbName,
          credentials: rds.Credentials.fromSecret(dbCreds),
          vpc,
          vpcSubnets: privateSubnets,
          availabilityZone: primaryAz,
          securityGroups: [dbSg],
          allocatedStorage: 20,
          backupRetention: cdk.Duration.days(1),
          multiAz: false,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
          deletionProtection: false,
        });
        dbEndpoint = db.dbInstanceEndpointAddress;
      }
      new cdk.CfnOutput(this, 'DbEndpoint', { value: dbEndpoint });
      new cdk.CfnOutput(this, 'DbSecretArn', { value: dbSecretArn });
    }

    // --------------------------------------------------------- EventBus / SQS / DLQ
    let eventBusName = '';
    if (needsBus) {
      const bus = new events.EventBus(this, 'DomainEventBus', { eventBusName: stackName });
      eventBusName = bus.eventBusName;
      new cdk.CfnOutput(this, 'EventBusName', { value: eventBusName });
    }

    const queueUrls: Record<string, string> = {};
    const functionNames: string[] = [];
    for (const lu of lambdaUnits) {
      let queue: sqs.Queue | undefined;
      if (lu.hasQueue) {
        const dlq = new sqs.Queue(this, `${lu.pascalId}Dlq`, {
          queueName: `${stackName}-${lu.slug}-dlq`,
          retentionPeriod: cdk.Duration.days(7),
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });
        queue = new sqs.Queue(this, `${lu.pascalId}Queue`, {
          queueName: `${stackName}-${lu.slug}`,
          visibilityTimeout: cdk.Duration.seconds(120),
          deadLetterQueue: { queue: dlq, maxReceiveCount: 3 },
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });
        queueUrls[lu.unitId] = queue.queueUrl;
      }

      const fnLogGroup = new logs.LogGroup(this, `${lu.pascalId}Logs`, {
        logGroupName: `/aws/lambda/${stackName}-${lu.slug}`,
        retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      });
      const fn = new lambda.Function(this, `${lu.pascalId}Fn`, {
        functionName: `${stackName}-${lu.slug}`,
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        memorySize: 512,
        timeout: cdk.Duration.seconds(30),
        handler: 'handler.main',
        code: lambda.Code.fromInline('def main(event, context): return {"statusCode": 200, "headers": {"X-RSI-Cold-Start": "1"}, "body": "stub"}'),
        vpc,
        vpcSubnets: privateSubnets,
        securityGroups: [computeSg],
        logGroup: fnLogGroup,
        environment: {
          RSI_RUN_TAG: runTag,
          RSI_VARIANT: variant,
          RSI_LOG_LEVEL: logLevel,
          RSI_IDEMPOTENCY_TABLE: idempotencyTable.tableName,
          ...(dbEndpoint ? { RSI_DB_HOST: dbEndpoint } : {}),
          ...(eventBusName ? { RSI_EVENT_BUS: eventBusName } : {}),
        },
      });
      idempotencyTable.grantReadWriteData(fn);
      if (queue) {
        fn.addEventSource(new lambdaEventSources.SqsEventSource(queue, { batchSize: 10, reportBatchItemFailures: true }));
      }
      functionNames.push(fn.functionName);
    }

    // --------------------------------------------------------- Deduplicated ECS Fargate (SEED-COMP-21)
    let albDns = '';
    if (fargateGroups.length > 0) {
      const cluster = new ecs.Cluster(this, 'Cluster', { clusterName: stackName, vpc });
      const albSg = new ec2.SecurityGroup(this, 'AlbSg', { vpc, allowAllOutbound: true });
      albSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(80), 'HTTP ingress');
      computeSg.addIngressRule(albSg, ec2.Port.tcp(appPort), 'ALB to Fargate');

      const alb = new elbv2.ApplicationLoadBalancer(this, 'PublicAlb', {
        loadBalancerName: `${stackName}-alb`.slice(0, 32),
        vpc,
        internetFacing: true,
        securityGroup: albSg,
        vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
      });
      albDns = alb.loadBalancerDnsName;
      const listener = alb.addListener('HttpListener', { port: 80, open: true });
      let defaultTargetSet = false;

      for (const grp of fargateGroups) {
        const lg = new logs.LogGroup(this, `${grp.pascalId}Logs`, {
          logGroupName: `/ecs/${stackName}/${grp.groupName}`,
          retention: logs.RetentionDays.ONE_WEEK,
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });
        const taskDef = new ecs.FargateTaskDefinition(this, `${grp.pascalId}Task`, {
          cpu: 1024,
          memoryLimitMiB: 2048,
          runtimePlatform: {
            cpuArchitecture: ecs.CpuArchitecture.ARM64,
            operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          },
        });
        idempotencyTable.grantReadWriteData(taskDef.taskRole);
        taskDef.addContainer(grp.groupName, {
          image: ecs.ContainerImage.fromRegistry('public.ecr.aws/docker/library/python:3.12-slim'),
          logging: ecs.LogDrivers.awsLogs({ streamPrefix: grp.groupName, logGroup: lg }),
          portMappings: grp.publicRoute ? [{ containerPort: appPort }] : [],
          healthCheck: grp.publicRoute
            ? {
                command: [
                  'CMD-SHELL',
                  `python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${appPort}${healthPath}', timeout=4)" || exit 1`,
                ],
                interval: cdk.Duration.seconds(30),
                timeout: cdk.Duration.seconds(5),
                retries: 3,
                startPeriod: cdk.Duration.seconds(60),
              }
            : undefined,
          environment: {
            RSI_RUN_TAG: runTag,
            RSI_VARIANT: variant,
            RSI_LOG_LEVEL: logLevel,
            RSI_SERVICE_GROUP: grp.groupName,
            RSI_IMAGE_REF: `${imageTagPrefix}/${grp.groupName}:${variant}`,
            RSI_IDEMPOTENCY_TABLE: idempotencyTable.tableName,
            ...(dbEndpoint ? { RSI_DB_HOST: dbEndpoint } : {}),
            ...(eventBusName ? { RSI_EVENT_BUS: eventBusName } : {}),
          },
        });

        const svc = new ecs.FargateService(this, `${grp.pascalId}Service`, {
          serviceName: grp.groupName,
          cluster,
          taskDefinition: taskDef,
          desiredCount: 1,
          vpcSubnets: privateSubnets,
          securityGroups: [computeSg],
          assignPublicIp: !natEnabled,
          circuitBreaker: { enable: true, rollback: false },
        });
        const scaling = svc.autoScaleTaskCount({ minCapacity: 1, maxCapacity: 4 });
        scaling.scaleOnCpuUtilization(`${grp.pascalId}CpuScale`, {
          targetUtilizationPercent: targetCpuPct,
          scaleInCooldown: cdk.Duration.seconds(120),
          scaleOutCooldown: cdk.Duration.seconds(60),
        });

        if (grp.publicRoute) {
          const tg = new elbv2.ApplicationTargetGroup(this, `${grp.pascalId}Tg`, {
            vpc,
            port: appPort,
            protocol: elbv2.ApplicationProtocol.HTTP,
            targetType: elbv2.TargetType.IP,
            healthCheck: { path: healthPath, interval: cdk.Duration.seconds(30), healthyThresholdCount: 2 },
            targets: [svc],
          });
          if (!defaultTargetSet) {
            listener.addTargetGroups('DefaultTg', { targetGroups: [tg] });
            defaultTargetSet = true;
          }
        }
      }
      new cdk.CfnOutput(this, 'ClusterName', { value: cluster.clusterName });
      new cdk.CfnOutput(this, 'AlbDnsName', { value: albDns });
    }

    new cdk.CfnOutput(this, 'FunctionNamesJson', { value: JSON.stringify(functionNames) });
    new cdk.CfnOutput(this, 'QueueUrlsJson', { value: JSON.stringify(queueUrls) });
    new cdk.CfnOutput(this, 'BucketNamesJson', { value: JSON.stringify(bucketNames) });
  }
}
"""


def generate_migration_cdk_project(
    out_dir: Path,
    plan: MigrationPlan,
    baseline: BaselineSpec,
    *,
    run_tag: str,
    variant: str = "v0",
    db_replacement: str = "",
    app_port: int = 8000,
    health_path: str = "/health",
    db_name: str = "appdb",
    force: bool = False,
) -> dict[str, Any]:
    """Generate a compliant Stage C2 CDK v2 TypeScript skeleton under ``out_dir``."""
    root = Path(out_dir)
    stack_ts = root / "lib" / "migration-stack.ts"
    if stack_ts.exists() and not force:
        return {
            "skipped": True,
            "reason": f"{stack_ts} already exists (pass force=True to overwrite)",
            "out_dir": str(root),
        }

    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(parents=True, exist_ok=True)

    app_id = plan.app_id or run_tag
    stack_name = f"rsi-{_sanitize_slug(app_id)}-{_sanitize_slug(variant)}"
    topo = summarize_migration_topology(plan, baseline, variant=variant, db_replacement=db_replacement)

    pkg_json = {
        "name": f"rsi-migration-{_sanitize_slug(app_id)}-{_sanitize_slug(variant)}",
        "version": "1.0.0",
        "bin": {"migration": "bin/app.ts"},
        "scripts": {"build": "tsc", "cdk": "cdk"},
        "dependencies": {"aws-cdk-lib": "^2.170.0", "constructs": "^10.3.0"},
        "devDependencies": {"aws-cdk": "^2.170.0", "ts-node": "^10.9.2", "typescript": "^5.6.3"},
    }
    tsconfig = {
        "compilerOptions": {
            "target": "ES2022",
            "module": "commonjs",
            "lib": ["es2022"],
            "strict": True,
            "esModuleInterop": True,
            "skipLibCheck": True,
            "outDir": "dist",
        },
        "include": ["bin/**/*.ts", "lib/**/*.ts"],
    }
    cdk_json = {
        "app": "npx ts-node --prefer-ts-exts bin/app.ts",
        "context": {
            "runTag": run_tag,
            "appId": app_id,
            "stackName": stack_name,
            "appPort": int(app_port),
            "healthPath": health_path,
            "dbName": db_name,
            **topo,
        },
    }
    readme = (
        f"# {stack_name} (Generated by V12 generate-migration-cdk)\n\n"
        "Replace placeholder container images / inline Lambda handlers with your built ECR images and bundles,\n"
        "run `npx cdk synth`, validate with `check_cdk_compliance`, then run\n"
        "`npx cdk deploy --no-rollback --require-approval never`.\n"
        "Store all build/deploy logs under `storage/variants/" + variant + "/`.\n"
    )

    (root / "package.json").write_text(json.dumps(pkg_json, indent=2) + "\n", encoding="utf-8")
    (root / "tsconfig.json").write_text(json.dumps(tsconfig, indent=2) + "\n", encoding="utf-8")
    (root / "cdk.json").write_text(json.dumps(cdk_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (root / "bin" / "app.ts").write_text(
        _render_app_ts(stack_name, app_id, variant, run_tag, topo["region"]), encoding="utf-8"
    )
    stack_ts.write_text(_render_migration_stack_ts(), encoding="utf-8")
    (root / "README.md").write_text(readme, encoding="utf-8")

    return {
        "skipped": False,
        "stack_name": stack_name,
        "out_dir": str(root),
        "fargate_groups": [g["groupName"] for g in topo["fargateGroups"]],
        "lambda_units": [u["unitId"] for u in topo["lambdaUnits"]],
        "db_mode": topo["dbMode"],
        "nat_enabled": topo["natEnabled"],
        "needs_s3": topo["needsS3"],
        "needs_bus": topo["needsBus"],
    }
