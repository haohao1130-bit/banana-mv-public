import ast
import pathlib
import unittest


class TextEncodingTests(unittest.TestCase):
    """Windows defaults to cp950; every write_text must pass an explicit encoding."""

    def test_every_write_text_declares_utf8(self):
        root = pathlib.Path(__file__).resolve().parents[1] / 'banana_mv'
        offenders = []
        for path in sorted(root.glob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == 'write_text'
                        and not any(k.arg == 'encoding' for k in node.keywords)):
                    offenders.append(f'{path.name}:{node.lineno}')
        self.assertEqual(offenders, [], 'write_text without encoding (cp950 on Windows)')


if __name__ == '__main__':
    unittest.main()
