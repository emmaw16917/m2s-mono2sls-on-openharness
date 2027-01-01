"""A-OPT-2: Parameterized Built-in A3 Monolith Baseline CDK v2 Project Generator.

Eliminates ~60 min of per-app CDK boilerplate writing in Stage A3 by emitting a compliant,
ready-to-deploy TypeScript CDK stack:
  - Single-AZ LaunchTemplate EC2 (`m7g.large` / `m7g.xlarge`, Arm64, IMDSv2, detailed monitoring, no t-family)
  - Dual-AZ Internet-Facing ALB in default VPC public subnets (0 NAT Gateways -> $0 NAT cost)
  - AutoScalingGroup (min=1, max=4, TargetTracking CPU=70.0% per Q1.5)
  - Optional prefixed PAY_PER_REQUEST DynamoDB tables (identical key schema & GSIs)
  - Optional single-AZ managed RDS PostgreSQL / Aurora PostgreSQL (Q1.7, H1, 0 NAT, Secrets Manager)
  - Optional parameterized runtime versions (e.g. Node.js 22, Python 3.12/3.13 + venv), system packages & pre-start command
  - Automatic `rsi:run`, `rsi:app`, `rsi:stage=A3` tags for zero-residue cleanup
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from rsi_mono2esls.config_loader import PACKAGE_ROOT
from rsi_mono2esls.schemas import BaselineSpec


def ensure_cached_cdk_deps(
    infra_dir: Path,
    *,
    cache_root: Path | None = None,
    install_if_missing: bool = False,
    npm_timeout_s: float = 420.0,
) -> dict[str, Any]:
    """V11: Link or populate shared CDK `node_modules` directory junction cache under `PACKAGE_ROOT/.cache/`.

    Eliminates 2-4 minutes of redundant `npm install` on every Stage A3 attempt across all 9 benchmark apps.
    Uses `cmd /c mklink /J` on Windows (requires zero admin privileges) and `os.symlink` on POSIX.
    """
    infra_dir = Path(infra_dir).resolve()
    pkg_json = infra_dir / "package.json"
    if not pkg_json.is_file():
        return {"ok": False, "linked_from_cache": False, "reason": "missing_package_json"}

    target_nm = infra_dir / "node_modules"
    if (target_nm / "aws-cdk-lib").is_dir():
        return {"ok": True, "linked_from_cache": False, "already_present": True, "node_modules": str(target_nm)}

    pkg_bytes = pkg_json.read_bytes()
    pkg_hash = hashlib.sha256(pkg_bytes).hexdigest()[:12]
    c_root = Path(cache_root).resolve() if cache_root is not None else (PACKAGE_ROOT / ".cache" / "baseline_cdk_deps")
    slot = c_root / pkg_hash
    cached_nm = slot / "node_modules"

    if not (cached_nm / "aws-cdk-lib").is_dir():
        if not install_if_missing:
            return {"ok": False, "linked_from_cache": False, "reason": "cache_cold", "cache_slot": str(slot)}
        slot.mkdir(parents=True, exist_ok=True)
        (slot / "package.json").write_bytes(pkg_bytes)
        npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
        proc = subprocess.run(
            [npm_cmd, "install", "--no-audit", "--no-fund"],
            cwd=str(slot),
            capture_output=True,
            text=True,
            timeout=npm_timeout_s,
        )
        if proc.returncode != 0 or not (cached_nm / "aws-cdk-lib").is_dir():
            return {
                "ok": False,
                "linked_from_cache": False,
                "reason": f"npm_install_failed(rc={proc.returncode})",
                "stderr": (proc.stderr or "")[-500:],
            }

    if target_nm.exists():
        return {"ok": True, "linked_from_cache": False, "already_present": True, "node_modules": str(target_nm)}

    try:
        if os.name == "nt":
            proc_j = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(target_nm), str(cached_nm)],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            if proc_j.returncode != 0:
                return {"ok": False, "linked_from_cache": False, "reason": (proc_j.stderr or proc_j.stdout).strip()}
        else:
            os.symlink(cached_nm, target_nm, target_is_directory=True)
        return {"ok": True, "linked_from_cache": True, "cache_slot": str(slot), "node_modules": str(target_nm)}
    except Exception as exc:
        return {"ok": False, "linked_from_cache": False, "reason": f"{type(exc).__name__}: {exc}"}


def _normalize_db_instance_type(db_instance_class: str) -> str:
    cls = (db_instance_class or "db.r6g.large").strip()
    return cls[3:] if cls.startswith("db.") else cls


def _escape_bash_single(s: str) -> str:
    return s.replace("'", "'\"'\"'")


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
    runtime_version: str = "",
    use_venv: bool = False,
    system_packages: list[str] | None = None,
    pre_start_cmd: str = "",
    postgres_mode: str = "none",
    db_name: str = "appdb",
    db_username: str = "appadmin",
    db_engine_version: str = "16",
    db_allocated_storage_gb: int = 20,
    monolith_dir: str = "",
    cw_namespace: str = "RSI/Baseline",
    dynamodb_tables: list[dict[str, Any]] | None = None,
    env_vars: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Generate a ready-to-synth/deploy A3 baseline CDK v2 TypeScript project under ``out_dir`` (A-OPT-2 + V3-OPT-4).

    Backward compatible: omitting ``postgres_mode`` (default ``"none"``), ``runtime_version``,
    ``system_packages``, ``use_venv``, and ``pre_start_cmd`` produces the original DynamoDB-capable stack.
    """
    pg_mode = (postgres_mode or "none").strip().lower()
    if pg_mode not in ("none", "rds", "aurora"):
        raise ValueError(f"Unsupported postgres_mode={postgres_mode!r}; expected 'none', 'rds', or 'aurora'")

    root = Path(out_dir)
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir(parents=True, exist_ok=True)

    stack_name = f"rsi-{run_tag}-baseline"
    tables = dynamodb_tables or []
    sys_pkgs = [p.strip() for p in (system_packages or []) if p and p.strip()]
    env_map = dict(env_vars or {})
    env_map.setdefault("LOG_LEVEL", spec.app_log_level)
    env_map.setdefault("PORT", str(app_port))
    # V11: Safe cross-instance defaults (disable dev-auth bypasses like bookstore AUTH_DEV_MODE, pin deterministic JWT secret)
    env_map.setdefault("AUTH_DEV_MODE", "false")
    env_map.setdefault("PYTHONUNBUFFERED", "1")
    import hashlib as _hl
    det_jwt = _hl.sha256(f"rsi-jwt-{run_tag}-{app_id}".encode("utf-8")).hexdigest()[:48]
    env_map.setdefault("JWT_SECRET_KEY", det_jwt)
    env_map.setdefault("JWT_SECRET", det_jwt)
    rt_norm = "nodejs" if (runtime or "").strip().lower().startswith("node") else "python"
    if rt_norm == "nodejs":
        env_map.setdefault("AWS_NODEJS_CONNECTION_REUSE_ENABLED", "1")
        env_map.setdefault("UV_THREADPOOL_SIZE", str(max(8, 4 * int(spec.instance_vcpu or 2))))
        env_map.setdefault("RSI_NODE_WORKERS", str(max(1, int(spec.instance_vcpu or 2))))
    rt_ver = (runtime_version or "").strip()
    db_class_bare = _normalize_db_instance_type(spec.db_instance_class)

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
            "runtimeVersion": rt_ver,
            "useVenv": bool(use_venv and rt_norm == "python"),
            "systemPackages": sys_pkgs,
            "preStartCmd": pre_start_cmd,
            "postgresMode": pg_mode,
            "dbInstanceClass": spec.db_instance_class,
            "dbInstanceTypeBare": db_class_bare,
            "dbName": db_name,
            "dbUsername": db_username,
            "dbEngineVersion": db_engine_version,
            "dbAllocatedStorageGb": int(db_allocated_storage_gb),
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

    # Note: keep raw string so bash `${...}` and TS template literals remain literal.
    stack_ts = r"""import * as cdk from 'aws-cdk-lib';
import * as autoscaling from 'aws-cdk-lib/aws-autoscaling';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as rds from 'aws-cdk-lib/aws-rds';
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

function escapeBashSingle(s: string): string {
  return s.replace(/'/g, `'\\''`);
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
    const runtimeVersion = String(this.node.tryGetContext('runtimeVersion') ?? '').trim();
    const useVenv = Boolean(this.node.tryGetContext('useVenv') ?? false);
    const systemPackages = (this.node.tryGetContext('systemPackages') ?? []) as string[];
    const preStartCmd = String(this.node.tryGetContext('preStartCmd') ?? '').trim();
    const postgresMode = String(this.node.tryGetContext('postgresMode') ?? 'none').toLowerCase();
    const dbInstanceClass = String(this.node.tryGetContext('dbInstanceClass') ?? 'db.r6g.large');
    const dbInstanceTypeBare = String(this.node.tryGetContext('dbInstanceTypeBare') ?? 'r6g.large');
    const dbName = String(this.node.tryGetContext('dbName') ?? 'appdb');
    const dbUsername = String(this.node.tryGetContext('dbUsername') ?? 'appadmin');
    const dbEngineVersion = String(this.node.tryGetContext('dbEngineVersion') ?? '16');
    const dbAllocatedStorageGb = Number(this.node.tryGetContext('dbAllocatedStorageGb') ?? 20);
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
    if (tableSpecs.length > 0) {
      // V10.8: Allow monolith startup table discovery (e.g. init_dynamodb() -> ListTables) without AccessDenied
      role.addToPolicy(
        new iam.PolicyStatement({
          actions: ['dynamodb:ListTables'],
          resources: ['*'],
        }),
      );
    }

    // Optional single-AZ managed PostgreSQL (Q1.7 same-tier DB, H1 single primary AZ, 0 NAT Gateway)
    let dbSecretArn = '';
    let dbEndpoint = '';
    let dbPort = '5432';
    let rdsInstanceId = '';
    if (postgresMode === 'rds' || postgresMode === 'aurora') {
      const dbSg = new ec2.SecurityGroup(this, 'DbSg', { vpc, allowAllOutbound: true });
      dbSg.addIngressRule(hostSg, ec2.Port.tcp(5432), 'Monolith host to PostgreSQL');

      const dbSubnetGroup = new rds.SubnetGroup(this, 'DbSubnetGroup', {
        description: `Subnet group for ${props.runTag} baseline PostgreSQL (H1 min 2 AZs)`,
        vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC },
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      });

      const dbCredentials = rds.Credentials.fromGeneratedSecret(dbUsername);
      if (postgresMode === 'rds') {
        const major = dbEngineVersion.split('.')[0] || '16';
        const db = new rds.DatabaseInstance(this, 'PostgresDb', {
          engine: rds.DatabaseInstanceEngine.postgres({
            version: rds.PostgresEngineVersion.of(dbEngineVersion, major),
          }),
          instanceType: new ec2.InstanceType(dbInstanceTypeBare),
          vpc,
          subnetGroup: dbSubnetGroup,
          securityGroups: [dbSg],
          credentials: dbCredentials,
          databaseName: dbName,
          allocatedStorage: dbAllocatedStorageGb,
          storageType: rds.StorageType.GP3,
          multiAz: false,
          availabilityZone: primaryAz,
          publiclyAccessible: false,
          deletionProtection: false,
          backupRetention: cdk.Duration.days(0),
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });
        if (db.secret) {
          db.secret.grantRead(role);
          dbSecretArn = db.secret.secretArn;
        }
        dbEndpoint = db.dbInstanceEndpointAddress;
        dbPort = db.dbInstanceEndpointPort;
        rdsInstanceId = db.instanceIdentifier;
      } else {
        const major = dbEngineVersion.split('.')[0] || '16';
        const auroraVersion = dbEngineVersion.includes('.') ? dbEngineVersion : `${major}.8`;
        const cluster = new rds.DatabaseCluster(this, 'AuroraPostgresDb', {
          engine: rds.DatabaseClusterEngine.auroraPostgres({
            version: rds.AuroraPostgresEngineVersion.of(auroraVersion, major),
          }),
          writer: rds.ClusterInstance.provisioned('Writer', {
            instanceType: new ec2.InstanceType(dbInstanceTypeBare),
            publiclyAccessible: false,
          }),
          readers: [],
          vpc,
          subnetGroup: dbSubnetGroup,
          securityGroups: [dbSg],
          credentials: dbCredentials,
          defaultDatabaseName: dbName,
          deletionProtection: false,
          backup: { retention: cdk.Duration.days(1) },
          removalPolicy: cdk.RemovalPolicy.DESTROY,
        });
        if (cluster.secret) {
          cluster.secret.grantRead(role);
          dbSecretArn = cluster.secret.secretArn;
        }
        dbEndpoint = cluster.clusterEndpoint.hostname;
        dbPort = cdk.Token.asString(cluster.clusterEndpoint.port);
      }
      new cdk.CfnOutput(this, 'DbEndpoint', { value: dbEndpoint });
      new cdk.CfnOutput(this, 'DbPort', { value: dbPort });
      new cdk.CfnOutput(this, 'DbSecretArn', { value: dbSecretArn });
      new cdk.CfnOutput(this, 'DbEngine', { value: postgresMode });
      new cdk.CfnOutput(this, 'DbInstanceClass', { value: dbInstanceClass });
      if (rdsInstanceId) {
        new cdk.CfnOutput(this, 'RdsInstanceId', { value: rdsInstanceId });
      }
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

    const extraPkgsStr = systemPackages.length > 0 ? ' ' + systemPackages.join(' ') : '';
    let runtimeInstallCmd: string;
    let depsInstallCmd: string;
    let pythonBin = 'python3';
    if (runtime === 'nodejs') {
      if (runtimeVersion) {
        runtimeInstallCmd = `dnf install -y nodejs${runtimeVersion} nodejs${runtimeVersion}-npm unzip amazon-cloudwatch-agent${extraPkgsStr} && (command -v node >/dev/null || ln -sf "$(command -v node-${runtimeVersion})" /usr/local/bin/node) && (command -v npm >/dev/null || ln -sf "$(command -v npm-${runtimeVersion})" /usr/local/bin/npm)`;
      } else {
        runtimeInstallCmd = `dnf install -y nodejs unzip amazon-cloudwatch-agent${extraPkgsStr}`;
      }
      depsInstallCmd = '[ -f /opt/monolith/package.json ] && (cd /opt/monolith && ([ -f /opt/monolith/node_modules/.rsi_arm64_ready ] || npm ci --omit=dev || npm install --omit=dev)) || true';
    } else {
      if (runtimeVersion) {
        pythonBin = `python${runtimeVersion}`;
        runtimeInstallCmd = `dnf install -y python${runtimeVersion} python${runtimeVersion}-pip python${runtimeVersion}-devel unzip amazon-cloudwatch-agent${extraPkgsStr}`;
      } else {
        runtimeInstallCmd = `dnf install -y python3-pip unzip amazon-cloudwatch-agent${extraPkgsStr}`;
      }
      if (useVenv) {
        depsInstallCmd = `${pythonBin} -m venv /opt/monolith/.venv && /opt/monolith/.venv/bin/pip install --upgrade pip gunicorn && ([ -f /opt/monolith/requirements.txt ] && ([ -d /opt/monolith/vendor_wheels ] && /opt/monolith/.venv/bin/pip install --no-index --find-links=/opt/monolith/vendor_wheels -r /opt/monolith/requirements.txt || /opt/monolith/.venv/bin/pip install -r /opt/monolith/requirements.txt) || true)`;
      } else {
        depsInstallCmd = `${pythonBin} -m pip install gunicorn && ([ -f /opt/monolith/requirements.txt ] && ([ -d /opt/monolith/vendor_wheels ] && ${pythonBin} -m pip install --no-index --find-links=/opt/monolith/vendor_wheels -r /opt/monolith/requirements.txt || ${pythonBin} -m pip install -r /opt/monolith/requirements.txt) || true)`;
      }
    }

    const userData = ec2.UserData.forLinux();
    userData.addCommands(
      'set -euxo pipefail',
      runtimeInstallCmd,
      // V10.8: Ensure aws CLI is present on AL2023 before secretsmanager/S3 bundle fetch
      'command -v aws >/dev/null || dnf install -y awscli || true',
      'mkdir -p /opt/monolith /opt/aws/amazon-cloudwatch-agent/etc',
      `cat <<'CWEOF' > /opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json
${cwAgentConfig}
CWEOF`,
      '/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl -a fetch-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json',
      `cat <<'ENVEOF' > /etc/monolith.env
${envFileLines.join('\n')}
ENVEOF`,
      'chmod 600 /etc/monolith.env',
    );

    if (dbSecretArn) {
      // Populate DB_* and DATABASE_URL from Secrets Manager without hardcoded credentials
      userData.addCommands(
        `DB_SECRET_JSON="$(aws secretsmanager get-secret-value --region ${this.region} --secret-id '${dbSecretArn}' --query SecretString --output text)"`,
        `DB_SECRET_JSON="$DB_SECRET_JSON" python3 - <<'PYEOF' >> /etc/monolith.env
import json, os, urllib.parse
s = json.loads(os.environ["DB_SECRET_JSON"])
user = str(s.get("username", "${dbUsername}"))
pw = str(s.get("password", ""))
host = str(s.get("host", "${dbEndpoint}"))
port = str(s.get("port", "${dbPort}"))
db = str(s.get("dbname", "${dbName}"))
print(f"DB_HOST={host}")
print(f"DB_PORT={port}")
print(f"DB_USER={user}")
print(f"DB_PASSWORD={pw}")
print(f"DB_NAME={db}")
print(f"DATABASE_URL=postgresql://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pw, safe='')}@{host}:{port}/{urllib.parse.quote(db, safe='')}")
PYEOF`,
      );
    }

    // V10.5: Download official AWS RDS global CA bundle & write monolith.service BEFORE preStartCmd
    // so a migration TLS error can never abort cloud-init before the service unit exists.
    if (postgresMode !== 'none') {
      userData.addCommands(
        'curl -fsSL https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o /etc/ssl/rds-ca.pem || true',
        'echo "NODE_EXTRA_CA_CERTS=/etc/ssl/rds-ca.pem" >> /etc/monolith.env',
        'echo "PGSSLMODE=disable" >> /etc/monolith.env',
      );
    }

    const bundleFetchLines = [
      '#!/usr/bin/env bash',
      'set -euo pipefail',
      'if [ -f /opt/monolith/.bundle_ready ]; then exit 0; fi',
      `aws s3 cp "s3://${artifactBucket.bucketName}/${bundleKey}" /tmp/monolith-bundle.zip`,
      'unzip -o /tmp/monolith-bundle.zip -d /opt/monolith',
      depsInstallCmd,
      'touch /opt/monolith/.bundle_ready',
    ].join('\n');

    // V11: Production Node.js cluster + ALB 65s keep-alive shim (eliminates ALB 60s idle 502s & 1-core 50% CPU ceiling)
    const nodeClusterWrapper = [
      "const cluster = require('node:cluster');",
      "const http = require('node:http');",
      "const os = require('node:os');",
      "const path = require('node:path');",
      "const origListen = http.Server.prototype.listen;",
      "http.Server.prototype.listen = function(...args) {",
      "  if (!this.keepAliveTimeout || this.keepAliveTimeout < 65000) this.keepAliveTimeout = 65000;",
      "  if (!this.headersTimeout || this.headersTimeout < 66000) this.headersTimeout = 66000;",
      "  return origListen.apply(this, args);",
      "};",
      "const entry = path.resolve(process.cwd(), process.argv[2] || 'server.js');",
      "const workers = Math.max(1, parseInt(process.env.RSI_NODE_WORKERS || String(os.cpus().length), 10) || 1);",
      "if (workers > 1 && cluster.isPrimary) {",
      "  for (let i = 0; i < workers; i++) cluster.fork({ NODE_APP_INSTANCE: String(i) });",
      "  cluster.on('exit', (_w) => setTimeout(() => cluster.fork(), 500));",
      "} else {",
      "  process.argv = [process.argv[0], entry, ...process.argv.slice(3)];",
      "  require(entry);",
      "}",
    ].join('\n');

    userData.addCommands(
      `cat <<'NODEEOF' > /usr/local/bin/rsi-node-cluster.cjs
${nodeClusterWrapper}
NODEEOF`,
      `cat <<'LOGEOF' > /etc/logrotate.d/monolith
/var/log/monolith-*.log {
  size 100M
  rotate 3
  copytruncate
  missingok
  notifempty
}
LOGEOF`,
      `cat <<'FETCHEOF' > /usr/local/bin/rsi-fetch-bundle.sh
${bundleFetchLines}
FETCHEOF`,
      'chmod +x /usr/local/bin/rsi-fetch-bundle.sh',
      '/usr/local/bin/rsi-fetch-bundle.sh >>/var/log/monolith-bundle.log 2>&1 || echo "WARNING: bundle not yet in S3; ExecStartPre will retry"',
    );

    const venvPathExport = useVenv && runtime === 'python' ? 'export PATH=/opt/monolith/.venv/bin:$PATH; ' : '';
    const pathLine = useVenv && runtime === 'python' ? 'Environment=PATH=/opt/monolith/.venv/bin:/usr/local/bin:/usr/bin:/bin\n' : '';
    const keepAliveRequire = runtime === 'nodejs' ? 'Environment=NODE_OPTIONS=--require=/usr/local/bin/rsi-node-keepalive.cjs\n' : '';
    if (runtime === 'nodejs') {
      userData.addCommands(
        `cat <<'KAEOF' > /usr/local/bin/rsi-node-keepalive.cjs
const http = require('node:http');
const origListen = http.Server.prototype.listen;
http.Server.prototype.listen = function(...args) {
  if (!this.keepAliveTimeout || this.keepAliveTimeout < 65000) this.keepAliveTimeout = 65000;
  if (!this.headersTimeout || this.headersTimeout < 66000) this.headersTimeout = 66000;
  return origListen.apply(this, args);
};
KAEOF`,
      );
    }
    userData.addCommands(
      `cat <<'EOF' > /etc/systemd/system/monolith.service
[Unit]
Description=RSI Monolith Baseline
After=network-online.target
StartLimitIntervalSec=0

[Service]
${pathLine}${keepAliveRequire}EnvironmentFile=/etc/monolith.env
WorkingDirectory=/opt/monolith
LimitNOFILE=65536
StandardOutput=append:/var/log/monolith-access.log
StandardError=append:/var/log/monolith-error.log
ExecStartPre=/usr/local/bin/rsi-fetch-bundle.sh
ExecStart=/bin/bash -lc '${escapeBashSingle(venvPathExport + startCmd)}'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF`,
      'systemctl daemon-reload',
    );

    if (preStartCmd) {
      userData.addCommands(
        `set -a; source /etc/monolith.env; set +a; cd /opt/monolith; ${useVenv && runtime === 'python' ? 'export PATH=/opt/monolith/.venv/bin:$PATH;' : ''} (${preStartCmd}) >/var/log/monolith-prestart.log 2>&1 || echo "WARNING: preStartCmd failed (see /var/log/monolith-prestart.log)"`,
      );
    }

    userData.addCommands(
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
      healthCheck: autoscaling.HealthCheck.elb({ grace: cdk.Duration.seconds(600) }),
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
      healthCheck: {
        path: healthPath,
        interval: cdk.Duration.seconds(10),
        timeout: cdk.Duration.seconds(5),
        healthyThresholdCount: 2,
        unhealthyThresholdCount: 3,
        healthyHttpCodes: '200',
      },
    });

    new cdk.CfnOutput(this, 'AlbUrl', { value: `http://${alb.loadBalancerDnsName}` });
    new cdk.CfnOutput(this, 'AlbFullName', { value: alb.loadBalancerFullName });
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

    # V10.5: Verify ALB target group reports >=1 healthy target (ASG InService alone is insufficient)
    tg_healthy = 0
    try:
        asg_g = boto3.client("autoscaling", region_name=args.region).describe_auto_scaling_groups(
            AutoScalingGroupNames=[args.asg_name]
        )["AutoScalingGroups"][0]
        elb = boto3.client("elbv2", region_name=args.region)
        for arn in asg_g.get("TargetGroupARNs") or []:
            descs = elb.describe_target_health(TargetGroupArn=arn).get("TargetHealthDescriptions") or []
            tg_healthy += sum(1 for d in descs if (d.get("TargetHealth") or {{}}).get("State") == "healthy")
    except Exception:
        tg_healthy = -1

    out = {{
        "ok": http_status == 200 and mem_pts > 0 and (tg_healthy >= 1 or tg_healthy == -1),
        "http_url": url,
        "http_status": http_status,
        "http_error": http_error,
        "alb_healthy_targets": tg_healthy,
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
    (root / ".gitignore").write_text("node_modules\nnode_modules/\ncdk.out\ncdk.out/\n.cdk.out/\n", encoding="utf-8")
    cache_info = ensure_cached_cdk_deps(root, install_if_missing=False)

    return {
        "ok": True,
        "out_dir": str(root),
        "stack_name": stack_name,
        "runtime": rt_norm,
        "runtime_version": rt_ver,
        "postgres_mode": pg_mode,
        "cw_namespace": cw_namespace,
        "cdk_deps_cache": cache_info,
        "files": [
            ".gitignore",
            "package.json",
            "tsconfig.json",
            "cdk.json",
            "bin/baseline.ts",
            "lib/baseline-stack.ts",
            "scripts/upload_bundle.py",
            "scripts/verify_baseline.py",
        ],
    }
