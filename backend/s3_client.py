"""S3 client configuration for static credentials or the AWS role chain."""
import os

import boto3
from botocore.config import Config
from fastapi import HTTPException


def get_s3_client():
    region = (os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or '').strip()
    access_key = (os.getenv('AWS_ACCESS_KEY_ID') or '').strip()
    secret_key = (os.getenv('AWS_SECRET_ACCESS_KEY') or '').strip()
    if not region or bool(access_key) != bool(secret_key):
        raise HTTPException(status_code=500, detail='AWS S3 region or credential pair is not fully configured.')
    credentials = {}
    if access_key:
        credentials = {
            'aws_access_key_id': access_key,
            'aws_secret_access_key': secret_key,
            'aws_session_token': (os.getenv('AWS_SESSION_TOKEN') or '').strip() or None,
        }
    # With no static key pair, boto3 obtains the instance/task role credentials.
    return boto3.client(
        's3', region_name=region,
        endpoint_url=f'https://s3.{region}.amazonaws.com',
        config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'}),
        **credentials,
    )
