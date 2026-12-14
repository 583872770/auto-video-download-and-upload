from contextlib import closing
from io import BytesIO
import unittest
from unittest.mock import Mock, patch

from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError

from webapp.tasks.storage import ks3 as ks3_storage


class KS3StorageTests(unittest.TestCase):
    def test_error_log_keeps_cloud_result_and_filters_credentials(self):
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.external_log import collect, record_failure

        missing = ClientError({'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject')
        forbidden = ClientError({'ResponseMetadata': {'HTTPStatusCode': 403, 'RequestId': 'ks3-req-8'},
            'Error': {'Code': 'AccessDenied', 'Message': 'Account fixture-secret cannot write'}}, 'PutObject')
        client = Mock()
        client.head_object.side_effect = missing
        activity = FileActivity()
        with collect(activity) as trace:
            trace.secrets = ('fixture-secret',)
            with self.assertRaises(ks3_storage.KS3UploadError):
                ks3_storage.checked_publish(client, 'fixture', 'file', 1, {}, Mock(side_effect=forbidden),
                    on_error=lambda error: record_failure('KS3 写入异常', error))
        entry = activity.snapshot()['logs'][-1]
        self.assertEqual(entry['message'], 'KS3 写入异常（HTTP 403）')
        for expected in ('PutObject', 'AccessDenied', 'ks3-req-8', 'cannot write'):
            self.assertIn(expected, entry['details'])
        self.assertNotIn('fixture-secret', entry['details'])

    def test_ks3_wire_headers_and_seekable_multipart_payloads(self):
        from webapp.tasks.datasets.activity import FileActivity
        from webapp.tasks.datasets.destinations.ks3 import observe_ks3
        from webapp.tasks.datasets.external_log import collect

        config = dict(ks3_endpoint='https://ks3-jr-beijing.ksyuncs.com', ks3_region='JR_BEIJING',
                      ks3_access_key_id='fixture', ks3_access_key_secret='secret')
        requests = []

        def send(request):
            requests.append(request)
            self.assertTrue(request.url.startswith('https://fixture-bucket.ks3-jr-beijing.ksyuncs.com/data/file'))
            authorization = request.headers['Authorization'].decode()
            self.assertIn('/JR_BEIJING/s3/aws4_request', authorization)
            if request.url.endswith('?uploads'):
                self.assertEqual(request.headers['x-kss-meta-hf-xet-hash'], b'fixture-hash')
                return response(request, b'<InitiateMultipartUploadResult><UploadId>fixture</UploadId></InitiateMultipartUploadResult>')
            if 'partNumber=' in request.url:
                payload = request.body.read()
                self.assertEqual(request.headers['Content-MD5'].decode(), ks3_storage.content_md5(payload, lambda: None))
                self.assertEqual(payload, b'abc' if 'partNumber=1' in request.url else b'def')
                return response(request, b'', {'ETag': '"fixture-etag"'})
            self.assertEqual(request.headers['x-kss-forbid-overwrite'], b'true')
            self.assertIn('x-kss-forbid-overwrite', authorization)
            return response(request, b'<CompleteMultipartUploadResult/>')

        def response(request, body, headers=None):
            raw = Mock()
            raw.stream.return_value = iter([body])
            return AWSResponse(request.url, 200, headers or {}, raw)

        track = Mock()
        activity = FileActivity()
        count_result = Mock()
        with closing(ks3_storage.open_ks3(config)) as client, \
             patch.object(client._endpoint.http_session, 'send', side_effect=send), \
             patch.object(ks3_storage, 'PART_SIZE', 3), collect(activity, count_result=count_result):
            observe_ks3(client)
            source = BytesIO(b'abcdef')

            def read(offset, size):
                return ks3_storage.FilePart(source, offset, size)

            ks3_storage.write_object(client, 'fixture-bucket', 'data/file', 6, read,
                                     lambda: None, {'hf-xet-hash': 'fixture-hash'}, None, track=track)
        self.assertEqual(len(requests), 4)
        logs = activity.snapshot()['logs']
        details = [entry['details'] for entry in logs if entry['message'].endswith('：发起请求')]
        self.assertEqual(len(details), 4)
        self.assertIn('KS3 上传分片：请求成功（HTTP 200）', [entry['message'] for entry in logs])
        self.assertEqual(count_result.call_count, 4)
        count_result.assert_any_call('KS3 上传分片', 'success', '200')
        self.assertIn('请求 URL：https://fixture-bucket.ks3-jr-beijing.ksyuncs.com/data/file', details[1])
        self.assertIn('partNumber=1', details[1])
        self.assertIn('uploadId=[已隐藏]', details[1])
        self.assertNotIn('Authorization', ''.join(details))
        track.assert_called_once_with('data/file', 'fixture')
        track.return_value.assert_called_once_with()

    def test_multipart_aborts_when_source_fails(self):
        client = Mock()
        client.create_multipart_upload.return_value = {'UploadId': 'fixture'}
        client.upload_part.return_value = {'ETag': 'part-1'}
        source = Mock(side_effect=[b'abc', OSError('source interrupted')])
        track = Mock()
        with patch.object(ks3_storage, 'PART_SIZE', 3), self.assertRaisesRegex(OSError, 'source interrupted'):
            ks3_storage.write_object(client, 'fixture-bucket', 'data/file', 6, source,
                                     lambda: None, {}, None, track=track)
        client.complete_multipart_upload.assert_not_called()
        client.abort_multipart_upload.assert_called_once_with(Bucket='fixture-bucket', Key='data/file', UploadId='fixture')
        track.return_value.assert_called_once_with()

    def test_already_published_object_recovers_a_lost_response_without_overwrite(self):
        client = Mock()
        missing = ClientError({'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject')
        conflict = ClientError({'ResponseMetadata': {'HTTPStatusCode': 409}}, 'PutObject')
        write = Mock(side_effect=conflict)
        metadata = {'frameflow-artifact': 'expected'}
        client.head_object.side_effect = [missing, {'ContentLength': 1, 'Metadata': metadata}]
        ks3_storage.checked_publish(client, 'fixture-bucket', 'data/file', 1, metadata, write)
        write.assert_called_once_with()
        client.head_object.side_effect = None
        client.head_object.return_value = {'ContentLength': 1, 'Metadata': {'frameflow-artifact': 'different'}}
        with self.assertRaises(ks3_storage.KS3UploadError) as conflict:
            ks3_storage.checked_publish(client, 'fixture-bucket', 'data/file', 1, metadata, write)
        self.assertFalse(conflict.exception.retryable)
        write.assert_called_once_with()
