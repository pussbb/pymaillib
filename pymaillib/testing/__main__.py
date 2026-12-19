# -*- coding: utf-8 -*-
"""``python -m pymaillib.testing --stdio`` IMAP session over stdin/stdout"""
import sys

from .imap_server import main

sys.exit(main())
