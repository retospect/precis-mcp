"""The built-in core kinds: one module per kind, and nothing else here.

``precis.content.registry`` finds a kind by finding its module, so a new
kind is a new file ``<kind>.py`` (``-`` in the kind name becomes ``_``) with
one ``ContentHandler`` subclass that declares ``type``, ``code`` and ``spec``
as literals. A helper module that is not a kind starts with ``_``. This file
stays empty: listing the kinds here would bring back the shared file.
"""
