import * as cdk from 'aws-cdk-lib';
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

    // Public archive of the deployment copy. Require private test-client addresses at synth time.
    const clientIps = (process.env.BOOKSTORE_A3_CLIENT_IPV4 || '').split(',').map(s => s.trim());
    for (const ip of clientIps) {
      if (!require('node:net').isIPv4(ip)) throw new Error('Set BOOKSTORE_A3_CLIENT_IPV4 to test-client IPv4 addresses');
      albSg.addIngressRule(ec2.Peer.ipv4(ip + '/32'), ec2.Port.tcp(80), 'A3 test client');
    }

    const hostSg = new ec2.SecurityGroup(this, 'HostSg', { vpc, allowAllOutbound: true });
    hostSg.addIngressRule(albSg, ec2.Port.tcp(appPort), 'ALB to monolith');

    const role = new iam.Role(this, 'MonolithRole', {
      assumedBy: new iam.ServicePrincipal('ec2.amazonaws.com'),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName('AmazonSSMManagedInstanceCore'),
        iam.ManagedPolicy.fromAwsManagedPolicyName('CloudWatchAgentServerPolicy'),
      ],
    });

    role.addToPolicy(new iam.PolicyStatement({effect: iam.Effect.DENY, actions: ['ssm:GetParameter', 'ssm:GetParameters'], notResources: [this.formatArn({ service: 'ssm', resource: 'parameter', resourceName: 'rsi/bookstore-20270101-225337-a/bookstore/jwt' })]}));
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

    const listener = alb.addListener('HttpListener', { port: 80, open: false });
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
