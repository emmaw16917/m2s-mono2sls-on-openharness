#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';
import { MonolithBaselineStack } from '../lib/baseline-stack';

const app = new cdk.App();
const runTag = String(app.node.tryGetContext('runTag') ?? 'airline-booking-20270101-225337-a');
const appId = String(app.node.tryGetContext('appId') ?? 'airline-booking');
const stackName = String(app.node.tryGetContext('stackName') ?? 'rsi-airline-booking-20270101-225337-a-baseline');
const region = String(app.node.tryGetContext('region') ?? 'us-east-1');

const stack = new MonolithBaselineStack(app, stackName, {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region },
  runTag,
  appId,
});
cdk.Tags.of(stack).add('rsi:run', runTag);
cdk.Tags.of(stack).add('rsi:app', appId);
cdk.Tags.of(stack).add('rsi:stage', 'A3');
