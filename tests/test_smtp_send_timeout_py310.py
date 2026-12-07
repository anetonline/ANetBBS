"""On Python 3.10 asyncio.TimeoutError is not an OSError, so a reply
that timed out escaped the SMTP session handler and was logged as an
unexpected crash. The handler's outer except must name it explicitly.
(Reproduced against a real 3.10 interpreter, audit after v1.1.95.)"""
import ast
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / 'anetbbs/mail/smtp_server.py'


class SmtpSendTimeoutTests(unittest.TestCase):
    def test_session_handler_catches_asyncio_timeout(self):
        tree = ast.parse(SRC.read_text())
        handlers = [n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == '_handle']
        self.assertTrue(handlers)
        names = set()
        for node in ast.walk(handlers[0]):
            if isinstance(node, ast.ExceptHandler) and isinstance(node.type, ast.Tuple):
                elts = {ast.unparse(e) for e in node.type.elts}
                if 'OSError' in elts and 'ConnectionError' in elts:
                    names |= elts
        self.assertIn('asyncio.TimeoutError', names)


if __name__ == '__main__':
    unittest.main()
