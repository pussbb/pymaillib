# -*- coding: utf-8 -*-
"""Build script. Metadata lives in pyproject.toml, this file only builds the
optional C extensions:

* ``pymaillib.imap.pyimapparser`` - Cython tokenizer of IMAP responses (about
  4x faster than the pure python one). If it can not be built the library
  works with the python implementation.
* ``pymaillib.imap.dovecot_utils`` - modified UTF-7 codec from dovecot, only
  built when ``PYMAILLIB_DOVECOT=1`` and ``dovecot_utils/build`` exists
  (``make build_dovecot_utils``).
"""
import os
import sys

from setuptools import setup
from setuptools.command.build_ext import build_ext
from setuptools.extension import Extension


class OptionalBuildExt(build_ext):
    """A missing compiler must not make the installation fail"""

    def run(self):
        try:
            super().run()
        except Exception as exp:  # pylint: disable=broad-except
            self.warn('C extensions are not built ({}), pure python '
                      'implementation will be used'.format(exp))

    def build_extension(self, ext):
        try:
            super().build_extension(ext)
        except Exception as exp:  # pylint: disable=broad-except
            self.warn('{} is not built ({})'.format(ext.name, exp))


def extensions():
    if os.environ.get('PYMAILLIB_PURE_PYTHON'):
        return []
    try:
        from Cython.Build import cythonize
    except ImportError:
        return []
    flags = [] if sys.platform == 'win32' else ['-O2']
    result = [Extension('pymaillib.imap.pyimapparser',
                        ['pymaillib/imap/pyimapparser.pyx'],
                        extra_compile_args=flags)]
    if os.environ.get('PYMAILLIB_DOVECOT') and os.path.exists(
            'dovecot_utils/build/libdovecot_utils.a'):
        result.append(Extension(
            'pymaillib.imap.dovecot_utils', ['dovecot_utils.pyx'],
            include_dirs=['.', './dovecot_utils/'],
            define_macros=[('HAVE_UINTMAX_T', True),
                           ('HAVE_UINT_FAST32_T', True)],
            extra_objects=['./dovecot_utils/build/libdovecot_utils.a']))
    return cythonize(result, language_level=3)


setup(ext_modules=extensions(), cmdclass={'build_ext': OptionalBuildExt})
