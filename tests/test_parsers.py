# -*- coding: utf-8 -*-
"""
    Tests for IMAP response tokenizers. Every test runs against the pure
    python implementation and against the compiled (cython) one and the
    two are compared with each other in the fuzz tests.

    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import random
import unittest

from pymaillib.imap import _parsers as pure
from pymaillib.imap.exceptions import ImapResponseParserError

try:
    from pymaillib.imap import pyimapparser as compiled
except ImportError:  # pragma: no cover
    compiled = None


def tokens(module, line, literals=None):
    return list(module.ResponseTokenizer(line, literals or []))


class TokenizerCases(object):
    """Behaviour every tokenizer implementation must have"""

    module = None

    def tok(self, line, literals=None):
        return tokens(self.module, line, literals)

    def test_simple_values(self):
        self.assertEqual(self.tok(b'1 (UID 5 FLAGS (\\Seen \\Flagged) '
                                  b'RFC822.SIZE 100)'),
                         [1, [b'UID', 5, b'FLAGS', [b'\\Seen', b'\\Flagged'],
                              b'RFC822.SIZE', 100]])

    def test_empty(self):
        self.assertEqual(self.tok(b''), [])
        self.assertEqual(self.tok(b'     '), [])

    def test_nil(self):
        self.assertEqual(self.tok(b'NIL nil Nil'), [None, None, None])

    def test_nil_in_quotes_is_a_string(self):
        self.assertEqual(self.tok(b'"NIL" "nil"'), [b'NIL', b'nil'])

    def test_numbers(self):
        self.assertEqual(self.tok(b'0 7 4294967296 99999999999999999999'),
                         [0, 7, 4294967296, 99999999999999999999])

    def test_quoted_number_is_a_string(self):
        self.assertEqual(self.tok(b'"12" 12'), [b'12', 12])

    def test_not_numbers(self):
        self.assertEqual(self.tok(b'1a a1 -1 1.5 +1'),
                         [b'1a', b'a1', b'-1', b'1.5', b'+1'])

    def test_quoted(self):
        self.assertEqual(self.tok(b'"hello world" "" x'),
                         [b'hello world', b'', b'x'])

    def test_single_quotes(self):
        self.assertEqual(self.tok(b"'single quoted' x"),
                         [b'single quoted', b'x'])

    def test_quoted_with_specials(self):
        self.assertEqual(self.tok(b'"a (b) [c] {3} <d>" x'),
                         [b'a (b) [c] {3} <d>', b'x'])

    def test_escaped_quote(self):
        self.assertEqual(self.tok(b'"say \\"hi\\"" x'),
                         [b'say \\"hi\\"', b'x'])

    def test_escaped_backslash_before_quote(self):
        # string is `a\` and the quote after it is a real terminator
        self.assertEqual(self.tok(b'"a\\\\" x'), [b'a\\\\', b'x'])

    def test_lists(self):
        self.assertEqual(self.tok(b'()'), [[]])
        self.assertEqual(self.tok(b'(())'), [[[]]])
        self.assertEqual(self.tok(b'(a b (c d) e)'),
                         [[b'a', b'b', [b'c', b'd'], b'e']])
        self.assertEqual(self.tok(b'(a)(b)'), [[b'a'], [b'b']])
        self.assertEqual(self.tok(b'( a  b )'), [[b'a', b'b']])

    def test_list_without_spaces(self):
        self.assertEqual(self.tok(b'("a"NIL)("b"2)'),
                         [[b'a', None], [b'b', 2]])

    def test_deep_list(self):
        depth = 200
        line = b'(' * depth + b'x' + b')' * depth
        value = self.tok(line)[0]
        for _ in range(depth - 1):
            value = value[0]
        self.assertEqual(value, [b'x'])

    def test_too_deep_list(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'(' * 5000 + b')' * 5000)

    def test_unterminated_list(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'a (b')

    def test_unterminated_quote(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'"unterminated')
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'"unterminated\\"')

    def test_stray_list_end_is_ignored(self):
        self.assertEqual(self.tok(b'x)'), [b'x'])
        self.assertEqual(self.tok(b') x'), [b'x'])

    def test_atom_section(self):
        self.assertEqual(self.tok(b'BODY[HEADER.FIELDS (DATE FROM)] NIL'),
                         [b'BODY[HEADER.FIELDS (DATE FROM)]', None])

    def test_atom_section_and_origin(self):
        self.assertEqual(self.tok(b'BODY[]<0> 5'), [b'BODY[]<0>', 5])
        self.assertEqual(self.tok(b'(BODY[1.2]<10> NIL)'),
                         [[b'BODY[1.2]<10>', None]])

    def test_atom_special_chars(self):
        self.assertEqual(self.tok(b'\\Seen $Forwarded &abc'),
                         [b'\\Seen', b'$Forwarded', b'&abc'])

    def test_literal(self):
        self.assertEqual(self.tok(b'1 {5}', [b'ab cd']), [1, b'ab cd'])

    def test_literals_in_order(self):
        self.assertEqual(
            self.tok(b'(BODY[1] {3} BODY[2] {4})', [b'abc', b'defg']),
            [[b'BODY[1]', b'abc', b'BODY[2]', b'defg']])

    def test_literal_may_contain_anything(self):
        data = b'(") \r\n{9999} NIL\x00\xff'
        self.assertEqual(self.tok(b'{%d}' % len(data), [data]), [data])

    def test_literal_non_synchronizing(self):
        self.assertEqual(self.tok(b'{3+}', [b'abc']), [b'abc'])

    def test_empty_literal(self):
        self.assertEqual(self.tok(b'{0}', [b'']), [b''])

    def test_literal_size_mismatch(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'{5}', [b'abc'])

    def test_literal_missing(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'{3}', [])

    def test_literal_bad_size(self):
        with self.assertRaises(ImapResponseParserError):
            self.tok(b'{abc}', [b'abc'])

    def test_literal_consumed(self):
        literals = [b'abc']
        self.tok(b'{3}', literals)
        self.assertEqual(literals, [])

    def test_iterator_protocol(self):
        parser = self.module.ResponseTokenizer(b'a b', [])
        self.assertIs(iter(parser), parser)
        self.assertEqual(next(parser), b'a')
        self.assertEqual(next(parser), b'b')
        with self.assertRaises(StopIteration):
            next(parser)
        with self.assertRaises(StopIteration):
            next(parser)

    def test_bytearray_input(self):
        self.assertEqual(self.tok(bytearray(b'a (b)')), [b'a', [b'b']])

    def test_repr(self):
        self.assertIn('abc', repr(self.module.ResponseTokenizer(b'abc', [])))

    # helper functions ----------------------------------------------------

    def test_parse_atom_name(self):
        parse = self.module.parse_atom_name
        self.assertEqual(parse(b'UID'), (b'UID', {}))
        self.assertEqual(parse(b'RFC822.SIZE'), (b'RFC822.SIZE', {}))
        self.assertEqual(parse(b''), (b'', {}))
        self.assertEqual(parse(b'BODY[1.2]'),
                         (b'BODY', {'part': b'1.2', 'transferred': None}))
        self.assertEqual(parse(b'BODY[]<0>'),
                         (b'BODY', {'part': b'', 'transferred': b'0'}))
        self.assertEqual(
            parse(b'BODY[HEADER.FIELDS (DATE FROM)]<0.100>'),
            (b'BODY', {'part': b'HEADER.FIELDS (DATE FROM)',
                       'transferred': b'0.100'}))
        self.assertEqual(parse(b'BODY.PEEK[TEXT]'),
                         (b'BODY.PEEK', {'part': b'TEXT',
                                         'transferred': None}))
        self.assertEqual(parse(b'BODY<5>'),
                         (b'BODY', {'part': None, 'transferred': b'5'}))

    def test_get_part(self):
        self.assertEqual(self.module.get_part(b'BODY[1.2]'), b'1.2')
        self.assertEqual(self.module.get_part(b'BODY[]'), b'')
        self.assertIsNone(self.module.get_part(b'BODY'))
        self.assertEqual(self.module.get_part(b'BODY', b'x'), b'x')
        self.assertEqual(
            self.module.get_part(b'NO [ALREADYEXISTS] exists', b''),
            b'ALREADYEXISTS')

    def test_get_transferred(self):
        self.assertEqual(self.module.get_transferred(b'BODY[]<0.10>'),
                         b'0.10')
        self.assertIsNone(self.module.get_transferred(b'BODY[]'))


class PureTokenizerTest(TokenizerCases, unittest.TestCase):
    module = pure

    def test_literal_size_helper(self):
        self.assertEqual(pure.literal_size(b'{12}'), 12)
        self.assertEqual(pure.literal_size(b'{12+}'), 12)
        with self.assertRaises(ImapResponseParserError):
            pure.literal_size(b'{x}')

    def test_parse_value_helper(self):
        self.assertIsNone(pure.parse_value(b''))
        self.assertIsNone(pure.parse_value(b'NIL'))
        self.assertEqual(pure.parse_value(b'12'), 12)
        self.assertEqual(pure.parse_value(b'a'), b'a')


@unittest.skipIf(compiled is None, 'compiled parser is not built')
class CompiledTokenizerTest(TokenizerCases, unittest.TestCase):
    module = compiled


# ---------------------------------------------------------------------------
# fuzzing
# ---------------------------------------------------------------------------

ATOM_CHARS = 'abcXYZ019.$&-_'
STRING_CHARS = ['a', 'b', ' ', '(', ')', '[', ']', '{', '}', '<', '>', "'",
                '12', 'NIL', '\\"', '\\\\', 'é'.encode('utf-8').decode(
                    'latin-1')]


def random_value(rnd, depth=0):
    """Returns (serialized bytes, expected python value, literals)"""
    kind = rnd.choice(['atom', 'int', 'nil', 'quoted', 'literal', 'section',
                       'list', 'list'] if depth < 4 else
                      ['atom', 'int', 'nil', 'quoted', 'literal'])
    if kind == 'atom':
        text = ''.join(rnd.choice(ATOM_CHARS)
                       for _ in range(rnd.randint(1, 8)))
        if rnd.random() < 0.3:
            text = '\\' + text  # flag like \\Seen
        if text.isdigit() or text.lower() == 'nil':
            text += 'x'
        return text.encode('latin-1'), text.encode('latin-1'), []
    if kind == 'int':
        number = rnd.choice([0, 1, 42, 2 ** 32, 10 ** 25, rnd.randint(0, 999)])
        return str(number).encode(), number, []
    if kind == 'nil':
        return rnd.choice([b'NIL', b'nil']), None, []
    if kind == 'quoted':
        text = ''.join(rnd.choice(STRING_CHARS)
                       for _ in range(rnd.randint(0, 10)))
        raw = text.encode('latin-1')
        quote = rnd.choice([b'"', b'"', b"'"]) if b"'" not in raw \
            and b'\\"' not in raw else b'"'
        if quote == b"'" and b"'" in raw:
            quote = b'"'
        return quote + raw + quote, raw, []
    if kind == 'literal':
        data = bytes(rnd.randint(0, 255) for _ in range(rnd.randint(0, 20)))
        return b'{%d}' % len(data), data, [data]
    if kind == 'section':
        part = rnd.choice([b'', b'1', b'1.2', b'HEADER',
                           b'HEADER.FIELDS (DATE FROM)', b'TEXT'])
        origin = rnd.choice([b'', b'<0>', b'<10>'])
        text = rnd.choice([b'BODY', b'BODY.PEEK']) + b'[' + part + b']' + origin
        return text, text, []
    items = [random_value(rnd, depth + 1) for _ in range(rnd.randint(0, 5))]
    sep = rnd.choice([b' ', b'  '])
    literals = [lit for _, _, lits in items for lit in lits]
    return b'(' + sep.join(i[0] for i in items) + b')', \
        [i[1] for i in items], literals


def random_line(rnd):
    items = [random_value(rnd) for _ in range(rnd.randint(1, 6))]
    literals = [lit for _, _, lits in items for lit in lits]
    return b' '.join(i[0] for i in items), [i[1] for i in items], literals


class FuzzTest(unittest.TestCase):

    implementations = [('pure', pure)] + (
        [('compiled', compiled)] if compiled else [])

    def test_round_trip(self):
        """serialize random structure -> tokenize -> same structure"""
        rnd = random.Random(20170101)
        for _ in range(1500):
            line, expected, literals = random_line(rnd)
            for name, module in self.implementations:
                with self.subTest(impl=name, line=line):
                    self.assertEqual(
                        tokens(module, line, list(literals)), expected)

    @unittest.skipIf(compiled is None, 'compiled parser is not built')
    def test_garbage_gives_same_result(self):
        """Random input must produce equal values or equal error types"""
        rnd = random.Random(7)
        alphabet = list(b'ab1 ()[]{}"\'\\<>.NIL+$&') + [0, 10, 255]
        for _ in range(20000):
            line = bytes(rnd.choice(alphabet)
                         for _ in range(rnd.randint(0, 24)))
            results = []
            for module in (pure, compiled):
                try:
                    results.append(
                        tokens(module, line, [b'xx', b'yyy', b'']))
                except ImapResponseParserError as exp:
                    results.append(type(exp))
            self.assertEqual(results[0], results[1], line)

    @unittest.skipIf(compiled is None, 'compiled parser is not built')
    def test_atom_names_give_same_result(self):
        rnd = random.Random(11)
        alphabet = list(b'BODY[]<>.0123 ()PEEKUID')
        for _ in range(5000):
            name = bytes(rnd.choice(alphabet)
                         for _ in range(rnd.randint(0, 16)))
            self.assertEqual(pure.parse_atom_name(name),
                             compiled.parse_atom_name(name), name)
            self.assertEqual(pure.get_part(name, 1),
                             compiled.get_part(name, 1), name)
            self.assertEqual(pure.get_transferred(name),
                             compiled.get_transferred(name), name)


class ParsersModuleTest(unittest.TestCase):
    """pymaillib.imap.parsers picks implementation"""

    def test_tokenize_atom_response(self):
        from pymaillib.imap.parsers import tokenize_atom_response
        result = dict(tokenize_atom_response(
            b'12 (UID 7 RFC822.SIZE 100 FLAGS (\\Seen))', []))
        self.assertEqual(result['SEQ'], 12)
        self.assertEqual(result['UID'], 7)
        self.assertEqual(result['RFC822.SIZE'], 100)

    def test_pure_python_switch(self):
        import os
        import subprocess
        import sys
        code = ('import warnings; warnings.simplefilter("error");'
                'import pymaillib.imap.parsers as p;'
                'print(p.ResponseTokenizer.__module__)')
        env = dict(os.environ, PYMAILLIB_PURE_PYTHON='1')
        out = subprocess.run([sys.executable, '-W', 'ignore', '-c', code],
                             env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), 'pymaillib.imap._parsers',
                         out.stderr)
