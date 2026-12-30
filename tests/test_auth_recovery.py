import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock,patch
from urllib.error import HTTPError,URLError

from kabu_collector import KabuClient
from kabu_system import main
from quote_check import check,login,QuoteFailure
from system_data import stamp
from system_runtime import Runtime


def denied(code):
    return HTTPError('local',401,'private',{},io.BytesIO(json.dumps(
        dict(Code=code,Message='private password and token')).encode()))


class Authentication(unittest.TestCase):
    def setUp(self):
        self.now=stamp('2026-12-30T09:05:00+09:00')
        self.c=dict(network_enabled=True,symbols={'7203':'A'},trading_hours=[['09:00','11:30']])
        env=patch.dict('os.environ',KABU_API_PASSWORD='private日本語')
        env.start()
        self.addCleanup(env.stop)

    def test_cli_request_and_redaction(self):
        output=io.StringIO()
        with patch('system_runtime.read_config',return_value=self.c),redirect_stdout(output),patch('urllib.request.OpenerDirector.open',return_value=io.BytesIO(b'{"Token":"private","ResultCode":0}')) as send:
            self.assertEqual(main(['auth-check']),0)
        self.assertNotIn('private',output.getvalue())
        self.assertTrue(json.loads(output.getvalue())['token_received'])
        request=send.call_args.args[0]
        self.assertEqual(request.method,'POST')
        self.assertEqual(request.full_url,'http://localhost:18080/kabusapi/token')
        self.assertEqual(request.get_header('Content-type'),'application/json')
        self.assertIsNone(request.get_header('X-api-key'))
        self.assertIsNone(request.get_header('Accept'))
        self.assertEqual(request.data,json.dumps({'APIPassword':'private日本語'}).encode('utf-8'))
        self.assertEqual(json.loads(request.data.decode('utf-8')),{'APIPassword':'private日本語'})
        self.assertEqual(send.call_count,1)

    def test_safe_diagnostics_both_paths(self):
        with patch('urllib.request.OpenerDirector.open',side_effect=[denied(4001013),denied(4001013)]) as send:
            result=check(self.c,self.now)
            self.assertEqual((result['http_status'],result['api_code']),(401,4001013))
            runtime=Runtime(self.c)
            with self.assertRaises(QuoteFailure) as err:runtime.price_job()
            with self.assertRaisesRegex(QuoteFailure,'PASSWORD_MISMATCH'):runtime.price_job()
            self.assertIn('4001013',str(err.exception))
            self.assertNotIn('private',str(result)+str(err.exception))
            self.assertEqual(send.call_count,2)

    def test_unavailable_and_logged_out_recover_on_next_poll(self):
        runtime=Runtime(self.c)
        with patch('urllib.request.OpenerDirector.open',side_effect=[
            URLError(ConnectionRefusedError()),denied(4001017),denied(4001007),
            io.BytesIO(b'{"ResultCode":0,"Token":"private"}')]) as send:
            for reason in ('CONNECTION_REFUSED','LOGIN_REQUIRED','LOGIN_REQUIRED'):
                with self.assertRaisesRegex(QuoteFailure,reason):runtime.price_job()
                self.assertIsNone(runtime.client)
            runtime._login_prices()
            self.assertIsNotNone(runtime.client)
            self.assertEqual(send.call_count,4)

    def test_expired_board_token_refresh_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.c['paths']={'ticks':str(Path(tmp)/'ticks.db')}
            runtime=Runtime(self.c,clock=lambda:self.now)
            runtime.client=KabuClient('production')
            runtime.client.token='old'
            token=b'{"Token":"new","ResultCode":0}'
            quote=dict(Symbol='7203',Exchange=1,CurrentPrice=100,CurrentPriceTime=self.now.isoformat())
            with patch('urllib.request.OpenerDirector.open',side_effect=[
                denied(4001009),io.BytesIO(token),io.BytesIO(json.dumps(quote).encode()),
                denied(4001009),io.BytesIO(token),denied(4001009)]) as send:
                runtime.price_job()
                self.assertEqual(send.call_args.args[0].get_header('X-api-key'),'new')
                with self.assertRaises(QuoteFailure):runtime.price_job()
                self.assertEqual(send.call_count,6)
                self.assertIsNone(runtime.client)

    def test_no_network_and_bad_success_response(self):
        with patch('urllib.request.OpenerDirector.open',return_value=io.BytesIO(b'{"ResultCode":0,"Message":"private"}')) as send:
            self.assertIsNone(login(dict(network_enabled=False))[0])
            send.assert_not_called()
            client,result=login(self.c)
            self.assertIsNone(client)
            self.assertEqual(result['http_status'],200)
            self.assertNotIn('private',str(result))
