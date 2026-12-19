# -*- coding: utf-8 -*-
"""Builds only the cython IMAP response tokenizer (pymaillib.imap.pyimapparser)
``python3 setup_parser.py build_ext -i``. See setup.py to build everything.
"""
from Cython.Build import cythonize
from setuptools import setup
from setuptools.extension import Extension

setup(
    name='pymaillib-parser',
    ext_modules=cythonize(
        [Extension(
            'pymaillib.imap.pyimapparser',
            ['pymaillib/imap/pyimapparser.pyx'],
            include_dirs=['pymaillib/imap'],
            language='c++',
            extra_compile_args=['-std=c++11', '-O2'],
        )],
        language_level=3,
    ),
)
