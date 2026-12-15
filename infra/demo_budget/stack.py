"""Generate a small CloudFormation template with inline source. No public endpoint."""
import json
from pathlib import Path
name = 'solace-demo-ai-budget'
def template():
    template = {'AWSTemplateFormatVersion':'2010-09-09','Parameters':{'SecretArn':{'Type':'String'}},'Resources':{}}
    r = template['Resources']
    def resource(kind,**kwargs):
        return {'Type':'AWS::'+kind, 'Properties':kwargs}
    def arn(key):return {'Fn::GetAtt':[key,'Arn']}
    def allow(actions,target):return {'Effect':'Allow','Action':actions,'Resource':target}
    r['Ledger'] = resource('DynamoDB::Table',BillingMode='PAY_PER_REQUEST',
        AttributeDefinitions=[{'AttributeName':'pk','AttributeType':'S'}],
        KeySchema=[{'AttributeName':'pk','KeyType':'HASH'}],SSESpecification={'SSEEnabled':True})
    r['Ledger'].update(DeletionPolicy='Retain',UpdateReplacePolicy='Retain')
    r['Logs'] = resource('Logs::LogGroup',LogGroupName='/aws/lambda/'+name,RetentionInDays=14)
    r['Role'] = resource('IAM::Role',AssumeRolePolicyDocument={'Version':'2012-10-17','Statement':[
        {'Effect':'Allow','Principal':{'Service':'lambda.amazonaws.com'},'Action':'sts:AssumeRole'}]},
        Policies=[{'PolicyName':'budget-meter','PolicyDocument':{'Version':'2012-10-17','Statement':[
        allow(['logs:CreateLogStream','logs:PutLogEvents'],arn('Logs')),
        allow('secretsmanager:GetSecretValue',{'Ref':'SecretArn'}),
        allow(['dynamodb:GetItem','dynamodb:UpdateItem'],arn('Ledger'))]}}])
    r['Guard'] = resource('Lambda::Function',FunctionName=name,Runtime='python3.13',Handler='index.handler',
        Role=arn('Role'),MemorySize=256,Timeout=18,Environment={'Variables':{
            'SECRET_ARN':{'Ref':'SecretArn'},'TABLE':{'Ref':'Ledger'}}},
        Code={'ZipFile':Path(__file__).with_name('meter.py').read_text()})
    r['Sample'] = resource('Events::Rule',ScheduleExpression='rate(15 minutes)',State='ENABLED',
        Targets=[{'Id':'Sample','Arn':arn('Guard'),'Input':'{"op":"sample"}'}])
    r['Invoke'] = resource('Lambda::Permission',Action='lambda:InvokeFunction',FunctionName={'Ref':'Guard'},
        Principal='events.amazonaws.com',SourceArn=arn('Sample'))
    return template
if __name__=='__main__':print(json.dumps(template()))
