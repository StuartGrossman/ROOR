import asyncio,unittest
from unittest.mock import patch
import msgpack
from transport import Quotes

class CleanCloseTest(unittest.TestCase):
    def test_provider_rejection_code_survives_without_provider_message(self):
        quotes=Quotes({'key_id':'secret-key','secret_key':'secret-value'})
        class Socket:
            async def send(self,*args):pass
            def __aiter__(self):
                async def events():
                    yield msgpack.packb([dict(T='error',code=409,msg='sensitive provider text')])
                return events()
        class Connection:
            async def __aenter__(self):return Socket()
            async def __aexit__(self,*args):pass
        async def pause(*args):quotes.stop.set()
        with patch('websockets.connect',return_value=Connection()),patch('transport.asyncio.sleep',side_effect=pause):
            asyncio.run(quotes.run())
        self.assertEqual(quotes.error,'OPRA stream rejected 409')
        self.assertFalse(quotes.connected)

    def test_unexpected_connection_error_does_not_expose_exception_body(self):
        quotes=Quotes({})
        async def pause(*args):quotes.stop.set()
        with patch('websockets.connect',side_effect=ValueError('secret-value')),patch('transport.asyncio.sleep',side_effect=pause):
            asyncio.run(quotes.run())
        self.assertEqual(quotes.error,'ValueError')

    def test_clean_socket_close_invalidates_coverage(self):
        quotes=Quotes({'key_id':'test','secret_key':'test'});quotes.symbols=['SPY']
        class Socket:
            async def send(self,*args):pass
            def __aiter__(self):
                async def events():yield msgpack.packb([dict(T='subscription',quotes=['SPY'])])
                return events()
        class Connection:
            async def __aenter__(self):return Socket()
            async def __aexit__(self,*args):pass
        async def pause(*args):
            quotes.stop.set()
            self.assertFalse(quotes.connected)
            self.assertGreater(quotes.disconnects,0)
        with patch('websockets.connect',return_value=Connection()),patch('transport.asyncio.sleep',side_effect=pause):
            asyncio.run(quotes.run())
