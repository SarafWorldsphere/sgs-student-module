import os
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
from fastapi import HTTPException
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from s3_client import get_s3_client


class S3ClientTests(unittest.TestCase):
    def test_instance_role_chain_without_static_keys(self):
        with patch.dict(os.environ, {'AWS_REGION': 'ap-south-2'}, clear=True), patch('s3_client.boto3.client') as client:
            self.assertIs(get_s3_client(), client.return_value)
            self.assertNotIn('aws_access_key_id', client.call_args.kwargs)
            self.assertNotIn('aws_secret_access_key', client.call_args.kwargs)
            self.assertEqual(client.call_args.kwargs['config'].signature_version, 's3v4')

    def test_existing_static_pair_and_session_token(self):
        env = {'AWS_REGION': 'ap-south-2', 'AWS_ACCESS_KEY_ID': 'test-key', 'AWS_SECRET_ACCESS_KEY': 'test-secret', 'AWS_SESSION_TOKEN': 'test-session'}
        with patch.dict(os.environ, env, clear=True), patch('s3_client.boto3.client') as client:
            get_s3_client()
            self.assertEqual(client.call_args.kwargs['aws_access_key_id'], 'test-key')
            self.assertEqual(client.call_args.kwargs['aws_session_token'], 'test-session')

    def test_partial_credentials_fail_before_aws_call(self):
        for field in ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY']:
            with self.subTest(field=field), patch.dict(os.environ, {'AWS_REGION': 'ap-south-2', field: 'partial'}, clear=True), patch('s3_client.boto3.client') as client:
                with self.assertRaises(HTTPException):
                    get_s3_client()
                client.assert_not_called()

    def test_missing_region_fails_and_default_region_is_accepted(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HTTPException):
                get_s3_client()
        with patch.dict(os.environ, {'AWS_DEFAULT_REGION': 'ap-south-2'}, clear=True), patch('s3_client.boto3.client') as client:
            get_s3_client()
            self.assertEqual(client.call_args.kwargs['region_name'], 'ap-south-2')
