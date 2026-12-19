"""A-OPT-2: Parameterized Built-in A3 Monolith Baseline CDK v2 Project Generator.

Eliminates ~60 min of per-app CDK boilerplate writing in Stage A3 by emitting a compliant,
ready-to-deploy TypeScript CDK stack:
  - Single-AZ LaunchTemplate EC2 (`m7g.large` / `m7g.xlarge`, Arm64, IMDSv2, detailed monitoring, no t-family)
  - Dual-AZ Internet-Facing ALB in default VPC public subnets (0 NAT Gateways -> $0 NAT cost)
  - AutoScalingGroup (min=1, max=4, TargetTracking CPU=70.0% per Q1.5)
  - Optional prefixed PAY_PER_REQUEST DynamoDB tables (identical key schema & GSIs)
  - Automatic `rsi:run`, `rsi:app`, `rsi:stage=A3` tags for zero-residue cleanup
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rsi_mono2esls.schemas import BaselineSpec


def generate_baseline_cdk_project(
    out_dir: Path,
    spec: BaselineSpec,
    *,
    run_tag: str,
    app_id: str,
    app_port: int = 5000,
    health_path: str = "/health",
    start_cmd: str = "python3 run.py",
    runtime: str = "python",
    monolith_dir: str = "",
    cw_namespace: str = "RSI/Baseline",
    dynamodb_tables: list[dict[str, Any]] | None = None,
    env_vars: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Generate a ready-to-synth/deploy A3 baseline CDK v2 TypeScript project under ``out_dir`` (A-OPT-2 + V3-OPT-4)."""
    root = Path(out_dir)
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)

    stack_name = f"rsi-{run_tag}-baseline"
    tables = dynamodb_tables or []
    env_map = dict(env_vars or {})
    env_map.setdefault("LOG_LEVEL", spec.app_log_level)
    env_map.setdefault("PORT", str(app_port))
    rt_norm = "nodejs" if (runtime or "").strip().lower().startswith("node") else "python"

    pkg_json = {
        "name": f"rsi-baseline-{app_id}",
        "version": "1.0.0",
        "bin": {"baseline": "bin/baseline.ts"},
        "scripts": {"build": "tsc", "cdk": "cdk"},
        "dependencies": {"aws-cdk-lib": "^2.170.0", "constructs": "^10.3.0"},
        "devDependencies": {"aws-cdk": "^2.170.0", "ts-node": "^10.9.2", "typescript": "^5.6.3"},
    }
    (root / "package.json").write_text(json.dumps(pkg_json, indent=2) + "\n", encoding="utf-8")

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
    (root / "tsconfig.json").write_text(json.dumps(tsconfig, indent=2) + "\n", encoding="utf-8")

    cdk_json = {
        "app": "npx ts-node --prefer-ts-exts bin/baseline.ts",
        "context": {
            "runTag": run_tag,
            "appId": app_id,
            "stackName": stack_name,
            "region": spec.region,
            "primaryAz": spec.primary_az,
            "secondaryAz": spec.secondary_subnet_az,
            "instanceType": spec.instance_type,
            "arm64Used": spec.arm64_used,
            "asgMin": spec.asg_min_capacity,
            "asgMax": 4,
            "targetCpuPct": spec.asg_target_utilization_pct,
            "appPort": app_port,
            "healthPath": health_path,
            "startCmd": start_cmd,
            "runtime": rt_norm,
            "cwNamespace": cw_namespace,
            "bundleKey": "monolith-bundle.zip",
            "tablePrefix": f"rsi-{run_tag}-",
            "dynamodbTables": tables,
            "envVars": env_map,
        },
    }
    (root / "cdk.json").write_text(json.dumps(cdk_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bin_ts = f"""#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import {{ MonolithBaselineStack }} from '../lib/baseline-stack';

const app = new cdk.App();
const runTag = String(app.node.tryGetContext('runTag') ?? '{run_tag}');
const appId = String(app.node.tryGetContext('appId') ?? '{app_id}');
const stackName = String(app.node.tryGetContext('stackName') ?? '{stack_name}');
const region = String(app.node.tryGetContext('region') ?? '{spec.region}');

const stack = new MonolithBaselineStack(app, stackName, {{
  env: {{ account: process.env.CDK_DEFAULT_ACCOUNT, region }},
  runTag,
  appId,
}});
cdk.Tags.of(stack).add('rsi:run', runTag);
cdk.Tags.of(stack).add('rsi:app', appId);
cdk.Tags.of(stack).add('rsi:stage', 'A3');
"""
    (root / "bin" / "baseline.ts").write_text(bin_ts, encoding="utf-8")

    stack_ts = """import * as cdk from 'aws-cdk-lib';
import * as autoscaling from 'aws-cdk-lib/aws-autoscaling';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';

export interface MonolithBaselineStackProps extends cdk.StackProps {
  runTag: string;
  appId: string;
}

interface TableSpec {
  name: string;
  partitionKey: string;
  sortKey?: string;
  gsis?: Array<{ indexName: string; partitionKey: string; sortKey?: string }>;
}

export class MonolithBaselineStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: MonolithBaselineStackProps) {
    super(scope, id, props);

    const primaryAz = String(this.node.tryGetContext('primaryAz') ?? 'us-east-1a');
    const instanceType = String(this.node.tryGetContext('instanceType') ?? 'm7g.large');
    const arm64Used = Boolean(this.node.tryGetContext('arm64Used') ?? true);
    const asgMin = Number(this.node.tryGetContext('asgMin') ?? 1);
    const asgMax = Number(this.node.tryGetContext('asgMax') ?? 4);
    const targetCpuPct = Number(this.node.tryGetContext('targetCpuPct') ?? 70.0);
    const appPort = Number(this.node.tryGetContext('appPort') ?? 5000);
    const healthPath = String(this.node.tryGetContext('healthPath') ?? '/health');
    const startCmd = String(this.node.tryGetContext('startCmd') ?? 'python3 run.py');
    const runtime = String(this.node.tryGetContext('runtime') ?? 'python');
    const cwNamespace = String(this.node.tryGetContext('cwNamespace') ?? 'RSI/Baseline');
    const bundleKey = String(this.node.tryGetContext('bundleKey') ?? 'monolith-bundle.zip');
    const tablePrefix = String(this.node.tryGetContext('tablePrefix') ?? `rsi-${props.runTag}-`);
    const tableSpecs = (this.node.tryGetContext('dynamodbTables') ?? []) as TableSpec[];
    const envVars = (this.node.tryGetContext('envVars') ?? {}) as Record<string, string>;

    // Reuse default VPC public subnets -> 0 NAT Gateways (H1 compliant, zero NAT fixed cost)
    const vpc = ec2.Vpc.fromLookup(this, 'DefaultVpc', { isDefault: true });

    const albSg = new ec2.SecurityGroup(this, 'AlbSg', { vpc, allowAllOutbound: true });
    albSg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(80), 'HTTP ingress');

    const hostSg = new ec2.SecurityGroup(this, 'HostSg', { vpc, allowAllOutbound: true });
    hostSg.addIngressRule(albSg, ec2.Port.tcp(appPort), 'ALB to monolith');

    const role = new iam.Role(this, 'MonolithRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
        iam.ManagedPolicy.fromAwsManagedPolicyName('CloudWatchAgentServerPolicy'),
      ],
    });

    const artifactBucket = new s3.Bucket(this, 'MonolithArtifactBucket', {
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    });
    artifactBucket.grantRead(role);

    const createdTables: Record<string, string> = {};
    for (const ts of tableSpecs) {
      const fullName = `${tablePrefix}${ts.name}`;
      const tbl = new dynamodb.Table(this, `Table${ts.name.replace(/[^A-Za-z0-9]/g, '')}`, {
        tableName: fullName,
        partitionKey: { name: ts.partitionKey, type: dynamodb.AttributeType.STRING },
        sortKey: ts.sortKey ? { name: ts.sortKey, type: dynamodb.AttributeType.STRING } : undefined,
        billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      });
      for (const gsi of ts.gsis ?? []) {
        tbl.addGlobalSecondaryIndex({
          indexName: gsi.indexName,
          partitionKey: { name: gsi.partitionKey, type: dynamodb.AttributeType.STRING },
          sortKey: gsi.sortKey ? { name: gsi.sortKey, type: dynamodb.AttributeType.STRING } : undefined,
        });
      }
      tbl.grantReadWriteData(role);
      createdTables[ts.name] = fullName;
    }

    const envFileLines = Object.entries(envVars).map(([k, v]) => `${k}=${v.replace(/\n/g, ' ')}`);
    const cwAgentConfig = JSON.stringify(
      {
        agent: { metrics_collection_interval: 60, run_as_user: 'root' },
        metrics: {
          namespace: cwNamespace,
          append_dimensions: {
            AutoScalingGroupName: '${aws:AutoScalingGroupName}',
            InstanceId: '${aws:InstanceId}',
          },
          aggregation_dimensions: [['AutoScalingGroupName']],
          metrics_collected: {
            mem: {
              measurement: ['mem_used_percent', 'mem_free', 'mem_available_percent'],
              metrics_collection_interval: 60,
            },
            disk: {
              measurement: ['disk_used_percent'],
              metrics_collection_interval: 60,
              resources: ['/'],
            },
          },
        },
      },
      null,
      2,
    );

    const runtimeInstallCmd =
      runtime === 'nodejs'
        ? 'dnf install -y nodejs unzip amazon-cloudwatch-agent'
        : 'dnf install -y python3-pip unzip amazon-cloudwatch-agent';
    const depsInstallCmd =
      runtime === 'nodejs'
        ? '[ -f /opt/monolith/package.json ] && (cd /opt/monolith && (npm ci --omit=dev || npm install --omit=dev)) || true'
        : '[ -f /opt/monolith/requirements.txt ] && pip3 install -r /opt/monolith/requirements.txt || true';

    const userData = ec2.UserData.forLinux();
    userData.addCommands(
      'set -euxo pipefail',
      runtimeInstallCmd,
      'mkdir -p /opt/monolith /opt/aws/amazon-cloudwatch-agent/etc',
      `cat <<'CWEOF' > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
${cwAgentConfig}
CWEOF`,
      '/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json',
      `cat <<'ENVEOF' > /etc/monolith.env
${envFileLines.join('\n')}
ENVEOF`,
      `if aws s3 cp "s3://${artifactBucket.bucketName}/${bundleKey}" /tmp/monolith-bundle.zip; then unzip -o /tmp/monolith-bundle.zip -d /opt/monolith; fi`,
      depsInstallCmd,
      `cat <<'EOF' > /etc/systemd/system/monolith.service
[Unit]
Description=RSI Monolith Baseline
After=network-online.target

[Service]
EnvironmentFile=/etc/monolith.env
WorkingDirectory=/opt/monolith
ExecStart=/bin/bash -lc '${startCmd}'
Restart=always

[Install]
WantedBy=multi-user.target
EOF`,
      'systemctl daemon-reload',
      'systemctl enable --now monolith.service || true',
    );

    const lt = new ec2.LaunchTemplate(this, 'MonolithLaunchTemplate', {
      instanceType: new ec2.InstanceType(instanceType),
      machineImage: ec2.MachineImage.latestAmazonLinux2023({
        cpuType: arm64Used ? ec2.AmazonLinuxCpuType.ARM_64 : ec2.AmazonLinuxCpuType.X86_64,
      }),
      securityGroup: hostSg,
      role,
      userData,
      detailedMonitoring: true,
      requireImdsv2: true,
    });

    const asg = new autoscaling.AutoScalingGroup(this, 'MAsg', {
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC, availabilityZones: [primaryAz] },
      launchTemplate: lt,
      minCapacity: asgMin,
      maxCapacity: asgMax,
      desiredCapacity: asgMin,
      healthCheck: autoscaling.HealthCheck.elb({ grace: cdk.Duration.seconds(120) }),
    });

    asg.scaleOnCpuUtilization('CpuTarget70', {
      targetUtilizationPercent: targetCpuPct,
      estimatedInstanceWarmup: cdk.Duration.seconds(120),
    });

    const alb = new elbv2.ApplicationLoadBalancer(this, 'Alb', {
      vpc,
      internetFacing: true,
      securityGroup: albSg,
      vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
    });

    const listener = alb.addListener('HttpListener', { port: 80, open: true });
    listener.addTargets('MonolithTarget', {
      port: appPort,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targets: [asg],
      healthCheck: { path: healthPath, interval: cdk.Duration.seconds(20), healthyHttpCodes: '200' },
    });

    new cdk.CfnOutput(this, 'AlbUrl', { value: `http://${alb.loadBalancerDnsName}` });
    new cdk.CfnOutput(this, 'AsgName', { value: asg.autoScalingGroupName });
    new cdk.CfnOutput(this, 'ArtifactBucketName', { value: artifactBucket.bucketName });
    new cdk.CfnOutput(this, 'CwNamespace', { value: cwNamespace });
    new cdk.CfnOutput(this, 'TablesJson', { value: JSON.stringify(createdTables) });
  }
}
"""
    (root / "lib" / "baseline-stack.ts").write_text(stack_ts, encoding="utf-8")

    upload_py = f'''#!/usr/bin/env python3
"""V3-OPT-4: Zip monolith source (excluding node_modules/.git/__pycache__) and upload to A3 ArtifactBucket."""
from __future__ import annotations

import argparse
import os
import tempfile
import zipfile
from pathlib import Path

import boto3

EXCLUDE_DIRS = {{"node_modules", ".git", "__pycache__", ".venv", "venv", "cdk.out", "dist", ".pytest_cache"}}


def build_zip(src_dir: Path, zip_path: Path) -> int:
    count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(src_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
            for fn in filenames:
                full = Path(dirpath) / fn
                arc = full.relative_to(src_dir).as_posix()
                zf.write(full, arc)
                count += 1
    return count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--monolith", default={monolith_dir!r}, help="Path to monolith source directory")
    ap.add_argument("--bucket", required=True, help="Target S3 ArtifactBucketName from stack outputs")
    ap.add_argument("--key", default="monolith-bundle.zip")
    ap.add_argument("--region", default={spec.region!r})
    ap.add_argument("--asg-name", default="", help="Optional ASG name to trigger instance refresh after upload")
    args = ap.parse_args()

    src = Path(args.monolith).resolve()
    if not src.is_dir():
        raise SystemExit(f"Monolith directory not found: {{src}}")

    with tempfile.TemporaryDirectory() as tmp:
        zpath = Path(tmp) / "monolith-bundle.zip"
        n_files = build_zip(src, zpath)
        size_mb = zpath.stat().st_size / (1024 * 1024)
        boto3.client("s3", region_name=args.region).upload_file(str(zpath), args.bucket, args.key)
        print(f"Uploaded {{n_files}} files ({{size_mb:.2f}} MB) to s3://{{args.bucket}}/{{args.key}}")

    if args.asg_name:
        boto3.client("autoscaling", region_name=args.region).start_instance_refresh(
            AutoScalingGroupName=args.asg_name,
            Preferences={{"MinHealthyPercentage": 0, "InstanceWarmup": 90}},
        )
        print(f"Triggered instance refresh for ASG {{args.asg_name}}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
    (root / "scripts" / "upload_bundle.py").write_text(upload_py, encoding="utf-8")

    verify_py = f'''#!/usr/bin/env python3
"""V3-OPT-4: Post-deploy HTTP health + CloudWatch Agent memory/disk + EC2 CPU telemetry verifier."""
from __future__ import annotations

import argparse
import json
import urllib.request
from datetime import datetime, timedelta, timezone

import boto3


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--alb-url", required=True)
    ap.add_argument("--asg-name", required=True)
    ap.add_argument("--health-path", default={health_path!r})
    ap.add_argument("--cw-namespace", default={cw_namespace!r})
    ap.add_argument("--region", default={spec.region!r})
    args = ap.parse_args()

    url = args.alb_url.rstrip("/") + "/" + args.health_path.lstrip("/")
    http_status = 0
    http_error = ""
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            http_status = int(resp.status)
    except Exception as exc:
        http_error = str(exc)

    cw = boto3.client("cloudwatch", region_name=args.region)
    end_t = datetime.now(timezone.utc)
    start_t = end_t - timedelta(minutes=15)

    def _query(ns: str, metric: str) -> int:
        r = cw.get_metric_statistics(
            Namespace=ns,
            MetricName=metric,
            Dimensions=[{{"Name": "AutoScalingGroupName", "Value": args.asg_name}}],
            StartTime=start_t,
            EndTime=end_t,
            Period=60,
            Statistics=["Average"],
        )
        return len(r.get("Datapoints") or [])

    cpu_pts = _query("AWS/EC2", "CPUUtilization")
    mem_pts = _query(args.cw_namespace, "mem_used_percent")
    disk_pts = _query(args.cw_namespace, "disk_used_percent")

    out = {{
        "ok": http_status == 200 and mem_pts > 0,
        "http_url": url,
        "http_status": http_status,
        "http_error": http_error,
        "ec2_cpu_datapoints": cpu_pts,
        "cwagent_mem_datapoints": mem_pts,
        "cwagent_disk_datapoints": disk_pts,
        "cw_namespace": args.cw_namespace,
    }}
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''
    (root / "scripts" / "verify_baseline.py").write_text(verify_py, encoding="utf-8")

    return {
        "ok": True,
        "out_dir": str(root),
        "stack_name": stack_name,
        "runtime": rt_norm,
        "cw_namespace": cw_namespace,
        "files": [
            "package.json",
            "tsconfig.json",
            "cdk.json",
            "bin/baseline.ts",
            "lib/baseline-stack.ts",
            "scripts/upload_bundle.py",
            "scripts/verify_baseline.py",
        ],
    }
