# -*- coding: utf-8 -*-
"""
    Imap4
    ~~~~~~~~~~~~~~~~


    :copyright: (c) 2017 WTFPL.
    :license: WTFPL, see LICENSE for more details.
"""
import os
import warnings


try:
    if os.environ.get('PYMAILLIB_PURE_PYTHON'):
        raise ImportError('compiled parser disabled by PYMAILLIB_PURE_PYTHON')
    from .pyimapparser import ResponseTokenizer, parse_atom_name, get_part
except ImportError as _:
    if not os.environ.get('PYMAILLIB_PURE_PYTHON'):
        warnings.warn('Failed to load c++ parser module. Using slower version'
                      ' of parser', RuntimeWarning)
    from ._parsers import ResponseTokenizer, parse_atom_name, get_part

from .entity.fetch_item import FETCH_ITEMS

__DEFAULT_ATOM_PARSER = FETCH_ITEMS.get(b'X-')


def tokenize_atom_response(line: bytes, literals: list):
    """Converts fetch response to dictionary

    :param line: bytes
    :param literals: list
    :return: generator
    """
    parser = ResponseTokenizer(line, literals)
    yield 'SEQ', parser.__next__()
    rest_items = iter(parser.__next__())
    for item in rest_items:
        name, atom_data = parse_atom_name(item)
        atom = FETCH_ITEMS.get(name, __DEFAULT_ATOM_PARSER)
        yield name.decode(), atom.build(atom_data, rest_items.__next__())
